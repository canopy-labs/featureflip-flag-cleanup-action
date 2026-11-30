"""Remove what a completed C# gate family leaves behind.

A complete keyless wrapper (:mod:`flag_cleanup.wrapper_inline`) takes its
member, the interface member and every inert sibling's member with it, and
stops there. What it leaves builds, but is dead: the empty interface ``I``,
the member-less wrapper class ``W`` and siblings ``C``, the dependency
injection registrations binding them, and the ``I`` constructor parameter
(with the field it was stored in) that each consumer still takes. This pass
removes them, as one transaction per family:

* **K1/K2** the declarations of ``I``, ``W`` and every ``C`` (the file, when
  nothing else is declared in it);
* **K3** each registration statement naming only family types
  (``services.AddScoped<I, W>();``);
* **K4** each consumer's explicit-constructor parameter of a family type,
  with the field it stored and every caller's argument
  (:func:`flag_cleanup.ctor_param_csharp.plan_classic`).

**The core rule.** After the run every spelling of every deleted type name
must lie inside what this pass deletes. Every spelling is found by text, in
every file of the checkout, and each must be classified: inside a deleted
declaration, a deleted registration statement or a K4 site, or prose (a
``//`` comment, doc-comment text, a Markdown file), which is reported and
never edited. Anything else keeps the whole family exactly as it is: a
string naming the type (reflection, a plugin loader), a file of another
language or a configuration file naming it, a cref to it, a use the proofs
cannot follow. The obligations each kind adds are checked before anything is
written, and the same rule is checked again on the result.

**Never a refusal of the flag.** The residue builds as it is (an unread
field of an empty interface type is not even a warning), so a failed proof,
a failed postcondition or an engine abort puts back every byte this pass
wrote, re-creates every file it deleted, and reports one ``residue-kept`` row
naming the first blocker.

Placement: split. This module proves and marks (repository facts, R3, and
flag policy, R1); the engine deletes the marked spans through the rendered
rules of ``rules/csharp_ctor_param.toml`` (R4); deleting a whole file is
this run's own decision (:mod:`flag_cleanup.file_deletion`).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import types
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import appsettings_edit, cs_param_pins, csharp_memo, ctor_param_csharp, file_deletion, git_ops, source_index, syntax
from flag_cleanup import cross_file_csharp as xcs
from flag_cleanup import csharp_config_reads
from flag_cleanup import wrapper_inline as wi
from flag_cleanup.cross_file_dotnet_guest import DOTNET_GUEST_EXTENSIONS
from flag_cleanup.ctor_param_model import (
    Removal,
    Refusal,
    choose_sentinel,
    forms_for,
    mark,
    render_rules,
    tidy,
    tidy_lines,
)
from flag_cleanup.unused import _parse

logger = logging.getLogger(__name__)

_GUESTS = DOTNET_GUEST_EXTENSIONS["dotnet_guest"]
#: Directories never read for spellings: VCS metadata, packages, and .NET
#: build output, which is rebuilt from the sources this pass edits.
_PRUNED = frozenset({".git", "node_modules", "bin", "obj"})
#: Prose: a mention there is reported, never edited.
_PROSE_SUFFIXES = frozenset({".md", ".markdown"})
_TYPE_DECLARATIONS = frozenset(
    {
        "class_declaration", "struct_declaration", "interface_declaration", "enum_declaration",
        "record_declaration", "record_struct_declaration", "delegate_declaration",
    }
)
_STRINGS = frozenset(
    {"string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"}
)
#: Registration methods whose type arguments name what they register.
_REGISTRATIONS = re.compile(
    r"(?:Try)?Add(?:Keyed)?(?:Scoped|Singleton|Transient)|RemoveAll"
)
_DESCRIPTORS = frozenset({"Scoped", "Singleton", "Transient"})
_RESOLVERS = frozenset({"GetRequiredService", "GetService"})
#: Calls that enumerate an assembly's types.
_SCANS = frozenset({"GetTypes", "GetExportedTypes"})
_SCAN_PROPERTIES = frozenset({"DefinedTypes", "ExportedTypes"})
_SCRUTOR = re.compile(r"^(?:Scan|AddClasses|RegisterAssemblyTypes|FromAssembl\w*|FromApplicationDependencies)$")
_SUPERTYPE_TESTS = frozenset({"IsAssignableFrom", "IsAssignableTo", "IsSubclassOf"})
_MEMBER_LISTS = frozenset({"GetMethods", "GetProperties", "GetEvents", "GetNestedTypes"})
_OBJECT_NAMES = frozenset({"object", "Object", "System.Object", "global::System.Object"})
_CREF = re.compile(rb"""cref\s*=\s*["']([^"']*)["']""")
#: A self-closing ``<see>`` or ``<seealso>`` whose only attribute is a cref:
#: the one shape deleted with its sentence when what it names goes.
_SEE = re.compile(rb"""<(?:see|seealso)\s+cref\s*=\s*(["'])([^"'<>]*)\1\s*/>""")
#: A cref target that is a dotted name, a method's empty parameter list
#: allowed. An ID string (``T:Ns.I``), generics and ``global::`` are not.
_CREF_TARGET = re.compile(r"@?[^\W\d]\w*(?:\.@?[^\W\d]\w*)*(?:\(\))?")
_INHERITDOC = re.compile(rb"<inheritdoc\b[^>]*cref\s*=\s*[\"']([^\"']*)[\"']")


class Kept(Exception):
    """A proof failed: the family's residue stays, and why."""

    def __init__(self, path: str, line: int, reason: str):
        super().__init__(f"{path}:{line}: {reason}")
        self.path = path
        self.line = line
        self.reason = reason
        #: The other proofs that failed beside this one, so the report lists
        #: every leftover a reviewer would have to remove, not the first.
        self.also: tuple[Kept, ...] = ()
        #: Raised by the options tier, after the family itself was deleted.
        self.options = False


@dataclass(frozen=True)
class Target:
    """A family type to delete."""

    name: str
    namespace: str
    #: Resolved path of the declaring file.
    path: str
    #: Byte span of the declaration with its doc comment, byte-order mark
    #: included.
    start: int
    end: int
    line: int
    kind: str
    #: ``Outer.Name`` for a type nested in another; ``None`` at top level.
    chain: str | None = None

    @property
    def full(self) -> str:
        name = self.chain or self.name
        return f"{self.namespace}.{name}" if self.namespace else name


@dataclass
class Residue:
    label: str
    targets: list[Target]
    #: Resolved path -> ``(start, end, form)`` marks, byte-order mark included.
    spans: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)
    removals: list[Removal] = field(default_factory=list)
    #: Resolved paths of the files to delete whole.
    delete: set[str] = field(default_factory=set)
    #: ``(path, line, text)`` for each thing removed.
    rows: list[tuple[str, int, str]] = field(default_factory=list)
    #: ``(path, line, text)`` for each prose mention left.
    prose: list[tuple[str, int, str]] = field(default_factory=list)
    #: Resolved path -> ``(tag, None)`` for each doc-comment reference to a
    #: deleted type or member, whose sentence goes (:mod:`cs_doc_crefs`), or
    #: ``(old, new)`` for a base-list edit.
    rewrites: dict[str, list[tuple[bytes, bytes | None]]] = field(default_factory=dict)
    #: Resolved path -> the configuration file's new text, for each
    #: ``appsettings*.json`` whose binding the run deletes.
    config: dict[str, str] = field(default_factory=dict)
    #: A tier that was kept while the rest went (the options class, K7).
    kept: list[Kept] = field(default_factory=list)
    #: Simple names of every type the transaction deletes, for the comment
    #: pass that runs after it.
    names: set[str] = field(default_factory=set)
    #: Names another outer type also gives a private nested type of its own:
    #: a bare spelling inside that outer is about that one.
    namesakes: set[str] = field(default_factory=set)


@dataclass
class _File:
    path: str
    data: bytes
    #: 3 when the file starts with a byte-order mark: every node offset is
    #: into the text after it.
    offset: int
    root: Node


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _line(data: bytes, offset: int) -> int:
    return data.count(b"\n", 0, offset) + 1


def _tidy_reason(reason: str, repo_dir: str) -> str:
    """``reason`` with the checkout's absolute prefix dropped from any path
    it names: a pull request reader knows the repository, not the runner."""
    for root in {str(Path(source_index.checkout_root(repo_dir)).resolve()), str(Path(repo_dir).resolve())}:
        reason = reason.replace(root + os.sep, "")
    return reason


def _rel(path: str, repo_dir: str) -> str:
    """``path`` as a finding spells it: resolved, since the runner makes
    every finding relative to the directory it ran on."""
    del repo_dir
    return str(Path(path).resolve()) if path else path


def _read(path: str) -> _File:
    data = Path(path).read_bytes()
    offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    return _File(path, data, offset, _parse(data[offset:].decode("utf-8"), "csharp"))


def _word(names: Iterable[str]) -> re.Pattern[bytes]:
    return re.compile(rb"(?<![\w@])(?:" + b"|".join(re.escape(n.encode()) for n in sorted(names)) + rb")(?!\w)")


# --- the family's own declarations (K1, K2) ----------------------------------


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _base_names(node: Node) -> list[str | None]:
    base_list = next((c for c in node.children if c.type == "base_list"), None)
    if base_list is None:
        return []
    return [ctor_param_csharp._simple_type(c) for c in base_list.named_children if c.type != "argument_list"]


def _inert_constructor(member: Node, fields: set[str]) -> bool:
    """``W(IClient c) => _c = c;``, or a block of such statements, also
    ``_o = o.Value;``: running it does nothing but store its arguments."""
    if any(c.type == "constructor_initializer" for c in member.children):
        return False
    parameters = member.child_by_field_name("parameters")
    names = {
        _text(n)
        for p in (parameters.named_children if parameters is not None else [])
        if p.type == "parameter" and (n := p.child_by_field_name("name")) is not None
    }
    body = member.child_by_field_name("body")
    if body is None:
        return False
    if body.type == "arrow_expression_clause":
        expressions = body.named_children
    elif body.type == "block":
        expressions = []
        for statement in body.named_children:
            if statement.type == "comment":
                continue
            if statement.type != "expression_statement" or len(statement.named_children) != 1:
                return False
            expressions.append(statement.named_children[0])
    else:
        return False
    for expression in expressions:
        if expression.type != "assignment_expression":
            return False
        left = expression.child_by_field_name("left")
        right = expression.child_by_field_name("right")
        operator = next((c for c in expression.children if not c.is_named), None)
        if operator is None or _text(operator) != "=" or left is None or right is None:
            return False
        if left.type == "member_access_expression":
            receiver = left.child_by_field_name("expression")
            if receiver is None or receiver.type not in ("this_expression", "this"):
                return False
            left = left.child_by_field_name("name")
        if left is None or left.type != "identifier" or _text(left) not in fields:
            return False
        if right.type == "member_access_expression":
            name = right.child_by_field_name("name")
            if name is None or _text(name) != "Value":
                return False
            right = right.child_by_field_name("expression")
        if right is None or right.type != "identifier" or _text(right) not in names:
            return False
    return True


def _member_less(
    declaration: Node, kind: str, knob: str | None = None, skip: frozenset[int] = frozenset()
) -> str | None:
    """Why ``declaration`` still holds something, or ``None`` when all it
    declares is private fields and inert constructors (or, for the
    interface, nothing). A test fake's ``knob`` -- the field or
    auto-property its tests chose the member's value with -- goes with it:
    nothing can set it without a value of the fake's type, and every such
    value spells the type, which the core rule then accounts for."""
    body = declaration.child_by_field_name("body")
    members = [
        m
        for m in (body.named_children if body is not None else [])
        if m.type != "comment" and not (knob is not None and _is_knob(m, knob)) and m.id not in skip
    ]
    if kind == "interface":
        return f"it still declares {_text(members[0]).split(chr(10))[0][:60]}" if members else None
    # The knob goes with the type, so a constructor that stores its argument
    # in it (``Stub(bool enabled) => Enabled = enabled;``) stores no more than
    # one storing a private field does.
    fields: set[str] = {knob} if knob is not None else set()
    for member in members:
        if member.type != "field_declaration":
            continue
        if _modifiers(member) & {"public", "protected", "internal"} or any(
            c.type == "attribute_list" for c in member.children
        ):
            return "it declares a field that is not private, or carries an attribute"
        variable = next((c for c in member.named_children if c.type == "variable_declaration"), None)
        for declarator in (variable.named_children if variable is not None else []):
            if declarator.type != "variable_declarator":
                continue
            name = ctor_param_csharp._declarator_name(declarator)
            initial = [c for c in declarator.named_children if c.type not in ("identifier",)]
            if initial and not all(ctor_param_csharp._inert(c) for c in initial):
                return f"the field {name} is initialised by code that may run"
            if name is not None:
                fields.add(name)
    for member in members:
        if member.type == "field_declaration":
            continue
        if member.type == "constructor_declaration":
            if "static" in _modifiers(member) or any(c.type == "attribute_list" for c in member.children):
                return "it declares a static or attributed constructor"
            if not _inert_constructor(member, fields):
                return "a constructor does more than store its arguments"
            continue
        return f"it still declares {_text(member).split(chr(10))[0].strip()[:60]}"
    return None


def _is_knob(member: Node, knob: str) -> bool:
    """Whether ``member`` is a test fake's knob ``knob``: a field declaring
    only it, or an auto-property, with no attribute."""
    if any(c.type == "attribute_list" for c in member.children):
        return False
    if member.type == "field_declaration":
        declarators = [
            d for v in member.named_children if v.type == "variable_declaration"
            for d in v.named_children if d.type == "variable_declarator"
        ]
        return len(declarators) == 1 and ctor_param_csharp._declarator_name(declarators[0]) == knob
    if member.type == "property_declaration":
        name = member.child_by_field_name("name")
        accessors = member.child_by_field_name("accessors")
        return (
            name is not None
            and _text(name) == knob
            and accessors is not None
            and all(a.child_by_field_name("body") is None for a in accessors.named_children if a.type == "accessor_declaration")
        )
    return False


def _targets(wrapper: wi.Wrapper, repo_dir: str) -> list[Target]:
    """The family's types, each proven deletable on its own. A sibling
    nested in another type is one only as a private test fake."""
    wanted: list[tuple[str, str, str, str, wi.Sibling | None]] = []
    if wrapper.interface is not None:
        wanted.append((wrapper.interface.name, wrapper.interface.package, wrapper.interface.path, "interface", None))
    wanted.append((wrapper.owner, wrapper.package, wrapper.path, "wrapper", None))
    wanted += [(s.owner, s.namespace, s.path, "sibling", s) for s in wrapper.siblings]
    interface = wrapper.interface.name if wrapper.interface is not None else None
    targets: list[Target] = []
    for name, namespace, path, kind, sibling in wanted:
        path = str(Path(path).resolve())
        try:
            file = _read(path)
        except (OSError, UnicodeDecodeError) as exc:
            raise Kept(_rel(path, repo_dir), 1, f"could not be read: {exc}") from exc
        if file.root.has_error:
            raise Kept(_rel(path, repo_dir), 1, "does not parse")
        chain = (sibling.type_chain if sibling is not None else name).split(".")
        found = [
            n
            for n in _walk(file.root)
            if n.type in _TYPE_DECLARATIONS
            and (cn := n.child_by_field_name("name")) is not None
            and _text(cn) == name
            and xcs._namespace_of(n) == namespace
            and xcs._type_chain(n, strict=False) == chain
        ]
        if len(found) != 1:
            raise Kept(_rel(path, repo_dir), 1, f"{name} is declared {len(found)} times in its file")
        node = found[0]
        line = node.start_point[0] + 1
        where = _rel(path, repo_dir)
        expected = "interface_declaration" if kind == "interface" else "class_declaration"
        if node.type != expected:
            raise Kept(where, line, f"{name} is not a plain {expected.split('_')[0]}")
        from flag_cleanup import wrapper_csharp

        if not wrapper_csharp._top_level(node) and not (
            sibling is not None
            and sibling.test
            and sibling.chain is not None
            and not _modifiers(node) & {"public", "internal", "protected", "file"}
        ):
            raise Kept(where, line, f"{name} is nested in another type")
        if _modifiers(node) & {"partial", "static", "abstract"}:
            raise Kept(where, line, f"{name} is partial, static or abstract")
        if any(c.type in ("type_parameter_list", "attribute_list") for c in node.children):
            raise Kept(where, line, f"{name} is generic or carries an attribute")
        bases = _base_names(node)
        # A memo wrapper's class keeps what held the value; checked on its
        # own, it goes with the class (`csharp_memo.machinery`).
        machinery = csharp_memo.machinery(node) if kind == "wrapper" and wrapper.memo else None
        extra = machinery.bases if machinery is not None else frozenset()
        if kind == "interface" and bases:
            raise Kept(where, line, f"{name} extends another interface")
        if kind != "interface" and (
            interface is None or bases[:1] != [interface] or not set(bases[1:]) <= extra or len(set(bases)) != len(bases)
        ):
            raise Kept(where, line, f"{name}'s base list holds more than the family interface")
        knob = sibling.knob if sibling is not None and sibling.test and not sibling.knob_primary else None
        reason = _member_less(node, kind, knob, machinery.members if machinery is not None else frozenset())
        if reason is not None:
            raise Kept(where, line, f"{name}: {reason}")
        if wrapper_csharp.published(path, repo_dir):
            raise Kept(where, line, f"{name}'s project may be packed and used outside the repository")
        start, end = ctor_param_csharp.declaration_span(node, file.data[file.offset :])
        nested = ".".join(chain) if len(chain) > 1 else None
        targets.append(Target(name, namespace, path, start + file.offset, end + file.offset, line, kind, nested))
    return targets


def _reduces_to_nothing(file: _File, spans: list[tuple[int, int]]) -> bool:
    """Whether ``file`` holds nothing once ``spans`` (byte-order mark
    included) are deleted but namespaces, comments, preprocessor lines and
    plain ``using`` directives, which only serve the file itself. Anything
    else is someone else's: an ``[assembly: …]`` attribute, a ``global
    using``, an ``extern alias``, a global statement, another declaration.
    Such a file loses only the spans, never the file."""

    def clean(node: Node) -> bool:
        for child in node.named_children:
            if _inside(spans, child.start_byte + file.offset):
                continue
            kind = child.type
            if kind == "comment" or kind.startswith("preproc"):
                continue
            if kind == "using_directive":
                if any(c.type == "global" for c in child.children):
                    return False
                continue
            if kind == "file_scoped_namespace_declaration":
                if any(c.type not in ("identifier", "qualified_name") for c in child.named_children):
                    return False
                continue
            if kind == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is None or not clean(body):
                    return False
                continue
            return False
        return True

    return clean(file.root)


def _whole_files(targets: list[Target], repo_dir: str) -> tuple[set[str], dict[str, list[Target]]]:
    """The target files that hold nothing but targets (to delete whole), and
    the targets to delete from files that hold something else."""
    by_path: dict[str, list[Target]] = {}
    for target in targets:
        by_path.setdefault(target.path, []).append(target)
    whole: set[str] = set()
    partial: dict[str, list[Target]] = {}
    ignored = {f.resolved for f in source_index.files(repo_dir, (".cs",), with_ignored=True) if f.ignored}
    for path, held in by_path.items():
        file = _read(path)
        if not _reduces_to_nothing(file, [(t.start, t.end) for t in held]):
            partial[path] = held
            continue
        if path in ignored:
            raise Kept(_rel(path, repo_dir), 1, "an ignored file, which the pull request cannot carry")
        scope = Path(repo_dir).resolve()
        if scope not in Path(path).parents:
            raise Kept(_rel(path, repo_dir), 1, f"outside {repo_dir}")
        whole.add(path)
    return whole, partial


# --- a middleware the run left passing every request on (K8) -----------------

_INVOKE_NAMES = frozenset({"Invoke", "InvokeAsync"})


def _gate_calls(method: Node, gates: set[str], member: str) -> list[Node] | None:
    """Every ``gate.<member>(…)`` call in ``method``, ``gate`` one of its
    ``gates`` parameters; ``None`` when a gate parameter is read any other
    way."""
    calls: list[Node] = []
    for node in _walk(method):
        if node.type != "identifier" or _text(node) not in gates:
            continue
        parent = node.parent
        if parent is not None and parent.type == "parameter":
            continue
        call = parent.parent if parent is not None else None
        if (
            parent is None
            or parent.type != "member_access_expression"
            or parent.child_by_field_name("expression") != node
            or (name := parent.child_by_field_name("name")) is None
            or _text(name) != member
            or call is None
            or call.type != "invocation_expression"
            or call.child_by_field_name("function") != parent
        ):
            return None
        calls.append(call)
    return calls


def _invoke_method(declaration: Node) -> tuple[Node, Node, list[Node]] | None:
    """``(method, body, its statements)`` of the one ``Invoke``/``InvokeAsync``
    a conventional middleware class declares."""
    body = declaration.child_by_field_name("body")
    methods = [m for m in (body.named_children if body is not None else []) if m.type == "method_declaration"]
    if len(methods) != 1:
        return None
    method = methods[0]
    name = method.child_by_field_name("name")
    block = method.child_by_field_name("body")
    if name is None or _text(name) not in _INVOKE_NAMES or block is None or block.type != "block":
        return None
    return method, block, [c for c in block.named_children if c.type != "comment"]


def _scaffolding(
    statement: Node, read: Callable[[str], bool], calls_ok: Callable[[Node], bool]
) -> list[Node] | None:
    """The local declarations of ``statement`` when it is dead scaffolding:
    a local declaration whose names nothing ``read``s and whose values only
    compute, or an ``if`` with no ``else`` whose condition only computes
    and whose body is all such statements, at least one. Every call in it
    must pass ``calls_ok``. ``None`` otherwise."""
    from flag_cleanup import wrapper_csharp

    if not calls_ok(statement):
        return None
    if statement.type == "local_declaration_statement":
        if any(not c.is_named and _text(c) in ("using", "await") for c in statement.children):
            return None
        declarators = _declarators(statement)
        if not declarators or any(
            (n := ctor_param_csharp._declarator_name(d)) is None or read(n) for d in declarators
        ):
            return None
        if not wrapper_csharp._computes_only(statement, out_locals=True):
            return None
        return [statement]
    if statement.type == "if_statement":
        condition = statement.child_by_field_name("condition")
        consequence = statement.child_by_field_name("consequence")
        if statement.child_by_field_name("alternative") is not None or condition is None or consequence is None:
            return None
        if not wrapper_csharp._computes_only(condition, out_locals=True):
            return None
        inner = [c for c in consequence.named_children if c.type != "comment"] if consequence.type == "block" else [consequence]
        found: list[Node] = []
        for part in inner:
            more = _scaffolding(part, read, calls_ok)
            if more is None:
                return None
            found += more
        return found or None
    return None


def _middleware(
    path: str, declaration: Node, names: frozenset[str], member: str, original: str | None, repo_dir: str
) -> str | None:
    """Why the class ``declaration`` is not a middleware this run left doing
    nothing, or ``None`` when it is one. It is when it is a plain top-level
    class whose fields are private, whose one constructor only stores its
    arguments (``RequestDelegate next`` among them), and whose one
    ``Invoke``/``InvokeAsync(HttpContext context, <family types>…)`` now
    ends ``await _next(context);`` after nothing but dead scaffolding
    (:func:`_scaffolding`) -- AND, in the file as it was before this run,
    every family parameter was only ever the receiver of a call of the
    deleted member, every local of that scaffolding was read only inside
    those calls' arguments, and every remaining ``if`` held such a call.
    The scaffolding computed the gate's targeting values and its scope, and
    goes with the gate, as the fold drops a flag read's arguments; what its
    calls compute is not otherwise used."""
    from flag_cleanup import wrapper_csharp

    if declaration.type != "class_declaration" or not wrapper_csharp._top_level(declaration):
        return "it is not a top-level class"
    if _modifiers(declaration) & {"partial", "static", "abstract"} or any(
        c.type in ("type_parameter_list", "attribute_list", "base_list") for c in declaration.children
    ):
        return "it is partial, static, abstract, generic, attributed or derived"
    if wrapper_csharp.published(path, repo_dir):
        return "its project may be packed and used outside the repository"
    body = declaration.child_by_field_name("body")
    members = [m for m in (body.named_children if body is not None else []) if m.type != "comment"]
    fields: set[str] = set()
    declared = [m for m in members if m.type == "field_declaration"]
    for field in declared:
        if _modifiers(field) & {"public", "protected", "internal"} or any(c.type == "attribute_list" for c in field.children):
            return "it declares a field that is not private, or carries an attribute"
        for declarator in _declarators(field):
            value = _initial_value(declarator)
            if value is not None and not ctor_param_csharp._inert(value):
                return "a field is initialised by code that may run"
            if (n := ctor_param_csharp._declarator_name(declarator)) is not None:
                fields.add(n)
    constructors = [m for m in members if m.type == "constructor_declaration"]
    invoke = _invoke_method(declaration)
    if len(constructors) != 1 or invoke is None or len(members) != len(declared) + 2:
        return "it declares more than fields, one constructor and one Invoke method"
    constructor = constructors[0]
    if _modifiers(constructor) & {"static"} or not _inert_constructor(constructor, fields):
        return "its constructor does more than store its arguments"
    method, block, statements = invoke
    if _modifiers(method) & {"static", "virtual", "override", "abstract", "extern", "partial"} or "public" not in _modifiers(method):
        return "its Invoke method is not a plain public instance method"
    returns = method.child_by_field_name("returns")
    parameters = [p for p in method.child_by_field_name("parameters").named_children if p.type == "parameter"]
    if returns is None or _text(returns) != "Task" or not parameters:
        return "its Invoke method does not take an HttpContext and return a Task"
    first = parameters[0]
    if ctor_param_csharp._simple_type(first.child_by_field_name("type")) != "HttpContext":
        return "its Invoke method does not take an HttpContext first"
    gates = [p for p in parameters[1:]]
    if not gates or any(ctor_param_csharp._simple_type(p.child_by_field_name("type")) not in names for p in gates):
        return "its Invoke method takes more than the HttpContext and family types"
    context = _text(first.child_by_field_name("name"))
    gate_names = {_text(p.child_by_field_name("name")) for p in gates}
    # The next delegate: a field stored from a `RequestDelegate` parameter.
    params = constructor.child_by_field_name("parameters")
    delegates = {
        _text(p.child_by_field_name("name"))
        for p in (params.named_children if params is not None else [])
        if p.type == "parameter" and ctor_param_csharp._simple_type(p.child_by_field_name("type")) == "RequestDelegate"
    }
    stored = set()
    for node in _walk(constructor):
        if node.type == "assignment_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "member_access_expression":
                left = left.child_by_field_name("name")
            if left is not None and right is not None and _text(right) in delegates:
                stored.add(_text(left))
    last = statements[-1] if statements else None
    awaited = last.named_children[0] if last is not None and last.type == "expression_statement" and len(last.named_children) == 1 else None
    call = awaited.named_children[0] if awaited is not None and awaited.type == "await_expression" and awaited.named_children else None
    function = call.child_by_field_name("function") if call is not None and call.type == "invocation_expression" else None
    if function is not None and function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        function = function.child_by_field_name("name") if receiver is not None and receiver.type in ("this", "this_expression") else None
    arguments = call.child_by_field_name("arguments") if function is not None else None
    if (
        function is None
        or _text(function) not in stored
        or arguments is None
        or [_text(a) for a in ctor_param_csharp._items(arguments)] != [context]
    ):
        return "its Invoke method does not end by awaiting the next delegate with the context"
    if any(n.type == "identifier" and _text(n) in gate_names and n.parent is not None and n.parent.type != "parameter" for n in _walk(block)):
        return "its Invoke method still reads a family parameter"
    words = [n for n in _walk(block) if n.type == "identifier"]

    def read(name: str) -> bool:
        return sum(1 for n in words if _text(n) == name) > 1

    # Every call the scaffolding makes is a library method's (no method of
    # that name in the repository), on the request's context or a library
    # type: what it computes is about the request, and nothing else here
    # keeps state.
    fields_and_locals = fields | {
        ctor_param_csharp._declarator_name(d) for d in _walk(block) if d.type == "variable_declarator"
    } | {
        _text(n) for n in _walk(block)
        if n.type == "identifier" and n.parent is not None
        and (n.parent.type.endswith("_designation") or n.parent.type == "declaration_expression")
    }
    index = xcs.csharp_index(repo_dir)

    def calls_ok(node: Node) -> bool:
        # Called on a value, a method of that name of yours could only be
        # an extension method; called through a library type's name, it is
        # that type's.
        invoked: set[str] = set()
        for call in (n for n in _walk(node) if n.type == "invocation_expression"):
            function = call.child_by_field_name("function")
            if function is None or function.type != "member_access_expression":
                return False
            name = function.child_by_field_name("name")
            if name is not None and name.type == "generic_name":
                name = name.named_children[0]
            if name is None:
                return False
            root = function.child_by_field_name("expression")
            while root is not None and root.type in (
                "member_access_expression", "invocation_expression", "element_access_expression",
                "parenthesized_expression", "conditional_access_expression",
            ):
                root = root.child_by_field_name("function") if root.type == "invocation_expression" else (
                    root.child_by_field_name("expression") or (root.named_children[0] if root.named_children else None)
                )
            if root is None or root.type not in ("identifier", "predefined_type"):
                return False
            word = _text(root)
            if root.type == "identifier" and word != context and (word in fields_and_locals or index.by_last.get(word)):
                return False
            if root.type == "identifier" and word == context:
                invoked.add(_text(name))
        return not invoked or _repository_methods(
            repo_dir, frozenset(invoked), vendored=("Microsoft.", "System."), extensions_only=True
        ) is None

    scaffolding: list[Node] = []
    ifs: list[str] = []
    for statement in statements[:-1]:
        found = _scaffolding(statement, read, calls_ok)
        if found is None:
            return f"its Invoke method does more than pass the request on ({' '.join(_text(statement).split())[:60]})"
        scaffolding += found
        ifs += [" ".join(_text(n.child_by_field_name("condition")).split()) for n in _walk(statement) if n.type == "if_statement"]
    # The evidence: before this run, that scaffolding fed the gate's check.
    if original is None:
        return "this run did not fold a call in it"
    root = _parse(original.lstrip("\ufeff"), "csharp")
    before = next(
        (
            n for n in _walk(root)
            if n.type == "class_declaration"
            and _text(n.child_by_field_name("name")) == _text(declaration.child_by_field_name("name"))
            and xcs._namespace_of(n) == xcs._namespace_of(declaration)
        ),
        None,
    )
    old = _invoke_method(before) if before is not None else None
    if old is None:
        return "it cannot be found in the file as it was"
    calls = _gate_calls(old[0], gate_names, member)
    if not calls:
        return f"before this run, it did not only call {member} on its family parameters"
    inside = [c.child_by_field_name("arguments") for c in calls]
    for declaration_statement in scaffolding:
        for declarator in _declarators(declaration_statement):
            name = ctor_param_csharp._declarator_name(declarator)
            reads = [
                n for n in _walk(old[1])
                if n.type == "identifier" and _text(n) == name
                and not (n.parent is not None and n.parent.type == "variable_declarator" and n.parent.child_by_field_name("name") == n)
            ]
            if not reads or any(not any(_within(r, a) for a in inside if a is not None) for r in reads):
                return f"before this run, {name} was read outside the gate's call"
    old_ifs = [
        n for n in _walk(old[1])
        if n.type == "if_statement" and any(_within(c, n) for c in calls)
    ]
    held = [" ".join(_text(n.child_by_field_name("condition")).split()) for n in old_ifs]
    if any(condition not in held for condition in ifs):
        return "before this run, an if it keeps did not hold the gate's call"
    return None


def _middlewares(
    wrapper: wi.Wrapper, names: frozenset[str], repo_dir: str, originals: dict[str, str]
) -> list[Target]:
    """Each conventional middleware class that took a family type in its
    ``Invoke`` method and that this run left passing every request on
    (:func:`_middleware`), as a target: the class, its registrations and its
    tests go with the family. One that is not stays, and so does the family
    while it names a family type."""
    word = _word(names)
    found: list[Target] = []
    for path in _text_files(repo_dir):
        if path.suffix.lower() != ".cs":
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if word.search(data) is None or b"HttpContext" not in data or b"Invoke" not in data:
            continue
        resolved = str(path.resolve())
        try:
            file = _read(resolved)
        except (OSError, UnicodeDecodeError):
            continue
        for declaration in (n for n in _walk(file.root) if n.type == "class_declaration"):
            invoke = _invoke_method(declaration)
            if invoke is None:
                continue
            parameters = invoke[0].child_by_field_name("parameters")
            if not any(
                p.type == "parameter" and ctor_param_csharp._simple_type(p.child_by_field_name("type")) in names
                for p in (parameters.named_children if parameters is not None else [])
            ):
                continue
            name = _text(declaration.child_by_field_name("name"))
            reason = _middleware(resolved, declaration, names, wrapper.name, originals.get(resolved), repo_dir)
            if reason is not None:
                raise Kept(_rel(resolved, repo_dir), declaration.start_point[0] + 1, f"middleware {name}: {reason}")
            start, end = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
            found.append(
                Target(name, xcs._namespace_of(declaration), resolved, start + file.offset, end + file.offset,
                       declaration.start_point[0] + 1, "middleware")
            )
    return found


# --- every spelling in the checkout -------------------------------------------


def _text_files(repo_dir: str) -> list[Path]:
    """Every file of the checkout, tracked, untracked and ignored, less
    :data:`_PRUNED` directories."""
    root = Path(source_index.checkout_root(repo_dir))
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--directory", "--no-empty-directory"],
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", "replace").split("\0")
    except (OSError, subprocess.CalledProcessError):
        listed = [""]
    found: set[Path] = set()

    def walk(directory: Path) -> None:
        for current, dirs, files in os.walk(directory):
            dirs[:] = [d for d in dirs if d not in _PRUNED]
            found.update(Path(current) / f for f in files)

    if listed == [""]:
        walk(root)
    for entry in listed:
        if not entry:
            continue
        relative = Path(entry)
        if any(part in _PRUNED for part in relative.parts):
            continue
        path = root / relative
        if entry.endswith("/"):
            walk(path)
        elif path.is_file():
            found.add(path)
    return sorted(found)


def _binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


#: Source files of languages that no .NET build or host reads: outside a
#: .NET project's directory, one spelling a family name is another tool's
#: code (a test fixture, a generator's template text), not configuration.
_FOREIGN_CODE = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".java", ".kt", ".kts", ".rb", ".php",
     ".swift", ".dart", ".rs"}
)


