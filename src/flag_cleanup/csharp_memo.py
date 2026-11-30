"""C# keyless wrappers that hold the read's value between calls (a memo).

A gate read on every tick often keeps its last answer:

    public bool IsEnabled
    {
        get
        {
            var generation = Interlocked.Read(ref _generation);
            var now = _clock.GetUtcNow();
            var held = Volatile.Read(ref _held);
            if (held is not null && held.Generation == generation && now < held.Until)
                return held.Value;
            var value = _client.BoolVariation("k", context, false);
            if (_client.IsInitialized)
                Volatile.Write(ref _held, new Held(value, generation, now + Interval));
            return value;
        }
    }

Once the read is folded to the kept literal, every value the member returns
is that literal: ``value`` is the literal, and ``held.Value`` was stored from
``value`` by this member and nothing else. So the member is a keyless wrapper
of the read (:func:`memo_read`), and inlining it drops the rest of its body,
which may only:

* read or write the class's own private fields through ``Interlocked`` or
  ``Volatile`` (the memo's own state, which nothing else reads);
* call ``GetUtcNow()`` on a private ``TimeProvider`` field;
* read ``IsInitialized`` on the read's own receiver, the SDK client;
* compare and combine those values with the operators of the types listed
  in :data:`_VALUE_TYPES`, which are the runtime's own.

The memo is a private instance field whose every mention in the class is in
this member, written only as ``Volatile.Write(ref f, new R(…))``, ``f = new
R(…)`` or with ``null``, its value slot always the read's local. ``R`` is a
private sealed positional record nested in the class, with no body, base or
attribute, so its value property is exactly what the construction passed,
and no ``with`` expression appears in the class. A ``return f.P`` must sit
under a test that the local is not null (``m is not null &&``/``m != null
&&``), which the original evaluated first too.

What the class keeps around such a member (:func:`machinery`) goes with the
class when the class goes: an event subscription of its own private handler
in the constructor, a ``Dispose`` that only removes it, the handler, the memo
record and fields initialised to a ``TimeSpan`` constant.

Not checked here, and checked where the wrapper is qualified: that the
checkout declares no type named ``Interlocked``, ``Volatile`` or
``TimeProvider`` that would make those calls its own code.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import cross_file_keys

#: Types whose values the dropped body may compare and combine: the
#: runtime's, so every operator on them is the runtime's own.
_VALUE_TYPES = frozenset(
    {
        "bool", "int", "long", "uint", "ulong", "short", "byte",
        "DateTimeOffset", "System.DateTimeOffset", "TimeSpan", "System.TimeSpan",
        "DateTime", "System.DateTime",
    }
)
_PRIMITIVE_LONGS = frozenset({"long", "ulong", "int", "uint"})
_OPERATORS = frozenset({"&&", "||", "==", "!=", "<", ">", "<=", ">=", "+", "-"})
#: Names the dropped body calls through: a checkout type of one of them
#: would make the call its own code.
SHADOWABLE = frozenset({"Interlocked", "Volatile", "TimeProvider"})
_TIME_PROVIDERS = frozenset({"TimeProvider", "System.TimeProvider"})
_NULL_GUARD = re.compile(r"^\(*\s*(?P<m>@?\w+)\s*(?:is\s+not\s+null|!=\s*null)\s*(?:&&|\)*$)")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _named(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _name(node: Node | None) -> str | None:
    name = node.child_by_field_name("name") if node is not None else None
    return _text(name) if name is not None and name.type == "identifier" else None


@dataclass(frozen=True)
class _Field:
    name: str
    type: str
    node: Node
    static: bool
    readonly: bool


@dataclass(frozen=True)
class _Record:
    name: str
    node: Node
    #: Positional parameter names and types, in order.
    slots: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Memo:
    """What :func:`memo_read` proved: the memo field and its record."""

    field: str
    record: str
    #: Fields the member reads or writes besides the memo.
    state: frozenset[str]


def _fields(owner: Node) -> dict[str, _Field]:
    body = owner.child_by_field_name("body")
    found: dict[str, _Field] = {}
    for member in _named(body) if body is not None else ():
        if member.type != "field_declaration":
            continue
        declaration = next((c for c in member.named_children if c.type == "variable_declaration"), None)
        if declaration is None:
            continue
        type_node = declaration.child_by_field_name("type")
        words = _modifiers(member)
        for declarator in declaration.named_children:
            if declarator.type == "variable_declarator" and (name := _name(declarator)):
                found[name] = _Field(
                    name,
                    _text(type_node) if type_node is not None else "",
                    member,
                    "static" in words or "const" in words,
                    "readonly" in words or "const" in words,
                )
    return found


def _starts_empty(declaration: Node, name: str) -> bool:
    """Whether the field ``name`` of ``declaration`` has no initializer, or
    ``= null``."""
    for variable in (c for c in declaration.named_children if c.type == "variable_declaration"):
        for declarator in (d for d in variable.named_children if d.type == "variable_declarator"):
            if _name(declarator) != name:
                continue
            name_node = declarator.child_by_field_name("name")
            values = [c for c in _named(declarator) if name_node is None or c.id != name_node.id]
            values = [v for v in values if v.type != "equals_value_clause"] + [
                x for v in values if v.type == "equals_value_clause" for x in _named(v)
            ]
            return not values or (len(values) == 1 and values[0].type == "null_literal")
    return False


def _private(member: Node) -> bool:
    words = _modifiers(member)
    return not words & {"public", "internal", "protected"} and not any(
        c.type == "attribute_list" for c in member.children
    )


def _records(owner: Node) -> dict[str, _Record]:
    """The private sealed positional records nested in ``owner`` that hold
    nothing but their positional properties."""
    body = owner.child_by_field_name("body")
    found: dict[str, _Record] = {}
    for member in _named(body) if body is not None else ():
        if member.type != "record_declaration" or not _private(member):
            continue
        words = _modifiers(member)
        if "sealed" not in words or "partial" in words:
            continue
        if any(c.type in ("base_list", "type_parameter_list", "attribute_list") for c in member.children):
            continue
        inner = member.child_by_field_name("body")
        if inner is not None and _named(inner):
            continue
        parameters = next((c for c in member.named_children if c.type == "parameter_list"), None)
        if parameters is None or (name := _name(member)) is None:
            continue
        slots: list[tuple[str, str]] = []
        for parameter in _named(parameters):
            type_node = parameter.child_by_field_name("type")
            pname = _name(parameter)
            if (
                parameter.type != "parameter"
                or type_node is None
                or pname is None
                or any(c.type in ("modifier", "attribute_list", "equals_value_clause") for c in parameter.children)
                or any(not c.is_named and _text(c) == "=" for c in parameter.children)
            ):
                break
            slots.append((pname, _text(type_node)))
        else:
            found[name] = _Record(name, member, tuple(slots))
    return found


def _ref_field(argument: Node, fields: dict[str, _Field]) -> str | None:
    """``ref f`` for an own instance field ``f`` (or ``ref this.f``)."""
    if not any(not c.is_named and _text(c) == "ref" for c in argument.children):
        return None
    value = _named(argument)
    if len(value) != 1:
        return None
    target = value[0]
    if target.type == "member_access_expression":
        receiver = target.child_by_field_name("expression")
        if receiver is None or receiver.type != "this_expression" and _text(receiver) != "this":
            return None
        target = target.child_by_field_name("name")
    if target is None or target.type != "identifier":
        return None
    field = fields.get(_text(target))
    return field.name if field is not None and not field.static else None


def _static_call(node: Node, owner_name: str, method: str) -> list[Node] | None:
    """The arguments of ``Owner.method(…)`` (``System.Threading.`` allowed)."""
    if node.type != "invocation_expression":
        return None
    function = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    if function is None or arguments is None or function.type != "member_access_expression":
        return None
    receiver = function.child_by_field_name("expression")
    name = function.child_by_field_name("name")
    if name is None or _text(name) != method or receiver is None:
        return None
    if _text(receiver) not in (owner_name, f"System.Threading.{owner_name}", f"global::System.Threading.{owner_name}"):
        return None
    args = [c for c in _named(arguments) if c.type == "argument"]
    if any(c.child_by_field_name("name") is not None for c in args):
        return None
    return args


class _Proof:
    def __init__(self, owner: Node, member: Node, read: Node):
        self.owner = owner
        self.member = member
        self.read = read
        self.fields = _fields(owner)
        self.records = _records(owner)
        #: local -> its type, or a record name for a memo local.
        self.locals: dict[str, str] = {}
        self.memo_locals: set[str] = set()
        self.value: str | None = None
        self.memo: str | None = None
        self.record: _Record | None = None
        self.slot: int | None = None
        self.state: set[str] = set()
        self.returns: list[str] = []
        receiver = None
        function = read.child_by_field_name("function")
        if function is not None and function.type == "member_access_expression":
            receiver = function.child_by_field_name("expression")
        self.client = _text(receiver) if receiver is not None and receiver.type == "identifier" else None

    # --- what a dropped expression may be --------------------------------

    def value_type(self, node: Node) -> str | None:
        """The type of a value the dropped body only computes, or ``None``."""
        if node.type == "parenthesized_expression":
            inner = _named(node)
            return self.value_type(inner[0]) if len(inner) == 1 else None
        if node.type == "boolean_literal":
            return "bool"
        if node.type == "integer_literal":
            return "int"
        if node.type == "identifier":
            name = _text(node)
            if name in self.locals and name not in self.memo_locals:
                return self.locals[name]
            field = self.fields.get(name)
            if field is not None and name not in self.locals and field.static and field.readonly:
                return field.type if field.type in _VALUE_TYPES else None
            return None
        if node.type == "member_access_expression":
            receiver = node.child_by_field_name("expression")
            name = node.child_by_field_name("name")
            if (
                receiver is not None
                and receiver.type == "identifier"
                and _text(receiver) in self.memo_locals
                and name is not None
                and self.record is not None
            ):
                slot = next((t for n, t in self.record.slots if n == _text(name)), None)
                return slot if slot in _VALUE_TYPES else None
            return None
        if node.type == "prefix_unary_expression":
            operator = node.child_by_field_name("operator")
            inner = node.child_by_field_name("operand")
            if operator is not None and _text(operator) == "!" and inner is not None:
                return "bool" if self.value_type(inner) == "bool" else None
            return None
        if node.type == "binary_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            operator = node.child_by_field_name("operator")
            if left is None or right is None or operator is None or _text(operator) not in _OPERATORS:
                return None
            a, b = self.value_type(left), self.value_type(right)
            if a is None or b is None:
                return None
            if _text(operator) in ("+", "-"):
                return a if a not in ("bool",) else None
            return "bool"
        return None

    def condition(self, node: Node) -> bool:
        """A condition that only computes: :meth:`value_type` ``bool``, or
        ``m is not null && rest``, grouped as C# does or as a grammar that
        takes the whole ``null && rest`` as the pattern's constant reads it."""
        if self.value_type(node) == "bool":
            return True
        if node.type == "binary_expression":
            # `m is not null && rest`, as C# groups it: the memo test on the
            # left, and every other operand computes.
            operator = node.child_by_field_name("operator")
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            return (
                operator is not None and _text(operator) == "&&" and left is not None and right is not None
                and self.condition(left) and self.value_type(right) == "bool"
            )
        if node.type != "is_pattern_expression":
            return False
        subject = node.child_by_field_name("expression")
        pattern = node.child_by_field_name("pattern")
        if subject is None or subject.type != "identifier" or _text(subject) not in self.memo_locals:
            return False
        if pattern is None or pattern.type != "negated_pattern":
            return False
        constant = _named(pattern)
        if len(constant) != 1 or constant[0].type != "constant_pattern":
            return False
        inner = _named(constant[0])
        if len(inner) != 1:
            return False
        if inner[0].type == "null_literal":
            return True
        # `null && a && b` read as one constant: its leftmost leaf is `null`
        # and every other operand computes.
        chain = inner[0]
        operands: list[Node] = []
        while chain.type == "binary_expression":
            operator = chain.child_by_field_name("operator")
            if operator is None or _text(operator) != "&&":
                break
            right = chain.child_by_field_name("right")
            if right is None:
                return False
            operands.append(right)
            chain = chain.child_by_field_name("left")
            if chain is None:
                return False
        return chain.type == "null_literal" and bool(operands) and all(self.value_type(o) == "bool" for o in operands)

    # --- statements --------------------------------------------------------

    def declaration(self, statement: Node) -> bool:
        if any(c.type == "modifier" for c in statement.children) or any(
            not c.is_named and _text(c) in ("using", "await") for c in statement.children
        ):
            return False
        declaration = next((c for c in statement.named_children if c.type == "variable_declaration"), None)
        declarators = [c for c in declaration.named_children if c.type == "variable_declarator"] if declaration else []
        if len(declarators) != 1:
            return False
        declarator = declarators[0]
        name = _name(declarator)
        name_node = declarator.child_by_field_name("name")
        values = [c for c in _named(declarator) if name_node is None or c.id != name_node.id]
        if name is None or name.startswith("@") or name in self.locals or name in self.fields or len(values) != 1:
            return False
        declared = declaration.child_by_field_name("type")
        written = _text(declared) if declared is not None and declared.type != "implicit_type" else None
        value = values[0]
        if value.id == self.read.id:
            if self.value is not None or written not in (None, "bool"):
                return False
            self.value = name
            self.locals[name] = "bool"
            return True
        typed = self.initializer(value)
        if typed is None:
            return False
        kind, type_name = typed
        if written is not None and written != type_name and not (kind == "memo" and written in (f"{type_name}?", type_name)):
            return False
        self.locals[name] = type_name
        if kind == "memo":
            self.memo_locals.add(name)
        return True

    def initializer(self, value: Node) -> tuple[str, str] | None:
        """``("plain", type)`` or ``("memo", record)`` for a local's value."""
        for method in ("Read",):
            for owner_name in ("Interlocked", "Volatile"):
                args = _static_call(value, owner_name, method)
                if args is None or len(args) != 1:
                    continue
                field = _ref_field(args[0], self.fields)
                if field is None:
                    return None
                return self.field_value(field, owner_name)
        if value.type == "identifier" and _text(value) in self.fields:
            return self.field_value(_text(value), None)
        if value.type == "invocation_expression":
            function = value.child_by_field_name("function")
            arguments = value.child_by_field_name("arguments")
            if (
                function is not None
                and function.type == "member_access_expression"
                and arguments is not None
                and not _named(arguments)
            ):
                receiver = function.child_by_field_name("expression")
                name = function.child_by_field_name("name")
                field = self.fields.get(_text(receiver)) if receiver is not None and receiver.type == "identifier" else None
                if (
                    name is not None
                    and _text(name) == "GetUtcNow"
                    and field is not None
                    and not field.static
                    and field.readonly
                    and field.type in _TIME_PROVIDERS
                ):
                    self.state.add(field.name)
                    return ("plain", "DateTimeOffset")
            return None
        if value.type == "member_access_expression":
            receiver = value.child_by_field_name("expression")
            name = value.child_by_field_name("name")
            if (
                receiver is not None
                and receiver.type == "identifier"
                and self.client is not None
                and _text(receiver) == self.client
                and name is not None
                and _text(name) == "IsInitialized"
            ):
                return ("plain", "bool")
        return None

    def field_value(self, name: str, through: str | None) -> tuple[str, str] | None:
        field = self.fields[name]
        if field.static:
            return None
        declared = field.type.removesuffix("?").strip()
        if declared in self.records and field.type.endswith("?") or declared in self.records and through is not None:
            if self.memo is not None and self.memo != name:
                return None
            self.memo = name
            self.record = self.records[declared]
            return ("memo", declared)
        if field.type in _PRIMITIVE_LONGS and through == "Interlocked" or field.type in _VALUE_TYPES and through == "Volatile":
            self.state.add(name)
            return ("plain", field.type)
        return None

    def memo_write(self, statement: Node) -> bool:
        """``Volatile.Write(ref f, new R(…))`` or ``f = new R(…)``, with the
        read's local in the value slot and every other argument computing."""
        if statement.type != "expression_statement" or len(_named(statement)) != 1:
            return False
        expression = _named(statement)[0]
        target: str | None = None
        created: Node | None = None
        args = _static_call(expression, "Volatile", "Write")
        if args is not None and len(args) == 2:
            target = _ref_field(args[0], self.fields)
            parts = _named(args[1])
            created = parts[0] if len(parts) == 1 else None
        elif expression.type == "assignment_expression":
            left = expression.child_by_field_name("left")
            operator = expression.child_by_field_name("operator")
            if left is not None and left.type == "identifier" and operator is not None and _text(operator) == "=":
                target = _text(left) if _text(left) in self.fields and _text(left) not in self.locals else None
                created = expression.child_by_field_name("right")
        if target is None or created is None:
            return False
        if self.memo is None:
            field = self.fields[target]
            declared = field.type.removesuffix("?").strip()
            if field.static or declared not in self.records:
                return False
            self.memo, self.record = target, self.records[declared]
        if target != self.memo or self.record is None:
            return False
        if created.type == "null_literal":
            return True
        if created.type != "object_creation_expression" or created.child_by_field_name("initializer") is not None:
            return False
        type_node = created.child_by_field_name("type")
        arguments = created.child_by_field_name("arguments")
        if type_node is None or _text(type_node) != self.record.name or arguments is None:
            return False
        passed = [c for c in _named(arguments) if c.type == "argument"]
        if len(passed) != len(self.record.slots) or any(
            c.child_by_field_name("name") is not None or any(not k.is_named and _text(k) in ("ref", "out", "in") for k in c.children)
            for c in passed
        ):
            return False
        slot: int | None = None
        for index, argument in enumerate(passed):
            parts = _named(argument)
            if len(parts) != 1:
                return False
            if parts[0].type == "identifier" and _text(parts[0]) == self.value:
                if slot is not None or self.record.slots[index][1] != "bool":
                    return False
                slot = index
            elif self.value_type(parts[0]) is None:
                return False
        if slot is None or self.slot not in (None, slot):
            return False
        self.slot = slot
        return True

    def memo_return(self, statement: Node, guard: Node | None) -> bool:
        """``return m.P`` for the value slot ``P``, under a null test of ``m``."""
        parts = _named(statement)
        if statement.type != "return_statement" or len(parts) != 1 or parts[0].type != "member_access_expression":
            return False
        receiver = parts[0].child_by_field_name("expression")
        name = parts[0].child_by_field_name("name")
        if receiver is None or receiver.type != "identifier" or _text(receiver) not in self.memo_locals or name is None:
            return False
        match = _NULL_GUARD.match(" ".join(_text(guard).split())) if guard is not None else None
        if match is None or match.group("m") != _text(receiver):
            return False
        self.returns.append(_text(name))
        return True

    def prove(self, body: Node) -> Memo | None:
        statements = _named(body)
        if not statements or statements[-1].type != "return_statement":
            return None
        for statement in statements:
            if statement.type == "local_declaration_statement":
                if not self.declaration(statement):
                    return None
            elif statement.type == "if_statement":
                condition = statement.child_by_field_name("condition")
                consequence = statement.child_by_field_name("consequence")
                if statement.child_by_field_name("alternative") is not None or condition is None or consequence is None:
                    return None
                if not self.condition(condition):
                    return None
                inner = _named(consequence) if consequence.type == "block" else [consequence]
                if len(inner) != 1:
                    return None
                if not (self.memo_write(inner[0]) or self.memo_return(inner[0], condition)):
                    return None
            elif statement.type == "expression_statement":
                if not self.memo_write(statement):
                    return None
            elif statement.type == "return_statement":
                parts = _named(statement)
                if len(parts) != 1 or parts[0].type != "identifier" or _text(parts[0]) != self.value:
                    return None
            else:
                return None
        if self.value is None or self.memo is None or self.record is None or self.slot is None:
            return None
        slot_name = self.record.slots[self.slot][0]
        if any(r != slot_name for r in self.returns):
            return None
        # The memo is this member's alone, and nothing in the class makes a
        # copy of its record with another value.
        owner_body = self.owner.child_by_field_name("body")
        for node in cross_file_keys.walk(owner_body):
            if node.type == "with_expression":
                return None
            if node.type == "identifier" and _text(node) == self.memo:
                if not self.member.start_byte <= node.start_byte < self.member.end_byte:
                    parent = node.parent
                    if not (parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node):
                        return None
            if node.type == "identifier" and _text(node) == self.record.name:
                inside = self.member.start_byte <= node.start_byte < self.member.end_byte
                own = self.record.node.start_byte <= node.start_byte < self.record.node.end_byte
                declares_memo = self.fields[self.memo].node.start_byte <= node.start_byte < self.fields[self.memo].node.end_byte
                if not (inside or own or declares_memo):
                    return None
        memo_field = self.fields[self.memo]
        if memo_field.readonly or not _private(memo_field.node):
            return None
        # A memo seeded by its initializer serves the seed until the first
        # change: only no initializer, or `= null`, starts it empty.
        if not _starts_empty(memo_field.node, self.memo):
            return None
        # A field the member only reads or writes through `Interlocked`/`Volatile`
        # is private too, or another type may share it.
        if any(not _private(self.fields[name].node) for name in self.state):
            return None
        return Memo(self.memo, self.record.name, frozenset(self.state))


