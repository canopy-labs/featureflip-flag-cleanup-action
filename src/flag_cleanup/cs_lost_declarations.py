"""Keep the declaration of a C# variable that a removed condition declared.

``if (<read> && ids.TryGetValue("a", out var id)) { … }`` declares ``id`` for
the code after the ``if`` too, which may give it a new value and use it. The fold
deletes the declaration with the condition. The rest then does not compile, or,
where the class has a member ``id``, compiles and works on that member.

While the engine runs, each such variable has a name of its own
(:meth:`Names.mark`), so afterwards every use that is left says which variable
it is. One that is used and no longer declared is declared again where it first
gets a value (:meth:`Names.settle`): ``out var id``, ``int id = 7;``, or
``int id;`` on a line before. The type comes from the source that was removed.
Where it cannot be read, or nothing there can hold a declaration, the flag is
refused.

Only a variable that is given a value after its declaration, or named by
``nameof``, is renamed: a use that only reads it can't outlive every assignment,
or the customer's code would not have compiled.

The renaming is a suffix that no file of the checkout holds, and
:meth:`Names.out` takes it off again to the byte. It lives in the pass that marks
the arms (:mod:`flag_cleanup.cs_typeless_arms`), which moves the spans of other
passes along, puts every file back when a run ends early, and looks for a mark
left behind.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_receiver_types, source_bytes, source_index, syntax
from flag_cleanup import cs_typeless_arms as arms
from flag_cleanup.cs_typeless_arms import Written, _flat, _text, _walk

#: A file without one of these declares no variable in an expression.
_DECLARES = re.compile(r"\bout\s+[\w(]|\bis\b|\bcase\b")
_LOOPS = ("for_statement", "foreach_statement", "while_statement", "do_statement")
#: Entered again and again, or later: a variable declared inside is another one each time.
_AGAIN = (*_LOOPS, *arms._LAMBDAS, "local_function_statement")
#: Where a statement can stand beside others.
_LISTS = ("block", "switch_section", "compilation_unit")

#: The platform's own ``bool TryX(…, out T)``: every overload has the same T.
_PARSED = {
    **{name: ("System", ("TryParse", "TryParseExact")) for name in (
        "Guid", "DateTime", "DateTimeOffset", "TimeSpan", "DateOnly", "TimeOnly")},
    "Uri": ("System", ("TryCreate",)),
    "IPAddress": ("System.Net", ("TryParse",)),
}
_NUMBERS = frozenset({"bool", "char", "byte", "sbyte", "short", "ushort", "int", "uint", "long", "ulong", "float", "double", "decimal"})

_REASON = "line {line}: the removed code declares `{name}`, which the code after it still uses, and {why}; declare it on a line of its own before that, then run again"


@dataclass
class _Variable:
    name: str
    line: int
    #: How often it is declared: more than once in the branches of an ``#if``.
    count: int
    #: The loops it is declared in.
    rounds: _Rounds
    #: The kind of code that sees it.
    scope: str
    type: Written | None
    #: Whether the customer wrote that type on it.
    written: bool
    #: For an ``out var``: the call, for :func:`_same_call`.
    call: tuple | None
    #: Whether the code around it was read without an error.
    read: bool
    reference: bool  # of a class or an interface


class Names:
    """The variables of one run that have a name of their own."""

    def __init__(self) -> None:
        self.variables: list[_Variable] = []
        #: Kept values whose type cannot be read, each a ``(line, code)``.
        self.unread: list[tuple[int, str]] = []

    def _suffix(self, prefix: str, number: int) -> str:
        return f"{prefix}v{number}__"

    def in_code(self, code: str, prefix: str) -> bool:
        """Whether ``code`` has one of the variables."""
        return bool(self.variables) and re.search(rf"{prefix}v\d+__", code) is not None

    def out(self, text: str, prefix: str) -> str:
        """``text`` with the customer's names."""
        return re.sub(rf"{prefix}v\d+__", "", text) if self.variables and prefix in text else text

    def mark(self, path: str, text: str, begin) -> list[tuple[int, int, bytes]]:
        """The edits that rename the variables of ``text``. ``begin`` gives the
        types and the prefix, and is asked only when there is one."""
        if not _DECLARES.search(text):
            return []
        edits: list[tuple[int, int, bytes]] = []
        for bounds, uses in _variables(syntax._parse(text, "csharp")):
            types, prefix = begin()
            name = bounds[0][0]
            if prefix in _text(name):
                continue  # an earlier engine run's
            scope = arms._scope(bounds[0][1])
            kind, written, call = _declared_type(bounds[0][1], path, types)
            suffix = self._suffix(prefix, len(self.variables)).encode()
            self.variables.append(_Variable(
                _bare(name), name.start_point[0] + 1, len(bounds), _rounds(name), scope.type, kind, written, call, not scope.has_error,
                _is_class(kind, uses, path, types),
            ))
            edits += [(n.end_byte, n.end_byte, suffix) for n in (*(n for n, _ in bounds), *uses)]
        return edits

    def settle(self, path: str, text: str, prefix: str, types, refuse, written: list[tuple[str, str, str]]) -> str:
        """``text`` with what it lost declared again, and the customer's names.
        ``written`` gets the type of each declaration, with the name after it."""
        if not self.variables or prefix not in text:
            return text
        found: dict[int, tuple[list[Node], list[Node]]] = {}
        for node in _walk(syntax._parse(text, "csharp")):
            match = re.search(rf"{prefix}v(\d+)__$", _text(node)) if node.type in _NAMES else None
            if match is None or node.named_children:
                continue
            bound = arms._binds(node)
            found.setdefault(int(match[1]), ([], []))[bound is None].append(node if bound is None else bound)
        #: By place: the declarations of their own, and the type before a name.
        edits: dict[int, tuple[list[bytes], list[bytes]]] = {}
        for number, (bounds, uses) in sorted(found.items()):
            variable = self.variables[number]
            lost = [n for n in uses if not any(arms._in_scope(n, b) for b in bounds)]
            if not lost and (not uses or len(bounds) >= variable.count):
                continue
            again = _again(variable, lost, bounds, path, text, types)
            unread = next((line for line, code in self.unread if self._suffix(prefix, number) in code), None)
            if not isinstance(again, str) and unread is not None:
                again = f"the type of the value on line {unread} that uses it cannot be read"
            if isinstance(again, str):
                refuse(path, _REASON.format(line=variable.line, name=variable.name, why=again))
            else:
                at, new = again
                edits.setdefault(at, ([], []))[b";" not in new].append(new)
                kind = self.out(new.decode().split(";")[0], prefix).strip()  # `T` before the name, or `T name`
                written.append(("", kind.removesuffix(f" {variable.name}"), f" {variable.name}"))
        return self.out(arms._edited(text, [(at, at, b"".join(own + typed)) for at, (own, typed) in edits.items()]), prefix)


