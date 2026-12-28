"""A key constant declared in a type and read in the SAME file through its owner.

    enum Keys { static let checkout = "old-checkout" }      // Swift
    if client.boolVariation(Keys.checkout, default: false) { … }

``<base>_const.toml`` folds the bare name, and the cross-file resolution folds
``Owner.NAME`` in every OTHER file. This module answers the question between
the two: does ``X.NAME``, written in the file that declares ``NAME``, mean that
declaration? It is one proof for every language here (:func:`judge`), over a
small per-language reading of the grammar (:class:`_Language`):

* ``NAME`` is declared directly in one type of the file. (Gate 2 has already
  counted that the file binds the name exactly once.)
* ``X`` is a dotted path to that type, and nothing else can be what ``X``
  means at the read. Decided by elimination: the path's names are declared once
  each in the file, every other token spelling one is a plain USE of a type,
  the type is lexically visible at the read, and no type around the read can
  inherit a member of that name from the rest of the checkout.
* or ``X`` is the instance or type itself (``this``, ``self``, ``Self``), and
  the innermost type around the read is the declaring one, in a language where
  no subtype can put another value there.

A read that passes is one Gate 2 counts as removable (so the declaration goes
under the conditions it always did), and is folded by the cross-file rules'
own ``# xconst: qualified`` blocks, cloned for the exact owner text
(:func:`rules`) and put in front of the const rules of that file alone. One
that does not pass gets no clone and is named, with its line and the reason.

C# answers the same question in ``key_const._csharp_qualified_by_owner``, with
const rules that match ``Owner.NAME`` themselves.
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup.tree_walk import preorder

logger = logging.getLogger(__name__)

#: The languages whose own-owner reads this module proves. PHP's const rules
#: match ``Owner::NAME`` inside the declaring class themselves; the clones
#: here are for the reads outside it.
LANGUAGES = frozenset({"swift", "java", "kt", "dart", "php", "ruby"})

NOT_DECLARED = "that type does not declare the constant itself"
REPEATED = "more than one type of this file declares that name"
AMBIGUOUS = "its owner's name is also something else in this file"
OUT_OF_SCOPE = "its owner is not in scope there under that name"
INHERITED = "a type around the read may inherit another declaration of its owner's name"
RECEIVER = "the run cannot prove which type it reads"
OTHER_CLASS = "it reads another class's constant of that name, or may for some class it runs in"
OVERRIDABLE = "another class may give the constant a different value"
SPELLING = "it is not spelled as a plain dotted name"
UNREADABLE = "the file does not parse cleanly"


@dataclass(frozen=True)
class Access:
    """``X.NAME`` as written: ``value`` is the whole expression, ``owner`` the
    exact text before the member."""

    value: Node
    owner: str
    #: The dotted path's names; empty for a self-form or an unreadable owner.
    parts: tuple[str, ...]
    #: ``self`` / ``type`` for the instance or the type itself, "" for a path.
    form: str = ""


@dataclass
class _Type:
    """One type declared in the file (or an anonymous one, ``name`` None)."""

    name: str | None
    node: Node
    outer: "_Type | None" = None
    #: Declared inside a function body or a block, not a type body or the file.
    local: bool = False
    #: The path a Swift ``extension`` extends.
    extends: tuple[str, ...] | None = None


@dataclass
class _Facts:
    root: Node
    types: list[_Type]
    by_node: dict[int, _Type]
    #: Member name -> the types whose body declares it, with the declaration.
    members: dict[str, list[tuple[_Type, Node]]]
    ambiguous: dict[str, bool] = field(default_factory=dict)
    claims: dict[tuple, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class _Language:
    #: ``X.NAME`` around a member name, or None when the name is no member.
    access: Callable[[Node], "Access | None"]
    #: The type a node declares: ``(is one, name, extended path)``.
    type_of: Callable[[Node], tuple[bool, str | None, tuple[str, ...] | None]]
    #: ``(name, declaration)`` of each member constant a node declares.
    member: Callable[[Node], "tuple[str, Node] | None"]
    #: Whether a token spelling an owner's name surely does not declare it.
    harmless: Callable[[Node], bool]
    #: The node types that spell a name.
    tokens: tuple[str, ...]
    #: Whether something outside the file could be ``head`` at the read.
    claimed: Callable[["_Facts", Node, str, list[_Type], "str | None"], bool]
    #: Why a self-form read of ``declaration`` is not proven, or None.
    self_form: Callable[["_Facts", Access, _Type, Node, "str | None"], "str | None"]
    #: Why a read by path of ``declaration`` is not proven, or None.
    by_path: Callable[[Node], "str | None"] = lambda declaration: None


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


#: One entry per file text: Gate 2 asks about every mention of a constant, and
#: each question needs the whole file read once.
_CACHE: OrderedDict[tuple[str, str | None, bytes], _Facts] = OrderedDict()
_CACHED = 8


def _facts(root: Node, language: str, path: str | None) -> _Facts:
    key = (language, path, root.text)  # root-text-ok: the whole text as a key
    found = _CACHE.get(key)
    if found is not None:
        _CACHE.move_to_end(key)
        return found
    lang = _LANGUAGES[language]
    types: list[_Type] = []
    by_node: dict[int, _Type] = {}
    members: dict[str, list[tuple[_Type, Node]]] = {}
    for node in preorder(root):
        is_type, name, extends = lang.type_of(node)
        if is_type:
            outer, local = _around(node, by_node)
            entry = _Type(name, node, outer, local, extends)
            types.append(entry)
            by_node[node.id] = entry
            continue
        declared = lang.member(node)
        if declared is not None:
            outer, local = _around(node, by_node)
            if outer is not None and not local:
                members.setdefault(declared[0], []).append((outer, declared[1]))
    facts = _Facts(root, types, by_node, members)
    _CACHE[key] = facts
    while len(_CACHE) > _CACHED:
        _CACHE.popitem(last=False)
    return facts


#: Nodes that make what they hold local: a function's body or a block.
_LOCAL = frozenset({
    "function_body", "block", "statements", "compound_statement", "lambda_expression",
    "lambda_literal", "anonymous_function", "function_expression", "constructor_body",
})


def _around(node: Node, by_node: dict[int, _Type]) -> tuple[_Type | None, bool]:
    """The innermost type around ``node``, and whether a function's body lies
    between the two."""
    local = False
    current = node.parent
    while current is not None:
        found = by_node.get(current.id)
        if found is not None:
            return found, local
        local = local or current.type in _LOCAL
        current = current.parent
    return None, local


def _enclosing(facts: _Facts, node: Node) -> list[_Type]:
    """The types around ``node``, innermost first."""
    found: list[_Type] = []
    current: _Type | None = _around(node, facts.by_node)[0]
    while current is not None:
        found.append(current)
        current = current.outer
    return found


def _path_of(entry: _Type) -> tuple[str, ...] | None:
    """The dotted path from file scope to a type, through an extension's."""
    if entry.local:
        return None
    if entry.extends is not None:
        return entry.extends or None if entry.outer is None else None
    if entry.name is None:
        return None
    if entry.outer is None:
        return (entry.name,)
    outer = _path_of(entry.outer)
    return None if outer is None else (*outer, entry.name)


