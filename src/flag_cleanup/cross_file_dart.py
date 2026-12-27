"""Dart's profile for :mod:`flag_cleanup.cross_file_keys`.

A Dart library IS its file, so a constant's qualified name is the file plus,
for a static member, the type holding it, and no other file can declare the
same one. What a reader has to prove is that the name it spells reaches that
file: an ``import`` resolving to it (a relative URI or ``package:<own>/``),
``show``/``hide`` honoured, unprefixed or through ``as p``. Everything else
that could reach it is refused rather than followed: a barrel's ``export``, a
conditional or deferred import, another package of the checkout, a part.

Two facts about Dart, measured with the real analyzer, are why this profile
has no type index where Java's and C#'s have one: static members are NOT
inherited (``Sub.NAME``, and a bare ``NAME`` in a subclass, are errors), and
an imported top-level name WINS over an inherited instance member of the same
name. So no supertype can bring a constant into scope or hide it. A typedef
does carry a class's statics (``typedef K = Keys; K.NAME``), which is why a
qualifier that may be one is refused.

Shadowing is decided by ELIMINATION, never by a list of binding forms: once a
route is proven, every occurrence of each identifier it relies on must sit in
a position known to look nothing up, and anything else refuses. Files are
parsed with the gate's grammar, like :mod:`~flag_cleanup.key_const` and
:mod:`~flag_cleanup.dart_namespace`; the reader rules query the engine's
grammar, and the canonical-spelling requirement keeps the two in step.

A riverpod provider read (:func:`ref_receiver`) trusts code outside the
checkout in one more way, its stated residual: a bare ``ref`` in a
``ConsumerState`` member is the inherited getter only when no top-level
``ref`` is in the library's scope, and an import of a package outside the
checkout is taken not to bring one, nor a mixin from such a package to
declare a ``ref`` member (which would override the getter). A published
package exporting a top-level ``ref``, or a mixin declaring one, would break
that getter for every riverpod user applying it. Libraries in the checkout
are judged by their namespace, and one that cannot be known refuses; a mixin
in the checkout must be the only type of its name and declare no ``ref``.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import dart_entry_accessors, dart_map_writers, dart_namespace, key_const, source_index

#: The types whose static members the in-file delete rules remove. An
#: ``enum`` or ``extension`` body is not one: a constant offered there would
#: have its readers folded and its declaration left standing.
_OWNER_TYPES = frozenset({"class_definition", "mixin_declaration", "extension_type_declaration"})


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _part_of(program: Node) -> Node | None:
    return next((c for c in program.named_children if c.type == "part_of_directive"), None)


def declarations(path: str, source: str, flag_key: str) -> list[xk.KeyDeclaration]:
    """The constants in ``path`` holding ``flag_key`` that another file can
    read, and the enum entries holding it that are proven (see
    :func:`_enum_entries`).

    The set the in-file rules delete, narrowed to what an import can reach:
    a top-level ``const``/``final``, or a ``static`` one directly in a named
    class, mixin or extension type. A private name or owner is never offered,
    nor anything in a part (it belongs to another file's library) or in a
    file whose parse has errors.
    """
    data = source.encode("utf-8")
    program = dart_namespace.parse(data)
    entries, _refused = _enum_entries(path, source, program, flag_key)
    if program.has_error or _part_of(program) is not None:
        return entries
    found: list[xk.KeyDeclaration] = []
    for const in key_const.key_consts(program, data, "dart", flag_key):
        listing = const.declaration.parent
        if listing is None or listing.type != "static_final_declaration_list":
            continue
        if listing.named_child_count != 1:
            continue  # the delete rules take a single declarator only
        offered, owner = _placement(listing)
        if not offered or const.name.startswith("_") or (owner or "").startswith("_"):
            continue
        found.append(xk.KeyDeclaration(path, const.name, owner, path))
    return found + entries


def _placement(listing: Node) -> tuple[bool, str | None]:
    """Whether a declaration list is offered, and the type it is a member of."""
    parent = listing.parent
    if parent is not None and parent.type == "program":
        return True, None
    if parent is None or parent.type != "declaration":
        return False, None
    if not any(c.type == "static" for c in parent.children):
        return False, None
    body = parent.parent
    holder = body.parent if body is not None and body.type == "class_body" else None
    if holder is None or holder.type not in _OWNER_TYPES:
        return False, None
    name = holder.child_by_field_name("name") or next(
        (c for c in holder.named_children if c.type == "identifier"), None
    )
    return (name is not None), (None if name is None else _text(name))


def entry_findings(path: str, source: str, flag_key: str) -> list[xk.Refusal]:
    """The entries holding ``flag_key`` that cannot be proven, and every
    mention of a proven one in its own library: the reader invocation never
    rewrites the declaring file, so such a read is reported, not left."""
    program = dart_namespace.parse(source.encode("utf-8"))
    return _enum_entries(path, source, program, flag_key)[1]


#: Every kind of constructor an enum body can declare. An enum's entries all
#: invoke one generative constructor; any other is a second way to make one.
_CONSTRUCTORS = frozenset({
    "constant_constructor_signature",
    "constructor_signature",
    "factory_constructor_signature",
    "redirecting_factory_constructor_signature",
})


def _enum_entries(
    path: str, source: str, program: Node, flag_key: str
) -> tuple[list[xk.KeyDeclaration], list[xk.Refusal]]:
    """The entries of public top-level enums holding ``flag_key`` whose
    accessor provably returns it, and refusals about every entry holding it.

    An entry is proven when the enum has exactly one constructor, a ``const``
    generative one (the analyzer allows no other kind for an entry), that
    stores the parameter the entry passes the key in as a plain string in a
    final field the enum declares with no initializer: an initializing formal
    (``this.key``, positional or named) or a parameter exactly one
    ``field_initializer`` assigns. Enum fields are final and enums cannot be
    extended, so the field holds that argument for good; the enum's own field
    also wins over a mixin's or an extension's member of the same name.
    """
    key = xk.key_token(flag_key)
    unreadable = program.has_error or _part_of(program) is not None
    found: list[xk.KeyDeclaration] = []
    refused: list[xk.Refusal] = []
    for enum in xk.walk(program):
        if enum.type != "enum_declaration":
            continue
        name = enum.child_by_field_name("name")
        body = enum.child_by_field_name("body")
        if name is None or body is None:
            continue
        owner = _text(name)
        holding = [
            c
            for c in body.named_children
            if c.type == "enum_constant"
            and key.search(_text(c))
            and (_held_past_name(c, key) or _key_positions_open())
        ]
        if not holding:
            continue
        top = enum.parent is not None and enum.parent.type == "program"
        slots = None if unreadable or not top or owner.startswith("_") else _key_slots(body)
        accessors = _accessors(body) if slots is not None else {}
        # No `with`/`implements`: the enum's supertypes are `Enum` and
        # `Object` alone, which the whole-entry proof relies on.
        closed = not any(c.type in ("mixins", "interfaces") for c in enum.named_children)
        for constant in holding:
            entry_name = _text(constant.child_by_field_name("name"))
            entry = f"{owner}.{entry_name}"
            spellings: set[str] = set()
            whole = False
            arguments = _entry_arguments(constant) if slots is not None else None
            if arguments is not None and not entry_name.startswith("_"):
                for slot, value in arguments:
                    field = slots.get(slot)
                    quoted = key_const._DART_QUOTED.match(_text(value)) if value is not None else None
                    if field is not None and quoted is not None and quoted.group(2) == flag_key:
                        held = accessors.get(field, set())
                        spellings |= held
                        whole = whole or bool(held and (slot == 0 or field in xk.WHOLE_KEY_PROPERTIES))
            if not spellings and slots is not None and closed and _named_like_the_key(
                constant, entry_name, flag_key, key, owner
            ):
                written = _removed_value_written(owner, entry_name, entry)
                if written:
                    refused.append(xk.refusal(path, constant, xk.ENUM_UNPROVEN, source, entry))
                    refused.extend(written)
                    continue
                # Holds no key string and is NAMED like the key: read only
                # when handed whole to an accessor proven to look it up.
                decl = xk.KeyDeclaration(
                    path, entry_name, owner, path, kind=xk.ENUM_ENTRY, whole_key=True
                )
                found.append(decl)
                refused.extend(_in_file_entry_mentions(path, source, program, decl, constant))
                continue
            if not spellings:
                refused.append(xk.refusal(path, constant, xk.ENUM_UNPROVEN, source, entry))
                continue
            decl = xk.KeyDeclaration(
                path, entry_name, owner, path, kind=xk.ENUM_ENTRY, accessors=frozenset(spellings),
                whole_key=whole and closed,
            )
            found.append(decl)
            refused.extend(_in_file_entry_mentions(path, source, program, decl, constant))
    return found, refused


def _named_like_the_key(constant: Node, name: str, flag_key: str, key: re.Pattern[str], owner: str) -> bool:
    """Whether an entry holding no key string is the flag by its NAME: the
    name is exactly the key (case included, no normalisation; ``key_token``
    already matched it whole), nothing past the name spells the key, and a
    configured accessor taking the entry whole is proven to look the entry up
    (:mod:`~flag_cleanup.dart_entry_accessors`)."""
    if name != flag_key or name.startswith("_") or _held_past_name(constant, key):
        return False
    context = xk.RESOLVING.get()
    if context is None:
        return False
    repo_dir, accessors = context
    spec = dart_entry_accessors.entry_spec(owner, name, frozenset())
    # EVERY configured accessor the entry can be handed to must be proven: one
    # that treats the entry specially (an arm for it) says its value is not
    # the map's alone, and another accessor's fold would drop that.
    verdicts = {
        dart_entry_accessors.offers(repo_dir, accessor, spec, accessors)
        for accessor in _whole_entry_accessors(accessors)
    }
    return "proven" in verdicts and "refused" not in verdicts


def _removed_value_written(owner: str, name: str, entry: str) -> list[xk.Refusal]:
    """A refusal at each place production code writes, for the entry, the
    value the flag is NOT being removed as (:mod:`~flag_cleanup.dart_map_writers`):
    the opposite one behind a negated accessor, whose map holds the opposite.
    Empty when the run did not say which value it keeps."""
    kept = xk.REMOVED_AS.get()
    context = xk.RESOLVING.get()
    if kept is None or context is None:
        return []
    repo_dir, accessors = context
    spec = dart_entry_accessors.entry_spec(owner, name, frozenset())
    negated = xk.NEGATED_READS.get()
    removed = {
        str(kept == (accessor in negated)).lower()
        for accessor in _whole_entry_accessors(accessors)
        if dart_entry_accessors.offers(repo_dir, accessor, spec, accessors) == "proven"
    }
    ctx = dart_entry_accessors._context(repo_dir, accessors)
    return [
        xk.refusal(path, node, xk.ENTRY_WRITTEN, data.decode("utf-8", "replace"), entry)
        for value in sorted(removed)
        for path, data, node in dart_map_writers.sites(ctx, spec, value)
    ]


def _whole_entry_accessors(accessors) -> list[str]:
    """The configured accessors a whole entry can be the key of: plain names,
    keyed by their first argument (no ``[n]``, ``{prop}`` or ``!``)."""
    return sorted(a for a in accessors if re.fullmatch(r"[A-Za-z_$][\w$]*", a))


def _held_past_name(constant: Node, key: re.Pattern[str]) -> bool:
    """Whether ``key`` occurs in ``constant`` anywhere but its name.

    An entry that spells the key only as its NAME holds no string: it can
    carry the key only through that name (``.name``, ``toString()``, or the
    entry handed whole to an accessor that names it), which
    :func:`_key_positions_open` judges for the whole checkout.
    """
    name = constant.child_by_field_name("name")
    if name is None:
        return True
    data = constant.text
    start = name.start_byte - constant.start_byte
    end = name.end_byte - constant.start_byte
    rest = data[:start] + b" " + data[end:]
    return key.search(rest.decode("utf-8", "replace")) is not None


def _key_positions_open() -> bool:
    """Whether anything but a plain string literal may reach a read's key
    position anywhere in the checkout, so an enum entry NAMED like the key
    could be what a read passes.

    A whitelist over every Dart file the checkout lists (ignored ones too:
    generated code runs) that spells a read callee: ``boolVariation`` or one
    of the run's accessors. Each identifier spelled like one must be a
    declaration's name, a ``show``/``hide`` name, a named argument's label, or
    the callee of a call whose key argument (the first positional one, or the
    accessor's configured index) is a single string literal with no
    interpolation. Anything else answers yes: a variable or computed key, a
    tear-off, a symbol literal, a key passed by name, a property-keyed
    accessor, a file that does not parse, any file naming ``dart:mirrors``.
    Outside :func:`xk.resolve` nothing says which accessors the run has, and
    the answer is yes.
    """
    context = xk.RESOLVING.get()
    if context is None:
        return True
    from flag_cleanup import rule_synthesis

    repo_dir, accessors = context
    memo = source_index.transform_memo("dart_key_positions_open")
    if memo is not None and context in memo:
        return memo[context]
    positions = rule_synthesis.positions_of(accessors)
    slots: dict[str, int | str] = {name: 0 for name in _READ_CALLEES}
    for accessor in accessors:
        name = rule_synthesis.plain_name(accessor).lstrip("!")
        slots[name] = positions.get(name, 0)
    answer = _any_open_use(repo_dir, slots)
    if memo is not None:
        memo[context] = answer
    return answer


def _any_open_use(repo_dir: str, slots: dict[str, int | str]) -> bool:
    if any(isinstance(slot, str) for slot in slots.values()):
        return True  # `check{flag}`: the key is a property of an argument
    spelled = re.compile(r"(?<![\w$])(?:" + "|".join(re.escape(n) for n in sorted(slots)) + r")(?![\w$])")
    for listed in source_index.files(repo_dir, {".dart"}, with_ignored=True):
        try:
            data = listed.path.read_bytes()
        except OSError:
            return True
        text = data.decode("utf-8", "replace")
        if "dart:mirrors" in text:
            return True  # `invoke(Symbol(name), …)` reaches a callee without spelling it
        if not spelled.search(text):
            continue
        program = dart_namespace.parse(data)
        if program.has_error:
            return True
        for node in xk.walk(program):
            if node.type == "identifier" and _text(node) in slots and not _closed_use(node, slots[_text(node)]):
                return True
    return False


#: Signatures whose identifier child is the declared name (a return type is a
#: ``type_identifier``): declaring a read callee hands it nothing.
_SIGNATURES = frozenset({"function_signature", "getter_signature", "setter_signature"})


def _closed_use(node: Node, slot: int) -> bool:
    """Whether the identifier ``node``, spelled like a read callee, is a
    declaration's or parameter's name, an import combinator's or label's name, or the callee
    of a call whose key argument at ``slot`` is a plain string literal."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _SIGNATURES or parent.type in ("combinator", "label"):
        return True
    if parent.type == "formal_parameter" and parent.named_children[-1].id == node.id:
        return True  # a parameter's name: what a call of it passes is judged at the call
    holder = node
    if parent.type in ("unconditional_assignable_selector", "conditional_assignable_selector"):
        holder = parent
        if holder.parent is not None and holder.parent.type == "selector":
            holder = holder.parent
    elif parent.type == "cascade_selector":
        holder = parent
    following = holder.next_named_sibling
    while following is not None and following.type in _COMMENTS:
        following = following.next_named_sibling
    if following is None:
        return False
    if holder.type == "cascade_selector":
        part = following if following.type == "argument_part" else None
    elif following.type == "selector":
        first = following.named_children[0] if following.named_children else None
        part = first if first is not None and first.type == "argument_part" else None
    else:
        part = None
    arguments = None if part is None else next((c for c in part.named_children if c.type == "arguments"), None)
    return arguments is not None and _literal_key(arguments, slot)


def _literal_key(arguments: Node, slot: int) -> bool:
    """Whether the positional argument at ``slot`` is one string literal with no interpolation."""
    listed = [c for c in arguments.named_children if c.type not in _COMMENTS]
    if any(c.type not in ("argument", "named_argument") for c in listed):
        return False
    if slot > 0 and any(c.type == "named_argument" for c in listed):
        return False  # which index a named argument takes is not this pass's to say
    positional = [c for c in listed if c.type == "argument"]
    if len(positional) <= slot:
        return False
    value = [c for c in positional[slot].named_children if c.type not in _COMMENTS]
    if len(value) != 1 or value[0].type != "string_literal":
        return False
    return not any(n.type in ("template_substitution", "identifier_dollar_escaped") for n in xk.walk(value[0]))


def _entry_arguments(constant: Node) -> list[tuple[int | str, Node | None]] | None:
    """``(position or label, value)`` for each argument an entry passes; None
    for type arguments or anything but a plain argument list."""
    holder = constant
    part = next((c for c in constant.named_children if c.type == "argument_part"), None)
    if part is not None:
        if any(c.type == "type_arguments" for c in part.named_children):
            return None
        holder = part
    arguments = next((c for c in holder.named_children if c.type == "arguments"), None)
    if arguments is None:
        return []
    found: list[tuple[int | str, Node | None]] = []
    position = 0
    for argument in arguments.named_children:
        if argument.type in _COMMENTS:
            continue
        if argument.type == "argument":
            value = next((c for c in argument.named_children if c.type not in _COMMENTS), None)
            found.append((position, value))
            position += 1
        elif argument.type == "named_argument":
            label = next((c for c in argument.named_children if c.type == "label"), None)
            ident = None if label is None else next((c for c in label.named_children if c.type == "identifier"), None)
            if ident is None:
                return None
            found.append((_text(ident), argument.named_children[-1]))
        else:
            return None
    return found


def _fields(body: Node) -> frozenset[str]:
    """The instance fields the enum declares once, ``final`` and with no initializer."""
    names: list[str] = []
    for declaration in body.named_children:
        if declaration.type != "declaration" or any(c.type == "static" for c in declaration.children):
            continue
        if not any(c.type == "final_builtin" for c in declaration.named_children):
            continue
        listing = next((c for c in declaration.named_children if c.type == "initialized_identifier_list"), None)
        if listing is None or listing.named_child_count != 1:
            continue
        ident = listing.named_children[0]
        if any(c.type == "=" for c in ident.children):
            continue
        name = next((c for c in ident.named_children if c.type == "identifier"), None)
        if name is not None:
            names.append(_text(name))
    return frozenset(n for n in names if names.count(n) == 1)


def _key_slots(body: Node) -> dict[int | str, str] | None:
    """Which field each argument slot (a position, or a named parameter's
    label) of the enum's one constructor stores; None when the enum does not
    have exactly one constructor, a ``const`` generative one."""
    signatures = [
        (holder, c)
        for holder in body.named_children
        if holder.type in ("declaration", "method_signature")
        for c in holder.named_children
        if c.type in _CONSTRUCTORS
    ]
    if len(signatures) != 1 or signatures[0][1].type != "constant_constructor_signature":
        return None
    holder, signature = signatures[0]
    fields = _fields(body)
    assigned: dict[str, list[str]] = {}
    for entry in xk.walk(holder):
        if entry.type == "field_initializer":
            names = [c for c in entry.named_children if c.type == "identifier"]
            if names:
                field = _text(names[0])
                value = entry.named_children[-1]
                assigned.setdefault(field, []).append(_text(value) if value.type == "identifier" else "")
    parameters = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
    slots: dict[int | str, str] = {}
    position = 0

    def stored(parameter: Node) -> str | None:
        this = next((c for c in parameter.named_children if c.type == "constructor_param"), None)
        if this is not None:
            ident = next((c for c in this.named_children if c.type == "identifier"), None)
            field = None if ident is None else _text(ident)
            return field if field in fields and field not in assigned else None
        ident = [c for c in parameter.named_children if c.type == "identifier"]
        name = _text(ident[-1]) if ident else None
        hits = [f for f, values in assigned.items() if name in values]
        if len(hits) != 1 or assigned[hits[0]] != [name] or hits[0] not in fields:
            return None
        return hits[0]

    for child in (parameters.named_children if parameters is not None else ()):
        if child.type == "formal_parameter":
            field = stored(child)
            if field is not None:
                slots[position] = field
            position += 1
        elif child.type == "optional_formal_parameters":
            named = bool(child.children) and child.children[0].type == "{"
            for parameter in (c for c in child.named_children if c.type == "formal_parameter"):
                field = stored(parameter)
                if named:
                    ident = [c for c in xk.walk(parameter) if c.type == "identifier"]
                    if field is not None and ident:
                        slots[_text(ident[-1])] = field
                else:
                    if field is not None:
                        slots[position] = field
                    position += 1
    return slots


def _returns_field(function_body: Node | None, fields: frozenset[str]) -> str | None:
    """The field a body returns when it is exactly ``=> field`` or ``{ return field; }``."""
    if function_body is None or function_body.type != "function_body":
        return None
    if not function_body.children or function_body.children[0].type not in ("=>", "block"):
        return None  # `async`, `async*`, `sync*`: the body returns a Future or a stream
    expression = [c for c in function_body.named_children if c.type not in _COMMENTS]
    if len(expression) == 1 and expression[0].type == "block":
        statements = [c for c in expression[0].named_children if c.type not in _COMMENTS]
        if len(statements) != 1 or statements[0].type != "return_statement":
            return None
        expression = [c for c in statements[0].named_children if c.type not in _COMMENTS]
    if len(expression) == 1 and expression[0].type == "identifier" and _text(expression[0]) in fields:
        return _text(expression[0])
    return None


def _accessors(body: Node) -> dict[str, set[str]]:
    """For each field, the spellings that read it: the field itself when
    public, each public getter and each public method with no parameters
    whose whole body returns it (``m()`` for a method)."""
    fields = _fields(body)
    found: dict[str, set[str]] = {f: ({f} if not f.startswith("_") else set()) for f in fields}
    children = body.named_children
    for index, member in enumerate(children):
        if member.type != "method_signature" or any(c.type == "static" for c in member.children):
            continue
        following = children[index + 1] if index + 1 < len(children) else None
        field = _returns_field(following, fields)
        if field is None:
            continue
        signature = member.named_children[0] if member.named_children else None
        if signature is None or any(c.type == "type_parameters" for c in signature.named_children):
            continue  # `m<T>()`: a type parameter can shadow the field
        idents = [c for c in signature.named_children if c.type == "identifier"]
        name = _text(idents[-1]) if idents else ""
        if not name or name.startswith("_"):
            continue
        if signature.type == "getter_signature":
            found[field].add(name)
        elif signature.type == "function_signature":
            parameters = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
            if parameters is not None and not parameters.named_children:
                found[field].add(f"{name}()")
    return found


def _in_file_entry_mentions(
    path: str, source: str, program: Node, decl: xk.KeyDeclaration, constant: Node
) -> list[xk.Refusal]:
    """Every mention of a proven entry in its own library, other than its
    declaration and the names other declarations introduce."""
    own = constant.child_by_field_name("name")
    found: list[xk.Refusal] = []
    for node in xk.walk(program):
        if node.type not in _OCCURRENCES or _text(node) != decl.name or node.id == own.id:
            continue
        if _is_binding(node):
            continue
        refusal = xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry)
        if refusal not in found:
            found.append(refusal)
    return found


def declared_names(path: str, source: str) -> set[xk.QualifiedName]:
    """Empty: a library is its file, so no other file can declare one of its
    names. A file that does not parse still fails closed."""
    if dart_namespace.parse(source.encode("utf-8")).has_error:
        raise xk.DeclarationsUnreadable(path)
    return set()


def declared_classifiers(path: str, source: str) -> set[tuple[str, str]]:
    """Empty, for the reason :func:`declared_names` gives."""
    if dart_namespace.parse(source.encode("utf-8")).has_error:
        raise xk.DeclarationsUnreadable(path)
    return set()


#: What a lookup answers: a direct import of the declaring file brings the
#: name; nothing that can reach the file does (the name means something
#: else); or something that may reach it cannot be followed.
PROVEN, OTHER, UNKNOWN = "proven", "other", "unknown"

#: Where a URI leads when it is not a file of the checkout.
_OUTSIDE = "outside"  # a library that cannot reach any checkout file
_UNKNOWN = "unknown"  # one that may, and cannot be followed


@dataclass(frozen=True)
class _Import:
    directive: Node  # the `import_or_export` node, removed whole by the import pass
    uris: tuple[str | None, ...]  # the URI, then each configuration URI
    prefix: str | None
    deferred: bool
    show: frozenset[str] | None
    hide: frozenset[str]

    def brings(self, name: str) -> bool:
        return name not in self.hide and (self.show is None or name in self.show)


def _imports(program: Node) -> list[_Import]:
    found: list[_Import] = []
    for child in program.named_children:
        if child.type != "import_or_export":
            continue
        spec = next((n for n in xk.walk(child) if n.type == "import_specification"), None)
        if spec is None:
            continue  # an export
        uris = tuple(
            dart_namespace.uri_text(n)
            for n in sorted(xk.walk(spec), key=lambda n: n.start_byte)
            if n.type == "uri"
        )
        prefix = None
        children = spec.children
        for index, token in enumerate(children[:-1]):
            if token.type == "as" and children[index + 1].type == "identifier":
                prefix = _text(children[index + 1])
        show: set[str] | None = None
        hide: set[str] = set()
        for combinator in (c for c in spec.named_children if c.type == "combinator"):
            listed = {_text(c) for c in combinator.named_children if c.type == "identifier"}
            if combinator.children and combinator.children[0].type == "show":
                show = listed if show is None else show & listed
            else:
                hide |= listed
        found.append(
            _Import(
                child,
                uris,
                prefix,
                any(c.type == "deferred" for c in spec.children),
                None if show is None else frozenset(show),
                frozenset(hide),
            )
        )
    return found


@dataclass(frozen=True)
class _Scope:
    """The imports and top-level names a file's lookups see: its library's."""

    library: Path
    imports: tuple[_Import, ...]
    #: Top-level names of the library file and every part; None if any of
    #: them cannot be read, which makes every unprefixed lookup unknown.
    own: frozenset[str] | None
    #: The library has parts: this file is one, or declares one.
    parts: bool


def _scope(me: Path, program: Node, root: Path) -> _Scope | None:
    """``me``'s scope, or None when it is a part whose library cannot be
    confirmed, or a library whose parts cannot all be located."""
    part_of = _part_of(program)
    library, library_program = me, program
    if part_of is not None:
        uri_node = next((c for c in part_of.named_children if c.type == "uri"), None)
        uri = None if uri_node is None else dart_namespace.uri_text(uri_node)
        target = None if uri is None else dart_namespace.locate(uri, me, root)
        library_program = None if target is None else dart_namespace.read(target)
        if library_program is None:
            return None
        library = target
    parts = _part_paths(library_program, library, root)
    if parts is None or (part_of is not None and me not in parts):
        return None
    return _Scope(
        library,
        tuple(_imports(library_program)),
        _own_names(library_program, parts),
        bool(parts),
    )


def _part_paths(program: Node, library: Path, root: Path) -> list[Path] | None:
    paths: list[Path] = []
    for child in program.named_children:
        if child.type != "part_directive":
            continue
        uri_node = next((c for c in child.named_children if c.type == "uri"), None)
        uri = None if uri_node is None else dart_namespace.uri_text(uri_node)
        target = None if uri is None else dart_namespace.locate(uri, library, root)
        if target is None:
            return None
        paths.append(target)
    return paths


def _own_names(program: Node, parts: list[Path]) -> frozenset[str] | None:
    names = dart_namespace.declared_names(program)
    if names is None:
        return None
    found = set(names.names)
    for part in parts:
        part_program = dart_namespace.read(part)
        part_names = None if part_program is None else dart_namespace.declared_names(part_program)
        if part_names is None:
            return None
        found |= part_names.names
    return frozenset(found)


def _checkout_packages(root: Path) -> frozenset[str] | None:
    """The ``name:`` of every pubspec the checkout holds (tracked or not,
    ignored ones aside); None when one cannot be read, since any
    ``package:`` URI might then be it."""
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others",
             "--exclude-standard", "--", ":(glob)**/pubspec.yaml"],
            capture_output=True, check=True,
        ).stdout.decode("utf-8", "replace").split("\0")
        homes = {(root / p).parent for p in listed if p}
    except (OSError, subprocess.CalledProcessError):
        homes = {p.parent for p in root.rglob("pubspec.yaml")}
    names: set[str] = set()
    for home in homes:
        name = dart_namespace.package_name(home)
        if name is None:
            return None
        names.add(name)
    return frozenset(names)