_NAMES = ("identifier", "implicit_parameter", "single_variable_designation")


def _bare(name: Node) -> str:
    return _text(name).lstrip("@")


def _variables(root: Node):
    """``([(name, declaration)], uses)`` of each variable an ``out`` argument
    or a pattern declares that is given a value again, or named by ``nameof``.
    A statement in another part of an ``#if`` may declare it as well. ``_`` is
    a discard, and no variable."""
    named: dict[str, list[Node]] = {}
    for node in _walk(root):
        if node.type in _NAMES and not node.named_children and _bare(node) != "_":
            named.setdefault(_bare(node), []).append(node)
    for nodes in named.values():
        bounds = [(n, b) for n in nodes if (b := arms._binds(n)) is not None]
        ours = [(n, b) for n, b in bounds if _in_expression(b)]
        if not ours:
            continue
        spans = {id(b): _span(b) for _, b in bounds}
        groups: dict[tuple[int, int], tuple[list, list]] = {}
        for n, b in ours:
            groups.setdefault(spans[id(b)], ([], []))[0].append((n, b))
        for n, b in bounds:
            if (n, b) not in ours and spans[id(b)] in groups:
                groups[spans[id(b)]][0].append((n, b))
        for n in nodes:
            if arms._binds(n) is not None or not arms.uses_a_variable(n):
                continue
            around = [span for span in spans.values() if span[0] <= n.start_byte < span[1]]
            nearest = min(around, key=lambda s: s[1] - s[0], default=None)
            if nearest in groups:
                groups[nearest][1].append(n)
        for held, uses in groups.values():
            if any(_gives(n) or _nameof(n) for n in uses):
                yield held, uses