def _same_type(a: _Type, b: _Type) -> bool:
    """Whether two entries are one type: the same node, or an extension of it."""
    if a is b:  # identity: two _Type records of one _Facts
        return True
    path = _path_of(a)
    return path is not None and path == _path_of(b)


def _ambiguous(facts: _Facts, lang: _Language, name: str) -> bool:
    """Whether ``name`` can mean anything but the one type of that name."""
    if name not in facts.ambiguous:
        own = [t for t in facts.types if t.extends is None and t.name is not None and t.name == name]
        facts.ambiguous[name] = len(own) > 1 or any(
            n.type in lang.tokens and _plain(_text(n)) == name and not lang.harmless(n)
            for n in preorder(facts.root)
        )
    return facts.ambiguous[name]


def _plain(text: str) -> str:
    """A name without the backticks Swift and Kotlin may put around it."""
    return text[1:-1] if len(text) > 2 and text[0] == text[-1] == "`" else text


def access_of(member: Node, language: str) -> Access | None:
    """``X.NAME`` around the name ``member``, or None for a bare one."""
    find = _ACCESS.get(language)
    return None if find is None else find(member)


def judge(member: Node, language: str, path: str | None = None) -> tuple[Access | None, str | None]:
    """``(the access NAME is the member of, why it is not proven)``.

    ``(None, None)`` when ``member`` is no member of anything (a bare read);
    the reason is None exactly when the access is this file's own constant."""
    access = access_of(member, language)
    if access is None:
        return None, None
    root = _root(member)
    if language == "php":
        return access, _php_reason(member, access, path)
    if root.has_error:
        return access, UNREADABLE
    if language == "ruby":
        return access, _ruby_reason(member, path)
    lang = _LANGUAGES[language]
    facts = _facts(root, language, path)
    if facts.root.id != root.id:
        # The facts of an earlier parse of the same bytes: ids differ between
        # trees, so the question is asked of that one.
        member = facts.root.named_descendant_for_byte_range(member.start_byte, member.end_byte)
        access = lang.access(member)
    holders = facts.members.get(_text(member), [])
    if len(holders) != 1:
        return access, REPEATED if holders else NOT_DECLARED
    holder, declaration = holders[0]
    if access.form:
        return access, lang.self_form(facts, access, holder, declaration, path)
    if not access.parts:
        return access, SPELLING
    return access, _path_reason(facts, lang, access, holder, declaration, path)