class _Targets:
    """Where each import URI of one library leads, memoised for one file."""

    def __init__(self, library: Path, root: Path, packages: frozenset[str] | None) -> None:
        self._library = library
        self._root = root
        self._packages = packages
        home = dart_namespace.package_root(library, root)
        self._own = None if home is None else dart_namespace.package_name(home)
        self._namespaces: dict[Path, dart_namespace.Namespace | None] = {}
        self._brings: dict[tuple[Path, str], bool] = {}

    def target(self, uri: str | None) -> Path | str:
        if uri is None:
            return _UNKNOWN
        if uri.startswith("dart:"):
            return _OUTSIDE
        if uri.startswith("package:"):
            name = uri[len("package:"):].partition("/")[0]
            if name != self._own:
                # Another package of the checkout is followed only when pub
                # provably resolves it there (see dart_namespace.path_package).
                found = dart_namespace.locate(uri, self._library, self._root)
                if found is not None:
                    return found
                if self._packages is None or name in self._packages:
                    return _UNKNOWN
                return _OUTSIDE
        elif ":" in uri.split("/", 1)[0]:
            return _UNKNOWN
        found = dart_namespace.locate(uri, self._library, self._root)
        return found if found is not None else _UNKNOWN

    def namespace(self, path: Path) -> dart_namespace.Namespace | None:
        if path not in self._namespaces:
            self._namespaces[path] = dart_namespace.library_names(path, self._root)
        return self._namespaces[path]

    def may_bring(self, path: Path, name: str) -> bool:
        """Whether the library at ``path`` may export top-level ``name``:
        from its namespace when that is known, else from its exports'
        combinators (:func:`dart_namespace.may_export`), which can rule a
        name out of a library re-exporting a package outside the checkout."""
        names = self.namespace(path)
        if names is not None:
            return name in names.names
        key = (path, name)
        if key not in self._brings:
            self._brings[key] = dart_namespace.may_export(path, self._root, name) is not False
        return self._brings[key]