#: Terraform and other HCL files, whose comments (``#``, ``//``, ``/* */``)
#: no tool reads.
_HCL_SUFFIXES = frozenset({".tf", ".tfvars", ".hcl"})
#: A heredoc's opening marker, which ends its line: ``<<EOT`` or ``<<-EOT``.
_HEREDOC = re.compile(rb"<<(-?)\s*([A-Za-z_][\w-]*)\s*$")


def _hcl_comment_lines(data: bytes) -> set[int]:
    """The (1-based) lines of an HCL file that hold nothing but comment: a
    line starting with ``#`` or ``//``, or wholly inside a ``/* */`` that
    starts a line. A heredoc's body is text, never a comment; a line this
    cannot place (a ``/*`` after code) is not taken for one."""
    comments: set[int] = set()
    heredoc: tuple[bool, bytes] | None = None
    block = False
    for number, raw in enumerate(data.split(b"\n"), 1):
        line = raw.rstrip(b"\r")
        stripped = line.strip()
        if heredoc is not None:
            indented, marker = heredoc
            if (stripped if indented else line) == marker:
                heredoc = None
            continue
        if block:
            if b"*/" in line:
                block = False
                if line.split(b"*/", 1)[1].strip():
                    continue
            comments.add(number)
            continue
        if stripped.startswith((b"#", b"//")):
            comments.add(number)
            continue
        if stripped.startswith(b"/*"):
            rest = stripped[2:]
            if b"*/" not in rest:
                block = True
                comments.add(number)
            elif not rest.split(b"*/", 1)[1].strip():
                comments.add(number)
            continue
        if (opened := _HEREDOC.search(line)) is not None:
            heredoc = (opened.group(1) == b"-", opened.group(2))
    return comments


def _dotnet_directories(repo_dir: str) -> frozenset[Path]:
    """Every directory of the checkout holding a C# project file."""
    return xcs._project_dirs(source_index.checkout_root(repo_dir))


def _scan(
    names: frozenset[str], repo_dir: str, residue: Residue, nested: dict[str, frozenset[str]] | None = None
) -> list[str]:
    """The C# files spelling any of ``names``. Every other file that does
    is prose (reported) or keeps the family. Prose is Markdown, and the
    source of another language outside every .NET project's directory.

    ``nested`` maps a name that only private nested types have to their
    outer types' names: outside C# (and its guest files), such a type is
    named only through its outer one (``Outer+On`` to reflection), so a
    bare ``On`` in a workflow's prose is no mention of it."""
    word = _word(names)
    cs: list[str] = []
    projects: frozenset[Path] | None = None
    for path in _text_files(repo_dir):
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise Kept(_rel(str(path), repo_dir), 1, f"could not be read: {exc}") from exc
        if _binary(data) or word.search(data) is None:
            continue
        spelled = str(path.resolve())
        suffix = path.suffix.lower()
        if nested and suffix != ".cs" and not path.name.lower().endswith(_GUESTS):
            skipped = [m for m in word.finditer(data) if not _names_nested(data, m, nested)]
            if skipped:
                data = _blanked(data, skipped)
                if word.search(data) is None:
                    continue
        if suffix == ".cs":
            cs.append(spelled)
        elif suffix in _PROSE_SUFFIXES:
            for match in word.finditer(data):
                line = _line(data, match.start())
                residue.prose.append((spelled, line, _line_text(data, match.start())))
        elif path.name.lower().endswith(_GUESTS):
            raise Kept(_rel(spelled, repo_dir), _line(data, word.search(data).start()), "a .NET guest file names it")
        elif suffix in _HCL_SUFFIXES and {_line(data, m.start()) for m in word.finditer(data)} <= _hcl_comment_lines(data):
            for match in word.finditer(data):
                residue.prose.append((spelled, _line(data, match.start()), _line_text(data, match.start())))
        elif suffix in _FOREIGN_CODE and not any(
            parent in (projects := projects if projects is not None else _dotnet_directories(repo_dir))
            for parent in Path(spelled).parents
        ):
            for match in word.finditer(data):
                residue.prose.append((spelled, _line(data, match.start()), _line_text(data, match.start())))
        else:
            match = word.search(data)
            raise Kept(
                _rel(spelled, repo_dir),
                _line(data, match.start()),
                f"a {suffix or 'suffix-less'} file names {match.group().decode()} (type-name configuration?)",
            )
    return cs


def _names_nested(data: bytes, match: re.Match[bytes], nested: dict[str, frozenset[str]]) -> bool:
    """Whether ``match`` may name a family type: any name but a private
    nested one's, and that one only right after one of its outer types'
    names and a ``.`` or ``+``."""
    name = match.group().decode()
    outers = nested.get(name)
    if outers is None:
        return True
    return _after_outer(data[: match.start()], outers)


def _after_outer(before: bytes, outers: frozenset[str]) -> bool:
    """Whether ``before`` ends with an outer type's name and a ``.`` or
    ``+``, a generic one's arity (``Outer`1+``) allowed."""
    return any(re.search(re.escape(o.encode()) + rb"(?:`\d+)?[.+]\Z", before) for o in outers)


def _private_nested_span(info, repo_dir: str) -> tuple[str, tuple[int, int]] | None:
    """``(resolved path, span)`` of the outer type that declares ``info`` (a
    checkout type) as a PRIVATE nested type, when nothing outside that outer
    can name it: no type around it is ``partial``, and no ``using static``
    of the outer or alias of the nested type is spelled anywhere. ``None``
    otherwise: it may be the name's meaning anywhere."""
    from flag_cleanup import wrapper_csharp as wc

    if "." not in info.chain or info.partial:
        return None
    path = str(Path(info.path).resolve())
    try:
        file = _read(path)
    except (OSError, UnicodeDecodeError):
        return None
    declaration = wc._find_type(file.root, info.chain)
    if declaration is None:
        return None
    words = _modifiers(declaration)
    if "private" not in words or words & {"protected", "internal", "public", "partial"}:
        return None
    name = info.chain.rsplit(".", 1)[-1]
    # The span of the type directly around it, as for a nested target; none
    # when a type around it is `partial`.
    span = _outer_span(
        Target(name, info.namespace, path, declaration.start_byte + file.offset, declaration.end_byte + file.offset,
               declaration.start_point[0] + 1, "sibling", info.chain),
        repo_dir,
    )
    if span is None:
        return None
    # Only the outer's body is the nested type's scope: its attributes, base
    # list, constraints and primary-constructor parameters are outside it.
    outer = next(
        (
            n for n in _walk(file.root)
            if n.type in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")
            and (n.start_byte + file.offset, n.end_byte + file.offset) == span
        ),
        None,
    )
    body = outer.child_by_field_name("body") if outer is not None else None
    if body is None:
        return None
    span = (body.start_byte + file.offset, body.end_byte + file.offset)
    outer_name = info.chain.rsplit(".", 2)[-2]
    reach = re.compile(
        rb"\busing\s+static\s+[\w.:]*\b" + re.escape(outer_name.encode()) + rb"\b"
        rb"|\busing\s+\w+\s*=\s*[\w.:]*\b" + re.escape(outer_name.encode()) + rb"\s*\.\s*" + re.escape(info.chain.rsplit(".", 1)[-1].encode()) + rb"\b"
    )
    for listed in source_index.files(repo_dir, {".cs"}, with_ignored=True):
        try:
            data = Path(listed.resolved).read_bytes()
        except OSError:
            return None
        if reach.search(data):
            return None
    return path, span


def _own_nested_namesake(node: Node) -> bool:
    """Whether a type around ``node`` declares its own private nested type
    of ``node``'s name, which a bare spelling there names."""
    name = _text(node)
    current = node.parent
    while current is not None:
        if current.type in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration"):
            body = current.child_by_field_name("body")
            if body is None or not (body.start_byte <= node.start_byte < body.end_byte):
                current = current.parent
                continue  # its attributes, bases, constraints: outside its scope
            for member in body.named_children if body is not None else []:
                if member.type in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration") and _text(
                    member.child_by_field_name("name") or member
                ) == name:
                    return "private" in _modifiers(member)
        current = current.parent
    return False


def _bare(node: Node) -> bool:
    """A simple name, not the right side of ``A.Name`` or ``A::Name``."""
    parent = node.parent
    if parent is not None and parent.type in ("qualified_name", "member_access_expression", "alias_qualified_name"):
        return parent.child_by_field_name("name") != node
    return True


def _outer_span(target: Target, repo_dir: str) -> tuple[int, int] | None:
    """The span (byte-order mark included) of the type declaration directly
    around the nested ``target``; ``None`` when any type around it is
    ``partial``, whose other parts share its scope."""
    try:
        file = _read(target.path)
    except (OSError, UnicodeDecodeError):
        return None
    best = None
    for node in _walk(file.root):
        if node.type not in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration"):
            continue
        name = node.child_by_field_name("name")
        if name is None or _text(name) == target.name:
            continue
        span = (node.start_byte + file.offset, node.end_byte + file.offset)
        if span[0] < target.start and target.end <= span[1]:
            if "partial" in _modifiers(node):
                return None  # another part, in another file, may name it bare
            if best is None or span[0] >= best[0]:
                best = span
    return best


def _blanked(data: bytes, matches: list[re.Match[bytes]]) -> bytes:
    """``data`` with each of ``matches`` overwritten by spaces, so later
    checks see only the words that may name a family type."""
    out = bytearray(data)
    for match in matches:
        out[match.start() : match.end()] = b" " * (match.end() - match.start())
    return bytes(out)


def _line_text(data: bytes, offset: int) -> str:
    start = data.rfind(b"\n", 0, offset) + 1
    end = data.find(b"\n", offset)
    return " ".join(data[start : end if end != -1 else len(data)].decode("utf-8", "replace").split())


# --- registrations (K3) ------------------------------------------------------


def _statement_of(node: Node) -> Node | None:
    current = node
    while current is not None and current.type != "expression_statement":
        if current.type in ("block", "declaration_list", "compilation_unit"):
            return None
        current = current.parent
    return current


def _call_name(invocation: Node) -> tuple[Node | None, Node | None, Node | None]:
    """``(receiver, name, generic)`` of ``receiver.Name<…>(…)``."""
    function = invocation.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return None, None, None
    receiver = function.child_by_field_name("expression")
    name = function.child_by_field_name("name")
    if name is not None and name.type == "generic_name":
        return receiver, name.named_children[0], name
    return receiver, name, None


def _type_arguments(generic: Node | None) -> list[Node]:
    arguments = next((c for c in generic.named_children if c.type == "type_argument_list"), None) if generic else None
    return list(arguments.named_children) if arguments is not None else []


def _lambda_parameters(node: Node) -> list[str]:
    """The names a lambda binds: ``sp => …`` or ``(sp) => …``."""
    names: list[str] = []
    for child in node.children:
        if child.type == "implicit_parameter":
            names.append(_text(child))
        elif child.type == "parameter_list":
            names += [
                _text(n) for p in child.named_children
                if p.type == "parameter" and (n := p.child_by_field_name("name")) is not None
            ]
    return names


#: Arguments a factory may pass that run no code.
_LITERALS = frozenset(
    {"boolean_literal", "integer_literal", "real_literal", "character_literal", "string_literal", "null_literal"}
)


def _factory(node: Node, names: frozenset[str]) -> bool:
    """``sp => new W(sp.GetRequiredService<X>(), …)``: builds a family type
    from resolved services and literals (``_ => new FixedGate(true)``, a
    pinned fake's kept value) and nothing else."""
    if node.type != "lambda_expression":
        return False
    params = _lambda_parameters(node)
    if len(params) != 1:
        return False
    param = params[0]
    body = node.child_by_field_name("body")
    if body is None or body.type != "object_creation_expression":
        return False
    if ctor_param_csharp._simple_type(body.child_by_field_name("type")) not in names:
        return False
    if body.child_by_field_name("initializer") is not None:
        return False
    arguments = body.child_by_field_name("arguments")
    for argument in ctor_param_csharp._items(arguments) if arguments is not None else []:
        value = ctor_param_csharp._expression(argument)
        if value is not None and value.type in _LITERALS:
            continue
        if value is None or value.type != "invocation_expression":
            return False
        receiver, name, generic = _call_name(value)
        if receiver is None or _text(receiver) != param or name is None or _text(name) not in _RESOLVERS:
            return False
        arguments_of = value.child_by_field_name("arguments")
        if generic is None or (arguments_of is not None and ctor_param_csharp._items(arguments_of)):
            return False
    return True


def _argument_of(node: Node, classes: set[str]) -> bool:
    """Whether ``node`` lies in the arguments of ``new C(…)`` for one of
    ``classes``."""
    current = node.parent
    while current is not None:
        if current.type == "object_creation_expression":
            arguments = current.child_by_field_name("arguments")
            if (
                ctor_param_csharp._simple_type(current.child_by_field_name("type")) in classes
                and arguments is not None
                and _within(node, arguments)
            ):
                return True
        current = current.parent
    return False


def _class_span(node: Node, file: _File) -> tuple[int, int]:
    """The byte span (BOM included) of the type declaration around ``node``."""
    owner = _enclosing(node, ("class_declaration", "struct_declaration", "record_declaration"))
    target = owner if owner is not None else node
    return target.start_byte + file.offset, target.end_byte + file.offset


def _within(node: Node, ancestor: Node | None) -> bool:
    return ancestor is not None and ancestor.start_byte <= node.start_byte and node.end_byte <= ancestor.end_byte


def _family_instance(
    value: Node | None,
    names: frozenset[str],
    shared: frozenset[str] = frozenset(),
    plain: Callable[[Node], bool] | None = None,
) -> str | None:
    """What a registration's instance argument is: ``"new"`` for ``new F()``
    of a family type with no argument and no initializer (building it runs
    no code but the fake's own, which goes), or of a ``shared`` fake (one
    that stays for another gate: its registration for this family's
    interface goes, and building it ran only a test fake's code), the
    field's name for a bare ``X`` or ``this.X`` (deleted only with that
    field, see :func:`_fake_fields`), else ``None``."""
    if value is None:
        return None
    if value.type == "object_creation_expression":
        arguments = value.child_by_field_name("arguments")
        if (
            ctor_param_csharp._simple_type(value.child_by_field_name("type")) in names | shared
            and value.child_by_field_name("initializer") is None
            and (
                arguments is None
                or not ctor_param_csharp._items(arguments)
                # `new Fake(enabled: true)`: a constructor that only stores
                # inert arguments runs nothing the fake's deletion keeps.
                or (plain is not None and plain(value))
            )
        ):
            return "new"
        return None
    if value.type == "member_access_expression":
        receiver = value.child_by_field_name("expression")
        if receiver is None or receiver.type not in ("this", "this_expression"):
            return None
        value = value.child_by_field_name("name")
    return _text(value) if value is not None and value.type == "identifier" else None


#: ``services.RemoveAll<T>()``, ``services.AddSingleton(instance)`` and the
#: like, as a registration helper's body may spell them.
_HELPER_CALLS = re.compile(r"(?:Try)?Add(?:Scoped|Singleton|Transient)|RemoveAll")


def _registration_helper(invocation: Node) -> bool:
    """Whether ``Helper<T>(services, instance)`` calls a private generic
    method of the enclosing type whose body only registers: each statement
    ``services.RemoveAll<T>()`` or ``services.AddX(instance)`` /
    ``services.AddX<T>(instance)`` on its own two parameters. Calling it
    with family types and a family instance registers nothing else."""
    function = invocation.child_by_field_name("function")
    if function is None or function.type != "generic_name":
        return False
    method_name = _text(function.named_children[0])
    owner = _enclosing(invocation, ("class_declaration", "struct_declaration", "record_declaration"))
    body = owner.child_by_field_name("body") if owner is not None else None
    declared = [
        m for m in (body.named_children if body is not None else [])
        if (n := m.child_by_field_name("name")) is not None and _text(n) == method_name
    ]
    if owner is None or "partial" in _modifiers(owner) or len(declared) != 1:
        return False
    method = declared[0]
    if method.type != "method_declaration" or _modifiers(method) & {"public", "internal", "protected", "virtual", "override", "abstract", "extern", "partial"}:
        return False
    if any(c.type == "attribute_list" for c in method.children):
        return False
    type_parameters = next((c for c in method.children if c.type == "type_parameter_list"), None)
    parameters = method.child_by_field_name("parameters")
    listed = [p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"]
    typed = [t for t in (type_parameters.named_children if type_parameters is not None else []) if t.type == "type_parameter"]
    if len(typed) != 1 or len(listed) != 2:
        return False
    t_name = _text(typed[0]).strip()
    services = listed[0].child_by_field_name("name")
    instance = listed[1].child_by_field_name("name")
    instance_type = listed[1].child_by_field_name("type")
    if services is None or instance is None or instance_type is None or _text(instance_type) != t_name:
        return False
    block = method.child_by_field_name("body")
    if block is None or block.type != "block":
        return False
    statements = [c for c in block.named_children if c.type != "comment"]
    if not statements:
        return False
    for statement in statements:
        call = statement.named_children[0] if statement.type == "expression_statement" and len(statement.named_children) == 1 else None
        if call is None or call.type != "invocation_expression":
            return False
        receiver, name, generic = _call_name(call)
        arguments = call.child_by_field_name("arguments")
        items = ctor_param_csharp._items(arguments) if arguments is not None else []
        if receiver is None or _text(receiver) != _text(services) or name is None or not _HELPER_CALLS.fullmatch(_text(name)):
            return False
        if generic is not None and [_text(t) for t in _type_arguments(generic)] != [t_name]:
            return False
        if _text(name) == "RemoveAll":
            if generic is None or items:
                return False
        elif [_text(i) for i in items] != [_text(instance)]:
            return False
    return True


def _registration(
    node: Node,
    names: frozenset[str],
    shared: frozenset[str] = frozenset(),
    plain: Callable[[Node], bool] | None = None,
) -> tuple[Node, str, str | None] | str | None:
    """The registration statement a spelling names a registered type in,
    with its text and the field it registers as the instance (which must go
    too), or why it is not one this pass may delete; ``None`` when the
    spelling is not what a registration registers (it may still lie inside
    something else this pass deletes)."""
    statement = _statement_of(node)
    if statement is None or len(statement.named_children) != 1:
        return None
    invocation = statement.named_children[0]
    if invocation.type != "invocation_expression":
        return None
    function = invocation.child_by_field_name("function")
    if function is not None and function.type == "generic_name":
        # `Helper<I>(services, new Fake())`: a test host's own registration helper.
        arguments = invocation.child_by_field_name("arguments")
        values = [ctor_param_csharp._expression(a) for a in (ctor_param_csharp._items(arguments) if arguments is not None else [])]
        text = " ".join(_text(statement).split())
        if not _within(node, invocation):
            return None
        if (
            all(ctor_param_csharp._simple_type(t) in names for t in _type_arguments(function))
            and len(values) == 2
            and values[0] is not None
            and values[0].type == "identifier"
            and (instance := _family_instance(values[1], names, shared, plain)) is not None
            and statement.parent is not None
            and statement.parent.type == "block"
            and _registration_helper(invocation)
        ):
            return statement, text, None if instance == "new" else instance
        return None
    receiver, name, generic = _call_name(invocation)
    if name is None:
        return None
    method = _text(name)
    arguments = invocation.child_by_field_name("arguments")
    items = ctor_param_csharp._items(arguments) if arguments is not None else []
    values = [ctor_param_csharp._expression(a) for a in items]
    in_types = _within(node, generic)
    in_value = next((v for v in values if v is not None and _within(node, v)), None)
    replacing = method == "Replace" and generic is None
    middleware = method == "UseMiddleware" and generic is not None and not items
    if not _REGISTRATIONS.fullmatch(method) and not replacing and not middleware:
        return None
    if not in_types and in_value is None:
        return None
    if in_value is not None and not in_types:
        typed = in_value.type == "typeof_expression" and generic is None
        if not (typed or replacing or _factory(in_value, names) or in_value.type == "lambda_expression"):
            return None
    text = " ".join(_text(statement).split())
    if receiver is None or receiver.type != "identifier":
        return f"a registration this pass cannot read ({text[:60]})"
    if statement.parent is None or statement.parent.type not in ("block", "global_statement"):
        return f"a registration outside a block ({text[:60]})"
    if replacing:
        inner = values[0] if len(values) == 1 else None
        if inner is not None and inner.type == "invocation_expression":
            inner_receiver, inner_name, inner_generic = _call_name(inner)
            inner_arguments = inner.child_by_field_name("arguments")
            if (
                inner_receiver is not None
                and _text(inner_receiver) == "ServiceDescriptor"
                and inner_name is not None
                and _text(inner_name) in _DESCRIPTORS
                and inner_generic is not None
                and all(ctor_param_csharp._simple_type(t) in names for t in _type_arguments(inner_generic))
                and inner_arguments is not None
                and not ctor_param_csharp._items(inner_arguments)
            ):
                return statement, text, None
        return f"a replacement this pass cannot read ({text[:60]})"
    if generic is not None:
        type_arguments = _type_arguments(generic)
        if not type_arguments or not all(ctor_param_csharp._simple_type(t) in names for t in type_arguments):
            return f"a registration naming a type this run keeps ({text[:60]})"
        keyed = "Keyed" in method
        rest = values[1:] if keyed else values
        if keyed and (not values or values[0] is None or not ctor_param_csharp._inert(values[0])):
            return f"a keyed registration whose key may do work ({text[:60]})"
        instance = _family_instance(rest[0], names, plain=plain) if len(rest) == 1 and not keyed else None
        if instance is not None:
            return statement, text, None if instance == "new" else instance
        if len(rest) > 1 or (rest and (rest[0] is None or not _factory(rest[0], names))):
            return f"a registration with arguments this pass cannot read ({text[:60]})"
        return statement, text, None
    if values and all(
        v is not None
        and v.type == "typeof_expression"
        and ctor_param_csharp._simple_type(next(iter(v.named_children), None)) in names
        for v in values
    ):
        return statement, text, None
    return f"a registration this pass cannot read ({text[:60]})"


# --- assembly scans ------------------------------------------------------------


def _lambda_body(call: Node) -> tuple[str, Node] | None:
    arguments = call.child_by_field_name("arguments")
    items = ctor_param_csharp._items(arguments) if arguments is not None else []
    if len(items) != 1:
        return None
    value = ctor_param_csharp._expression(items[0])
    if value is None or value.type != "lambda_expression":
        return None
    params = _lambda_parameters(value)
    body = value.child_by_field_name("body")
    if len(params) != 1 or body is None:
        return None
    return params[0], body


def _conjuncts(node: Node) -> Iterator[Node]:
    if node.type == "parenthesized_expression" and node.named_children:
        yield from _conjuncts(node.named_children[0])
        return
    operator = node.child_by_field_name("operator")
    if node.type == "binary_expression" and operator is not None and _text(operator) == "&&":
        for side in ("left", "right"):
            child = node.child_by_field_name(side)
            if child is not None:
                yield from _conjuncts(child)
        return
    yield node


def _supertype_test(term: Node, param: str, names: frozenset[str]) -> bool:
    """``typeof(X).IsAssignableFrom(t)``, ``t.IsAssignableTo(typeof(X))`` or
    ``t.IsSubclassOf(typeof(X))`` with ``X`` neither a family type nor
    ``object``: a family type's only supertype is the family interface."""
    if term.type != "invocation_expression":
        return False
    receiver, name, _ = _call_name(term)
    arguments = term.child_by_field_name("arguments")
    items = ctor_param_csharp._items(arguments) if arguments is not None else []
    if receiver is None or name is None or _text(name) not in _SUPERTYPE_TESTS or len(items) != 1:
        return False
    value = ctor_param_csharp._expression(items[0])
    typed, other = (receiver, value) if _text(name) == "IsAssignableFrom" else (value, receiver)
    if other is None or other.type != "identifier" or _text(other) != param:
        return False
    if typed is None or typed.type != "typeof_expression":
        return False
    tested = next((c for c in typed.named_children), None)
    if tested is None:
        return False
    spelled = _text(tested)
    if tested.type == "generic_name":
        simple = _text(tested.named_children[0])
    else:
        simple = ctor_param_csharp._simple_type(tested) or spelled
    return spelled not in _OBJECT_NAMES and simple not in names


#: A namespace literal a culture-sensitive ``StartsWith`` compares like an
#: ordinal one: identifier characters and dots only.
_PLAIN_NAMESPACE = re.compile(r"[A-Za-z0-9_.]+")
#: A namespace spelled exactly as ``Type.Namespace`` reads at run time: plain
#: ASCII identifier words and dots, no verbatim ``@`` and no escape.
_NAMESPACE_SPELLING = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)?")
_ORDINAL = frozenset({"StringComparison.Ordinal", "System.StringComparison.Ordinal", "global::System.StringComparison.Ordinal"})


def _plain_literal(node: Node | None) -> str | None:
    """The value of a regular string literal with no escape sequence."""
    if node is None or node.type != "string_literal":
        return None
    text = _text(node)
    if len(text) < 2 or not text.startswith('"') or not text.endswith('"') or "\\" in text:
        return None
    return text[1:-1]


def _namespace_test(term: Node, param: str, namespaces: tuple[str, ...]) -> bool:
    """``t.Namespace == "N"`` (either side), or ``t.Namespace.StartsWith("P")``
    (with ``StringComparison.Ordinal``, or a literal of identifier
    characters and dots), where no family type's namespace is ``N`` or
    starts with ``P`` as a string. ``==`` on strings is ordinal; a family
    type in the global namespace has a null ``Namespace``, which ``==``
    rejects and ``StartsWith`` throws on, so it refuses that form. A
    namespace is compared as its source spells it, so one spelled other than
    as plain ASCII words (a verbatim ``@``, an escape, a formatting
    character) refuses every form."""

    def is_namespace(node: Node | None) -> bool:
        if node is None or node.type != "member_access_expression":
            return False
        receiver = node.child_by_field_name("expression")
        name = node.child_by_field_name("name")
        return (
            receiver is not None and receiver.type == "identifier" and _text(receiver) == param
            and name is not None and name.type == "identifier" and _text(name) == "Namespace"
        )

    if any(_NAMESPACE_SPELLING.fullmatch(n) is None for n in namespaces):
        return False  # `@App.Gates`, `\u0047`, a formatting character: not the run-time name as written
    operator = term.child_by_field_name("operator")
    if term.type == "binary_expression" and operator is not None and _text(operator) == "==":
        left, right = term.child_by_field_name("left"), term.child_by_field_name("right")
        literal = _plain_literal(right) if is_namespace(left) else _plain_literal(left) if is_namespace(right) else None
        return literal is not None and literal not in namespaces
    if term.type != "invocation_expression":
        return False
    receiver, name, generic = _call_name(term)
    if generic is not None or name is None or _text(name) != "StartsWith" or not is_namespace(receiver):
        return False
    arguments = term.child_by_field_name("arguments")
    items = ctor_param_csharp._items(arguments) if arguments is not None else []
    if not 1 <= len(items) <= 2 or any(i.child_by_field_name("name") is not None for i in items):
        return False
    prefix = _plain_literal(ctor_param_csharp._expression(items[0]))
    if prefix is None or not prefix or any(not n for n in namespaces):
        return False
    if len(items) == 2:
        comparison = ctor_param_csharp._expression(items[1])
        if comparison is None or _text(comparison) not in _ORDINAL:
            return False
    elif _PLAIN_NAMESPACE.fullmatch(prefix) is None or not all(n.isascii() for n in namespaces):
        return False
    return not any(n.startswith(prefix) for n in namespaces)


#: ``Type`` properties a guard before the interface test may read: none throws.
_SAFE_TYPE_FLAGS = frozenset({"IsGenericType", "IsConstructedGenericType", "IsInterface", "IsPublic"})
_GENERIC_GUARDS = frozenset({"IsGenericType", "IsConstructedGenericType"})


def _implemented_names(repo_dir: str, targets: list[Target]) -> frozenset[str] | None:
    """The simple names of every type a deleted type derives from or
    implements: what ``GetInterfaces()`` on one can return. Each base is
    bound the way the compiler binds it from the file declaring it
    (``wrapper_csharp._supertypes_of``), and followed up its own bases.
    ``None`` when that is not all there is: a target the index does not hold
    once, or one that is ``partial`` (a source generator may add a part with
    more interfaces), a base that may be a library type or is ``partial``,
    or a chain a file not parsed whole may hold. Two things are known
    without a declaration to read: a record (class or struct) adds the
    ``IEquatable<T>`` the compiler gives it, unspelled; and the runtime's
    ``IDisposable`` and ``IAsyncDisposable``, which extend no interface,
    spelled where nothing in the checkout can mean another type by the name
    (``wrapper_csharp._known_library_interface``), add their own name. Any
    other library base still makes it ``None``."""
    from flag_cleanup import wrapper_csharp as wc

    index = xcs.csharp_index(repo_dir)
    readers = wc._Readers(repo_dir)
    names: set[str] = set()
    for target in targets:
        infos = index.by_full.get(target.full, ())
        if len(infos) != 1 or infos[0].partial or infos[0].generic:
            return None
        declarations = [(infos[0], _declaration_of(infos[0], readers))]
        supertypes = (
            wc._supertypes_of(readers, infos[0].path, declarations[0][1]) if declarations[0][1] is not None else None
        )
        if supertypes is None:
            return None
        known = [info for info in supertypes if _known_leaf_interface(info)]
        declarations += [(info, _declaration_of(info, readers)) for info in supertypes if info not in known]
        for info, declaration in declarations:
            if declaration is None or info.partial or "partial" in _modifiers(declaration):
                return None
            if declaration.type in ("record_declaration", "record_struct_declaration"):
                names.add("IEquatable")
        names |= {info.chain.rsplit(".", 1)[-1] for info in supertypes}
    if index.chain_may_be_unparsed(names):
        return None
    return frozenset(names)


def _known_leaf_interface(info) -> bool:
    """A base ``wrapper_csharp._known_library_interface`` stood in for: the
    runtime's ``IDisposable``/``IAsyncDisposable``, which no checkout file
    declares."""
    from flag_cleanup import wrapper_csharp as wc

    return not info.path and info.namespace == "System" and info.chain in wc._KNOWN_INTERFACES and not info.supertypes


def _declaration_of(info, readers) -> Node | None:
    """The type declaration a checkout index entry stands for."""
    from flag_cleanup import wrapper_csharp as wc

    reader = readers.get(info.path)
    return wc._find_type(reader.root, info.chain) if reader is not None else None


def _member_call(node: Node | None, param: str, member: str) -> bool:
    """``param.member()`` with no arguments."""
    if node is None or node.type != "invocation_expression":
        return False
    receiver, name, generic = _call_name(node)
    arguments = node.child_by_field_name("arguments")
    return (
        generic is None and receiver is not None and receiver.type == "identifier" and _text(receiver) == param
        and name is not None and _text(name) == member
        and arguments is not None and not ctor_param_csharp._items(arguments)
    )


def _flag_read(node: Node, param: str) -> str | None:
    """``F`` in ``param.F``."""
    if node.type != "member_access_expression":
        return None
    receiver, name = node.child_by_field_name("expression"), node.child_by_field_name("name")
    if receiver is None or receiver.type != "identifier" or _text(receiver) != param or name is None:
        return None
    return _text(name) if name.type == "identifier" else None


def _definition_tests(node: Node, param: str) -> list[str] | None:
    """The simple names ``X`` of ``param.GetGenericTypeDefinition() ==
    typeof(X<…>)`` (either side), or of each disjunct of a ``||`` of them;
    ``None`` for anything else."""
    if node.type == "parenthesized_expression" and len(node.named_children) == 1:
        return _definition_tests(node.named_children[0], param)
    if node.type != "binary_expression" or (operator := node.child_by_field_name("operator")) is None:
        return None
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None:
        return None
    if _text(operator) == "||":
        a, b = _definition_tests(left, param), _definition_tests(right, param)
        return a + b if a is not None and b is not None else None
    if _text(operator) != "==":
        return None
    call, typed = (left, right) if left.type == "invocation_expression" else (right, left)
    if not _member_call(call, param, "GetGenericTypeDefinition") or typed.type != "typeof_expression":
        return None
    tested = next((c for c in typed.named_children), None)
    if tested is not None and tested.type == "qualified_name":
        tested = tested.child_by_field_name("name")
    if tested is None or tested.type != "generic_name" or not tested.named_children:
        return None
    return [_text(tested.named_children[0]).removeprefix("@")]


def _interface_test(term: Node, param: str, implemented: frozenset[str] | None, names: frozenset[str]) -> bool:
    """``t.GetInterfaces().Any(i => …)`` whose conjunction is safe guards
    (``i.IsGenericType`` among them) and then a generic-definition test
    (:func:`_definition_tests`) against generic types no deleted type
    implements, by its base lists (:func:`_implemented_names`). For a
    deleted type the guard is false, or the test is, so it is never
    found."""
    if implemented is None or term.type != "invocation_expression":
        return False
    receiver, name, generic = _call_name(term)
    if generic is not None or name is None or _text(name) != "Any" or not _member_call(receiver, param, "GetInterfaces"):
        return False
    found = _lambda_body(term)
    if found is None:
        return False
    inner, body = found
    guarded = False
    for conjunct in _conjuncts(body):
        flag = _flag_read(conjunct, inner)
        if flag is not None and flag in _SAFE_TYPE_FLAGS:
            guarded = guarded or flag in _GENERIC_GUARDS
            continue
        tested = _definition_tests(conjunct, inner)
        return guarded and tested is not None and not any(x in implemented or x in names for x in tested)
    return False