def memo_read(body: Node | None, owner: Node, member: Node, is_read: Callable[[Node], bool]) -> Memo | None:
    """What makes ``body`` (a getter's or a ``bool`` method's block) a
    keyless wrapper of its one read through a memo, or ``None``. See the
    module docstring."""
    if body is None or body.type != "block" or owner.type != "class_declaration":
        return None
    words = _modifiers(owner)
    if "partial" in words:
        return None
    reads = [n for n in cross_file_keys.walk(body) if n.type == "invocation_expression" and is_read(n)]
    if len(reads) != 1:
        return None
    return _Proof(owner, member, reads[0]).prove(body)


# --- what goes with the class --------------------------------------------------

_TIMESPAN_FACTORIES = frozenset({"FromDays", "FromHours", "FromMinutes", "FromSeconds", "FromMilliseconds"})
_NUMERIC = frozenset({"integer_literal", "real_literal"})
_COUNTERS = frozenset({"Increment", "Decrement"})


@dataclass(frozen=True)
class Machinery:
    """Members of a memo wrapper's class that go with the class, and the
    library bases they account for."""

    members: frozenset[int]
    bases: frozenset[str]


def _event_hook(expression: Node, operator: str, fields: dict[str, _Field], handlers: set[str]) -> str | None:
    """``f.E += H`` (``-=``): the handler's name, for an own field ``f`` and a
    bare ``H``."""
    if expression.type != "assignment_expression":
        return None
    op = expression.child_by_field_name("operator")
    left = expression.child_by_field_name("left")
    right = expression.child_by_field_name("right")
    if op is None or _text(op) != operator or left is None or right is None:
        return None
    if left.type != "member_access_expression" or right.type != "identifier":
        return None
    receiver = left.child_by_field_name("expression")
    if receiver is None or receiver.type != "identifier" or _text(receiver) not in fields:
        return None
    if fields[_text(receiver)].static:
        return None
    return _text(right) if _text(right) in handlers else None