def _lookup(scope: _Scope, targets: _Targets, name: str, prefix: str | None, declaring: Path) -> str:
    """What ``name`` (or ``prefix.name``) means in ``scope``, as far as the
    declaring file is concerned. A library outside the checkout that also
    brings it cannot win silently: two imports of different declarations of a
    name make its use a compile error."""
    if prefix is None:
        if scope.own is None:
            return UNKNOWN
        if name in scope.own:
            return OTHER
        if any(imp.prefix == name for imp in scope.imports):
            # `import 'x.dart' as Name` hides an imported `Name`: `Name.member`
            # then reads x's library, and a bare `Name` does not compile.
            return UNKNOWN
    direct = False
    for imp in scope.imports:
        if imp.prefix != prefix or not imp.brings(name):
            continue
        leads = [targets.target(uri) for uri in imp.uris]
        if not leads:
            return UNKNOWN
        if imp.deferred or len(leads) > 1:
            if any(lead != _OUTSIDE for lead in leads):
                return UNKNOWN
            continue
        lead = leads[0]
        if lead == _OUTSIDE:
            continue
        if lead == _UNKNOWN:
            return UNKNOWN
        if lead == declaring:
            direct = True
            continue
        if targets.may_bring(lead, name):
            return UNKNOWN
    return PROVEN if direct else OTHER


_READ_CALLEES = frozenset({"boolVariation"})
_COMMENTS = frozenset({"comment", "documentation_comment"})
#: Parents under which an identifier names a member after a dot, a cascade
#: target or a label: none of them looks the name up in scope.
_NOT_A_LOOKUP = frozenset({
    "unconditional_assignable_selector",
    "conditional_assignable_selector",
    "cascade_selector",
    "label",
})
_OCCURRENCES = frozenset({"identifier", "identifier_dollar_escaped"})
#: A dotted name outside an expression: a constant pattern's ``qualified``
#: (``case k.NAME:``), an annotation's ``scoped_identifier`` (``@k.NAME``).
_DOTTED = frozenset({"qualified", "scoped_identifier"})


_TYPEDEF_WORD = re.compile(r"(?<![\w$])typedef(?![\w$])")
_WORD = re.compile(r"[A-Za-z_$][\w$]*")


def _typedef_share(text: str) -> tuple[frozenset[str], bool]:
    program = dart_namespace.parse(text.encode("utf-8"))
    if program.has_error:
        # What it declares cannot be read off the tree. A typedef needs the
        # word, and its own name is spelled, so this is a superset of them.
        names = _WORD.findall(text) if _TYPEDEF_WORD.search(text) else ()
        return frozenset(names), False
    names = {
        _text(c)
        for alias in program.named_children
        if alias.type == "type_alias"
        for c in alias.named_children
        if c.type == "type_identifier"
    }
    return frozenset(names), True


def _typedef_names(shares, _incomplete: bool, unreadable: bool) -> frozenset[str] | None:
    if unreadable:
        return None
    return frozenset().union(*(share for _path, share in shares))


#: Every name a typedef in the checkout may declare (every type name in its
#: head, the safe direction), or None when a file could not be read: then any
#: qualifier may be one. A file that does not parse counts only for the names
#: it spells, and only when it spells ``typedef``.
_TYPEDEFS = xk.CheckoutIndex("Dart", (".dart",), _typedef_share, _typedef_names)


def _chain(head: Node) -> list[Node]:
    """``head`` and the identifier of every ``.name`` selector after it."""
    segments = [head]
    sibling = head.next_named_sibling
    while sibling is not None:
        if sibling.type in _COMMENTS:
            sibling = sibling.next_named_sibling
            continue
        if sibling.type != "selector":
            break
        member = next((c for c in sibling.named_children if c.type not in _COMMENTS), None)
        if member is None or member.type != "unconditional_assignable_selector":
            break
        name = next((c for c in member.named_children if c.type == "identifier"), None)
        if name is None:
            break
        segments.append(name)
        sibling = sibling.next_named_sibling
    return segments


def _head_of(member: Node) -> list[Node] | None:
    """The chain a member-position identifier ends, when every link before it
    is a plain ``.name``; None after a call, an index, ``this`` or ``?.``."""
    if member.parent is None or member.parent.type != "unconditional_assignable_selector":
        return None
    # The head is the nearest sibling before the selectors, never the
    # container's first child: in `final x = K.NAME` that is `x`.
    head = member.parent.parent
    while head is not None and (head.type == "selector" or head.type in _COMMENTS):
        head = head.prev_named_sibling
    if head is None or head.type != "identifier":
        return None
    chain = _chain(head)
    for index, segment in enumerate(chain):
        if segment.id == member.id:
            return chain[: index + 1]
    return None