def _scan_filtered(
    scan: Node,
    names: frozenset[str],
    namespaces: tuple[str, ...] = (),
    implemented: frozenset[str] | None = None,
) -> bool:
    """Whether what an assembly scan finds provably never held a family
    type: its next step is a ``Where`` whose condition is a conjunction
    with a supertype test against another type, or whose FIRST conjunct
    tests the namespace against a literal no family type's namespace
    matches (:func:`_namespace_test`; first, so nothing before it runs on a
    family type) or tests the interfaces it implements against generic ones
    no family type implements (:func:`_interface_test`), or a ``SelectMany`` over the members a family type does
    not declare (``DeclaredOnly`` methods, properties, events or nested
    types)."""
    holder = scan.parent
    if holder is not None and holder.type == "member_access_expression" and holder.parent is not None:
        call = holder.parent
    else:
        return False
    if call.type != "invocation_expression":
        return False
    _, name, _ = _call_name(call)
    if name is None:
        return False
    found = _lambda_body(call)
    if found is None:
        return False
    param, body = found
    if _text(name) == "Where":
        terms = list(_conjuncts(body))
        return any(_supertype_test(term, param, names) for term in terms) or (
            bool(terms)
            and (_namespace_test(terms[0], param, namespaces) or _interface_test(terms[0], param, implemented, names))
        )
    if _text(name) == "SelectMany" and body.type == "invocation_expression":
        receiver, member, _ = _call_name(body)
        return (
            receiver is not None
            and _text(receiver) == param
            and member is not None
            and _text(member) in _MEMBER_LISTS
            and "DeclaredOnly" in _text(body)
        )
    return False


def _assembly_scans(repo_dir: str, targets: list[Target], names: frozenset[str]) -> None:
    """Raise :class:`Kept` for a type enumeration, in a file that can reach
    a family type, whose filter is not provably blind to the family."""
    from flag_cleanup import csharp_family

    projects_all = xcs._project_dirs(repo_dir)
    homes = [csharp_family._enclosing(t.path, projects_all, repo_dir) for t in targets]
    # `reaches` reads only these two facts of a family.
    family = types.SimpleNamespace(
        projects=frozenset(p for home in homes for p in home),
        homeless=any(not home for home in homes),
    )
    namespaces = tuple(t.namespace for t in targets)
    # `Any` must be LINQ's: a checkout extension of the name could bind instead.
    from flag_cleanup import wrapper_csharp

    implemented = None if wrapper_csharp._checkout_extension(repo_dir, "Any") else _implemented_names(repo_dir, targets)
    needle = re.compile(rb"\b(?:GetTypes|GetExportedTypes|DefinedTypes|ExportedTypes|Scan|AddClasses|RegisterAssemblyTypes|FromAssembl\w*|FromApplicationDependencies)\b")
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            data = source.path.read_bytes()
        except OSError as exc:
            raise Kept(_rel(str(source.path), repo_dir), 1, f"could not be read: {exc}") from exc
        if needle.search(data) is None or not csharp_family.reaches(repo_dir, source.resolved, family):
            continue
        offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
        root = _parse(data[offset:].decode("utf-8", "replace"), "csharp")
        for node in _walk(root):
            if node.type != "member_access_expression":
                continue
            name = node.child_by_field_name("name")
            if name is None:
                continue
            spelled = _text(name.named_children[0] if name.type == "generic_name" else name)
            if _SCRUTOR.fullmatch(spelled):
                raise Kept(
                    _rel(source.resolved, repo_dir), node.start_point[0] + 1,
                    f"an assembly scan registers types by convention ({spelled})",
                )
            scan = None
            if spelled in _SCANS and node.parent is not None and node.parent.type == "invocation_expression":
                scan = node.parent
            elif spelled in _SCAN_PROPERTIES and (node.parent is None or node.parent.type != "invocation_expression"):
                scan = node
            if scan is not None and not _scan_filtered(scan, names, namespaces, implemented):
                raise Kept(
                    _rel(source.resolved, repo_dir), node.start_point[0] + 1,
                    f"an assembly scan ({spelled}) whose filter cannot be proven blind to the family",
                )


# --- the proof ---------------------------------------------------------------


def _inside(spans: Iterable[tuple[int, int]], start: int) -> bool:
    return any(s <= start < e for s, e in spans)


@dataclass(frozen=True)
class _Mention:
    """A spelling in a comment or a string, judged once the deletions are
    known: inside one it goes with it."""

    path: str
    #: Byte offset, byte-order mark included.
    at: int
    line: int
    #: ``prose``, ``cref``, ``inheritdoc`` or ``string``.
    kind: str
    text: str
    #: For a cref inside a self-closing ``<see>``/``<seealso>`` naming a
    #: dotted target: ``(tag, None)``, the ``<see cref/>`` whose sentence
    #: goes (:mod:`cs_doc_crefs`).
    rewrite: tuple[bytes, bytes | None] | None = None


def _mentions(
    file: _File,
    word: re.Pattern[bytes],
    fulls: frozenset[str],
    hidden: Callable[[bytes, int, re.Match[bytes], str], bool] | None = None,
) -> list[_Mention]:
    """Each mention inside a comment or a string literal. ``hidden`` says a
    match cannot name a family type there (a private nested one's bare name
    outside its outer class): such a match is blanked first."""
    found: list[_Mention] = []
    for node in _walk(file.root):
        start = node.start_byte + file.offset
        text = node.text
        if hidden is not None and node.type in ("comment", *_STRINGS):
            skipped = [m for m in word.finditer(text) if hidden(text, start, m, node.type)]
            if skipped:
                text = _blanked(text, skipped)
        if node.type == "comment":
            claimed: list[tuple[int, int]] = []
            for match in _INHERITDOC.finditer(text):
                if word.search(match.group(1)):
                    found.append(_Mention(file.path, start + match.start(), node.start_point[0] + _line(text, match.start()),
                                          "inheritdoc", match.group(0).decode("utf-8", "replace")))
                    claimed.append(match.span())
            for match in _CREF.finditer(text):
                if word.search(match.group(1)) and not _inside(claimed, match.start()):
                    target = match.group(1).decode("utf-8", "replace")
                    tag = next(
                        (m for m in _SEE.finditer(text) if m.start() <= match.start() and match.end() <= m.end()),
                        None,
                    )
                    rewrite = None
                    if tag is not None and _CREF_TARGET.fullmatch(target):
                        rewrite = (tag.group(0), None)  # deleted: it names a type that goes
                    found.append(_Mention(file.path, start + match.start(), node.start_point[0] + _line(text, match.start()),
                                          "cref", target, rewrite))
                    claimed.append(tag.span() if tag is not None else match.span())
            for match in word.finditer(text):
                if _inside(claimed, match.start()):
                    continue
                found.append(_Mention(file.path, start + match.start(), node.start_point[0] + _line(text, match.start()),
                                      "prose", _line_text(file.data, start + match.start())))
        elif node.type in _STRINGS:
            if word.search(text) or any(f.encode() in text for f in fulls):
                found.append(_Mention(file.path, start, node.start_point[0] + 1, "string", _text(node)[:60]))
    return found


def _spellings(file: _File, names: frozenset[str]) -> list[Node]:
    return [n for n in _walk(file.root) if n.type == "identifier" and _text(n) in names]


def _fake_field(node: Node, names: frozenset[str]) -> tuple[Node, str] | None:
    """``(field declaration, name)`` when the spelling ``node`` is the type
    of a field declaring one variable, with no attribute, initialized by
    nothing, ``new()`` or ``new F()`` (no argument, no initializer)."""
    spelled = _type_position(node)
    declaration = spelled.parent
    if declaration is not None and declaration.type == "property_declaration" and declaration.child_by_field_name("type") == spelled:
        return _fake_property(declaration, names)
    if declaration is None or declaration.type != "variable_declaration" or declaration.child_by_field_name("type") != spelled:
        return None
    field = declaration.parent
    if field is None or field.type != "field_declaration" or any(c.type == "attribute_list" for c in field.children):
        return None
    if _modifiers(field) & {"static", "const", "volatile"}:
        return None
    declarators = _declarators(declaration)
    if len(declarators) != 1:
        return None
    name = ctor_param_csharp._declarator_name(declarators[0])
    value = _initial_value(declarators[0])
    if value is not None:
        arguments = value.child_by_field_name("arguments") if value.type.endswith("object_creation_expression") else None
        if value.type == "implicit_object_creation_expression":
            if value.child_by_field_name("initializer") is not None or any(c.type == "initializer_expression" for c in value.children):
                return None
            if arguments is not None and ctor_param_csharp._items(arguments):
                return None
        elif _family_instance(value, names) != "new":
            return None
    return (field, name) if name is not None else None


def _fake_property(prop: Node, names: frozenset[str]) -> tuple[Node, str] | None:
    """``(property, name)`` for an auto-property (``{ get; }`` or ``{ get;
    set; }``, no accessor body, no attribute, not static) whose initializer
    is nothing, ``new()`` or ``new F(…)`` of a family fake whose arguments
    are literals: what :func:`_fake_field` takes for a field."""
    if any(c.type == "attribute_list" for c in prop.children) or _modifiers(prop) & {"static", "abstract", "virtual", "override"}:
        return None
    accessors = prop.child_by_field_name("accessors") or _child_of(prop, "accessor_list")
    if accessors is None or any(
        c.type == "accessor_declaration" and (c.child_by_field_name("body") is not None or any(x.type in ("block", "arrow_expression_clause") for x in c.children))
        for c in accessors.named_children
    ):
        return None
    value = prop.child_by_field_name("value")
    if value is not None and value.type == "arrow_expression_clause":
        return None
    if value is not None:
        if value.type == "implicit_object_creation_expression":
            if value.child_by_field_name("initializer") is not None or any(c.type == "initializer_expression" for c in value.children):
                return None
            arguments = value.child_by_field_name("arguments")
            if arguments is not None and any(
                (e := ctor_param_csharp._expression(a)) is None or e.type not in _LITERALS for a in ctor_param_csharp._items(arguments)
            ):
                return None
        elif value.type != "object_creation_expression" or ctor_param_csharp._simple_type(value.child_by_field_name("type")) not in names:
            return None
    name = prop.child_by_field_name("name")
    return (prop, _text(name)) if name is not None else None


def _visible_in(field: Node) -> Node | None:
    """The type declaration every use of ``field`` must lie in: its class
    when it is private, else the type a private nested class of it is
    nested in; ``None`` when code elsewhere may see it, or a type on the
    way is ``partial`` (another part, in another file, may use it)."""
    owner = _enclosing(field, _TYPE_DECLARATIONS)
    if owner is None or "partial" in _modifiers(owner):
        return None
    if not _modifiers(field) & {"public", "internal", "protected"}:
        return owner
    from flag_cleanup import wrapper_csharp

    if wrapper_csharp._top_level(owner) or _modifiers(owner) & {"public", "internal", "protected", "file"}:
        return None
    outer = _enclosing(owner, _TYPE_DECLARATIONS)
    return outer if outer is not None and "partial" not in _modifiers(outer) else None


def _fake_fields(
    fields: list[tuple[str, Node, Node, str]], files: dict[str, _File], residue: Residue, repo_dir: str
) -> dict[tuple[str, int], tuple[str, str]]:
    """Delete each test project field holding a family type (see
    :func:`_fake_field`) whose every use, where it can be seen
    (:func:`_visible_in`), lies inside a span this pass deletes; a
    ``<see cref="…"/>`` naming it goes with its sentence. Returns ``(path, spelling
    start) -> (path, field name)`` for each one deleted."""
    from flag_cleanup import wrapper_csharp

    gone: dict[tuple[str, int], tuple[str, str]] = {}
    for path, node, field, name in fields:
        file = files[path]
        if wrapper_csharp._test_project(path, repo_dir) is not True:
            continue
        scope = _visible_in(field)
        if scope is None:
            # Seen from outside its class, but spelled nowhere outside it.
            owner = _enclosing(field, _TYPE_DECLARATIONS)
            if (
                owner is not None
                and "partial" not in _modifiers(owner)
                and not _named_elsewhere(name, path, (owner.start_byte + file.offset, owner.end_byte + file.offset), repo_dir)
            ):
                scope = owner
        if scope is None:
            continue
        spans = [(s, e) for s, e, _ in residue.spans.get(path, [])]
        if field.type == "property_declaration":
            own = field.child_by_field_name("name")
        else:
            own = _declarators(_child_of(field, "variable_declaration"))[0].child_by_field_name("name")
        uses = [n for n in _walk(scope) if n.type == "identifier" and _text(n) == name and n != own]
        if any(not _inside(spans, n.start_byte + file.offset) for n in uses):
            continue
        rewrites: list[tuple[bytes, bytes | None]] = []
        owner = _enclosing(field, _TYPE_DECLARATIONS)
        owner_name = _text(owner.child_by_field_name("name")) if owner is not None else ""
        targets = {name.encode(), f"{owner_name}.{name}".encode()}
        clean = True
        for comment in (n for n in _walk(scope) if n.type == "comment"):
            for match in _CREF.finditer(comment.text):
                if match.group(1) not in targets:
                    continue
                tag = next((m for m in _SEE.finditer(comment.text) if m.start() <= match.start() and match.end() <= m.end()), None)
                if tag is None:
                    clean = False
                    break
                rewrites.append((tag.group(0), None))  # deleted with its sentence
        if not clean:
            continue
        start, end = ctor_param_csharp.declaration_span(field, file.data[file.offset :])
        residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "member"))
        residue.rows.append((path, field.start_point[0] + 1, f"field {owner_name}.{name}"))
        for rewrite in dict.fromkeys(rewrites):
            residue.rewrites.setdefault(path, []).append(rewrite)
            residue.prose.append((path, field.start_point[0] + 1, _deleted_cref(rewrite[0], "member")))
        gone[(path, node.start_byte)] = (path, name)
    return gone


def _child_of(node: Node, kind: str) -> Node | None:
    return next((c for c in node.named_children if c.type == kind), None)


def _constructor_parameter(node: Node) -> tuple[Node, Node] | None:
    """``(class, parameter)`` when ``node`` is the type of an explicit
    constructor's parameter."""
    current = node
    while current.parent is not None and current.parent.type in ("qualified_name", "alias_qualified_name", "nullable_type"):
        current = current.parent
    parameter = current.parent
    if parameter is None or parameter.type != "parameter" or parameter.child_by_field_name("type") != current:
        return None
    constructor = parameter.parent.parent if parameter.parent is not None else None
    if constructor is None or constructor.type != "constructor_declaration":
        return None
    body = constructor.parent
    declaration = body.parent if body is not None else None
    if declaration is None or declaration.type not in _TYPE_DECLARATIONS:
        return None
    return declaration, parameter


def _fake_local(
    node: Node, names: frozenset[str], shared: frozenset[str], plain: Callable[[Node], bool]
) -> tuple[Node, str] | None:
    """``(statement, name)`` when the spelling ``node`` lies in a local
    declaration statement in a block that declares one variable, built as a
    family fake by a construction that runs nothing but the fake's own code
    (:func:`_family_instance`)."""
    statement = _enclosing(node, ("local_declaration_statement",))
    if statement is None or statement.parent is None or statement.parent.type != "block":
        return None
    if any(c.type in ("modifier", "attribute_list") for c in statement.children):
        return None  # `using var`, `const`, `await using`
    if any(c.type in ("using", "await") for c in statement.children):
        return None
    declarators = _declarators(statement)
    if len(declarators) != 1:
        return None
    declaration = next((c for c in statement.named_children if c.type == "variable_declaration"), None)
    value = _initial_value(declarators[0])
    name = ctor_param_csharp._declarator_name(declarators[0])
    if declaration is None or value is None or name is None or not _within(node, declaration):
        return None
    if value.type == "implicit_object_creation_expression":
        type_node = declaration.child_by_field_name("type")
        if ctor_param_csharp._simple_type(type_node) not in names:
            return None
        if value.child_by_field_name("initializer") is not None or any(c.type == "initializer_expression" for c in value.children):
            return None
        arguments = value.child_by_field_name("arguments")
        built = arguments is None or not ctor_param_csharp._items(arguments) or plain(value)
        return (statement, name) if built else None
    return (statement, name) if _family_instance(value, names, shared, plain) == "new" else None


def _plain_path(node: Node | None) -> bool:
    """``x``, ``this.x`` or ``x.Y.Z``: a receiver whose evaluation calls
    nothing but property getters."""
    if node is None:
        return False
    if node.type in ("identifier", "this", "this_expression"):
        return True
    if node.type == "member_access_expression":
        name = node.child_by_field_name("name")
        return name is not None and name.type == "identifier" and _plain_path(node.child_by_field_name("expression"))
    return False


def _unread_lookup(node: Node, names: frozenset[str]) -> tuple[Node, str | None, str] | None:
    """``(statement, local, lookup)`` when the spelling ``node`` lies in a
    statement of a block that only asks the container for a family type:
    ``<path>.GetRequiredService<F>();`` (what the engine leaves of an unread
    ``var x = …`` it strands; ``local`` is None), or ``F x =
    <path>.GetService<F>()!;`` declaring one variable. Whether the lookup is
    the container's (``wrapper_csharp._locator_ok``) and whether anything
    still reads the local are judged by the caller."""
    from flag_cleanup import wrapper_csharp

    statement = _enclosing(node, ("local_declaration_statement", "expression_statement"))
    if statement is None or statement.parent is None or statement.parent.type != "block":
        return None
    name: str | None = None
    if statement.type == "expression_statement":
        if len(statement.named_children) != 1:
            return None
        value = statement.named_children[0]
    else:
        if any(c.type in ("modifier", "attribute_list", "using", "await") for c in statement.children):
            return None  # `using var`, `const`, `await using`
        declarators = _declarators(statement)
        if len(declarators) != 1:
            return None
        declaration = next((c for c in statement.named_children if c.type == "variable_declaration"), None)
        value = _initial_value(declarators[0])
        name = ctor_param_csharp._declarator_name(declarators[0])
        if declaration is None or value is None or name is None or not _within(node, declaration):
            return None
        declared = declaration.child_by_field_name("type")
        if declared is None or (declared.type != "implicit_type" and ctor_param_csharp._simple_type(declared) not in names):
            return None
        if value.type == "postfix_unary_expression" and [c.type for c in value.children][1:] == ["!"]:
            value = value.named_children[0]
    function = wrapper_csharp._called_member(value)
    if function is None or not _plain_path(function.child_by_field_name("expression")):
        return None
    looked_up = wrapper_csharp._single_type_argument(function.child_by_field_name("name"), _RESOLVERS)
    if looked_up is None or ctor_param_csharp._simple_type(looked_up) not in names:
        return None
    arguments = value.child_by_field_name("arguments")
    if arguments is None or ctor_param_csharp._items(arguments):
        return None
    return statement, name, _text(value)


def _local_gone(statement: Node, name: str, spans: list[tuple[int, int, str]], file: _File) -> bool:
    """Whether every later mention of the local ``name`` in its block lies in
    an argument span this pass deletes, and its block binds the name once."""
    block = statement.parent
    deleted = [(s, e) for s, e, form in spans if form == "argument"]
    declarator = _declarators(statement)[0]
    own = declarator.child_by_field_name("name")
    mentions = [n for n in _walk(block) if n.type == "identifier" and _text(n).removeprefix("@") == name and n != own]
    if any(n.start_byte < statement.start_byte for n in mentions):
        return False
    if any(
        n.parent is not None and n.parent.type == "variable_declarator" and n.parent.child_by_field_name("name") == n
        for n in mentions
    ):
        return False
    return all(_inside(deleted, n.start_byte + file.offset) for n in mentions)


def _method_parameter(node: Node) -> tuple[Node, Node] | None:
    """``(method, parameter)`` when the spelling ``node`` is the type of a
    parameter of a method declared in a class or struct."""
    current = _type_position(node)
    parameter = current.parent
    if parameter is None or parameter.type != "parameter" or parameter.child_by_field_name("type") != current:
        return None
    parameters = parameter.parent
    method = parameters.parent if parameters is not None else None
    if parameters is None or parameters.type != "parameter_list" or method is None or method.type != "method_declaration":
        return None
    if method.child_by_field_name("parameters") != parameters:
        return None
    owner = method.parent.parent if method.parent is not None else None
    if owner is None or owner.type not in ("class_declaration", "struct_declaration"):
        return None
    return method, parameter


def _unread_primary_parameter(node: Node) -> tuple[Node, Node] | None:
    """``(type, parameter)`` when ``node`` is the type of a primary-constructor
    parameter of a class or struct that is not ``partial`` and reads it
    nowhere (the run removed its last read)."""
    from flag_cleanup import primary_constructor

    current = node
    while current.parent is not None and current.parent.type in ("qualified_name", "alias_qualified_name", "nullable_type"):
        current = current.parent
    parameter = current.parent
    if parameter is None or parameter.type != "parameter" or parameter.child_by_field_name("type") != current:
        return None
    parameters = parameter.parent
    declaration = parameters.parent if parameters is not None else None
    if (
        parameters is None
        or parameters.type != "parameter_list"
        or declaration is None
        or declaration.type not in ("class_declaration", "struct_declaration")
        or "partial" in _modifiers(declaration)
    ):
        return None
    name = parameter.child_by_field_name("name")
    if name is None or primary_constructor._reads(declaration, parameters, _text(name)):
        return None
    return declaration, parameter


def _shared_base(node: Node, shared: frozenset[str]) -> tuple[Node, Node] | None:
    """``(base list, entry)`` when the spelling ``node`` is one entry of the
    base list of a ``shared`` fake (wi.SharedFake) that has another: the
    family's interface leaves it, and the fake stays for the others."""
    entry = node
    while entry.parent is not None and entry.parent.type in ("qualified_name", "alias_qualified_name"):
        entry = entry.parent
    bases = entry.parent
    if bases is None or bases.type != "base_list":
        return None
    declaration = bases.parent
    name = declaration.child_by_field_name("name") if declaration is not None else None
    if name is None or declaration.type not in ("class_declaration", "record_declaration", "struct_declaration"):
        return None
    if _text(name) not in shared:
        return None
    entries = [c for c in bases.named_children if c.type != "argument_list"]
    return (bases, entry) if len(entries) > 1 and all(c.type != "argument_list" for c in bases.named_children) else None


def prove(
    wrapper: wi.Wrapper, repo_dir: str, originals: dict[str, str] | None = None, flag_key: str | None = None
) -> Residue:
    """The residue of ``wrapper``'s family and everything that must go with
    it, or :class:`Kept` naming the first thing that keeps it. ``originals``
    maps each file this run rewrote (resolved) to its text before the run;
    ``flag_key`` is the flag being removed."""
    targets = _targets(wrapper, repo_dir)
    targets += _middlewares(wrapper, frozenset(t.name for t in targets), repo_dir, originals or {})
    residue = Residue(wrapper.label, targets)
    names = frozenset(t.name for t in targets)
    shared = frozenset(s.owner.rsplit(".", 1)[-1] for s in getattr(wrapper, "shared", ()))
    fulls = frozenset(t.full for t in targets if t.namespace)
    index = xcs.csharp_index(repo_dir)
    # Mentions are matched by name, which is exact while every type of the
    # name is one of the targets: two private fakes nested in different test
    # classes may share one, and both go.
    target_fulls = frozenset(t.full for t in targets)
    #: `(path, name)` -> the spans of other outer types that declare their
    #: own private nested type of the name: a bare spelling there names it.
    namesakes: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for target in targets:
        for other in index.by_last.get(target.name, ()):
            if other.full in target_fulls:
                continue
            hidden = _private_nested_span(other, repo_dir)
            if hidden is None:
                raise Kept(_rel(target.path, repo_dir), target.line, f"another type is also named {target.name}")
            namesakes.setdefault((hidden[0], target.name), []).append(hidden[1])
            residue.namesakes.add(target.name)
    whole, partial = _whole_files(targets, repo_dir)
    residue.delete = whole
    for path, held in partial.items():
        for target in held:
            residue.spans.setdefault(path, []).append((target.start, target.end, "type"))
    for target in targets:
        what = {
            "interface": "interface", "wrapper": "wrapper class", "sibling": "sibling class",
            "middleware": "middleware class",
        }[target.kind]
        residue.rows.append((target.path, target.line, f"{what} {target.name}"))
    for path in sorted(whole):
        residue.rows.append((path, 1, "file deleted: nothing else was declared in it"))

    word = _word(names)
    # A name only private nested targets have: outside C#, only `Outer+Name`.
    nested: dict[str, frozenset[str]] = {}
    for name in {t.name for t in targets}:
        held = [t for t in targets if t.name == name]
        if all(t.chain for t in held):
            nested[name] = frozenset(t.chain.rsplit(".", 2)[-2] for t in held)
    cs_files = _scan(names, repo_dir, residue, nested)
    #: path -> the spans of the classes the nested targets are declared in.
    outer_spans: dict[str, list[tuple[int, int]]] = {}
    for target in targets:
        if target.name in nested:
            outer = _outer_span(target, repo_dir)
            if outer is None:
                nested.pop(target.name, None)  # not told apart: every spelling counts
            else:
                outer_spans.setdefault(target.path, []).append(outer)
    protected: dict[str, list[tuple[int, int]]] = {}
    for target in targets:
        protected.setdefault(target.path, []).append((target.start, target.end))
    for path in whole:
        protected[path] = [(0, 1 << 62)]

    files: dict[str, _File] = {}
    pending: list[tuple[str, Node]] = []
    mentions: list[_Mention] = []
    candidates: dict[tuple[str, str, str], Node] = {}
    #: Primary-constructor parameters of a family type the run left unread:
    #: ``(path, class, parameter) -> (spelling, label)``.
    primaries: dict[tuple[str, str, str], tuple[Node, str]] = {}
    #: Method parameters of a family type: ``(path, owner, method, parameter) -> spelling``.
    method_params: dict[tuple[str, str, str, str], Node] = {}
    #: Why a spelling was not taken, reported when nothing else covers it.
    reasons: dict[tuple[str, int], str] = {}
    #: ``(path, spelling, statement, name)`` for each local built as a fake.
    fake_locals: list[tuple[str, Node, Node, str]] = []
    #: ``(path, spelling, statement, local, lookup)`` for each statement that
    #: only asks the container for a family type.
    lookups: list[tuple[str, Node, Node, str | None, str]] = []
    statements: dict[tuple[str, int], tuple[Node, str]] = {}
    #: ``(path, field name, statement)`` for each registration whose instance
    #: is a field: it goes only with that field.
    instances: list[tuple[str, str, Node]] = []
    fields: list[tuple[str, Node, Node, str]] = []
    rebased: set[tuple[str, int]] = set()
    #: Failed proofs that do not stop the others: all are reported.
    blockers: list[Kept] = []
    #: The spans of classes whose constructor parameter was refused.
    refused: dict[str, list[tuple[int, int]]] = {}
    #: Their names: an argument to building one stays with it.
    refused_names: set[str] = set()
    for path in cs_files:
        if path in whole:
            continue
        try:
            file = files[path] = _read(path)
        except (OSError, UnicodeDecodeError) as exc:
            raise Kept(_rel(path, repo_dir), 1, f"could not be read: {exc}") from exc
        if file.root.has_error:
            raise Kept(_rel(path, repo_dir), 1, "does not parse")
        own = protected.get(path, [])
        outers = outer_spans.get(path, [])

        def hidden(text: bytes, base: int, match: re.Match[bytes], kind: str = "", outers=outers, path=path) -> bool:
            """A private nested target's bare name outside its outer class,
            or a bare word in a comment inside another outer's body that
            nests its own private type of the name. A qualified spelling
            (`NS.On`, `Outer+On`, `global::…On`) still names the target, and
            so does any string: reflection reads one from no scope
            (`t.Name == "On"`, `Type.GetType("On, App")`)."""
            name = match.group().decode("utf-8", "replace")
            if kind == "comment" and _inside(namesakes.get((path, name), []), base + match.start()) and not re.search(
                rb"[.+:`\w]\Z", text[: match.start()]
            ):
                return True
            if name not in nested or _inside(outers, base + match.start()):
                return False
            return not _after_outer(text[: match.start()], nested[name])

        mentions += [
            m for m in _mentions(file, word, fulls, hidden)
            if not _inside(own, m.at)
        ]
        for node in _spellings(file, names):
            if _inside(own, node.start_byte + file.offset):
                continue
            if _text(node) in nested and not _inside(outers, node.start_byte + file.offset):
                continue  # outside its outer class a private nested type cannot be named
            if _bare(node) and _inside(namesakes.get((path, _text(node)), []), node.start_byte + file.offset):
                continue  # inside another outer type, its own nested type of the name
            rebase = _shared_base(node, shared)
            if rebase is not None:
                bases, entry = rebase
                if (path, bases.start_byte) in rebased:
                    raise Kept(_rel(path, repo_dir), node.start_point[0] + 1, "two of the family's types in one base list")
                rebased.add((path, bases.start_byte))
                # Every entry counts, whatever its node type: a qualified one
                # beside plain names is still one of several.
                entries = [c for c in bases.named_children if c.type != "comment"]
                position = next(i for i, c in enumerate(entries) if c.id == entry.id)
                if position > 0:
                    start, end = entries[position - 1].end_byte, entry.end_byte
                else:
                    start, end = entry.start_byte, entries[1].start_byte
                data = file.data[file.offset :]
                old = data[bases.start_byte : bases.end_byte]
                new = data[bases.start_byte : start] + data[end : bases.end_byte]
                residue.rewrites.setdefault(path, []).append((old, new))
                fake = _text(bases.parent.child_by_field_name("name"))
                residue.rows.append((path, node.start_point[0] + 1, f"base {_text(entry)} of {fake}"))
                continue
            plain = lambda v, path=path: ctor_param_csharp._plain_construction(v, repo_dir, path)  # noqa: E731
            registration = _registration(node, names, shared, plain)
            if isinstance(registration, str):
                blockers.append(Kept(_rel(path, repo_dir), node.start_point[0] + 1, registration))
                continue
            if registration is not None:
                statement, text, instance = registration
                statements[(path, statement.start_byte)] = (statement, text)
                if instance is not None:
                    instances.append((path, instance, statement))
                continue
            held = _fake_field(node, names)
            if held is not None:
                fields.append((path, node, *held))
                continue
            local = _fake_local(node, names, shared, plain)
            if local is not None:
                fake_locals.append((path, node, *local))
                continue
            lookup = _unread_lookup(node, names)
            if lookup is not None:
                lookups.append((path, node, *lookup))
                continue
            owner = _constructor_parameter(node)
            if owner is not None:
                declaration, parameter = owner
                class_name = _text(declaration.child_by_field_name("name"))
                param_name = _text(parameter.child_by_field_name("name"))
                candidates.setdefault((path, class_name, param_name), node)
                continue
            in_method = _method_parameter(node)
            if in_method is not None:
                method, parameter = in_method
                owner_node = method.parent.parent
                method_params.setdefault(
                    (path, _text(owner_node.child_by_field_name("name")), _text(method.child_by_field_name("name")),
                     _text(parameter.child_by_field_name("name"))),
                    node,
                )
                continue
            primary = _unread_primary_parameter(node)
            if primary is not None:
                declaration, parameter = primary
                class_name = _text(declaration.child_by_field_name("name"))
                primaries[(path, class_name, _text(parameter.child_by_field_name("name")))] = (
                    node, f"{class_name}({_text(parameter)})"
                )
                continue
            pending.append((path, node))

    for (path, _), (statement, text) in sorted(statements.items(), key=lambda kv: kv[0]):
        file = files[path]
        start, end = ctor_param_csharp.declaration_span(statement, file.data[file.offset :])
        start = _owned_comments(statement, file.data[file.offset :], start, _word(names | ({flag_key} if flag_key else set())))
        residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "statement"))
        residue.rows.append((path, statement.start_point[0] + 1, f"registration {text}"))

    planned = [(key, node, None) for key, node in sorted(candidates.items(), key=lambda kv: kv[0])]
    planned += [(key, node, label) for key, (node, label) in sorted(primaries.items(), key=lambda kv: kv[0])]
    for (path, class_name, param_name), node, primary_label in planned:
        file = files[path]
        if primary_label is not None:
            outcome = ctor_param_csharp.plan(path, file.data.decode("utf-8"), primary_label, repo_dir)
        else:
            outcome = ctor_param_csharp.plan_classic(
                path, file.data.decode("utf-8"), class_name, param_name, repo_dir, names
            )
        if isinstance(outcome, Refusal):
            blockers.append(Kept(
                _rel(path, repo_dir), node.start_point[0] + 1,
                f"{outcome.label}: {_tidy_reason(outcome.reason, repo_dir)}",
            ))
            # What that class still spells of the family stays because of
            # this refusal, and is not reported again.
            refused.setdefault(path, []).append(_class_span(node, files[path]))
            refused_names.add(class_name)
            continue
        from flag_cleanup import wrapper_csharp

        if outcome.exported and wrapper_csharp.published(path, repo_dir):
            blockers.append(Kept(
                _rel(path, repo_dir), node.start_point[0] + 1,
                f"{outcome.label}: a public constructor of a project that may be packed",
            ))
            refused.setdefault(path, []).append(_class_span(node, files[path]))
            refused_names.add(class_name)
            continue
        residue.removals.append(outcome)
        line = node.start_point[0] + 1
        residue.rows.append((path, line, f"constructor parameter {outcome.label}"))
        if outcome.field is not None:
            residue.rows.append((path, line, f"field {class_name}.{outcome.field}"))
        if outcome.exported:
            residue.rows.append((path, line, f"changed constructor {class_name}"))

    # A private method's parameter whose only reads register it
    # (`services.AddScoped(_ => gate);`): the registrations, the parameter and
    # every call's argument go.
    from flag_cleanup import method_param_csharp

    for (path, owner_name, method_name, param_name), node in sorted(method_params.items(), key=lambda kv: kv[0]):
        file = files[path]
        planned_param = method_param_csharp.plan_private(
            path, file.data.decode("utf-8"), owner_name, method_name, param_name, repo_dir, names
        )
        if isinstance(planned_param, Refusal):
            pending.append((path, node))
            if not planned_param.quiet:
                reasons[(path, node.start_byte)] = f"{planned_param.label}: {_tidy_reason(planned_param.reason, repo_dir)}"
            continue
        removal, registrations = planned_param
        residue.removals.append(removal)
        line = node.start_point[0] + 1
        residue.rows.append((path, line, f"parameter {removal.label}"))
        data = file.data
        for start, end in registrations:
            residue.spans.setdefault(path, []).append((start, end, "statement"))
            text = " ".join(data[start:end].decode("utf-8", "replace").split())
            residue.rows.append((path, _line(data, start), f"registration {text}"))

    for removal in residue.removals:
        for site in removal.sites:
            residue.spans.setdefault(str(Path(site.path).resolve()), []).append((site.start, site.end, site.form))
    argument_sites = {
        (str(Path(s.path).resolve()), s.start, s.end)
        for r in residue.removals
        for s in r.sites
        if s.form == "argument"
    }
    for removal in residue.removals:
        for site in removal.forwarded:
            if (str(Path(site.path).resolve()), site.start, site.end) not in argument_sites:
                blockers.append(Kept(
                    _rel(site.path, repo_dir), _line(Path(site.path).read_bytes(), site.start),
                    f"{removal.label} is passed to a base constructor whose parameter stays",
                ))

    # A local built as a fake goes when every read of it is an argument
    # this pass deletes (`new Job(gate, …)` losing its gate).
    for path, node, statement, name in fake_locals:
        file = files[path]
        if not _local_gone(statement, name, residue.spans.get(path, []), file):
            pending.append((path, node))
            continue
        start, end = ctor_param_csharp.declaration_span(statement, file.data[file.offset :])
        residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "statement"))
        residue.rows.append((path, statement.start_point[0] + 1, f"local {name}"))

    # A statement that only asks the container for a family type (a local
    # read by nothing now, or only by arguments this pass deletes) goes too:
    # the container no longer creates the gate there (README limit).
    seen_lookups: set[tuple[str, int]] = set()
    lookup_readers = None
    for path, node, statement, name, lookup in lookups:
        file = files[path]
        if (path, statement.start_byte) in seen_lookups:
            continue
        from flag_cleanup import wrapper_csharp

        if lookup_readers is None:
            lookup_readers = wrapper_csharp._Readers(repo_dir)
        reader = lookup_readers.get(path)
        if (
            reader is None
            or not wrapper_csharp._locator_ok(statement, reader, repo_dir)
            or (name is not None and not _local_gone(statement, name, residue.spans.get(path, []), file))
        ):
            pending.append((path, node))
            continue
        seen_lookups.add((path, statement.start_byte))
        data = file.data[file.offset :]
        start, end = ctor_param_csharp.declaration_span(statement, data)
        start = _owned_comments(statement, data, start, _word(names | ({flag_key} if flag_key else set())))
        residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "statement"))
        residue.rows.append((path, statement.start_point[0] + 1, f"unread lookup {lookup}"))

    # A test host's field holding a fake, registered as the instance: it
    # goes when every use of it is something this pass deletes.
    gone = _fake_fields(fields, files, residue, repo_dir)
    pending += [(path, node) for path, node, _, _ in fields if (path, node.start_byte) not in gone]
    for path, field_name, statement in instances:
        if not any(p == path and n == field_name for p, n in gone.values()):
            blockers.append(Kept(
                _rel(path, repo_dir), statement.start_point[0] + 1,
                f"a registration of {field_name}, a field this pass keeps",
            ))

    # The test classes of a deleted middleware go with it; what they spell
    # needs nothing else.
    middleware = frozenset(t.name for t in targets if t.kind == "middleware")
    if middleware:
        pending = _middleware_tests(pending, files, residue, middleware, repo_dir)

    # K5: the tests' doubles of the family and the tests that only build a
    # member of it, then any test class they leave empty.
    _test_doubles(pending, files, residue, names, fulls, repo_dir)
    # A test class the test-double pass already emptied goes the same way.
    _emptied_test_classes(residue, originals or {}, repo_dir)

    # The core rule: every spelling not yet accounted for lies inside a span
    # this pass deletes; a comment or a string inside one goes with it.
    covered = {path: [(s, e) for s, e, _ in spans] for path, spans in residue.spans.items()}
    for path, node in pending:
        file = files[path]
        if path in residue.delete:
            continue
        if not _inside(covered.get(path, []), node.start_byte + file.offset):
            if _inside(refused.get(path, []), node.start_byte + file.offset) or _argument_of(node, refused_names):
                continue
            parent = node.parent.type if node.parent is not None else "nothing"
            blockers.append(Kept(
                _rel(path, repo_dir), node.start_point[0] + 1,
                reasons.get((path, node.start_byte), f"a use of {_text(node)} this pass cannot remove (in {parent})"),
            ))
    for mention in mentions:
        if mention.path in residue.delete or _inside(covered.get(mention.path, []), mention.at):
            continue
        if _inside(refused.get(mention.path, []), mention.at):
            continue
        where = _rel(mention.path, repo_dir)
        if mention.kind == "string":
            blockers.append(Kept(where, mention.line, "a string names it (reflection or a type-name lookup may load it)"))
            continue
        if mention.kind == "inheritdoc":
            blockers.append(Kept(where, mention.line, "an <inheritdoc cref> names it"))
            continue
        if mention.kind == "cref" and mention.rewrite is not None:
            residue.rewrites.setdefault(mention.path, []).append(mention.rewrite)
            residue.prose.append((mention.path, mention.line, _deleted_cref(mention.rewrite[0])))
            continue
        if mention.kind == "cref":
            blockers.append(Kept(where, mention.line, f"a doc comment cref names it, not as <see cref=\"…\"/> ({mention.text})"))
            continue
        residue.prose.append((mention.path, mention.line, mention.text))
    if blockers:
        # One row a line: two names on it stay for one reason.
        seen: set[tuple[str, int]] = set()
        unique = [k for k in blockers if (k.path, k.line) not in seen and not seen.add((k.path, k.line))]
        first, *rest = unique
        first.also = tuple(rest)
        raise first
    _assembly_scans(repo_dir, targets, names)
    family_deleted = [(t.full, t.namespace) for t in targets]
    try:
        options = _options_tier(wrapper, residue, targets, repo_dir)
    except Kept as kept:
        options = None
        kept.options = True
        residue.kept.append(kept)
    usings: list[tuple[str, int, int, int]] | None = None
    if options is not None:
        try:
            usings = _emptied_namespaces(family_deleted + options.deleted, residue, repo_dir)
        except Kept as kept:
            # Only the options class can be what empties it now: the
            # family is checked alone below.
            kept.options = True
            residue.kept.append(kept)
            options = None
    if usings is None:
        usings = _emptied_namespaces(family_deleted, residue, repo_dir)
    residue.names = {t.name for t in targets}
    if options is not None:
        options.merge(residue)
        residue.names |= {full.rsplit(".", 1)[-1] for full, _ in options.deleted}
    for path, start, end, line in usings:
        residue.spans.setdefault(path, []).append((start, end, "using"))
        residue.rows.append((path, line, "using of a namespace the run empties"))
    residue.rows += _emptied_blocks(residue, files)
    return residue