def _path_reason(
    facts: _Facts, lang: _Language, access: Access, holder: _Type, declaration: Node, path: str | None
) -> str | None:
    head, *rest = access.parts
    found = next(
        (t for t in facts.types if t.extends is None and t.name is not None and t.name == head), None
    )
    if found is None and holder.outer is None and holder.extends == access.parts:
        found, rest = holder, []  # an extension of a type another file declares
    if found is None:
        return OUT_OF_SCOPE
    if any(_ambiguous(facts, lang, name) for name in access.parts):
        return AMBIGUOUS
    around = _enclosing(facts, access.value)
    if found.local:
        return OUT_OF_SCOPE
    if found.outer is None:
        inner = around
    else:
        at = next((i for i, t in enumerate(around) if _same_type(t, found.outer)), None)
        if at is None:
            return OUT_OF_SCOPE
        inner = around[:at]
    if lang.claimed(facts, access.value, head, inner, path):
        return INHERITED
    for name in rest:
        found = next(
            (
                t for t in facts.types
                if t.name == name and t.extends is None and not t.local
                and t.outer is not None and _same_type(t.outer, found)
            ),
            None,
        )
        if found is None:
            return OUT_OF_SCOPE
    if not _same_type(holder, found) and not _is_companion_of(holder, found):
        return NOT_DECLARED
    return lang.by_path(declaration)


def _is_companion_of(holder: _Type, owner: _Type) -> bool:
    return holder.node.type == "companion_object" and holder.outer is owner  # identity: _Type records


def _innermost(facts: _Facts, node: Node, holder: _Type) -> bool:
    around = _enclosing(facts, node)
    return bool(around) and _same_type(around[0], holder)


# --- Java ---------------------------------------------------------------------


def _java_access(member: Node) -> Access | None:
    value = member.parent
    if value is None or value.type != "field_access":
        return None
    name = value.child_by_field_name("field")
    if name is None or name.id != member.id:
        return None
    owner = value.child_by_field_name("object")
    text = _text(owner)
    if owner is not None and owner.type == "this":
        return Access(value, text, (), "self")
    return Access(value, text, _dotted(value, member, text))


def _dotted(value: Node, member: Node, owner: str) -> tuple[str, ...]:
    """The owner's names when the whole access is exactly names and dots."""
    parts = tuple(owner.split("."))
    if all(re.fullmatch(r"[^\W\d]\w*", p) for p in parts) and _text(value) == f"{owner}.{_text(member)}":
        return parts
    return ()


_JAVA_TYPES = frozenset({
    "class_declaration", "interface_declaration", "enum_declaration", "record_declaration",
    "annotation_type_declaration",
})


def _java_type(node: Node):
    if node.type in _JAVA_TYPES:
        return True, _text(node.child_by_field_name("name")), None
    anonymous = node.type == "class_body" and node.parent is not None and node.parent.type in (
        "object_creation_expression", "enum_constant",
    )
    return anonymous, None, None


def _java_member(node: Node):
    if node.type not in ("field_declaration", "constant_declaration"):
        return None
    declarator = next((c for c in node.named_children if c.type == "variable_declarator"), None)
    name = None if declarator is None else declarator.child_by_field_name("name")
    return None if name is None else (_text(name), node)


def _java_harmless(node: Node) -> bool:
    from flag_cleanup import cross_file_java

    parent = node.parent
    if parent is None or cross_file_java._in_import(node):
        return True
    if node.type == "type_identifier":
        return parent.type != "type_parameter"
    if parent.type == "method_reference":
        return parent.named_children[0].id == node.id
    if parent.type == "field_access" and _text(node) == _text(parent.child_by_field_name("field")):
        return True  # `x.Name`: a member of something else, or the path itself
    return any(
        (child := parent.child_by_field_name(name)) is not None and child.id == node.id
        for name in cross_file_java._NOT_A_VALUE.get(parent.type, ())
    )


def _java_claimed(facts: _Facts, value: Node, head: str, inner: list[_Type], path: str | None) -> bool:
    from flag_cleanup import cross_file_java

    if not any(t.name is None or cross_file_java._supertypes(t.node) for t in inner):
        return False
    if path is None:
        return True
    key = ("java", head)
    if key not in facts.claims:
        fields, types, unknown = cross_file_java._inherited(facts.root, str(Path(path).parent))
        facts.claims[key] = unknown or head in fields or head in types
    return facts.claims[key]


def _java_static(declaration: Node) -> bool:
    if declaration.type == "constant_declaration":
        return True
    modifiers = next((c for c in declaration.children if c.type == "modifiers"), None)
    return modifiers is not None and any(c.type == "static" for c in modifiers.children)


def _java_self(facts, access, holder, declaration, path):
    # A field is never overridden: `this.NAME` is the field of the class the
    # code is written in, whatever the instance is.
    return None if _innermost(facts, access.value, holder) else RECEIVER


# --- Kotlin -------------------------------------------------------------------


def _kotlin_access(member: Node) -> Access | None:
    value = member.parent
    if value is None or value.type != "navigation_expression":
        return None
    named = value.named_children
    if len(named) < 2 or named[-1].id != member.id:
        return None
    owner = _text(named[0])
    if named[0].type == "this_expression":
        return Access(value, owner, (), "self" if owner == "this" else "other")
    return Access(value, owner, _dotted(value, member, owner))