def _null_aware_chain(member: Node) -> list[Node] | None:
    """The names from the head to ``member``, across ``.`` and ``?.``
    selectors; None after a call, an index or anything but a name."""
    segments = [member]
    link = member.parent.parent if member.parent is not None else None
    link = link.prev_named_sibling if link is not None else None
    while link is not None:
        if link.type in _COMMENTS:
            link = link.prev_named_sibling
            continue
        if link.type == "identifier":
            return [link] + segments
        if link.type != "selector":
            return None
        inner = next((c for c in link.named_children if c.type not in _COMMENTS), None)
        if inner is None or inner.type not in ("unconditional_assignable_selector", "conditional_assignable_selector"):
            return None
        name = next((c for c in inner.named_children if c.type == "identifier"), None)
        if name is None:
            return None
        segments.insert(0, name)
        link = link.prev_named_sibling
    return None


def _dotted_segments(node: Node) -> list[Node] | None:
    """Every name of a ``qualified``/``scoped_identifier``, in order; None
    if it holds anything else (a comment, say)."""
    segments: list[Node] = []
    for child in node.named_children:
        if child.type == "scoped_identifier":
            inner = _dotted_segments(child)
            if inner is None:
                return None
            segments.extend(inner)
        elif child.type in {"identifier", "type_identifier"}:
            segments.append(child)
        else:
            return None
    return segments


def _dotted_chain(member: Node) -> list[Node] | None:
    """The dotted name ``member`` ends, from its outermost holder; None when
    ``member`` is not its last name or the holder holds anything else."""
    holder = member.parent
    while holder.parent is not None and holder.parent.type in _DOTTED:
        holder = holder.parent
    segments = _dotted_segments(holder)
    if segments is None or segments[-1].id != member.id:
        return None
    return segments


def _is_dotted_head(node: Node) -> bool:
    """Whether ``node`` is the first name of a dotted pattern or annotation
    name: a lookup of that name, like the head of a ``.name`` chain."""
    holder = node.parent
    if holder is None or holder.type not in _DOTTED:
        return False
    while holder.parent is not None and holder.parent.type in _DOTTED:
        holder = holder.parent
    segments = _dotted_segments(holder)
    return segments is not None and len(segments) > 1 and segments[0].id == node.id


def _is_read(chain: list[Node], accessors: frozenset[str]) -> bool:
    """Whether ``chain`` is a whole argument in the key slot of a read the
    seeds match: the first argument (one comment before it at most) of
    ``recv.boolVariation(...)``, a bare ``boolVariation(...)``, or an
    accessor; never a ``?.`` or cascade call."""
    argument = chain[0].parent
    if argument is None or argument.type != "argument":
        return False
    if _chain(chain[0])[-1].id != chain[-1].id:
        return False  # `Owner.NAME.trim()`: the key is not the whole argument
    arguments = argument.parent
    if arguments is None or arguments.type != "arguments":
        return False
    named = arguments.named_children
    first = 1 if named and named[0].type in _COMMENTS else 0
    if len(named) <= first or named[first].id != argument.id:
        return False
    part = arguments.parent
    selector = part.parent if part is not None and part.type == "argument_part" else None
    if selector is None or selector.type != "selector" or selector.parent is None:
        return False
    previous = None
    for child in selector.parent.named_children:
        if child.id == selector.id:
            break
        if child.type not in _COMMENTS:
            previous = child
    if previous is None:
        return False
    callee = None
    if previous.type == "identifier":
        callee = previous
    elif previous.type == "selector":
        member = next((c for c in previous.named_children if c.type not in _COMMENTS), None)
        if member is not None and member.type == "unconditional_assignable_selector":
            callee = next((c for c in member.named_children if c.type == "identifier"), None)
    return callee is not None and (_text(callee) in _READ_CALLEES or _text(callee) in accessors)


def _in_import(node: Node) -> Node | None:
    """The ``import_specification`` or ``library_export`` holding ``node``."""
    current = node.parent
    while current is not None:
        if current.type in {"import_specification", "library_export"}:
            return current
        current = current.parent
    return None


#: Nodes whose name (their ``name`` field, else their first identifier)
#: introduces a binding, beyond the ones the in-file pass already knows.
_BINDERS = frozenset({
    "formal_parameter", "for_loop_parts", "type_parameter", "function_signature",
    "getter_signature", "setter_signature", "initialized_identifier",
    "static_final_declaration", "class_definition", "mixin_declaration",
    "enum_constant", "declared_identifier", "initialized_variable_definition",
    # `this.name` / `super.name`: names a field or a super parameter, never a
    # top-level lookup.
    "constructor_param", "super_formal_parameter",
})


def _is_binding(node: Node) -> bool:
    """Whether ``node`` declares its name rather than looking it up. Only the
    NAME of a declaration binds: an initializer's identifier is a use."""
    if key_const._dart_is_binding(node):
        return True
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "catch_parameters":
        return True
    if parent.type not in _BINDERS:
        return False
    name = parent.child_by_field_name("name") or next(
        (c for c in parent.named_children if c.type == "identifier"), None
    )
    return name is not None and name.id == node.id