def _emptied_blocks(residue: Residue, files: dict[str, _File]) -> list[tuple[str, int, str]]:
    """``(path, line, text)`` for each block whose every statement the run
    deletes: an arm of an ``if`` left as ``{ }`` is the reviewer's to fold."""
    rows: list[tuple[str, int, str]] = []
    for path, spans in residue.spans.items():
        file = files.get(path)
        if file is None or path in residue.delete:
            continue
        cuts = [(s, e) for s, e, form in spans if form == "statement"]
        if not cuts:
            continue
        for block in (n for n in _walk(file.root) if n.type == "block"):
            statements = [c for c in block.named_children if c.type != "comment"]
            if statements and all(_inside(cuts, c.start_byte + file.offset) for c in statements):
                owner = block.parent.type.replace("_", " ") if block.parent is not None else "block"
                rows.append((path, block.start_point[0] + 1, f"emptied block ({owner}) left as {{ }}"))
    return rows


def _emptied_namespaces(
    deleted: list[tuple[str, str]], residue: Residue, repo_dir: str
) -> list[tuple[str, int, int, int]]:
    """The ``using`` directives of each namespace the run empties, as
    ``(path, start, end, line)`` marks: a ``using`` of a namespace no type is
    declared in any more is CS0246. ``deleted`` holds ``(full name,
    namespace)`` of every type the run deletes.

    A namespace is empty when the checkout declares no other type in it or
    below it, and no file the index could not read whole spells its last
    segment. A type an assembly outside the repository declares inside the
    repository's own namespace is not seen (README limit). A project
    ``<Using Include>`` of it cannot be edited here and keeps the family."""
    index = xcs.csharp_index(repo_dir)
    gone = {full for full, _ in deleted}
    marks: list[tuple[str, int, int, int]] = []
    for namespace in sorted({ns for _, ns in deleted if ns}):
        survivors = [
            info
            for infos in index.by_full.values()
            for info in infos
            if (info.namespace == namespace or info.namespace.startswith(namespace + "."))
            and info.full not in gone
        ]
        if survivors:
            continue
        if index.spelled_where_unparsed(namespace.rsplit(".", 1)[-1]):
            raise Kept(
                "", 1,
                f"the run may empty namespace {namespace}, which a file not read whole (it does not parse, "
                "or declares a type inside #if) may declare into",
            )
        marks += _usings_of(namespace, residue, repo_dir)
    return marks


_USING_TEMPLATE = r"^[ \t]*(?:global[ \t]+)?using[ \t]+{}[ \t]*;"


def _usings_of(namespace: str, residue: Residue, repo_dir: str) -> list[tuple[str, int, int, int]]:
    """The C# ``using`` directives that import ``namespace``: written in full,
    as ``global::…``, or relative to an enclosing namespace (``using
    Options;`` inside ``namespace App``). A spelling of the namespace in any
    other file (``@using`` in Razor, a project ``<Using>``, configuration)
    is one this cannot edit, and keeps what empties it."""
    index = xcs.csharp_index(repo_dir)
    known = set(index.namespaces) | {namespace}
    dotted = re.compile(rb"(?<![\w.])" + re.escape(namespace.encode()) + rb"(?![\w])")
    last = _word(frozenset({namespace.rsplit(".", 1)[-1]}))
    found: list[tuple[str, int, int, int]] = []
    for file in _text_files(repo_dir):
        resolved = str(file.resolve())
        if resolved in residue.delete:
            continue
        try:
            data = file.read_bytes()
        except OSError as exc:
            raise Kept(_rel(resolved, repo_dir), 1, f"could not be read: {exc}") from exc
        if _binary(data):
            continue
        suffix = file.suffix.lower()
        if suffix != ".cs":
            if suffix in _PROSE_SUFFIXES:
                continue
            match = dotted.search(data)
            if match is not None:
                raise Kept(
                    _rel(resolved, repo_dir), _line(data, match.start()),
                    f"namespace {namespace}, which the run empties, is named in a file this pass does not edit",
                )
            continue
        if last.search(data) is None or b"using" not in data:
            continue
        offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
        try:
            root = _parse(data[offset:].decode("utf-8"), "csharp")
        except UnicodeDecodeError as exc:
            raise Kept(_rel(resolved, repo_dir), 1, "not UTF-8, and it may import a namespace the run empties") from exc
        scoped = next((c for c in root.named_children if c.type == "file_scoped_namespace_declaration"), None)
        for node in _walk(root):
            if node.type != "using_directive" or node.child_by_field_name("name") is not None:
                continue
            if any(c.type == "static" for c in node.children) or not node.named_children:
                continue
            target = "".join(_text(node.named_children[-1]).split()).removeprefix("global::")
            enclosing: list[str] = []
            current = node.parent
            while current is not None:
                if current.type == "namespace_declaration":
                    name = current.child_by_field_name("name")
                    if name is not None:
                        enclosing.insert(0, _text(name))
                current = current.parent
            if scoped is not None and scoped.start_byte < node.start_byte:
                name = scoped.child_by_field_name("name")
                if name is not None:
                    enclosing.insert(0, _text(name))
            outer = ".".join(enclosing).split(".") if enclosing else []
            candidates = [".".join([*outer[:i], target]) for i in range(len(outer), 0, -1)] + [target]
            meant = next((c for c in candidates if c in known), None)
            if meant != namespace:
                continue
            start, end = ctor_param_csharp.declaration_span(node, data[offset:])
            found.append((resolved, start + offset, end + offset, node.start_point[0] + 1))
    return found


# --- applying it -------------------------------------------------------------


def _normalised(spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """``spans`` without the ones inside another (a caller's argument inside
    a deleted statement goes with it); a partial overlap keeps the family."""
    ordered = sorted(set(spans), key=lambda s: (s[0], -s[1]))
    kept: list[tuple[int, int, str]] = []
    for span in ordered:
        if kept and span[0] < kept[-1][1]:
            if span[1] <= kept[-1][1]:
                continue
            raise Kept("", 1, "two deletions overlap")
        kept.append(span)
    return kept


def _postcondition(
    paths: list[str],
    marked: dict[str, bytes],
    marks: dict[str, list[tuple[int, int, str]]],
    residue: Residue,
    sentinel: str,
    names: frozenset[str],
) -> str | None:
    needle = sentinel.encode("ascii")
    for path in paths:
        after = Path(path).read_bytes()
        if needle in after:
            return f"{path}: a marked span was not deleted"
        offset = 3 if after.startswith(b"\xef\xbb\xbf") else 0
        root = _parse(after[offset:].decode("utf-8"), "csharp")
        if root.has_error:
            return f"{path}: no longer parses"
        moffset = 3 if marked[path].startswith(b"\xef\xbb\xbf") else 0
        before_args = _arguments(_parse(marked[path][moffset:].decode("utf-8"), "csharp"))
        expected = before_args - sum(1 for m in marks.get(path, ()) if m[2] == "argument")
        if _arguments(root) != expected:
            return f"{path}: lost a different number of arguments than it had marks"
        left = [
            n for n in _walk(root)
            if n.type == "identifier" and _text(n) in names
            and not (_text(n) in residue.namesakes and _bare(n) and _own_nested_namesake(n))
        ]
        if left:
            return f"{path}:{left[0].start_point[0] + 1}: {_text(left[0])} is still spelled"
    for removal in residue.removals:
        source = Path(removal.declaring_path).read_text(encoding="utf-8")
        if ctor_param_csharp.has_parameter(source.removeprefix("﻿"), removal.class_name, removal.param_name, classic=removal.classic):
            return f"{removal.declaring_path}: the parameter {removal.param_name} is still declared"
    return None


def _deleted_cref(tag: bytes, what: str = "type") -> str:
    return f"the sentence holding {tag.decode('utf-8', 'replace')} deleted: it named a {what} this removes"


def _rewrite_crefs(path: str, rewrites: list[tuple[bytes, bytes | None]]) -> str | None:
    """Write each ``(old, new)`` of ``path`` in place, on the file as the
    deletions left it; a ``new`` of ``None`` deletes a doc reference with
    what only introduced it (:func:`cs_doc_crefs.delete`). Each ``old`` is
    found by its own bytes, which must occur exactly as often as it is to be
    rewritten: the copies inside a deleted span are gone with it."""
    from flag_cleanup import cs_doc_crefs

    if not rewrites:
        return None
    data = Path(path).read_bytes()
    counts: dict[tuple[bytes, bytes | None], int] = {}
    for rewrite in rewrites:
        counts[rewrite] = counts.get(rewrite, 0) + 1
    for (tag, text), count in counts.items():
        if data.count(tag) != count:
            return f"{path}: a doc reference to rewrite occurs {data.count(tag)} times, not {count}"
    for (tag, text), count in counts.items():
        if text is None:
            # One sentence may hold several: what an earlier deletion took is gone.
            data = cs_doc_crefs.delete_tags(data, [tag])
        else:
            data = data.replace(tag, text)
    Path(path).write_bytes(data)
    return None


def _undeletable_cref(path: str, data: bytes, residue: Residue, repo_dir: str) -> Kept | None:
    """A refusal for the first doc reference of ``path`` planned for
    deletion, outside every span that goes, which
    :func:`cs_doc_crefs.refusal` refuses: not on a ``///`` line, or taking a
    whole doc comment CS1591 would then miss. Judged before anything is
    written, on the file as it is, with every reference planned for it."""
    from flag_cleanup import cs_doc_crefs

    tags = list(dict.fromkeys(tag for tag, text in residue.rewrites.get(path, []) if text is None))
    spans = [(s, e) for s, e, _ in residue.spans.get(path, [])]
    for tag in tags:
        at = data.find(tag)
        while at >= 0:
            if not _inside(spans, at):
                reason = cs_doc_crefs.refusal(data, at, tags, path, repo_dir)
                if reason is not None:
                    return Kept(_rel(path, repo_dir), data.count(b"\n", 0, at) + 1, reason)
            at = data.find(tag, at + 1)
    return None


def _arguments(root: Node) -> int:
    return sum(
        len([c for c in node.named_children if c.type != "comment"])
        for node in _walk(root)
        if node.type == "argument_list"
    )


def apply(
    residue: Residue,
    summaries: list,
    repo_dir: str,
    rewrite: Callable,
    engine: Callable[[list[str], str], object],
) -> list:
    """Write ``residue``'s deletions through the engine and delete its whole
    files. On any failure every byte goes back and :class:`Kept` is raised."""
    names = frozenset(t.name for t in residue.targets)
    marked_paths = sorted(set(residue.spans) | {str(Path(r.declaring_path).resolve()) for r in residue.removals})
    marked_paths = [p for p in marked_paths if p not in residue.delete]
    rewritten = [p for p in residue.rewrites if p not in residue.delete and p not in marked_paths]
    edited = sorted(set(marked_paths) | set(rewritten))
    configured = sorted(residue.config)
    everything = sorted(set(edited) | residue.delete | set(configured))
    git_ops.before_writing(everything)
    before = {path: Path(path).read_bytes() for path in everything}
    for path in edited:
        refused = _undeletable_cref(path, before[path], residue, repo_dir)
        if refused is not None:
            raise refused
    marks = {path: _normalised(residue.spans.get(path, [])) for path in marked_paths}
    sentinel = choose_sentinel(before.values())
    if sentinel is None:
        raise Kept("", 1, "no free sentinel name")
    parameters: dict[str, list[tuple[int, int]]] = {}
    for removal in residue.removals:
        path = str(Path(removal.declaring_path).resolve())
        offset = 3 if before[path].startswith(b"\xef\xbb\xbf") else 0
        source = before[path][offset:].decode("utf-8")
        parameters.setdefault(path, []).extend(
            (s + offset, e + offset)
            for s, e in ctor_param_csharp.parameter_spans(source, removal.class_name, removal.param_name, classic=removal.classic)
        )
    marked: dict[str, bytes] = {}
    failure: str | None = None
    try:
        for path in edited:
            marked[path] = mark(before[path], marks.get(path, []), sentinel, parameters.get(path, ()), forms=forms_for("csharp"))
            if marked[path] != before[path]:
                Path(path).write_bytes(marked[path])
        if marked_paths:
            engine(marked_paths, render_rules("csharp", residue.removals, sentinel))
        for path in marked_paths:
            out = tidy(marked[path], Path(path).read_bytes())
            if b"\r" in out:
                bom = out.startswith(b"\xef\xbb\xbf")
                fixed = syntax.collapse_introduced_carriage_returns(
                    marked[path].decode("utf-8").removeprefix("﻿"),
                    out.decode("utf-8").removeprefix("﻿"),
                    "csharp",
                ).encode("utf-8")
                out = (b"\xef\xbb\xbf" if bom else b"") + fixed
            out = tidy_lines(marked[path], out)
            Path(path).write_bytes(out)
        for path in edited:
            failure = failure or _rewrite_crefs(path, residue.rewrites.get(path, []))
        failure = failure or _postcondition(edited, marked, marks, residue, sentinel, names)
        if failure is None:
            for path in configured:
                Path(path).write_bytes(residue.config[path].encode("utf-8"))
    except Kept:
        raise
    except Exception as exc:  # noqa: BLE001 - any surprise: put the bytes back
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        for path, data in before.items():
            Path(path).write_bytes(data)
        raise Kept("", 1, f"postcondition: {failure}")

    by_key = {str(Path(s.path).resolve()): i for i, s in enumerate(summaries)}
    summaries = list(summaries)
    for path in edited + configured:
        after = Path(path).read_bytes()
        if after == before[path]:
            continue
        text = after.decode("utf-8")
        at = by_key.get(path)
        if at is None:
            summaries.append(rewrite(path, before[path].decode("utf-8"), text))
        else:
            old = summaries[at]
            summaries[at] = rewrite(old.path, old.original_content, text)
    try:
        summaries = file_deletion.delete(summaries, sorted(residue.delete), rewrite)
    except OSError as exc:
        for path, data in before.items():
            Path(path).write_bytes(data)
        raise Kept("", 1, f"could not delete a file: {exc}") from exc
    return summaries


def remove(
    plan: wi.WrapperPlan,
    statuses: list,
    summaries: list,
    repo_dir: str,
    rewrite: Callable,
    engine: Callable[[list[str], str], object],
    flag_key: str | None = None,
) -> tuple[list, list[wi.Finding], frozenset[str]]:
    """Remove the residue of every complete C# wrapper with an interface in
    ``plan``, by ``statuses`` (close-out's rows). Returns the summaries, the
    rows to report (what went, prose left naming it, or why it stays) and the
    simple names of the types deleted."""
    complete = {f.wrapper for f in statuses if f.reason == wi.COMPLETE}
    rows: list[wi.Finding] = []
    names: set[str] = set()
    for wrapper in plan.wrappers:
        if wrapper.language != "csharp" or wrapper.interface is None or wrapper.label not in complete:
            continue
        try:
            originals = {str(Path(s.path).resolve()): s.original_content for s in summaries}
            residue = prove(wrapper, repo_dir, originals, flag_key)
            summaries = apply(residue, summaries, repo_dir, rewrite, engine)
            names |= residue.names
        except Kept as kept:
            logger.info("keeping the residue of %s: %s", wrapper.label, kept)
            for each in (kept, *kept.also):
                rows.append(wi.Finding(each.path or wrapper.path, each.line, wi.RESIDUE_KEPT, each.reason, wrapper.label))
            continue
        except Exception as exc:  # noqa: BLE001 - residue never refuses the flag
            # A file this cannot read (not UTF-8, say) or any other surprise
            # in the proof keeps everything as it is; `apply` restores what
            # it wrote before raising.
            logger.warning("keeping the residue of %s: %s: %s", wrapper.label, type(exc).__name__, exc)
            rows.append(
                wi.Finding(wrapper.path, wrapper.line, wi.RESIDUE_KEPT, f"could not be judged: {type(exc).__name__}: {exc}"[:200], wrapper.label)
            )
            continue
        rows += [
            wi.Finding(_rel(path, repo_dir), line, wi.RESIDUE, text, wrapper.label)
            for path, line, text in residue.rows
        ]
        rows += [
            wi.Finding(
                kept.path or wrapper.path, kept.line,
                wi.RESIDUE_KEPT_OPTIONS if kept.options else wi.RESIDUE_KEPT, kept.reason, wrapper.label,
            )
            for kept in residue.kept
        ]
        rows += [
            wi.Finding(_rel(path, repo_dir), line, wi.RESIDUE_PROSE, text, wrapper.label)
            for path, line, text in dict.fromkeys(residue.prose)
        ]
    # A test class the run emptied goes even where its family's residue
    # stays (or there is none): its tests went with the member, and an empty
    # class is left for a reviewer to delete otherwise.
    label = next((w.label for w in plan.wrappers if w.language == "csharp"), None)
    if label is not None:
        summaries, emptied = _emptied_only(label, summaries, repo_dir, rewrite, engine)
        rows += emptied
    return summaries, rows, frozenset(names)


def _emptied_only(
    label: str, summaries: list, repo_dir: str, rewrite: Callable, engine: Callable[[list[str], str], object]
) -> tuple[list, list[wi.Finding]]:
    """Delete the test classes the run left empty that no residue pass took
    (:func:`_emptied_test_classes`), with their files when nothing else is
    declared in them, and the rows saying so."""
    originals = {str(Path(s.path).resolve()): s.original_content for s in summaries}
    residue = Residue(label, [])
    _emptied_test_classes(residue, originals, repo_dir)
    if not residue.rows:
        return summaries, []
    try:
        summaries = apply(residue, summaries, repo_dir, rewrite, engine)
    except Kept as kept:
        logger.info("keeping the emptied test classes: %s", kept)
        return summaries, []
    return summaries, [
        wi.Finding(_rel(path, repo_dir), line, wi.RESIDUE, text, label) for path, line, text in residue.rows
    ]


# --- test doubles and construct-only tests (K5) -------------------------------

_TEST_ATTRIBUTES = frozenset({"Fact", "Theory", "InlineData"})
_ASSERT_LITERALS = frozenset({("True", "true"), ("False", "false")})
_SCOPES = frozenset(
    {"method_declaration", "constructor_declaration", "local_function_statement", "accessor_declaration"}
)


def _enclosing(node: Node, kinds: Iterable[str]) -> Node | None:
    current = node.parent
    while current is not None and current.type not in kinds:
        current = current.parent
    return current


def _type_position(node: Node) -> Node:
    """``node`` widened over the qualifiers and ``?`` that spell its type."""
    current = node
    while current.parent is not None and current.parent.type in ("qualified_name", "alias_qualified_name", "nullable_type"):
        current = current.parent
    return current


def _double_creation(value: Node | None, names: frozenset[str] | None = None) -> bool:
    """``new Mock<T>(<inert>…)`` or ``Substitute.For<T>()``, ``T`` one of
    ``names`` (any type when ``None``): building it runs no code of the
    repository's."""
    if value is None:
        return False
    if value.type == "object_creation_expression":
        generic = value.child_by_field_name("type")
        if generic is not None and generic.type == "qualified_name":
            qualifier = generic.child_by_field_name("qualifier")
            if qualifier is None or _text(qualifier) != "Moq":
                return False
            generic = generic.child_by_field_name("name")
        if generic is None or generic.type != "generic_name" or _text(generic.named_children[0]) != "Mock":
            return False
        types = _type_arguments(generic)
        if len(types) != 1 or (names is not None and ctor_param_csharp._simple_type(types[0]) not in names):
            return False
        if value.child_by_field_name("initializer") is not None:
            return False
        arguments = value.child_by_field_name("arguments")
        return all(
            (e := ctor_param_csharp._expression(a)) is not None and ctor_param_csharp._inert(e)
            for a in (ctor_param_csharp._items(arguments) if arguments is not None else [])
        )
    if value.type == "invocation_expression":
        receiver, name, generic = _call_name(value)
        arguments = value.child_by_field_name("arguments")
        types = _type_arguments(generic)
        return (
            receiver is not None
            and _text(receiver) == "Substitute"
            and name is not None
            and _text(name) == "For"
            and len(types) == 1
            and (names is None or ctor_param_csharp._simple_type(types[0]) in names)
            and arguments is not None
            and not ctor_param_csharp._items(arguments)
        )
    return False


def _typed_double(value: Node, declaration: Node, names: frozenset[str]) -> bool:
    """``Mock<F> m = new(<inert>…)``: a target-typed ``new`` whose target is
    the declaration's own written type, Moq's ``Mock<F>`` for ``F`` one of
    ``names``, builds exactly what :func:`_double_creation` takes in its
    explicit form. An object initializer runs a setter and refuses."""
    if value.type != "implicit_object_creation_expression" or declaration.type != "variable_declaration":
        return False
    if any(c.type == "initializer_expression" for c in value.named_children):
        return False
    generic = declaration.child_by_field_name("type")
    if generic is not None and generic.type == "qualified_name":
        qualifier = generic.child_by_field_name("qualifier")
        if qualifier is None or _text(qualifier) != "Moq":
            return False
        generic = generic.child_by_field_name("name")
    if generic is None or generic.type != "generic_name" or _text(generic.named_children[0]) != "Mock":
        return False
    types = _type_arguments(generic)
    if len(types) != 1 or ctor_param_csharp._simple_type(types[0]) not in names:
        return False
    arguments = next((c for c in value.named_children if c.type == "argument_list"), None)
    return all(
        (e := ctor_param_csharp._expression(a)) is not None and ctor_param_csharp._inert(e)
        for a in (ctor_param_csharp._items(arguments) if arguments is not None else [])
    )


def _declarators(declaration: Node) -> list[Node]:
    variable = declaration if declaration.type == "variable_declaration" else next(
        (c for c in declaration.named_children if c.type == "variable_declaration"), None
    )
    return [c for c in (variable.named_children if variable is not None else []) if c.type == "variable_declarator"]


def _initial_value(declarator: Node) -> Node | None:
    values = [c for c in declarator.named_children if c != declarator.child_by_field_name("name") and c.type != "identifier"]
    if len(values) == 1 and values[0].type == "equals_value_clause":
        values = values[0].named_children
    return values[0] if len(values) == 1 else None


def _binding_of(node: Node, names: frozenset[str]) -> tuple[str, Node] | None:
    """``(name, scope)`` of the field or local a family spelling is the
    double of: ``Mock<I> m``, ``var m = new Mock<I>()``, ``_m = new
    Mock<I>()``, ``Substitute.For<I>()`` the same ways, or ``I s`` (a
    substitute's declared type)."""
    spelled = _type_position(node)
    holder = spelled.parent
    creation: Node | None = None
    if holder is not None and holder.type == "type_argument_list":
        generic = holder.parent
        user = generic.parent if generic is not None else None
        if user is not None and user.type == "qualified_name":
            user = user.parent
        if user is not None and user.type == "object_creation_expression":
            creation = user
        elif user is not None and user.type == "member_access_expression" and user.parent is not None and user.parent.type == "invocation_expression":
            creation = user.parent
        elif user is not None and user.type == "variable_declaration":
            holder = user
        else:
            return None
    if creation is not None:
        if not _double_creation(creation, names):
            return None
        parent = creation.parent
        if parent is not None and parent.type == "equals_value_clause":
            parent = parent.parent
        if parent is not None and parent.type == "variable_declarator":
            holder = parent.parent
        elif parent is not None and parent.type == "assignment_expression":
            left = parent.child_by_field_name("left")
            if left is not None and left.type == "member_access_expression":
                left = left.child_by_field_name("name")
            if left is None or left.type != "identifier":
                return None
            scope = _enclosing(parent, ("class_declaration",))
            return (_text(left), scope) if scope is not None else None
        else:
            return None
    if holder is None or holder.type != "variable_declaration":
        return None
    declarators = _declarators(holder)
    if len(declarators) != 1:
        return None
    name = ctor_param_csharp._declarator_name(declarators[0])
    owner = holder.parent
    if owner is None or name is None:
        return None
    if owner.type == "field_declaration":
        scope = _enclosing(owner, ("class_declaration",))
    elif owner.type == "local_declaration_statement":
        scope = _enclosing(owner, _SCOPES)
    else:
        return None
    return (name, scope) if scope is not None else None


def _construct_only(method: Node, names: frozenset[str]) -> bool:
    """A test that only builds a family member (and the doubles it is built
    from) and asserts a literal: ``[Fact]`` or ``[Theory]``, nothing but
    double locals, ``var g = new W(<inert or double>…)`` read by nothing or a
    bare ``new W(…);``, and ``Assert.True(true)``/``Assert.False(false)``."""
    from flag_cleanup import wrapper_csharp

    if method.type != "method_declaration":
        return False
    attributes = set(wrapper_csharp._attributes(method))
    if not attributes & {"Fact", "Theory"} or attributes - _TEST_ATTRIBUTES:
        return False
    body = method.child_by_field_name("body")
    if body is None or body.type != "block":
        return False
    doubles: set[str] = set()
    built = False
    unread: list[str] = []

    def buildable(value: Node | None) -> bool:
        if value is None or value.type != "object_creation_expression":
            return False
        if ctor_param_csharp._simple_type(value.child_by_field_name("type")) not in names:
            return False
        if value.child_by_field_name("initializer") is not None:
            return False
        arguments = value.child_by_field_name("arguments")
        for argument in ctor_param_csharp._items(arguments) if arguments is not None else []:
            expression = ctor_param_csharp._expression(argument)
            if expression is None:
                return False
            if expression.type == "identifier" and _text(expression) in doubles:
                continue
            if expression.type == "member_access_expression":
                receiver = expression.child_by_field_name("expression")
                member = expression.child_by_field_name("name")
                if receiver is not None and _text(receiver) in doubles and member is not None and _text(member) == "Object":
                    continue
            if not ctor_param_csharp._inert(expression):
                return False
        return True

    for statement in body.named_children:
        if statement.type == "comment":
            continue
        if statement.type == "local_declaration_statement":
            declarators = _declarators(statement)
            if len(declarators) != 1:
                return False
            name = ctor_param_csharp._declarator_name(declarators[0])
            value = _initial_value(declarators[0])
            if _double_creation(value) and name is not None:
                doubles.add(name)
                continue
            if buildable(value) and name is not None:
                built = True
                unread.append(name)
                continue
            return False
        if statement.type == "expression_statement" and len(statement.named_children) == 1:
            expression = statement.named_children[0]
            if buildable(expression):
                built = True
                continue
            if expression.type == "invocation_expression":
                receiver, member, _ = _call_name(expression)
                arguments = expression.child_by_field_name("arguments")
                items = ctor_param_csharp._items(arguments) if arguments is not None else []
                if (
                    receiver is not None
                    and _text(receiver) == "Assert"
                    and member is not None
                    and len(items) == 1
                    and (_text(member), _text(items[0])) in _ASSERT_LITERALS
                ):
                    continue
        return False
    for name in unread:
        if sum(1 for n in _walk(body) if n.type == "identifier" and _text(n) == name) != 1:
            return False
    return built


#: Moq's verifications, which assert on the double they are called on.
_VERIFIES = frozenset({"Verify", "VerifyGet", "VerifySet", "VerifyAdd", "VerifyRemove", "VerifyAll", "VerifyNoOtherCalls"})


def _exercises_only(method: Node, names: frozenset[str]) -> bool:
    """A test whose only subject is one value of a family class it builds:
    ``[Fact]``/``[Theory]`` (test attributes only), one ``var g = new F(…)``
    of a family class, every other local a double or a value built before
    ``g``, every use of ``g`` a call of one of its own members
    (``g.Dispose();``), and every other statement such a call or a Moq
    verification on a local passed to ``new F(…)``. All it checks is how
    ``F`` treats what it was given; once ``F`` is deleted it has nothing to
    check, so it goes, as a test that only builds one does
    (:func:`_construct_only`)."""
    from flag_cleanup import wrapper_csharp

    if method.type != "method_declaration":
        return False
    attributes = set(wrapper_csharp._attributes(method))
    if not attributes & {"Fact", "Theory"} or attributes - _TEST_ATTRIBUTES:
        return False
    body = method.child_by_field_name("body")
    if body is None or body.type != "block":
        return False
    built: str | None = None
    given: set[str] = set()
    for statement in body.named_children:
        if statement.type == "comment":
            continue
        if statement.type == "local_declaration_statement":
            if any(not c.is_named and _text(c) in ("using", "await") for c in statement.children):
                return False
            declarators = _declarators(statement)
            if len(declarators) != 1:
                return False
            name = ctor_param_csharp._declarator_name(declarators[0])
            value = _initial_value(declarators[0])
            if name is None or value is None:
                return False
            if value.type == "object_creation_expression" and ctor_param_csharp._simple_type(value.child_by_field_name("type")) in names:
                if built is not None or value.child_by_field_name("initializer") is not None:
                    return False
                built = name
                arguments = value.child_by_field_name("arguments")
                for argument in ctor_param_csharp._items(arguments) if arguments is not None else []:
                    expression = ctor_param_csharp._expression(argument)
                    if expression is None:
                        return False
                    for n in _walk(expression):
                        if n.type == "identifier":
                            given.add(_text(n))
                continue
            if built is not None:
                return False  # computed after the value: may test something else
            if any(n.type == "identifier" and _text(n) in names for n in _walk(value)):
                return False
            continue
        if statement.type != "expression_statement" or len(statement.named_children) != 1 or built is None:
            return False
        call = statement.named_children[0]
        if call.type != "invocation_expression":
            return False
        receiver, member, _ = _call_name(call)
        if receiver is None or receiver.type != "identifier" or member is None:
            return False
        if _text(receiver) == built:
            continue
        if _text(receiver) in given and _text(member) in _VERIFIES:
            continue
        return False
    if built is None:
        return False
    # The value is never handed on: every mention is a call's receiver.
    for n in _walk(body):
        if n.type != "identifier" or _text(n) != built:
            continue
        parent = n.parent
        if parent is not None and parent.type == "variable_declarator":
            continue
        if not (
            parent is not None
            and parent.type == "member_access_expression"
            and parent.child_by_field_name("expression") == n
            and parent.parent is not None
            and parent.parent.type == "invocation_expression"
            and parent.parent.child_by_field_name("function") == parent
            and parent.parent.parent is not None
            and parent.parent.parent.type == "expression_statement"
        ):
            return False
    return True


def _type_assertion_only(method: Node, names: frozenset[str]) -> bool:
    """A test whose only subject is a family type: ``[Fact]`` or
    ``[Theory]`` (test attributes only), every statement an ``Assert.*(…)``
    call holding a ``typeof(F)`` of the family, and no spelling of the
    family outside a ``typeof``. Once the type is deleted it asserts
    nothing (``Assert.DoesNotContain(…, p => p.ParameterType ==
    typeof(IGate))``), so it goes; a test that also asserts something else
    is kept."""
    from flag_cleanup import wrapper_csharp

    if method.type != "method_declaration":
        return False
    attributes = set(wrapper_csharp._attributes(method))
    if not attributes & {"Fact", "Theory"} or attributes - _TEST_ATTRIBUTES:
        return False
    body = method.child_by_field_name("body")
    if body is None:
        body = next((c for c in method.children if c.type == "arrow_expression_clause"), None)
    if body is None:
        return False
    if body.type == "block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if not statements or any(c.type != "expression_statement" or len(c.named_children) != 1 for c in statements):
            return False
        calls = [c.named_children[0] for c in statements]
    else:
        calls = [c for c in body.named_children if c.type != "comment"]
    for call in calls:
        if call.type != "invocation_expression":
            return False
        receiver, _, _ = _call_name(call)
        if receiver is None or receiver.type != "identifier" or _text(receiver) != "Assert":
            return False
        if not any(
            n.type == "typeof_expression" and ctor_param_csharp._simple_type(next(iter(n.named_children), None)) in names
            for n in _walk(call)
        ):
            return False
    for node in _walk(method):
        if node.type == "identifier" and _text(node) in names and _enclosing(node, ("typeof_expression",)) is None:
            return False
    return True


def _test_doubles(
    pending: list[tuple[str, Node]],
    files: dict[str, _File],
    residue: Residue,
    names: frozenset[str],
    fulls: frozenset[str],
    repo_dir: str,
) -> None:
    """Add the K5 deletions: in a test project only, each test that only
    builds a family member, each double of a family type whose every use is
    its declaration, its creation and an argument something else here
    deletes, and each test class those leave without members (its file too
    when nothing else is declared in it)."""
    from flag_cleanup import wrapper_csharp

    tests: dict[str, bool | None] = {}

    def in_tests(path: str) -> bool:
        if path not in tests:
            tests[path] = wrapper_csharp._test_project(path, repo_dir)
        return tests[path] is True

    def covered(path: str, start: int) -> bool:
        return _inside([(s, e) for s, e, _ in residue.spans.get(path, [])], start)

    readers = wrapper_csharp._Readers(repo_dir)
    bindings: dict[tuple[str, str, int], tuple[str, Node]] = {}
    touched: set[str] = set()
    for path, node in pending:
        file = files[path]
        if covered(path, node.start_byte + file.offset) or not in_tests(path):
            continue
        spelled = _type_position(node)
        creation = spelled.parent
        method = _enclosing(node, ("method_declaration",))
        if (
            creation is not None
            and creation.type == "object_creation_expression"
            and creation.child_by_field_name("type") == spelled
            and method is not None
            and _construct_only(method, names)
        ):
            start, end = ctor_param_csharp.declaration_span(method, file.data[file.offset :])
            if (path, start + file.offset, end + file.offset, "member") not in {(path, *s) for s in residue.spans.get(path, [])}:
                residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "member"))
                owner = _enclosing(method, ("class_declaration",))
                label = f"{_text(owner.child_by_field_name('name'))}." if owner is not None else ""
                residue.rows.append((path, method.start_point[0] + 1, f"test {label}{_text(method.child_by_field_name('name'))}"))
                touched.add(path)
            continue
        if (
            creation is not None
            and creation.type == "object_creation_expression"
            and creation.child_by_field_name("type") == spelled
            and method is not None
            and _exercises_only(method, names)
        ):
            start, end = ctor_param_csharp.declaration_span(method, file.data[file.offset :])
            if (path, start + file.offset, end + file.offset, "member") not in {(path, *s) for s in residue.spans.get(path, [])}:
                residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "member"))
                owner = _enclosing(method, ("class_declaration",))
                label = f"{_text(owner.child_by_field_name('name'))}." if owner is not None else ""
                residue.rows.append((
                    path, method.start_point[0] + 1,
                    f"test {label}{_text(method.child_by_field_name('name'))} (it tests only a deleted type)",
                ))
                touched.add(path)
            continue
        typed = _enclosing(node, ("typeof_expression",))
        if typed is not None and method is not None and _type_assertion_only(method, names):
            data = file.data[file.offset :]
            start, end = ctor_param_csharp.declaration_span(method, data)
            start = _owned_comments(method, data, start, re.compile(rb"\S"))
            if (path, start + file.offset, end + file.offset, "member") not in {(path, *s) for s in residue.spans.get(path, [])}:
                residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "member"))
                owner = _enclosing(method, ("class_declaration",))
                label = f"{_text(owner.child_by_field_name('name'))}." if owner is not None else ""
                residue.rows.append((
                    path, method.start_point[0] + 1,
                    f"test {label}{_text(method.child_by_field_name('name'))} (it asserts only on a deleted type)",
                ))
                touched.add(path)
            continue
        binding = _binding_of(node, names)
        if binding is not None:
            name, scope = binding
            bindings.setdefault((path, name, scope.start_byte), (name, scope))

    # A private static helper that only builds a double of a family type,
    # every call of which the residue deletes (an argument of a removed
    # parameter, a deleted test), goes too: nothing else can call it.
    from flag_cleanup import method_param_csharp

    helpers: dict[tuple[str, int], Node] = {}
    for path, node in pending:
        file = files[path]
        if covered(path, node.start_byte + file.offset) or not in_tests(path):
            continue
        method = _enclosing(node, ("method_declaration",))
        if method is not None and method_param_csharp.double_helper(method):
            helpers.setdefault((path, method.start_byte), method)
    for (path, _), method in sorted(helpers.items(), key=lambda kv: kv[0]):
        file = files[path]
        owner = _enclosing(method, ("class_declaration", "struct_declaration"))
        name = method.child_by_field_name("name")
        if owner is None or name is None or "partial" in _modifiers(owner):
            continue
        sites = [(s.start, s.end) for r in residue.removals for s in r.sites if s.path == path]
        gone = sites + [(s, e) for s, e, _ in residue.spans.get(path, [])]
        mentions = [
            n for n in _walk(owner)
            if n.type == "identifier" and _text(n) == _text(name) and n.id != name.id
        ]
        if any(not _inside(gone, n.start_byte + file.offset) for n in mentions):
            continue
        start, end = ctor_param_csharp.declaration_span(method, file.data[file.offset :])
        residue.spans.setdefault(path, []).append((start + file.offset, end + file.offset, "member"))
        residue.rows.append((path, method.start_point[0] + 1, f"test double helper {_text(owner.child_by_field_name('name'))}.{_text(name)}"))
        touched.add(path)

    for (path, name, _), (_, scope) in sorted(bindings.items(), key=lambda kv: kv[0]):
        file = files[path]
        reader = readers.get(path)
        if reader is None or not wrapper_csharp._bound_only_as_mock(reader.root, name, reader, readers, set(fulls)):
            continue
        spans: list[tuple[int, int, str]] = []
        ok = True
        for use in (n for n in _walk(scope) if n.type == "identifier" and _text(n) == name):
            parent = use.parent
            if parent is not None and parent.type == "argument" and parent.child_by_field_name("name") == use:
                continue  # `gate: …` names the callee's parameter, not the double
            if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == use:
                declaration = parent.parent.parent if parent.parent is not None else None
                value = _initial_value(parent)
                if (
                    declaration is None
                    or len(_declarators(parent.parent)) != 1
                    or (value is not None and not _double_creation(value, names) and not _typed_double(value, parent.parent, names))
                ):
                    ok = False
                    break
                if declaration.type == "field_declaration" and _modifiers(declaration) & {"public", "protected", "internal"}:
                    # Visible outside its class: its uses are not all here.
                    ok = False
                    break
                form = "member" if declaration.type == "field_declaration" else "statement"
                start, end = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
                spans.append((start + file.offset, end + file.offset, form))
                continue
            target = parent
            if target is not None and target.type == "member_access_expression" and target.child_by_field_name("name") == use:
                receiver = target.child_by_field_name("expression")
                if receiver is not None and receiver.type in ("this_expression", "this"):
                    target = target.parent
            assignment = target if target is not None and target.type == "assignment_expression" else None
            if (
                assignment is not None
                and assignment.child_by_field_name("right") is not None
                and _double_creation(assignment.child_by_field_name("right"), names)
                and assignment.parent is not None
                and assignment.parent.type == "expression_statement"
                and assignment.parent.parent is not None
                and assignment.parent.parent.type == "block"
            ):
                statement = assignment.parent
                start, end = ctor_param_csharp.declaration_span(statement, file.data[file.offset :])
                spans.append((start + file.offset, end + file.offset, "statement"))
                continue
            if covered(path, use.start_byte + file.offset):
                continue
            ok = False
            break
        if not ok or not spans:
            continue
        residue.spans.setdefault(path, []).extend(spans)
        residue.rows.append((path, scope.start_point[0] + 1, f"test double {name}"))
        touched.add(path)

    # A test class every member of which is deleted goes whole, and its
    # file when nothing else is declared in it.
    for path in sorted(touched):
        file = files[path]
        spans = [(s, e) for s, e, _ in residue.spans.get(path, [])]
        emptied: list[Node] = []
        for declaration in (n for n in _walk(file.root) if n.type == "class_declaration"):
            body = declaration.child_by_field_name("body")
            members = [m for m in (body.named_children if body is not None else []) if m.type != "comment"]
            if not members or not all(_inside(spans, m.start_byte + file.offset) for m in members):
                continue
            # Inherited tests run in it, a class attribute configures them,
            # another part may hold more, or something else names it: it
            # stays, emptied.
            if "partial" in _modifiers(declaration) or any(
                c.type in ("base_list", "attribute_list", "type_parameter_list") for c in declaration.children
            ):
                continue
            own = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
            if _named_elsewhere(_text(declaration.child_by_field_name("name")), path, (own[0] + file.offset, own[1] + file.offset), repo_dir):
                continue
            emptied.append(declaration)
        for declaration in emptied:
            start, end = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
            residue.spans[path].append((start + file.offset, end + file.offset, "type"))
            residue.rows.append((path, declaration.start_point[0] + 1, f"empty test class {_text(declaration.child_by_field_name('name'))}"))
        spans = [(s, e) for s, e, _ in residue.spans.get(path, [])]
        if emptied and _reduces_to_nothing(file, spans):
            ignored = {f.resolved for f in source_index.files(repo_dir, (".cs",), with_ignored=True) if f.ignored}
            if path not in ignored and Path(repo_dir).resolve() in Path(path).parents:
                residue.delete.add(path)
                residue.spans.pop(path, None)
                residue.rows.append((path, 1, "file deleted: nothing else was declared in it"))