def _statements(body: Node | None) -> list[Node] | None:
    """The expressions a member's body runs, one per statement."""
    if body is None:
        return None
    if body.type == "arrow_expression_clause":
        return _named(body)
    if body.type != "block":
        return None
    found: list[Node] = []
    for statement in _named(body):
        if statement.type != "expression_statement" or len(_named(statement)) != 1:
            return None
        found.append(_named(statement)[0])
    return found


def _handler(member: Node, fields: dict[str, _Field]) -> bool:
    """A private instance ``void`` method whose body only counts an own
    private instance field (``Interlocked.Increment(ref f)``, ``f++``)."""
    if member.type != "method_declaration" or not _private(member) or _modifiers(member) & {"static", "async", "partial", "extern"}:
        return False
    returns = member.child_by_field_name("returns")
    if returns is None or _text(returns) != "void" or member.child_by_field_name("type_parameters") is not None:
        return False
    expressions = _statements(member.child_by_field_name("body"))
    if not expressions:
        return False
    for expression in expressions:
        target: str | None = None
        for method in _COUNTERS:
            args = _static_call(expression, "Interlocked", method)
            if args is not None and len(args) == 1:
                target = _ref_field(args[0], fields)
                break
        else:
            if expression.type in ("postfix_unary_expression", "prefix_unary_expression"):
                operand = next((c for c in _named(expression)), None)
                if operand is not None and operand.type == "identifier" and _text(operand) in fields:
                    target = _text(operand)
        if target is None or not _private(fields[target].node) or fields[target].static or fields[target].readonly:
            return False
    return True