class _Judgement:
    """One reader against one set of declarations."""

    def __init__(self, path, data, program, scope, targets, accessors, repo_dir):
        self.path = path
        self.data = data
        self.source = data.decode("utf-8", "replace")
        self.program = program
        self.scope = scope
        self.targets = targets
        self.accessors = accessors
        self.repo_dir = repo_dir
        self.prefixes = {imp.prefix for imp in scope.imports if imp.prefix is not None}
        self.reads: list[xk.KeyReference] = []
        self.refused: list[xk.Refusal] = []
        #: Doc comments linking to an enum entry: listed, and void no read.
        self.linked: list[xk.Refusal] = []
        #: (engine owner text, member) of every read-position mention left
        #: unproven, for the clone check in :meth:`finish`.
        self.unproven: list[tuple[str | None, str, Node]] = []
        #: `show NAME` on an import of the declaring file, kept only if a read
        #: of NAME is proven.
        self.shown: list[tuple[xk.KeyDeclaration, Node]] = []
        #: Each name a proven route relies on, and the entries read through it
        #: (``""`` for a constant), so a refusal of it names what it keeps.
        self.relied: dict[str, set[str]] = {}
        self.reachable: set[xk.KeyDeclaration] = set()
        self._occurrences: dict[str, list[Node]] = {}
        self._memo: dict[tuple, str] = {}

    def occurrences(self, name: str) -> list[Node]:
        if name not in self._occurrences:
            self._occurrences[name] = [
                n for n in xk.walk(self.program) if n.type in _OCCURRENCES and _text(n) == name
            ]
        return self._occurrences[name]

    def lookup(self, decl, name, prefix) -> str:
        key = (decl.path, name, prefix)
        if key not in self._memo:
            self._memo[key] = _lookup(self.scope, self.targets, name, prefix, Path(decl.path))
        return self._memo[key]

    def refuse(self, node, reason, decl=None):
        entry = decl.entry if decl is not None else ""
        self.refused.append(xk.refusal(self.path, node, reason, self.source, entry))

    # -- the mentions of one declaration --------------------------------

    def judge(self, decl: xk.KeyDeclaration) -> None:
        for node in self.occurrences(decl.name):
            parent = node.parent
            if parent is not None and parent.type == "label":
                continue
            if decl.kind == xk.ENUM_ENTRY and parent is not None and parent.type == "dot_shorthand":
                # `.newCheckout` reaches the entry wherever the context type is
                # the enum, which no import tells.
                self.reachable.add(decl)
                self.refuse(node, xk.UNSUPPORTED_FORM, decl)
                continue
            holder = _in_import(node)
            if holder is not None:
                self.combinator(decl, node, holder)
                continue
            if node.type == "identifier_dollar_escaped" or (
                parent is not None and parent.type not in _NOT_A_LOOKUP and _is_binding(node)
            ):
                if decl.owner is None and self.lookup(decl, decl.name, None) != OTHER:
                    self.reachable.add(decl)
                    reason = xk.REBOUND if node.type == "identifier" else xk.NOT_A_READ
                    self.refuse(node, reason, decl)
                continue
            if parent is not None and parent.type in _NOT_A_LOOKUP:
                chain = _head_of(node)
                if chain is not None:
                    self.chain(decl, chain)
                elif parent.type == "conditional_assignable_selector":
                    self.null_aware(decl, node)
                continue
            if parent is not None and parent.type in _DOTTED and not _is_dotted_head(node):
                chain = _dotted_chain(node)
                if chain is None:
                    self.reachable.add(decl)
                    self.refuse(node, xk.UNSUPPORTED_FORM, decl)
                else:
                    self.chain(decl, chain)
                continue
            self.chain(decl, [node])
        self.doc_comments(decl)

    def null_aware(self, decl, node) -> None:
        """``Owner?.NAME`` or ``p.Owner?.NAME``: still a read of the
        declaration, which no rule folds, so a route reaching it refuses."""
        segments = _null_aware_chain(node)
        if segments is None or decl.owner is None or len(segments) not in (2, 3):
            return
        texts = [_text(s) for s in segments]
        prefix = texts[0] if len(segments) == 3 else None
        if prefix is not None and prefix not in self.prefixes:
            return  # `obj.Owner?.NAME`: a member of an instance
        if texts[-2] != decl.owner:
            typedefs = _TYPEDEFS(self.repo_dir)
            if not (len(segments) == 2 and texts[0] in self.prefixes) and (
                typedefs is None or texts[-2] in typedefs
            ):
                self.reachable.add(decl)
                self.refuse(node, xk.UNSUPPORTED_FORM, decl)
            return
        if self.lookup(decl, decl.owner, prefix) != OTHER:
            self.reachable.add(decl)
            self.refuse(node, xk.UNSUPPORTED_FORM, decl)

    def combinator(self, decl, node, holder) -> None:
        if decl.owner is not None or node.parent is None or node.parent.type != "combinator":
            return
        if holder.type == "library_export":
            self.refuse(node, xk.NOT_A_READ, decl)
            return
        directive = holder.parent.parent if holder.parent is not None else None
        imp = next(
            (i for i in self.scope.imports if directive is not None and i.directive.id == directive.id),
            None,
        )
        if imp is None:
            return
        declaring = Path(decl.path)
        leads = [self.targets.target(uri) for uri in imp.uris]
        if leads == [declaring]:
            keyword = node.parent.children[0].type if node.parent.children else ""
            if keyword == "hide":
                self.refuse(node, xk.NOT_A_READ, decl)
            elif keyword == "show":
                self.shown.append((decl, node))
            return
        # Through a barrel, another package or a conditional import: once the
        # declaration goes, a combinator naming it is `undefined_hidden_name`
        # or `undefined_shown_name`, unless nothing it leads to can hold it.
        for lead in leads:
            if lead == _OUTSIDE:
                continue
            names = None if not isinstance(lead, Path) or lead == declaring else self.targets.namespace(lead)
            if names is None or decl.name in names.names:
                self.reachable.add(decl)
                self.refuse(node, xk.NOT_A_READ, decl)
                return

    def chain(self, decl, chain: list[Node]) -> None:
        if decl.kind == xk.ENUM_ENTRY:
            self.entry_chain(decl, chain)
            return
        texts = [_text(s) for s in chain]
        route = None
        if decl.owner is None:
            if len(chain) == 1:
                route = (decl.name, None, None)
            elif len(chain) == 2:
                route = (decl.name, texts[0], texts[0])
        elif texts[-1] == decl.name and len(chain) in (2, 3):
            owner_text = ".".join(texts[:-1])
            prefix = texts[0] if len(chain) == 3 else None
            if len(chain) == 3 and prefix not in self.prefixes:
                return  # `obj.Owner.NAME`: a member of an instance
            if texts[-2] == decl.owner:
                route = (decl.owner, prefix, owner_text)
            elif len(chain) == 2 and texts[0] in self.prefixes:
                return  # `p.NAME`: a top-level of p's library, not this static
            else:
                typedefs = _TYPEDEFS(self.repo_dir)
                if typedefs is None or texts[-2] in typedefs:
                    self.reachable.add(decl)
                    self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
                return
        if route is None:
            return
        name, prefix, owner_text = route
        answer = self.lookup(decl, name, prefix)
        read = _is_read(chain, self.accessors)
        if answer == OTHER:
            if read:
                self.unproven.append((self.engine_owner(chain), decl.name, chain[-1]))
            return
        self.reachable.add(decl)
        if answer == UNKNOWN:
            self.refuse(chain[-1], xk.IMPORT_UNRESOLVED, decl)
            return
        if not read:
            self.refuse(chain[-1], xk.NOT_A_READ, decl)
            return
        argument = chain[0].parent
        if _text(argument) != ".".join(texts):
            self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
            return
        if self.targets.namespace(Path(decl.path)) is None:
            # The import pass could not tell whether the fold strands the
            # import, and an unused import fails analysis.
            self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
            return
        self.reads.append(xk.KeyReference(self.path, owner_text, decl.name))
        if prefix is not None:
            self.relied.setdefault(prefix, set()).add(decl.entry)
        if decl.owner is not None:
            self.relied.setdefault(decl.owner, set()).add(decl.entry)

    def entry_chain(self, decl, chain: list[Node]) -> None:
        """``Owner.X`` or ``p.Owner.X`` naming an enum entry: proven only as
        the whole key argument followed by one of the entry's accessors."""
        texts = [_text(s) for s in chain]
        if texts[-1] != decl.name or len(chain) not in (2, 3):
            return
        prefix = texts[0] if len(chain) == 3 else None
        if prefix is not None and prefix not in self.prefixes:
            return  # `obj.Owner.X`: a member of an instance
        if texts[-2] != decl.owner:
            if len(chain) == 2 and texts[0] in self.prefixes:
                return  # `p.X`: a top-level name of p's library
            typedefs = _TYPEDEFS(self.repo_dir)
            if typedefs is None or texts[-2] in typedefs:
                self.reachable.add(decl)
                self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
            return
        owner_text = ".".join(texts[:-1])
        accessor, tail = self.accessor_after(chain)
        read = tail is not None and _is_read(chain + [tail], self.accessors)
        answer = self.lookup(decl, decl.owner, prefix)
        if answer == OTHER:
            if read:
                self.unproven.append((owner_text, decl.name, chain[-1]))
            return
        self.reachable.add(decl)
        if answer == UNKNOWN:
            self.refuse(chain[-1], xk.IMPORT_UNRESOLVED, decl)
            return
        if accessor is None:
            provider = self.provider_read(decl, chain) if decl.whole_key else None
            if provider is not None:
                if self.targets.namespace(Path(decl.path)) is None:
                    self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
                    return
                library = dart_entry_accessors.provider_binding(self.repo_dir, provider).library
                if self.targets.namespace(Path(library)) is None:
                    # The fold may strand the provider library's import, and
                    # an import the run cannot judge would stay unused.
                    self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
                    return
                self.reads.append(
                    xk.KeyReference(self.path, owner_text, decl.name, "", decl, provider, library)
                )
                if prefix is not None:
                    self.relied.setdefault(prefix, set()).add(decl.entry)
                self.relied.setdefault(decl.owner, set()).add(decl.entry)
                return
            if decl.whole_key and self.whole_read(decl, chain):
                if _text(chain[0].parent) != ".".join(texts):
                    self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
                    return
                if self.targets.namespace(Path(decl.path)) is None:
                    self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
                    return
                self.reads.append(xk.KeyReference(self.path, owner_text, decl.name, "", decl))
                if prefix is not None:
                    self.relied.setdefault(prefix, set()).add(decl.entry)
                self.relied.setdefault(decl.owner, set()).add(decl.entry)
                return
            self.refuse(chain[-1], xk.NOT_A_READ, decl)  # the entry itself
            return
        if accessor not in decl.accessors:
            self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)  # `.name`, `.index`, another member
            return
        if not read:
            self.refuse(chain[-1], xk.NOT_A_READ, decl)
            return
        if _text(chain[0].parent) != ".".join(texts) + "." + accessor:
            # A spelling the engine clone would match but the proof did not see.
            self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
            return
        if self.targets.namespace(Path(decl.path)) is None:
            self.refuse(chain[-1], xk.UNSUPPORTED_FORM, decl)
            return
        self.reads.append(xk.KeyReference(self.path, owner_text, decl.name, accessor, decl))
        if prefix is not None:
            self.relied.setdefault(prefix, set()).add(decl.entry)
        self.relied.setdefault(decl.owner, set()).add(decl.entry)

    def provider_read(self, decl, chain: list[Node]) -> str | None:
        """``ref.watch(provider(Owner.X))`` or ``ref.read(...)``: the entry,
        alone and spelled exactly, as the only argument of a configured
        generated provider called bare, itself the only argument of
        ``watch``/``read`` on a receiver proven to be riverpod's, with nothing
        after the call. The provider's name of a proven read, else None."""
        argument = chain[0].parent
        if argument is None or argument.type != "argument" or _text(argument) != ".".join(_text(s) for s in chain):
            return None
        call = _sole_call(argument)
        if call is None:
            return None
        callee = call.prev_named_sibling
        if callee is None or callee.type != "identifier":
            return None
        provider = _text(callee)
        if provider not in _whole_entry_accessors(self.accessors):
            return None
        holder = callee.parent
        if holder is None or holder.type != "argument" or [c.id for c in holder.named_children] != [callee.id, call.id]:
            return None
        outer = _sole_call(holder)
        if outer is None:
            return None
        following = outer.next_named_sibling
        if following is not None and (following.type == "selector" or following.type in _COMMENTS):
            return None  # `ref.watch(p(x)).f`, `ref.watch(p(x))!`
        verb = outer.prev_named_sibling
        member = None if verb is None or verb.type != "selector" else _named_only(verb)
        if member is None or member.type != "unconditional_assignable_selector" or _text(member) not in (".watch", ".read"):
            return None
        receiver = verb.prev_named_sibling
        if receiver is None or receiver.type != "identifier":
            return None
        binding = dart_entry_accessors.provider_binding(self.repo_dir, provider)
        if binding is None or not self.riverpod_receiver(receiver):
            return None
        if any(dart_entry_accessors.declares(n) for n in self.occurrences(provider)):
            return None  # a local or member of the provider's name may be what the call reaches
        if self.lookup_provider(provider, Path(binding.library)) != PROVEN:
            return None
        spec = dart_entry_accessors.entry_spec(decl.owner, decl.name, decl.accessors)
        if not dart_entry_accessors.provider_proves(self.repo_dir, provider, spec, self.accessors):
            return None
        return provider

    def lookup_provider(self, name: str, library: Path) -> str:
        key = (str(library), name, None)
        if key not in self._memo:
            self._memo[key] = _lookup(self.scope, self.targets, name, None, library.resolve())
        return self._memo[key]

    def riverpod_receiver(self, receiver: Node) -> bool:
        """See :func:`ref_receiver`."""
        return ref_receiver(self.path, receiver, self.repo_dir, self.occurrences)

    def whole_read(self, decl, chain: list[Node]) -> bool:
        """``recv.accessor(Owner.X)``: the entry, alone, as the only argument
        of a configured accessor called on a receiver, which is proven to
        read the entry's flag. A bare call is not judged: a local or a
        parameter of the accessor's name could be what it calls."""
        if not _is_read(chain, self.accessors):
            return False
        arguments = chain[0].parent.parent
        if len([c for c in arguments.named_children if c.type not in _COMMENTS]) != 1:
            return False
        selector = arguments.parent.parent
        previous = selector.prev_named_sibling
        while previous is not None and previous.type in _COMMENTS:
            previous = previous.prev_named_sibling
        if previous is None or previous.type != "selector":
            return False
        member = next((c for c in previous.named_children if c.type not in _COMMENTS), None)
        if member is None or member.type != "unconditional_assignable_selector" or member.children[0].type != ".":
            return False
        callee = next((c for c in member.named_children if c.type == "identifier"), None)
        if callee is None or _text(callee) not in _whole_entry_accessors(self.accessors):
            return False
        spec = dart_entry_accessors.entry_spec(decl.owner, decl.name, decl.accessors)
        return dart_entry_accessors.proves(self.repo_dir, _text(callee), spec, self.accessors)

    @staticmethod
    def accessor_after(chain: list[Node]) -> tuple[str | None, Node | None]:
        """The member read off the entry (``key``, or ``m()`` when called) and
        its name node; ``(None, None)`` when nothing follows the entry."""
        full = _chain(chain[0])
        index = next((i for i, s in enumerate(full) if s.id == chain[-1].id), None)
        if index is None or index + 1 >= len(full):
            return None, None
        name = full[index + 1]
        selector = name.parent.parent if name.parent is not None else None
        following = selector.next_named_sibling if selector is not None else None
        while following is not None and following.type in _COMMENTS:
            following = following.next_named_sibling
        called = (
            following is not None
            and following.type == "selector"
            and any(c.type == "argument_part" for c in following.named_children)
        )
        return _text(name) + ("()" if called else ""), name

    def engine_owner(self, chain: list[Node]) -> str | None:
        if len(chain) < 2:
            return None
        argument = chain[0].parent
        return self.data[argument.start_byte:chain[-2].end_byte].decode("utf-8", "replace")

    def doc_comments(self, decl) -> None:
        """A doc comment linking to ``decl``. The link still resolves when the
        run leaves the declaration, which it always does for an enum entry; any
        other declaration may be deleted, so the comment refuses its reads."""
        if decl not in self.reachable and not self.reads:
            return
        pattern = re.compile(r"\[(?:[A-Za-z_$][\w$]*\.){0,2}%s\]" % re.escape(decl.name))
        for node in xk.walk(self.program):
            if node.type in _COMMENTS and _text(node).startswith(("///", "/**")):
                links = [m.start() for m in pattern.finditer(_text(node))]
                if links and decl.kind != xk.ENUM_ENTRY:
                    self.refuse(node, xk.NOT_A_READ, decl)
                elif links:
                    found = xk.refusal(self.path, node, xk.NOT_A_READ, self.source, decl.entry)
                    lines = _text(node).split("\n")
                    for row in sorted({_text(node).count("\n", 0, at) for at in links}):
                        # The line holding the link, not the `/**` above it.
                        text = lines[row].strip() if row else found.text
                        self.linked.append(replace(found, line=found.line + row, text=text, harmless=True))

    # -- the identifiers a proven route relies on ------------------------

    def eliminate(self) -> None:
        for name, entries in sorted(self.relied.items()):
            for node in self.occurrences(name):
                reason = self.lookup_use(node, name)
                if reason is not None:
                    for entry in sorted(entries):
                        self.refused.append(xk.refusal(self.path, node, reason, self.source, entry))

    def lookup_use(self, node, name) -> str | None:
        """None when an occurrence of a relied-on name looks nothing else up."""
        parent = node.parent
        if parent is None or parent.type in _NOT_A_LOOKUP:
            return None
        if _in_import(node) is not None:
            if parent.type == "combinator" or (parent.type == "import_specification" and name in self.prefixes):
                return None
            return xk.REBOUND
        if node.type == "identifier_dollar_escaped":
            return xk.NOT_A_READ
        if _is_binding(node):
            return xk.REBOUND
        if len(_chain(node)) < 2 and not _is_dotted_head(node):
            return xk.NOT_A_READ
        return None

    def finish(self) -> tuple[list[xk.KeyReference], list[xk.Refusal]]:
        for decl, node in self.shown:
            if not any(r.member == decl.name for r in self.reads):
                self.refuse(node, xk.NOT_A_READ)
        self.eliminate()
        # Defence in depth: a reader's clone rewrites every spelling of its
        # owner and member in the file, so an unproven read-position mention
        # with the same spelling would be folded too. No test reaches it: a
        # lookup answers once per file, and a second declaration of the name
        # that an import brings makes the lookup UNKNOWN, not OTHER.
        proven = {(r.owner, r.member) for r in self.reads}
        for owner, member, node in self.unproven:
            if (owner, member) in proven:
                self.refuse(node, xk.UNSUPPORTED_FORM)
        if self.refused:
            return [], self.refused + self.linked
        return list(dict.fromkeys(self.reads)), self.linked