def _middleware_tests(
    pending: list[tuple[str, Node]],
    files: dict[str, _File],
    residue: Residue,
    middleware: frozenset[str],
    repo_dir: str,
) -> list[tuple[str, Node]]:
    """Delete each test class that tests a deleted middleware: a plain
    top-level class of a test project, named nowhere else, at least one of
    whose methods is a test and every test of which spells the middleware
    or calls a method of the class declared to return one. Its file goes when nothing
    else is declared in it. Returns the spellings still to account for."""
    from flag_cleanup import wrapper_csharp

    classes: dict[tuple[str, int], Node] = {}
    for path, node in pending:
        if _text(node) not in middleware or wrapper_csharp._test_project(path, repo_dir) is not True:
            continue
        owner = node
        while owner is not None and not (owner.type == "class_declaration" and wrapper_csharp._top_level(owner)):
            owner = owner.parent
        if owner is not None:
            classes[(path, owner.start_byte)] = owner
    deleted: dict[str, list[tuple[int, int]]] = {}
    for (path, _), declaration in sorted(classes.items(), key=lambda kv: kv[0]):
        file = files[path]
        if "partial" in _modifiers(declaration) or any(
            c.type in ("base_list", "attribute_list", "type_parameter_list") for c in declaration.children
        ):
            continue
        body = declaration.child_by_field_name("body")
        methods = {
            _text(m.child_by_field_name("name")): m
            for m in (body.named_children if body is not None else [])
            if m.type == "method_declaration"
        }
        # A helper builds the middleware when it is declared to return one.
        spelling = {
            name for name, m in methods.items()
            if ctor_param_csharp._simple_type(m.child_by_field_name("returns")) in middleware
        }
        tests = [m for m in methods.values() if set(wrapper_csharp._attributes(m)) & {"Fact", "Theory"}]

        def exercises(method: Node) -> bool:
            if any(n.type == "identifier" and _text(n) in middleware for n in _walk(method)):
                return True
            return any(
                n.type == "invocation_expression"
                and (f := n.child_by_field_name("function")) is not None
                and f.type == "identifier"
                and _text(f) in spelling
                for n in _walk(method)
            )

        if not tests or not all(exercises(t) for t in tests):
            continue
        start, end = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
        span = (start + file.offset, end + file.offset)
        if _named_elsewhere(_text(declaration.child_by_field_name("name")), path, span, repo_dir):
            continue
        deleted.setdefault(path, []).append(span)
        # A family type nested in it goes with it.
        residue.spans[path] = [x for x in residue.spans.get(path, []) if not (span[0] <= x[0] and x[1] <= span[1])]
        ignored = {f.resolved for f in source_index.files(repo_dir, (".cs",), with_ignored=True) if f.ignored}
        if (
            _reduces_to_nothing(file, deleted[path])
            and path not in ignored
            and Path(repo_dir).resolve() in Path(path).parents
        ):
            residue.delete.add(path)
            residue.spans.pop(path, None)
            residue.rows.append((path, 1, "file deleted: nothing else was declared in it"))
        else:
            residue.spans.setdefault(path, []).append((*span, "type"))
        residue.rows.append(
            (path, declaration.start_point[0] + 1, f"test class {_text(declaration.child_by_field_name('name'))} of a deleted middleware")
        )
    return [
        (path, node)
        for path, node in pending
        if path not in residue.delete and not _inside(deleted.get(path, []), node.start_byte + files[path].offset)
    ]


def _owned_comments(statement: Node, data: bytes, start: int, about: re.Pattern[bytes]) -> int:
    """``start`` moved up over a ``//`` comment block that belongs to
    ``statement`` alone and is ``about`` what the run removes (it names the
    flag or a deleted type): directly above it, with a blank line (or the
    block's ``{``) above the comment and a blank line (or the block's ``}``)
    below the statement. Any other comment is left: it may head a group."""
    node = statement.parent if statement.parent is not None and statement.parent.type == "global_statement" else statement
    comments: list[Node] = []
    previous = node.prev_sibling
    at = node.start_byte
    while previous is not None and previous.type == "comment" and data[previous.end_byte : at].count(b"\n") == 1 and not data[previous.end_byte : at].strip():
        if not previous.text.lstrip().startswith(b"//") or previous.text.lstrip().startswith(b"///"):
            return start
        comments.append(previous)
        at = previous.start_byte
        previous = previous.prev_sibling
    if not comments or not any(about.search(c.text) for c in comments):
        return start
    above = data[: comments[-1].start_byte]
    line_start = above.rfind(b"\n")
    before = above[: line_start] if line_start != -1 else b""
    previous_line = before[before.rfind(b"\n") + 1 :] if before else b""
    if previous_line.strip() and not previous_line.strip().endswith(b"{"):
        return start
    after = data[node.end_byte :]
    rest_of_line, _, following = after.partition(b"\n")
    next_line = following.split(b"\n", 1)[0]
    if rest_of_line.strip() or (next_line.strip() and not next_line.strip().startswith(b"}")):
        return start
    return min(start, comments[-1].start_byte)


def _emptied_test_classes(residue: Residue, originals: dict[str, str], repo_dir: str) -> None:
    """Delete each top-level class of a test project that this run left
    with no member (its tests went with a stub or a sibling), as K5 does
    for one it empties itself: not partial, no base, no attribute, named
    nowhere else. Its file goes when nothing else is declared in it."""
    from flag_cleanup import wrapper_csharp

    ignored: set[str] | None = None
    for path, original in sorted(originals.items()):
        if not path.endswith(".cs") or path in residue.delete or not Path(path).is_file():
            continue
        if wrapper_csharp._test_project(path, repo_dir) is not True:
            continue
        try:
            file = _read(path)
        except (OSError, UnicodeDecodeError):
            continue
        before = _parse(original.lstrip("\ufeff"), "csharp")
        spans = [(s, e) for s, e, _ in residue.spans.get(path, [])]
        emptied: list[Node] = []
        for declaration in (n for n in _walk(file.root) if n.type == "class_declaration"):
            from flag_cleanup import wrapper_csharp as wc

            body = declaration.child_by_field_name("body")
            name = _text(declaration.child_by_field_name("name"))
            if not wc._top_level(declaration) or _inside(spans, declaration.start_byte + file.offset):
                continue
            members = [m for m in (body.named_children if body is not None else []) if m.type != "comment"]
            # With no test left, what supported the tests runs no more: no
            # runner calls it, and anything else naming the class keeps it
            # (`_named_elsewhere`). An attribute may make a member run.
            # A nested type a runner may find (a public `WhenDisabled` with its
            # own `[Fact]`s) is a test class of its own, so an attribute
            # anywhere below, or a nested type that is not private, keeps it.
            support_only = bool(members) and not any(
                n.type == "attribute_list" for m in members for n in _walk(m)
            ) and not any(
                m.type in _NESTED_TYPES and "private" not in _modifiers(m) for m in members
            )
            if members and not support_only:
                continue
            if "partial" in _modifiers(declaration) or any(
                c.type in ("base_list", "attribute_list", "type_parameter_list") for c in declaration.children
            ):
                continue
            had = next(
                (
                    n for n in _walk(before)
                    if n.type == "class_declaration" and _text(n.child_by_field_name("name")) == name
                    and xcs._namespace_of(n) == xcs._namespace_of(declaration)
                ),
                None,
            )
            old_body = had.child_by_field_name("body") if had is not None else None
            if old_body is None or not any(m.type != "comment" for m in old_body.named_children):
                continue
            if members and not any(
                m.type == "method_declaration" and set(wrapper_csharp._attributes(m)) & _TEST_METHOD_ATTRIBUTES
                for m in old_body.named_children
            ):
                continue  # it held no test before either: not a test class this run emptied
            own = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
            if _named_elsewhere(name, path, (own[0] + file.offset, own[1] + file.offset), repo_dir):
                continue
            emptied.append(declaration)
        if not emptied:
            continue
        for declaration in emptied:
            residue.rows.append((path, declaration.start_point[0] + 1, f"empty test class {_text(declaration.child_by_field_name('name'))}"))
        cut = [
            (s + file.offset, e + file.offset)
            for s, e in (ctor_param_csharp.declaration_span(d, file.data[file.offset :]) for d in emptied)
        ]
        if ignored is None:
            ignored = {f.resolved for f in source_index.files(repo_dir, (".cs",), with_ignored=True) if f.ignored}
        if _reduces_to_nothing(file, spans + cut) and path not in ignored and Path(repo_dir).resolve() in Path(path).parents:
            residue.delete.add(path)
            residue.spans.pop(path, None)
            residue.rows.append((path, 1, "file deleted: nothing else was declared in it"))
        else:
            residue.spans.setdefault(path, []).extend((s, e, "type") for s, e in cut)


_NESTED_TYPES = frozenset(
    {
        "class_declaration", "struct_declaration", "record_declaration", "record_struct_declaration",
        "interface_declaration", "enum_declaration", "delegate_declaration",
    }
)

#: Attributes that make a method a test some runner calls.
_TEST_METHOD_ATTRIBUTES = frozenset({"Fact", "Theory", "Test", "TestCase", "TestMethod", "DataTestMethod"})


def _named_elsewhere(name: str, path: str, span: tuple[int, int], repo_dir: str) -> bool:
    """Whether any file spells ``name`` outside ``span`` of ``path``: a
    fixture in ``IClassFixture<T>``, a ``typeof``, a doc reference. Prose
    does not count, as in :func:`_scan`: Markdown, and another language's
    source outside every .NET project's directory."""
    word = _word(frozenset({name}))
    projects: frozenset[Path] | None = None
    for file in _text_files(repo_dir):
        try:
            data = file.read_bytes()
        except OSError:
            return True
        if _binary(data) or file.suffix.lower() in _PROSE_SUFFIXES:
            continue
        if file.suffix.lower() in _FOREIGN_CODE and word.search(data) is not None:
            projects = projects if projects is not None else _dotnet_directories(repo_dir)
            if not any(parent in projects for parent in file.resolve().parents):
                continue
        for match in word.finditer(data):
            if str(file.resolve()) != path or not (span[0] <= match.start() < span[1]):
                return True
    return False


# --- the options class a config sibling read (K7a, K7d) ------------------------

#: Calls that bind an options class to a configuration section.
_BINDERS = frozenset({"Configure", "AddOptions"})
_BINDER_SETTINGS = re.compile(rb"\b(?:ErrorOnUnknownConfiguration|BindNonPublicProperties)\b")
_APPSETTINGS = re.compile(r"^appsettings(?:\.[^/\\]+)?\.json$", re.IGNORECASE)


@dataclass
class _Options:
    """What deleting the options class adds to the transaction."""

    name: str
    deleted: list[tuple[str, str]]
    spans: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)
    delete: set[str] = field(default_factory=set)
    rows: list[tuple[str, int, str]] = field(default_factory=list)
    prose: list[tuple[str, int, str]] = field(default_factory=list)
    rewrites: dict[str, list[tuple[bytes, bytes | None]]] = field(default_factory=dict)
    config: dict[str, str] = field(default_factory=dict)

    def merge(self, residue: Residue) -> None:
        for path, spans in self.spans.items():
            residue.spans.setdefault(path, []).extend(spans)
        residue.delete |= self.delete
        residue.rows += self.rows
        residue.prose += self.prose
        for path, rewrites in self.rewrites.items():
            residue.rewrites.setdefault(path, []).extend(rewrites)
        residue.config.update(self.config)


def _knob(sibling, targets: list[Target], repo_dir: str) -> tuple[str, str] | None:
    """``(options type, property)`` a config sibling's member read:
    ``_options.Enabled`` where ``_options`` is a field of the sibling."""
    parts = sibling.returns.split(".")
    if len(parts) != 2 or not all(re.fullmatch(r"[^\W\d]\w*", p) for p in parts):
        return None
    target = next(
        (
            t for t in targets
            if t.kind == "sibling" and t.name == sibling.owner and t.path == str(Path(sibling.path).resolve())
        ),
        None,
    )
    if target is None:
        return None
    file = _read(target.path)
    node = next(
        (n for n in _walk(file.root) if n.type == "class_declaration" and _text(n.child_by_field_name("name")) == sibling.owner),
        None,
    )
    body = node.child_by_field_name("body") if node is not None else None
    field_node = ctor_param_csharp._field(body, parts[0]) if body is not None else None
    if field_node is None:
        return None
    type_name = ctor_param_csharp._simple_type(ctor_param_csharp._field_type(field_node))
    return (type_name, parts[1]) if type_name is not None else None


def _section_of(value: Node | None, consts: dict[str, str], options: str, full: str = "") -> str | None:
    """The section a binder argument names: ``"Gate"``, or ``O.SectionName``
    (``Ns.O.SectionName`` too, qualified by a tail of the class's full name
    ``full``) for a string constant of the options class."""
    if value is None:
        return None
    if value.type == "string_literal" and not any(c.type == "interpolation" for c in value.children):
        return ctor_param_csharp._literal(value)
    if value.type == "member_access_expression":
        receiver = value.child_by_field_name("expression")
        name = value.child_by_field_name("name")
        if receiver is not None and name is not None and _names_options(receiver, options, full):
            return consts.get(_text(name))
    return None


def _names_options(spelled: Node, options: str, full: str) -> bool:
    """Whether ``spelled`` is ``O`` or a qualified tail of its full name
    (``Webhooks.O`` for ``App.Webhooks.O``, ``global::`` allowed)."""
    text = "".join(_text(spelled).split()).removeprefix("global::")
    return text == options or (bool(full) and text.endswith("." + options) and (full == text or full.endswith("." + text)))


def _binding(
    node: Node, options: str, consts: dict[str, str], rooted: Callable[[Node], bool] = lambda _: False,
    full: str = "", section_local: Callable[[Node], Node | str | None] | None = None,
) -> tuple[Node, str, str] | str | None:
    """``(statement, text, section)`` when a spelling of the options class is
    the type argument of a statement binding it to a section; why not, when
    it binds it some other way; ``None`` when it is no binding."""
    statement = _statement_of(node)
    if statement is None or len(statement.named_children) != 1:
        return None
    invocation = statement.named_children[0]
    if invocation.type != "invocation_expression":
        return None
    receiver, name, generic = _call_name(invocation)
    text = " ".join(_text(statement).split())
    chained = None
    if receiver is not None and receiver.type == "invocation_expression":
        chained = (invocation, _text(name) if name is not None else "")
        invocation = receiver
        receiver, name, generic = _call_name(invocation)
    if name is None or _text(name) not in _BINDERS or not _within(node, generic):
        return None
    if receiver is None or receiver.type != "identifier" or statement.parent is None or statement.parent.type != "block":
        return f"a binding this pass cannot read ({text[:60]})"
    if [ctor_param_csharp._simple_type(t) for t in _type_arguments(generic)] != [options]:
        return f"a binding this pass cannot read ({text[:60]})"

    def section_argument(call: Node, method: str) -> str | None:
        arguments = call.child_by_field_name("arguments")
        items = ctor_param_csharp._items(arguments) if arguments is not None else []
        values = [ctor_param_csharp._expression(a) for a in items]
        if len(values) != 1 or values[0] is None:
            return None
        if method == "BindConfiguration":
            return _section_of(values[0], consts, options, full)
        value = values[0]
        if value.type == "identifier" and section_local is not None:
            held = section_local(value)
            if isinstance(held, str):
                raise _Unrooted(held, "local")
            value = held if held is not None else value
        if value.type != "invocation_expression":
            return None
        config, getter, _ = _call_name(value)
        inner = value.child_by_field_name("arguments")
        inner_items = ctor_param_csharp._items(inner) if inner is not None else []
        if config is None or getter is None or _text(getter) != "GetSection":
            return None
        if not rooted(config):
            raise _Unrooted(_text(config))
        if len(inner_items) != 1:
            return None
        return _section_of(ctor_param_csharp._expression(inner_items[0]), consts, options, full)

    try:
        return _bound_section(statement, text, name, chained, invocation, section_argument)
    except _Unrooted as unrooted:
        if unrooted.args[1:] == ("local",):
            return f"{unrooted.args[0]} ({text[:60]})"
        return (
            f"the binding reads a section of {unrooted.args[0]}, which is not proven to be the "
            f"configuration root ({text[:60]})"
        )


#: Hosts whose ``Configuration`` is the application's root configuration.
_HOST_TYPES = frozenset(
    {
        "WebApplicationBuilder", "HostApplicationBuilder", "IHostApplicationBuilder", "WebApplication",
        "HostBuilderContext", "WebHostBuilderContext",
    }
)
#: The framework namespaces those types live in: a repository type of the
#: same name elsewhere is not one.
_HOST_NAMESPACES = frozenset({"Microsoft.AspNetCore.Builder", "Microsoft.Extensions.Hosting", "Microsoft.AspNetCore.Hosting"})
#: Where every framework type the root proof recognises by name lives.
_FRAMEWORK_NAMESPACES = _HOST_NAMESPACES | {"Microsoft.Extensions.Configuration"}
#: ``(type, method)`` factories returning a host builder.
_HOST_FACTORIES = frozenset(
    {("WebApplication", "CreateBuilder"), ("WebApplication", "CreateSlimBuilder"), ("WebApplication", "CreateEmptyBuilder"),
     ("Host", "CreateApplicationBuilder"), ("Host", "CreateEmptyApplicationBuilder")}
)
#: Host contexts a typed callback parameter may be declared as.
_HOST_CONTEXTS = frozenset({"HostBuilderContext", "WebHostBuilderContext"})
#: Framework host builders whose configuring callbacks pass a host context.
_HOST_BUILDERS = frozenset({"IHostBuilder", "IWebHostBuilder", "HostBuilder", "ConfigureHostBuilder", "ConfigureWebHostBuilder"})
#: The framework's builder methods that return the same builder, a closed
#: list: a call of any other name in a builder chain proves nothing, since a
#: repository extension of that name could return anything.
_BUILDER_CHAIN = frozenset(
    {
        "ConfigureServices", "ConfigureAppConfiguration", "ConfigureHostConfiguration", "ConfigureLogging",
        "ConfigureContainer", "ConfigureDefaults", "ConfigureHostOptions", "ConfigureMetrics",
        "ConfigureWebHostDefaults", "ConfigureWebHost", "UseEnvironment", "UseContentRoot",
        "UseDefaultServiceProvider", "UseServiceProviderFactory", "UseConsoleLifetime",
    }
)
#: ``(type, method)`` factories returning one.
_BUILDER_FACTORIES = frozenset({("Host", "CreateDefaultBuilder"), ("WebHost", "CreateDefaultBuilder")})
#: Builder callbacks whose first lambda parameter is a host context.
_HOST_CALLBACKS = frozenset({"ConfigureServices", "ConfigureAppConfiguration"})
#: Declared types that are always the configuration root.
_CONFIG_ROOTS = frozenset({"IConfigurationRoot", "ConfigurationManager", "IConfigurationManager"})