def _span(bound: Node) -> tuple[int, int]:
    """Where the variable ``bound`` declares is seen, as :func:`arms._in_scope` has it."""
    if bound.type == "parameter":
        scope = bound.parent.parent
    elif bound.type == "implicit_parameter":
        scope = bound.parent
    else:
        scope = bound if bound.type == "foreach_statement" else arms._scope(bound)
    return scope.start_byte, scope.end_byte


def _in_expression(bound: Node) -> bool:
    """Whether an ``out`` argument or a pattern declares ``bound``, not a statement."""
    if bound.type == "declaration_expression":
        return bound.parent is not None and bound.parent.type == "argument" and _text(bound.parent).startswith("out")
    if bound.type in ("declaration_pattern", "recursive_pattern", "var_pattern"):
        return True
    around = arms._within(bound, ("declaration_pattern", "var_pattern", "recursive_pattern", "block"))
    return bound.type in ("identifier", "single_variable_designation") and around is not None and around.type != "block"


def _gives(name: Node) -> bool:
    """Whether the variable is given a value there without being read."""
    parent = name.parent
    if parent.type == "assignment_expression":
        return name == parent.child_by_field_name("left") and _operator(parent) == "="
    if parent.type != "argument":
        return False
    if _text(parent).startswith("out"):
        return True
    outer = parent.parent
    while outer.type == "tuple_expression" and outer.parent.type == "argument":
        outer = outer.parent.parent
    return outer.type == "tuple_expression" and outer.parent.type == "assignment_expression" and outer == outer.parent.child_by_field_name("left")


def _operator(assignment: Node) -> str:
    left = assignment.child_by_field_name("left")
    return _text(left.next_sibling) if left.next_sibling is not None else ""


def _nameof(name: Node) -> bool:
    call = arms._within(name, ("invocation_expression",))
    return call is not None and _text(call.child_by_field_name("function")) == "nameof"


def _is_class(kind: Written | None, uses: list[Node], path: str, types) -> bool:
    """Whether the type is a class or an interface: by its declaration, or as
    the customer's code compares a value of it with ``null`` or uses ``?.`` on one."""
    if kind is None or types.kind(kind) != "unknown":
        return kind is not None and types.kind(kind) == "ref"
    if kind.text.rstrip().endswith("?"):
        return False
    return _flat(kind.text).rpartition(".")[2] == "IPAddress" and types.declared("IPAddress") == [] or any(_may_be_null(n) for n in uses)


def _may_be_null(name: Node) -> bool:
    """Whether ``name`` stands where C# takes no plain value type."""
    parent = name.parent
    if parent.type in ("binary_expression", "assignment_expression", "is_pattern_expression"):
        first, *_, last = parent.named_children
        operator = "is" if parent.type == "is_pattern_expression" else _operator(parent)
        return name == first and (operator in ("??", "??=") or operator in ("==", "!=", "=", "is") and
                                  re.fullmatch(r"(?:not\s+)?null", _text(last)) is not None)
    return parent.type == "conditional_access_expression" and name == parent.named_children[0]


#: How many loops and lambdas are around a place, and the labels that a later
#: ``goto`` in the same code jumps back to from behind it.
_Rounds = tuple[int, frozenset[str]]


def _rounds(node: Node) -> _Rounds:
    """The rounds that code put directly before ``node`` is run in."""
    count, labels, at = 0, set(), node.start_byte
    around = node
    while (parent := around.parent) is not None and parent.type not in arms._TYPES:
        count += parent.type in _AGAIN
        if parent.type in arms._MEMBERS and parent.type != "global_statement" or parent.type in arms._LAMBDAS or parent.parent is None:
            labels |= {label for label, start, end in _jumps(parent) if start < at < end}
        around = parent
    return count, frozenset(labels)


def _jumps(code: Node) -> Iterator[tuple[str, int, int]]:
    """``(label, start, end)`` of what each ``goto`` in ``code`` runs again
    (nothing, for a label ahead of it). One to a ``case`` may go to any section, so that is the whole ``switch``."""
    for jump in _walk(code):
        if jump.type != "goto_statement":
            continue
        name = next((c for c in jump.named_children if c.type == "identifier"), None)
        if name is None or any(_text(c) == "case" for c in jump.children):
            body = arms._within(jump, ("switch_body",))
            if body is not None:
                yield f"switch {_text(body.parent.child_by_field_name('value') or body.parent.named_children[0])}", body.start_byte, body.end_byte
            continue
        for label in _walk(code):
            if label.type == "labeled_statement" and _bare(label.named_children[0]) == _bare(name):
                yield _bare(name), label.start_byte, jump.end_byte