def _constant_interval(member: Node) -> bool:
    """``static readonly TimeSpan X = TimeSpan.FromHours(1);`` (any of the
    ``From*`` factories, a numeric literal), whatever its access: it computes
    a value and keeps it, and anything reading it spells the class."""
    words = _modifiers(member)
    if member.type != "field_declaration" or not {"static", "readonly"} <= words:
        return False
    if any(c.type == "attribute_list" for c in member.children):
        return False
    declaration = next((c for c in member.named_children if c.type == "variable_declaration"), None)
    if declaration is None:
        return False
    type_node = declaration.child_by_field_name("type")
    declarators = [c for c in declaration.named_children if c.type == "variable_declarator"]
    if type_node is None or _text(type_node) not in ("TimeSpan", "System.TimeSpan") or len(declarators) != 1:
        return False
    name = declarators[0].child_by_field_name("name")
    values = [c for c in _named(declarators[0]) if name is None or c.id != name.id]
    if len(values) != 1 or values[0].type != "invocation_expression":
        return False
    function = values[0].child_by_field_name("function")
    arguments = values[0].child_by_field_name("arguments")
    if function is None or function.type != "member_access_expression" or arguments is None:
        return False
    receiver = function.child_by_field_name("expression")
    method = function.child_by_field_name("name")
    args = [c for c in _named(arguments) if c.type == "argument"]
    return (
        receiver is not None
        and _text(receiver) in ("TimeSpan", "System.TimeSpan")
        and method is not None
        and _text(method) in _TIMESPAN_FACTORIES
        and len(args) == 1
        and len(_named(args[0])) == 1
        and _named(args[0])[0].type in _NUMERIC
    )