def _rooted(repo_dir: str) -> Callable[[Node], bool]:
    """Whether a binder's configuration is provably the root, so that
    ``GetSection("Gate")`` names the top-level ``Gate`` key: a host's
    ``….Configuration``; a parameter declared ``IConfigurationRoot`` (or a
    configuration manager); or a parameter declared ``IConfiguration``,
    never reassigned or shadowed in its method, of a method every call of
    which passes ``….Configuration`` for it, or a configuration it built
    itself (``new ConfigurationBuilder()…Build()``, inline or in a local
    never assigned again: a root of its own). An ``IConfigurationSection``
    is an ``IConfiguration`` too, so the declared type alone proves
    nothing. Anything else, a local of the binder's own method included,
    is not proven."""

    def _host(receiver: Node) -> bool:
        """Whether ``receiver`` is provably a host builder or context, whose
        ``Configuration`` is the root: declared with one of
        :data:`_HOST_TYPES` (a parameter, a field, a local), a local
        initialised by a host factory (``WebApplication.CreateBuilder(…)``),
        or the context parameter of ``ConfigureServices``/
        ``ConfigureAppConfiguration``; and no type of that name is declared
        in the repository outside the framework's own namespaces."""
        if receiver.type != "identifier":
            return False
        name = _text(receiver)
        scope = _enclosing(receiver, ("method_declaration", "constructor_declaration", "local_function_statement", "lambda_expression"))
        if scope is None and _enclosing(receiver, ("global_statement",)) is not None:
            # A top-level program: its statements are the scope.
            scope = _enclosing(receiver, ("compilation_unit",))
        while scope is not None:
            if scope.type == "lambda_expression":
                params = _lambda_parameters(scope)
                if name in params:
                    # Typed `(HostBuilderContext ctx, …) =>`: the declaration says so.
                    listed = next((c for c in scope.children if c.type == "parameter_list"), None)
                    for parameter in ctor_param_csharp._parameters(listed) if listed is not None else []:
                        if (n := parameter.child_by_field_name("name")) is not None and _text(n) == name:
                            declared = parameter.child_by_field_name("type")
                            if declared is not None:
                                return _host_type(declared, _HOST_CONTEXTS)
                    # Untyped: only the context of a framework host builder's
                    # own callback, the builder itself proven.
                    call = scope.parent.parent.parent if scope.parent is not None and scope.parent.parent is not None else None
                    receiver, callee, _ = _call_name(call) if call is not None and call.type == "invocation_expression" else (None, None, None)
                    return (
                        callee is not None
                        and _text(callee) in _HOST_CALLBACKS
                        and _repository_methods(repo_dir, frozenset({_text(callee)})) is None
                        and len(params) == 2
                        and params.index(name) == 0
                        and receiver is not None
                        and _host_builder(receiver)
                    )
            else:
                parameters = scope.child_by_field_name("parameters")
                for parameter in ctor_param_csharp._parameters(parameters) if parameters is not None else []:
                    if (n := parameter.child_by_field_name("name")) is not None and _text(n) == name:
                        return _host_type(parameter.child_by_field_name("type"))
                if scope.type == "compilation_unit":
                    # Only the program's own top-level locals.
                    declarators = [
                        d
                        for g in scope.named_children if g.type == "global_statement"
                        for st in g.named_children if st.type == "local_declaration_statement"
                        for d in _declarators(st)
                    ]
                else:
                    declarators = [d for d in _walk(scope) if d.type == "variable_declarator"]
                for declarator in declarators:
                    if ctor_param_csharp._declarator_name(declarator) != name:
                        continue
                    declaration = declarator.parent
                    declared = declaration.child_by_field_name("type") if declaration is not None else None
                    if declared is not None and declared.type != "implicit_type":
                        return _host_type(declared)
                    value = _initial_value(declarator)
                    if value is None or value.type != "invocation_expression":
                        return False
                    factory, made, _ = _call_name(value)
                    return (
                        factory is not None
                        and made is not None
                        and (_text(factory).split(".")[-1], _text(made)) in _HOST_FACTORIES
                        and _framework_name(_text(factory).split(".")[-1], factory)
                    )
            if scope.type == "compilation_unit":
                break
            scope = _enclosing(scope, ("method_declaration", "constructor_declaration", "local_function_statement", "lambda_expression"))
        return False

    def _host_type(type_node: Node | None, kinds: frozenset[str] = _HOST_TYPES) -> bool:
        """Whether a declared type is one of ``kinds``: by its simple name,
        when no repository type of that name lives outside the framework's
        namespaces and no ``using`` alias spells it (in the file, or a
        ``global using`` anywhere)."""
        simple = ctor_param_csharp._simple_type(type_node)
        if simple not in kinds or type_node is None:
            return False
        return _framework_name(simple, type_node)

    def _framework_name(simple: str, at: Node) -> bool:
        """Whether ``simple``, spelled at ``at``, can only mean the
        framework's type of that name: no repository type of the name lives
        outside the framework's namespaces, and no ``using`` alias spells
        it (in the file, a ``global using`` anywhere, a project
        ``<Using Alias>``). Every framework type or member this proof
        recognises by its spelling goes through here."""
        index = xcs.csharp_index(repo_dir)
        if index.spelled_where_unparsed(simple):
            return False
        if not all(info.namespace in _FRAMEWORK_NAMESPACES for info in index.by_last.get(simple, ())):
            return False
        root = at
        while root.parent is not None:
            root = root.parent
        if any(
            n.type == "using_directive" and (alias := n.child_by_field_name("name")) is not None and _text(alias) == simple
            for n in _walk(root)
        ):
            return False
        return not _globally_aliased(simple)

    def _globally_aliased(simple: str) -> bool:
        pattern = re.compile(rb"\bglobal\s+using\s+" + re.escape(simple.encode()) + rb"\s*=")
        project = re.compile(rb"<Using\s+[^>]*Alias=\"" + re.escape(simple.encode()) + rb"\"")
        for source in source_index.files(repo_dir, (".cs", ".csproj", ".props", ".targets"), with_ignored=True):
            try:
                data = source.path.read_bytes()
            except OSError:
                return True
            if (pattern if source.path.suffix == ".cs" else project).search(data):
                return True
        return False

    def _host_builder(receiver: Node) -> bool:
        """Whether ``receiver`` is provably a framework host builder:
        declared ``IHostBuilder``/``IWebHostBuilder``/``IHostApplicationBuilder``
        (or kin), a host's ``.Host``/``.WebHost``, or a configuring call on
        one (``Host.CreateDefaultBuilder(args).ConfigureLogging(…)``)."""
        if receiver.type == "identifier":
            name = _text(receiver)
            scope = _enclosing(receiver, ("method_declaration", "constructor_declaration", "local_function_statement"))
            parameters = scope.child_by_field_name("parameters") if scope is not None else None
            for parameter in ctor_param_csharp._parameters(parameters) if parameters is not None else []:
                if (n := parameter.child_by_field_name("name")) is not None and _text(n) == name:
                    return _host_type(parameter.child_by_field_name("type"), _HOST_BUILDERS)
            return False
        if receiver.type == "member_access_expression":
            member = receiver.child_by_field_name("name")
            inner = receiver.child_by_field_name("expression")
            return member is not None and _text(member) in ("Host", "WebHost") and inner is not None and _host(inner)
        if receiver.type == "invocation_expression":
            inner, made, _ = _call_name(receiver)
            if inner is None or made is None:
                return False
            if (_text(inner).split(".")[-1], _text(made)) in _BUILDER_FACTORIES:
                return _framework_name(_text(inner).split(".")[-1], inner)
            return (
                _text(made) in _BUILDER_CHAIN
                and _repository_methods(repo_dir, frozenset({_text(made)})) is None
                and _host_builder(inner)
            )
        return False


    def _built(node: Node | None, method: Node | None) -> bool:
        """``new ConfigurationBuilder()…Build()``: what ``Build()`` returns
        is a root of its own (``IConfigurationRoot``). The builder may be a
        local initialised by ``new ConfigurationBuilder()`` and never
        assigned again; every call on the way is a framework one (no
        repository method of its name)."""
        if node is None or node.type != "invocation_expression":
            return False
        receiver, made, _ = _call_name(node)
        arguments = node.child_by_field_name("arguments")
        if receiver is None or made is None or _text(made) != "Build" or arguments is None or ctor_param_csharp._items(arguments):
            return False
        calls: set[str] = set()
        while receiver is not None and receiver.type == "invocation_expression":
            receiver, step, _ = _call_name(receiver)
            if step is None:
                return False
            calls.add(_text(step))
        if calls and _repository_methods(repo_dir, frozenset(calls)) is not None:
            return False
        if receiver is not None and receiver.type == "identifier" and method is not None:
            name = _text(receiver)
            declared = [d for d in _walk(method) if d.type == "variable_declarator" and ctor_param_csharp._declarator_name(d) == name]
            assigned = any(
                n.type == "assignment_expression" and (left := n.child_by_field_name("left")) is not None and _text(left) == name
                for n in _walk(method)
            )
            if len(declared) != 1 or assigned:
                return False
            receiver = _initial_value(declared[0])
        return (
            receiver is not None
            and receiver.type == "object_creation_expression"
            and ctor_param_csharp._simple_type(receiver.child_by_field_name("type")) == "ConfigurationBuilder"
            and _framework_name("ConfigurationBuilder", receiver)
        )

    def rooted(node: Node, depth: int = 0) -> bool:
        if node.type == "invocation_expression":
            return depth > 0 and _built(node, _enclosing(node, ("method_declaration", "constructor_declaration", "local_function_statement")))
        if node.type == "member_access_expression":
            member = node.child_by_field_name("name")
            receiver = node.child_by_field_name("expression")
            return (
                member is not None
                and _text(member) == "Configuration"
                and receiver is not None
                and _host(receiver)
            )
        if node.type != "identifier":
            return False
        name = _text(node)
        method = _enclosing(node, ("method_declaration", "constructor_declaration", "local_function_statement"))
        if method is None or _enclosing(node, ("lambda_expression", "anonymous_method_expression")) is not None:
            return False
        if depth > 0:
            # A caller's local holding a configuration it built itself.
            declared = [d for d in _walk(method) if d.type == "variable_declarator" and ctor_param_csharp._declarator_name(d) == name]
            assigned = any(
                n.type == "assignment_expression" and (left := n.child_by_field_name("left")) is not None and _text(left) == name
                for n in _walk(method)
            )
            if len(declared) == 1 and not assigned and _built(_initial_value(declared[0]), method):
                return True
        for other in _walk(method):
            if other.type == "variable_declarator" and ctor_param_csharp._declarator_name(other) == name:
                return False
            if other.type == "assignment_expression":
                left = other.child_by_field_name("left")
                if left is not None and _text(left) == name:
                    return False
        parameters = method.child_by_field_name("parameters")
        listed = ctor_param_csharp._parameters(parameters) if parameters is not None else []
        found = [(i, p) for i, p in enumerate(listed) if (n := p.child_by_field_name("name")) is not None and _text(n) == name]
        if len(found) != 1:
            return False
        index, parameter = found[0]
        declared_node = parameter.child_by_field_name("type")
        declared = ctor_param_csharp._simple_type(declared_node)
        if declared is None or declared_node is None or not _framework_name(declared, declared_node):
            return False
        if declared in _CONFIG_ROOTS:
            return True
        if declared != "IConfiguration" or depth > 0 or method.type != "method_declaration":
            return False
        method_name = _text(method.child_by_field_name("name"))
        extension = bool(listed) and any(c.type == "modifier" and _text(c) == "this" for c in listed[0].children)
        word = _word(frozenset({method_name}))
        calls = 0
        for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
            try:
                data = source.path.read_bytes()
            except OSError:
                return False
            if word.search(data) is None:
                continue
            try:
                current = _parse(data.lstrip(b"\xef\xbb\xbf").decode("utf-8"), "csharp")
            except UnicodeDecodeError:
                return False
            for spelled in (n for n in _walk(current) if n.type == "identifier" and _text(n) == method_name):
                if spelled.parent is not None and spelled.parent.type == "method_declaration":
                    continue
                callee = spelled
                if callee.parent is not None and callee.parent.type == "generic_name":
                    callee = callee.parent
                via_member = callee.parent is not None and callee.parent.type == "member_access_expression" and callee.parent.child_by_field_name("name") == callee
                holder = callee.parent if via_member else callee
                call = holder.parent
                if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != holder:
                    return False  # a method group, or a name this cannot read
                items = ctor_param_csharp._items(call.child_by_field_name("arguments"))
                # `services.Register(…)` passes the receiver for `this`;
                # `Startup.Register(services, …)` passes it first.
                owner = _enclosing(method, ("class_declaration",))
                owner_name = _text(owner.child_by_field_name("name")) if owner is not None else None
                receiver_text = _text(holder.child_by_field_name("expression")) if via_member else ""
                static_form = owner_name is not None and receiver_text.split(".")[-1] == owner_name
                position = index - 1 if extension and via_member and not static_form else index
                argument = next(
                    (a for a in items if (n := a.child_by_field_name("name")) is not None and _text(n) == name),
                    items[position] if 0 <= position < len(items) and all(a.child_by_field_name("name") is None for a in items[: position + 1]) else None,
                )
                value = ctor_param_csharp._expression(argument) if argument is not None else None
                if value is None or not rooted(value, depth + 1):
                    return False
                calls += 1
        return calls > 0

    return rooted


#: Declared types a section local may be written with.
_SECTION_TYPES = frozenset({"IConfigurationSection", "IConfiguration"})


def _section_local(identifier: Node, knob: str, repo_dir: str) -> Node | str | None:
    """The initializer of the local ``identifier`` names, when the binder is
    handed a section held in one: ``var s = configuration.GetSection(…);``
    declared once, before the binding in an enclosing block, and every other
    use of it reads a subsection of another name (``s.GetSection(nameof(
    O.Other))``, ``s.GetSection("Other")``), whose key the removal leaves
    alone. Why not, as a string; None when no such local is declared."""
    name = _text(identifier)
    function = _enclosing(identifier, _SCOPES | {"lambda_expression", "anonymous_method_expression"})
    if function is None:
        return None
    declared = [
        d for d in _walk(function)
        if d.type == "variable_declarator" and ctor_param_csharp._declarator_name(d) == name
    ]
    if len(declared) != 1:
        return None if not declared else f"the section {name} is declared more than once"
    declarator = declared[0]
    declaration = declarator.parent
    statement = declaration.parent if declaration is not None else None
    if (
        declaration is None or declaration.type != "variable_declaration" or len(_declarators(declaration)) != 1
        or statement is None or statement.type != "local_declaration_statement"
        or not any(statement.parent == a for a in _ancestors(identifier))
    ):
        return f"the section {name} is not a local this pass can follow"
    kind = declaration.child_by_field_name("type")
    if kind is None or not (kind.type == "implicit_type" or _text(kind).split(".")[-1] in _SECTION_TYPES):
        return f"the section {name} is not a local this pass can follow"
    value = _initial_value(declarator)
    if value is None:
        return f"the section {name} has no initializer"
    for use in _walk(function):
        if use.type != "identifier" or _text(use) != name or use == identifier:
            continue
        if use.parent == declarator and declarator.child_by_field_name("name") == use:
            continue
        if not _other_subsection(use, knob, repo_dir):
            return f"the section {name} is used in a way this pass cannot follow (line {use.start_point[0] + 1})"
    return value


def _ancestors(node: Node):
    current = node.parent
    while current is not None:
        yield current
        current = current.parent


def _other_subsection(use: Node, knob: str, repo_dir: str) -> bool:
    """``s.GetSection("Other")`` or ``s.GetSection(nameof(O.Other))``, the
    key's first segment not the ``knob`` (configuration ignores case)."""
    access = use.parent
    if access is None or access.type != "member_access_expression" or access.child_by_field_name("expression") != use:
        return False
    member = access.child_by_field_name("name")
    call = access.parent
    if member is None or _text(member) != "GetSection" or call is None or call.type != "invocation_expression":
        return False
    items = ctor_param_csharp._items(call.child_by_field_name("arguments"))
    values = [ctor_param_csharp._expression(a) for a in items]
    if len(values) != 1 or values[0] is None:
        return False
    value = values[0]
    if value.type == "string_literal" and not any(c.type == "interpolation" for c in value.children):
        key = ctor_param_csharp._literal(value) or ""
    else:
        from flag_cleanup import csharp_family

        if csharp_family.declares_nameof(repo_dir):
            return False  # a method of yours named nameof may return anything
        key = csharp_family.nameof_value(value) or ""
    return bool(key) and key.split(":")[0].lower() != knob.lower()


class _Unrooted(Exception):
    """A binder's configuration is not proven to be the root."""


def _bound_section(statement, text, name, chained, invocation, section_argument):
    if _text(name) == "Configure" and chained is None:
        section = section_argument(invocation, "Configure")
    elif _text(name) == "AddOptions" and chained is not None and chained[1] in ("Bind", "BindConfiguration"):
        own = invocation.child_by_field_name("arguments")
        if own is not None and ctor_param_csharp._items(own):
            return f"a binding this pass cannot read ({text[:60]})"
        section = section_argument(chained[0], chained[1])
    else:
        return f"a binding this pass cannot read ({text[:60]})"
    if section is None:
        return f"a binding whose section cannot be read ({text[:60]})"
    return statement, text, section


#: What a constant's value may be built of: literals and the operators
#: between them, never a name (another constant, ``nameof``, a member).
_LITERAL_PARTS = frozenset(
    {"string_literal", "integer_literal", "real_literal", "boolean_literal", "character_literal", "null_literal",
     "binary_expression", "prefix_unary_expression", "parenthesized_expression", "string_content", "escape_sequence"}
)


def _literal_value(value: Node) -> bool:
    """Whether ``value`` is built of literals and operators only."""
    return all(n.type in _LITERAL_PARTS or n.type.endswith("_content") for n in _walk(value) if n.is_named)


def _options_class(name: str, knob: str, repo_dir: str) -> tuple[str, Node, _File, dict[str, str], Node, bool]:
    """The options class's file, declaration, string constants, the knob's
    declaration, and whether it holds another setting (then only the knob
    can go, K7b)."""
    index = xcs.csharp_index(repo_dir)
    infos = index.by_last.get(name, ())
    if len(infos) != 1 or index.spelled_where_unparsed(name):
        raise Kept("", 1, f"the options class {name} is not declared exactly once")
    info = infos[0]
    file = _read(info.path)
    found = [
        n for n in _walk(file.root)
        if n.type in _TYPE_DECLARATIONS and _text(n.child_by_field_name("name")) == name
    ]
    if len(found) != 1 or found[0].type != "class_declaration":
        raise Kept(_rel(info.path, repo_dir), 1, f"the options class {name} is not one plain class")
    node = found[0]
    line = node.start_point[0] + 1
    where = _rel(info.path, repo_dir)
    from flag_cleanup import wrapper_csharp

    if not wrapper_csharp._top_level(node) or _modifiers(node) & {"partial", "static", "abstract"}:
        raise Kept(where, line, f"the options class {name} is nested, partial, static or abstract")
    if any(c.type in ("type_parameter_list", "attribute_list", "base_list") for c in node.children):
        raise Kept(where, line, f"the options class {name} is generic, has a base or carries an attribute")
    if wrapper_csharp.published(info.path, repo_dir):
        raise Kept(where, line, f"the options class {name}'s project may be packed")
    consts: dict[str, str | None] = {}
    seen_knob: Node | None = None
    others = False
    body = node.child_by_field_name("body")
    members = [m for m in (body.named_children if body is not None else []) if m.type != "comment"]
    knob_member = next(
        (m for m in members if m.type == "property_declaration" and _text(m.child_by_field_name("name")) == knob), None
    )
    for member in members:
        attributed = any(c.type == "attribute_list" for c in member.children)
        if attributed and member == knob_member:
            raise Kept(where, member.start_point[0] + 1, f"an attribute on {name}.{knob} ([Required], [ConfigurationKeyName], ...)")
        if attributed and member.type != "property_declaration":
            raise Kept(where, member.start_point[0] + 1, f"an attribute on a member of {name}")
        if member.type == "field_declaration" and "const" in _modifiers(member):
            for declarator in _declarators(member):
                value = _initial_value(declarator)
                key = ctor_param_csharp._declarator_name(declarator)
                if key is None or value is None or not _literal_value(value):
                    raise Kept(where, member.start_point[0] + 1, f"{name} declares a constant whose value is not a literal")
                # A string may name a binding's section; any other literal
                # (`64 * 1024`) names nothing, and `O.Max` stays a constant.
                consts[key] = ctor_param_csharp._literal(value) if value.type == "string_literal" else None
            continue
        if member.type == "property_declaration" and _text(member.child_by_field_name("name")) == knob:
            if _modifiers(member) & {"virtual", "abstract", "override", "static", "new"}:
                raise Kept(where, member.start_point[0] + 1, f"{name}.{knob} is not a plain auto-property")
            accessors = member.child_by_field_name("accessors")
            if accessors is None or any(a.child_by_field_name("body") is not None for a in accessors.named_children if a.type == "accessor_declaration"):
                raise Kept(where, member.start_point[0] + 1, f"{name}.{knob} is not a plain auto-property")
            value = member.child_by_field_name("value")
            if value is not None and not ctor_param_csharp._inert(value):
                raise Kept(where, member.start_point[0] + 1, f"{name}.{knob}'s initial value may run code")
            seen_knob = member
            continue
        if member.type == "property_declaration":
            others = True
            continue
        raise Kept(
            where, member.start_point[0] + 1,
            f"{name} declares {_text(member).split(chr(10))[0].strip()[:50]}, which this pass cannot judge",
        )
    if seen_knob is None:
        raise Kept(where, line, f"{name} does not declare {knob}")
    return info.path, node, file, consts, seen_knob, others


def _options_tier(wrapper: wi.Wrapper, residue: Residue, targets: list[Target], repo_dir: str) -> _Options | None:
    """The options class a config sibling read (``_options.Enabled``), when
    nothing but this family and the statement binding it name it, with its
    binding and the configuration keys the binding read; ``None`` when no
    sibling reads one. :class:`Kept` keeps this tier alone."""
    knobs = {k for s in wrapper.siblings if (k := _knob(s, targets, repo_dir)) is not None}
    if not knobs:
        return None
    if len(knobs) > 1:
        raise Kept("", 1, "the siblings read more than one options setting")
    (name, knob), = knobs
    if name in {t.name for t in targets}:
        return None
    path, node, file, consts, member, others_held = _options_class(name, knob, repo_dir)
    if others_held:
        return _options_property(name, knob, path, node, file, consts, member, residue, targets, repo_dir)
    options = _Options(name, [(f"{xcs._namespace_of(node)}.{name}".lstrip("."), xcs._namespace_of(node))])
    start, end = ctor_param_csharp.declaration_span(node, file.data[file.offset :])
    own = (start + file.offset, end + file.offset)
    if not _reduces_to_nothing(file, [own]):
        options.spans.setdefault(path, []).append((*own, "type"))
    else:
        options.delete.add(path)
        options.rows.append((path, 1, "file deleted: nothing else was declared in it"))
    options.rows.append((path, node.start_point[0] + 1, f"options class {name}"))

    # Every spelling of the options class: inside what the family's
    # transaction already deletes, its own declaration, or a binding.
    scratch = Residue(residue.label, targets)
    names = frozenset({name})
    word = _word(names)
    covered = {p: [(s, e) for s, e, _ in spans] for p, spans in residue.spans.items()}
    covered.setdefault(path, []).append(own)
    sections: set[str] = set()
    binding_projects: set[str] = set()
    for spelled in _scan(names, repo_dir, scratch):
        if spelled in residue.delete or spelled in options.delete:
            continue
        current = _read(spelled)
        if current.root.has_error:
            raise Kept(_rel(spelled, repo_dir), 1, "does not parse")
        mentions = _mentions(current, word, frozenset())
        for node_ in _spellings(current, names):
            at = node_.start_byte + current.offset
            if _inside(covered.get(spelled, []), at):
                continue
            bound = _binding(node_, name, consts, _rooted(repo_dir))
            if isinstance(bound, str):
                raise Kept(_rel(spelled, repo_dir), node_.start_point[0] + 1, bound)
            if bound is None:
                raise Kept(
                    _rel(spelled, repo_dir), node_.start_point[0] + 1,
                    f"a use of the options class {name} this pass cannot remove",
                )
            statement, text, section = bound
            s_start, s_end = ctor_param_csharp.declaration_span(statement, current.data[current.offset :])
            span = (s_start + current.offset, s_end + current.offset)
            covered.setdefault(spelled, []).append(span)
            options.spans.setdefault(spelled, []).append((*span, "statement"))
            options.rows.append((spelled, statement.start_point[0] + 1, f"binding {text}"))
            sections.add(section)
            binding_projects.add(spelled)
        for mention in mentions:
            if _inside(covered.get(spelled, []), mention.at):
                continue
            if mention.kind == "cref" and mention.rewrite is not None:
                options.rewrites.setdefault(spelled, []).append(mention.rewrite)
                options.prose.append((spelled, mention.line, _deleted_cref(mention.rewrite[0])))
            elif mention.kind == "prose":
                options.prose.append((spelled, mention.line, mention.text))
            else:
                raise Kept(_rel(spelled, repo_dir), mention.line, f"a {mention.kind} names the options class {name}")
    options.prose += scratch.prose
    if len(sections) > 1:
        raise Kept("", 1, f"{name} is bound to more than one section ({', '.join(sorted(sections))})")
    if sections:
        _config_keys(options, sections.pop(), knob, binding_projects, residue, repo_dir)
    return options


#: ASP.NET Core attributes whose strings name routes, tags, endpoints and
#: content types: none reads configuration.
_INERT_ATTRIBUTES = frozenset(
    {
        "Tags", "Route", "HttpGet", "HttpPost", "HttpPut", "HttpDelete", "HttpPatch", "HttpHead", "HttpOptions",
        "Produces", "Consumes", "EndpointName", "EndpointGroupName", "EndpointSummary", "EndpointDescription",
    }
)


def _inert_attribute_string(data: bytes, at: int, repo_dir: str) -> bool:
    """Whether the C# string at byte ``at`` is a positional argument of one
    of :data:`_INERT_ATTRIBUTES`, spelled where the checkout declares no
    type of that name (bare or with ``Attribute``)."""
    bom = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    try:
        text = data[bom:].decode("utf-8")
    except UnicodeDecodeError:
        return False
    root = _parse(text, "csharp")
    if at < bom or root.has_error:
        return False
    node = root.descendant_for_byte_range(at - bom, at - bom + 1)
    while node is not None and node.type not in ("string_literal", "verbatim_string_literal", "raw_string_literal"):
        node = node.parent
    argument = node.parent if node is not None else None
    if (
        argument is None
        or argument.type != "attribute_argument"
        or argument.child_by_field_name("name") is not None
        or any(c.type in ("name_equals", "name_colon") or not c.is_named and _text(c) in ("=", ":") for c in argument.children)
    ):
        return False
    attribute = argument.parent.parent if argument.parent is not None else None
    name = attribute.child_by_field_name("name") if attribute is not None and attribute.type == "attribute" else None
    if name is None:
        return False
    simple = re.sub(r"\s+", "", _text(name)).removeprefix("global::").rsplit(".", 1)[-1].removesuffix("Attribute")
    if simple not in _INERT_ATTRIBUTES:
        return False
    from flag_cleanup import wrapper_csharp as wc

    index = xcs.csharp_index(repo_dir)
    return (
        not index.may_declare_type(simple)
        and not index.may_declare_type(simple + "Attribute")
        # `using Route = My.ConfigSectionAttribute;` makes the name another type.
        and not wc.aliased_anywhere(repo_dir, frozenset({simple, simple + "Attribute"}))
    )


def _config_keys(
    options: _Options,
    section: str,
    knob: str,
    bindings: set[str],
    residue: Residue,
    repo_dir: str,
    exempt: dict[str, list[tuple[int, int]]] | None = None,
    whole: bool = True,
    bound: dict[str, list[tuple[int, int]]] | None = None,
) -> None:
    """Remove ``section:knob`` from every ``appsettings*.json`` of a project
    that can load the binding, or keep the options tier: a configuration key
    the run cannot see the end of (a string in C#, an environment variable,
    a chart's values, a binder setting that rejects unknown keys) may be
    read by something this run does not delete."""
    from flag_cleanup import csharp_family

    binding_files = {str(Path(b).resolve()) for b in bindings}
    declared = _repository_methods(
        repo_dir, _BINDING_MEMBERS, _GENERIC_BINDERS,
        could_bind=lambda node, at: _could_be_the_binding(node, at, binding_files, repo_dir),
    )
    if declared is not None:
        raise Kept(
            declared[0], declared[1],
            f"the repository declares its own {declared[2]}, so the binding may not be the framework's",
        )
    path_keys = [part for part in section.split(":") if part]
    if not path_keys:
        raise Kept("", 1, f"the options section {section!r} is empty")
    joined = "(?:__|:)".join(re.escape(part) for part in [*path_keys, knob])
    # `MYAPP_Gate__Enabled`: an environment prefix ends in `_`, so only a
    # letter or digit before the key makes it another key.
    spelled = re.compile(rf"(?<![A-Za-z0-9]){joined}(?![\w])".encode(), re.IGNORECASE)
    flat = re.compile(rb"""["']""" + re.escape(":".join([*path_keys, knob]).encode()) + rb"""["']""", re.IGNORECASE)
    yaml_key = re.compile(rf"^[ \t-]*{re.escape(path_keys[-1])}[ \t]*:".encode(), re.IGNORECASE | re.MULTILINE)
    # With the class gone any read of the section binds nothing of it; with
    # the class staying (K7b) only a read of the section whole, or of the
    # key itself, can reach the removed property.
    tail = rb"""(?::[^"']*)?""" if whole else rb"""(?::""" + re.escape(knob.encode()) + rb""")?"""
    quoted = re.compile(rb"""["']""" + re.escape(section.encode()) + tail + rb"""["']""", re.IGNORECASE)
    # A JSON file sets a section only under it as an object KEY: a data file
    # listing the word as an array element or a string value is none.
    # The .NET JSON provider reads comments, so one may sit before the colon.
    json_key = re.compile(
        rb'"' + re.escape(section.encode()) + tail + rb'"(?:\s|/\*.*?\*/|//[^\n]*)*:', re.IGNORECASE | re.DOTALL
    )
    graph = csharp_family.project_graph(repo_dir)
    projects = xcs._project_dirs(repo_dir)
    homes = {p for b in bindings for p in csharp_family._enclosing(b, projects, repo_dir)}

    def loads(config: Path) -> bool | None:
        enclosing = csharp_family._enclosing(str(config.resolve()), projects, repo_dir)
        if not enclosing or graph is None:
            return None
        pending, seen = list(enclosing), set()
        while pending:
            current = pending.pop()
            if current in homes:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(graph.get(current, ()))
        return False

    # The checkout's configuration reads as a closed world: when every key
    # they read is known, only one of them can read the section, and a string
    # that merely spells it (a constant naming something else, a tag) reads
    # nothing. When one is not known, every such string counts, as before.
    skip: dict[str, list[tuple[int, int]]] = {}
    for spans in (
        {p: [(a, b) for a, b, _ in v] for p, v in residue.spans.items()},
        {p: [(a, b) for a, b, _ in v] for p, v in options.spans.items()},
        exempt or {},
        bound or {},
    ):
        for p, v in spans.items():
            skip.setdefault(p, []).extend(v)
    reads, open_world = csharp_config_reads.closed_keys(
        repo_dir, skip, set(residue.delete) | set(options.delete), csharp_config_reads.in_process(repo_dir, bindings)
    )
    if reads is not None:
        read = csharp_config_reads.reads_section(reads, section, None if whole else knob)
        if read is not None:
            raise Kept(
                _rel(read.path, repo_dir), read.line,
                f"a configuration read of the key {read.key!r} may read the section {section}",
            )
    for file in _text_files(repo_dir):
        try:
            data = file.read_bytes()
        except OSError as exc:
            raise Kept(_rel(str(file), repo_dir), 1, f"could not be read: {exc}") from exc
        if _binary(data):
            continue
        resolved = str(file.resolve())
        suffix = file.suffix.lower()
        if suffix == ".cs":
            if resolved in residue.delete or resolved in options.delete:
                continue
            if _BINDER_SETTINGS.search(data):
                match = _BINDER_SETTINGS.search(data)
                raise Kept(_rel(resolved, repo_dir), _line(data, match.start()), "a binder setting rejects unknown configuration keys")
            covered = [(s, e) for s, e, _ in residue.spans.get(resolved, []) + options.spans.get(resolved, [])]
            covered += (exempt or {}).get(resolved, [])
            for match in quoted.finditer(data):
                if reads is not None and not csharp_config_reads.string_argument(data, match.start(), repo_dir, resolved):
                    continue  # a closed world: only a string handed to another call may be a key
                if not _inside(covered, match.start()) and not _inert_attribute_string(data, match.start(), repo_dir):
                    raise Kept(
                        _rel(resolved, repo_dir), _line(data, match.start()),
                        f"a string reads the configuration section {section}",
                    )
            continue
        if suffix in _PROSE_SUFFIXES:
            continue
        if _APPSETTINGS.match(file.name):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Kept(_rel(resolved, repo_dir), 1, "the file is not UTF-8, so it is never rewritten") from exc
            flat_key = flat.search(data)
            if flat_key is not None:
                raise Kept(
                    _rel(resolved, repo_dir), _line(data, flat_key.start()),
                    f"{section}:{knob} is written as a flat key, which this pass does not edit",
                )
            try:
                after, removed = appsettings_edit.remove_keys(text, path_keys, [knob])
            except (appsettings_edit.ConfigError, ValueError) as exc:
                raise Kept(_rel(resolved, repo_dir), 1, f"cannot remove {section}:{knob} exactly: {exc}") from exc
            if not removed:
                continue
            loaded = loads(file)
            if loaded is None:
                raise Kept(_rel(resolved, repo_dir), 1, f"{section}:{knob} is set in a file no project can be tied to")
            if not loaded:
                options.rows.append((resolved, 1, f"left {section}:{knob}: its project cannot bind {options.name}"))
                continue
            options.config[resolved] = after
            for key in removed:
                options.rows.append((resolved, 1, f"configuration key {key}"))
            continue
        match = spelled.search(data)
        if match is None and suffix in (".json", ".yaml", ".yml", ".xml", ".config"):
            if suffix == ".json":
                match = json_key.search(data)
                if match is not None and not whole and not _json_may_set(data, [*path_keys, knob]):
                    match = None
            else:
                match = quoted.search(data) or (yaml_key.search(data) if suffix in (".yaml", ".yml") else None)
        if match is not None:
            raise Kept(
                _rel(resolved, repo_dir), _line(data, match.start()),
                f"the configuration section {section} is set outside appsettings (environment, chart or manifest)",
            )