def _kotlin_type(node: Node):
    if node.type in ("class_declaration", "object_declaration", "companion_object"):
        name = next((c for c in node.named_children if c.type == "identifier"), None)
        return True, _text(name) if name is not None else (
            "Companion" if node.type == "companion_object" else None
        ), None
    return node.type == "object_literal", None, None


def _kotlin_member(node: Node):
    if node.type != "property_declaration":
        return None
    declared = next((c for c in node.named_children if c.type == "variable_declaration"), None)
    name = None if declared is None else next((c for c in declared.named_children if c.type == "identifier"), None)
    return None if name is None else (_text(name), node)


def _kotlin_harmless(node: Node) -> bool:
    from flag_cleanup import cross_file_kotlin

    parent = node.parent
    if parent is None or cross_file_kotlin._in_header(node):
        return True  # an import is judged in `_kotlin_claimed`
    if parent.type == "navigation_expression":
        return True  # the qualifier of a member access, or a member itself
    if parent.type == "this_expression":
        return True  # `this@Name`
    if parent.type == "callable_reference":
        return parent.named_children[0].id == node.id
    return not cross_file_kotlin._may_be_value(node)


def _kotlin_claimed(facts: _Facts, value: Node, head: str, inner: list[_Type], path: str | None) -> bool:
    from flag_cleanup import cross_file_kotlin as ck

    # An explicit import outranks even this file's own declarations.
    if any(imp.local == head for imp in ck._imports(facts.root) if not imp.star):
        return True
    in_type, in_receiver = ck._in_type_body(value), ck._under_implicit_receiver(value)
    if not (in_type or in_receiver):
        return bool(path and path.endswith(".kts"))
    if path is None:
        return in_receiver or any(t.name is None or ck._supertypes(t.node) for t in inner)
    if path.endswith(".kts"):
        return True
    key = ("kt", head, in_receiver, bool(inner))
    if key not in facts.claims:
        repo_dir = str(Path(path).parent)
        claimed = ck._ReceiverNames(repo_dir).claim_owner(value, head)
        if not claimed and inner:
            names, unknown = ck._inherited(facts.root, repo_dir)
            claimed = unknown or head in names
        facts.claims[key] = claimed
    return facts.claims[key]


def _kotlin_self(facts, access, holder, declaration, path):
    from flag_cleanup import cross_file_kotlin

    # A `const val` lives in an object, which nothing extends; inside a lambda
    # or an extension, `this` may be another receiver.
    if access.form != "self" or cross_file_kotlin._under_implicit_receiver(access.value):
        return RECEIVER
    return None if _innermost(facts, access.value, holder) else RECEIVER


# --- Swift --------------------------------------------------------------------


def _swift_access(member: Node) -> Access | None:
    suffix = member.parent
    value = suffix.parent if suffix is not None and suffix.type == "navigation_suffix" else None
    if value is None or value.type != "navigation_expression":
        return None
    target = value.child_by_field_name("target")
    owner = _text(target)
    if _text(value) != f"{owner}.{_text(member)}":
        return Access(value, owner, ())
    if owner == "self":
        return Access(value, owner, (), "self")
    if owner == "Self" or re.fullmatch(r"type\(of: self\)", owner):
        return Access(value, owner, (), "type")
    return Access(value, owner, _dotted(value, member, owner))


def _swift_type(node: Node):
    from flag_cleanup import cross_file_swift

    kind = cross_file_swift._kind(node)
    if kind is None:
        return False, None, None
    name = cross_file_swift._type_name(node)
    if kind == "extension":
        # A generic or computed extended type is some type nothing here names.
        return True, None, tuple(name.split(".")) if name is not None else ()
    return True, name, None


def _swift_member(node: Node):
    if node.type != "property_declaration":
        return None
    pattern = next((c for c in node.named_children if c.type == "pattern"), None)
    name = None if pattern is None else next(
        (c for c in pattern.named_children if c.type == "simple_identifier"), None
    )
    return None if name is None else (_plain(_text(name)), node)


def _swift_harmless(node: Node) -> bool:
    parent = node.parent
    if parent is None or parent.type in ("value_argument_label", "navigation_suffix", "key_path_expression"):
        return True
    if node.type == "type_identifier":
        # A use of the type, or its own declaration; not a type parameter, an
        # associated type or a typealias of that name.
        return parent.type == "user_type" or parent.type in ("class_declaration", "protocol_declaration")
    if parent.type == "call_expression":
        return parent.children[0].id == node.id
    if parent.type == "navigation_expression":
        target = parent.child_by_field_name("target")
        return target is not None and target.id == node.id
    if parent.type == "identifier" and parent.parent is not None:
        return False  # `import Name`: a module of that name
    return False


def _swift_claimed(facts: _Facts, value: Node, head: str, inner: list[_Type], path: str | None) -> bool:
    from flag_cleanup import cross_file_swift

    if not inner:
        return False
    if path is None:
        return True
    key = ("swift", head, tuple(t.node.id for t in inner))
    if key not in facts.claims:
        world = cross_file_swift._world(cross_file_swift._root_of(path))
        facts.claims[key] = world is None or any(_swift_brings(world, t, head) for t in inner)
    return facts.claims[key]


