"""Whether a Dart accessor handed an enum entry WHOLE reads that entry's flag.

``service.isEnabled(Flags.newCheckout)``: the read site names an entry, not a
key, so whether it reads the flag is a fact about the accessor's body. This
module proves it with a whitelist over the repository's declarations, and
answers no to anything it cannot prove.

**Which declarations a read can reach.** The receiver's type is not resolved,
so every declaration the repository makes of the accessor's name is judged:
methods, top-level functions, extension members, and the fields and getters a
``recv.name(x)`` call would invoke. A declaration the entry cannot be passed
to is set aside. The enum must declare no ``with``/``implements``, so its
supertypes are exactly ``Enum`` and ``Object`` by the language: a parameter
typed with any other name cannot take it, unless that name is a type
parameter (judged by its bound) or a typedef the checkout declares. A field
or getter is set aside only when its type is a plain ``bool``, ``int``,
``double``, ``num`` or ``String`` (or ``Future``, ``Stream``, ``List``,
``Map``, ``Set``, ``Iterable``), which nothing can call. Everything else
the entry might reach (``Object``, ``dynamic``, an untyped parameter, a
function-typed field) refuses, and so does a file spelling the name that does
not parse. Residue, by design and as for Kotlin and Java: a LIBRARY member of
the accessor's name taking an open type, called on a library receiver, and a
typedef declared outside the checkout.

**What an accepting body may do.** It takes exactly one parameter ``p`` and is
``=> e`` or ``{ return e; }``. ``e`` is judged for ONE entry, and must come
out as the flag's value:

- ``m[p]`` (optionally ``?? true``/``?? false``) where ``m`` is a field of the
  same class declared ``Map<Owner, bool>``: the value of a map keyed by the
  entry. Accepted only for an entry that holds no key string and is NAMED
  like the key (such an entry is trusted to be the flag: its name is the key).
- ``<boolVariation or an accessor>(p.<key>, ...)``: the key read off the entry
  through a proven key spelling, for an entry that holds the key.
- ``a && b`` / ``a || b`` where all but one side is the constant the operator
  ignores, and parentheses.
- ``switch (p) { Owner.Y => ..., _ => e }`` with no guards: every arm naming
  ANOTHER entry is skipped and the first ``_`` arm is judged. An arm naming
  THIS entry refuses it: the accessor treats it specially.
- ``m(p)``, ``this.m(p)`` and ``f.m(p)`` forwards, where ``m`` is declared by
  the class itself, or by the repository class ``f`` is declared with. Every
  override in a repository subtype is judged too, and all must agree. A
  forward that answers a constant is dropped by the fold, so reading ``f``
  must then do nothing else (:meth:`_Scope.reads_quietly`).

Any other use of ``p``, any other expression, and any mention of the entry's
own name inside a judged body refuse. Depth is capped, and a cycle refuses.

**The names are closed.** Every declaration in the checkout of the accessor's
name and of each forwarded method's name must be one the proof judged, or a
member or top-level declaration the entry cannot be handed to by the rules
above. Anything else member-shaped (a record type's field, wherever a type
spells it, an extension type's representation, a named constructor, another
class's method that could take the entry) may be what ``recv.name(...)``
reaches, and refuses. A local variable, local function or parameter of the
name is reached only by a bare identifier, so it counts only inside the
declaration holding a bare call the proof followed. A field or getter of a
type with no ``call`` (``bool``, ``int``, ``double``, ``num``, ``String``,
``Future``/``Stream``/``List``/``Map``/``Set``/``Iterable`` of anything) is
set aside. A subtype is a type
named directly in a supertype clause, ``mixin M on X``, ``class Y = X with
M;`` or through ``typedef A = X;``, and the mixins each subtype applies are
judged as overrides. The enum and every forwarded class must be the only type
of their name in the checkout, and ``Map`` and ``bool`` must not be declared
there, so the names the proof read mean what it took them to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import dart_namespace, source_index

#: What a judged expression comes out as, for the one entry it is judged for.
LOOKUP, TRUE, FALSE = "lookup", "true", "false"
#: A declaration with no body: its overrides decide.
_ABSTRACT = "abstract"
_DEPTH = 6

_COMMENTS = frozenset({"comment", "documentation_comment"})
#: Types that can never be called, so a field or getter of one is not a callee.
_UNCALLABLE = frozenset({"bool", "int", "double", "num", "String"})
#: Generic dart:core and dart:async types with no ``call``: a field or getter
#: of one cannot be called, whatever its type arguments.
_UNCALLABLE_GENERIC = frozenset({"Future", "Stream", "List", "Map", "Set", "Iterable"})
#: Names that can take any enum entry.
_OPEN_TYPES = frozenset({"Object", "Enum", "dynamic", "FutureOr"})
_SIGNATURES = frozenset({"function_signature", "getter_signature", "setter_signature"})
_TYPE_HOLDERS = frozenset({
    "class_definition", "mixin_declaration", "enum_declaration",
    "extension_declaration", "extension_type_declaration",
})
_BODIES = frozenset({"class_body", "extension_body", "enum_body", "mixin_body"})


@dataclass(frozen=True)
class Entry:
    """The entry a read hands over, and what counts as reading its flag."""

    owner: str
    name: str
    #: Proven spellings of the key on the entry (``key``, ``flagKey()``).
    spellings: frozenset[str] = frozenset()
    #: Whether a ``Map<Owner, bool>`` lookup is a read: an entry named like
    #: the key and holding no key string.
    by_name: bool = False
    #: The flag is being removed as off, and the accessor then answers false:
    #: a check beside the lookup may go (:mod:`~flag_cleanup.dart_second_check`).
    off: bool = False


@dataclass
class _Decl:
    path: str
    signature: Node
    #: The class, mixin, extension or enum declaring it; None at top level.
    holder: Node | None
    body: Node | None
    external: bool = False

    @property
    def key(self) -> tuple[str, int]:
        return self.path, self.signature.start_byte


@dataclass
class _Context:
    repo_dir: str
    accessors: frozenset[str]
    memo: dict = field(default_factory=dict)
    #: For the accessor's name and every forwarded method's name, the ids of
    #: the declarations' name nodes the proof judged (see :func:`_closed`).
    judged: dict[str, set[int]] = field(default_factory=dict)
    #: Every type name the proof relied on, with the id of the one declaration
    #: it judged (None: a name nothing in the checkout may declare).
    types: dict[str, int | None] = field(default_factory=dict)
    #: For each name the proof reached by a BARE call (``m(p)``), the
    #: ``(path, byte)`` of each such call: a local or parameter of that name
    #: whose scope holds one may be what it calls.
    bare: dict[str, list[tuple[str, int]]] = field(default_factory=dict)

    def judge(self, name: str, node: Node | None) -> None:
        self.judged.setdefault(name, set())
        if node is not None:
            self.judged[name].add(node.id)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _named(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type not in _COMMENTS]


def _name_of(holder: Node) -> str | None:
    name = holder.child_by_field_name("name") or next(
        (c for c in holder.named_children if c.type in ("identifier", "type_identifier")), None
    )
    return None if name is None else _text(name)


def _off(entry: Entry, accessor: str) -> Entry:
    """``entry``, marked when the run removes the flag as off and ``accessor``
    then answers false (a negated one answers true)."""
    from flag_cleanup import cross_file_keys

    off = cross_file_keys.REMOVED_AS.get() is False and accessor not in cross_file_keys.NEGATED_READS.get()
    return replace(entry, off=off)


def proves(repo_dir: str, accessor: str, entry: Entry, accessors: frozenset[str]) -> bool:
    """Whether every repository declaration of ``accessor`` the entry can be
    passed to reads its flag, and at least one with a body does."""
    memo = source_index.transform_memo("dart_entry_accessors")
    entry = _off(entry, accessor)
    key = (repo_dir, accessor, entry, accessors)
    if memo is not None and key in memo:
        return memo[key]
    ctx = _Context(repo_dir, accessors, memo if memo is not None else {})
    answer = (
        _owner(ctx, entry.owner) is not None
        and _by_name(ctx, accessor, entry, ()) == LOOKUP
        and _closed(ctx, entry)
    )
    if memo is not None:
        memo[key] = answer
    return answer


# -- the repository's declarations ------------------------------------------


def _files_spelling(ctx: _Context, word: str) -> list[tuple[str, Node, list[int]]] | None:
    """``(path, program, offsets)`` for every listed Dart file spelling
    ``word`` as an identifier, with the byte offset of each spelling; None
    when one cannot be read or does not parse."""
    key = ("files", word)
    if key in ctx.memo:
        return ctx.memo[key]
    pattern = re.compile(rb"(?<![\w$])" + re.escape(word.encode()) + rb"(?![\w$])")
    texts = _texts(ctx)
    found: list[tuple[str, Node, list[int]]] | None = None if texts is None else []
    for path, data in texts or ():
        if word.encode() not in data:
            continue
        offsets = [m.start() for m in pattern.finditer(data)]
        if not offsets:
            continue
        program = _parse(ctx, path, data)
        if program.has_error:
            found = None
            break
        found.append((path, program, offsets))
    ctx.memo[key] = found
    return found


def _texts(ctx: _Context) -> list[tuple[str, bytes]] | None:
    """Every listed Dart file's bytes, ignored ones included (generated code
    runs), read once; None when one cannot be read."""
    if "texts" not in ctx.memo:
        texts: list[tuple[str, bytes]] | None = []
        for listed in source_index.files(ctx.repo_dir, {".dart"}, with_ignored=True):
            try:
                texts.append((str(listed.path), listed.path.read_bytes()))
            except OSError:
                texts = None
                break
        ctx.memo["texts"] = texts
    return ctx.memo["texts"]


def _spellings(ctx: _Context, word: str) -> list[tuple[str, Node]] | None:
    """``(path, node)`` for each identifier spelling ``word``, found from the
    text rather than by walking every tree."""
    files = _files_spelling(ctx, word)
    if files is None:
        return None
    found: list[tuple[str, Node]] = []
    length = len(word.encode())
    for path, program, offsets in files:
        for offset in offsets:
            node = program.descendant_for_byte_range(offset, offset + length)
            if node is not None and node.type in ("identifier", "type_identifier") and _text(node) == word:
                found.append((path, node))
    return found


def _is_typedef(ctx: _Context, name: str) -> bool:
    """Whether any listed Dart file may declare a typedef of ``name``: a text
    match, so a file that does not parse still counts."""
    key = ("typedef", name)
    if key not in ctx.memo:
        pattern = re.compile(rb"\btypedef\b[^;=]*(?<![\w$])" + re.escape(name.encode()) + rb"(?![\w$])")
        texts = _texts(ctx)
        answer = texts is None or any(
            b"typedef" in data and pattern.search(data) is not None for _path, data in texts
        )
        ctx.memo[key] = answer
    return ctx.memo[key]


def _parse(ctx: _Context, path: str, data: bytes) -> Node:
    key = ("parse", path)
    if key not in ctx.memo:
        ctx.memo[key] = dart_namespace.parse(data)
    return ctx.memo[key]


def _holder_of(node: Node) -> tuple[bool, Node | None]:
    """``(reachable, holder)``: whether a declaration at ``node`` is a member
    or a top-level one (not local to a function), and the type declaring it."""
    current = node.parent
    while current is not None:
        if current.type in _BODIES:
            holder = current.parent
            return holder is not None and holder.type in _TYPE_HOLDERS, holder
        if current.type == "program":
            return True, None
        if current.type in ("function_body", "block", "function_expression"):
            return False, None
        current = current.parent
    return False, None


def _body_after(signature: Node) -> tuple[Node | None, bool]:
    """The ``function_body`` of a signature, and whether it is ``external``."""
    container = signature.parent
    if container is None:
        return None, False
    external = any(c.type == "external" for c in container.children)
    if container.type in ("method_signature", "program"):
        anchor = container if container.type == "method_signature" else signature
        following = anchor.next_named_sibling
        while following is not None and following.type in _COMMENTS:
            following = following.next_named_sibling
        if following is not None and following.type == "function_body":
            return following, external
    return None, external


def _declarations(ctx: _Context, name: str) -> list[tuple[str, _Decl | Node]] | None:
    """Every member or top-level declaration named ``name``: ``("function",
    decl)`` for a method or function, ``("value", declaration)`` for a field,
    variable or getter. None when a file spelling it cannot be judged."""
    key = ("decls", name)
    if key in ctx.memo:
        return ctx.memo[key]
    spelled = _spellings(ctx, name)
    found: list[tuple[str, _Decl | Node]] | None = None if spelled is None else []
    for path, node in spelled or ():
        parent = node.parent
        if parent is None:
            continue
        if parent.type in _SIGNATURES and _same(_signature_name(parent), node):
            reachable, holder = _holder_of(parent)
            if not reachable:
                continue
            if parent.type == "setter_signature":
                found.append(("setter", node))
                continue
            if parent.type == "getter_signature":
                found.append(("value", parent))
                continue
            body, external = _body_after(parent)
            found.append(("function", _Decl(path, parent, holder, body, external)))
        elif parent.type in ("initialized_identifier", "static_final_declaration", "identifier_list"):
            if _declares(node):
                reachable, _holder = _holder_of(parent)
                if reachable:
                    found.append(("value", parent))
    ctx.memo[key] = found
    return found


def _signature_name(signature: Node) -> Node | None:
    idents = [c for c in signature.named_children if c.type == "identifier"]
    return idents[0] if idents else None


def _same(a: Node | None, b: Node) -> bool:
    return a is not None and a.id == b.id


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


# -- can the entry be passed? ------------------------------------------------


def _positional(signature: Node) -> list[Node] | None:
    """The positional parameters of a signature, required then optional; None
    for a signature with no parameter list."""
    listing = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
    if listing is None:
        return None
    found: list[Node] = []
    for child in listing.named_children:
        if child.type == "formal_parameter":
            found.append(child)
        elif child.type == "optional_formal_parameters" and child.children and child.children[0].type == "[":
            found.extend(c for c in child.named_children if c.type == "formal_parameter")
    return found


def _all_parameters(signature: Node) -> list[Node]:
    listing = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
    if listing is None:
        return []
    return [n for n in _walk(listing) if n.type == "formal_parameter"]


def _type_parameters(decl: _Decl) -> dict[str, Node | None]:
    """Each type parameter in scope at ``decl`` (its own, then its holder's), with its bound."""
    found: dict[str, Node | None] = {}
    for owner in (decl.holder, decl.signature):
        if owner is None:
            continue
        for listing in (c for c in owner.named_children if c.type == "type_parameters"):
            for parameter in (c for c in listing.named_children if c.type == "type_parameter"):
                name = next((c for c in parameter.named_children if c.type == "type_identifier"), None)
                bound = next((c for c in parameter.named_children if c.type == "type_bound"), None)
                bound_type = None if bound is None else next(
                    (c for c in bound.named_children if c.type == "type_identifier"), None
                )
                if name is not None:
                    found[_text(name)] = bound_type if bound is not None else None
                    if bound is not None and bound_type is None:
                        found[_text(name)] = bound  # a bound that is not one plain name
    return found


def _takes(ctx: _Context, decl: _Decl, entry: Entry) -> str:
    """``yes`` when the first positional parameter is declared with the
    entry's enum, ``no`` when the entry cannot be passed to it, ``open``
    when it may."""
    positional = _positional(decl.signature)
    if positional is None:
        return "open"
    if not positional:
        return "no"
    parameter = positional[0]
    kinds = [c for c in parameter.named_children if c.type not in _COMMENTS]
    if any(c.type in ("constructor_param", "super_formal_parameter") for c in kinds):
        return "open"
    types = [c for c in kinds[:-1] if c.type not in ("final_builtin", "const_builtin")]
    if not types:
        return "open"  # untyped: `dynamic`
    if any(c.type == "formal_parameter_list" for c in kinds):
        return "no"  # `bool f(int x)`: a function, which no entry is
    head = types[0]
    if head.type != "type_identifier":
        return "no" if head.type in ("function_type", "record_type", "void_type") else "open"
    if len(types) > 1 and types[1].type == "type_identifier":
        # `p.Type`: the type is its last segment, read through prefix `p`.
        name = _text(types[1])
        if name == entry.owner:
            if any(c.type == "type_arguments" for c in types):
                return "open"
            return "yes" if _prefix_reaches_owner(ctx, decl.path, _text(head), entry.owner) else "open"
        return _named_type(ctx, name, {})
    name = _text(head)
    if name == entry.owner:
        return "open" if any(c.type == "type_arguments" for c in types) else "yes"
    return _named_type(ctx, name, _type_parameters(decl))


def _named_type(ctx: _Context, name: str, type_parameters: dict[str, Node | None]) -> str:
    if name in _OPEN_TYPES:
        return "open"
    if name in type_parameters:
        bound = type_parameters[name]
        if bound is None or bound.type != "type_identifier":
            return "open"
        if _text(bound) == name:
            return "open"
        return "open" if _named_type(ctx, _text(bound), {}) != "no" else "no"
    if _is_typedef(ctx, name):
        return "open"
    return "no"


# -- judging a body ------------------------------------------------------------


def _by_name(ctx: _Context, name: str, entry: Entry, stack: tuple) -> str | None:
    """The verdict every repository declaration of ``name`` the entry can be
    passed to agrees on; None when one refuses or they disagree."""
    found = _declarations(ctx, name)
    if found is None:
        return None
    ctx.judge(name, None)
    verdicts: set[str] = set()
    for kind, decl in found:
        if kind == "setter":
            ctx.judge(name, decl)  # `recv.name(x)` never calls a setter
            continue
        if kind == "value":
            if not _uncallable_value(ctx, decl):
                return None
            ctx.judge(name, _value_name(decl, name))
            continue
        ctx.judge(name, _signature_name(decl.signature))
        taken = _takes(ctx, decl, entry)
        if taken == "no":
            continue
        if taken == "open":
            return None
        verdict = _judge(ctx, decl, entry, stack)
        if verdict is None:
            return None
        verdicts.add(verdict)
    concrete = verdicts - {_ABSTRACT}
    return concrete.pop() if len(concrete) == 1 else None


def _judge(ctx: _Context, decl: _Decl, entry: Entry, stack: tuple) -> str | None:
    if decl.key in stack or len(stack) >= _DEPTH or decl.external:
        return None
    parameters = _all_parameters(decl.signature)
    if len(parameters) != 1 or decl.signature.type != "function_signature":
        return None
    if any(c.type == "type_parameters" for c in decl.signature.named_children):
        return None
    name_node = next((c for c in reversed(parameters[0].named_children) if c.type == "identifier"), None)
    if name_node is None:
        return None
    if decl.body is None:
        return _ABSTRACT
    body = decl.body
    if not body.children or body.children[0].type not in ("=>", "block"):
        return None  # `async`, `sync*`
    if any(n.type == "identifier" and _text(n) == entry.name for n in _walk(body)):
        return None  # the accessor names this entry: it treats it specially
    expression = _named(body)
    if len(expression) == 1 and expression[0].type == "block":
        statements = _named(expression[0])
        if len(statements) != 1 or statements[0].type != "return_statement":
            return None
        expression = _named(statements[0])
    scope = _Scope(ctx, decl, _text(name_node), entry, stack + (decl.key,))
    if entry.off and not stack:
        from flag_cleanup import dart_second_check

        rest = dart_second_check.rest_of(ctx, decl, scope.parameter, entry, expression)
        if rest is not None and scope.evaluate(rest) == LOOKUP:
            return LOOKUP
    return scope.evaluate(expression)


#: What a field's declaration holds when reading the field does nothing else:
#: no ``late``, ``external`` or ``abstract``.
_PLAIN_FIELD = frozenset({"final_builtin", "covariant", "type_identifier", "initialized_identifier_list", *_COMMENTS})


@dataclass
class _Scope:
    ctx: _Context
    decl: _Decl
    parameter: str
    entry: Entry
    stack: tuple

    def is_parameter(self, nodes: list[Node]) -> bool:
        return len(nodes) == 1 and nodes[0].type == "identifier" and _text(nodes[0]) == self.parameter

    def mentions_parameter(self, nodes: list[Node]) -> bool:
        return any(
            n.type == "identifier" and _text(n) == self.parameter for node in nodes for n in _walk(node)
        )

    def evaluate(self, nodes: list[Node]) -> str | None:
        nodes = [n for n in nodes if n.type not in _COMMENTS]
        if not nodes:
            return None
        if len(nodes) == 1:
            node = nodes[0]
            if node.type == "true":
                return TRUE
            if node.type == "false":
                return FALSE
            if node.type == "parenthesized_expression":
                return self.evaluate(_named(node))
            if node.type in ("logical_and_expression", "logical_or_expression"):
                return self.logical(node)
            if node.type == "if_null_expression":
                return self.if_null(node)
            if node.type == "switch_expression":
                return self.switch(node)
            return None
        return self.postfix(nodes[0], nodes[1:])

    def logical(self, node: Node) -> str | None:
        operator = "logical_and_operator" if node.type == "logical_and_expression" else "logical_or_operator"
        neutral, absorbing = (TRUE, FALSE) if node.type == "logical_and_expression" else (FALSE, TRUE)
        operands: list[list[Node]] = [[]]
        for child in node.children:
            if child.type == operator:
                operands.append([])
            elif child.is_named and child.type not in _COMMENTS:
                operands[-1].append(child)
        verdicts = [self.evaluate(o) for o in operands]
        if None in verdicts:
            return None
        if absorbing in verdicts:
            return absorbing
        rest = [v for v in verdicts if v != neutral]
        if not rest:
            return neutral
        return rest[0] if len(rest) == 1 else None

    def if_null(self, node: Node) -> str | None:
        left: list[Node] = []
        right: list[Node] = []
        side = left
        for child in node.children:
            if child.type == "??":
                side = right
            elif child.is_named and child.type not in _COMMENTS:
                side.append(child)
        if len(right) != 1 or right[0].type not in ("true", "false"):
            return None
        if not left or not self.is_map_lookup(left[0], left[1:]):
            return None
        return LOOKUP

    def switch(self, node: Node) -> str | None:
        subject = next((c for c in node.named_children if c.type == "parenthesized_expression"), None)
        if subject is None or not self.is_parameter(_named(subject)):
            return None
        for case in (c for c in node.named_children if c.type == "switch_expression_case"):
            if any(c.type == "when" for c in case.children):
                return None
            arrow = next((i for i, c in enumerate(case.children) if c.type == "=>"), None)
            if arrow is None:
                return None
            patterns = [c for c in case.children[:arrow] if c.is_named and c.type not in _COMMENTS]
            body = [c for c in case.children[arrow + 1:] if c.is_named and c.type not in _COMMENTS]
            wildcard = False
            for pattern in patterns:
                if pattern.type == "logical_or_operator":
                    continue
                if pattern.type != "constant_pattern":
                    return None
                inner = _named(pattern)
                if len(inner) == 1 and inner[0].type == "identifier" and _text(inner[0]) == "_":
                    wildcard = True
                    continue
                if len(inner) != 1 or inner[0].type != "qualified":
                    return None
                parts = _named(inner[0])
                if len(parts) != 2 or _text(parts[0]) != self.entry.owner or parts[1].type != "identifier":
                    return None
                if _text(parts[1]) not in _other_entries(self.ctx, self.entry):
                    return None  # this very entry, or a name that may be it
            if wildcard:
                if len(patterns) != 1:
                    return None
                return self.evaluate(body)
        return None

    # -- postfix chains: calls, member reads, index ---------------------------

    def postfix(self, head: Node, selectors: list[Node]) -> str | None:
        if any(s.type != "selector" for s in selectors):
            return None
        last = _named(selectors[-1])
        if len(last) == 1 and last[0].type == "argument_part":
            return self.call(head, selectors)
        if len(selectors) == 1 and self.is_map_lookup(head, selectors):
            return LOOKUP
        return None

    def is_map_lookup(self, head: Node, selectors: list[Node]) -> bool:
        """``m[p]`` with ``m`` a field of this class declared ``Map<Owner, bool>``."""
        if not self.entry.by_name or len(selectors) != 1 or head.type != "identifier":
            return False
        inner = _named(selectors[0])
        if len(inner) != 1 or inner[0].type != "unconditional_assignable_selector":
            return False
        index = _named(inner[0])
        if len(index) != 1 or index[0].type != "index_selector" or not self.is_parameter(_named(index[0])):
            return False
        declared = self.field_type(_text(head))
        if declared is None:
            return False
        name, arguments, nullable = declared
        if name != "Map" or nullable or arguments is None:
            return False
        types = _named(arguments)
        return (
            len(types) == 2
            and types[0].type == "type_identifier"
            and _text(types[0]) == self.entry.owner
            and types[1].type == "type_identifier"
            and _text(types[1]) == "bool"
            and _no_type(self.ctx, "Map")
            and _no_type(self.ctx, "bool")
        )

    def field_type(self, name: str) -> tuple[str, Node | None, bool] | None:
        """``(type, type arguments, nullable)`` of an instance field the
        declaring class itself declares, typed with one plain name."""
        holder = self.decl.holder
        if holder is None or holder.type not in ("class_definition", "mixin_declaration", "enum_declaration"):
            return None
        body = next((c for c in holder.named_children if c.type in _BODIES), None)
        if body is None:
            return None
        for declaration in (c for c in body.named_children if c.type == "declaration"):
            if any(c.type == "static" for c in declaration.children):
                continue
            listing = next(
                (c for c in declaration.named_children if c.type in ("initialized_identifier_list", "identifier_list")),
                None,
            )
            if listing is None:
                continue
            names = [
                _text(i)
                for item in listing.named_children
                for i in ([item] if item.type == "identifier" else item.named_children[:1])
                if i.type == "identifier"
            ]
            if name not in names:
                continue
            types = [c for c in declaration.named_children if c.type in ("type_identifier", "type_arguments", "nullable_type", "function_type", "record_type")]
            if not types or types[0].type != "type_identifier" or any(t.type in ("function_type", "record_type") for t in types):
                return None
            arguments = next((t for t in types if t.type == "type_arguments"), None)
            return _text(types[0]), arguments, any(t.type == "nullable_type" for t in types)
        return None

    def call(self, head: Node, selectors: list[Node]) -> str | None:
        arguments_part = _named(selectors[-1])[0]
        arguments = next((c for c in arguments_part.named_children if c.type == "arguments"), None)
        if arguments is None or any(c.type == "type_arguments" for c in arguments_part.named_children):
            return None
        listed = _named(arguments)
        middle = selectors[:-1]
        if not middle:
            receiver, callee = None, head
        else:
            member = _named(middle[-1])
            if len(member) != 1 or member[0].type != "unconditional_assignable_selector":
                return None
            callee = next((c for c in member[0].named_children if c.type == "identifier"), None)
            if callee is None or any(c.type != "identifier" for c in _named(member[0])):
                return None
            receiver = [head, *middle[:-1]]
        if callee.type != "identifier":
            return None
        name = _text(callee)
        if self.is_key_read(name, listed, receiver):
            return LOOKUP
        if len(listed) != 1 or listed[0].type != "argument" or not self.is_parameter(_named(listed[0])):
            return None
        if receiver is None or (len(receiver) == 1 and receiver[0].type == "this"):
            if receiver is None:
                self.ctx.bare.setdefault(name, []).append((self.decl.path, head.start_byte))
            return self.own_call(name)
        if len(receiver) == 1 and receiver[0].type == "identifier":
            declared = self.field_type(_text(receiver[0]))
            if declared is None or declared[1] is not None or declared[2]:
                return None
            verdict = _dispatch(self.ctx, declared[0], name, self.entry, self.stack, self.decl.path)
            if verdict in (TRUE, FALSE) and not self.reads_quietly(_text(receiver[0])):
                return None
            return verdict
        return None

    def reads_quietly(self, name: str) -> bool:
        """Whether reading the field ``name`` only reads it. A fold drops a call
        that answers a constant, and with it the read of its receiver: a
        ``late`` field runs its initializer or throws there, and a getter
        overriding the field in a subtype runs its body. (The receiver of the
        LOOKUP is not asked: that read is the flag's own.)"""
        holder = self.decl.holder
        declared = [
            c for c in next(c for c in holder.named_children if c.type in _BODIES).named_children
            if c.type == "declaration" and any(
                _text(_named(item)[0]) == name
                for listing in c.children if listing.type == "initialized_identifier_list"
                for item in _named(listing)
            )
        ]
        if len(declared) != 1 or any(c.type not in _PLAIN_FIELD for c in declared[0].children):
            return False
        class_name = _name_of(holder)
        subtypes = None if class_name is None else _subtypes(self.ctx, class_name)
        for subtype in subtypes or ():
            applied = _mixins_of(self.ctx, subtype)
            if applied is None or any(_members(self.ctx, held, name) != [] for held in (subtype, *applied)):
                return False
        return subtypes is not None

    def is_key_read(self, name: str, listed: list[Node], receiver: list[Node] | None) -> bool:
        """``<boolVariation or an accessor>(p.<key>, ...)``: the entry's key, read."""
        if not self.entry.spellings or (name != "boolVariation" and name not in self.ctx.accessors):
            return False
        if not listed or listed[0].type != "argument":
            return False
        if receiver is not None and self.mentions_parameter(receiver):
            return False
        if any(self.mentions_parameter([a]) for a in listed[1:]):
            return False
        key = _named(listed[0])
        if not key or key[0].type != "identifier" or _text(key[0]) != self.parameter:
            return False
        rest = key[1:]
        if not rest or rest[0].type != "selector":
            return False
        member = _named(rest[0])
        if len(member) != 1 or member[0].type != "unconditional_assignable_selector":
            return False
        ident = _named(member[0])
        if len(ident) != 1 or ident[0].type != "identifier":
            return False
        spelled = _text(ident[0])
        if len(rest) == 2:
            part = _named(rest[1])
            if len(part) != 1 or part[0].type != "argument_part":
                return False
            inner = _named(part[0])
            if len(inner) != 1 or inner[0].type != "arguments" or _named(inner[0]):
                return False  # `p.key<T>()`, `p.key(x)`
            spelled += "()"
        elif len(rest) != 1:
            return False
        return spelled in self.entry.spellings

    def own_call(self, name: str) -> str | None:
        """``m(p)`` or ``this.m(p)``: a member of the declaring class, or a
        top-level function of the same file."""
        holder = self.decl.holder
        if holder is None:
            found = _declarations(self.ctx, name)
            if found is None:
                return None
            same = [d for kind, d in found if kind == "function" and d.holder is None and d.path == self.decl.path]
            if len(same) != 1:
                return None
            self.ctx.judge(name, _signature_name(same[0].signature))
            return _judge(self.ctx, same[0], self.entry, self.stack)
        if holder.type not in ("class_definition", "mixin_declaration", "enum_declaration"):
            return None
        class_name = _name_of(holder)
        if class_name is None:
            return None
        return _dispatch(self.ctx, class_name, name, self.entry, self.stack)


def _other_entries(ctx: _Context, entry: Entry) -> set[str]:
    """The names in the checkout's one enum ``entry.owner`` that are another
    entry for certain: its other constants, and each ``static const`` in its
    body set to one of these names alone (``lo = other``, ``lo = F.other``)."""
    declared = _type_declarations(ctx, entry.owner)
    if declared is None or len(declared) != 1 or declared[0].parent.type != "enum_declaration":
        return set()
    body = declared[0].parent.child_by_field_name("body")
    others: set[str] = set()
    aliases: dict[str, str] = {}
    for member in () if body is None else body.named_children:
        if member.type == "enum_constant" and (name := member.child_by_field_name("name")) is not None:
            others.add(_text(name))
        elif member.type == "declaration" and any(c.type == "const_builtin" for c in member.children):
            for held in (n for n in _walk(member) if n.type == "static_final_declaration"):
                name, *value = _named(held)
                spelled = "".join(_text(n) for n in value).removeprefix(f"{entry.owner}.")
                aliases[_text(name)] = spelled
    others.discard(entry.name)
    while more := {n for n, target in aliases.items() if target in others and n not in others}:
        others |= more
    return others


def _dispatch(
    ctx: _Context, class_name: str, method: str, entry: Entry, stack: tuple, seen_from: str | None = None
) -> str | None:
    """What ``x.method(p)`` comes out as for a receiver declared ``class_name``:
    the class's own declaration and every override in a repository subtype,
    which must agree. ``seen_from`` is the file naming the type: the class
    must be declared there or in a file it imports directly, so a library's
    class of the same name is never mistaken for it."""
    classes = _types(ctx, class_name)
    if classes is None or len(classes) != 1:
        return None
    if not _only_type(ctx, class_name, _name_node(classes[0][1])):
        return None
    if seen_from is not None and not _imports_directly(ctx, seen_from, classes[0][0]):
        return None
    declared = _members(ctx, classes[0], method)
    if declared is None or len(declared) != 1:
        return None  # inherited, or not a plain method
    subtypes = _subtypes(ctx, class_name)
    if subtypes is None:
        return None
    holders = [classes[0], *subtypes]
    for subtype in subtypes:
        # A mixin a subtype applies overrides what the subtype inherits.
        applied = _mixins_of(ctx, subtype)
        if applied is None:
            return None
        holders.extend(m for m in applied if all(m[1].id != h[1].id for h in holders))
    ctx.judge(method, None)
    verdicts: set[str] = set()
    for holder in holders:
        members = _members(ctx, holder, method)
        if members is None:
            return None
        for decl in members:
            ctx.judge(method, _signature_name(decl.signature))
            verdict = _judge(ctx, decl, entry, stack)
            if verdict is None:
                return None
            verdicts.add(verdict)
    concrete = verdicts - {_ABSTRACT}
    return concrete.pop() if len(concrete) == 1 else None


def _imports_directly(ctx: _Context, importer: str, target: str) -> bool:
    """Whether ``importer`` is ``target`` or imports it by a plain, unprefixed
    import with one URI (not deferred, not conditional), in a file that is
    not a part."""
    if importer == target:
        return True
    data = next((d for p, d in _texts(ctx) or () if p == importer), None)
    if data is None:
        return False
    program = _parse(ctx, importer, data)
    if program.has_error or any(c.type == "part_of_directive" for c in program.named_children):
        return False
    root = Path(source_index.checkout_root(ctx.repo_dir))
    for child in program.named_children:
        if child.type != "import_or_export":
            continue
        spec = next((n for n in _walk(child) if n.type == "import_specification"), None)
        if spec is None or any(c.type in ("as", "deferred") for c in spec.children):
            continue
        uris = [n for n in _walk(spec) if n.type == "uri"]
        if len(uris) != 1:
            continue
        uri = dart_namespace.uri_text(uris[0])
        located = None if uri is None else dart_namespace.locate(uri, Path(importer), root)
        if located is not None and located.resolve() == Path(target).resolve():
            return True
    return False


def _types(ctx: _Context, name: str) -> list[tuple[str, Node]] | None:
    spelled = _spellings(ctx, name)
    if spelled is None:
        return None
    return [
        (path, node.parent)
        for path, node in spelled
        if node.parent is not None
        and node.parent.type in ("class_definition", "mixin_declaration")
        and _name_of(node.parent) == name
    ]


def _members(ctx: _Context, located: tuple[str, Node], method: str) -> list[_Decl] | None:
    """The methods named ``method`` a type's body declares; None when it
    declares a field or getter of that name."""
    path, holder = located
    body = next((c for c in holder.named_children if c.type in _BODIES), None)
    if body is None:
        return []
    found: list[_Decl] = []
    for node in _walk(body):
        if node.type != "identifier" or _text(node) != method:
            continue
        parent = node.parent
        if parent is None:
            continue
        reachable, owner = _holder_of(parent)
        if not reachable or owner is None or owner.id != holder.id:
            continue
        if parent.type == "function_signature" and _same(_signature_name(parent), node):
            decl_body, external = _body_after(parent)
            found.append(_Decl(path, parent, holder, decl_body, external))
        elif parent.type in ("getter_signature", "initialized_identifier", "identifier_list", "static_final_declaration"):
            return None
    return found


def _subtypes(ctx: _Context, name: str) -> list[tuple[str, Node]] | None:
    """Every repository class or mixin extending, implementing or mixing in
    ``name``, transitively."""
    seen: set[str] = {name}
    queue = [name]
    found: list[tuple[str, Node]] = []
    while queue:
        current = queue.pop()
        spelled = _spellings(ctx, current)
        if spelled is None:
            return None
        for path, node in spelled:
            if node.type != "type_identifier":
                continue
            if node.parent is not None and node.parent.type == "type_alias":
                alias = _alias_of(node.parent, current)
                if alias is None:
                    return None  # `typedef X<T> = ...`, an old-style typedef
                if alias and alias not in seen:
                    seen.add(alias)
                    queue.append(alias)
                continue
            # The name itself in a supertype clause (`extends Name`, `with Name`,
            # `implements Name`, `mixin M on Name`, `= Name with M`); inside
            # type arguments (`extends Base<Name>`) it names no supertype.
            clause = node.parent
            if clause is None or clause.type not in (
                "superclass", "interfaces", "mixins", "mixin_on", "mixin_application", "mixin_declaration",
            ):
                continue
            holder = clause
            while holder is not None and holder.type not in _TYPE_HOLDERS:
                holder = holder.parent
            if holder is None or holder.type == "extension_declaration":
                continue
            sub = _name_of(_named_holder(holder))
            if sub is None:
                return None
            if all(h.id != holder.id for _p, h in found):
                found.append((path, holder))
            if sub not in seen:
                seen.add(sub)
                queue.append(sub)
    return found


def _named_holder(holder: Node) -> Node:
    """The node carrying a type's name: a mixin application class
    (``class X = A with M;``) keeps it one level down."""
    inner = next((c for c in holder.named_children if c.type == "mixin_application_class"), None)
    return inner if inner is not None else holder


def _alias_of(alias: Node, target: str) -> str | None:
    """For ``typedef Alias = Target;`` the alias's name; ``""`` when the
    typedef mentions ``target`` but aliases something else (a function type,
    say), and ``None`` when it may alias it in a way not followed."""
    named = _named(alias)
    if not any(c.type == "=" for c in alias.children):
        return None  # old-style `typedef R Name(...)`
    if len(named) != 2 or named[0].type != "type_identifier" or named[1].type != "type_identifier":
        if any(n.type == "type_identifier" and _text(n) == target for n in named[1:2]):
            return None  # `typedef X<T> = Target`, `typedef X = Target<int>`
        return ""
    return _text(named[0]) if _text(named[1]) == target else ""


def _mixins_of(ctx: _Context, located: tuple[str, Node]) -> list[tuple[str, Node]] | None:
    """The repository mixins a type applies with ``with``; None when one is not
    the repository's single declaration of its name."""
    _path, holder = located
    found: list[tuple[str, Node]] = []
    for node in _walk(_named_holder(holder)):
        if node.type in _BODIES:
            continue
        if node.type != "mixins":
            continue
        for name in (c for c in node.named_children if c.type == "type_identifier"):
            declared = _types(ctx, _text(name))
            if declared is None or len(declared) != 1:
                return None
            found.append(declared[0])
    return found


def _name_node(holder: Node) -> Node | None:
    named = _named_holder(holder)
    node = named.child_by_field_name("name") or next(
        (c for c in named.named_children if c.type in ("identifier", "type_identifier")), None
    )
    return node


# -- closed names and types ------------------------------------------------------

#: Parents under which an identifier is a reference, never a declaration.
_REFERENCE_PARENTS = frozenset({
    "unconditional_assignable_selector", "conditional_assignable_selector", "cascade_selector",
    "argument", "named_argument", "arguments", "expression_statement", "return_statement",
    "function_expression_body", "function_body", "list_literal", "set_or_map_literal", "pair",
    "spread_element", "if_statement", "if_element", "for_element", "while_statement",
    "do_statement", "template_substitution", "yield_statement", "yield_each_statement",
    "annotation", "qualified", "combinator", "symbol_literal", "switch_expression_case",
    "dot_shorthand", "initializer_list_entry", "field_initializer", "assignable_expression",
    "cascade_section", "index_selector", "record_literal", "record_field", "assert_statement",
    "assertion", "redirection", "constructor_invocation", "constructor_param",
    "dotted_identifier_list", "switch_statement", "switch_statement_case", "case_builtin",
})
#: Patterns that bind the names they spell.
_BINDING_STATEMENTS = frozenset({"pattern_variable_declaration", "pattern_assignment"})


def _declares(node: Node) -> bool:
    """Whether the identifier ``node`` is the name a declaration declares,
    rather than a reference: decided from its parent, and a parent the list
    does not know counts as a declaration."""
    parent = node.parent
    if parent is None:
        return True
    kind = parent.type
    if node.type == "type_identifier":
        if kind in ("type_alias", "type_parameter"):
            first = next((c for c in parent.named_children if c.type in ("type_identifier", "identifier")), None)
            return _same(first, node) or kind == "type_alias" and not any(c.type == "=" for c in parent.children)
        return False
    if kind == "label":
        return parent.parent is None or parent.parent.type != "named_argument"
    if kind in ("initialized_identifier", "static_final_declaration", "initialized_variable_definition"):
        for child in parent.children:
            if child.type == "=":
                return False
            if child.type == "identifier":
                return _same(child, node)
        return True
    if kind == "for_loop_parts":
        return any(c.type == "in" and c.start_byte > node.start_byte for c in parent.children)
    if kind == "constant_pattern":
        current = parent.parent
        while current is not None and current.type.endswith("_pattern"):
            current = current.parent
        return current is None or current.type in _BINDING_STATEMENTS or current.type not in (
            "switch_expression_case", "switch_statement_case", "case_builtin", "if_statement",
            "if_element", "guard",
        )
    if kind in _REFERENCE_PARENTS:
        return False
    if kind.endswith("_expression") and kind != "function_expression":
        return False
    return True


def _closed(ctx: _Context, entry: Entry) -> bool:
    """Whether every declaration in the checkout of the accessor's name and of
    each forwarded method's name is one the proof judged, and every type name
    it relied on is declared only where it judged it. A declaration it did not
    judge (a record field, an extension type's representation, a named
    constructor, a local function, a parameter, a mixin's member) may be what
    a call reaches instead."""
    for name, judged in ctx.judged.items():
        spelled = _spellings(ctx, name)
        if spelled is None:
            return False
        for path, node in spelled:
            if node.id in judged or not _declares(node) or _uncallable_parameter(ctx, node):
                continue
            if _bare_only(node) and not _in_scope_of(ctx.bare.get(name, ()), path, node):
                continue  # a local or parameter: no `recv.name(...)` reaches it
            if not _unreachable_member(ctx, path, node, entry):
                return False
    return True


#: Where the declaration holding a local's or parameter's name sits.
_LOCAL_HOLDERS = frozenset({
    "initialized_variable_definition", "for_loop_parts", "catch_parameters", "variable_pattern",
})


def _bare_only(node: Node) -> bool:
    """Whether ``node`` names a local variable, a local function or a
    parameter: a declaration only a bare identifier reaches, never
    ``recv.name``. A record type's field spelled in a parameter's or local's
    TYPE is not one: it is a member of the record."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("formal_parameter", "super_formal_parameter"):
        names = [c for c in parent.named_children if c.type == "identifier"]
        return bool(names) and _same(names[-1], node)
    if parent.type == "function_signature" and _same(_signature_name(parent), node):
        return not _holder_of(parent)[0]
    if parent.type in ("initialized_identifier", "static_final_declaration", "identifier_list"):
        return not _holder_of(parent)[0]
    if parent.type in _LOCAL_HOLDERS:
        return True
    if parent.type == "constant_pattern":
        return True  # a binding of a pattern declaration (see `_declares`)
    return False


def _in_scope_of(sites, path: str, node: Node) -> bool:
    """Whether any bare call in ``sites`` may see the local or parameter
    ``node``: it lies inside the member or top-level declaration holding it
    (a superset of its real scope), its body included."""
    if not sites:
        return False
    top = node
    while top.parent is not None and top.parent.type not in _BODIES and top.parent.type != "program":
        top = top.parent
    start, end = top.start_byte, top.end_byte
    following = top.next_named_sibling
    while following is not None and following.type in _COMMENTS:
        following = following.next_named_sibling
    if following is not None and following.type == "function_body":
        end = following.end_byte
    return any(site_path == path and start <= byte < end for site_path, byte in sites)


def _uncallable_value(ctx: _Context, node: Node) -> bool:
    """Whether a field, variable or getter is declared with a type that has
    no ``call``: ``bool``, ``int``, ``double``, ``num``, ``String``, or
    ``Future``, ``Stream``, ``List``, ``Map``, ``Set`` or ``Iterable`` with
    any type arguments, nullable or not, and not declared again in the
    checkout. ``dynamic``, ``Object``, ``Function``, a function type, a type
    parameter and any other type may be called."""
    holder = node
    if node.type != "getter_signature":
        while holder is not None and holder.type not in ("declaration", "static_final_declaration_list", "program"):
            holder = holder.parent
        if holder is None or holder.type == "program":
            holder = node.parent
    types = [
        c for c in holder.named_children
        if c.type in ("type_identifier", "nullable_type", "type_arguments", "function_type", "record_type")
    ]
    if not types or types[0].type != "type_identifier":
        return False
    rest = types[1:]
    if any(t.type not in ("type_arguments", "nullable_type") for t in rest):
        return False  # a prefixed name, a function or record type
    name = _text(types[0])
    if name in _UNCALLABLE:
        ok = not any(t.type == "type_arguments" for t in rest)
    else:
        ok = name in _UNCALLABLE_GENERIC
    return ok and _no_type(ctx, name)


def _unreachable_member(ctx: _Context, path: str, node: Node, entry: Entry) -> bool:
    """Whether a member or top-level declaration named like a forwarded
    method is one the entry cannot be handed to, by the same rules the
    accessor's own declarations are set aside by: a method or function whose
    first positional parameter cannot take it, a setter, or a field,
    variable or getter of a plain uncallable type."""
    parent = node.parent
    reachable, holder = _holder_of(parent)
    if not reachable:
        return False  # a local function or variable
    if parent.type == "setter_signature" and _same(_signature_name(parent), node):
        return True
    if parent.type == "getter_signature" and _same(_signature_name(parent), node):
        return _uncallable_value(ctx, parent)
    if parent.type == "function_signature" and _same(_signature_name(parent), node):
        body, external = _body_after(parent)
        return _takes(ctx, _Decl(path, parent, holder, body, external), entry) == "no"
    if parent.type in ("initialized_identifier", "static_final_declaration", "identifier_list"):
        return _uncallable_value(ctx, parent)
    return False


def _uncallable_parameter(ctx: _Context, node: Node) -> bool:
    """A parameter declared with a plain ``bool``, ``int``, ``double``,
    ``num`` or ``String`` (``{bool isEnabled = false}``): nothing calls it."""
    parent = node.parent
    if parent is None or parent.type != "formal_parameter":
        return False
    kinds = [c for c in _named(parent) if c.type not in ("final_builtin", "const_builtin", "covariant")]
    if len(kinds) not in (2, 3) or not _same(kinds[-1], node) or kinds[0].type != "type_identifier":
        return False
    if len(kinds) == 3 and kinds[1].type != "nullable_type":
        return False
    name = _text(kinds[0])
    return name in _UNCALLABLE and _no_type(ctx, name)


def _type_declarations(ctx: _Context, name: str) -> list[Node] | None:
    """Every name node in the checkout declaring a type (class, mixin, enum,
    extension type, typedef, type parameter) called ``name``. A file that
    does not parse is read as text: any keyword declaring the name, or the
    name inside ``<...>`` where a type parameter may stand, refuses (None)."""
    key = ("types", name)
    if key in ctx.memo:
        return ctx.memo[key]
    texts = _texts(ctx)
    if texts is None:
        return None
    word = re.escape(name.encode())
    spelling = re.compile(rb"(?<![\w$])" + word + rb"(?![\w$])")
    declaring = re.compile(
        rb"(?:\b(?:class|mixin|enum|typedef|type)\s+" + word + rb"(?![\w$]))"
        rb"|(?:[<,]\s*" + word + rb"\s*(?:extends\b|[,>]))"
    )
    spelled: list[tuple[str, Node]] = []
    length = len(name.encode())
    for path, data in texts:
        if name.encode() not in data:
            continue
        offsets = [m.start() for m in spelling.finditer(data)]
        if not offsets:
            continue
        program = _parse(ctx, path, data)
        if program.has_error:
            if declaring.search(data):
                ctx.memo[key] = None
                return None
            continue
        for offset in offsets:
            node = program.descendant_for_byte_range(offset, offset + length)
            if node is not None and node.type in ("identifier", "type_identifier") and _text(node) == name:
                spelled.append((path, node))
    found: list[Node] = []
    for path, node in spelled:
        ctx.memo[("type-path", node.id)] = path
        parent = node.parent
        if parent is None:
            continue
        if parent.type in (
            "class_definition", "mixin_declaration", "enum_declaration",
            "extension_type_declaration", "mixin_application_class",
        ):
            if _same(_name_node(parent), node):
                found.append(node)
        elif parent.type in ("type_alias", "type_parameter") and _declares(node):
            found.append(node)
    ctx.memo[key] = found
    return found


def _path_of(ctx: _Context, node: Node) -> str | None:
    """The file :func:`_type_declarations` found ``node`` in."""
    return ctx.memo.get(("type-path", node.id))


def _only_type(ctx: _Context, name: str, judged: Node | None) -> bool:
    """Whether ``judged`` is the checkout's one declaration of a type named
    ``name``."""
    declared = _type_declarations(ctx, name)
    return declared is not None and judged is not None and [n.id for n in declared] == [judged.id]


def _no_type(ctx: _Context, name: str) -> bool:
    """Whether the checkout declares no type named ``name`` (``Map``,
    ``bool``): one would stand for the library's."""
    declared = _type_declarations(ctx, name)
    return declared is not None and not declared


def _owner(ctx: _Context, owner: str) -> str | None:
    """The file declaring the entry's enum, when it is the checkout's only
    type of that name."""
    declared = _type_declarations(ctx, owner)
    if declared is None or len(declared) != 1 or declared[0].parent.type != "enum_declaration":
        return None
    return _path_of(ctx, declared[0])


def _prefix_reaches_owner(ctx: _Context, path: str, prefix: str, owner: str) -> bool:
    """Whether ``prefix`` in ``path`` is an import prefix of the enum's own file."""
    target = _owner(ctx, owner)
    data = next((d for p, d in _texts(ctx) or () if p == path), None)
    if target is None or data is None:
        return False
    program = _parse(ctx, path, data)
    root = Path(source_index.checkout_root(ctx.repo_dir))
    for child in program.named_children:
        if child.type != "import_or_export":
            continue
        spec = next((n for n in _walk(child) if n.type == "import_specification"), None)
        if spec is None:
            continue
        named = [c for c in spec.named_children if c.type == "identifier"]
        if not any(c.type == "as" for c in spec.children) or not named or _text(named[-1]) != prefix:
            continue
        uris = [n for n in _walk(spec) if n.type == "uri"]
        if len(uris) != 1:
            continue
        uri = dart_namespace.uri_text(uris[0])
        located = None if uri is None else dart_namespace.locate(uri, Path(path), root)
        if located is not None and located.resolve() == Path(target).resolve():
            return True
    return False


def _value_name(node: Node, name: str) -> Node | None:
    """The name node of a field, variable or getter declaration."""
    if node.type == "getter_signature":
        return _signature_name(node)
    return next((c for c in node.named_children if c.type == "identifier" and _text(c) == name), None)


def entry_spec(owner: str, name: str, spellings: frozenset[str]) -> Entry:
    """The :class:`Entry` for a declaration: one with no key spelling is the
    name-keyed kind, read through a map keyed by the entry."""
    return Entry(owner, name, spellings, by_name=not spellings)



# -- generated riverpod family providers -----------------------------------------
#
# ``ref.watch(isFeatureEnabledProvider(Flags.x))``: the configured accessor is
# not a function but the provider riverpod's generator declares for one. The
# generated part is read ONLY to bind the provider to its function, by the
# exact shape the generator writes (``@ProviderFor(f)`` on
# ``final fProvider = F._();``); a stale part would break the customer's build
# first. The function's own source is what is proven: ``@riverpod bool f(Ref
# ref, Owner p)`` whose body, for the entry, comes out as a lookup of a
# ``Map<Owner, bool>`` that another generated provider holds.

#: The packages riverpod's ``Ref``, ``WidgetRef`` and ``ConsumerState`` come from.
RIVERPOD_PACKAGES = frozenset({"flutter_riverpod", "hooks_riverpod", "riverpod", "riverpod_annotation"})
#: The receiver types whose ``watch``/``read`` are riverpod's.
RIVERPOD_REFS = ("WidgetRef", "Ref")
#: A package's top-level directories whose files are tests: an override
#: there is a pin. Nothing under ``lib/`` is a test, whatever its name.
_TEST_DIRS = frozenset({"test", "integration_test", "test_driver"})


@dataclass(frozen=True)
class Binding:
    """A generated provider and what it was generated for."""

    #: The generated part declaring the provider.
    part: str
    #: The library the part belongs to, which declares ``target``.
    library: str
    #: The function or notifier class named by ``@ProviderFor``.
    target: str


def _context(repo_dir: str, accessors: frozenset[str] = frozenset()) -> _Context:
    memo = source_index.transform_memo("dart_entry_accessors")
    return _Context(repo_dir, accessors, memo if memo is not None else {})


def provider_binding(repo_dir: str, name: str) -> Binding | None:
    """The generated binding of provider ``name``, when the checkout declares
    it exactly once, as riverpod's generator writes it."""
    return _binding(_context(repo_dir), name)


def _binding(ctx: _Context, name: str) -> Binding | None:
    key = ("binding", name)
    if key in ctx.memo:
        return ctx.memo[key]
    ctx.memo[key] = answer = _find_binding(ctx, name)
    return answer


def _find_binding(ctx: _Context, name: str) -> Binding | None:
    found = _declarations(ctx, name)
    if found is None or len(found) != 1 or found[0][0] != "value":
        return None
    declaration = found[0][1]
    path = next((p for p, n in _spellings(ctx, name) or () if n.parent is not None and n.parent.id == declaration.id), None)
    listing = declaration.parent
    if (
        path is None
        or not path.endswith(".g.dart")
        or declaration.type != "static_final_declaration"
        or listing is None
        or listing.type != "static_final_declaration_list"
        or len(_named(listing)) != 1
        or listing.parent is None
        or listing.parent.type != "program"
    ):
        return None
    # `name = F._()`, exactly.
    parts = [c for c in declaration.children if c.type not in _COMMENTS]
    if len(parts) != 5 or [c.type for c in parts] != ["identifier", "=", "identifier", "selector", "selector"]:
        return None
    member = _named(parts[3])
    if len(member) != 1 or member[0].type != "unconditional_assignable_selector" or _text(member[0]) != "._":
        return None
    call = _named(parts[4])
    if len(call) != 1 or call[0].type != "argument_part" or len(_named(call[0])) != 1:
        return None
    arguments = _named(call[0])[0]
    if arguments.type != "arguments" or _named(arguments):
        return None
    # `final` then the list, after exactly one annotation: `@ProviderFor(f)`.
    keyword = listing.prev_named_sibling
    while keyword is not None and keyword.type in _COMMENTS:
        keyword = keyword.prev_named_sibling
    if keyword is None or keyword.type != "final_builtin":
        return None
    annotations = _annotations_before(keyword)
    if len(annotations) != 1:
        return None
    target = _provider_for(annotations[0])
    if target is None:
        return None
    program = listing.parent
    library = _part_library(ctx, path, program)
    if library is None:
        return None
    return Binding(path, library, target)


def _annotations_before(node: Node) -> list[Node]:
    """The annotations directly before a top-level declaration's first token."""
    found: list[Node] = []
    current = node.prev_named_sibling
    while current is not None and (current.type in _COMMENTS or current.type == "annotation"):
        if current.type == "annotation":
            found.append(current)
        current = current.prev_named_sibling
    return found


def _provider_for(annotation: Node) -> str | None:
    """``f`` of ``@ProviderFor(f)``."""
    named = _named(annotation)
    if len(named) != 2 or named[0].type != "identifier" or _text(named[0]) != "ProviderFor":
        return None
    arguments = named[1]
    listed = _named(arguments) if arguments.type == "arguments" else []
    if len(listed) != 1 or listed[0].type != "argument":
        return None
    value = _named(listed[0])
    if len(value) != 1 or value[0].type != "identifier":
        return None
    return _text(value[0])


def _part_library(ctx: _Context, path: str, program: Node) -> str | None:
    """The library a part belongs to, when that library names it back."""
    part_of = [c for c in program.named_children if c.type == "part_of_directive"]
    if len(part_of) != 1:
        return None
    uri_node = next((c for c in part_of[0].named_children if c.type == "uri"), None)
    uri = None if uri_node is None else dart_namespace.uri_text(uri_node)
    root = Path(source_index.checkout_root(ctx.repo_dir))
    target = None if uri is None else dart_namespace.locate(uri, Path(path), root)
    if target is None:
        return None
    library = str(target)
    data = next((d for p, d in _texts(ctx) or () if Path(p).resolve() == target.resolve()), None)
    if data is None:
        return None
    library_program = _parse(ctx, library, data)
    if library_program.has_error:
        return None
    for child in library_program.named_children:
        if child.type != "part_directive":
            continue
        node = next((c for c in child.named_children if c.type == "uri"), None)
        text = None if node is None else dart_namespace.uri_text(node)
        located = None if text is None else dart_namespace.locate(text, target, root)
        if located is not None and located.resolve() == Path(path).resolve():
            return next(p for p, _d in _texts(ctx) or () if Path(p).resolve() == target.resolve())
    return None


def _annotated_riverpod(annotations: list[Node]) -> bool:
    """``@riverpod``, or ``@Riverpod(...)`` with no ``dependencies:`` (a
    scoped provider may be overridden by any enclosing scope)."""
    marks = [a for a in annotations if _named(a) and _text(_named(a)[0]) in ("riverpod", "Riverpod")]
    if len(marks) != 1:
        return False
    named = _named(marks[0])
    if _text(named[0]) == "riverpod":
        return len(named) == 1
    if len(named) != 2 or named[1].type != "arguments":
        return False
    labels = [
        _text(label)
        for argument in _named(named[1])
        if argument.type == "named_argument"
        for label in _named(argument)[:1]
    ]
    return all(argument.type == "named_argument" for argument in _named(named[1])) and not any(
        label.startswith("dependencies") for label in labels
    )


def _top_function(ctx: _Context, library: str, name: str) -> _Decl | None:
    """The checkout's one declaration of ``name``: a top-level function of ``library``."""
    found = _declarations(ctx, name)
    if found is None or len(found) != 1 or found[0][0] != "function":
        return None
    decl = found[0][1]
    if decl.holder is not None or decl.external or Path(decl.path).resolve() != Path(library).resolve():
        return None
    container = decl.signature.parent
    if container is None or container.type != "program":
        return None
    return decl


def _plain(node: Node, name: str) -> bool:
    return node.type == "type_identifier" and _text(node) == name


def _exact_type(nodes: list[Node], name: str, arguments: tuple[str, ...] = ()) -> bool:
    """``nodes`` spell exactly ``name`` (with exactly ``arguments``), not nullable."""
    if not nodes or not _plain(nodes[0], name):
        return False
    rest = nodes[1:]
    if not arguments:
        return not rest
    if len(rest) != 1 or rest[0].type != "type_arguments":
        return False
    listed = _named(rest[0])
    return len(listed) == len(arguments) and all(_plain(n, a) for n, a in zip(listed, arguments))


def _return_type(signature: Node) -> list[Node]:
    """The nodes of a signature's return type (everything before its name)."""
    found: list[Node] = []
    for child in signature.named_children:
        if child.type == "identifier":
            break
        if child.type not in _COMMENTS:
            found.append(child)
    return found


def _parameters(signature: Node) -> list[Node] | None:
    """The formal parameters, when all are required positional ones."""
    listing = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
    if listing is None:
        return None
    named = _named(listing)
    if any(c.type != "formal_parameter" for c in named):
        return None
    return named


def _typed(parameter: Node, type_name: str) -> str | None:
    """The name of ``parameter`` when it is declared ``[final] Type name``."""
    kinds = [c for c in _named(parameter) if c.type != "final_builtin"]
    if len(kinds) != 2 or not _plain(kinds[0], type_name) or kinds[1].type != "identifier":
        return None
    return _text(kinds[1])


def _map_provider(ctx: _Context, name: str, entry: Entry) -> bool:
    """Whether provider ``name`` holds a ``Map<Owner, bool>``: generated for a
    ``@riverpod`` notifier class whose ``build()`` returns exactly that, or a
    ``@riverpod`` function ``Map<Owner, bool> g(Ref ref)``."""
    binding = _binding(ctx, name)
    if binding is None or _more_than_read(ctx, name, binding, family=False):
        return False
    wanted = (entry.owner, "bool")
    function = _top_function(ctx, binding.library, binding.target)
    if function is not None:
        parameters = _parameters(function.signature)
        return (
            _annotated_riverpod(_annotations_before(function.signature))
            and not any(c.type == "type_parameters" for c in function.signature.named_children)
            and _exact_type(_return_type(function.signature), "Map", wanted)
            and parameters is not None
            and len(parameters) == 1
            and _typed(parameters[0], "Ref") is not None
            and _riverpod_type(ctx, binding.library, "Ref")
        )
    classes = _types(ctx, binding.target)
    if classes is None or len(classes) != 1 or Path(classes[0][0]).resolve() != Path(binding.library).resolve():
        return False
    _path, holder = classes[0]
    if not _only_type(ctx, binding.target, _name_node(holder)):
        return False
    annotations = [c for c in holder.named_children if c.type == "annotation"]
    superclass = next((c for c in holder.named_children if c.type == "superclass"), None)
    if not _annotated_riverpod(annotations) or superclass is None:
        return False
    if [_text(c) for c in _named(superclass)] != [f"_${binding.target}"]:
        return False
    if any(c.type in ("mixins", "interfaces", "type_parameters") for c in holder.named_children):
        return False
    builds = _members(ctx, classes[0], "build")
    if builds is None or len(builds) != 1:
        return False
    build = builds[0]
    parameters = _parameters(build.signature)
    return (
        parameters == []
        and not any(c.type == "type_parameters" for c in build.signature.named_children)
        and _exact_type(_return_type(build.signature), "Map", wanted)
    )


def _is_test_file(ctx: _Context, path: str) -> bool:
    """Whether ``path`` is under a top-level ``test/``, ``integration_test/``
    or ``test_driver/`` of its package (the nearest directory above it with a
    ``pubspec.yaml``, within the checkout)."""
    root = Path(source_index.checkout_root(ctx.repo_dir)).resolve()
    me = Path(path).resolve()
    for home in me.parents:
        if home != root and root not in home.parents:
            return False
        if (home / "pubspec.yaml").is_file():
            parts = me.relative_to(home).parts
            return len(parts) > 1 and parts[0] in _TEST_DIRS
    return False


def _more_than_read(ctx: _Context, name: str, binding: Binding, *, family: bool) -> bool:
    """Whether some use of provider ``name`` outside the tests may do more
    than read it. Every spelling outside the tests and the provider's own
    generated part must be one :func:`cross_file_dart.riverpod_read_use`
    allows: handed straight to a riverpod member that only reads it. Anything
    else (held, passed to a helper, listed, torn off, ``.override*``,
    ``.select``, through a prefix) may reach an override, so it refuses."""
    from flag_cleanup import cross_file_dart

    key = ("more-than-read", name, family)
    if key in ctx.memo:
        return ctx.memo[key]
    answer = False
    spelled = _spellings(ctx, name)
    part = Path(binding.part).resolve()
    if spelled is None:
        answer = True
    for path, node in spelled or ():
        if Path(path).resolve() == part or _is_test_file(ctx, path):
            continue
        if node.type == "identifier" and _declares(node):
            continue  # a declaration of the name; its own uses are judged here too
        if node.parent is not None and node.parent.type == "combinator":
            continue  # `show name` / `hide name`
        if any(a.type in _COMMENTS for a in _ancestors(node)):
            continue  # `[name]` in a doc comment
        if node.type != "identifier" or not cross_file_dart.riverpod_read_use(path, node, ctx.repo_dir, family=family):
            answer = True
            break
    ctx.memo[key] = answer
    return answer


def _ancestors(node: Node):
    current = node.parent
    while current is not None:
        yield current
        current = current.parent


def _riverpod_type(ctx: _Context, path: str, name: str) -> bool:
    """Whether ``name`` in ``path`` is riverpod's (see :func:`riverpod_closed`
    for the checkout, and the file's own imports)."""
    from flag_cleanup import cross_file_dart

    return riverpod_closed(ctx.repo_dir) and cross_file_dart.riverpod_type_imported(path, name, ctx.repo_dir)


def riverpod_container_closed(repo_dir: str) -> bool:
    """Whether ``ProviderContainer`` is riverpod's alone: the checkout
    declares no type of the name and nothing in it extends, implements or
    mixes it in."""
    ctx = _context(repo_dir)
    key = ("riverpod-container-closed",)
    if key not in ctx.memo:
        ctx.memo[key] = _no_type(ctx, "ProviderContainer") and _subtypes(ctx, "ProviderContainer") == []
    return ctx.memo[key]


def riverpod_scope_closed(repo_dir: str) -> bool:
    """Whether the checkout declares no type named ``ProviderScope``."""
    ctx = _context(repo_dir)
    key = ("riverpod-scope-closed",)
    if key not in ctx.memo:
        ctx.memo[key] = _no_type(ctx, "ProviderScope")
    return ctx.memo[key]


def mixin_may_declare(repo_dir: str, name: str, member: str) -> bool:
    """Whether mixin ``name`` may declare a member ``member``: False when the
    checkout declares no type of the name (a package outside it is taken not
    to) or when its one type of the name is a mixin whose body declares no
    member of that name; True otherwise (several types, a typedef, a class,
    a file that does not parse)."""
    ctx = _context(repo_dir)
    key = ("mixin-may-declare", name, member)
    if key in ctx.memo:
        return ctx.memo[key]
    declared = _type_declarations(ctx, name)
    answer = True
    if declared is not None and not declared:
        answer = False
    elif declared is not None and len(declared) == 1:
        holder = declared[0].parent
        body = None if holder is None or holder.type != "mixin_declaration" else next(
            (c for c in holder.named_children if c.type in _BODIES), None
        )
        if body is not None and not any(c.type in ("mixins", "superclass") for c in holder.named_children):
            answer = any(
                node.type == "identifier" and _text(node) == member and _declares(node) and _holder_of(node)[0]
                for node in _walk(body)
            )
    ctx.memo[key] = answer
    return answer


def riverpod_closed(repo_dir: str) -> bool:
    """Whether riverpod's receiver types are riverpod's alone: the checkout
    declares no type named ``WidgetRef``, ``Ref`` or ``ConsumerState``, and
    nothing in it extends, implements or mixes in ``WidgetRef`` or ``Ref``
    (a fake one, tests included, could then be the receiver at run time)."""
    ctx = _context(repo_dir)
    key = ("riverpod-closed",)
    if key not in ctx.memo:
        ctx.memo[key] = all(_no_type(ctx, n) for n in (*RIVERPOD_REFS, "ConsumerState")) and all(
            _subtypes(ctx, n) == [] for n in RIVERPOD_REFS
        )
    return ctx.memo[key]


def provider_proves(repo_dir: str, provider: str, entry: Entry, accessors: frozenset[str]) -> bool:
    """Whether ``ref.watch(provider(entry))`` reads the entry's flag: the
    provider is generated for ``@riverpod bool f(Ref ref, Owner p)`` (named
    ``provider`` minus ``Provider``), nothing outside the tests overrides it,
    and ``f``'s body comes out, for the entry, as a lookup of a provider
    holding a ``Map<Owner, bool>``. Only an entry named like the key qualifies."""
    ctx = _context(repo_dir, accessors)
    key = ("provider-proves", provider, entry)
    if key in ctx.memo:
        return ctx.memo[key]
    ctx.memo[key] = answer = entry.by_name and _provider_proves(ctx, provider, entry)
    return answer


def _provider_proves(ctx: _Context, provider: str, entry: Entry) -> bool:
    binding = _binding(ctx, provider)
    if binding is None or provider != binding.target + "Provider" or _owner(ctx, entry.owner) is None:
        return False
    if _more_than_read(ctx, provider, binding, family=True):
        return False
    decl = _top_function(ctx, binding.library, binding.target)
    if decl is None or decl.body is None:
        return False
    signature = decl.signature
    if not _annotated_riverpod(_annotations_before(signature)):
        return False
    if any(c.type == "type_parameters" for c in signature.named_children):
        return False
    if not _exact_type(_return_type(signature), "bool") or not _no_type(ctx, "bool"):
        return False
    parameters = _parameters(signature)
    if parameters is None or len(parameters) != 2:
        return False
    ref = _typed(parameters[0], "Ref")
    parameter = _typed(parameters[1], entry.owner)
    if ref is None or parameter is None or ref == parameter or not _riverpod_type(ctx, binding.library, "Ref"):
        return False
    body = decl.body
    if not body.children or body.children[0].type not in ("=>", "block"):
        return False  # `async`, `sync*`
    if any(n.type == "identifier" and _text(n) == entry.name for n in _walk(body)):
        return False  # the function names this entry: it treats it specially
    expression = _named(body)
    maps: set[str] = set()
    if len(expression) == 1 and expression[0].type == "block":
        statements = _named(expression[0])
        if not statements or statements[-1].type != "return_statement":
            return False
        for statement in statements[:-1]:
            local = _map_local(ctx, statement, ref, entry)
            if local is None or local in (ref, parameter) or local in maps:
                return False
            maps.add(local)
        expression = _named(statements[-1])
    scope = _ProviderScope(ctx, decl, parameter, entry, (decl.key,), ref=ref, maps=frozenset(maps))
    return scope.evaluate(expression) == LOOKUP


def _map_local(ctx: _Context, statement: Node, ref: str, entry: Entry) -> str | None:
    """``final x = ref.watch(M);`` with ``M`` a provider of a
    ``Map<Owner, bool>``: the local's name."""
    if statement.type != "local_variable_declaration":
        return None
    definitions = _named(statement)
    if len(definitions) != 1 or definitions[0].type != "initialized_variable_definition":
        return None
    parts = [c for c in definitions[0].children if c.type not in _COMMENTS]
    if len(parts) < 4 or parts[0].type != "final_builtin" or parts[1].type != "identifier" or parts[2].type != "=":
        return None
    if not _watched_map(ctx, parts[3], parts[4:], ref, entry):
        return None
    return _text(parts[1])


def _watched_map(ctx: _Context, head: Node, selectors: list[Node], ref: str, entry: Entry) -> bool:
    """``ref.watch(M)``, exactly, with ``M`` a provider of a ``Map<Owner, bool>``."""
    if head.type != "identifier" or _text(head) != ref or len(selectors) != 2:
        return False
    if any(s.type != "selector" for s in selectors):
        return False
    member = _named(selectors[0])
    if len(member) != 1 or member[0].type != "unconditional_assignable_selector" or _text(member[0]) != ".watch":
        return False
    call = _named(selectors[1])
    if len(call) != 1 or call[0].type != "argument_part" or len(_named(call[0])) != 1:
        return False
    arguments = _named(call[0])[0]
    listed = _named(arguments) if arguments.type == "arguments" else []
    if len(listed) != 1 or listed[0].type != "argument":
        return False
    value = _named(listed[0])
    if len(value) != 1 or value[0].type != "identifier":
        return False
    return _map_provider(ctx, _text(value[0]), entry) and _no_type(ctx, "Map") and _no_type(ctx, "bool")


@dataclass
class _ProviderScope(_Scope):
    """A provider function's body: the map is a local bound to ``ref.watch(M)``
    or that call itself, never a field."""

    ref: str = ""
    maps: frozenset[str] = frozenset()

    def postfix(self, head: Node, selectors: list[Node]) -> str | None:
        if self.is_map_lookup(head, selectors):
            return LOOKUP
        return None

    def call(self, head: Node, selectors: list[Node]) -> str | None:
        return None

    def is_map_lookup(self, head: Node, selectors: list[Node]) -> bool:
        if not self.entry.by_name or not selectors or any(s.type != "selector" for s in selectors):
            return False
        inner = _named(selectors[-1])
        if len(inner) != 1 or inner[0].type != "unconditional_assignable_selector":
            return False
        index = _named(inner[0])
        if len(index) != 1 or index[0].type != "index_selector" or not self.is_parameter(_named(index[0])):
            return False
        if len(selectors) == 1:
            return head.type == "identifier" and _text(head) in self.maps
        return _watched_map(self.ctx, head, selectors[:-1], self.ref, self.entry)


def offers(repo_dir: str, accessor: str, entry: Entry, accessors: frozenset[str]) -> str:
    """How a configured accessor stands toward an entry handed to it whole:
    ``proven`` (it reads the entry's flag), ``absent`` (nothing the entry can
    be handed to is declared under its name) or ``refused`` (something is,
    and it was not proven: it may treat the entry specially)."""
    ctx = _context(repo_dir, accessors)
    binding = _binding(ctx, accessor)
    if binding is not None:
        if provider_proves(repo_dir, accessor, entry, accessors):
            return "proven"
        return "absent" if _family_of_another_enum(ctx, binding, entry) else "refused"
    if proves(repo_dir, accessor, entry, accessors):
        return "proven"
    found = _declarations(ctx, accessor)
    if found is None:
        return "refused"
    for kind, decl in found:
        if kind == "setter":
            continue
        if kind == "value":
            if not _uncallable_value(ctx, decl):
                return "refused"
            continue
        if _takes(ctx, decl, entry) != "no":
            return "refused"
    return "absent"


def _family_of_another_enum(ctx: _Context, binding: Binding, entry: Entry) -> bool:
    """Whether the family's function takes, after its ``Ref``, exactly
    another enum than the entry's owner: an enum declared once in the
    checkout under a name no other type, typedef included, shares. No enum
    is a subtype of another, so no call of the family can take the entry."""
    function = _top_function(ctx, binding.library, binding.target)
    parameters = None if function is None else _parameters(function.signature)
    if parameters is None or len(parameters) != 2:
        return False
    kinds = [c for c in _named(parameters[1]) if c.type != "final_builtin"]
    if len(kinds) != 2 or kinds[0].type != "type_identifier" or kinds[1].type != "identifier":
        return False
    kind = _text(kinds[0])
    if kind == entry.owner:
        return False
    declared = _type_declarations(ctx, kind)
    return (
        declared is not None
        and len(declared) == 1
        and declared[0].parent is not None
        and declared[0].parent.type == "enum_declaration"
    )


#: For the read site's scope checks (:mod:`~flag_cleanup.cross_file_dart`).
declares = _declares
bare_only = _bare_only