#: Framework members the binding proof recognises by name.
_BINDING_MEMBERS = frozenset({"Configure", "AddOptions", "Bind", "BindConfiguration", "GetSection"})
#: The binders always called with the options class as a type argument.
_GENERIC_BINDERS = frozenset({"Configure", "AddOptions"})


def _extension(method: Node) -> bool:
    """Whether ``method``'s first parameter carries ``this``."""
    parameters = method.child_by_field_name("parameters")
    listed = ctor_param_csharp._parameters(parameters) if parameters is not None else []
    return bool(listed) and any(c.type == "modifier" and _text(c) == "this" for c in listed[0].children)


def _could_be_the_binding(method: Node, path: str, binding_files: set[str], repo_dir: str = "") -> bool:
    """Whether the declaration ``method`` of ``path`` could be what a binding
    call (``services.Configure<O>(…)``, ``.Bind(section)``) resolves to
    instead of the framework's. Everything may be, except a method that is
    private: declared ``private``, or with no access modifier inside a class,
    struct or record (never an interface, whose members are public), that is no
    extension method and sits in a file with no binding call. A local function
    is private to its own method and counts the same way. A ``partial`` type
    is one type: a binding call in ANY of its parts reaches the method, and a
    part this cannot find or read counts as one."""
    if method.type == "method_declaration":
        if _extension(method):
            return True
        owner = method.parent.parent if method.parent is not None else None
        modifiers = ctor_param_csharp._modifiers(method)
        access = modifiers & {"public", "protected", "internal", "private"}
        if "private" in access and access != {"private"}:
            return True  # `private protected`
        if access != {"private"} and not (
            not access and owner is not None and owner.type in ("class_declaration", "struct_declaration", "record_declaration")
        ):
            return True
    elif method.type != "local_function_statement":
        return True
    if path in binding_files:
        return True
    owner = method.parent.parent if method.parent is not None else None
    if owner is not None and "partial" in ctor_param_csharp._modifiers(owner):
        name = owner.child_by_field_name("name")
        index = xcs.csharp_index(repo_dir)
        spelled = _text(name) if name is not None else ""
        if not spelled or index.unreadable or index.spelled_where_unparsed(spelled):
            return True
        return any(info.path in binding_files for info in index.by_last.get(spelled, ()))
    return False


def _repository_methods(
    repo_dir: str,
    names: frozenset[str],
    generic_only: frozenset[str] = frozenset(),
    vendored: tuple[str, ...] = (),
    extensions_only: bool = False,
    could_bind: Callable[[Node, str], bool] | None = None,
) -> tuple[str, int, str] | None:
    """``(path, line, name)`` of a method the repository declares under one
    of ``names``: an extension method of that name could be what a call
    binds to instead of the framework's. A method without type parameters
    named in ``generic_only`` is not one: the calls asked about pass a type
    argument there. A namespace starting with one of ``vendored`` is the
    framework's own, copied or stubbed into the repository. With
    ``extensions_only``, only an extension method counts: the calls asked
    about are made on a value of a library type."""
    word = _word(names)
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            data = source.path.read_bytes()
        except OSError:
            return (source.resolved, 1, "unreadable file")
        if word.search(data) is None:
            continue
        try:
            root = _parse(data.lstrip(b"\xef\xbb\xbf").decode("utf-8"), "csharp")
        except UnicodeDecodeError:
            return (source.resolved, 1, "file that is not UTF-8")
        for node in _walk(root):
            if node.type in ("method_declaration", "local_function_statement"):
                name = node.child_by_field_name("name")
                if name is None or _text(name) not in names:
                    continue
                namespace = xcs._namespace_of(node)
                if namespace in _FRAMEWORK_NAMESPACES or namespace.startswith(("Microsoft.Extensions.", *vendored)):
                    continue  # the framework's own, vendored or stubbed
                if extensions_only and not _extension(node):
                    continue
                if could_bind is not None and not could_bind(node, source.resolved):
                    continue
                if _text(name) in generic_only and not any(c.type == "type_parameter_list" for c in node.children):
                    continue  # `x.Name<T>(…)` binds only to a generic method
                return (source.resolved, node.start_point[0] + 1, f"{_text(name)}(…)")
    return None


def _options_property(
    name: str,
    knob: str,
    path: str,
    node: Node,
    file: _File,
    consts: dict[str, str],
    member: Node,
    residue: Residue,
    targets: list[Target],
    repo_dir: str,
) -> _Options:
    """K7b: the options class holds other settings and stays; only the knob
    property the sibling read goes, with its configuration key, when every
    mention that may be it is inside this transaction. Judged by the same
    verdicts as a wrapper's member (:func:`wrapper_csharp.leftovers` on a
    property-wrapper standing for ``O.Knob``): project reachability,
    family-free files, receivers and by-name routes."""
    from flag_cleanup import wrapper_csharp

    where = _rel(path, repo_dir)
    line = member.start_point[0] + 1
    index = xcs.csharp_index(repo_dir)
    full = f"{xcs._namespace_of(node)}.{name}".lstrip(".")
    if any(name in info.supertypes for infos in index.by_full.values() for info in infos):
        raise Kept(where, line, f"a type derives from the options class {name}")
    start, end = ctor_param_csharp.declaration_span(member, file.data[file.offset :])
    span = (start + file.offset, end + file.offset)
    stand_in = wi.Wrapper(
        path=path,
        language="csharp",
        name=knob,
        owner=name,
        package=xcs._namespace_of(node),
        line=line,
        start=member.start_byte + file.offset,
        end=member.end_byte + file.offset,
        kind="property",
    )
    covered: dict[str, list[tuple[int, int]]] = {p: [(a, b) for a, b, _ in spans] for p, spans in residue.spans.items()}
    covered.setdefault(path, []).append(span)
    lines: dict[str, list[tuple[int, int]]] = {}
    for spelled, spans in covered.items():
        try:
            data = Path(spelled).read_bytes()
        except OSError:
            continue
        lines[spelled] = [(_line(data, a), _line(data, max(a, b - 1))) for a, b in spans]
    # The class stays, and so do its bindings: they tell which key it read.
    sections: set[str] = set()
    bindings: set[str] = set()
    bound_spans: dict[str, list[tuple[int, int]]] = {}
    scratch = Residue(residue.label, targets)
    for spelled in _scan(frozenset({name}), repo_dir, scratch):
        current = _read(spelled)
        for node_ in _spellings(current, frozenset({name})):
            locals_: list[Node] = []

            def section_local(held: Node, locals_: list[Node] = locals_) -> Node | str | None:
                found = _section_local(held, knob, repo_dir)
                if isinstance(found, Node):
                    locals_.append(found)
                return found

            bound = _binding(node_, name, consts, _rooted(repo_dir), full=full, section_local=section_local)
            if isinstance(bound, str):
                raise Kept(_rel(spelled, repo_dir), node_.start_point[0] + 1, bound)
            if bound is not None:
                sections.add(bound[2])
                bindings.add(spelled)
                # The class's own binding reads the section: what is judged is
                # every other read.
                for held in (bound[0], *locals_):
                    bound_spans.setdefault(str(Path(spelled).resolve()), []).append(
                        (held.start_byte + current.offset, held.end_byte + current.offset)
                    )
    if len(sections) > 1:
        raise Kept("", 1, f"{name} is bound to more than one section ({', '.join(sorted(sections))})")
    for mention_path, mention_line, text in wrapper_csharp.leftovers(repo_dir, stand_in):
        resolved = str(Path(mention_path).resolve())
        if resolved in residue.delete:
            continue
        if any(a <= mention_line <= b for a, b in lines.get(resolved, [])):
            continue
        if len(sections) == 1 and _other_section_key(resolved, mention_line, text, next(iter(sections)), knob, repo_dir):
            continue
        if (
            _json_literal(text)
            and _json_inert(repo_dir, name) is None
            and not _json_written_to_a_source(repo_dir, name, resolved)
        ):
            continue
        raise Kept(
            _rel(resolved, repo_dir), mention_line,
            f"{name}.{knob} may still be read here ({' '.join(text.split())[:60]})",
        )
    properties = {
        _text(m.child_by_field_name("name"))
        for m in (node.child_by_field_name("body").named_children if node.child_by_field_name("body") is not None else [])
        if m.type == "property_declaration"
    } - {knob}
    own_span = ctor_param_csharp.declaration_span(node, file.data[file.offset :])
    _flows_only_into_reads(
        name, properties, {path: [(own_span[0] + file.offset, own_span[1] + file.offset)]}, covered, consts, repo_dir,
        residue.delete, full=full,
    )
    options = _Options(name, [])
    options.spans.setdefault(path, []).append((*span, "member"))
    options.rows.append((path, line, f"options property {name}.{knob}"))
    if sections:
        own = ctor_param_csharp.declaration_span(node, file.data[file.offset :])
        _config_keys(
            options, sections.pop(), knob, bindings, residue, repo_dir,
            exempt={path: [(own[0] + file.offset, own[1] + file.offset)]}, whole=False, bound=bound_spans,
        )
    return options


#: Configuration reads taking a key as their first argument.
_CONFIG_READS = frozenset({"GetValue", "GetSection", "GetRequiredSection"})
_CONFIG_PATH = re.compile(r"[A-Za-z_][\w.]*(?::[A-Za-z_][\w.]*)+")


def _other_section_key(path: str, line: int, text: str, section: str, knob: str, repo_dir: str) -> bool:
    """Whether the leftover mention ``text`` at ``path:line`` is a plain
    string literal that is a configuration key of another section than the
    options class's ``section`` (``"Quartz:Enabled"`` for a class bound to
    ``"Scheduled"``), passed straight to the configuration library: the
    first argument of ``GetValue``/``GetSection``/``GetRequiredSection`` (no
    checkout method of those names) or an indexer's only argument. It reads
    that key, which the run neither removes nor changes, and a string with a
    ``:`` names no member. Keys compare ignoring case, as configuration
    does."""
    literal = text.strip()
    if not (literal.startswith('"') and literal.endswith('"')) or "\\" in literal:
        return False
    key = literal[1:-1]
    if not _CONFIG_PATH.fullmatch(key):
        return False
    *prefix, last = key.split(":")
    if last.lower() != knob.lower() or ":".join(prefix).lower() == section.lower():
        return False
    if any(part.lower() == knob.lower() for part in prefix):
        return False  # the name again, as a section: not settled
    file = _read(path)
    found = [
        n for n in _walk(file.root)
        if n.type == "string_literal" and n.start_point[0] + 1 == line and _text(n) == literal
    ]
    if len(found) != 1:
        return False
    node = found[0]
    argument = node.parent
    if argument is None or argument.type != "argument" or argument.child_by_field_name("name") is not None:
        return False
    holder = argument.parent
    if holder is None:
        return False
    if holder.type == "element_binding_expression":
        return _in_memory_key(holder, repo_dir)
    items = ctor_param_csharp._items(holder)
    if holder.type == "bracketed_argument_list":
        return (
            len(items) == 1
            and holder.parent is not None
            and holder.parent.type == "element_access_expression"
            and not _declares_string_indexer(repo_dir)
        )
    call = holder.parent
    if holder.type != "argument_list" or call is None or call.type != "invocation_expression" or not items or items[0] != argument:
        return False
    receiver, method, _ = _call_name(call)
    if receiver is None or method is None or _text(method) not in _CONFIG_READS:
        return False
    return _repository_methods(repo_dir, frozenset({_text(method)})) is None


def _in_memory_key(binding: Node, repo_dir: str) -> bool:
    """Whether ``binding`` (``["K"]`` of an object initializer) is a key of
    ``new Dictionary<string, string>`` (``string?`` values too) passed
    straight to ``AddInMemoryCollection(…)``, with no checkout method of that
    name: it sets the configuration value of that key, and nothing else
    reads the dictionary."""
    assignment = binding.parent
    if assignment is None or assignment.type != "assignment_expression" or assignment.child_by_field_name("left") != binding:
        return False
    initializer = assignment.parent
    creation = initializer.parent if initializer is not None and initializer.type == "initializer_expression" else None
    if creation is None or creation.type != "object_creation_expression":
        return False
    type_node = creation.child_by_field_name("type")
    spelled = re.sub(r"\s+", "", _text(type_node)) if type_node is not None else ""
    if spelled.removeprefix("System.Collections.Generic.") not in (
        "Dictionary<string,string>", "Dictionary<string,string?>",
    ) or creation.child_by_field_name("arguments") is not None and ctor_param_csharp._items(creation.child_by_field_name("arguments")):
        return False
    argument = creation.parent
    arguments = argument.parent if argument is not None and argument.type == "argument" else None
    call = arguments.parent if arguments is not None and arguments.type == "argument_list" else None
    if call is None or call.type != "invocation_expression" or argument.child_by_field_name("name") is not None:
        return False
    _, method, _ = _call_name(call)
    if method is None or _text(method) != "AddInMemoryCollection":
        return False
    return _repository_methods(repo_dir, frozenset({"AddInMemoryCollection"})) is None


# --- a JSON text that names the setting (K7b) ----------------------------------
#
# `"{\"enabled\":true}"` spells the options class's knob as a JSON property.
# A JSON text reaches a member by that name only through something that reads
# it as JSON into a type: a configuration provider fed in-memory text, a
# deserializer, or model binding a request body to a parameter. When none of
# them in the checkout can produce a value of the options class (or of a type
# leading to it), the literal is a string like any other, and the knob's
# removal cannot change what it means.

#: Configuration sources that read JSON (or another format) from text the
#: program holds rather than from a file the options class is bound to.
_STREAM_SOURCES = re.compile(
    r"\b(?:AddJsonStream|JsonConfigurationSource|JsonStreamConfigurationSource|StreamConfigurationSource"
    r"|AddIniStream|AddXmlStream|AddKeyPerFile)\b|\bAdd\w*Stream\s*\("
)
#: Calls that build a value of a type out of JSON (System.Text.Json,
#: Newtonsoft.Json, System.Net.Http.Json and the like).
_DESERIALIZERS = frozenset(
    {
        "Deserialize", "DeserializeAsync", "DeserializeAsyncEnumerable", "DeserializeObject", "DeserializeAnonymousType",
        "PopulateObject", "Populate", "GetFromJsonAsync", "GetFromJsonAsAsyncEnumerable", "ReadFromJsonAsync",
        "ReadFromJsonAsAsyncEnumerable", "ReadAsAsync", "ToObject", "FromJson", "ReceiveJson", "GetJsonAsync",
    }
)
_DESERIALIZER_WORDS = re.compile(r"\b(?:" + "|".join(sorted(_DESERIALIZERS)) + r")\b")
#: Types a JSON text may fill with anything.
_OPEN_TYPES = frozenset({"object", "Object", "System.Object", "dynamic"})
#: Wrappers the container fills, never a request body.
_OPTIONS_WRAPPERS = re.compile(r"^(?:global::)?(?:Microsoft\.Extensions\.Options\.)?IOptions(?:Monitor|Snapshot)?<.+>$")
_JSON_INERT: dict[tuple[str, str], str | None] = {}
#: Whether code in reach of the options class adds a JSON file as a
#: configuration source (``AddJsonFile``), per :func:`_json_inert`'s key.
_JSON_FILE_SOURCES: dict[tuple[str, str], bool] = {}
_ADDS_JSON_FILE = re.compile(r"\bAddJsonFile\b")
#: A file this C# file's code may write text to.
_WRITES_FILES = re.compile(
    r"\bFile\s*\.\s*(?:WriteAll|AppendAll|Create|OpenWrite|Open\b|Copy|Move|Replace)\w*"
    r"|\bStreamWriter\b|\bFileStream\b|\bFileInfo\b"
)


def _json_written_to_a_source(repo_dir: str, name: str, path: str) -> bool:
    """Whether a JSON literal in ``path`` may be written to a file that
    configuration then reads: the file writes files, and code in reach of
    the options class adds a JSON file as a source."""
    _json_inert(repo_dir, name)
    if not _JSON_FILE_SOURCES.get((repo_dir, name), True):
        return False
    try:
        text = Path(path).read_bytes().decode("utf-8", "replace")
    except OSError:
        return True
    return _WRITES_FILES.search(text) is not None


class _JsonPairs(list):
    """A JSON object's ``(key, value)`` pairs, in order, duplicates kept."""


def _json_may_set(data: bytes, path: list[str]) -> bool:
    """Whether a JSON file may set the configuration key ``path`` (its
    section's parts, then the key): unless it parses as strict JSON, yes;
    else whether some value's configuration path, flattened the way the
    .NET JSON provider flattens one (object keys and array indexes joined by
    ``:``, an empty object or array a value of its own), holds ``path`` as a
    run of parts at any depth, ignoring case."""
    import json

    try:
        # Every pair kept: a key written twice is read for each.
        tree = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_JsonPairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return True
    wanted = [p.lower() for p in path]

    def holds(parts: list[str]) -> bool:
        return any(parts[i : i + len(wanted)] == wanted for i in range(len(parts) - len(wanted) + 1))

    stack: list[tuple[object, list[str]]] = [(tree, [])]
    while stack:
        value, parts = stack.pop()
        children = (
            [(str(k), v) for k, v in value] if isinstance(value, _JsonPairs)
            else [(str(i), v) for i, v in enumerate(value)] if isinstance(value, list)
            else None
        )
        if not children:
            if holds(parts):
                return True
            continue
        for key, child in children:
            stack.append((child, parts + [p.lower() for p in key.split(":")]))
    return False


def _json_literal(text: str) -> bool:
    """Whether ``text`` is a C# string literal whose value is a JSON object
    or array (regular with only ``\\"``/``\\\\`` escapes, verbatim, or raw)."""
    import json

    literal = text.strip()
    value: str | None = None
    if literal.startswith('"""') and literal.endswith('"""') and len(literal) >= 6:
        value = literal[3:-3]
    elif literal.startswith('@"') and literal.endswith('"') and len(literal) >= 3:
        value = literal[2:-1].replace('""', '"')
    elif literal.startswith('"') and literal.endswith('"') and len(literal) >= 2:
        body = literal[1:-1]
        if re.search(r'\\[^"\\]', body):
            return False
        value = re.sub(r'\\(["\\])', r"\1", body)
    if value is None or not value.strip().startswith(("{", "[")):
        return False
    try:
        return isinstance(json.loads(value), (dict, list))
    except ValueError:
        return False


def _json_inert(repo_dir: str, name: str) -> str | None:
    """``None`` when no JSON text in the checkout can become a value of the
    options class ``name``; else what may (a file and a reason). Refused:
    any configuration source built from in-memory text; any deserializer
    call (``Deserialize<T>``, ``Deserialize(…, typeof(T))``,
    ``GetFromJsonAsync<T>``, ``ReadFromJsonAsync<T>``, …) whose ``T`` spells
    the class or a type that leads to it, is ``object``/``dynamic``, names a
    type parameter, or cannot be read (no type argument and no ``typeof``, a
    ``Populate``); any parameter of a method, local function or lambda (what
    model binding fills from a request body) whose type spells the class or
    a type leading to it, an ``IOptions…<T>`` aside; any file that does not
    parse whole or cannot be read, and any Razor or other .NET markup file
    spelling one of these words. Only files whose project can reference the
    class's (:func:`csharp_family.reaches`) are read: no other code can make
    a value of the class or configure it."""
    key = (repo_dir, name)
    if key in _JSON_INERT:
        return _JSON_INERT[key]
    from flag_cleanup import csharp_family

    index = xcs.csharp_index(repo_dir)
    taint = csharp_family._taint(repo_dir, frozenset({name}), frozenset(index.by_last), frozenset(index.by_full))
    leads = frozenset(taint.family | taint.tainting) | {name}
    # Only code whose project can reference the class's can make a value of
    # it, or configure it (`reaches`, as for assembly scans).
    projects_all = xcs._project_dirs(repo_dir)
    homes = [csharp_family._enclosing(info.path, projects_all, repo_dir) for info in index.by_last.get(name, ())]
    family = types.SimpleNamespace(
        projects=frozenset(p for home in homes for p in home),
        homeless=not homes or any(not home for home in homes),
    )
    leading = re.compile(r"(?<![\w@])@?(?:" + "|".join(re.escape(n) for n in sorted(leads)) + r")(?!\w)")
    reason: str | None = None
    # Read first, judged after: whether a `JsonTypeInfo` argument may make a
    # value of the class depends on every source-generation context in reach.
    readers: list[tuple[str, Node]] = []
    adds_json_file = False
    for source in source_index.files(repo_dir, None, with_ignored=True):
        lowered = source.path.name.lower()
        csharp = lowered.endswith(".cs")
        if not csharp and not lowered.endswith(DOTNET_GUEST_EXTENSIONS["dotnet_guest"]):
            continue
        try:
            text = Path(source.resolved).read_bytes().decode("utf-8", "replace")
        except OSError:
            reason = f"{source.path}: could not be read"
            break
        streams = _STREAM_SOURCES.search(text) is not None
        deserializes = _DESERIALIZER_WORDS.search(text) is not None
        spells = leading.search(text) is not None
        contexts = _TYPE_INFO_WORDS.search(text) is not None
        json_file = _ADDS_JSON_FILE.search(text) is not None
        if not (streams or deserializes or spells or contexts or json_file) or not csharp_family.reaches(
            repo_dir, source.resolved, family
        ):
            continue
        if json_file:
            adds_json_file = True
        if streams:
            reason = f"{source.path}: a configuration source built from in-memory text"
            break
        if not csharp:
            reason = f"{source.path}: a markup file this cannot read deserializes or names {name}"
            break
        root = _parse(text.lstrip("\ufeff"), "csharp")
        if root.has_error:
            reason = f"{source.path}: does not parse whole"
            break
        readers.append((str(source.path), root))
    if reason is None:
        type_info = None
        for where, root in readers:
            type_info = _type_info_reason(root, leads, where)
            if type_info is not None:
                break
        for where, root in readers:
            reason = _json_reader(root, leads, where, type_info, repo_dir)
            if reason is not None:
                break
    _JSON_INERT[key] = reason
    # A stop above leaves the rest unread: count a JSON file source then.
    _JSON_FILE_SOURCES[key] = adds_json_file or reason is not None
    return reason


#: What makes or resolves a `JsonTypeInfo` other than a source-generation
#: context's own properties.
_TYPE_INFO_WORDS = re.compile(
    r"\b(?:JsonSerializable|GetTypeInfo|CreateJsonTypeInfo|CreateObjectInfo|JsonTypeInfoResolver|DefaultJsonTypeInfoResolver|TypeInfoResolver\w*)\b"
)


def _type_info_reason(root: Node, leads: frozenset[str], where: str) -> str | None:
    """Why a ``JsonTypeInfo`` in reach may describe a type leading to the
    options class: a ``[JsonSerializable(typeof(T))]`` whose ``T`` spells
    one (or is open), or a resolver or factory this does not follow."""
    for node in _walk(root):
        if node.type == "identifier" and _text(node) in (
            "GetTypeInfo", "CreateJsonTypeInfo", "CreateObjectInfo", "JsonTypeInfoResolver", "DefaultJsonTypeInfoResolver",
        ) or node.type == "identifier" and _text(node).startswith("TypeInfoResolver"):
            return f"{where}:{node.start_point[0] + 1}: {_text(node)} resolves type information this does not follow"
        if node.type != "attribute":
            continue
        name = node.child_by_field_name("name")
        if name is None or _text(name).rsplit(".", 1)[-1].removesuffix("Attribute") != "JsonSerializable":
            continue
        typeofs = [t for n in _walk(node) if n.type == "typeof_expression" for t in n.named_children[:1]]
        if not typeofs:
            return f"{where}:{node.start_point[0] + 1}: a [JsonSerializable] whose type this cannot read"
        for type_node in typeofs:
            spelled = re.sub(r"\s+", "", _text(type_node))
            words = set(re.findall(r"[A-Za-z_]\w*", spelled))
            if words & {"object", "dynamic", "Object"} or _spells_any(spelled, leads):
                return f"{where}:{node.start_point[0] + 1}: [JsonSerializable(typeof({_text(type_node)}))]"
    return None


def _may_bind_a_body(parameter: Node, root: Node) -> bool:
    """Whether model binding may fill ``parameter`` from a request body: a
    lambda's (a minimal-API handler), or a method's that may be an MVC
    action (public, in public non-abstract types, the class named
    ``…Controller`` or with a base or an attribute) or a minimal-API handler
    (its name used other than as a call). Anything unrecognised may."""
    holder = parameter.parent.parent if parameter.parent is not None else None
    if holder is None:
        return True
    if holder.type in ("lambda_expression", "anonymous_method_expression", "local_function_statement", "delegate_declaration"):
        return True
    if holder.type != "method_declaration":
        return holder.type not in ("indexer_declaration", "operator_declaration", "conversion_operator_declaration")
    name = _text(holder.child_by_field_name("name") or holder)
    owner = holder.parent.parent if holder.parent is not None else None
    # Its name used as a value (a method group a `Map…` may take): an
    # argument, an initializer, an assignment's right side, a return.
    for node in _walk(owner if owner is not None else root):
        if node.type != "identifier" or _text(node) != name or node.id == (holder.child_by_field_name("name") or holder).id:
            continue
        target = node.parent if node.parent is not None and node.parent.type == "generic_name" else node
        if target.parent is not None and target.parent.type == "member_access_expression" and target.parent.child_by_field_name("name") == target:
            target = target.parent
        parent = target.parent
        if parent is None:
            continue
        if (
            parent.type in ("argument", "return_statement", "arrow_expression_clause", "equals_value_clause")
            or parent.type == "variable_declarator" and parent.child_by_field_name("name") != target
            or parent.type == "assignment_expression" and parent.child_by_field_name("right") == target
        ):
            return True
    if "public" not in ctor_param_csharp._modifiers(holder) or "static" in ctor_param_csharp._modifiers(holder):
        return False
    current = owner
    while current is not None and current.type in ("class_declaration", "struct_declaration", "record_declaration"):
        words = ctor_param_csharp._modifiers(current)
        if "public" not in words or "abstract" in words:
            return False
        current = current.parent.parent if current.parent is not None and current.parent.type == "declaration_list" else None
    if owner is None:
        return True
    return (
        _text(owner.child_by_field_name("name") or owner).endswith("Controller")
        or any(c.type in ("base_list", "attribute_list") for c in owner.children)
    )


_USING_STATIC = re.compile(r"\busing\s+static\b")


def _own_method(call: Node, name: str) -> bool:
    """Whether a type enclosing ``call`` declares a method ``name``, or a
    block around it a local function of the name: a bare call binds to it
    before any library method (no ``using static`` aside)."""
    holder = call.parent
    while holder is not None:
        if holder.type == "block" and any(
            c.type == "local_function_statement" and _text(c.child_by_field_name("name") or c) == name
            for c in holder.named_children
        ):
            return True
        if holder.type in ("class_declaration", "struct_declaration", "record_declaration"):
            body = holder.child_by_field_name("body")
            if any(
                m.type == "method_declaration" and _text(m.child_by_field_name("name") or m) == name
                for m in (body.named_children if body is not None else [])
            ):
                return True
        holder = holder.parent
    return False


def _type_info_argument(argument: Node, call: Node) -> bool:
    """``Ctx.Default.Prop``, or a name declared as ``JsonTypeInfo<…>`` (a
    parameter or local of the enclosing member)."""
    value = ctor_param_csharp._expression(argument)
    if value is None:
        return False
    if value.type == "member_access_expression":
        inner = value.child_by_field_name("expression")
        return (
            inner is not None
            and inner.type == "member_access_expression"
            and _text(inner.child_by_field_name("name") or inner) == "Default"
        )
    if value.type != "identifier":
        return False
    wanted = _text(value)
    scope = call.parent
    while scope is not None and scope.type not in ("method_declaration", "local_function_statement", "constructor_declaration"):
        scope = scope.parent
    if scope is None:
        return False
    for node in _walk(scope):
        declared = None
        if node.type == "parameter" and _text(node.child_by_field_name("name") or node) == wanted:
            declared = node.child_by_field_name("type")
        elif node.type == "variable_declaration":
            if any(d.type == "variable_declarator" and _text(d.child_by_field_name("name") or d) == wanted for d in node.named_children):
                declared = node.child_by_field_name("type")
        if declared is not None:
            return re.sub(r"\s+", "", _text(declared)).removeprefix("System.Text.Json.Serialization.Metadata.").startswith("JsonTypeInfo<")
    return False


def _spells_any(text: str, names: Iterable[str]) -> bool:
    pattern = re.compile(r"(?<![\w@])@?(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")(?!\w)")
    return pattern.search(text) is not None


def _checkout_method(repo_dir: str, receiver: Node, name: str) -> bool:
    """Whether ``receiver.name(…)`` calls a method of a checkout type: the
    receiver is a bare name that the checkout declares as exactly one type,
    not ``partial`` nor generic, every member of that name in it is a
    non-generic method, and nothing in the calling file declares a
    variable, parameter, field or property of the receiver's name (which
    would make it a value, not the type)."""
    from flag_cleanup import wrapper_csharp as wc

    if receiver.type != "identifier":
        return False
    spelled = _text(receiver)
    index = xcs.csharp_index(repo_dir)
    infos = index.by_last.get(spelled, ())
    if len(infos) != 1 or infos[0].partial or infos[0].generic or name not in infos[0].members:
        return False
    file_root = receiver
    while file_root.parent is not None:
        file_root = file_root.parent
    for n in _walk(file_root):
        if n.type in ("variable_declarator", "parameter", "property_declaration") and _text(
            n.child_by_field_name("name") or n
        ) == spelled:
            return False
    try:
        declaring = _read(str(Path(infos[0].path).resolve()))
    except (OSError, UnicodeDecodeError):
        return False
    declaration = wc._find_type(declaring.root, infos[0].chain)
    body = declaration.child_by_field_name("body") if declaration is not None else None
    members = [
        m for m in (body.named_children if body is not None else [])
        if _text(m.child_by_field_name("name") or m) == name
    ]
    return bool(members) and all(
        m.type == "method_declaration" and m.child_by_field_name("type_parameters") is None
        and not any(c.type == "type_parameter_list" for c in m.children)
        for m in members
    )


def _json_reader(
    root: Node, leads: frozenset[str], where: str, type_info: str | None = "unknown", repo_dir: str = ""
) -> str | None:
    """Why something in this file may read JSON into a type that leads to
    the options class (see :func:`_json_inert`), or ``None``."""

    def type_parameters(node: Node) -> set[str]:
        found: set[str] = set()
        current = node.parent
        while current is not None:
            for child in current.children:
                if child.type == "type_parameter_list":
                    found |= {_text(p.child_by_field_name("name") or p) for p in child.named_children if p.type == "type_parameter"}
            current = current.parent
        return found

    def closed_text(spelled: str) -> bool:
        words = set(re.findall(r"[A-Za-z_]\w*", spelled))
        return not (spelled in _OPEN_TYPES or words & {"object", "dynamic", "Object"} or _spells_any(spelled, leads))

    def bound_arguments(method: Node, parameter: str) -> list[str] | None:
        """What every call binds a private generic method's type parameter
        to, when each call writes its type arguments: ``None`` otherwise."""
        if ctor_param_csharp._modifiers(method) & {"public", "protected", "internal", "partial", "virtual", "override", "abstract", "extern"}:
            return None
        holder = method.parent.parent if method.parent is not None else None
        if holder is None or holder.type not in ("class_declaration", "struct_declaration", "record_declaration"):
            return None
        if "partial" in ctor_param_csharp._modifiers(holder):
            return None
        name = method.child_by_field_name("name")
        parameters = next((c for c in method.children if c.type == "type_parameter_list"), None)
        names = [_text(p.child_by_field_name("name") or p) for p in parameters.named_children if p.type == "type_parameter"] if parameters else []
        if name is None or parameter not in names:
            return None
        position = names.index(parameter)
        found: list[str] = []
        for mention in _walk(holder):
            if mention.type != "identifier" or _text(mention) != _text(name) or mention.id == name.id:
                continue
            generic = mention.parent
            if generic is None or generic.type != "generic_name":
                return None
            arguments = next((c for c in generic.named_children if c.type == "type_argument_list"), None)
            given = [c for c in arguments.named_children] if arguments is not None else []
            if len(given) != len(names):
                return None
            found.append(re.sub(r"\s+", "", _text(given[position])))
        return found

    def open_type(type_node: Node, at: Node) -> bool:
        spelled = re.sub(r"\s+", "", _text(type_node))
        words = set(re.findall(r"[A-Za-z_]\w*", spelled))
        if not closed_text(spelled):
            return True
        unbound = words & type_parameters(at)
        if not unbound:
            return False
        # A type parameter of the enclosing private method, bound by every
        # call to closed types: those are what it reads into.
        method = at.parent
        while method is not None and method.type not in ("method_declaration", "local_function_statement", "lambda_expression"):
            method = method.parent
        if method is None or method.type != "method_declaration" or spelled not in unbound:
            return True
        bound = bound_arguments(method, spelled)
        return bound is None or not bound or not all(
            closed_text(b) and not set(re.findall(r"[A-Za-z_]\w*", b)) & type_parameters(method) for b in bound
        )

    for node in _walk(root):
        if node.type == "invocation_expression":
            function = node.child_by_field_name("function")
            named = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
            if named is None:
                continue
            simple = named.named_children[0] if named.type == "generic_name" and named.named_children else named
            if _text(simple) not in _DESERIALIZERS:
                continue
            line = node.start_point[0] + 1
            if function.type in ("identifier", "generic_name") and _own_method(node, _text(simple)) and not _USING_STATIC.search(_text(root)):
                continue  # the class's own method of the name: its body is read as it stands
            if (
                repo_dir
                and function.type == "member_access_expression"
                and named.type == "identifier"
                and (receiver := function.child_by_field_name("expression")) is not None
                and _checkout_method(repo_dir, receiver, _text(simple))
            ):
                # `Payload.FromJson(json)`: a checkout type's own non-generic
                # method, whose body is read where it calls the library (its
                # file is in reach, or cannot name the options class).
                continue
            if _text(simple) in ("PopulateObject", "Populate"):
                return f"{where}:{line}: {_text(simple)} fills a value it is given"
            arguments_of_type = [
                c for c in (named.named_children if named.type == "generic_name" else [])
                if c.type == "type_argument_list"
            ]
            types = [t for a in arguments_of_type for t in a.named_children]
            arguments = node.child_by_field_name("arguments")
            typeofs = [
                t for n in (_walk(arguments) if arguments is not None else [])
                if n.type == "typeof_expression" for t in n.named_children[:1]
            ]
            if not types and not typeofs:
                # A `JsonTypeInfo<T>` (a context's `Ctx.Default.T`, or a value
                # declared as one) makes only what some context in reach was
                # generated for, when every one of those is known.
                if type_info is None and arguments is not None and any(
                    _type_info_argument(a, node) for a in ctor_param_csharp._items(arguments)
                ):
                    continue
                return f"{where}:{line}: {_text(simple)} with a type this cannot read" + (
                    f" ({type_info})" if type_info not in (None, "unknown") else ""
                )
            for type_node in types + typeofs:
                if open_type(type_node, node):
                    return f"{where}:{line}: {_text(simple)} into {_text(type_node)}"
        elif node.type == "parameter":
            type_node = node.child_by_field_name("type")
            if type_node is None:
                continue
            holder = node.parent.parent if node.parent is not None else None
            if holder is not None and holder.type == "constructor_declaration":
                continue  # the container fills a constructor, never a request body
            spelled = re.sub(r"\s+", "", _text(type_node))
            if _OPTIONS_WRAPPERS.match(spelled):
                continue
            if _spells_any(spelled, leads) and _may_bind_a_body(node, root):
                return f"{where}:{node.start_point[0] + 1}: a parameter of type {_text(type_node)} a request body may bind"
    return None