def _like(there: _Rounds, variable: _Variable, use: Node) -> bool:
    """Whether a declaration run in the rounds ``there`` gives ``use`` a new
    variable as often as the removed one did. A loop that went with the removed
    code counts no longer."""
    count, labels = _rounds(use)
    return there == (min(variable.rounds[0], count), variable.rounds[1] & labels)


# ---------------------------------------------------------------------------
# The type


def _declared_type(bound: Node, path: str, types) -> tuple[Written | None, bool, tuple | None]:
    """The type ``bound`` declares, whether it is written on it, and the call
    of an ``out var``."""
    named = bound.child_by_field_name("type")
    if named is not None and named.type != "implicit_type":
        return Written(_text(named), path, named), True, None
    if bound.type == "declaration_expression":
        call = bound.parent.parent.parent
        return _given_out(bound.parent, call, path, types), False, _call(bound.parent, call, path, types)
    test = bound.parent
    if test.type != "is_pattern_expression" or any(c.type.endswith("_designation") for c in bound.named_children):
        return None, False, None
    found = arms._type_of(test.child_by_field_name("expression"), path, types)
    if found is not None and bound.type == "recursive_pattern":
        found = Written(found.text.rstrip().rstrip("?"), found.path, found.at)  # `{ }` matches no null
    return found, False, None


def _given_out(argument: Node, call: Node, path: str, types) -> Written | None:
    """The type of the ``out var`` ``argument``, where it is written."""
    if call is None or call.type != "invocation_expression":
        return None
    receiver, method = cs_receiver_types.call_parts(call)
    if receiver is None or method is None:
        return _parameter(argument, path, types)
    if (found := arms._dictionary_value(call, path, types)) is not None:
        return found
    kind, name = _text(receiver), _text(method)
    if receiver.type == "predefined_type":
        return Written(kind, path, receiver) if kind in _NUMBERS and name == "TryParse" else None
    simple = _flat(kind).rpartition(".")[2]
    space, methods = _PARSED.get(simple, ("", ()))
    if name in methods and arms._means_platform(receiver, simple, space, path, types):
        return Written(kind, path, receiver)
    return _parameter(argument, path, types)


def _parameter(argument: Node, path: str, types) -> Written | None:
    """The type of the ``out`` parameter of the checkout's one method for it."""
    found, proven = arms._parameter(arms.Place("argument", node=argument), path, types)
    return found if proven and found is not None and re.match(r"out\b", _text(found.at)) else None


def _call(argument: Node, call: Node, path: str, types) -> tuple | None:
    if call is None or call.type != "invocation_expression":
        return None
    given = [a for a in argument.parent.named_children if a.type == "argument"]
    receiver, _ = cs_receiver_types.call_parts(call)
    root = receiver
    while root is not None and root.type != "identifier" and root.named_children:
        root = root.named_children[0]
    bound = arms._sole_binding(root, _text(root)) if root is not None and root.type == "identifier" else None
    others = [(a.named_children[-1], _text(a)) for a in given if a != argument]
    return (
        _flat(_text(call.child_by_field_name("function"))), given.index(argument), _flat(_text(bound)) if bound is not None else None,
        [(text, arms._type_of(value, path, types) or _imported(value, path, types)) for value, text in others],
    )


def _imported(value: Node, path: str, types) -> Written | None:
    """The type of ``Keys.A``, a constant or field of the checkout's type
    ``Keys`` nested in one that the file names in a ``using static``."""
    names = re.fullmatch(r"(\w+)\.(\w+)", _text(value))
    if names is None or value.type != "member_access_expression" or arms._static_owner(value.named_children[0], path, types):
        return None
    root, outer = types.root(path), set()
    for using in arms._walk_heads(root) if root is not None else ():
        if using.type == "using_directive" and any(_text(c) == "static" for c in using.children):
            named = types.meant(_text(using.named_children[-1]), path, using)
            outer.update([named[0].full] if named else [])
    parts = arms._one(d for d in types.declared(names[1]) or () if d.full.rpartition(".")[0] in outer)
    held = types.members(parts, names[2])
    if len(held) != 1 or held[0][0].type != "field_declaration":
        return None
    declared = next(c for c in held[0][0].named_children if c.type == "variable_declaration").child_by_field_name("type")
    return Written(_text(declared), held[0][1], declared)