def _named_without_comments(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type not in _COMMENTS]


def _named_only(node: Node) -> Node | None:
    """``node``'s one named child, when it has exactly one (comments count)."""
    named = node.named_children
    return named[0] if len(named) == 1 else None


def _sole_call(argument: Node) -> Node | None:
    """For the only argument of a call with no type arguments, the call's
    ``selector``; None for anything else (a second argument, a comment)."""
    arguments = argument.parent
    if arguments is None or arguments.type != "arguments" or len(arguments.named_children) != 1:
        return None
    part = arguments.parent
    if part is None or part.type != "argument_part" or len(part.named_children) != 1:
        return None
    selector = part.parent
    if selector is None or selector.type != "selector" or len(selector.named_children) != 1:
        return None
    return selector


def _enclosing_member(node: Node) -> tuple[Node | None, int]:
    """The member or top-level declaration ``node`` is in, as the
    ``function_body`` holding it, and the byte its signature starts at."""
    current = node
    while current.parent is not None and current.parent.type not in ("class_body", "program", "mixin_body", "extension_body", "enum_body"):
        current = current.parent
    if current.parent is None or current.type != "function_body":
        return None, 0
    signature = current.prev_named_sibling
    while signature is not None and signature.type in _COMMENTS:
        signature = signature.prev_named_sibling
    if signature is None:
        return None, 0
    return current, signature.start_byte


def _nearest_parameter(node: Node, name: str) -> Node | None:
    """The formal parameter named ``name`` of the nearest enclosing function,
    method or closure declaring one."""
    current = node.parent
    while current is not None:
        listing = None
        if current.type == "function_expression":
            listing = next((c for c in current.named_children if c.type == "formal_parameter_list"), None)
        elif current.type == "function_body":
            signature = current.prev_named_sibling
            while signature is not None and signature.type in _COMMENTS:
                signature = signature.prev_named_sibling
            if signature is not None and signature.type == "method_signature":
                signature = next((c for c in signature.named_children if c.type not in _COMMENTS), None)
            if signature is not None:
                listing = next((c for c in signature.named_children if c.type == "formal_parameter_list"), None)
        if listing is not None:
            direct = [
                c
                for item in listing.named_children
                for c in (item.named_children if item.type == "optional_formal_parameters" else [item])
            ]
            for parameter in direct:
                if parameter.type not in ("formal_parameter", "super_formal_parameter", "constructor_param"):
                    continue
                names = [c for c in xk.walk(parameter) if c.type == "identifier"]
                if names and _text(names[-1]) == name:
                    return parameter
        current = current.parent
    return None


def _walk_occurrences(program: Node):
    found: dict[str, list[Node]] = {}

    def occurrences(name: str) -> list[Node]:
        if name not in found:
            found[name] = [n for n in xk.walk(program) if n.type in _OCCURRENCES and _text(n) == name]
        return found[name]

    return occurrences