def _swift_brings(world, entry: _Type, head: str) -> bool:
    """Whether a type (or the one an extension names) may have a member type
    ``head`` of its own or from a supertype the checkout declares."""
    names = entry.extends if entry.extends is not None else (entry.name,)
    if not names or None in names:
        return True
    if entry.extends is not None and any(n in world.aliases for n in names):
        return True
    return any(world.type_scope(n, head) in ("member", "alias") for n in names)


#: Where the grammar puts a name that is bound, not used.
_SWIFT_BINDERS = frozenset({
    "pattern", "lambda_parameter", "parameter", "tuple_pattern", "directly_assignable_expression",
})


def _swift_rebinds_self(root: Node) -> bool:
    """Whether the file binds ``self`` to something else: a closure's
    parameter, a pattern (``case .some(let self)``, ``for self in``), a
    capture or a condition (``guard let self = other``). ``guard let self``,
    ``let self = self`` and ``[weak self]`` are the same object."""
    for node in preorder(root):
        if node.type not in ("simple_identifier", "self_expression") or _plain(_text(node)) != "self":
            continue
        parent, following = node.parent, node.next_sibling
        if parent.type in _SWIFT_BINDERS:
            return True
        if (
            following is not None and following.type == "="
            and _plain(_text(following.next_sibling)) != "self"
        ):
            return True
    return False


def _swift_is_static(declaration: Node) -> bool:
    from flag_cleanup import key_const

    return key_const._swift_is_static_member(declaration, _root(declaration).text)


def _swift_self(facts, access, holder, declaration, path):
    # Measured on Swift 6.0: in the body of the type that declares a stored
    # `static let` (or an extension of it), `Self.NAME`, `type(of: self).NAME`
    # and a static member's `self.NAME` are that constant in a subclass too,
    # and a `let` cannot be overridden.
    if not _innermost(facts, access.value, holder):
        return RECEIVER
    static = _swift_is_static(declaration)
    if access.form == "type":
        if access.owner != "Self" and _swift_rebinds_self(facts.root):
            return RECEIVER
        return None if static else RECEIVER
    if _swift_rebinds_self(facts.root):
        return RECEIVER
    member = access.value
    while member.parent is not None and _around(member, facts.by_node)[0] is not None:
        body = member.parent
        if body.parent is not None and body.parent.id in facts.by_node and body.type.endswith("_body"):
            break
        member = body
    return None if _swift_is_static(member) == static else RECEIVER


def _swift_by_path(declaration: Node) -> str | None:
    return None if _swift_is_static(declaration) else NOT_DECLARED


# --- Dart ---------------------------------------------------------------------


def _dart_access(member: Node) -> Access | None:
    assignable = member.parent
    selector = assignable.parent if assignable is not None else None
    if (
        selector is None
        or selector.type != "selector"
        or assignable.type not in ("unconditional_assignable_selector", "conditional_assignable_selector")
    ):
        return None
    holder = selector.parent
    children = holder.children
    at = next(i for i, c in enumerate(children) if c.id == selector.id)
    start = at
    while start > 0 and children[start - 1].type == "selector":
        start -= 1
    if start == 0:
        return Access(holder, "", ())
    start -= 1
    if at + 1 < len(children) and children[at + 1].type == "selector":
        return Access(holder, "", ())  # `X.NAME.length`, `X.NAME(…)`
    owner = "".join(_text(c) for c in children[start:at])
    if children[start].type == "this":
        return Access(holder, owner, (), "self")
    if holder.type != "argument" or len(holder.children) != at - start + 1:
        return Access(holder, owner, ())
    return Access(holder, owner, _dotted(holder, member, owner))


_DART_TYPES = frozenset({
    "class_definition", "mixin_declaration", "enum_declaration", "extension_declaration",
    "extension_type_declaration",
})


def _dart_name(node: Node) -> Node | None:
    return node.child_by_field_name("name") or next(
        (c for c in node.named_children if c.type == "identifier"), None
    )


def _dart_type(node: Node):
    if node.type not in _DART_TYPES:
        return False, None, None
    return True, _text(_dart_name(node)) or None, None


def _dart_member(node: Node):
    if node.type != "static_final_declaration":
        return None
    name = next((c for c in node.named_children if c.type == "identifier"), None)
    return None if name is None else (_text(name), node)


_DART_CONSTRUCTORS = frozenset({
    "constructor_signature", "constant_constructor_signature", "factory_constructor_signature",
    "redirecting_factory_constructor_signature",
})


def _dart_harmless(node: Node) -> bool:
    parent = node.parent
    if parent is None or node.type == "type_identifier":
        return parent is None or parent.type != "type_parameter"
    if parent.type in _DART_TYPES:
        name = _dart_name(parent)
        return name is not None and name.id == node.id
    if parent.type in _DART_CONSTRUCTORS:
        return True
    if parent.type in ("unconditional_assignable_selector", "conditional_assignable_selector"):
        return True
    following = node.next_named_sibling
    return following is not None and following.type == "selector"