def _declares_string_indexer(repo_dir: str) -> bool:
    """Whether a C# file of the checkout may declare an indexer taking a
    string (``this[string key]``), which an ``x["…"]`` could call instead of
    the configuration's."""
    pattern = re.compile(rb"\bthis\s*\[\s*(?:string|String|System\.String)\b")
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            data = source.path.read_bytes()
        except OSError:
            return True
        if pattern.search(data):
            return True
    return False


_OPTION_WRAPPERS = frozenset({"IOptions", "IOptionsSnapshot", "IOptionsMonitor"})
_OPTION_VALUES = frozenset({"Value", "CurrentValue"})


def _flows_only_into_reads(
    name: str,
    properties: set[str],
    exempt: dict[str, list[tuple[int, int]]],
    covered: dict[str, list[tuple[int, int]]],
    consts: dict[str, str],
    repo_dir: str,
    deleted: set[str] = frozenset(),
    full: str = "",
) -> None:
    """Raise :class:`Kept` unless every value of the options class is only
    ever read for one of its other ``properties``: each spelling of the
    class outside the transaction, its own declaration and its bindings is
    the declared type of a private field, a parameter or a local (or
    ``IOptions<O>`` and kin of one), and every use of that binding reads a
    known property (``o.X``, ``o.Value.X``) or stores the value in another
    such binding. A value that is serialised, returned, passed, reflected
    over or bound again would see the removed property go."""
    word = _word(frozenset({name}))
    for spelled in _scan(frozenset({name}), repo_dir, Residue("", [])):
        if spelled in deleted:
            continue
        current = _read(spelled)
        skip = exempt.get(spelled, []) + covered.get(spelled, [])
        where = _rel(spelled, repo_dir)
        for node in _spellings(current, frozenset({name})):
            at = node.start_byte + current.offset
            if _inside(skip, at):
                continue
            if _binding(node, name, consts, full=full) is not None:
                continue
            # `Ns.O`, qualified by a tail of the class's full name, is the
            # class as much as `O` is.
            head = node
            if (
                node.parent is not None
                and node.parent.type in ("member_access_expression", "qualified_name")
                and node.parent.child_by_field_name("name") == node
                and _names_options(node.parent, name, full)
            ):
                head = node.parent
            parent = head.parent
            if (
                parent is not None
                and parent.type == "member_access_expression"
                and parent.child_by_field_name("expression") == head
                and (member := parent.child_by_field_name("name")) is not None
                and _text(member) in consts
            ):
                continue  # `O.SectionName`: a constant, no value of the class
            if (
                parent is not None
                and parent.type == "member_access_expression"
                and parent.child_by_field_name("expression") == head
                and (member := parent.child_by_field_name("name")) is not None
                and _text(member) in properties
                and _nameof_argument(parent, repo_dir)
            ):
                continue  # `nameof(O.Other)`: another setting's name, no value
            configured = _configure_lambda(head, name, repo_dir)
            if isinstance(configured, str):
                raise Kept(where, node.start_point[0] + 1, configured)
            if configured is not None:
                bound, scope = configured
                for use in (n for n in _walk(scope) if n.type == "identifier" and _text(n) == bound):
                    if use.parent is not None and use.parent.type in ("parameter", "implicit_parameter") or (
                        use.parent is not None and use.parent.type == "lambda_expression" and use.parent.child_by_field_name("parameters") == use
                    ):
                        continue
                    if not _known_read(use, properties, False, name, repo_dir):
                        raise Kept(
                            where, use.start_point[0] + 1,
                            f"a value of {name} flows where the removed setting may be seen ({_text(use.parent)[:50]})",
                        )
                continue
            if _wrapped_into_a_judged_parameter(node, name, properties, repo_dir):
                continue
            if _private_helper_value(node, name, properties, repo_dir, spelled):
                continue
            binding = _value_binding(node)
            if binding is None:
                raise Kept(where, node.start_point[0] + 1, f"a value of {name} is used in a way this pass cannot follow")
            bound, scope, wrapped = binding
            for use in (n for n in _walk(scope) if n.type == "identifier" and _text(n) == bound):
                if use.parent is not None and use.parent.type in ("variable_declarator", "parameter") and use.parent.child_by_field_name("name") == use:
                    continue
                if not _known_read(use, properties, wrapped, name, repo_dir):
                    raise Kept(
                        where, use.start_point[0] + 1,
                        f"a value of {name} flows where the removed setting may be seen ({_text(use.parent)[:50]})",
                    )



def _nameof_argument(access: Node, repo_dir: str) -> bool:
    """Whether ``access`` is the whole argument of a ``nameof(…)`` that is
    the language's (no method of yours is named ``nameof``)."""
    from flag_cleanup import csharp_family

    argument = access.parent
    arguments = argument.parent if argument is not None and argument.type == "argument" else None
    call = arguments.parent if arguments is not None else None
    if call is None or csharp_family.nameof_value(call) is None:
        return False
    return not csharp_family.declares_nameof(repo_dir)


#: The options library's methods that hand a configuring lambda the options
#: value, and nothing else.
_CONFIGURERS = frozenset({"Configure", "PostConfigure", "ConfigureAll", "PostConfigureAll"})


def _configure_lambda(head: Node, name: str, repo_dir: str) -> tuple[str, Node] | str | None:
    """``(parameter, lambda)`` when ``head`` is the one type argument of
    ``services.PostConfigure<O>(o => …)`` (or ``Configure``,
    ``ConfigureAll``, ``PostConfigureAll``) whose one argument is a lambda of
    one parameter; why not, when a method of yours has the name; None for
    anything else."""
    holder = head.parent
    generic = holder.parent if holder is not None and holder.type == "type_argument_list" else None
    if generic is None or generic.type != "generic_name" or len(_type_arguments(generic)) != 1:
        return None
    method = _text(generic.named_children[0])
    access = generic.parent
    call = access.parent if access is not None else None
    if (
        method not in _CONFIGURERS
        or access is None or access.type != "member_access_expression" or access.child_by_field_name("name") != generic
        or call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != access
    ):
        return None
    receiver = access.child_by_field_name("expression")
    items = ctor_param_csharp._items(call.child_by_field_name("arguments"))
    values = [ctor_param_csharp._expression(a) for a in items]
    if receiver is None or receiver.type != "identifier" or len(values) != 1 or values[0] is None or values[0].type != "lambda_expression":
        return None
    lambda_ = values[0]
    parameters = lambda_.child_by_field_name("parameters")
    if parameters is None:
        return None
    if parameters.type in ("identifier", "implicit_parameter"):
        bound = _text(parameters)
    else:
        listed = [p for p in parameters.named_children if p.type == "parameter"]
        if len(listed) != 1 or listed[0].child_by_field_name("name") is None:
            return None
        kind = listed[0].child_by_field_name("type")
        if kind is not None and ctor_param_csharp._simple_type(kind) != name:
            return None
        bound = _text(listed[0].child_by_field_name("name"))
    if _repository_methods(repo_dir, frozenset({method})) is not None:
        return f"a method of yours named {method} may be what the call binds to"
    return bound, lambda_


def _wrapped_into_a_judged_parameter(node: Node, name: str, properties: set[str], repo_dir: str) -> bool:
    """``new T(Options.Create(new O { P = v }))``: a value of the options
    class ``O`` built with no constructor argument, setting only its other
    ``properties``, wrapped by ``Options.Create`` straight into the
    argument of a checkout class's only constructor whose parameter there is
    declared ``IOptions<O>``. That parameter spells ``O``, so where the value
    goes from there is judged with the rest."""
    spelled = _type_position(node)
    creation = spelled.parent
    if creation is None or creation.type != "object_creation_expression" or creation.child_by_field_name("type") != spelled:
        return False
    arguments = creation.child_by_field_name("arguments")
    if arguments is not None and ctor_param_csharp._items(arguments):
        return False
    initializer = creation.child_by_field_name("initializer") or next(
        (c for c in creation.children if c.type == "initializer_expression"), None
    )
    for item in initializer.named_children if initializer is not None else []:
        left = item.child_by_field_name("left") if item.type == "assignment_expression" else None
        if left is None or left.type != "identifier" or _text(left) not in properties:
            return False
    return _created_into_judged_parameter(creation, name, repo_dir)


#: `Options.Create`'s owner, spelled bare or qualified.
_OPTIONS_OWNERS = frozenset(
    {"Options", "Microsoft.Extensions.Options.Options", "global::Microsoft.Extensions.Options.Options"}
)


def _created_into_judged_parameter(value: Node, name: str, repo_dir: str) -> bool:
    """``value`` is the only argument of ``Options.Create(…)`` (bare or
    ``Microsoft.Extensions.Options``-qualified, while no other ``Options``
    type is the checkout's) passed straight into a checkout class's only
    constructor, whose parameter there is declared ``IOptions<O>`` for the
    options class ``name``: that parameter spells it, and is judged with the
    rest."""
    argument = value.parent
    if argument is None or argument.type != "argument" or argument.child_by_field_name("name") is not None:
        return False
    if any(not c.is_named and _text(c) in ("ref", "out", "in") for c in argument.children):
        return False
    wrap = argument.parent.parent if argument.parent is not None else None
    if wrap is None or wrap.type != "invocation_expression":
        return False
    receiver, method, generic = _call_name(wrap)
    wrap_arguments = wrap.child_by_field_name("arguments")
    index = xcs.csharp_index(repo_dir)
    if (
        receiver is None
        or re.sub(r"\s+", "", _text(receiver)) not in _OPTIONS_OWNERS
        or method is None
        or _text(method) != "Create"
        or wrap_arguments is None
        or len(ctor_param_csharp._items(wrap_arguments)) != 1
        or any(info.namespace != "Microsoft.Extensions.Options" for info in index.by_last.get("Options", ()))
    ):
        return False
    outer = wrap.parent
    built = outer.parent.parent if outer is not None and outer.type == "argument" and outer.parent is not None else None
    if built is None or outer.child_by_field_name("name") is not None:
        return False
    if built.type == "object_creation_expression":
        created_type = built.child_by_field_name("type")
    elif built.type == "implicit_object_creation_expression":
        # `=> new(…)` (or `return new(…);`) of a method: its declared return
        # type is what it builds.
        method = _enclosing(built, ("method_declaration",))
        created_type = method.child_by_field_name("returns") if method is not None and _helper_returned(method) is not None and _helper_returned(method).id == built.id else None
    else:
        return False
    if created_type is None:
        return False
    if created_type.type == "generic_name" and _text(created_type.named_children[0]) == "Mock" and not index.by_last.get("Mock"):
        # Moq's `new Mock<T>(args)` hands its arguments to `T`'s constructor.
        mocked = _type_arguments(created_type)
        if len(mocked) != 1:
            return False
        created_type = mocked[0]
        mock = True
    else:
        mock = False
    position = ctor_param_csharp._items(outer.parent).index(outer)
    count = len(ctor_param_csharp._items(outer.parent))
    if mock and count and re.fullmatch(
        r"(?:global::)?(?:Moq\.)?MockBehavior\.\w+",
        re.sub(r"\s+", "", _text(ctor_param_csharp._items(outer.parent)[0])),
    ):
        # `new Mock<T>(MockBehavior.Strict, args…)`: the behaviour is Moq's own.
        if position == 0:
            return False
        position, count = position - 1, count - 1
    simple = ctor_param_csharp._simple_type(created_type)
    infos = [i for i in index.by_last.get(simple or "", ()) if not i.generic]
    if simple is None or len(infos) != 1:
        return False
    try:
        declaring = _read(str(Path(infos[0].path).resolve()))
    except (OSError, UnicodeDecodeError):
        return False
    declaration = next(
        (n for n in _walk(declaring.root) if n.type == "class_declaration" and xcs._type_chain(n, strict=False) == infos[0].chain.split(".")),
        None,
    )
    body = declaration.child_by_field_name("body") if declaration is not None else None
    constructors = [
        m for m in (body.named_children if body is not None else [])
        if m.type == "constructor_declaration" and "static" not in _modifiers(m)
    ]
    if not constructors or any(c.type == "parameter_list" for c in declaration.children):
        return False
    # The one constructor these arguments can reach: of their arity, while
    # no other could take that many (a default or a `params` widens one).
    fitting = []
    for constructor in constructors:
        listed = constructor.child_by_field_name("parameters")
        own = [p for p in (listed.named_children if listed is not None else []) if p.type == "parameter"]
        loose = [
            p for p in own
            if any(c.type == "equals_value_clause" or (not c.is_named and _text(c) == "=") for c in p.children)
            or "params" in _text(p).split()
        ]
        if len(own) == count or (loose and len(own) - len(loose) <= count):
            fitting.append((constructor, own, bool(loose)))
    if len(fitting) != 1:
        return False
    # One constructor fits: a positional argument binds to its parameter at
    # that position, so long as it is not the `params` one.
    parameters = fitting[0][1]
    if position >= len(parameters) or "params" in _text(parameters[position]).split():
        return False
    declared = parameters[position].child_by_field_name("type")
    if declared is None or declared.type != "generic_name" or _text(declared.named_children[0]) != "IOptions":
        return False
    wrapped = _type_arguments(declared)
    return len(wrapped) == 1 and ctor_param_csharp._simple_type(wrapped[0]) == name


_HELPER_OPAQUE = frozenset({"public", "protected", "internal", "partial", "virtual", "override", "abstract", "extern", "async", "new"})


def _private_helper(method: Node | None) -> bool:
    """A private method of a non-``partial`` class, struct or record, with no
    attribute or type parameter and nothing that lets another declaration
    stand for it: every call of it is in that type's text."""
    if method is None or method.type != "method_declaration":
        return False
    if _modifiers(method) & _HELPER_OPAQUE:
        return False
    if any(c.type in ("attribute_list", "type_parameter_list") for c in method.children):
        return False
    owner = method.parent.parent if method.parent is not None and method.parent.type == "declaration_list" else None
    return owner is not None and owner.type in ("class_declaration", "struct_declaration", "record_declaration") and "partial" not in _modifiers(owner)


def _helper_returned(method: Node) -> Node | None:
    """The one expression a method returns: ``=> e`` or ``{ return e; }``."""
    body = method.child_by_field_name("body")
    if body is None:
        body = next((c for c in method.children if c.type == "arrow_expression_clause"), None)
    if body is None:
        return None
    if body.type == "arrow_expression_clause":
        parts = [c for c in body.named_children if c.type != "comment"]
        return parts[0] if len(parts) == 1 else None
    statements = [c for c in body.named_children if c.type != "comment"]
    if len(statements) != 1 or statements[0].type != "return_statement":
        return None
    parts = [c for c in statements[0].named_children if c.type != "comment"]
    return parts[0] if len(parts) == 1 else None


def _sole_return(method: Node) -> Node | None:
    """What a method returns when it has one way to: its expression body,
    or the one ``return e;`` of its block (none inside a lambda, anonymous
    method or local function counts as the method's, and there must be no
    other), as the block's last statement."""
    single = _helper_returned(method)
    if single is not None:
        return single
    body = method.child_by_field_name("body")
    if body is None or body.type != "block":
        return None
    returns = [
        n for n in _walk(body)
        if n.type == "return_statement"
        and _enclosing(n, ("method_declaration", "lambda_expression", "anonymous_method_expression", "local_function_statement")) == method
    ]
    statements = [c for c in body.named_children if c.type != "comment"]
    if len(returns) != 1 or not statements or statements[-1].id != returns[0].id:
        return None
    parts = [c for c in returns[0].named_children if c.type != "comment"]
    return parts[0] if len(parts) == 1 else None


def _known_creation(created: Node | None, name: str, properties: set[str]) -> bool:
    """``new O { P = … }`` or a target-typed ``new() { … }`` with no
    constructor argument, setting only the class's other ``properties``."""
    if created is None or created.type not in ("object_creation_expression", "implicit_object_creation_expression"):
        return False
    if created.type == "object_creation_expression" and ctor_param_csharp._simple_type(created.child_by_field_name("type")) != name:
        return False
    arguments = created.child_by_field_name("arguments") or next((c for c in created.children if c.type == "argument_list"), None)
    if arguments is not None and ctor_param_csharp._items(arguments):
        return False
    initializer = created.child_by_field_name("initializer") or next(
        (c for c in created.children if c.type == "initializer_expression"), None
    )
    for item in initializer.named_children if initializer is not None else []:
        if item.type == "comment":
            continue
        left = item.child_by_field_name("left") if item.type == "assignment_expression" else None
        if left is None or left.type != "identifier" or _text(left) not in properties:
            return False
    return True


#: Container lookups whose `IOptions<O>` value is the configured instance.
_SERVICE_LOOKUPS = frozenset({"GetRequiredService", "GetService"})


def _resolved_options(expression: Node | None, name: str) -> Node | None:
    """``x.GetRequiredService<IOptions<O>>().Value`` (``GetService`` too):
    the configured instance, read from the container. Returns the ``O``
    spelling inside it."""
    if expression is None or expression.type != "member_access_expression":
        return None
    member = expression.child_by_field_name("name")
    call = expression.child_by_field_name("expression")
    if member is None or _text(member) != "Value" or call is None or call.type != "invocation_expression":
        return None
    arguments = call.child_by_field_name("arguments")
    if arguments is not None and ctor_param_csharp._items(arguments):
        return None
    _receiver, method, generic = _call_name(call)
    if method is None or _text(method) not in _SERVICE_LOOKUPS or generic is None:
        return None
    wrapped = _type_arguments(generic)
    if len(wrapped) != 1 or wrapped[0].type != "generic_name" or _text(wrapped[0].named_children[0]) != "IOptions":
        return None
    inner = _type_arguments(wrapped[0])
    return inner[0] if len(inner) == 1 and ctor_param_csharp._simple_type(inner[0]) == name else None


def _private_helper_value(node: Node, name: str, properties: set[str], repo_dir: str = "", path: str = "") -> bool:
    """A value of the options class ``name`` that only private code of one
    type makes and hands on, so that every use of it is seen:

    * a private helper's (``private static O Options() => new() { P = … };``,
      or one returning ``sp.GetRequiredService<IOptions<O>>().Value``): its
      return type, the ``new O`` it returns and the ``O`` it resolves are
      accepted together when every call of it is handed on
      (:func:`_handed_to_a_parameter`);
    * ``var o = new O { P = … };``, the local handed on the same way.

    A creation sets only the class's other ``properties`` and passes no
    constructor argument. Every receiving parameter spells the class, so
    where the value goes from there is judged with the rest."""
    spelled = _type_position(node)
    holder = spelled.parent
    method = None
    if holder is not None and holder.type == "method_declaration" and holder.child_by_field_name("returns") == spelled:
        method = holder
    elif holder is not None and holder.type == "object_creation_expression" and holder.child_by_field_name("type") == spelled:
        declarator = holder.parent
        if declarator is not None and declarator.type == "variable_declarator" and declarator.child_by_field_name("name") != holder:
            # `var o = new O { … };` handed on.
            if not _known_creation(holder, name, properties):
                return False
            outermost = _outermost_type(holder)
            return outermost is not None and _handed_to_a_parameter(holder, name, properties, outermost, repo_dir, path)
        method = _enclosing(holder, ("method_declaration",))
        if method is None or _helper_returned(method) is None or _helper_returned(method).id != holder.id:
            return False
    else:
        # The `O` of `GetRequiredService<IOptions<O>>()` a helper returns `.Value` of.
        method = _enclosing(spelled, ("method_declaration",))
        returned = _sole_return(method) if method is not None else None
        inside = _resolved_options(returned, name)
        if inside is None or _type_position(inside).id != spelled.id:
            return False
    returns = method.child_by_field_name("returns") if method is not None else None
    if returns is None or ctor_param_csharp._simple_type(returns) != name or re.sub(r"\s+", "", _text(returns)).endswith("?") and False:
        return False
    if not _private_helper(method):
        return False
    returned = _helper_returned(method)
    if not _known_creation(returned, name, properties) and _resolved_options(_sole_return(method), name) is None:
        return False
    helper_name = _text(method.child_by_field_name("name") or method)
    owner = method.parent.parent
    body = owner.child_by_field_name("body")
    if sum(1 for m in (body.named_children if body is not None else []) if _text(m.child_by_field_name("name") or m) == helper_name) != 1:
        return False
    # Every call of the helper is in the text of its outermost type.
    outermost = _outermost_type(owner)
    if outermost is None:
        return False
    calls = 0
    for mention in _walk(outermost):
        if mention.type != "identifier" or _text(mention) != helper_name or mention.id == method.child_by_field_name("name").id:
            continue
        target = mention
        parent = mention.parent
        if parent is not None and parent.type in ("member_access_expression", "qualified_name") and parent.child_by_field_name("name") == mention:
            receiver = parent.child_by_field_name("expression") or parent.child_by_field_name("qualifier")
            if receiver is None or receiver.type not in ("this", "this_expression") and _text(receiver) != _text(owner.child_by_field_name("name")):
                continue  # another thing's member of the name (`Microsoft.Extensions.Options.Options`)
            target = parent
        elif parent is not None and parent.type in ("member_access_expression", "qualified_name"):
            continue  # the receiver of another member access: a namespace or type of the name
        call = target.parent
        if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != target:
            return False
        if not _handed_to_a_parameter(call, name, properties, outermost, repo_dir, path):
            return False
        calls += 1
    return calls > 0


def _outermost_type(node: Node) -> Node | None:
    """The outermost type around ``node`` (``node`` itself when it is one),
    or ``None`` when a type on the way is ``partial``: another part, in any
    file, could use what this reads as private."""
    kinds = ("class_declaration", "struct_declaration", "record_declaration")
    current = node if node.type in kinds else _enclosing(node, kinds)
    outermost = None
    while current is not None:
        if "partial" in _modifiers(current):
            return None
        outermost = current
        current = _enclosing(current, kinds)
    return outermost


def _handed_to_a_parameter(
    value: Node, name: str, properties: set[str], outermost: Node, repo_dir: str, path: str
) -> bool:
    """Whether the value ``value`` (a helper's call) is only handed, as a
    whole positional argument, to a method declared in ``outermost``'s text
    whose parameter there is declared exactly ``name``, or wrapped by
    ``Options.Create`` into a judged constructor parameter
    (:func:`_created_into_judged_parameter`): straight, or through
    a ``var`` local every later use of which is such an argument or a write
    of one of the class's other ``properties`` (``o.P = …;``)."""
    holder = value.parent
    if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("name") != value:
        declaration = holder.parent
        statement = declaration.parent if declaration is not None else None
        local = holder.child_by_field_name("name")
        if (
            statement is None
            or statement.type != "local_declaration_statement"
            or len(_declarators(declaration)) != 1
            or local is None
            or any(c.type == "modifier" or not c.is_named and _text(c) in ("using", "await") for c in statement.children)
        ):
            return False
        declared = declaration.child_by_field_name("type")
        if declared is None or declared.type != "implicit_type" and re.sub(r"\s+", "", _text(declared)) != name:
            return False
        block = statement.parent
        uses = 0
        for use in _walk(block):
            if use.type != "identifier" or _text(use) != _text(local) or use.id == local.id:
                continue
            if use.start_byte < statement.end_byte:
                return False
            access = use.parent
            if (
                access is not None
                and access.type == "member_access_expression"
                and access.child_by_field_name("expression") == use
                and _text(access.child_by_field_name("name") or access) in properties
                and (
                    access.parent is None
                    or access.parent.type != "assignment_expression"
                    or access.parent.child_by_field_name("left") != access
                    or access.parent.parent is not None and access.parent.parent.type == "expression_statement"
                )
            ):
                continue  # `o.P` read, or `o.P = …;` written, for another setting
            if not _argument_of_a_parameter(use, name, outermost, repo_dir, path) and not (
                repo_dir and _created_into_judged_parameter(use, name, repo_dir)
            ):
                return False
            uses += 1
        return True  # every use read or wrote another setting, or handed it on
    access = value.parent
    if (
        access is not None
        and access.type == "member_access_expression"
        and access.child_by_field_name("expression") == value
        and _text(access.child_by_field_name("name") or access) in properties
        and not (access.parent is not None and access.parent.type == "assignment_expression" and access.parent.child_by_field_name("left") == access)
    ):
        return True  # `Make().P`: another setting read
    return _argument_of_a_parameter(value, name, outermost, repo_dir, path) or bool(
        repo_dir and _created_into_judged_parameter(value, name, repo_dir)
    )


def _argument_of_a_parameter(value: Node, name: str, outermost: Node, repo_dir: str, path: str) -> bool:
    """``value`` is a whole positional argument of a call to a method
    declared in ``outermost``'s text (bare in its own type, ``Nested.M``, or
    ``x.M`` with ``x`` statically a type nested there), the only member of
    its name in that type, whose parameter there is declared exactly
    ``name``: that parameter spells the class, and is judged with the rest."""
    from flag_cleanup import wrapper_csharp as wc

    argument = value.parent
    if argument is None or argument.type != "argument" or argument.child_by_field_name("name") is not None:
        return False
    if any(not c.is_named and _text(c) in ("ref", "out", "in") for c in argument.children):
        return False
    call = argument.parent.parent if argument.parent is not None else None
    if call is None or call.type != "invocation_expression":
        return False
    function = call.child_by_field_name("function")
    types = {
        _text(n.child_by_field_name("name")): n
        for n in _walk(outermost)
        if n.type in ("class_declaration", "struct_declaration", "record_declaration") and n.child_by_field_name("name") is not None
    }
    declaring: Node | None = None
    method_name: str | None = None
    if function is not None and function.type == "identifier":
        method_name = _text(function)
        declaring = _enclosing(call, ("class_declaration", "struct_declaration", "record_declaration"))
    elif function is not None and function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        member = function.child_by_field_name("name")
        method_name = _text(member) if member is not None and member.type == "identifier" else None
        if receiver is not None and receiver.type == "identifier" and _text(receiver) in types:
            declaring = types[_text(receiver)]
        elif receiver is not None and repo_dir and path:
            typed = wc._static_type(receiver, wc._Readers(repo_dir), path)
            spelled = _text(typed.node) if typed is not None else None
            if spelled in types and len(xcs.csharp_index(repo_dir).by_last.get(spelled, ())) == 1:
                declaring = types[spelled]
    if declaring is None or method_name is None or "partial" in _modifiers(declaring):
        return False
    body = declaring.child_by_field_name("body")
    named = [m for m in (body.named_children if body is not None else []) if _text(m.child_by_field_name("name") or m) == method_name]
    if len(named) != 1 or named[0].type != "method_declaration" or any(c.type == "type_parameter_list" for c in named[0].children):
        return False
    # Visible only in the outermost type's text: private itself, or in a
    # type nested privately there.
    hidden = not _modifiers(named[0]) & {"public", "protected", "internal"}
    current = declaring
    while not hidden and current is not None and current.id != outermost.id:
        if not _modifiers(current) & {"public", "protected", "internal"}:
            hidden = True
        current = _enclosing(current, ("class_declaration", "struct_declaration", "record_declaration"))
    if not hidden or _modifiers(named[0]) & {"virtual", "override", "abstract", "new", "partial", "extern"}:
        return False
    items = ctor_param_csharp._items(call.child_by_field_name("arguments"))
    listed = named[0].child_by_field_name("parameters")
    params = [p for p in (listed.named_children if listed is not None else []) if p.type == "parameter"]
    if any(any(c.type == "modifier" for c in p.children) for p in params):
        return False
    position = items.index(argument)
    if position >= len(params) or len(items) > len(params):
        return False
    if any(c.type == "equals_value_clause" for p in params[: len(items)] for c in p.children):
        return False
    declared = params[position].child_by_field_name("type")
    return declared is not None and re.sub(r"\s+", "", _text(declared)).removesuffix("?") == name


def _value_binding(node: Node) -> tuple[str, Node, bool] | None:
    """``(name, scope, wrapped)`` when a spelling of the options class is
    the declared type of a private field, a parameter or a local, or of the
    ``IOptions<…>``-like type of one."""
    spelled = _type_position(node)
    wrapped = False
    holder = spelled.parent
    if holder is not None and holder.type == "type_argument_list":
        generic = holder.parent
        if generic is None or generic.type != "generic_name" or _text(generic.named_children[0]) not in _OPTION_WRAPPERS:
            return None
        if len(_type_arguments(generic)) != 1:
            return None
        spelled = _type_position(generic)
        holder = spelled.parent
        wrapped = True
    if holder is None:
        return None
    if holder.type == "parameter" and holder.child_by_field_name("type") == spelled:
        name = holder.child_by_field_name("name")
        scope = _enclosing(holder, _SCOPES | {"lambda_expression"})
        return (_text(name), scope, wrapped) if name is not None and scope is not None else None
    if holder.type == "variable_declaration":
        declarators = _declarators(holder)
        owner = holder.parent
        if len(declarators) != 1 or owner is None:
            return None
        bound = ctor_param_csharp._declarator_name(declarators[0])
        if owner.type == "field_declaration":
            if _modifiers(owner) & {"public", "protected", "internal"}:
                return None
            scope = _enclosing(owner, ("class_declaration", "struct_declaration", "record_declaration"))
        elif owner.type == "local_declaration_statement":
            scope = _enclosing(owner, _SCOPES)
        else:
            return None
        value = _initial_value(declarators[0])
        if value is not None:
            return None
        return (bound, scope, wrapped) if bound is not None and scope is not None else None
    return None


def _known_read(
    use: Node, properties: set[str], wrapped: bool, options_name: str, repo_dir: str | None = None
) -> bool:
    """``o.X`` (``o.Value.X`` when wrapped) for a known property ``X``, a
    store ``_f = o`` / ``_f = o.Value`` into another binding of the class,
    or this binding stored into (its value is judged where it comes from:
    anything that yields one spells the class)."""
    current = use
    access = current.parent
    target = access
    if target is not None and target.type == "member_access_expression" and target.child_by_field_name("name") == use:
        receiver = target.child_by_field_name("expression")
        if receiver is not None and receiver.type in ("this_expression", "this"):
            target = target.parent
    if (
        target is not None
        and target.type == "assignment_expression"
        and target.child_by_field_name("left") in (use, access)
        and target.parent is not None
        and target.parent.type in ("expression_statement", "arrow_expression_clause")
    ):
        operator = next((c for c in target.children if not c.is_named), None)
        return operator is not None and _text(operator) == "="
    if not wrapped and repo_dir is not None and _created_into_judged_parameter(use, options_name, repo_dir):
        return True  # wrapped straight into a judged `IOptions<O>` parameter
    if wrapped:
        if access is None or access.type != "member_access_expression" or access.child_by_field_name("expression") != current:
            return False
        member = access.child_by_field_name("name")
        if member is None or _text(member) not in _OPTION_VALUES:
            return False
        current = access
        access = current.parent
    if access is not None and access.type == "member_access_expression" and access.child_by_field_name("expression") == current:
        member = access.child_by_field_name("name")
        return member is not None and _text(member) in properties
    if access is not None and access.type == "assignment_expression" and access.child_by_field_name("right") == current:
        left = access.child_by_field_name("left")
        if left is not None and left.type == "member_access_expression":
            left = left.child_by_field_name("name")
        statement = access.parent
        if left is None or left.type != "identifier" or statement is None:
            return False
        if statement.type not in ("expression_statement", "arrow_expression_clause"):
            return False
        # Into a field of the class's own type, itself judged as a binding.
        owner = _enclosing(access, ("class_declaration", "struct_declaration", "record_declaration"))
        body = owner.child_by_field_name("body") if owner is not None else None
        field_node = ctor_param_csharp._field(body, _text(left)) if body is not None else None
        return field_node is not None and ctor_param_csharp._simple_type(ctor_param_csharp._field_type(field_node)) == options_name
    return False