def machinery(owner: Node) -> Machinery:
    """What a memo wrapper's class keeps around its deleted member that goes
    with the class (see the module docstring): the members checked here, for
    the residue's own check to skip, and ``IDisposable`` as a base when its
    ``Dispose`` is one of them. Each of them is checked on its own, so an
    empty result only means the residue judges the class as it would any
    other."""
    body = owner.child_by_field_name("body")
    members = _named(body) if body is not None else []
    fields = _fields(owner)
    records = _records(owner)
    handlers = {_name(m) for m in members if _handler(m, fields)} - {None}
    # A handler is only ever hooked and unhooked: no other mention of its name.
    hooked: dict[str, int] = {}
    keep: set[int] = set()
    bases: set[str] = set()
    for member in members:
        if member.type == "record_declaration" and _name(member) in records:
            keep.add(member.id)
        elif member.type == "method_declaration" and _name(member) in handlers:
            keep.add(member.id)
        elif _constant_interval(member):
            keep.add(member.id)
    parameters_of: dict[int, set[str]] = {}
    for member in members:
        if member.type == "constructor_declaration":
            if any(c.type in ("constructor_initializer", "attribute_list") for c in member.children):
                continue
            if "static" in _modifiers(member):
                continue
            parameters = member.child_by_field_name("parameters")
            names = {
                _text(n)
                for p in (_named(parameters) if parameters is not None else ())
                if p.type == "parameter" and (n := p.child_by_field_name("name")) is not None
            }
            expressions = _statements(member.child_by_field_name("body"))
            if expressions is None:
                continue
            assigned: set[str] = set()
            ok = True
            hooks: list[str] = []
            for expression in expressions:
                handler = _event_hook(expression, "+=", fields, handlers)
                if handler is not None:
                    receiver = expression.child_by_field_name("left").child_by_field_name("expression")
                    if _text(receiver) not in assigned:
                        ok = False
                        break
                    hooks.append(handler)
                    continue
                if expression.type != "assignment_expression":
                    ok = False
                    break
                op = expression.child_by_field_name("operator")
                left = expression.child_by_field_name("left")
                right = expression.child_by_field_name("right")
                if (
                    op is None
                    or _text(op) != "="
                    or left is None
                    or left.type != "identifier"
                    or _text(left) not in fields
                    or right is None
                    or right.type != "identifier"
                    or _text(right) not in names
                ):
                    ok = False
                    break
                assigned.add(_text(left))
            if ok and hooks:
                keep.add(member.id)
                parameters_of[member.id] = set(hooks)
                for h in hooks:
                    hooked[h] = hooked.get(h, 0) + 1
        elif member.type == "method_declaration" and _name(member) == "Dispose":
            parameters = member.child_by_field_name("parameters")
            returns = member.child_by_field_name("returns")
            words = _modifiers(member)
            if (
                parameters is None
                or _named(parameters)
                or returns is None
                or _text(returns) != "void"
                or "public" not in words
                or words & {"static", "virtual", "override", "abstract", "new"}
            ):
                continue
            expressions = _statements(member.child_by_field_name("body"))
            if expressions and all(_event_hook(e, "-=", fields, handlers) is not None for e in expressions):
                keep.add(member.id)
                bases.add("IDisposable")
                for e in expressions:
                    h = _text(e.child_by_field_name("right"))
                    hooked[h] = hooked.get(h, 0) + 1
    # Every mention of a handler's name is its declaration, a hook or an unhook.
    for name in handlers:
        mentions = sum(
            1 for n in cross_file_keys.walk(owner) if n.type == "identifier" and _text(n) == name
        )
        if mentions != hooked.get(name, 0) + 1:
            keep -= {m.id for m in members if _name(m) == name or m.id in parameters_of}
            bases.discard("IDisposable")
            keep -= {m.id for m in members if m.type == "method_declaration" and _name(m) == "Dispose"}
    return Machinery(frozenset(keep), frozenset(bases))