def _dart_claimed(facts, value, head, inner, path) -> bool:
    # A name is looked up in the enclosing scopes, the library's included,
    # before any inherited member; but a `part` file shares the library.
    return any(c.type in ("part_directive", "part_of_directive") for c in facts.root.children)


def _dart_self(facts, access, holder, declaration, path):
    return OVERRIDABLE  # `this.NAME`: an instance getter a subclass may override


# --- PHP ----------------------------------------------------------------------


def _php_access(member: Node) -> Access | None:
    value = member.parent
    if value is None or value.type != "class_constant_access_expression":
        return None
    named = value.named_children
    if len(named) < 2 or named[-1].id != member.id:
        return None
    return Access(value, _text(named[0]), ())


def _php_member(node: Node):
    if node.type != "const_declaration":
        return None
    element = next((c for c in node.named_children if c.type == "const_element"), None)
    name = None if element is None else next((c for c in element.named_children if c.type == "name"), None)
    return None if name is None else (_text(name), node)


def _php_reason(member: Node, access: Access, path: str | None) -> str | None:
    """Why ``X::NAME`` is not folded. A read the shipped rules fold already is
    withheld only when it is proven to mean another class's constant; one that
    needs a clone has to be proven this file's
    (:mod:`flag_cleanup.own_file_php`)."""
    from flag_cleanup import own_file_php

    found, clonable = own_file_php.verdict(member, access.value.named_children[0], path)
    if found == "other":
        return OTHER_CLASS
    if _shipped(access, "php", member):
        return None
    if _root(member).has_error:
        return UNREADABLE
    if path is not None and path.endswith(".blade.php"):
        return RECEIVER  # a template is judged as derived code, and gets no clone
    return None if clonable else RECEIVER


# --- Ruby ---------------------------------------------------------------------


def _ruby_access(member: Node) -> Access | None:
    value = member.parent
    if value is None or value.type != "scope_resolution":
        return None
    name = value.child_by_field_name("name")
    if name is None or name.id != member.id:
        return None
    return Access(value, _text(value.child_by_field_name("scope")), ())


def _ruby_reason(member: Node, path: str | None) -> str | None:
    """The cross-file reader's own judgement of ``A::NAME``, asked of the file
    that declares it: the path must resolve to the declaring class or module
    through the scopes around the read, and nothing else in the checkout may
    bind the path's first name."""
    from flag_cleanup import cross_file_keys as xk
    from flag_cleanup import cross_file_ruby as cr

    if path is None or path.endswith(".erb"):
        return RECEIVER  # a template is judged as derived code, and gets no clone
    root, name = _root(member), _text(member)
    scopes: dict[int, tuple[str, ...] | None] = {}
    holders = []
    for node in preorder(root):
        left = node.child_by_field_name("left") if node.type == "assignment" else None
        if left is None or left.type != "constant" or _text(left) != name:
            continue
        scope = cr._enclosing_scope(node)
        owner = cr._scope_path(scope, scopes) if scope is not None else ()
        if owner is None or not cr._declared_at(node):
            return NOT_DECLARED
        holders.append(xk.KeyDeclaration(path, name, cr._owner(owner), ""))
    if len(holders) != 1:
        return NOT_DECLARED
    found = cr._judge(
        member, holders[0], _ANY_CALL, lambda: cr.ruby_index(str(Path(path).parent)), scopes
    )
    if isinstance(found, xk.KeyReference):
        return None
    if found == xk.NAME_NOT_UNIQUE:
        return AMBIGUOUS
    return None if found == xk.NOT_A_READ else OUT_OF_SCOPE


class _Any(frozenset):
    """Every method name: whether the call is a read is Gate 2's question."""

    def __contains__(self, item: object) -> bool:
        return True


_ANY_CALL = _Any()


_LANGUAGES: dict[str, _Language] = {
    "java": _Language(
        _java_access, _java_type, _java_member, _java_harmless, ("identifier", "type_identifier"),
        _java_claimed, _java_self, lambda d: None if _java_static(d) else NOT_DECLARED,
    ),
    "kt": _Language(
        _kotlin_access, _kotlin_type, _kotlin_member, _kotlin_harmless, ("identifier",),
        _kotlin_claimed, _kotlin_self,
    ),
    "swift": _Language(
        _swift_access, _swift_type, _swift_member, _swift_harmless, ("simple_identifier", "type_identifier"),
        _swift_claimed, _swift_self, _swift_by_path,
    ),
    "dart": _Language(
        _dart_access, _dart_type, _dart_member, _dart_harmless, ("identifier", "type_identifier"),
        _dart_claimed, _dart_self,
    ),
}

#: How each language spells ``X.NAME``. PHP and Ruby answer the rest of the
#: question with their cross-file profiles' own resolution.
_ACCESS: dict[str, Callable[[Node], Access | None]] = {
    **{name: lang.access for name, lang in _LANGUAGES.items()}, "php": _php_access, "ruby": _ruby_access,
}