def _root_of(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def ref_receiver(path: str, receiver: Node, repo_dir: str, occurrences=None) -> bool:
    """Whether identifier ``receiver`` is statically riverpod's ``WidgetRef``
    or ``Ref``, by one of three routes:

    - the nearest enclosing parameter of its name, declared exactly with one
      of them;
    - the first parameter of a closure handed directly, as the first
      argument, to riverpod's ``Provider`` (or ``StateProvider``,
      ``FutureProvider``, ``StreamProvider``), bare or ``.autoDispose``,
      ``.family`` or both: riverpod passes it the ``Ref``. Untyped, or typed
      with a riverpod ``*Ref``;
    - with no such parameter, ``ref`` in an instance member of a class that
      directly ``extends ConsumerState<...>`` (no mixins, no member of the
      name), whose ``ref`` getter is a ``WidgetRef``, and no top-level ``ref``
      in its library or brought by an import (lexical lookup finds one before
      an inherited member; see :func:`_library_may_name`).

    No other declaration of the name may stand in the enclosing member (or
    closure), each type must come from a riverpod import, and nothing in the
    checkout may implement it (:func:`dart_entry_accessors.riverpod_closed`)."""
    if not dart_entry_accessors.riverpod_closed(repo_dir):
        return False
    if occurrences is None:
        occurrences = _walk_occurrences(_root_of(receiver))
    name = _text(receiver)
    parameter = _nearest_parameter(receiver, name)
    if parameter is not None:
        closure = _provider_closure(path, parameter, repo_dir, occurrences)
        if closure is not None:
            start, end = closure.start_byte, closure.end_byte
        else:
            member, start = _enclosing_member(receiver)
            if member is None:
                return False
            end = member.end_byte
        declared = [n for n in occurrences(name) if start <= n.start_byte < end and dart_entry_accessors.declares(n)]
        kinds = [c for c in parameter.named_children if c.type not in ("final_builtin", *_COMMENTS)]
        if not kinds or kinds[-1].type != "identifier" or [n.id for n in declared] != [kinds[-1].id]:
            return False
        if closure is not None:
            if len(kinds) == 1:
                return True  # riverpod's own `Ref`, inferred
            kind = _text(kinds[0])
            return (
                kinds[0].type == "type_identifier"
                and kind.endswith("Ref")
                and (len(kinds) == 2 or (len(kinds) == 3 and kinds[1].type == "type_arguments"))
                and riverpod_type_imported(path, kind, repo_dir)
            )
        if len(kinds) != 2 or kinds[0].type != "type_identifier":
            return False
        kind = _text(kinds[0])
        return kind in dart_entry_accessors.RIVERPOD_REFS and riverpod_type_imported(path, kind, repo_dir)
    member, start = _enclosing_member(receiver)
    if member is None:
        return False
    declared = [n for n in occurrences(name) if start <= n.start_byte < member.end_byte and dart_entry_accessors.declares(n)]
    if declared or name != "ref":
        return False
    body = member.parent
    holder = body.parent if body is not None and body.type == "class_body" else None
    if holder is None or holder.type != "class_definition":
        return False
    signature = member.prev_named_sibling
    while signature is not None and signature.type in _COMMENTS:
        signature = signature.prev_named_sibling
    if signature is None or signature.type != "method_signature" or any(c.type == "static" for c in signature.children):
        return False
    inner = _named_only(signature)
    if inner is None or inner.type not in ("function_signature", "getter_signature", "setter_signature"):
        return False
    superclass = next((c for c in holder.named_children if c.type == "superclass"), None)
    if superclass is None or any(c.type == "mixins" for c in holder.named_children):
        return False
    parts = [c for c in _named_without_comments(superclass) if c.type != "mixins"]
    if len(parts) != 2 or parts[0].type != "type_identifier" or _text(parts[0]) != "ConsumerState" or parts[1].type != "type_arguments":
        return False
    for mixins in (c for c in superclass.named_children if c.type == "mixins"):
        if not _mixins_leave_ref(mixins, name, repo_dir):
            return False
    for node in occurrences(name):
        if body.start_byte <= node.start_byte < body.end_byte and dart_entry_accessors.declares(node):
            if not dart_entry_accessors.bare_only(node):
                return False  # a member `ref` of the class itself
    if _library_may_name(path, _root_of(receiver), name, repo_dir):
        return False
    return riverpod_type_imported(path, "ConsumerState", repo_dir)


def _mixins_leave_ref(mixins: Node, name: str, repo_dir: str) -> bool:
    """Whether no mixin of a ``with`` clause may declare a member ``name``
    (which would override the inherited getter): each spelled bare (type
    arguments allowed), and either declared nowhere in the checkout (outside
    code is taken not to declare one, as in :func:`_library_may_name`) or
    the checkout's one type of its name, a mixin declaring no such member
    (:func:`dart_entry_accessors.mixin_may_declare`)."""
    if any(not c.is_named and c.type not in ("with", ",") for c in mixins.children):
        return False  # `with p.M`: through a prefix
    listed = _named_without_comments(mixins)
    for index, node in enumerate(listed):
        if node.type == "type_arguments":
            if index == 0 or listed[index - 1].type != "type_identifier":
                return False
            continue
        if node.type != "type_identifier" or dart_entry_accessors.mixin_may_declare(repo_dir, _text(node), name):
            return False
    return bool(listed)


def _library_may_name(path: str, program: Node, name: str, repo_dir: str) -> bool:
    """Whether a top-level ``name`` may be in the library scope of ``path``:
    declared by the library or one of its parts, or brought by an unprefixed
    import of a checkout library whose namespace has it or is unknown
    (:meth:`_Targets.may_bring`). A ``dart:`` library or a package outside the
    checkout is taken not to bring it: a published package exporting a
    top-level ``ref`` would shadow ``ConsumerState.ref`` for every riverpod
    user importing it, the stated residual of this trust (the same one the
    constant lookup places in code outside the checkout)."""
    memo = source_index.transform_memo("dart_library_names")
    key = (str(Path(path).resolve()), name)
    if memo is not None and key in memo:
        return memo[key]
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    scope = _scope(Path(path).resolve(), program, root)
    answer = True
    if scope is not None and scope.own is not None and name not in scope.own:
        targets = _Targets(scope.library, root, _checkout_packages(root))
        answer = False
        for imp in scope.imports:
            if imp.prefix == name or (imp.prefix is None and imp.brings(name) and not imp.uris):
                answer = True
                break
            if imp.prefix is not None or not imp.brings(name):
                continue
            leads = [targets.target(uri) for uri in imp.uris]
            if any(lead != _OUTSIDE and (not isinstance(lead, Path) or targets.may_bring(lead, name)) for lead in leads):
                answer = True
                break
    if memo is not None:
        memo[key] = answer
    return answer


#: Riverpod's provider classes whose constructor hands a closure the ``Ref``.
_PROVIDER_CLASSES = frozenset({"Provider", "StateProvider", "FutureProvider", "StreamProvider"})
_PROVIDER_MODIFIERS = frozenset({(), ("autoDispose",), ("family",), ("autoDispose", "family")})


def _provider_closure(path: str, parameter: Node, repo_dir: str, occurrences) -> Node | None:
    """The closure whose FIRST parameter ``parameter`` is, when it is handed
    directly, as the first argument, to a riverpod provider constructor
    (``Provider(...)``, ``Provider.autoDispose<T>(...)``,
    ``FutureProvider.autoDispose.family<T, A>(...)``): the name bound by a
    riverpod import, declared nowhere in the file.

    ``Provider.autoDispose<void>((ref) {...})`` with one type argument and
    one argument parses, in this grammar, as ``(A < T) > (closure)``; in Dart
    that relational reading would compare a ``bool`` with ``>``, which does
    not compile, so the shape is read as the generic call it is."""
    listing = parameter.parent
    if listing is None or listing.type != "formal_parameter_list":
        return None
    listed = _named_without_comments(listing)
    if not listed or listed[0].id != parameter.id:
        return None
    closure = listing.parent
    holder = None if closure is None or closure.type != "function_expression" else closure.parent
    if holder is None or [c.id for c in _named_without_comments(holder)] != [closure.id]:
        return None
    if holder.type == "argument":
        arguments = holder.parent
        if arguments is None or arguments.type != "arguments":
            return None
        given = _named_without_comments(arguments)
        if not given or given[0].id != holder.id:
            return None
        part = arguments.parent
        call = None if part is None or part.type != "argument_part" else part.parent
        if call is None or call.type != "selector":
            return None
        chain: list[Node] = []
        head = call.prev_named_sibling
        while head is not None and head.type == "selector":
            chain.insert(0, head)
            head = head.prev_named_sibling
    elif holder.type == "parenthesized_expression":
        outer = holder.parent
        parts = [] if outer is None or outer.type != "relational_expression" else _named_without_comments(outer)
        if len(parts) != 3 or parts[2].id != holder.id or parts[0].type != "relational_expression":
            return None
        if parts[1].type != "relational_operator" or _text(parts[1]) != ">":
            return None
        inner = _named_without_comments(parts[0])
        if len(inner) < 3 or inner[-2].type != "relational_operator" or _text(inner[-2]) != "<":
            return None
        if inner[-1].type not in ("identifier", "type_identifier", "void_type"):
            return None
        head, chain = inner[0], inner[1:-2]
        if any(c.type != "selector" for c in chain):
            return None
    else:
        return None
    if head is None or head.type != "identifier" or _text(head) not in _PROVIDER_CLASSES:
        return None
    if head.parent is None or head.parent.type in _NOT_A_LOOKUP:
        return None
    before = head.prev_named_sibling
    if before is not None and before.type in ("selector", *_COMMENTS):
        return None
    modifiers: list[str] = []
    for selector in chain:
        member = _named_only(selector)
        if member is None or member.type != "unconditional_assignable_selector":
            return None
        modifiers.append(_text(member).lstrip("."))
    if tuple(modifiers) not in _PROVIDER_MODIFIERS:
        return None
    kind = _text(head)
    if any(dart_entry_accessors.declares(n) for n in occurrences(kind)):
        return None
    if not riverpod_type_imported(path, kind, repo_dir):
        return None
    return closure


#: The members of a ``WidgetRef``/``Ref``/``ProviderContainer`` that only read
#: the provider handed to them.
_READ_MEMBERS = frozenset({".watch", ".read", ".listen"})


def riverpod_read_use(path: str, node: Node, repo_dir: str, *, family: bool) -> bool:
    """Whether the spelling ``node`` of a generated provider only reads it:
    for a family (``family``), ``P(<one argument>)``; for another provider,
    ``Q`` or ``Q.notifier``; either one, with nothing after it, the first
    argument of ``watch``/``read`` (its only one) or ``listen`` (then with
    exactly one more, the callback) on a receiver proven riverpod's: a
    ``WidgetRef``/``Ref`` (:func:`ref_receiver`), its ``.container``, or a
    ``ProviderContainer`` local. Overrides come only from ``.override*`` on
    the provider or on its family's call; a value handed only to those
    members can reach none."""
    argument = node.parent
    if argument is None or argument.type != "argument":
        return False
    named = _named_without_comments(argument)
    if not named or named[0].id != node.id:
        return False
    rest = named[1:]
    if family:
        if len(rest) != 1 or rest[0].type != "selector":
            return False
        part = _named_only(rest[0])
        given = None if part is None or part.type != "argument_part" else _named_only(part)
        if given is None or given.type != "arguments":
            return False
        listed = _named_without_comments(given)
        if len(listed) != 1 or listed[0].type != "argument" or len(given.named_children) != 1:
            return False
    elif rest:
        member = _named_only(rest[0]) if len(rest) == 1 and rest[0].type == "selector" else None
        if member is None or member.type != "unconditional_assignable_selector" or _text(member) != ".notifier":
            return False
    arguments = argument.parent
    if arguments is None or arguments.type != "arguments":
        return False
    listed = _named_without_comments(arguments)
    if not listed or listed[0].id != argument.id or len(arguments.named_children) != len(listed):
        return False
    part = arguments.parent
    if part is None or part.type != "argument_part" or _named_only(part) is None:
        return False
    call = part.parent
    verb = None if call is None or call.type != "selector" else call.prev_named_sibling
    member = None if verb is None or verb.type != "selector" else _named_only(verb)
    if member is None or member.type != "unconditional_assignable_selector" or _text(member) not in _READ_MEMBERS:
        return False
    if len(listed) != (2 if _text(member) == ".listen" else 1) or any(a.type != "argument" for a in listed):
        return False
    receiver = verb.prev_named_sibling
    if receiver is not None and receiver.type == "selector":
        member = _named_only(receiver)
        if member is not None and member.type == "argument_part":
            return _scope_container(path, receiver, repo_dir)
        if member is None or member.type != "unconditional_assignable_selector" or _text(member) != ".container":
            return False
        receiver = receiver.prev_named_sibling
        return receiver is not None and receiver.type == "identifier" and ref_receiver(path, receiver, repo_dir)
    if receiver is None or receiver.type != "identifier":
        return False
    return ref_receiver(path, receiver, repo_dir) or _container_local(path, receiver, repo_dir)


def _scope_container(path: str, call: Node, repo_dir: str) -> bool:
    """Whether selector ``call`` ends ``ProviderScope.containerOf(x)`` or
    ``ProviderScope.containerOf(x, listen: false)``: riverpod's container,
    with ``ProviderScope`` bound by a riverpod import, declared nowhere in
    the file and no checkout type of the name."""
    part = _named_only(call)
    arguments = None if part is None else _named_only(part)
    if arguments is None or arguments.type != "arguments":
        return False
    listed = _named_without_comments(arguments)
    if len(arguments.named_children) != len(listed) or not listed or listed[0].type != "argument":
        return False
    if len(listed) == 2:
        named = _named_without_comments(listed[1])
        label = None if listed[1].type != "named_argument" or len(named) != 2 else _named_only(named[0])
        if label is None or _text(label) != "listen" or named[1].type != "false":
            return False
    elif len(listed) != 1:
        return False
    member_selector = call.prev_named_sibling
    member = None if member_selector is None or member_selector.type != "selector" else _named_only(member_selector)
    if member is None or member.type != "unconditional_assignable_selector" or _text(member) != ".containerOf":
        return False
    head = member_selector.prev_named_sibling
    if head is None or head.type != "identifier" or _text(head) != "ProviderScope":
        return False
    if head.parent is None or head.parent.type in _NOT_A_LOOKUP:
        return False
    before = head.prev_named_sibling
    if before is not None and before.type in ("selector", *_COMMENTS):
        return False
    occurrences = _walk_occurrences(_root_of(head))
    if any(dart_entry_accessors.declares(n) for n in occurrences("ProviderScope")):
        return False
    return dart_entry_accessors.riverpod_scope_closed(repo_dir) and riverpod_type_imported(path, "ProviderScope", repo_dir)


def _container_local(path: str, receiver: Node, repo_dir: str) -> bool:
    """Whether identifier ``receiver`` is a parameter or local of its member
    declared exactly ``ProviderContainer``, riverpod's by its import, with no
    other declaration of its name in the member and no checkout type of that
    name or implementing it."""
    if not dart_entry_accessors.riverpod_container_closed(repo_dir):
        return False
    occurrences = _walk_occurrences(_root_of(receiver))
    name = _text(receiver)
    member, start = _enclosing_member(receiver)
    if member is None:
        return False
    declared = [n for n in occurrences(name) if start <= n.start_byte < member.end_byte and dart_entry_accessors.declares(n)]
    if len(declared) != 1:
        return False
    found = declared[0]
    kind = found.prev_named_sibling
    holder = found.parent
    if holder is None or holder.type not in ("formal_parameter", "initialized_variable_definition"):
        return False
    if holder.type == "formal_parameter":
        parameter = _nearest_parameter(receiver, name)
        kinds = [] if parameter is None else [c for c in parameter.named_children if c.type not in ("final_builtin", *_COMMENTS)]
        if parameter is None or parameter.id != holder.id or len(kinds) != 2:
            return False
    if kind is None or kind.type != "type_identifier" or _text(kind) != "ProviderContainer":
        return False
    return riverpod_type_imported(path, "ProviderContainer", repo_dir)


def riverpod_type_imported(path: str, name: str, repo_dir: str) -> bool:
    """Whether type ``name`` in ``path`` is riverpod's by its imports: the
    library declares no such name, an unprefixed, immediate import of a
    riverpod package (outside the checkout) brings it, and no import of a
    checkout library may bring one too (two libraries outside it bringing
    different ones would make every use ambiguous, a compile error)."""
    memo = source_index.transform_memo("dart_riverpod_imports")
    key = (str(Path(path).resolve()), name)
    if memo is not None and key in memo:
        return memo[key]
    answer = _riverpod_type_imported(Path(path).resolve(), name, repo_dir)
    if memo is not None:
        memo[key] = answer
    return answer


def _riverpod_type_imported(me: Path, name: str, repo_dir: str) -> bool:
    program = dart_namespace.read(me)
    if program is None:
        return False
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    scope = _scope(me, program, root)
    if scope is None or scope.own is None or name in scope.own:
        return False
    targets = _Targets(scope.library, root, _checkout_packages(root))
    riverpod = False
    for imp in scope.imports:
        if imp.prefix is not None or not imp.brings(name):
            continue
        leads = [targets.target(uri) for uri in imp.uris]
        uri = imp.uris[0] if imp.uris else None
        package = uri[len("package:"):].partition("/")[0] if uri and uri.startswith("package:") else None
        if package in dart_entry_accessors.RIVERPOD_PACKAGES and not imp.deferred and leads == [_OUTSIDE]:
            riverpod = True
            continue
        for lead in leads:
            if lead == _OUTSIDE:
                continue
            if not isinstance(lead, Path) or targets.may_bring(lead, name):
                return False
    return riverpod


def references(path, source, declarations, accessors, repo_dir):
    """The proven reads of ``declarations`` in ``path``, and its refusals.

    A file with any refusal yields no reads: what it cannot prove keeps the
    declaration, and a reader left holding an unproven mention could not be
    told apart from one the rules missed.
    """
    data = source.encode("utf-8")
    program = dart_namespace.parse(data)
    if program.has_error:
        return [], _whole_file(path, source, declarations)
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    me = Path(path).resolve()
    scope = _scope(me, program, root)
    if scope is None:
        return [], _whole_file(path, source, declarations)
    own = [d for d in declarations if Path(d.path).resolve() == scope.library]
    if own and xk.mention_pattern({d.name for d in own}).search(source):
        # A part of the declaring library sees the constant with no import
        # at all, and nothing here folds it: deleting would break the part.
        return [], _whole_file(path, source, declarations)
    targets = _Targets(scope.library, root, _checkout_packages(root))
    judgement = _Judgement(path, data, program, scope, targets, accessors, repo_dir)
    for decl in declarations:
        judgement.judge(decl)
    if me == scope.library and scope.parts:
        # `show NAME` for a read in a part: the stranded-import pass trims it.
        judgement.shown = [
            (decl, node)
            for decl, node in judgement.shown
            if not _a_part_reads(scope, root, decl, declarations, accessors, repo_dir)
        ]
    reads, refused = judgement.finish()
    if scope.parts and (reads or refused) and not _parts_silent(me, scope, root, Path(repo_dir).resolve(), declarations):
        # Another file of the library may read through the same imports, or
        # hold what keeps the declaration: refused whole.
        return [], _whole_file(path, source, declarations)
    return reads, refused


def _a_part_reads(scope: _Scope, root: Path, decl, declarations, accessors, repo_dir) -> bool:
    """Whether a part of ``scope``'s library holds a proven read of ``decl``."""
    library = dart_namespace.read(scope.library)
    for part in (library is not None and _part_paths(library, scope.library, root)) or ():
        try:
            text = part.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        reads, _ = references(str(part), text, declarations, accessors, repo_dir)
        if any(r.member == decl.name for r in reads):
            return True
    return False


def _without_import_combinators(path: Path) -> str:
    """The text of the library at ``path`` with each import's ``show`` and
    ``hide`` blanked: they read nothing, and the stranded-import pass edits
    them. Raises as ``read_bytes`` does."""
    data = bytearray(path.read_bytes())
    for node in xk.walk(dart_namespace.parse(bytes(data))):
        if node.type != "combinator":
            continue
        held = _in_import(node)
        if held is not None and held.type == "import_specification":
            data[node.start_byte : node.end_byte] = b" " * (node.end_byte - node.start_byte)
    return data.decode("utf-8")


def _parts_silent(me: Path, scope: _Scope, root: Path, within: Path, declarations) -> bool:
    """Whether ``me`` is the only file of its library, part or the library
    itself, that spells a name the declarations are read through: then every
    read and refusal is in this file. The parts' top-level names are already
    in the scope's own names (they shadow an import there too), a part's reads
    are judged against its library's imports, and the stranded-import pass
    edits that library and counts what every part spells. Every other file
    must parse. An import's ``show`` or ``hide`` in the library is no
    spelling. A part's read is refused when git ignores its library: the
    commit could not carry the library's edit."""
    if scope.own is None or not scope.library.is_relative_to(within):
        return False  # a library outside the configured directory is not edited
    if me != scope.library and str(scope.library) in xk._ignored(str(root)):
        return False
    library = dart_namespace.read(scope.library)
    parts = None if library is None else _part_paths(library, scope.library, root)
    if parts is None:
        return False
    words = {d.name for d in declarations} | {d.owner for d in declarations if d.owner}
    token = xk.mention_pattern(words)
    for other in (scope.library, *parts):
        if other == me:
            continue
        try:
            if other == scope.library:
                text = _without_import_combinators(other)
            else:
                text = other.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if token.search(text) or dart_namespace.read(other) is None:
            return False
    return True


def part_library(path: str, content: str, repo_dir: str) -> Path | None:
    """The library ``path`` is a part of, or None when it is not a part or its
    library cannot be confirmed."""
    program = dart_namespace.parse(content.encode("utf-8"))
    if program.has_error or _part_of(program) is None:
        return None
    scope = _scope(Path(path).resolve(), program, Path(source_index.checkout_root(repo_dir)).resolve())
    return None if scope is None else scope.library


def _whole_file(path: str, source: str, declarations) -> list[xk.Refusal]:
    """A file refused whole, at the first line spelling anything it might
    read: once for the constants, and once per entry spelled, so an entry a
    refused file may read is reported left rather than kept."""
    words = {d.name for d in declarations} | {d.owner for d in declarations if d.owner}
    token = xk.mention_pattern(words)
    lines = source.splitlines()
    number = next((i for i, line in enumerate(lines) if token.search(line)), 0)
    text = lines[number].strip() if lines else ""
    entries = [""] if any(d.kind != xk.ENUM_ENTRY for d in declarations) else []
    entries += sorted({
        d.entry for d in declarations
        if d.kind == xk.ENUM_ENTRY and xk.mention_pattern({d.name, d.owner}).search(source)
    })
    return [xk.Refusal(path, number + 1, xk.UNSUPPORTED_FORM, text, entry) for entry in entries or [""]]


def enum_dynamic_uses(path, source, entries, repo_dir) -> list[xk.Refusal]:
    """The ``enum-dynamic`` notes for ``path``: each ``Owner.values`` (or
    ``p.Owner.values``), and a bare ``values`` inside the enum itself, through
    which ``byName``, ``firstWhere`` and iteration reach every entry. Matched
    on the owner's name without proving which enum it means: a note only asks
    a reviewer to look."""
    program = dart_namespace.parse(source.encode("utf-8"))
    if program.has_error:
        return []
    by_owner: dict[str, list[xk.KeyDeclaration]] = {}
    for decl in entries:
        if decl.owner is not None:
            by_owner.setdefault(decl.owner, []).append(decl)
    notes: list[xk.Refusal] = []

    def note(node, owner):
        for decl in by_owner.get(owner, ()):
            found = xk.refusal(path, node, xk.ENUM_DYNAMIC, source, decl.entry)
            if found not in notes:
                notes.append(found)

    for node in xk.walk(program):
        if node.type != "identifier" or _text(node) != "values":
            continue
        parent = node.parent
        if parent is not None and parent.type in _NOT_A_LOOKUP:
            chain = _head_of(node)
            if chain is not None and len(chain) >= 2:
                note(node, _text(chain[-2]))
            continue
        enum = node.parent
        while enum is not None and enum.type != "enum_declaration":
            enum = enum.parent
        if enum is not None and not _is_binding(node):
            name = enum.child_by_field_name("name")
            if name is not None:
                note(node, _text(name))
    return notes


#: A ``dart:mirrors`` URI as an import or export spells it.
_MIRRORS = re.compile(r"""(['"])dart:mirrors\1""")


def constant_escapes(path, source, constants, repo_dir) -> list[tuple[str, xk.Refusal]]:
    """``(declaring file, refusal)`` for every declaring file of ``constants``
    when ``path`` imports or exports ``dart:mirrors``.

    A mirror reaches a constant without spelling it, and not only through its
    owner: ``reflectClass(FeatureKeys).declarations``, a library's top-level
    constants through any class of it (``reflectClass(C).owner``), and every
    loaded library through ``currentMirrorSystem().libraries``. Which
    libraries a mirrors program loads is not decided here, so its file keeps
    every key constant of the run (``unsupported-form``). Matched on the text,
    so it holds in a file that does not parse, and a mention in a comment
    only keeps a declaration. Mirrors exist on the Dart VM alone, so a
    Flutter or AOT-compiled package never has one."""
    hit = _MIRRORS.search(source)
    if hit is None:
        return []
    line = source.count("\n", 0, hit.start())
    text = source.splitlines()[line].strip()
    refusal = xk.Refusal(path, line + 1, xk.UNSUPPORTED_FORM, text)
    return [(holder, refusal) for holder in sorted({d.path for d in constants})]


def constant_module_pattern(constants, repo_dir) -> re.Pattern[str]:
    """What a file's text holds when :func:`constant_escapes` can find
    something in it: the ``dart:mirrors`` URI."""
    return _MIRRORS


def rewrite_stranded_imports(path, content, declarations, references, repo_dir) -> str:
    """``content`` with each import a proven read went through trimmed or cut.
    A part has no imports of its own: its reader's library is passed instead,
    with the part's ``references``.

    Run after the folds and BEFORE the stranded-binding pass, which reads the
    declaring library from disk after its declaration was deleted and so
    cannot see that the import was ever used. A ``show`` name the library no
    longer declares is dropped (``undefined_shown_name`` fails analysis), and
    the directive goes when nothing it still brings is spelled: names, the
    prefix, or an extension member (which applies wherever it is called). A
    doc comment linking to a name it brings keeps it too.
    """
    data = content.encode("utf-8")
    program = dart_namespace.parse(data)
    if program.has_error:
        return content
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    me = Path(path).resolve()
    declared: dict[Path, set[str]] = {}
    for decl in declarations:
        declared.setdefault(Path(decl.path).resolve(), set()).add(decl.name)
    owners = {(d.owner, d.name) for d in declarations if d.owner is not None}
    routes: set[str | None] = set()
    for ref in references:
        if getattr(ref, "provider", ""):
            # `ref.watch(provider(Owner.X))`: the fold also takes the
            # provider's one bare spelling, which its library's import brought.
            declared.setdefault(Path(ref.provider_library).resolve(), set()).add(ref.provider)
            routes.add(None)
        parts = (ref.owner or "").split(".")
        if ref.owner is None or (len(parts) == 1 and (ref.owner, ref.member) in owners):
            routes.add(None)
        else:
            routes.add(parts[0])
    targets = _Targets(me, root, _checkout_packages(root))
    programs = [program]
    for part in _part_paths(program, me, root) or ():
        # The parts see the library's imports: what they spell keeps one.
        part_program = dart_namespace.read(part)
        if part_program is None:
            return content
        programs.append(part_program)
    if any(c.type == "part_directive" for c in program.named_children) and _part_paths(program, me, root) is None:
        return content
    names_spelled = [
        n
        for tree in programs
        for n in xk.walk(tree)
        if n.type in {"identifier", "type_identifier", "identifier_dollar_escaped"}
        and _in_import(n) is None
    ]
    # Every spelling counts for an extension member (it applies wherever it
    # is called); a top-level name only where it is looked up, not after a
    # dot, as a label or as the name a declaration introduces.
    any_spelled = {_text(n) for n in names_spelled}
    spelled = {
        _text(n)
        for n in names_spelled
        if (n.parent is None or n.parent.type not in _NOT_A_LOOKUP) and not _is_binding(n)
    }
    links = frozenset().union(*(dart_namespace.doc_links(tree) for tree in programs))
    edits: list[tuple[int, int, str]] = []
    for imp in _imports(program):
        if imp.prefix not in routes or imp.deferred or len(imp.uris) != 1:
            continue
        lead = targets.target(imp.uris[0])
        if not isinstance(lead, Path) or lead not in declared:
            continue
        names = dart_namespace.library_names(lead, root)
        if names is None:
            continue
        gone = {n for n in (imp.show or ()) if n in declared[lead] and n not in names.names}
        shown = None if imp.show is None else imp.show - gone
        brought = {n for n in names.names if n not in imp.hide and (shown is None or n in shown)}
        if imp.prefix is not None:
            used = imp.prefix in spelled or bool(any_spelled & names.members)
        else:
            used = bool(spelled & brought) or bool(any_spelled & names.members)
        used = used or dart_namespace.linked_through(links, brought, imp.prefix)
        if (shown is not None and not shown) or not used:
            edits.append(_line_span(data, imp.directive) + ("",))
            continue
        for combinator in xk.walk(imp.directive):
            if combinator.type != "combinator" or not combinator.children:
                continue
            if combinator.children[0].type != "show":
                continue
            kept = [_text(c) for c in combinator.named_children if c.type == "identifier" and _text(c) not in gone]
            if len(kept) != sum(1 for c in combinator.named_children if c.type == "identifier"):
                edits.append((combinator.start_byte, combinator.end_byte, "show " + ", ".join(kept)))
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text.encode("utf-8") + data[end:]
    return data.decode("utf-8")


def _line_span(data: bytes, node: Node) -> tuple[int, int]:
    """``node``'s bytes, widened to its whole line when nothing else shares it."""
    start, end = node.start_byte, node.end_byte
    line_start = data.rfind(b"\n", 0, start) + 1
    line_end = data.find(b"\n", end)
    line_end = len(data) if line_end == -1 else line_end + 1
    if not data[line_start:start].strip() and not data[end:line_end].strip():
        return line_start, line_end
    return start, end


xk.register(
    "dart",
    xk.Profile(
        language_family=frozenset({"dart"}),
        declarations=declarations,
        references=references,
        entry_findings=entry_findings,
        enum_dynamic_uses=enum_dynamic_uses,
        declared_names=declared_names,
        declared_classifiers=declared_classifiers,
        # `dart:mirrors` reaches a constant without spelling it.
        constant_escapes=constant_escapes,
        constant_module_pattern=constant_module_pattern,
    ),
)