def _same_call(use: Node, removed: tuple | None, path: str, types) -> bool:
    """Whether ``out <use>`` stands where the removed ``out var`` stood: in a
    call of the same method of the same receiver, whose other arguments have the
    same types, so that ``var`` means the same there."""
    if removed is None or use.parent.type != "argument" or use.parent.child_by_field_name("name") is not None:
        return False
    now = _call(use.parent, use.parent.parent.parent, path, types)
    return now is not None and now[:3] == removed[:3] and len(now[3]) == len(removed[3]) and all(
        a == c or b is not None and d is not None and arms._same_declared(b, d, types) for (a, b), (c, d) in zip(now[3], removed[3]))


# ---------------------------------------------------------------------------
# Declaring it again


def _again(variable: _Variable, lost: list[Node], bounds: list[Node], path: str, text: str, types) -> tuple[int, bytes] | str:
    """Where to declare ``variable`` for its uses ``lost``, and the text to put
    there, or why there is none."""
    if any(_conditional(n) for n in (*lost, *bounds)) or variable.count > 1:
        return "it is declared or used in a part under `#if`"
    if bounds:
        return "another copy of its declaration stays"
    if not variable.read:
        return "the code around it could not be read"
    first = lost[0]
    # `out id`, seen by every other use from there on.
    argument = first.parent
    if argument.type == "argument" and _text(argument).startswith("out") and _like(_rounds(first), variable, first):
        scope = arms._scope(argument)
        if all(scope.start_byte <= n.start_byte < scope.end_byte for n in lost):
            if _same_call(first, variable.call, path, types):
                return first.start_byte, b"var "
            spelled = _spelled(variable, lost, path, first, types)
            return (first.start_byte, spelled.encode() + b" ") if spelled else _UNREAD
    statement = _statement(lost, variable)
    if statement is None:
        return "no statement there can declare it"
    if _taken(statement, variable, first):
        return f"another `{variable.name}` is used where it would have to be declared"
    spelled = _spelled(variable, lost, path, first, types)
    if spelled is None:
        return _UNREAD
    assigned = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
    if assigned is not None and assigned.type == "assignment_expression" and assigned.child_by_field_name("left") == first and _operator(assigned) == "=":
        return first.start_byte, spelled.encode() + b" "
    data = text.encode("utf-8")
    line = data.rfind(b"\n", 0, statement.start_byte) + 1
    before = data[line:statement.start_byte]
    after = b" "
    if not before.strip():
        after = (b"\r\n" if data[max(line - 2, 0):line] == b"\r\n" else b"\n") + before
    return statement.start_byte, f"{spelled} {_text(first)};".encode() + after


_UNREAD = "its type cannot be read from the source or written there"


def _conditional(node: Node) -> bool:
    while (node := node.parent) is not None and node.type not in arms._MEMBERS:
        if node.type.startswith("preproc"):
            return True
    return False


def _statement(uses: list[Node], variable: _Variable) -> Node | None:
    """The statement to declare ``variable`` at that all of ``uses`` see, where
    it is run as often as it was. That may be a label before the first use."""
    node = uses[0]
    while node.parent is not None:
        parent = node.parent
        if parent.type in _LISTS and all(parent.start_byte <= n.start_byte < parent.end_byte for n in uses):
            before: Node | None = node
            while before is not None:
                listed = before.named_children[0] if before.type == "global_statement" and before.named_children else before
                if (before == node or listed.type == "labeled_statement") and _like(_rounds(before), variable, uses[0]):
                    return listed if listed.type.endswith("_statement") or listed.type == "block" else None
                before = before.prev_named_sibling
        if parent.type in arms._TYPES:
            return None
        node = parent
    return None


def _taken(statement: Node, variable: _Variable, use: Node) -> bool:
    """Whether the code that would see ``variable``, declared at ``statement``,
    has another one of its name, or a member. Only where that is more code than
    saw it before: a statement without braces has no place for a declaration,
    nor has the body of a ``switch``."""
    if variable.scope in ("block", "compilation_unit"):
        return False
    ours = _text(use)
    for node in _walk(arms._scope(statement) or statement.parent):
        if node.type not in _NAMES or node.named_children or _text(node) == ours:
            continue
        if re.sub(rf"{arms._PREFIX}\w*?v\d+__$", "", _bare(node)) == variable.name and (arms._binds(node) is not None or arms.uses_a_variable(node)):
            return True
    return False