# --- what Gate 2 and the runner ask --------------------------------------------


@dataclass(frozen=True)
class Read:
    """One flag read of a key constant through an owner, in its own file."""

    owner: str
    member: str
    line: int
    #: Why it is not proven to be this file's constant; None when it is.
    reason: str | None
    text: str
    #: The shipped const rules fold it already, so it needs no clone.
    shipped: bool = False
    #: Only the cross-file rules' reference shape asks for these.
    accessor: str = ""
    provider: str = ""


def _shipped(access: Access, language: str, member: Node) -> bool:
    """PHP: ``php_const.toml`` folds ``X::NAME`` below the declaring body, and
    ``self::``/``static::`` anywhere in the file."""
    if language != "php":
        return False
    if access.value.named_children[0].type == "relative_scope":
        return True
    declaration = next(
        (
            n for n in preorder(_root(member))
            if n.type == "const_declaration" and (found := _php_member(n)) is not None and found[0] == _text(member)
        ),
        None,
    )
    scope = None if declaration is None else declaration.parent
    current = access.value.parent
    while scope is not None and current is not None:
        if current.id == scope.id and scope.type in ("declaration_list", "program"):
            return True
        current = current.parent
    return False


def reads(
    root: Node, language: str, names: Iterable[str], is_read: Callable[[Node], bool], path: str | None
) -> list[Read]:
    """Every flag read of one of ``names`` through an owner, in source order.
    ``is_read`` says whether an access is the key argument of a read."""
    wanted = set(names)
    if language not in _ACCESS or not wanted:
        return []
    found: list[Read] = []
    for node in preorder(root):
        if node.named_child_count or _text(node) not in wanted:
            continue
        access = access_of(node, language)
        if access is None or not is_read(access.value):
            continue
        _, reason = judge(node, language, path)
        found.append(
            Read(
                access.owner, _text(node), node.start_point[0] + 1, reason, _text(access.value),
                shipped=reason is None and _shipped(access, language, node),
            )
        )
    return found


def cloneable(found: Iterable[Read]) -> list[Read]:
    """One proven read per spelling that needs a clone. A clone matches its
    owner's TEXT anywhere in the file, so a spelling with an unproven read
    beside a proven one gets none."""
    found = list(found)
    unproven = {(r.owner, r.member) for r in found if r.reason is not None}
    kept: dict[tuple[str, str], Read] = {}
    for read in found:
        if read.reason is None and not read.shipped and (read.owner, read.member) not in unproven:
            kept.setdefault((read.owner, read.member), read)
    return list(kept.values())


#: The owner's slot in the Java and Swift reader templates, which name the
#: node types a type's name takes. ``this`` and ``self`` are other nodes, and
#: the owner's exact text is compared beside it.
_OWNER_SLOTS = (
    ("object: (identifier) @key_owner", "object: (_) @key_owner"),
    ("[(simple_identifier) (navigation_expression)] @key_owner", ". (_) @key_owner"),
)


def template(text: str) -> str:
    """A reader template with the owner slot open to any expression."""
    for narrow, wide in _OWNER_SLOTS:
        text = text.replace(narrow, wide)
    return text


def file_reads(path: str, language: str, flag_key: str, accessors: Iterable[str]) -> list[Read]:
    """:func:`key_const.owner_reads` of the file at ``path``."""
    from flag_cleanup import key_const, syntax

    if language not in LANGUAGES:
        return []
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    with key_const.go_file(path):
        root = syntax._parse(source, language)
        return key_const.owner_reads(root, source.encode("utf-8"), language, flag_key, accessors)


def rules_by_path(
    paths: Iterable[str], language: str, flag_key: str, accessors: tuple[str, ...], rules_dir: Path
) -> dict[str, str]:
    """Per file with a proven own-owner read, the rules to put in front of its
    const rules: the cross-file reader template's ``qualified`` blocks, cloned
    per owner text and accessor. A file with none is absent, and runs under
    the shipped rules exactly. Kotlin has no template: its reads are marked by
    the pre-pass (:func:`marked_texts`)."""
    if language not in LANGUAGES or language == "kt":
        return {}
    from flag_cleanup import rule_synthesis

    found: dict[str, str] = {}
    text = None
    for path in dict.fromkeys(paths):
        reads_here = file_reads(path, language, flag_key, accessors)
        for read in reads_here:
            if read.reason is not None:
                logger.warning(
                    "%s: the flag is read as `%s` (line %d), and that read is not folded: %s",
                    path, read.text, read.line, read.reason,
                )
        chosen = cloneable(reads_here)
        if chosen:
            if text is None:
                text = template((rules_dir / f"{language}_xconst.toml").read_text(encoding="utf-8"))
            found[path] = rule_synthesis.cross_file_key_rules("", text, chosen, accessors=accessors)
    return found