_STRINGS = frozenset(
    {"string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"}
)


def spelled_in_strings(repo_dir: str, field: str) -> bool:
    """Whether a C# string anywhere in the checkout spells the memo field's
    name as a word (``GetField("_held", …)`` resetting it by reflection), or
    a file that may could not be read or parsed."""
    from flag_cleanup import source_index
    from flag_cleanup import wrapper_csharp as wc

    word = re.compile(r"(?<![\w@])" + re.escape(field) + r"(?!\w)")
    for f in source_index.files(repo_dir, {".cs"}):
        try:
            text = open(f.resolved, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            return True
        if word.search(text) is None:
            continue
        root = wc.parse(text)
        if root.has_error:
            return True
        for node in cross_file_keys.walk(root):
            if node.type in _STRINGS and word.search(_text(node)):
                return True
    return False


def strip_state(source: str, owner_name: str, field: str, record: str) -> str | None:
    """``source`` with the memo's ``field`` and ``record`` declarations of
    the class ``owner_name`` deleted, once its member is gone: whole lines,
    leading comments with them. ``None`` when either cannot be found alone,
    or when something in the class still names the field, or names the
    record outside the field's declaration: then the member was not all that
    held them, and the close-out keeps the wrapper."""
    from flag_cleanup import mock_stubs, unused
    from flag_cleanup import wrapper_csharp as wc

    root = wc.parse(source)
    if root.has_error:
        return None
    owners = [
        n for n in cross_file_keys.walk(root)
        if n.type == "class_declaration" and _name(n) == owner_name and wc._top_level(n)
    ]
    if len(owners) != 1:
        return None
    owner = owners[0]
    fields = _fields(owner)
    records = _records(owner)
    memo = fields.get(field)
    held = records.get(record)
    if memo is None or held is None:
        return None
    declaration = memo.node
    declarators = [
        d for v in declaration.named_children if v.type == "variable_declaration"
        for d in v.named_children if d.type == "variable_declarator"
    ]
    if len(declarators) != 1:
        return None
    for node in cross_file_keys.walk(owner):
        if node.type != "identifier":
            continue
        text = _text(node)
        inside_field = declaration.start_byte <= node.start_byte < declaration.end_byte
        inside_record = held.node.start_byte <= node.start_byte < held.node.end_byte
        if text == field and not inside_field:
            return None
        if text == record and not (inside_field or inside_record):
            return None
    data = source.encode("utf-8")
    after = source
    for node in sorted((declaration, held.node), key=lambda n: n.start_byte, reverse=True):
        start = mock_stubs._with_leading_comments(node, data)
        text = data[start:node.end_byte].decode("utf-8", "replace")
        after = unused._delete_method(after, unused.Candidate(field, start, node.end_byte, "method", text))
        data = after.encode("utf-8")
    return after