def _spelled(variable: _Variable, uses: list[Node], path: str, at: Node, types) -> str | None:
    """How the type of ``variable`` is written at ``at``. A ``var`` can hold a
    null, which a type with nullable annotations on says with a ``?``."""
    found = variable.type
    if found is None:
        return None
    if variable.written:
        return found.text
    kind = "ref" if variable.reference else types.kind(found)
    bare = types.spelled(found, os.path.abspath(path), at)
    if bare is None or kind in ("value", "nullable") or all(_never_null(n) for n in uses if _gives(n)):
        return bare
    on = _annotated(path, at, types)
    if on is None or on and kind != "ref":
        return None
    return bare + "?" if on else bare


def _never_null(name: Node) -> bool:
    """Whether the value given to ``name`` there is certainly not null."""
    if name.parent.type != "assignment_expression":
        return False
    value = arms._bare(name.parent.child_by_field_name("right"))
    return value.type in ("object_creation_expression", "implicit_object_creation_expression", "array_creation_expression",
                          "implicit_array_creation_expression", "collection_expression", "interpolated_string_expression", "typeof_expression") \
        or value.type.endswith("_literal") and value.type != "null_literal"


_DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*nullable[ \t]+(enable|disable|restore)(?:[ \t]+(annotations|warnings))?", re.M)
_HOLDER = re.compile(r"</?(?:PropertyGroup|When|Otherwise)\b[^>]*>")
_SETTING = re.compile(r"<Nullable\b([^>]*)>\s*([^<]*?)\s*</Nullable>", re.I)


def _annotated(path: str, at: Node, types) -> bool | None:
    """Whether nullable annotations are on at ``at``; ``None`` when that can't be read."""
    before = source_bytes.of(at)[:at.start_byte].decode("utf-8", "replace")
    said = [m[1] for m in _DIRECTIVE.finditer(before) if m[2] != "warnings"]
    if said and said[-1] != "restore":
        return said[-1] == "enable"
    folder = Path(types.project(path))
    projects = sorted(folder.glob("*.csproj"))
    if not projects:
        return None
    found = _setting(projects)
    top = Path(os.path.abspath(source_index.checkout_root(types.repo_dir)))
    for current in (folder, *folder.parents) if found == [] else ():
        shared = current / "Directory.Build.props"
        if shared.is_file():
            found = _setting([shared])
            if found or not re.search(r"<Import\b", shared.read_text(errors="replace")):
                break
        if current == top:
            break
    on = {value in ("enable", "annotations") for value in found or ()}
    return None if found is None or len(on) > 1 else on == {True}


def _setting(files: list[Path]) -> list[str] | None:
    """The values of ``<Nullable>`` in ``files``; ``None`` for one that depends
    on something. ``'$(Nullable)' == ''`` is no condition, and a property that
    is and is not a value gives one of two values, whichever it is."""
    found, depending = [], {}
    for file in files:
        try:
            text = re.sub(r"<!--.*?-->", "", file.read_text(errors="replace"), flags=re.S)
        except OSError:
            return None
        for setting in _SETTING.finditer(text):
            attributes, value = setting.groups()
            # A condition on what holds the entry.
            opened = [m[0] for m in _HOLDER.finditer(text[:setting.start()])]
            if "Condition" in (opened or [""])[-1] or sum(-1 if tag.startswith("</") else 1 for tag in opened if "Property" not in tag):
                return None
            condition = re.search(r"""\bCondition\s*=\s*(?:"([^"]*)"|'([^']*)')""", attributes)
            asked = re.sub(r"'\$\(Nullable\)'\s*==\s*''\s*(?:and\b)?", "", (condition[1] or condition[2] or "") if condition else "", flags=re.I)
            asked = re.sub(r"\s+", "", asked)
            if value.lower() not in ("enable", "disable", "annotations", "warnings"):
                return None
            if not asked:
                found.append(value.lower())
                continue
            one = re.fullmatch(r"('\$\(\w+\)')([!=]=)('[^'$]*')", asked)
            if one is None:
                return None
            depending.setdefault((one[1], one[3]), {})[one[2]] = value.lower()
        if len(re.findall(r"<Nullable\b", text, re.I)) != len(_SETTING.findall(text)):
            return None
    if any(len(values) != 2 for values in depending.values()):
        return None
    return found + [value for values in depending.values() for value in values.values()]