def warn_python_attributes(paths: Iterable[str], flag_key: str, accessors: Iterable[str]) -> None:
    """Name each read of a class attribute holding the key (``A.KEY``,
    ``self.KEY``, ``cls.KEY``, an enum's ``A.KEY.value``) in its own file.
    Any code can assign such an attribute, so only the plain key classes and
    enums the cross-file rules prove are folded; ``paths`` are the files they
    did not."""
    from flag_cleanup import cross_file_python_enums as enums
    from flag_cleanup import syntax

    accessors = frozenset(accessors)
    for path in dict.fromkeys(paths):
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if flag_key not in source:
            continue
        root = syntax._parse(source, "python")
        names = {
            _text(n.child_by_field_name("left"))
            for n in preorder(root)
            if n.type == "assignment"
            and n.parent.type == "expression_statement"
            and n.parent.parent.type == "block"
            and n.parent.parent.parent.type == "class_definition"
            and _python_key(n.child_by_field_name("right")) == flag_key
        }
        for node in preorder(root) if names else ():
            if node.type != "attribute":
                continue
            member = node
            if _text(node.child_by_field_name("attribute")) == "value":
                member = node.child_by_field_name("object")
            if (
                member.type == "attribute"
                and _text(member.child_by_field_name("attribute")) in names
                and enums._is_read_at(node, accessors, positioned=False)
            ):
                logger.warning(
                    "%s: the flag is read as `%s` (line %d), and that read is not folded: "
                    "a class attribute can be assigned by any code, and the run cannot prove that none does",
                    path, _text(node), node.start_point[0] + 1,
                )


def _python_key(value: Node | None) -> str | None:
    """The text of the plain string ``value`` is, one pair of parentheses taken off."""
    from flag_cleanup import key_const

    literal = key_const.python_key_literal(value)
    content = [c for c in literal.named_children if c.type == "string_content"] if literal is not None else []
    return _text(content[0]) if len(content) == 1 else None


def placed(
    with_const: list[str], kept: list[str], reader_const: frozenset[str], language: str, flag_key: str,
    accessors: tuple[str, ...], keep: frozenset[str],
) -> tuple[list[str], list[str], frozenset[str]]:
    """``(with_const, kept declarations, reader_const)`` with each file moved
    whose own reads fold on other terms than its bare ones:

    * Swift, PHP: a file whose declaration must stay (:func:`_stays`, or it is
      in ``keep``) folds its reads and keeps it;
    * Ruby: a constant can be given another value from any file, so a read
      through the owner folds only where a read of it from another file would,
      with every mention of the constant in the checkout proven. A file kept by
      some mention folds none.
    """
    if language == "ruby":
        return with_const, [p for p in kept if not _folds(p, language, flag_key, accessors)], reader_const
    if language not in ("swift", "php"):
        return with_const, kept, reader_const
    stay = {
        p for p in dict.fromkeys([*with_const, *reader_const])
        if p in keep or _stays(p, language, flag_key, accessors)
    }
    return (
        [p for p in with_const if p not in stay],
        [*kept, *(p for p in with_const if p in stay)],
        frozenset(p for p in reader_const if p not in stay),
    )


def _folds(path: str, language: str, flag_key: str, accessors: tuple[str, ...]) -> list[Read]:
    return cloneable(file_reads(path, language, flag_key, accessors))


def _stays(path: str, language: str, flag_key: str, accessors: tuple[str, ...]) -> bool:
    """Whether the declaration has to stay when its reads fold.

    Swift: an instance constant read as ``self.key``. It is part of what
    ``Codable`` and ``Mirror`` see of the type, without its name being spelled.
    PHP: the file looks the constant up by a string
    (``constant('Keys::KEY')``)."""
    from flag_cleanup import key_const, own_file_php, syntax

    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if language == "swift" and not _folds(path, language, flag_key, accessors):
        return False
    root = syntax._parse(source, language)
    consts = key_const.key_consts(root, source.encode("utf-8"), language, flag_key)
    if language == "php":
        return any(own_file_php.named_in_text(root, c.name) for c in consts)
    return any(
        c.declaration.parent.type in ("class_body", "enum_class_body") and not _swift_is_static(c.declaration)
        for c in consts
    )


def marked_texts(
    paths: Iterable[str], language: str, flag_key: str, accessors: tuple[str, ...],
    external: dict[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    """Kotlin: ``external`` (the argument texts proven to mean the key, per
    file) with each file's own proven ``Owner.NAME`` texts added."""
    if language != "kt":
        return external
    merged = dict(external)
    for path in paths:
        texts = {f"{r.owner}.{r.member}" for r in cloneable(file_reads(path, language, flag_key, accessors))}
        if texts:
            merged[path] = merged.get(path, frozenset()) | texts
    return merged


def grouped(paths: Iterable[str], own_rules: dict[str, str]) -> list[tuple[str, list[str]]]:
    """``paths`` by the rules each runs in front of its const rules; the files
    with none first, together, as before."""
    groups: dict[str, list[str]] = {"": []}
    for path in paths:
        groups.setdefault(own_rules.get(path, ""), []).append(path)
    return [(text, members) for text, members in groups.items() if members]
