"""Gate 2 for the KEY-const path: the flag key hoisted to a named constant.

    private const string FlagKey = "old-checkout";           // C#
    const oldCheckout = "old-checkout"                       // Go
    private static final String FLAG_KEY = "old-checkout";   // Java

Hoisting the key is the conventional thing to do in every typed language this
tool supports, and every seed rule in ``rules/<base>.toml`` anchors a string
LITERAL first argument -- so an identifier there is not a weak match, it is
structurally unmatchable. Before a ``<base>_const.toml`` exists for a language,
such a file reports ``no-changes``: no pull request, and nothing anywhere
saying why. That silent no-op is the whole reason this module exists (#2671,
after #2525 closed it for C# alone).

**What this module is NOT.** It does not rewrite anything. The rewriting lives
in ``rules/<base>_const.toml``, which resolves the key at MATCH time through an
``enclosing_node`` filter and only ever edits the fold and the deletion. This
module is the pre-flight check that decides, per file, whether those rules may
run at all -- the runner partitions its candidate list on :func:`path_is_safe`
and invokes the engine twice.

**Why the safety argument is shared and the grammar is not.** Every language
withholds for the same TWO reasons, and both are parses-but-wrong, so Gate 1's
re-parse sees neither:

1. **Wrong branch.** The rules' ``enclosing_node`` filter finds the declaration
   from anywhere inside the enclosing scope, INCLUDING a narrower scope that
   shadows the name with a different key. That other flag's read then folds to
   THIS flag's value. Valid source, no ERROR nodes, and the diff looks right.
2. **Dangling reference.** The delete rule removes the declaration. Anything
   else still reading the name -- a log line, a map literal, an accessor call --
   then does not resolve. That is a name-resolution error one layer below
   anything a re-parse can see.

So the rule is the same everywhere: **the name must be bound exactly once, and
every remaining reference to it must be a read these rules themselves remove.**
That loop is :func:`path_is_safe` and is written once. What differs per language
is only which nodes declare a constant, which occurrences of a name BIND rather
than reference it, and which call shapes the const rules will actually remove --
so each language contributes a :class:`_Profile` of four small functions and
nothing else. Copying the loop per language is how the two halves would drift
apart, and a drift here is silent by construction.

Withholding is all-or-nothing per file on purpose: folding the read but keeping
the declaration would leave a string whose text makes every later run report
the flag as still referenced, forever.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable

from tree_sitter import Node

from flag_cleanup import dead_branches, kotlin_sentinel, own_file_keys, rule_synthesis, ts_defaults_tables, ts_flag_maps, ts_prototype, ts_saga_calls, ts_syntax
from flag_cleanup.tree_walk import preorder

__all__ = ["KeyConst", "path_is_safe", "removable_reads", "supported_languages", "key_consts", "withheld_reason"]


@dataclass(frozen=True)
class KeyConst:
    """One resolvable hoisted flag key.

    ``name_nodes`` is the declaration's own naming occurrence(s), carried
    explicitly rather than re-derived while walking: a reference and a
    declaration are frequently the SAME node type (Go's ``identifier``, Ruby's
    ``constant``), so the only reliable discriminator is node identity, and it
    has to be captured where the declaration was recognised.

    Compared by ``.id``, never by ``is``: tree-sitter returns a FRESH ``Node``
    object from every accessor call, so an identity test silently never
    matches. That exact defect made the C# gate vacuously true for every file
    -- it presents as the gate not existing rather than as a failure. See
    ``test_the_declarator_name_is_found_by_id_not_by_identity``.
    """

    name: str
    declaration: Node
    name_nodes: tuple[Node, ...]


@dataclass(frozen=True)
class _Profile:
    """Everything language-specific about resolving a hoisted flag key.

    ``key_consts`` -- every constant in the file whose initialiser is exactly
    the flag key. It must accept only what the matching ``<base>_const.toml``
    accepts: looser here and the delete rule strands a live reference, tighter
    and a file is withheld that the rules could have cleaned.

    ``is_reference`` -- whether a node is an occurrence of the name at all.
    Most languages spell one as a bare ``identifier``, but PHP reaches a class
    constant through ``self::NAME`` and Ruby capitalises, so the node type is
    part of the profile rather than assumed.

    ``is_binding`` -- whether that occurrence INTRODUCES the name (a
    declarator, a parameter, a loop or ``catch`` variable, an import) rather
    than reading it. Used only to count bindings; the count must be one.

    ``is_removable_read`` -- whether this reference is a flag read the const
    rules will themselves delete. Mirrors those rules exactly, INCLUDING the
    clones generated for the run's ``accessors``: it is handed that set and
    must accept a wrapper's call exactly when a clone of the const rules would
    remove it. The two widen together or not at all -- a gate that counted an
    accessor read as removable without a rule to remove it would let the delete
    rule strand a live reference, and a rule without the gate is inert, since
    the whole file is withheld before it runs (#2730).

    ``withholds`` -- optional, a whole-file veto for what the per-reference loop
    cannot express: it is handed every hoisted key and returns ``True`` to
    withhold the file whatever the count says. Swift needs it because a bare
    name can mean a member of an enclosing type's supertype, which no binding
    in the file shows.

    Exactly one of ``is_binding`` (per node) or ``binding_ids`` (whole tree at
    once) must be supplied. The second exists for TypeScript, whose binding
    rules are already written -- and carefully reasoned about -- in
    ``ts_syntax.binding_nodes``; re-deriving them per node is precisely the
    duplication that leaked twice there.
    """

    key_consts: Callable[[Node, bytes, str], list[KeyConst]]
    is_reference: Callable[[Node, bytes, str], bool]
    is_removable_read: Callable[[Node, frozenset[str]], bool]
    is_binding: Callable[[Node], bool] | None = None
    binding_ids: Callable[[Node], set[int]] | None = None
    withholds: Callable[[Node, bytes, list[KeyConst]], bool] | None = None
    #: Asked only by a ``fold_only`` question, which lets every other use of
    #: the name stand: the reason the file is still withheld (a spelling of
    #: the name that is not a read of it, a scope the name could resolve to
    #: something else in), or ``None``. An allow-list of read positions, so a
    #: binder this module does not know is refused rather than folded under.
    fold_only_withholds: Callable[[Node, bytes, list[KeyConst]], str | None] | None = None
    #: The block a LOCAL key constant is scoped to, or ``None`` for one that is
    #: not local. A local's name means the constant only after its declaration
    #: and inside that block: before it, or outside, the same name resolves to
    #: something else (a package constant, an inherited field), which the
    #: binding count cannot see because it is declared in another file.
    local_scope: Callable[[KeyConst], Node | None] | None = None
    #: Optional: the reason ``withholds`` gave, worded for the log, when it
    #: has one to give (``None`` falls back to a generic one).
    withholds_reason: Callable[[Node, bytes, list[KeyConst]], str | None] | None = None


# Populated at the bottom of this module, once every profile function exists.
_PROFILES: dict[str, _Profile] = {}


def supported_languages() -> frozenset[str]:
    """Languages with a key-const profile, i.e. with key-const rules shipped.

    A language absent here is trivially safe -- there are no rules to withhold.
    """
    return frozenset(_PROFILES)


def key_consts(root: Node, source_bytes: bytes, language: str, flag_key: str) -> list[KeyConst]:
    """Every hoisted key in the file, for tests that pin the grammar reading.

    Pinned directly because a vacuously-empty result makes the whole gate
    vacuously ``True``, and a gate that is vacuously true is indistinguishable
    from a gate that is working.
    """
    profile = _PROFILES.get(language)
    return [] if profile is None else profile.key_consts(root, source_bytes, flag_key)


def _walk(node: Node):
    """Every node under ``node``, parents first, in source order."""
    return preorder(node)


def path_is_safe(
    root: Node,
    source_bytes: bytes,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] | frozenset[str] = (),
    treatment: bool | None = None,
    kept_branches: bool = False,
    fold_only: bool = False,
) -> bool:
    """Whether the key-const rules may run over this file.

    ``False`` withholds the whole ``<base>_const.toml`` for this file: no fold
    and no deletion, which costs one uncleaned declaration and is always safe.

    ``accessors`` is the run's configured wrapper names. It MUST be the same set
    the runner cloned the const rules for: those clones remove a wrapper's read
    of a hoisted key, so a reference to one is removable and no longer a reason
    to withhold. Passing it here and not to the clones (or the reverse) is the
    only way this gets dangerous -- see :class:`_Profile` (#2730).

    Files with no hoisted key at all are trivially safe -- the const rules match
    nothing in them. That is also the overwhelmingly common case, so this
    returns after one walk for almost every file the runner hands it.

    ``treatment``, when given, leaves out a reference inside a block the fold
    of one of the file's own removable reads deletes (see
    :func:`dead_references`): it goes with the block. The runner must then
    check the rewritten file, since this only predicts the fold.

    ``kept_branches``, with a ``treatment``, also leaves out a reference inside
    the block the fold KEEPS. That answers a different question: not "may the
    declaration go" but "does anything beyond the file's own reads stop the
    reads from folding when the declaration is kept". The caller must then
    strip the delete rules (see ``_FOLDS_KEPT_CONSTANTS``).

    ``fold_only`` asks the narrowest question: is every hoisted name bound
    exactly once. Its references may then be anything (a log line, a defaults
    map entry): the caller strips the delete rules, so the declaration stays
    and every other use of it keeps resolving. Only a language whose constant
    cannot be reassigned may ask it, and the profile's ``fold_only_withholds``
    must then also hold: every other spelling of the name is a read of it.
    """
    return (
        withheld_reason(
            root, source_bytes, language, flag_key, accessors, treatment, kept_branches, fold_only
        )
        is None
    )


#: What :func:`withheld_reason` says of a name bound more than once.
DECLARED_TWICE = "is declared more than once in the file"


def withheld_reason(
    root: Node,
    source_bytes: bytes,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] | frozenset[str] = (),
    treatment: bool | None = None,
    kept_branches: bool = False,
    fold_only: bool = False,
) -> str | None:
    """Why :func:`path_is_safe` withholds this file, worded for the run's log
    (it names the constant, and the line where one is known), or ``None`` when
    it does not. The same question, answered with its reason: a file withheld
    with a flag read left in it must say so, or the refusal reads exactly like
    "nothing matched"."""
    accessor_names = frozenset(accessors)
    profile = _PROFILES.get(language)
    if profile is None:
        return None
    consts = profile.key_consts(root, source_bytes, flag_key)
    if not consts:
        return None
    names = ", ".join(dict.fromkeys(c.name for c in consts))
    if profile.withholds is not None and profile.withholds(root, source_bytes, consts):
        specific = (
            profile.withholds_reason(root, source_bytes, consts)
            if profile.withholds_reason is not None
            else None
        )
        return specific or (
            f"key constant {names} is in a shape the run keeps whole in this language "
            "(a reason is logged above where one is known)"
        )
    if fold_only and profile.fold_only_withholds is not None:
        reason = profile.fold_only_withholds(root, source_bytes, consts)
        if reason is not None:
            return reason
    blocks = (
        _dead_blocks(root, source_bytes, language, consts, profile, accessor_names, treatment)
        if treatment is not None and dead_branches.supported(language)
        else []
    )
    kept_blocks = (
        _dead_blocks(root, source_bytes, language, consts, profile, accessor_names, not treatment)
        if kept_branches and treatment is not None and dead_branches.supported(language)
        else []
    )
    sink = _KEPT_SINK.get()

    def set_aside(node: Node) -> bool:
        if dead_branches.inside(node, blocks):
            return True
        # A mention whose value cannot reach a read keeps the constant wherever
        # it stands, in a `catch` around the read as in the branch kept.
        if sink is not None:
            return kept_branches and sink(node, dead_branches.inside(node, kept_blocks))
        return dead_branches.inside(node, kept_blocks)

    def left_gate(node: Node) -> bool:
        """An accessor's attribute goes by a delete rule, which a run keeping
        the constant drops, so the gate would stay."""
        if sink is None or not kept_branches:
            return False
        while node is not None and node.type != "attribute":
            node = node.parent
        return node is not None

    declared_ids = {node.id for const in consts for node in const.name_nodes}
    # Computed once for the whole file rather than per candidate node.
    binding_ids = profile.binding_ids(root) if profile.binding_ids is not None else None

    def _binds(node: Node) -> bool:
        if binding_ids is not None:
            return node.id in binding_ids
        return profile.is_binding is not None and profile.is_binding(node)

    for const in consts:
        bindings = 0
        references: list[Node] = []
        for node in _walk(root):
            if not profile.is_reference(node, source_bytes, const.name):
                continue
            if node.id in declared_ids or _binds(node):
                bindings += 1
                continue
            references.append(node)
        # Exactly one: a second binder means a reference may resolve to
        # something other than the declaration the rules matched, and the
        # `enclosing_node` filter cannot tell the difference.
        if bindings != 1:
            return (
                f"key constant {const.name} {DECLARED_TWICE} "
                f"(line {const.name_nodes[0].start_point[0] + 1} and another), so a read "
                "of it may mean the other declaration"
            )
        scope = profile.local_scope(const) if profile.local_scope is not None else None
        if scope is not None:
            outside = next(
                (
                    node
                    for node in references
                    if node.start_byte < const.declaration.end_byte or node.end_byte > scope.end_byte
                ),
                None,
            )
            if outside is not None:
                return (
                    f"key constant {const.name} is local (line "
                    f"{const.name_nodes[0].start_point[0] + 1}), and the name is also spelled "
                    f"at line {outside.start_point[0] + 1}, before its declaration or outside "
                    "its block, where it means something else"
                )
        if fold_only:
            continue
        other = next(
            (
                node
                for node in references
                if not (
                    dead_branches.inside(node, blocks)
                    if profile.is_removable_read(node, accessor_names) and left_gate(node)
                    else profile.is_removable_read(node, accessor_names) or set_aside(node)
                )
            ),
            None,
        )
        if other is not None:
            access, unproven = own_file_keys.judge(other, language, _GO_FILE.get())
            is_argument = _KEY_ARGUMENTS.get(language)
            if unproven is not None and is_argument is not None and is_argument(access.value, accessor_names):
                return (
                    f"key constant {const.name} is read as `{_text(access.value, source_bytes)}` at line "
                    f"{other.start_point[0] + 1}, and {unproven}"
                )
            return (
                f"key constant {const.name} is also used at line {other.start_point[0] + 1}, "
                "outside a flag read the run removes"
            )
    return None


def removable_reads(
    root: Node, source_bytes: bytes, language: str, flag_key: str, accessors: tuple[str, ...] = ()
) -> list[tuple[str, int, bool]]:
    """``(constant name, line, ambiguous)`` for every read of a hoisted key
    that the const rules would fold, in source order: what a withheld file
    leaves unfolded. ``ambiguous`` when the file binds that name more than
    once (a parameter, a local, a pattern), so the read may mean the other."""
    profile = _PROFILES.get(language)
    if profile is None:
        return []
    consts = profile.key_consts(root, source_bytes, flag_key)
    accessor_names = frozenset(accessors)
    declared = {node.id for const in consts for node in const.name_nodes}
    binding_ids = profile.binding_ids(root) if profile.binding_ids is not None else None

    def _binds(node: Node) -> bool:
        if binding_ids is not None:
            return node.id in binding_ids
        return profile.is_binding is not None and profile.is_binding(node)

    bound: dict[str, int] = {}
    reads: list[tuple[str, Node]] = []
    for node in _walk(root):
        const = next((c for c in consts if profile.is_reference(node, source_bytes, c.name)), None)
        if const is None:
            continue
        if node.id in declared or _binds(node):
            bound[const.name] = bound.get(const.name, 0) + 1
        elif profile.is_removable_read(node, accessor_names):
            reads.append((const.name, node))
    return [(name, node.start_point[0] + 1, bound.get(name, 0) > 1) for name, node in reads]


def dead_references(
    root: Node,
    source_bytes: bytes,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] | frozenset[str],
    treatment: bool,
) -> dict[str, list[Node]]:
    """Per hoisted key's name, the references the gate leaves out under
    ``treatment``: neither a binding nor a removable read, and inside a block
    the fold of a removable read deletes. The runner asks it of the original
    file, then checks none of those names is still referenced once the
    declaration is gone (:func:`dangling_names`)."""
    profile = _PROFILES.get(language)
    if profile is None or not dead_branches.supported(language):
        return {}
    consts = profile.key_consts(root, source_bytes, flag_key)
    if not consts:
        return {}
    blocks = _dead_blocks(root, source_bytes, language, consts, profile, frozenset(accessors), treatment)
    if not blocks:
        return {}
    accessor_names = frozenset(accessors)
    found: dict[str, list[Node]] = {}
    for const in consts:
        for node in _walk(root):
            # A binding inside the block is no concern here: it already
            # withholds the file in `path_is_safe`, whose count it breaks.
            if (
                dead_branches.inside(node, blocks)
                and profile.is_reference(node, source_bytes, const.name)
                and not profile.is_removable_read(node, accessor_names)
            ):
                found.setdefault(const.name, []).append(node)
    return found


def dangling_names(
    root: Node, source_bytes: bytes, language: str, flag_key: str, names: set[str]
) -> set[str]:
    """Which of ``names`` the file still references although it no longer
    declares them as a hoisted key: what a deleted declaration left behind."""
    profile = _PROFILES.get(language)
    if profile is None or not names:
        return set()
    declared = {const.name for const in profile.key_consts(root, source_bytes, flag_key)}
    return {
        name
        for name in names - declared
        if any(profile.is_reference(node, source_bytes, name) for node in _walk(root))
    }


def dead_reference_survived(
    original: str,
    rewritten: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] | frozenset[str],
    treatment: bool,
) -> bool:
    """Whether a name :func:`path_is_safe` let go with a deleted block, or
    counted as read through its owner in its own file, is still referenced in
    ``rewritten`` while its declaration is gone. The check that makes leaving
    it out safe."""
    if flag_key not in original or language not in _PROFILES:
        return False
    from flag_cleanup import syntax

    parse = ts_syntax._parse if language in ("ts", "tsx", "js") else syntax._parse
    root, before = parse(original, language), original.encode("utf-8")
    left_out = set(dead_references(root, before, language, flag_key, accessors, treatment))
    left_out |= {read.member for read in owner_reads(root, before, language, flag_key, accessors)}
    if not left_out:
        return False
    data = rewritten.encode("utf-8")
    return bool(
        dangling_names(parse(rewritten, language), data, language, flag_key, left_out)
    )


def _dead_blocks(
    root: Node,
    source_bytes: bytes,
    language: str,
    consts: list[KeyConst],
    profile: _Profile,
    accessor_names: frozenset[str],
    treatment: bool,
) -> list[tuple[int, int]]:
    """The blocks the fold of a removable read of one of ``consts`` deletes:
    the read must be the call that is an ``if``'s whole condition, not one
    nested inside it.

    A read through a NEGATED accessor (:func:`rule_synthesis.negating`)
    returns the served value's opposite, so its blocks are the ones the
    OTHER treatment deletes. A read is negated when only the negated names
    make it removable: an SDK callee never is (``with_accessors`` refuses a
    negated name equal to one)."""
    negated = frozenset(name for name in accessor_names if rule_synthesis.is_negated(name))
    positive = accessor_names - negated

    def reads(names: frozenset[str], exclude: frozenset[str] | None) -> Callable[[Node], bool]:
        def is_read(call: Node) -> bool:
            for node in _walk(call):
                if (
                    any(profile.is_reference(node, source_bytes, const.name) for const in consts)
                    and profile.is_removable_read(node, names)
                    and (exclude is None or not profile.is_removable_read(node, exclude))
                    and dead_branches.nearest_call(node, language) is not None
                    and dead_branches.nearest_call(node, language).id == call.id
                ):
                    return True
            return False

        return is_read

    blocks = dead_branches.dead_blocks(root, language, treatment, reads(positive, None))
    if negated:
        blocks = blocks + dead_branches.dead_blocks(root, language, not treatment, reads(accessor_names, positive))
    return blocks


def _text(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _is_named_identifier(node: Node, source_bytes: bytes, name: str, types: tuple[str, ...]) -> bool:
    return node.type in types and _text(node, source_bytes) == name


def _first_argument_of(identifier: Node, argument_type: str, list_type: str) -> Node | None:
    """The invocation whose FIRST argument is ``identifier``, or ``None``.

    ``argument_type`` is the wrapper a language puts around an argument (C#
    ``argument``, PHP ``argument``) or the identifier's own type where there is
    no wrapper (Go, Java, TypeScript pass expressions directly). Anchoring on
    the first argument mirrors the leading ``.`` anchor in every const query.
    """
    node = identifier
    if argument_type != identifier.type:
        node = identifier.parent
        if node is None or node.type != argument_type:
            return None
    argument_list = node.parent
    if argument_list is None or argument_list.type != list_type:
        return None
    if not argument_list.named_children or argument_list.named_children[0].id != node.id:
        return None
    return argument_list.parent


def _own_owner_read(
    name: Node,
    accessors: frozenset[str],
    language: str,
    is_argument: Callable[[Node, frozenset[str]], bool],
) -> bool:
    """Whether the mention ``name`` is a read the rules remove: bare, or the
    member of an ``Owner.NAME`` proven to be this file's own constant
    (:mod:`flag_cleanup.own_file_keys`), which a clone of the reader rules
    folds."""
    access = own_file_keys.access_of(name, language)
    if access is None:
        return is_argument(name, accessors)
    # The proof last: it may read the checkout.
    return is_argument(access.value, accessors) and own_file_keys.judge(name, language, _GO_FILE.get())[1] is None


#: Per language, whether an expression is the key argument of a read.
_KEY_ARGUMENTS: dict[str, Callable[[Node, frozenset[str]], bool]] = {}


def owner_reads(
    root: Node, source_bytes: bytes, language: str, flag_key: str, accessors: Iterable[str] = ()
) -> list[own_file_keys.Read]:
    """The reads of the file's own key constants written ``Owner.NAME``, each
    with why it is not proven, if it is not."""
    is_argument = _KEY_ARGUMENTS.get(language)
    if is_argument is None:
        return []
    names = frozenset(accessors)
    consts = key_consts(root, source_bytes, language, flag_key)
    return own_file_keys.reads(
        root, language, {c.name for c in consts}, lambda value: is_argument(value, names), _GO_FILE.get()
    )


# ===========================================================================
# C#  --  `private const string FlagKey = "old-checkout";`   (#2525)
# ===========================================================================

#: The SHIPPED C# call names whose FIRST argument is a flag key that
#: ``csharp_const.toml`` will itself replace. The run's ``accessors`` are added
#: on top of it by :func:`_csharp_is_removable_read`, never baked in here: they
#: are per-run input, and the set they widen has to stay readable as "what the
#: shipped rules cover".
#:
#: They may only be added because ``csharp_const.toml`` is now CLONED per
#: accessor too (#2730). Before that the clones existed for the literal-key
#: seeds in ``csharp.toml`` alone, so an accessor call reading the const
#: survived the transform and counting it as removable would have deleted a
#: declaration that was still referenced. Widening this set without the clones
#: -- or emitting the clones without widening it -- is how this breaks in
#: either direction.
_CSHARP_FLAG_READ_CALLEES = frozenset({"BoolVariation", "GetBooleanValueAsync"})

#: Grammar fields that INTRODUCE a C# name.
_CSHARP_BINDING_PARENTS = (
    "variable_declarator",
    "parameter",
    "catch_declaration",
    "foreach_statement",
    "declaration_expression",
    "tuple_element",
    "from_clause",
    "let_clause",
    "join_clause",
    "query_continuation",
    "singleton_variable_designation",
)


def _csharp_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const string`` whose value is ``flag_key``, as a literal or as
    ``nameof(flag_key)``.

    Both `field_declaration` (class level) and `local_declaration_statement`
    (inside a method) qualify, matching the two shapes ``csharp_const.toml``
    queries. ``const`` is required rather than merely preferred: `static
    readonly` is not a compile-time constant and may be assigned in a static
    constructor, so its value cannot be resolved by reading the declaration.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type not in ("field_declaration", "local_declaration_statement"):
            continue
        modifiers = [
            _text(c, source_bytes) for c in node.children if c.type == "modifier"
        ]
        if "const" not in modifiers:
            continue
        declaration = next(
            (c for c in node.children if c.type == "variable_declaration"), None
        )
        if declaration is None:
            continue
        declarators = [
            c for c in declaration.named_children if c.type == "variable_declarator"
        ]
        # Exactly one, mirroring the `. ... .` anchors in the rules: a multi-
        # declarator statement is never matched there, so it must not be
        # treated as resolvable here either.
        if len(declarators) != 1:
            continue
        declarator = declarators[0]
        name = declarator.child_by_field_name("name")
        # `.id`, never `is`: tree-sitter hands back a FRESH Node object per
        # accessor call, so identity comparison never excludes the name node
        # and `value` silently becomes the name itself.
        value = next(
            (c for c in declarator.named_children if name is None or c.id != name.id),
            None,
        )
        if name is None or value is None:
            continue
        if value.type == "invocation_expression":
            content = _csharp_nameof_argument(value)
        elif value.type == "string_literal":
            content = next(
                (c for c in value.named_children if c.type == "string_literal_content"), None
            )
        else:
            continue
        # `""` has no content child. Not a key we could match either way.
        if content is None or _text(content, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(name, source_bytes),
                declaration=declarator,
                name_nodes=(name,),
            )
        )
    return found


def _csharp_nameof_argument(invocation: Node) -> Node | None:
    """The plain name ``nameof(NAME)`` takes, None for any other call."""
    function = invocation.child_by_field_name("function")
    arguments = invocation.child_by_field_name("arguments")
    if function is None or function.type != "identifier" or function.text != b"nameof":
        return None
    if arguments is None or len(arguments.named_children) != 1:
        return None
    argument = arguments.named_children[0]
    if len(argument.named_children) != 1 or argument.named_children[0].type != "identifier":
        return None
    return argument.named_children[0]


def _csharp_lambda_parameter_name(lambda_node: Node) -> str | None:
    """The single parameter name of ``lambda_node``, or ``None``.

    Covers the three spellings a mock setup is written in: ``c => ...``
    (`implicit_parameter`), ``(c) => ...`` and ``(IClient c) => ...`` (both
    `parameter_list`). In the typed form the name is the LAST identifier under
    the `parameter` -- the first is the type -- which is also why the rules'
    query anchors its capture with a trailing ``.``.
    """
    parameters = lambda_node.child_by_field_name("parameters")
    if parameters is None:
        return None
    if parameters.type == "implicit_parameter":
        return parameters.text.decode("utf-8")
    if parameters.type != "parameter_list":
        return None
    params = [c for c in parameters.named_children if c.type == "parameter"]
    if len(params) != 1:
        return None
    identifiers = [c for c in params[0].named_children if c.type == "identifier"]
    return identifiers[-1].text.decode("utf-8") if identifiers else None


def _csharp_is_mock_expression_read(invocation: Node) -> bool:
    """Whether ``invocation`` is a call *described* to a mock, not performed.

    ``client.Setup(c => c.BoolVariation(FlagKey, ...))`` passes an
    ``Expression<Func<T, bool>>``: the text of the call IS the payload, so
    folding it to a literal breaks the setup without breaking the build. The
    discriminator is that the read's receiver is the lambda's own parameter --
    the shape of "describe a call on the mock" in any library that takes an
    expression tree, and not the shape of a genuine ``Func<>`` lambda, which
    reads the flag off a captured client.

    Kept deliberately in lockstep with the ``not_enclosing_node`` guard on the
    seed rules in ``csharp.toml`` / ``csharp_const.toml``: this half decides
    whether Gate 2 withholds the const path, that half decides whether the
    engine folds the read, and a disagreement between them is what would let
    the delete rule strand a live reference.
    """
    lambda_node = invocation.parent
    if lambda_node is None or lambda_node.type != "lambda_expression":
        return False
    body = lambda_node.child_by_field_name("body")
    if body is None or body.id != invocation.id:
        return False
    function = invocation.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return False
    receiver = function.child_by_field_name("expression")
    if receiver is None or receiver.type != "identifier":
        return False
    return receiver.text.decode("utf-8") == _csharp_lambda_parameter_name(lambda_node)


def _csharp_attribute_name(attribute: Node) -> str:
    """An attribute's name as an ``accessors`` entry spells it: ``FeatureGate``
    for ``Mvc.FeatureGateAttribute``."""
    name = attribute.child_by_field_name("name")
    assert name is not None and name.text is not None
    last = name.text.decode("utf-8").rsplit(".", 1)[-1]
    return last.removesuffix("Attribute") or last


def _csharp_is_gate_argument(argument: Node, accessors: frozenset[str]) -> bool:
    """Whether ``argument``, an ``attribute_argument``, is all that an attribute
    gate takes. :mod:`flag_cleanup.csharp_gates` removes such a gate."""
    arguments = argument.parent
    attribute = arguments.parent if arguments is not None else None
    return (
        attribute is not None
        and attribute.type == "attribute"
        and len(argument.named_children) == 1
        and len(arguments.named_children) == 1
        and _csharp_attribute_name(attribute) in accessors
    )


def _csharp_names_itself(identifier: Node) -> bool:
    """Whether ``identifier`` is the ``Beta`` in ``Beta = nameof(Beta)``, which
    goes with the declaration."""
    current = identifier
    for _ in range(3):  # argument, argument_list, invocation_expression
        current = current.parent if current is not None else None
    if current is None or current.parent is None or current.type != "invocation_expression":
        return False
    declarator = current.parent
    argument = _csharp_nameof_argument(current)
    name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
    return (
        argument is not None
        and argument.id == identifier.id
        and name is not None
        and name.text == identifier.text
    )


def _csharp_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """Whether ``identifier`` is a key argument ``csharp_const.toml`` removes.

    Mirrors those rules exactly -- first argument of a `BoolVariation` call, or
    of a `GetBooleanValueAsync` call that is itself awaited. Anything looser
    would let the delete rule strand a live reference; anything tighter would
    withhold a file the rules could have cleaned.

    A name in ``accessors`` is matched like `BoolVariation` -- plain, not
    awaited-only -- because that is the shape its clone takes. It may also name
    an attribute gate, which a pass after the rules removes.

    The key may also be spelled ``Owner.NAME`` when the owner is declared in
    this file (:func:`_csharp_qualified_by_owner`), which the rules match too.
    """
    argument = identifier
    parent = identifier.parent
    if _csharp_names_itself(identifier):
        return True
    if (
        parent is not None
        and parent.type == "member_access_expression"
        and (name := parent.child_by_field_name("name")) is not None
        and name.id == identifier.id
    ):
        if not _csharp_qualified_by_owner(parent):
            return False
        argument = parent
    if argument.parent is not None and argument.parent.type == "attribute_argument":
        return _csharp_is_gate_argument(argument.parent, accessors)
    invocation = _first_argument_of(argument, "argument", "argument_list")
    if invocation is None or invocation.type != "invocation_expression":
        return False
    function = invocation.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "member_access_expression":
        function = function.child_by_field_name("name")
    if function is None or function.type != "identifier":
        return False
    callee = function.text.decode("utf-8")
    if callee not in _CSHARP_FLAG_READ_CALLEES and callee not in accessors:
        return False
    if callee == "GetBooleanValueAsync":
        # An `await` cannot appear in an expression tree and an `async` lambda
        # cannot be converted to one, so requiring it already rules the mock
        # shape out here -- no second check needed.
        parent = invocation.parent
        return parent is not None and parent.type == "await_expression"
    return not _csharp_is_mock_expression_read(invocation)


#: Types whose body can declare a ``const`` field.
_CSHARP_OWNER_TYPES = frozenset(
    {
        "class_declaration",
        "struct_declaration",
        "interface_declaration",
        "record_declaration",
        "record_struct_declaration",
    }
)
#: Every C# declaration that can introduce a type's simple name.
_CSHARP_TYPE_DECLARATIONS = _CSHARP_OWNER_TYPES | {"enum_declaration", "delegate_declaration"}


def _csharp_namespace_of(node: Node) -> int | None:
    """The id of the nearest block ``namespace`` around ``node``, or None.

    A file-scoped namespace is a sibling of the types, not their ancestor, and
    a file holding one can hold no block namespace, so None stands for it too.
    """
    current = node.parent
    while current is not None:
        if current.type == "namespace_declaration":
            return current.id
        current = current.parent
    return None


def _csharp_qualified_by_owner(access: Node) -> bool:
    """Whether ``access`` (``Owner.NAME``) names the constant declared here.

    Only when ``Owner`` cannot mean anything else at the read: written as
    exactly ``Owner.NAME``; ``Owner`` the one non-generic, top-level type of
    that name in the file, in the read's own namespace (a type in the
    enclosing namespace is found before any ``using``); that type's body
    declaring a field ``NAME`` (bound exactly once in the file, so the key
    constant); and nothing else in the file -- a member, a nested type, a
    local, a parameter, an alias -- spelling a declaration of ``Owner``,
    which C# would find first. A member of that name inherited from a type
    in another file is not visible from here.
    """
    owner_node = access.child_by_field_name("expression")
    member = access.child_by_field_name("name")
    if owner_node is None or member is None or owner_node.type != "identifier":
        return False
    owner = owner_node.text.decode("utf-8")
    if access.text.decode("utf-8") != f"{owner}.{member.text.decode('utf-8')}":
        return False
    root = access
    while root.parent is not None:
        root = root.parent
    declared = []
    for node in _walk(root):
        if node.type != "identifier" or node.text != owner_node.text:
            continue
        holder = node.parent
        if holder is None:
            continue
        if holder.type == "type_parameter":
            return False
        name = holder.child_by_field_name("name")
        if name is None or name.id != node.id:
            continue
        if holder.type not in _CSHARP_TYPE_DECLARATIONS:
            return False  # a member, local, parameter or alias named the same
        declared.append(holder)
    if len(declared) != 1:
        return False
    owner_type = declared[0]
    container = owner_type.parent
    if owner_type.type not in _CSHARP_OWNER_TYPES or container is None:
        return False
    if any(c.type == "type_parameter_list" for c in owner_type.children):
        return False
    top_level = container.type == "compilation_unit" or (
        container.type == "declaration_list"
        and container.parent is not None
        and container.parent.type == "namespace_declaration"
    )
    if not top_level or _csharp_namespace_of(owner_type) != _csharp_namespace_of(access):
        return False
    body = owner_type.child_by_field_name("body")
    if body is None:
        return False
    wanted = member.text
    for field in body.named_children:
        if field.type != "field_declaration":
            continue
        for declaration in field.named_children:
            if declaration.type != "variable_declaration":
                continue
            for declarator in declaration.named_children:
                name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if name is not None and name.text == wanted:
                    return True
    return False


def _csharp_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None or parent.type not in _CSHARP_BINDING_PARENTS:
        return False
    name = parent.child_by_field_name("name")
    return name is not None and name.id == node.id


# ===========================================================================
# Go  --  `const oldCheckout = "old-checkout"`
# ===========================================================================

_GO_FLAG_READ_CALLEES = frozenset({"BoolVariation"})

#: The SHIPPED Go call names whose SECOND argument is the key: the OpenFeature
#: client's ``Boolean(ctx, key, default, evalCtx)``. A configured accessor is
#: read in either position, because ``go_const.toml`` is cloned for it from
#: both templates, as ``go.toml``'s literal rules are.
_GO_SECOND_ARGUMENT_READ_CALLEES = frozenset({"Boolean"})

#: Parents whose ``name`` field introduces a Go name.
_GO_NAME_FIELD_PARENTS = (
    "const_spec",
    "var_spec",
    "parameter_declaration",
    "function_declaration",
    "method_declaration",
    "type_parameter_declaration",
)

#: Statements whose ``left`` expression list introduces (or re-assigns) names.
#: A plain ``assignment_statement`` is included deliberately: a Go ``const``
#: cannot be assigned to, so seeing the name on the left of one means the
#: declaration this gate matched is not the constant it appears to be. Counting
#: it as a binding pushes the count past one and refuses, which is the safe
#: direction.
_GO_LEFT_FIELD_PARENTS = (
    "short_var_declaration", "range_clause", "assignment_statement", "receive_statement",
)


def _go_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const`` spec whose value is ``flag_key``.

    Requires exactly one name in the spec, alone in its declaration or one
    entry of a ``const ( ... )`` group. The rules mirror both: the read rules'
    scope and the two delete rules in ``go_const.toml`` match any spec of a
    declaration, and ``value: (expression_list . (...) .)`` bounds the number
    of VALUES -- a Go const spec binds as many names as it has values, so that
    anchor is what makes "one name" true on the rule side.

    Before that anchor existed the two halves disagreed on exactly that
    dimension: ``const a, b = "old-checkout", "other"`` is one spec, so the
    rules matched it, while this function skipped it for having two names. A
    file whose only key const is skipped here looks EMPTY to
    :func:`path_is_safe`, which reports it trivially safe -- so the rules ran
    with no gate at all and the delete rule took ``b`` with it (#2700).

    A spec of a group whose entries depend on their position (``iota``, or an
    entry with no value repeating the one above it) is still RETURNED here, so
    the file is not mistaken for one with no key constant; :func:`_go_withholds`
    then keeps the whole file. Deciding it here instead would make such a file
    look empty and run the rules ungated, the same inversion.

    ``var_declaration`` is a different node type in this grammar, so a mutable
    ``var`` key is structurally excluded rather than needing a guard.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type != "const_declaration":
            continue
        for spec in (c for c in node.named_children if c.type == "const_spec"):
            names = [c for c in spec.named_children if c.type == "identifier"]
            value = spec.child_by_field_name("value")
            if len(names) != 1 or value is None or value.type != "expression_list":
                continue
            literals = [
                c for c in value.named_children if c.type == "interpreted_string_literal"
            ]
            if len(literals) != 1:
                continue
            # The gate's grammar exposes `interpreted_string_literal_content`; the
            # ENGINE's bundled Go grammar does not, which is why the rules match it
            # through a wildcard child instead. Read the content here, and fall
            # back to stripping the quotes so a grammar that drops the child node
            # cannot silently make this gate vacuous.
            content = next(
                (c for c in literals[0].named_children if "content" in c.type), None
            )
            text = (
                _text(content, source_bytes)
                if content is not None
                else _text(literals[0], source_bytes)[1:-1]
            )
            if text != flag_key:
                continue
            found.append(
                KeyConst(
                    name=_text(names[0], source_bytes),
                    declaration=node,
                    name_nodes=(names[0],),
                )
            )
    found.extend(_go_var_holders(root, source_bytes, flag_key))
    return found


def _go_constructor_call(value: Node, source_bytes: bytes) -> Node | None:
    """The ``Ctor("key", ...)`` call a package-level ``var``'s only value is,
    or ``None``: a plain function name or ``pkg.Name``, no type arguments,
    the key an interpreted string literal in the FIRST argument."""
    if value.type != "expression_list" or len(value.named_children) != 1:
        return None
    call = value.named_children[0]
    if call.type != "call_expression" or call.child_by_field_name("type_arguments") is not None:
        return None
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "selector_expression":
        operand = function.child_by_field_name("operand")
        field = function.child_by_field_name("field")
        if operand is None or operand.type != "identifier" or field is None:
            return None
    elif function.type != "identifier":
        return None
    arguments = call.child_by_field_name("arguments")
    if arguments is None or not arguments.named_children:
        return None
    first = arguments.named_children[0]
    if first.type != "interpreted_string_literal":
        return None
    return first


def _go_var_holders(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every package-level ``var NAME = Ctor("flag-key", ...)``: a typed flag
    HANDLE that other files pass to a configured accessor
    (``ff.BoolFlag(ctx, pkg.NAME)``).

    A ``var`` can be reassigned and has an address, which a ``const`` does not,
    so what proves it a holder is that NOTHING else mentions it: in this file
    :func:`_go_withholds` keeps the file when its name occurs anywhere but the
    declaration, and in every other file the cross-file reader refuses any
    mention that is not a read it folds (an assignment, ``&NAME``, ``NAME.f``,
    a call that is not a configured accessor's). Whether the constructor really
    returns a value naming the key is the one thing no syntax proves; it is the
    customer's naming of the constructor by passing the key as its first
    argument."""
    found: list[KeyConst] = []
    for declaration in root.named_children:
        if declaration.type != "var_declaration":
            continue
        specs = [
            spec
            for child in declaration.named_children
            for spec in (child.named_children if child.type == "var_spec_list" else [child])
            if spec.type == "var_spec"
        ]
        for spec in specs:
            names = [c for c in spec.children_by_field_name("name") if c.type == "identifier"]
            value = spec.child_by_field_name("value")
            if len(names) != 1 or value is None:
                continue
            literal = _go_constructor_call(value, source_bytes)
            if literal is None:
                continue
            content = next((c for c in literal.named_children if "content" in c.type), None)
            text = _text(content, source_bytes) if content is not None else _text(literal, source_bytes)[1:-1]
            if text == flag_key and _text(names[0], source_bytes) != "_":
                found.append(
                    KeyConst(
                        name=_text(names[0], source_bytes),
                        declaration=declaration,
                        name_nodes=(names[0],),
                    )
                )
    return found


def go_is_var_holder(const: KeyConst) -> bool:
    return const.declaration.type == "var_declaration"


_GO_FILE: ContextVar[str | None] = ContextVar("go_key_const_file", default=None)


@contextlib.contextmanager
def go_file(path: str | None) -> Iterator[None]:
    """The file the next gate question is about. A Go handle's constructor,
    and a TypeScript or JavaScript holder's class, is proven from the
    repository around the file, so a question asked without one cannot prove
    it and withholds the file (see :func:`_go_withholds`,
    :func:`_ts_withholds`)."""
    token = _GO_FILE.set(None if path is None else str(path))
    try:
        yield
    finally:
        _GO_FILE.reset(token)


#: Which references inside a block the fold KEEPS a ``kept_branches`` question
#: may leave out (C#: :func:`cs_mention_sinks.is_sink`). ``None``: every one.
_KEPT_SINK: ContextVar[Callable[[Node], bool] | None] = ContextVar("kept_mention_sink", default=None)


@contextlib.contextmanager
def kept_mention_sink(predicate: Callable[[Node], bool] | None) -> Iterator[None]:
    """Leave out, for the next ``kept_branches`` question, only the references
    in a kept block ``predicate`` accepts: a mention whose value cannot reach a
    flag read. Any other one there withholds the file."""
    token = _KEPT_SINK.set(predicate)
    try:
        yield
    finally:
        _KEPT_SINK.reset(token)


#: ``(start, end, text)`` of the property reads of the file being asked about
#: that the run marks for its fold (``ts_async_reads.const_marks``).
_TS_MARKED: ContextVar[frozenset[tuple[int, int, bytes]]] = ContextVar("ts_marked_reads", default=frozenset())


@contextlib.contextmanager
def marked_reads(spans: frozenset[tuple[int, int, bytes]]) -> Iterator[None]:
    """The un-awaited property reads of the next gate question's file that the
    run marks and folds whole: each counts as a removable read of its key
    constant (:func:`_ts_is_removable_read`). A span is matched with its text,
    so a file edited since it was planned matches none of them."""
    token = _TS_MARKED.set(spans)
    try:
        yield
    finally:
        _TS_MARKED.reset(token)


def _go_holder_call(const: KeyConst) -> Node | None:
    for spec in _walk(const.declaration):
        if spec.type != "var_spec":
            continue
        names = spec.children_by_field_name("name")
        if any(n.id == const.name_nodes[0].id for n in names):
            value = spec.child_by_field_name("value")
            return value.named_children[0] if value is not None and value.named_children else None
    return None


def go_group_is_positional(declaration: Node, source_bytes: bytes) -> bool:
    """Whether removing one spec of this ``const ( ... )`` group can change the
    others: an entry with no value repeats the expression above it, and
    ``iota`` counts entries. Either anywhere in the group keeps every entry.
    A declaration of one spec is never positional: it is deleted whole."""
    specs = [c for c in declaration.named_children if c.type == "const_spec"]
    if len(specs) < 2:
        return False
    if any(spec.child_by_field_name("value") is None for spec in specs):
        return True
    return any(
        n.type == "iota" or (n.type == "identifier" and _text(n, source_bytes) == "iota")
        for n in _walk(declaration)
    )


def go_positional_key_consts(source: str, flag_key: str) -> list[str]:
    """The names of the file's key constants that :func:`_go_withholds` keeps
    for sitting in a positional group, so the run can say why."""
    from flag_cleanup import syntax

    data = source.encode("utf-8")
    return [
        const.name
        for const in _go_key_consts(syntax._parse(source, "go"), data, flag_key)
        if go_group_is_positional(const.declaration, data)
    ]


def _go_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> bool:
    """Keep the file when a key constant sits in a positional group (see
    :func:`go_group_is_positional`), or when one group holds the key twice:
    the delete rule for a group entry needs another entry beside it, so the
    second would be left as the group's last."""
    groups = [const.declaration.id for const in consts]
    if len(groups) != len(set(groups)) or any(
        go_group_is_positional(const.declaration, source_bytes) for const in consts
    ):
        return True
    return bool(go_handle_findings(root, source_bytes, consts))


def go_handle_findings(
    root: Node, source_bytes: bytes, consts: list[KeyConst]
) -> list[tuple[Node, str]]:
    """Why each ``var`` handle among ``consts`` keeps its file:
    ``(node, reason)`` at the handle's name when its constructor is not proven
    (a :mod:`flag_cleanup.go_handles` reason), or at a mention of it in its own
    file (``not-a-read``). A handle is folded only where another file reads
    it, and the reader rules know no in-file read of one: any other mention
    here (a registry listing it, a read, an assignment, ``&NAME``) keeps the
    file. The file asked about is :func:`go_file`'s."""
    from flag_cleanup import cross_file_keys, go_handles

    found: list[tuple[Node, str]] = []
    for const in consts:
        if not go_is_var_holder(const):
            continue
        call = _go_holder_call(const)
        if call is None:
            found.append((const.name_nodes[0], go_handles.UNRESOLVED))
            continue
        refusal = go_handles.verdict(call, _GO_FILE.get()).refusal
        if refusal is not None:
            # Not proven to carry the key: no holder, the file is kept.
            found.append((const.name_nodes[0], refusal))
            continue
        declared = {n.id for n in const.name_nodes}
        mention = next(
            (
                n
                for n in _walk(root)
                if n.type == "identifier" and n.id not in declared and _text(n, source_bytes) == const.name
            ),
            None,
        )
        if mention is not None:
            found.append((mention, cross_file_keys.NOT_A_READ))
    return found


#: Go: the parents under which an identifier is a pure READ of a name. Asked
#: only when every other use of a key constant may stand (``fold_only``): a
#: spelling of the name anywhere else withholds the file, so a binder kind
#: :func:`_go_is_binding` does not know is refused, not folded under.
_GO_READ_PARENTS = frozenset({
    "argument_list", "binary_expression", "literal_element", "parenthesized_expression",
    "index_expression", "slice_expression", "send_statement", "return_statement",
})
#: An ``expression_list`` reads its names only as these fields of its parent
#: (``x := k``, ``v = k``, ``const c = k``, ``for _, x := range k``), or
#: under a ``return`` or a ``case``.
_GO_READ_LIST_FIELDS = frozenset({"right", "value"})
_GO_READ_LIST_PARENTS = frozenset({"return_statement", "expression_case"})


def _go_fold_only_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> str | None:
    """Why a Go key constant's reads may not fold while its other uses stand:
    its name is spelled somewhere that is neither its declaration nor a read
    of it. A Go ``const`` cannot be assigned or addressed, so once every
    spelling is a read, each one holds the key."""
    declared = {node.id for const in consts for node in const.name_nodes}
    names = {const.name for const in consts if not go_is_var_holder(const)}
    for node in _walk(root):
        if node.type != "identifier" or node.id in declared or _text(node, source_bytes) not in names:
            continue
        parent = node.parent
        if parent is not None and parent.type in _GO_READ_PARENTS:
            continue
        if parent is not None and parent.type == "expression_list" and parent.parent is not None:
            holder = parent.parent
            index = next(i for i, c in enumerate(holder.children) if c.id == parent.id)
            if holder.type in _GO_READ_LIST_PARENTS or holder.field_name_for_child(index) in _GO_READ_LIST_FIELDS:
                continue
        return (
            f"key constant {_text(node, source_bytes)} is also spelled at line "
            f"{node.start_point[0] + 1} as something other than a read of it"
        )
    return None


def _go_local_scope(const: KeyConst) -> Node | None:
    """The block a function-level ``const`` is declared in (see
    :attr:`_Profile.local_scope`); ``None`` at package level."""
    parent = const.declaration.parent
    return None if parent is None or parent.type == "source_file" else parent


def _go_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _GO_NAME_FIELD_PARENTS:
        name = parent.child_by_field_name("name")
        if name is not None and name.id == node.id:
            return True
    if parent.type != "expression_list":
        return False
    grandparent = parent.parent
    if grandparent is None:
        return False
    # `switch x := v.(type)` binds through an expression list that is not the
    # statement's `left` field, so it is matched on the statement type alone.
    if grandparent.type == "type_switch_statement":
        return True
    if grandparent.type not in _GO_LEFT_FIELD_PARENTS:
        return False
    left = grandparent.child_by_field_name("left")
    return left is not None and left.id == parent.id


def _go_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """A read ``go_const.toml`` removes: the first argument of a
    ``BoolVariation`` call or the second of a ``Boolean`` call.

    ``accessors`` are the run's own wrapper names, matched on the same terms:
    the const rules are cloned for each of them from both templates, so a
    wrapper's read with the key in either position is one this file removes.
    One named with its key's index (``GetFlagEnabled[2]``) is cloned from the
    positioned templates alone, so only that argument counts
    (:func:`_go_positioned_read`). See :func:`path_is_safe`.
    """
    first = _first_argument_of(identifier, "identifier", "argument_list")
    if first is not None:
        return _go_callee_in(first, _GO_FLAG_READ_CALLEES | accessors)
    second = _go_second_argument_of(identifier)
    if second is not None and _go_callee_in(second, _GO_SECOND_ARGUMENT_READ_CALLEES | accessors):
        return True
    return _go_positioned_read(identifier, accessors)


def _go_positioned_read(identifier: Node, accessors) -> bool:
    """``identifier`` is the argument at the index a positioned accessor
    (``GetFlagEnabled[2]``) names, in a call holding no comment: what
    ``go_const_key_positions.toml``'s clones remove, and nothing else."""
    arguments = identifier.parent
    if arguments is None or arguments.type != "argument_list":
        return False
    call = arguments.parent
    if call is None or call.type != "call_expression" or any(n.type == "comment" for n in _walk(call)):
        return False
    index = next((i for i, c in enumerate(arguments.named_children) if c.id == identifier.id), None)
    function = call.child_by_field_name("function")
    if function is not None and function.type == "selector_expression":
        function = function.child_by_field_name("field")
    if not index or function is None or function.type not in ("identifier", "field_identifier"):
        return False
    return rule_synthesis.positions_of(accessors).get(function.text.decode("utf-8")) == index


def _go_second_argument_of(identifier: Node) -> Node | None:
    """The call whose SECOND argument is ``identifier``, or ``None``: the
    ``. (_) . (identifier)`` anchor of ``go_const.toml``'s ``Boolean`` rules."""
    argument_list = identifier.parent
    if argument_list is None or argument_list.type != "argument_list":
        return None
    arguments = argument_list.named_children
    if len(arguments) < 2 or arguments[1].id != identifier.id:
        return None
    return argument_list.parent


def _go_callee_in(call: Node, callees: frozenset[str]) -> bool:
    if call.type != "call_expression":
        return False
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "selector_expression":
        function = function.child_by_field_name("field")
    if function is None or function.type not in ("identifier", "field_identifier"):
        return False
    return function.text.decode("utf-8") in callees


# ===========================================================================
# Java  --  `private static final String FLAG_KEY = "old-checkout";`
# ===========================================================================

_JAVA_FLAG_READ_CALLEES = frozenset({"boolVariation"})

#: The SAME boundary pattern `java_const.toml` carries as a `#match?`. The two
#: must agree on what counts as a constant: Gate 2 reports "trivially safe" for
#: a file it finds no constant in, so a declaration the rules match and this
#: does not would be rewritten with no gate at all. Spelled with explicit
#: character classes rather than `\b` so it is copy-identical to the query,
#: where `\b` would be consumed by TOML as a backspace escape.
_JAVA_FINAL = re.compile(r"(^|[^A-Za-z])final([^A-Za-z]|$)")

#: Parents whose ``name`` field introduces a Java name.
_JAVA_NAME_FIELD_PARENTS = (
    "variable_declarator",
    "formal_parameter",
    "spread_parameter",
    "catch_formal_parameter",
    "enhanced_for_statement",
    "method_declaration",
    "class_declaration",
    "interface_declaration",
    "record_declaration",
    "type_parameter",
    # `o instanceof String NAME`, `try (var NAME = …)`, `enum E { NAME }`.
    "instanceof_expression",
    "resource",
    "enum_constant",
)

#: Pattern nodes whose every ``identifier`` child is a binder: `case String
#: NAME ->`, and a record pattern's `Point(String NAME, int y)`.
_JAVA_PATTERN_BINDERS = ("type_pattern", "record_pattern_component")


def _java_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``final`` string constant whose value is ``flag_key``.

    `final` is REQUIRED, mirroring C#'s insistence on `const`: a mutable field
    may be reassigned, so its declaration is not a resolvable value. An
    `interface_body` field is exempt because it is implicitly
    `public static final` -- there is nothing to assert.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type in ("field_declaration", "local_variable_declaration"):
            modifiers = next(
                (c for c in node.children if c.type == "modifiers"), None
            )
            if modifiers is None or not _JAVA_FINAL.search(_text(modifiers, source_bytes)):
                continue
        elif node.type != "constant_declaration":
            continue
        declarators = [
            c for c in node.named_children if c.type == "variable_declarator"
        ]
        # Exactly one, mirroring the `. ... .` anchors in the rules.
        if len(declarators) != 1:
            continue
        declarator = declarators[0]
        name = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name is None or value is None or value.type != "string_literal":
            continue
        fragment = next(
            (c for c in value.named_children if c.type == "string_fragment"), None
        )
        # `""` has no fragment child. Not a key we could match either way.
        if fragment is None or _text(fragment, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(name, source_bytes),
                declaration=node,
                name_nodes=(name,),
            )
        )
    return found


def _java_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _JAVA_NAME_FIELD_PARENTS:
        name = parent.child_by_field_name("name")
        if name is not None and name.id == node.id:
            return True
    # `x -> ...` binds through the `parameters` field; `(x, y) -> ...` through
    # an `inferred_parameters` list whose every identifier child is a binder.
    if parent.type == "lambda_expression":
        parameters = parent.child_by_field_name("parameters")
        if parameters is not None and parameters.id == node.id:
            return True
    if parent.type == "inferred_parameters" or parent.type in _JAVA_PATTERN_BINDERS:
        return True
    # A `final` constant cannot be assigned to, so the name appearing on the
    # left of an assignment means the declaration matched is not the constant
    # it appears to be. Counting it pushes the total past one and refuses,
    # which is the safe direction.
    if parent.type == "assignment_expression":
        left = parent.child_by_field_name("left")
        if left is not None and left.id == node.id:
            return True
    return False


#: Java: the parents under which an identifier is a pure READ of a name (see
#: :data:`_GO_READ_PARENTS`), and those where it is one only in a field.
_JAVA_READ_PARENTS = frozenset({
    "argument_list", "annotation_argument_list", "element_value_array_initializer",
    "array_initializer", "switch_label", "binary_expression", "parenthesized_expression",
    "return_statement", "yield_statement", "ternary_expression", "assert_statement",
})
_JAVA_READ_FIELDS = {
    "element_value_pair": ("value",),
    "assignment_expression": ("right",),
    "variable_declarator": ("value",),
    "cast_expression": ("value",),
    "method_invocation": ("object",),
    "field_access": ("object",),
    "lambda_expression": ("body",),
    "array_access": ("array", "index"),
    "instanceof_expression": ("left",),
}
#: Bodies whose members a bare name is looked up in before an enclosing scope.
_JAVA_BODIES = frozenset({"class_body", "interface_body", "enum_body"})


def _java_inherits_here(node: Node, owner: Node) -> bool:
    """Whether ``node``, a bare read of a constant declared directly in
    ``owner`` (a class body, or the block of a local), could resolve to a
    member of a supertype instead. Java looks a simple name up in the members
    of each enclosing class, INHERITED ones included, before the scope
    outside it, and a supertype can come from another file. So a read inside
    an anonymous class, or a class, interface, enum or record that names a
    supertype, between the read and ``owner`` may mean that member; a read
    that is not inside ``owner`` at all (a subclass, a static import) is
    reached through one."""
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.id == owner.id:
            return False
        if ancestor.type in _JAVA_BODIES:
            declaration = ancestor.parent
            if declaration is None or declaration.type == "object_creation_expression":
                return True
            if any(
                c.type in ("superclass", "super_interfaces", "extends_interfaces")
                for c in declaration.children
            ):
                return True
        ancestor = ancestor.parent
    return True


def _java_fold_only_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> str | None:
    """Why a Java key constant's reads may not fold while its other uses
    stand: its name is spelled somewhere that is neither its declaration nor
    a read of it, or a read could resolve to an inherited member. A ``final``
    whose initialiser is a string literal is a constant variable: it cannot
    be assigned, and ``javac`` inlines its value at every read."""
    declared = {node.id for const in consts for node in const.name_nodes}
    owners = {const.name: const.declaration.parent for const in consts}
    for node in _walk(root):
        if node.type != "identifier" or node.id in declared:
            continue
        name = _text(node, source_bytes)
        if name not in owners:
            continue
        parent = node.parent
        if parent is None:
            continue
        field = parent.child_by_field_name("field") if parent.type == "field_access" else None
        if field is not None and field.id == node.id:
            continue  # `x.NAME`, `this.NAME`: a member name, not the bare read folded
        read = parent.type in _JAVA_READ_PARENTS
        if not read:
            fields = _JAVA_READ_FIELDS.get(parent.type)
            if fields is not None:
                index = next(i for i, c in enumerate(parent.children) if c.id == node.id)
                read = parent.field_name_for_child(index) in fields
        if not read:
            return (
                f"key constant {name} is also spelled at line {node.start_point[0] + 1} "
                "as something other than a read of it"
            )
        owner = owners[name]
        if owner is None or _java_inherits_here(node, owner):
            return (
                f"key constant {name} is read at line {node.start_point[0] + 1} inside a "
                "class whose supertype could declare the same name, or outside the type "
                "that declares it"
            )
    return None


def _java_local_scope(const: KeyConst) -> Node | None:
    """The block a ``final`` local is declared in (see
    :attr:`_Profile.local_scope`); ``None`` for a field."""
    if const.declaration.type != "local_variable_declaration":
        return None
    return const.declaration.parent


def _java_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """First argument of a ``boolVariation`` call -- what ``java_const.toml`` removes.

    ``accessors`` are the run's own wrapper names, matched on the same terms:
    the const rules are cloned for each of them, so a wrapper's read is one
    this file removes. See :func:`path_is_safe`.
    """
    return _own_owner_read(identifier, accessors, "java", _java_is_removable_argument)


def _java_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    call = _first_argument_of(value, value.type, "argument_list")
    if call is None or call.type != "method_invocation":
        return False
    name = call.child_by_field_name("name")
    if name is None:
        return False
    callee = name.text.decode("utf-8")
    return callee in _JAVA_FLAG_READ_CALLEES or callee in accessors


# ===========================================================================
# TypeScript / TSX / JavaScript  --  `const OLD_CHECKOUT = "old-checkout"`
# ===========================================================================

#: Every callee whose FIRST argument `ts_const.toml`'s key-const rules resolve.
#: `getBooleanValue` is included but is only removable when AWAITED, which
#: :func:`_ts_is_removable_read` checks separately -- the bare call is a
#: `Promise<boolean>`, not a boolean, exactly as in ``ts.toml``.
_TS_FLAG_READ_CALLEES = frozenset({"boolVariation", "useFeatureFlag", "useBooleanFlagValue", "getBooleanValue"})
_TS_AWAITED_ONLY_CALLEES = frozenset({"getBooleanValue"})

#: A reference can also be an object shorthand (`{ OLD_CHECKOUT }`), which is a
#: real use of the value under a node type of its own. Counting it as a
#: reference makes it a non-removable read, so such a file is withheld -- the
#: safe direction, since the delete rule would otherwise strand it.
#:
#: A destructured ``const { OLD_CHECKOUT } = o`` rebinds the name under a node
#: type of its own too, and an occurrence this walk never visits is never
#: counted as the second binding that withholds the file.
_TS_REFERENCE_TYPES = (
    "identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern",
)
#: A class names its binding with a ``type_identifier``, and a class is a VALUE
#: too: a nested ``class OLD_CHECKOUT {}`` shadows the constant. A type alias
#: or an interface of the same name does not (`type K = typeof K` is common),
#: so only a class's name is counted.
_TS_CLASS_DECLARATIONS = frozenset({"class_declaration", "abstract_class_declaration", "class"})


def _ts_enum_member(node: Node) -> bool:
    """An enum member's name (`enum E { NAME }`, `enum E { NAME = … }`). In a
    `namespace E` merged with that enum, a bare `NAME` means the member, so
    the gate counts one as a second binding of the name."""
    parent = node.parent
    if node.type != "property_identifier" or parent is None:
        return False
    if parent.type == "enum_body":
        return True
    return parent.type == "enum_assignment" and parent.parent is not None and parent.parent.type == "enum_body"


def _ts_is_reference(node: Node, source_bytes: bytes, name: str) -> bool:
    if _ts_enum_member(node):
        return _text(node, source_bytes) == name
    if node.type == "type_identifier":
        parent = node.parent
        if parent is None or parent.type not in _TS_CLASS_DECLARATIONS:
            return False
        declared = parent.child_by_field_name("name")
        return declared is not None and declared.id == node.id and _text(node, source_bytes) == name
    return _is_named_identifier(node, source_bytes, name, _TS_REFERENCE_TYPES)


#: TypeScript/JavaScript: the parents under which a name is a pure READ of it
#: (see :data:`_GO_READ_PARENTS`), and those where it is one only in a field.
#: Anything else -- a binder of any kind (`import K = Ns.Name` in a namespace,
#: a parameter, a pattern), an update, a label -- withholds the file.
_TS_READ_PARENTS = frozenset({
    "arguments", "binary_expression", "array", "spread_element", "template_substitution",
    "computed_property_name", "return_statement", "parenthesized_expression",
    "ternary_expression", "as_expression", "satisfies_expression", "non_null_expression",
    "type_assertion", "type_query", "await_expression", "throw_statement",
    "sequence_expression", "jsx_expression", "expression_statement",
})
_TS_READ_FIELDS = {
    "variable_declarator": ("value",),
    "assignment_expression": ("right",),
    "augmented_assignment_expression": ("right",),
    "pair": ("value",),
    "export_specifier": ("name",),
    "export_statement": ("value",),
    "required_parameter": ("value",),
    "optional_parameter": ("value",),
    "assignment_pattern": ("right",),
    "object_assignment_pattern": ("right",),
    "arrow_function": ("body",),
    "member_expression": ("object",),
    "subscript_expression": ("object", "index"),
    "public_field_definition": ("value",),
    "field_definition": ("value",),
    "for_in_statement": ("right",),
    "enum_assignment": ("value",),
    "switch_case": ("value",),
    "unary_expression": ("argument",),
}


#: Import forms that bind a name with no field ``binding_nodes`` reads it by:
#: `import K = Ns.Name` and `import K = require("m")` (legal inside a
#: `namespace`, where they shadow an outer `K`), a default import, `* as K`.
#: Kept here rather than in ``binding_nodes``, whose other callers count
#: bindings for their own questions.
_TS_IMPORT_BINDERS = frozenset({"import_alias", "import_require_clause", "namespace_import", "import_clause"})


def _ts_binding_ids(root: Node) -> set[int]:
    ids = {n.id for n in ts_syntax.binding_nodes(root)}
    for node in _walk(root):
        if _ts_enum_member(node):
            ids.add(node.id)
        elif node.type in _TS_IMPORT_BINDERS:
            ids.update(c.id for c in node.named_children if c.type == "identifier")
        elif node.type == "import_specifier":
            alias = node.child_by_field_name("alias")
            if alias is not None:
                ids.add(alias.id)
    return ids


def _ts_local_scope(const: KeyConst) -> Node | None:
    """The block a ``const`` below the top level is declared in (see
    :attr:`_Profile.local_scope`). A read before it is in its temporal dead
    zone, and one outside it means another binding."""
    parent = const.declaration.parent
    if parent is None or parent.type in ("program", "export_statement"):
        return None
    return parent


def _ts_direct_eval(root: Node) -> Node | None:
    """A direct ``eval(…)`` call: in sloppy mode it can declare a ``var`` of any
    name in the calling function, shadowing the constant there."""
    for node in _walk(root):
        if node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "identifier" and callee.text == b"eval":
                return node
    return None


#: Namespace bodies: `namespace N { … }`, `module N { … }`.
_TS_NAMESPACES = frozenset({"internal_module", "module"})


def _ts_merged_namespace_read(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> Node | None:
    """A spelling of a key constant's name inside ANY ``namespace``/``module``
    body or ``declare`` block, in a script or a module, exported or not.

    A namespace is open to declaration merging from other files, and a member
    merged in wins over the outer constant inside its body: in a script every
    ``namespace N`` is one global namespace, another file's ``declare module
    './a' { namespace N { const NAME } }`` augments a module's exported one,
    and ``declare global`` reaches the global ones from a module. Which merge
    can reach which namespace is not decided here: namespaces are rare in
    current TypeScript, so refusing every one is cheap and sound."""
    declared = {node.id for const in consts for node in const.name_nodes}
    names = {const.name for const in consts}
    for node in _walk(root):
        if node.type != "identifier" or node.id in declared or _text(node, source_bytes) not in names:
            continue
        ancestor = node.parent
        while ancestor is not None:
            if ancestor.type == "ambient_declaration" or ancestor.type in _TS_NAMESPACES:
                return node
            ancestor = ancestor.parent
    return None


def _ts_withholds_reason(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> str | None:
    call = _ts_direct_eval(root)
    if call is not None:
        return (
            f"key constant {', '.join(dict.fromkeys(c.name for c in consts))} is in a file that "
            f"calls `eval` directly (line {call.start_point[0] + 1}), which can declare a "
            "variable of that name"
        )
    read = _ts_merged_namespace_read(root, source_bytes, consts)
    if read is not None:
        return (
            f"key constant {_text(read, source_bytes)} is named at line {read.start_point[0] + 1} "
            "inside a namespace, which another file can merge a member of that name into "
            "that would win there"
        )
    return None


def _ts_fold_only_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> str | None:
    """Why a TypeScript or JavaScript key constant's reads may not fold while
    its other uses stand. A ``const`` cannot be assigned, here or by an
    importer; what is left is name resolution. Every spelling of the name must
    be the declaration or a read in a position :data:`_TS_READ_PARENTS` /
    :data:`_TS_READ_FIELDS` lists, so a binder this module does not know is
    refused rather than folded under; and a ``with`` block (a bare name may be
    a property of its object) withholds the file."""
    declared = {node.id for const in consts for node in const.name_nodes}
    names = {const.name for const in consts}
    for node in _walk(root):
        if node.type == "with_statement":
            return (
                f"key constant {', '.join(sorted(names))} is in a file with a `with` statement "
                f"(line {node.start_point[0] + 1}), inside which a bare name may mean a property"
            )
        if node.type not in _TS_REFERENCE_TYPES or node.id in declared:
            continue
        name = _text(node, source_bytes)
        if name not in names:
            continue
        parent = node.parent
        if parent is None:
            continue
        if node.type == "shorthand_property_identifier" and parent.type == "object":
            continue  # `{ NAME }`: a read of it
        read = node.type == "identifier" and parent.type in _TS_READ_PARENTS
        if not read and node.type == "identifier":
            fields = _TS_READ_FIELDS.get(parent.type)
            if fields is not None:
                index = next(i for i, c in enumerate(parent.children) if c.id == node.id)
                read = parent.field_name_for_child(index) in fields
        if not read:
            return (
                f"key constant {name} is also spelled at line {node.start_point[0] + 1} "
                "as something other than a read of it"
            )
    return None


def _ts_ascription(node: Node, kind: str) -> Node | None:
    """The operand of ``node`` when it is a ``kind`` expression that does not
    change the value: ``X as const`` or ``X satisfies T``. ``as T`` (any other
    type) is not one -- it can widen or retype the value, so it is not accepted."""
    if node.type != kind:
        return None
    if kind == "as_expression" and not (node.children and node.children[-1].type == "const"):
        return None
    return next((c for c in node.named_children if c.type != "comment"), None)


def ts_key_literal(value: Node | None) -> Node | None:
    """The string literal a key constant's initialiser is, or ``None``.

    The accepted spellings must equal what ``ts_const.toml``'s value
    alternation matches; ``test_every_rule_matches_exactly_what_the_gate_accepts``
    runs the rule queries over a census of forms and fails on any difference,
    so change the two together. An optional pair of parentheses, then
    optionally ``satisfies T``, then optionally ``as const``, around the
    literal (``"k"``, ``"k" as const``, ``("k" as const)``,
    ``"k" as const satisfies T``, ...). A constant the gate accepted and the
    rules cannot match would be a silent no-op, so anything wider than the
    rules is refused here and named by :func:`ts_unaccepted_key_forms`."""
    node = value
    for kind in ("parenthesized_expression", "satisfies_expression", "as_expression"):
        if node is None:
            return None
        if kind == "parenthesized_expression":
            if node.type == kind:
                inner = [c for c in node.named_children if c.type != "comment"]
                node = inner[0] if len(inner) == 1 else None
        else:
            inner = _ts_ascription(node, kind)
            if inner is not None:
                node = inner
    return node if node is not None and node.type == "string" else None


#: A comment that may be a DIRECTIVE aimed at other code or a tool: deleting it
#: with the declaration would drop a suppression, a pragma or a license notice.
#: A deny PATTERN over the comment's text, markers included (tool names and
#: `@`-pragmas anywhere in it), not a closed list of whole directives, so a new
#: `eslint-*` or `@ts-*` spelling is covered; a leading `!` (license), `/`
#: (triple-slash) or `global`/`globals`/`exported` counts too. Written without
#: backslashes so the SAME text sits in the rules' `#not-match?` predicates
#: (`ts_const.toml`, `ts_const_key_positions.toml`); a test pins the two.
TS_DIRECTIVE_COMMENT_PATTERN = (
    "(?i)eslint|jshint|jslint|jscs|@ts-|ts-ignore|ts-nocheck|ts-check|ts-expect-error|prettier-ignore|istanbul|c8 |v8 ignore|@vite-ignore|webpack|@jsx|@flow|@license|@preserve|#__PURE__|@__PURE__|biome-ignore|deno-lint-ignore|@refresh|sourceMappingURL|@vitest|@jest|dprint-ignore|cspell|noinspection|nolint|^(//|/[*])[ ]*[!/]|^(//|/[*])[ *]*(global|globals|exported) "
)
_TS_DIRECTIVE_COMMENT = re.compile(TS_DIRECTIVE_COMMENT_PATTERN)


def _is_directive_comment(comment: Node) -> bool:
    return _TS_DIRECTIVE_COMMENT.search(comment.text.decode("utf-8", "replace")) is not None


def _ts_declared_literal(declarator: Node) -> Node | None:
    """:func:`ts_key_literal` of a declarator's value, unless a comment precedes
    it (``const /* c */ K = "k"``) or more than one follows it: the rules anchor
    the declarator between ``const`` and the end of the statement, and let ONE
    comment trail it (``const K = "k" // owner`` in a semicolon-free file, where
    the comment is part of the declaration, or ``"k" /* c */;``). Any other
    placement is matched by none of them and would be a silent no-op."""
    after, before = declarator.next_sibling, declarator.prev_sibling
    if before is not None and before.type == "comment":
        return None
    if after is not None and after.type == "comment":
        following = after.next_named_sibling
        if following is not None or _is_directive_comment(after):
            return None
    return ts_key_literal(declarator.child_by_field_name("value"))


_TS_VALUE_WRAPPERS = frozenset(
    {"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression", "type_assertion"}
)


def ts_unaccepted_key_forms(root: Node, source_bytes: bytes, flag_key: str) -> list[tuple[int, str]]:
    """``(line, name)`` for every ``const`` declarator holding the key that the
    rules cannot fold: its initialiser wraps the key in something
    :func:`ts_key_literal` does not accept (``"k" as string``, ``"k"!``,
    ``(("k"))``, ...), a comment follows or precedes it, or the declaration
    names several bindings (``const K = "k", J = 1``), which the single-declarator
    rules do not match. The run must say so rather than look as if nothing
    matched."""
    found: list[tuple[int, str]] = []
    for node in _walk(root):
        if node.type != "lexical_declaration" or not any(c.type == "const" for c in node.children):
            continue
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]
        for declarator in declarators:
            name = declarator.child_by_field_name("name")
            value = declarator.child_by_field_name("value")
            if (
                name is None
                or name.type != "identifier"
                or value is None
                or value.type not in (*_TS_VALUE_WRAPPERS, "string")
            ):
                continue
            if len(declarators) == 1 and _ts_declared_literal(declarator) is not None:
                continue
            inner = value
            while inner is not None and inner.type in _TS_VALUE_WRAPPERS:
                inner = next(
                    (c for c in inner.named_children if c.type not in ("comment", "type_arguments")), None
                )
            if inner is not None and inner.type == "string" and len(inner.named_children) == 1:
                if _text(inner.named_children[0], source_bytes) == flag_key:
                    found.append((node.start_point[0] + 1, _text(name, source_bytes)))
    return found


def _ts_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const`` binding whose initialiser is exactly ``flag_key``.

    ``const`` is required and is matched as an anonymous child, because
    `lexical_declaration` covers `let` too and a `let` may be reassigned. `var`
    is a different node type (`variable_declaration`) and is excluded
    structurally. The rules express the same requirement the same way.

    An `export const` is reached through its `export_statement`, but the
    declaration node found here is the `lexical_declaration` either way -- the
    delete rule is what has to care about the wrapper.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type != "lexical_declaration":
            continue
        if not any(c.type == "const" for c in node.children):
            continue
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]
        # Exactly one, mirroring the `. ... .` anchors in the rules.
        if len(declarators) != 1:
            continue
        declarator = declarators[0]
        name = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name is None or name.type != "identifier" or value is None:
            continue
        literal = _ts_declared_literal(declarator)
        if literal is None:
            continue
        fragment = literal.named_child(0)
        # `''` has no fragment child. Not a key we could match either way.
        if fragment is None or len(literal.named_children) != 1 or _text(fragment, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(name, source_bytes),
                declaration=node,
                name_nodes=(name,),
            )
        )
    found.extend(_ts_holders(root, source_bytes, flag_key))
    return found


def _ts_holder_value(declaration: Node) -> Node | None:
    """The ``new C("key", …)`` a top-level single-declarator ``const``
    (exported or not) is initialised with, or ``None``."""
    declarators = [c for c in declaration.named_children if c.type == "variable_declarator"]
    if len(declarators) != 1:
        return None
    value = declarators[0].child_by_field_name("value")
    return value if value is not None and value.type == "new_expression" else None


def _ts_holders(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every top-level ``const NAME = new C("flag-key", …)``, exported or not:
    the key held in a constructed object that other files hand to a
    configured accessor (``useFeature(featureX)``).

    Recognised by syntax alone, exactly the shape the holder delete rule in
    ``ts_const.toml`` matches (the key the first argument, a plain string with
    nothing but its text), so that rule never meets a holder this gate did
    not judge. Whether it IS a holder -- the class proven to keep the key
    unmodified, nothing else mentioning it here -- is :func:`_ts_withholds`'.
    """
    found: list[KeyConst] = []
    for statement in root.named_children:
        declaration = statement
        if statement.type == "export_statement":
            declaration = statement.child_by_field_name("declaration")
        if declaration is None or declaration.type != "lexical_declaration":
            continue
        if not any(c.type == "const" for c in declaration.children):
            continue
        value = _ts_holder_value(declaration)
        if value is None:
            continue
        arguments = value.child_by_field_name("arguments")
        listed = arguments.named_children if arguments is not None else []
        first = listed[0] if listed else None
        if first is None or first.type != "string" or len(first.named_children) != 1:
            continue
        fragment = first.named_children[0]
        if fragment.type != "string_fragment" or _text(fragment, source_bytes) != flag_key:
            continue
        name = declaration.named_children[0].child_by_field_name("name")
        if name is None or name.type != "identifier":
            continue
        found.append(KeyConst(name=_text(name, source_bytes), declaration=declaration, name_nodes=(name,)))
    return found


def ts_is_holder(const: KeyConst) -> bool:
    """Whether ``const`` is a constructed holder rather than a string constant."""
    return _ts_holder_value(const.declaration) is not None


#: Values whose evaluation does nothing: deleting a holder deletes them.
_TS_INERT_LEAVES = frozenset(
    {"string", "number", "true", "false", "null", "undefined", "identifier", "this", "regex"}
)
_TS_INERT_WRAPPERS = frozenset(
    {"as_expression", "satisfies_expression", "non_null_expression", "parenthesized_expression"}
)


def _ts_inert(node: Node) -> bool:
    """A literal, a name, a member read, or an object, array or ``as`` of them."""
    kind = node.type
    if kind == "comment" or kind in _TS_INERT_LEAVES:
        return True
    if kind == "template_string":
        return not any(c.type == "template_substitution" for c in node.named_children)
    if kind == "member_expression":
        obj = node.child_by_field_name("object")
        return obj is not None and _ts_inert(obj)
    if kind == "unary_expression":
        operator = node.child_by_field_name("operator")
        argument = node.child_by_field_name("argument")
        return (
            operator is not None
            and operator.type in ("!", "-", "+")
            and argument is not None
            and _ts_inert(argument)
        )
    if kind in _TS_INERT_WRAPPERS:
        values = [c for c in node.named_children if c.type != "comment"]
        return bool(values) and _ts_inert(values[0])
    if kind == "array":
        return all(_ts_inert(c) for c in node.named_children)
    if kind == "object":
        for prop in node.named_children:
            if prop.type == "comment":
                continue
            if prop.type != "pair":
                return False
            key = prop.child_by_field_name("key")
            value = prop.child_by_field_name("value")
            if key is None or key.type not in ("property_identifier", "string", "number"):
                return False
            if value is None or not _ts_inert(value):
                return False
        return True
    return False


def _ts_class_name_binders(root: Node, name: str) -> list[Node]:
    """Every binding of ``name`` in the file; a re-export names, never binds."""
    return [
        n
        for n in ts_syntax.binding_nodes(root)
        if n.text.decode("utf-8") == name and (n.parent is None or n.parent.type != "export_specifier")
    ]


def _ts_top_level_class(binder: Node) -> Node | None:
    """The top-level class ``binder`` names (``class C``, ``export class C``)."""
    node = binder.parent
    if node is None or node.type != "class_declaration" or binder.type != "type_identifier":
        return None
    parent = node.parent
    if parent is not None and parent.type == "export_statement":
        parent = parent.parent
    return node if parent is not None and parent.type == "program" else None


def _ts_imported_class(binder: Node, path: str) -> Node | None:
    """The exported top-level class an ``import { C } from "./m"`` of a file in
    the repository binds, or ``None``: an alias, a type-only or default
    import, a package and anything the compiler could read differently
    (:func:`flag_cleanup.cross_file_ts.resolve_specifier`) is not followed."""
    imported = _ts_imported(binder, path)
    if imported is None:
        return None
    other, _target = imported
    name = binder.text.decode("utf-8")
    binders = _ts_class_name_binders(other, name)
    if len(binders) != 1:
        return None
    found = _ts_top_level_class(binders[0])
    if found is None or found.parent is None or found.parent.type != "export_statement":
        return None
    return found


def _ts_imported(binder: Node, path: str) -> tuple[Node, str] | None:
    """The parsed file, and its path, an unaliased value ``import { N }`` of
    a file in the repository reads ``N`` from; ``None`` otherwise."""
    from pathlib import Path

    from flag_cleanup import cross_file_ts

    specifier = binder.parent
    if specifier is None or specifier.type != "import_specifier" or specifier.child_by_field_name("alias"):
        return None
    if any(c.type in ("type", "typeof") for c in specifier.children):
        return None
    statement = specifier
    while statement is not None and statement.type != "import_statement":
        statement = statement.parent
    if statement is None or statement.parent is None or statement.parent.type != "program":
        return None
    if any(c.type in ("type", "typeof") for c in statement.children):
        return None
    source = statement.child_by_field_name("source")
    fragment = source.named_children[0] if source is not None and len(source.named_children) == 1 else None
    if fragment is None or fragment.type != "string_fragment":
        return None
    target = cross_file_ts.resolve_specifier(path, fragment.text.decode("utf-8"), str(Path(path).parent))
    if target is None:
        return None
    try:
        text = Path(target).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    other = ts_syntax._parse(text, cross_file_ts._language(target))
    if other.has_error:
        return None
    return other, target


def _ts_this_field(target: Node | None) -> str | None:
    """``F`` of ``this.F``, or ``None``."""
    if target is None or target.type != "member_expression":
        return None
    obj = target.child_by_field_name("object")
    prop = target.child_by_field_name("property")
    if obj is None or obj.type != "this" or prop is None or prop.type != "property_identifier":
        return None
    return prop.text.decode("utf-8")


def _ts_parameter_property(param: Node) -> bool:
    """``public id: string`` / ``readonly id``: a parameter that is a field."""
    return any(c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in param.children)


def _ts_class_keeps_first_argument(cls: Node) -> bool:
    """:func:`_ts_class_key_fields` found fields."""
    return _ts_class_key_fields(cls) is not None


def _ts_class_key_fields(cls: Node) -> frozenset[str] | None:
    """The field(s) the first constructor argument lands in, when constructing
    ``cls`` does nothing but store its arguments, the first one unmodified in
    a field nothing else in the class writes; None when that is not proven.

    No superclass and no decorator (either can replace the constructor); one
    ``constructor``, whose parameters are plain names with literal defaults at
    most, the first one required and, if typed, a ``string``; a body of
    ``this.F = <parameter>;`` statements only; instance fields initialised
    with literals at most; the first parameter stored either as a parameter
    property (``public readonly id: string``) or by ``this.F = id``, and the
    field it lands in written nowhere else and not shadowed by an accessor or
    method of its name. Construction is then side-effect free, so deleting a
    holder deletes nothing but the value, and the value names the key. Every
    ``this`` in the class is the object of a plain ``this.F``, and the key's
    field is written only by the constructor's own assignment."""
    if any(c.type == "decorator" for c in cls.children):
        return None
    heritage = next((c for c in cls.named_children if c.type == "class_heritage"), None)
    if heritage is not None and any(c.type != "implements_clause" for c in heritage.named_children):
        return None
    body = cls.child_by_field_name("body")
    if body is None:
        return None
    constructors: list[Node] = []
    members: list[Node] = []
    for member in body.named_children:
        if member.type == "comment" or member.type == "method_signature":
            continue
        if any(c.type == "decorator" for c in member.children):
            return None
        name = member.child_by_field_name("name")
        if member.type == "method_definition" and name is not None and name.text == b"constructor":
            constructors.append(member)
            continue
        if member.type == "class_static_block":
            return None
        if member.type == "public_field_definition":
            static = any(c.type == "static" for c in member.children)
            value = member.child_by_field_name("value")
            if not static and value is not None and not _ts_inert(value):
                return None
        members.append(member)
    if len(constructors) != 1:
        return None
    constructor = constructors[0]
    stored: set[int] = set()
    parameters = constructor.child_by_field_name("parameters")
    block = constructor.child_by_field_name("body")
    if parameters is None or block is None:
        return None
    params = [p for p in parameters.named_children if p.type != "comment"]
    names: list[str] = []
    for index, param in enumerate(params):
        if param.type not in ("required_parameter", "optional_parameter"):
            return None
        if any(c.type == "decorator" for c in param.children):
            return None
        pattern = param.child_by_field_name("pattern")
        if pattern is None or pattern.type != "identifier":
            return None
        default = param.child_by_field_name("value")
        if default is not None and not _ts_inert(default):
            return None
        if index == 0:
            if param.type != "required_parameter" or default is not None:
                return None
            annotation = param.child_by_field_name("type")
            if annotation is not None and annotation.text.decode("utf-8").lstrip(":").strip() != "string":
                return None
        names.append(pattern.text.decode("utf-8"))
    if not names:
        return None
    fields: set[str] = {names[0]} if _ts_parameter_property(params[0]) else set()
    assigned: list[str] = []
    others: set[str] = {n for p, n in zip(params[1:], names[1:]) if _ts_parameter_property(p)}
    for statement in block.named_children:
        if statement.type == "comment":
            continue
        expression = statement.named_children[0] if statement.type == "expression_statement" else None
        if expression is None or expression.type != "assignment_expression":
            return None
        left = expression.child_by_field_name("left")
        field = _ts_this_field(left)
        right = expression.child_by_field_name("right")
        if field is None or right is None or right.type != "identifier":
            return None
        stored.add(left.id)
        if right.text.decode("utf-8") not in names:
            return None
        assigned.append(field)
        (fields if right.text.decode("utf-8") == names[0] else others).add(field)
    # Each field written once, and the key's never from another parameter.
    if not fields or len(assigned) != len(set(assigned)) or fields & others:
        return None
    # No accessor or method of the key field's name stands in for it.
    for member in members:
        name = member.child_by_field_name("name")
        if member.type != "public_field_definition" and name is not None and name.text.decode("utf-8") in fields:
            return None
    # Every `this` in the class is the object of a plain `this.F`, and the
    # key's field is written by the constructor's own assignment alone:
    # `this["id"]`, `(this as any).id`, `const self = this`,
    # `Object.assign(this, …)` and `delete this.id` can each change it unseen.
    for node in _walk(body):
        if node.type != "this":
            continue
        member = node.parent
        obj = member.child_by_field_name("object") if member is not None else None
        if member is None or member.type != "member_expression" or obj is None or obj.id != node.id:
            return None
        prop = member.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return None
        if member.id not in stored and _ts_written(member) and prop.text.decode("utf-8") in fields:
            return None
    return frozenset(fields)


#: Where a member expression is assigned to as part of a pattern.
_TS_PATTERNS = frozenset({"array_pattern", "object_pattern", "pair_pattern", "assignment_pattern", "rest_pattern"})


def _ts_written(member: Node) -> bool:
    """Whether ``member`` is assigned, updated, deleted or destructured into."""
    parent = member.parent
    if parent is None:
        return False
    if parent.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
        left = parent.child_by_field_name("left")
        return left is not None and left.id == member.id
    if parent.type == "update_expression":
        return True
    if parent.type == "unary_expression" and parent.children and parent.children[0].type == "delete":
        return True
    return parent.type in _TS_PATTERNS


def _ts_holder_proven(root: Node, value: Node, path: str | None) -> bool:
    """Whether ``value``, a holder's ``new C("key", …)``, names the key:
    its class is proven (:func:`_ts_holder_class`) and no file of the checkout
    may reach the class's prototype (:func:`_ts_prototype_site`)."""
    name = _ts_holder_class(root, value, path)
    return name is not None and path is not None and _ts_prototype_site(name, path) is None


def _ts_holder_class(root: Node, value: Node, path: str | None) -> str | None:
    """The name of the class of ``value``, a holder's ``new C("key", …)``,
    when everything but its prototype proves the holder names the key.

    ``C`` is a plain name bound exactly once in the file, by a top-level class
    or by a named import of one exported from a file of the repository, and
    that class keeps its first argument (:func:`_ts_class_keeps_first_argument`).
    Every other argument is inert, since deleting the holder deletes their
    evaluation. The holder is typed boolean: its type argument, if any, is
    exactly ``<boolean>``, and otherwise its second argument is proven a
    boolean (:func:`_ts_boolean`).
    """
    if path is None:
        return None
    constructor = value.child_by_field_name("constructor")
    arguments = value.child_by_field_name("arguments")
    if constructor is None or constructor.type != "identifier" or arguments is None:
        return None
    rest = [c for c in arguments.named_children if c.type != "comment"][1:]
    if not all(_ts_inert(a) for a in rest):
        return None
    type_arguments = value.child_by_field_name("type_arguments")
    if type_arguments is not None:
        listed = [c for c in type_arguments.named_children if c.type != "comment"]
        if len(listed) != 1 or listed[0].text != b"boolean":
            return None
    elif not rest or not _ts_boolean(rest[0], root, path, 0):
        # No default and no type argument says nothing about the value's type.
        return None
    found = _ts_constructed_class(root, constructor, path)
    return found[0] if found is not None else None


def _ts_constructed_class(root: Node, constructor: Node, path: str) -> tuple[str, frozenset[str]] | None:
    """The class ``constructor`` (the name after ``new``) is, and the field(s)
    its first argument lands in, when it is bound exactly once in the file by
    a top-level class or an unaliased named import of one and keeps its first
    argument (:func:`_ts_class_key_fields`)."""
    binders = _ts_class_name_binders(root, constructor.text.decode("utf-8"))
    if len(binders) != 1:
        return None
    cls = _ts_top_level_class(binders[0]) or _ts_imported_class(binders[0], path)
    fields = _ts_class_key_fields(cls) if cls is not None else None
    name = cls.child_by_field_name("name") if cls is not None else None
    if fields is None or name is None:
        return None
    return name.text.decode("utf-8"), fields


def ts_inert_construction(root: Node, value: Node, path: str | None) -> bool:
    """Whether ``value``, a ``new C(…)`` in a class's static field, does
    nothing but store its (inert) arguments: ``C`` is proven
    (:func:`_ts_constructed_class`) and no argument runs code."""
    if path is None or value.type != "new_expression":
        return False
    constructor = value.child_by_field_name("constructor")
    arguments = value.child_by_field_name("arguments")
    if constructor is None or constructor.type != "identifier" or arguments is None:
        return False
    if not all(_ts_inert(a) for a in arguments.named_children):
        return False
    return _ts_constructed_class(root, constructor, path) is not None


def ts_static_holder_fields(root: Node, value: Node, path: str | None) -> frozenset[str] | None:
    """The member(s) a static field's ``new C("key", …)`` exposes the key
    through (``key`` of ``constructor(readonly key: string)``), or None.

    Proven like a constructed constant (:func:`_ts_holder_class`) except the
    boolean evidence: the field is read as ``Flags.X.key`` in the key
    position of an SDK call, which fixes what the key is read as. The first
    argument is the plain string, and no file of the checkout may reach the
    class's prototype (:func:`_ts_prototype_site`)."""
    if not ts_inert_construction(root, value, path) or path is None:
        return None
    arguments = value.child_by_field_name("arguments")
    constructor = value.child_by_field_name("constructor")
    listed = [c for c in arguments.named_children if c.type != "comment"]
    first = listed[0] if listed else None
    if first is None or first.type != "string" or len(first.named_children) != 1:
        return None
    found = _ts_constructed_class(root, constructor, path)
    if found is None or _ts_prototype_site(found[0], path) is not None:
        return None
    return found[1]


#: Operators whose result is a boolean whatever their operands are.
_TS_BOOLEAN_OPERATORS = frozenset({"===", "!==", "==", "!=", "<", ">", "<=", ">=", "instanceof", "in"})


def _ts_boolean(node: Node, root: Node, path: str, depth: int) -> bool:
    """Whether ``node`` is a boolean: ``true``/``false``, ``!x``, a
    comparison, or a name bound once, by a top-level ``const`` of the file or
    an unaliased named import of one from a file of the repository, to one of
    those (``isDevelopment``)."""
    while node.type in ("parenthesized_expression", "non_null_expression", "satisfies_expression"):
        inner = [c for c in node.named_children if c.type != "comment"]
        if not inner:
            return False
        node = inner[0]
    if node.type in ("true", "false"):
        return True
    if node.type == "as_expression":
        listed = [c for c in node.named_children if c.type != "comment"]
        return len(listed) == 2 and listed[1].text == b"boolean" and _ts_boolean(listed[0], root, path, depth)
    if node.type == "unary_expression":
        operator = node.child_by_field_name("operator")
        return operator is not None and operator.type == "!"
    if node.type == "binary_expression":
        operator = node.child_by_field_name("operator")
        return operator is not None and operator.type in _TS_BOOLEAN_OPERATORS
    if node.type != "identifier" or depth > 3:
        return False
    name = node.text.decode("utf-8")
    binders = _ts_class_name_binders(root, name)
    if len(binders) != 1:
        return False
    binder = binders[0]
    declarator = binder.parent
    if declarator is not None and declarator.type == "variable_declarator":
        declaration = declarator.parent
        top = declaration.parent if declaration is not None else None
        if top is not None and top.type == "export_statement":
            top = top.parent
        value = declarator.child_by_field_name("value")
        if (
            top is None
            or top.type != "program"
            or declaration.type != "lexical_declaration"
            or not any(c.type == "const" for c in declaration.children)
            or value is None
        ):
            return False
        return _ts_boolean(value, root, path, depth + 1)
    imported = _ts_imported(binder, path)
    if imported is None:
        return False
    other, other_path = imported
    found = _ts_class_name_binders(other, name)
    if len(found) != 1 or found[0].parent is None or found[0].parent.type != "variable_declarator":
        return False
    declaration = found[0].parent.parent
    value = found[0].parent.child_by_field_name("value")
    if (
        declaration is None
        or declaration.parent is None
        or declaration.parent.type != "export_statement"
        or not any(c.type == "const" for c in declaration.children)
        or value is None
    ):
        return False
    return _ts_boolean(value, other, other_path, depth + 1)


def _ts_prototype_site(name: str, path: str) -> ts_prototype.Site | None:
    """The first place in the checkout holding ``path`` that can change what
    an instance of the class ``name`` reads (:func:`ts_prototype.reached`),
    or None. Such a place keeps every holder of the class, and is reported
    (:func:`ts_prototype_refusals`)."""
    from pathlib import Path

    from flag_cleanup import source_index

    try:
        root = source_index.checkout_root(str(Path(path).parent))
    except Exception:  # noqa: BLE001 - outside a checkout nothing is proven
        return ts_prototype.Site(path, 1, "")
    memo = source_index.run_memo("ts_prototype_site")
    if memo is not None and (root, name) in memo:
        return memo[(root, name)]
    found = ts_prototype.reached(name, root)
    if memo is not None:
        # The run only removes code, so a patch never appears mid-run.
        memo[(root, name)] = found
    return found


def ts_prototype_refusals(
    path: str, root: Node, source_bytes: bytes, flag_key: str
) -> list[ts_prototype.Site]:
    """For each of the file's holders of ``flag_key`` whose class is proven
    but whose prototype some file reaches, that place: the reason the holder
    and every read of it are kept, which the run reports."""
    if root.has_error:
        return []
    found: list[ts_prototype.Site] = []
    for const in _ts_key_consts(root, source_bytes, flag_key):
        if not ts_is_holder(const):
            continue
        name = _ts_holder_class(root, _ts_holder_value(const.declaration), path)
        site = _ts_prototype_site(name, path) if name is not None else None
        if site is not None and site not in found:
            found.append(site)
    return found


#: The directive that is an error of its own once nothing below it fails.
#: Others (`@ts-ignore`, `eslint-disable-next-line`) are left above whatever
#: follows, as they are for a string constant.
_TS_DIRECTIVE = re.compile(rb"^(//|/\*+)\s*@ts-expect-error\b")


def _ts_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> bool:
    """A holder is folded only where another file reads it, and only once its
    class is proven (:func:`_ts_holder_proven`): any mention of it in its own
    file but the declaration -- a read, a registry, ``export { NAME }``,
    ``typeof NAME`` -- or a class that cannot be proven keeps the file.

    A direct ``eval(…)`` keeps every key constant of the file: in sloppy mode
    it can declare a ``var`` of the constant's name in the function that calls
    it, and a read after it then means that ``var``."""
    if _ts_direct_eval(root) is not None or _ts_merged_namespace_read(root, source_bytes, consts) is not None:
        return True
    holders = [c for c in consts if ts_is_holder(c)]
    if not holders:
        return False
    path = _GO_FILE.get()
    for const in holders:
        if not _ts_holder_proven(root, _ts_holder_value(const.declaration), path):
            return True
        statement = const.declaration
        if statement.parent is not None and statement.parent.type == "export_statement":
            statement = statement.parent
        # TypeScript applies a directive to the next line of code, past blank
        # lines and other comments: deleting the holder would hand one above
        # it to the next statement, and an unused `@ts-expect-error` is an
        # error of its own.
        above = statement.prev_sibling
        while above is not None and above.type == "comment":
            if _TS_DIRECTIVE.match(above.text):
                return True
            above = above.prev_sibling
        declared = {n.id for n in const.name_nodes}
        for node in _walk(root):
            if (
                node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern")
                and node.id not in declared
                and _text(node, source_bytes) == const.name
            ):
                return True
    return False


def _ts_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """A flag read ``ts_const.toml`` removes: the key is the first argument of
    a read callee, or the argument at the index a positioned accessor
    (``get[1]``) names.

    An OPTIONAL call is excluded for the reason ``ts.toml`` excludes it from
    the literal rules: `client.boolVariation?.(K, ...)` is `undefined` when the
    callee is nullish, so folding it is a behaviour change rather than a
    simplification -- and the const rules carry the same `not_contains` guard,
    so counting such a read as removable here would let the delete rule strand
    a reference the engine deliberately left standing.
    """
    if ts_flag_maps.is_flag_map_read(identifier):
        return True
    if ts_defaults_tables.is_proven_entry_key(identifier):
        # `[K]: false` in a proven defaults table: the entry goes with the flag.
        return True
    if ts_saga_calls.is_saga_read(identifier, accessors):
        # `yield call(accessor, K)`, redux-saga's: the effect folds.
        return True
    slot = ts_syntax.read_slot(identifier)
    if slot is None:
        return False
    call, index = slot
    if call.type != "call_expression":
        return False
    if isinstance(index, str):
        if (call.start_byte, call.end_byte, call.text) in _TS_MARKED.get():
            # Un-awaited, decided by `ts_async_reads` and marked whole: the
            # sentinel fold removes it, whatever the accessor list now holds.
            return not ts_syntax.declined_by_object_key_rules(call, index, awaited=False)
        if ts_syntax.declined_by_object_key_rules(call, index):
            return False
    elif ts_syntax.declined_by_const_rules(call, positioned=bool(index)):
        return False
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "member_expression":
        if ts_syntax.chain_is_optional(function):
            return False
        function = function.child_by_field_name("property")
    if function is None or function.type not in ("identifier", "property_identifier"):
        return False
    callee = function.text.decode("utf-8")
    if index:
        return rule_synthesis.positions_of(accessors).get(callee) == index
    if callee not in _TS_FLAG_READ_CALLEES and callee not in accessors:
        return False
    if callee in _TS_AWAITED_ONLY_CALLEES:
        parent = call.parent
        return parent is not None and parent.type == "await_expression"
    return True


# ===========================================================================
# PHP  --  `const FLAG_KEY = 'old-checkout';`   (class-level or top-level)
# ===========================================================================

_PHP_FLAG_READ_CALLEES = frozenset({"boolVariation"})

#: PHP spells a string literal as two node types -- `'single'` is `string`,
#: `"double"` is `encapsed_string` -- and `php.toml` matches both. So does this.
_PHP_STRING_TYPES = ("string", "encapsed_string")

#: Nodes whose `(name)` child NAMES the thing rather than reading it. Broader
#: than strictly necessary on purpose: PHP reuses the bare `name` node for
#: class names, function names, method names and constant references alike, so
#: over-collecting here only pushes the binding count past one and refuses,
#: which is the safe direction.
_PHP_DECLARATION_PARENTS = (
    "const_element",
    "class_declaration",
    "interface_declaration",
    "trait_declaration",
    "enum_declaration",
    "enum_case",
    "function_definition",
    "method_declaration",
    "namespace_use_clause",
    "namespace_aliasing_clause",
)


def _php_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const`` element whose value is ``flag_key``.

    `property_declaration` -- including `public static $flagKey = '...'` -- is a
    different node type and is therefore unmatchable rather than refused, which
    is right: a static property is mutable and its declaration is not a
    resolvable value.

    ``define('FLAG_KEY', '...')`` is deliberately NOT resolved. It is a runtime
    function call, so it can sit behind a condition or in a loop, and deleting
    it is a different question from deleting a declaration. It stays a
    documented gap rather than a guess.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type != "const_declaration":
            continue
        elements = [c for c in node.named_children if c.type == "const_element"]
        # Exactly one, mirroring the TRAILING anchor in the rules -- naming
        # which anchor bounds what, because the pair bound different dimensions
        # until #2702 and a docstring that blurred them is a good part of why
        # that gap was easy to miss (#2700 records the same correction for Go).
        # A multi-element `const A = 'x', B = 'y';` is never matched there, so
        # the delete rule can never take a statement that also declares
        # something else.
        #
        # Nothing here filters on `visibility_modifier`, `final_modifier` or a
        # PHP 8.3 `type:`, and that is deliberate rather than incidental: a
        # modifier changes who may READ the constant, never whether its value is
        # resolvable. The rules' LEADING anchor used to disagree -- it required
        # the element to be the declaration's first named child, which every one
        # of those adds a node ahead of -- so `public const` was resolved here
        # and matched nowhere, the silent no-op of #2702.
        if len(elements) != 1:
            continue
        element = elements[0]
        name = next((c for c in element.named_children if c.type == "name"), None)
        value = next(
            (c for c in element.named_children if c.type in _PHP_STRING_TYPES), None
        )
        if name is None or value is None:
            continue
        content = next(
            (c for c in value.named_children if c.type == "string_content"), None
        )
        if content is None or _text(content, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(name, source_bytes),
                declaration=node,
                name_nodes=(name,),
            )
        )
    return found


def _php_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None or parent.type not in _PHP_DECLARATION_PARENTS:
        return False
    named = parent.child_by_field_name("name")
    if named is not None:
        return named.id == node.id
    # `const_element` names its constant through a positional `(name)` child.
    first = next((c for c in parent.named_children if c.type == "name"), None)
    return first is not None and first.id == node.id


def _php_is_own_removable_read(name_node: Node, accessors: frozenset[str]) -> bool:
    """:func:`_php_is_removable_read`, of a constant THIS file declares:
    ``Other::NAME`` and ``parent::NAME`` have the same shape and the const
    rules match them, but they hold another class's value."""
    return (
        _php_is_removable_read(name_node, accessors)
        and own_file_keys.judge(name_node, "php", _GO_FILE.get())[1] is None
    )


def _php_is_removable_read(name_node: Node, accessors: frozenset[str]) -> bool:
    """First argument of a ``boolVariation`` call -- what ``php_const.toml`` removes.

    Reached two ways, and both must be accepted or the gate disagrees with the
    rules: a top-level constant is referenced BARE (`FLAG_KEY`), a class
    constant through a `class_constant_access_expression` (`self::FLAG_KEY`,
    `Gate::FLAG_KEY`), which puts one extra node between the name and its
    argument.
    """
    candidate = name_node
    parent = name_node.parent
    if parent is not None and parent.type == "class_constant_access_expression":
        # The constant is the LAST child; the first is the scope (`self`, a
        # class name). A `self::FLAG_KEY` whose scope half happened to share the
        # name must not be read as the constant reference.
        last = parent.named_children[-1] if parent.named_children else None
        if last is None or last.id != name_node.id:
            return False
        candidate = parent
    return _php_is_removable_argument(candidate, accessors)


def _php_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    """Whether ``value`` is the first argument of a read the PHP rules fold:
    a ``boolVariation`` (or configured accessor) call, outside string
    interpolation. A static call (``Feature::active(…)``) is a read only for a
    configured accessor: the rules carry that arm in accessor clones alone
    (see the `; accessor-arm:` lines in ``php.toml``)."""
    call = _first_argument_of(value, "argument", "arguments")
    if call is None or call.type not in (
        "member_call_expression",
        "function_call_expression",
        "scoped_call_expression",
    ):
        return False
    callee = call.child_by_field_name("name") or call.child_by_field_name("function")
    if callee is None or callee.type != "name":
        return False
    name = callee.text.decode("utf-8")
    if call.type == "scoped_call_expression":
        if name not in accessors:
            return False
    elif name not in _PHP_FLAG_READ_CALLEES and name not in accessors:
        return False
    # The rules never fold a read inside string interpolation (`"{$c->...}"`
    # would become `"{true}"`), so it stays, and so must the const it reads.
    ancestor = call.parent
    while ancestor is not None:
        if ancestor.type in ("encapsed_string", "heredoc"):
            return False
        ancestor = ancestor.parent
    return True


# ===========================================================================
# Ruby  --  `FLAG_KEY = 'old-checkout'`  (and the `.freeze` idiom)
# ===========================================================================
#
# ONE OF THE TWO WEAK-CONSTANT LANGUAGES. Ruby has no compile-time constant:
# `FLAG_KEY = 'x'` is an ordinary assignment that merely WARNS when reassigned,
# so unlike C#'s `const`, Go's `const` or Java's `final` there is no language
# guarantee behind the declaration this resolves. The whole safety argument is
# therefore Gate 2's, and specifically its bound-exactly-once half: a
# reassignment is itself an `assignment` with the constant on the left, so it
# is counted as a binding, pushes the total past one, and refuses the file.
# That is a genuinely weaker footing than the typed languages have, and it is
# named here rather than glossed over -- see also `_python_key_consts`.

_RUBY_FLAG_READ_CALLEES = frozenset({"bool_variation"})


def _ruby_string_content(node: Node, source_bytes: bytes) -> str | None:
    """The text of a string literal, seeing through a trailing ``.freeze``.

    `FLAG_KEY = 'old-checkout'.freeze` is idiomatic Ruby -- common enough that
    ignoring it would leave most real codebases unmatched -- and it parses as a
    `call` whose RECEIVER is the string. `rules/ruby_const.toml` matches the
    same two shapes.
    """
    if node.type == "call":
        method = node.child_by_field_name("method")
        receiver = node.child_by_field_name("receiver")
        if (
            method is None
            or receiver is None
            or _text(method, source_bytes) != "freeze"
        ):
            return None
        node = receiver
    if node.type != "string":
        return None
    content = next(
        (c for c in node.named_children if c.type == "string_content"), None
    )
    return None if content is None else _text(content, source_bytes)


def _ruby_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every constant assignment whose value is ``flag_key``.

    ``left: (constant)`` is what separates a constant from a local: Ruby spells
    a lowercase local as `identifier`, so `flag_key = '...'` is a different node
    type and is unmatchable rather than refused.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type != "assignment":
            continue
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None or left.type != "constant":
            continue
        if _ruby_string_content(right, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(left, source_bytes),
                declaration=node,
                name_nodes=(left,),
            )
        )
    return found


def _ruby_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    # A reassignment binds too, and MUST be counted: it is the only thing
    # standing in for the compile-time guarantee Ruby does not provide.
    if parent.type in ("assignment", "operator_assignment"):
        left = parent.child_by_field_name("left")
        if left is not None and left.id == node.id:
            return True
    if parent.type in ("class", "module"):
        name = parent.child_by_field_name("name")
        if name is not None and name.id == node.id:
            return True
    return False


def _ruby_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> bool:
    """Whether the name is spelled somewhere no ``constant`` node covers.

    `private_constant :FLAG_KEY`, `deprecate_constant`, `public_constant`,
    `const_get(:FLAG_KEY)` and `const_defined?("FLAG_KEY")` all name the
    constant through a SYMBOL or a STRING, which `is_reference` never sees.
    Deleting the declaration under such a mention leaves code that raises
    `NameError` when it runs -- for `private_constant`, when the file loads.
    So any token spelling of the name outside a comment and outside a
    `constant` node (those the per-reference loop already judges) withholds
    the file and keeps the declaration. It is the same token scan the
    cross-file side runs over a declaring file, so the two agree on what a
    mention is; an over-count, such as the name inside a log message, only
    keeps a declaration.
    """
    names = sorted({const.name for const in consts})
    pattern = re.compile(
        rb"(?<![A-Za-z0-9_])(?:%s)(?![A-Za-z0-9_])"
        % b"|".join(re.escape(n.encode("utf-8")) for n in names)
    )
    covered = [
        (node.start_byte, node.end_byte)
        for node in _walk(root)
        if node.type == "comment"
        or (node.type == "constant" and _text(node, source_bytes) in names)
    ]
    return any(
        not any(start <= hit.start() < end for start, end in covered)
        for hit in pattern.finditer(source_bytes)
    )


def _ruby_is_removable_read(constant: Node, accessors: frozenset[str]) -> bool:
    """First argument of a ``bool_variation`` call -- what ``ruby_const.toml`` removes.

    ``accessors`` are the run's own wrapper names, matched on the same terms:
    the const rules are cloned for each of them, so a wrapper's read is one
    this file removes. See :func:`path_is_safe`.
    """
    return _own_owner_read(constant, accessors, "ruby", _ruby_is_removable_argument)


def _ruby_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    call = _first_argument_of(value, value.type, "argument_list")
    if call is None or call.type != "call":
        return False
    method = call.child_by_field_name("method")
    if method is None:
        return False
    if value.type != "constant" and call.child_by_field_name("receiver") is not None:
        # `recv&.read(A::KEY)`: the reader rules, which fold a qualified key,
        # match a plain `.` only.
        if _text_of(call.child_by_field_name("operator") or call) != ".":
            return False
    callee = method.text.decode("utf-8")
    return callee in _RUBY_FLAG_READ_CALLEES or callee in accessors


# ===========================================================================
# Dart  --  `const flagKey = 'old-checkout';`
# ===========================================================================

_DART_FLAG_READ_CALLEES = frozenset({"boolVariation"})

#: A `string_literal` in the GATE's grammar (tree-sitter-dart 0.1.0) exposes no
#: content child at all, so its text arrives WITH quotes. This is the only
#: language here whose key has to be recovered by unwrapping rather than by
#: reading a node. Anchored at both ends and requiring MATCHING quotes, which
#: is what excludes the two shapes an unwrap would otherwise get wrong: a raw
#: string (`r'...'`, whose text starts with `r`) and adjacent-literal
#: concatenation (`'a' 'b'`, whose text contains an inner quote pair). Both are
#: then treated as "not a resolvable key", which fails closed.
_DART_QUOTED = re.compile(r"^(['\"])([^'\"]*)\1$", re.DOTALL)


def _dart_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const``/``final`` declaration whose value is ``flag_key``.

    Immutability is STRUCTURAL in both Dart grammars: `const`/`final` parse
    into `static_final_declaration_list`, a mutable `var`/typed declaration
    into `initialized_identifier_list`. So there is no modifier to assert on --
    a reassignable key is unmatchable rather than refused, on the gate side
    exactly as in `dart_const.toml`.

    That agreement between the 0.1.0 gate grammar and the engine's 0.2.0 was
    CHECKED, not assumed. Dart is the language where the two differ most and
    where the seam has already produced corruption once (see CLAUDE.md), so
    anything else read from one side must be re-checked on the other.
    """
    found: list[KeyConst] = []
    for node in _walk(root):
        if node.type != "static_final_declaration":
            continue
        name = next((c for c in node.named_children if c.type == "identifier"), None)
        value = next(
            (c for c in node.named_children if c.type == "string_literal"), None
        )
        if name is None or value is None:
            continue
        quoted = _DART_QUOTED.match(_text(value, source_bytes))
        if quoted is None or quoted.group(2) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(name, source_bytes),
                declaration=node,
                name_nodes=(name,),
            )
        )
    return found


#: Dart: the parents under which an identifier is a pure READ of a name, never
#: a binder, a member name, a label or a pattern. Gate 2 refuses a file in which
#: the constant's name occurs anywhere else (see :func:`_dart_withholds`), so a
#: binder kind this list does not know is refused, not folded under.
_DART_READ_PARENTS = frozenset({
    "argument", "named_argument", "pair", "list_literal", "set_or_map_literal",
    "template_substitution", "additive_expression", "multiplicative_expression",
    "equality_expression", "relational_expression", "logical_and_expression",
    "logical_or_expression", "if_null_expression", "unary_expression",
    "type_cast_expression", "type_test_expression", "await_expression",
    "throw_expression", "parenthesized_expression", "return_statement",
    "expression_statement", "function_expression_body", "spread_element",
    "bitwise_and_expression", "bitwise_or_expression", "bitwise_xor_expression",
    "shift_expression",
})
#: Parents whose identifier is a read only in the named field.
_DART_READ_FIELDS = {
    "initialized_variable_definition": ("value",),
    "assignment_expression": ("right",),
    "conditional_expression": ("condition", "consequence", "alternative"),
}


#: Declarations with a body whose members the name could be looked up in first.
_DART_BODIES = frozenset({
    "class_definition", "mixin_declaration", "enum_declaration",
    "extension_declaration", "extension_type_declaration",
})
_DART_OBJECT_MEMBERS = frozenset({"hashCode", "runtimeType", "toString", "noSuchMethod"})


def _dart_inherits_here(node: Node, name: str, has_part: bool) -> bool:
    """Whether ``name`` read at ``node`` could resolve to a member rather than
    the top-level constant: Dart looks the enclosing class-like bodies up first,
    including inherited members, and those can come from another file.

    True inside any enclosing class, mixin, enum, extension or extension type
    body that has a supertype clause (`extends`, `with`, `implements`, `on`) or
    is an enum or extension (implicit members), when the name is public or the
    library has `part` files (private names cross files there); and for an
    `Object` member name inside any such body. An in-file supertype is not
    followed: it can itself extend a type of another file."""
    public = not name.startswith("_")
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.type in _DART_BODIES:
            if name in _DART_OBJECT_MEMBERS:
                return True
            risky = ancestor.type in (
                "enum_declaration", "extension_declaration", "extension_type_declaration",
            ) or any(
                c.type in ("superclass", "interfaces", "mixins", "on", "mixin_application_class")
                for c in ancestor.children
            )
            if risky and (public or has_part):
                return True
        ancestor = ancestor.parent
    return False


def _dart_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> bool:
    """Whether the constant's name occurs anywhere but its own declarator or a
    pure read (an allow-list of positions, :data:`_DART_READ_PARENTS`).

    The per-reference loop counts a handful of binder shapes, and every other
    binder (a `for`/`catch`/pattern variable, a getter or method of the same
    name, a field, an extension member) was invisible to it: a read inside such
    a scope was folded as the constant. Asking the other question, "is every
    occurrence a read", is sound by construction: nothing in the file can then
    rebind the name."""
    declared = {node.id for const in consts for node in const.name_nodes}
    names = {const.name for const in consts}
    has_part = any(c.type in ("part_directive", "part_of_directive") for c in root.children)
    for node in _walk(root):
        if node.type != "identifier" or node.id in declared:
            continue
        if _text(node, source_bytes) not in names:
            continue
        parent = node.parent
        if parent is None:
            return True
        if parent.type in ("unconditional_assignable_selector", "conditional_assignable_selector"):
            # `x.key`, `x?.key`, `this.key`: a member name, never the top-level constant.
            continue
        if _dart_inherits_here(node, _text(node, source_bytes), has_part):
            logging.getLogger(__name__).warning(
                "key constant %s is read at line %d inside a class, mixin, enum or "
                "extension whose members the name could come from (a supertype, "
                "an implicit member or a part file), so its reads are not folded "
                "and its declaration is kept",
                _text(node, source_bytes),
                node.start_point[0] + 1,
            )
            return True
        if parent.type in _DART_READ_PARENTS:
            continue
        fields = _DART_READ_FIELDS.get(parent.type)
        if fields is not None:
            index = next(i for i, c in enumerate(parent.children) if c.id == node.id)
            if parent.field_name_for_child(index) in fields:
                continue
        if parent.type in ("static_final_declaration", "initialized_identifier"):
            first = next((c for c in parent.named_children if c.type == "identifier"), None)
            if first is not None and first.id != node.id:
                continue
        logging.getLogger(__name__).warning(
            "key constant %s is also spelled at line %d as something other than a "
            "read of it (a variable, parameter, member or pattern of that name), "
            "so its reads are not folded and its declaration is kept",
            _text(node, source_bytes),
            node.start_point[0] + 1,
        )
        return True
    return False


def _dart_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "static_final_declaration":
        first = next((c for c in parent.named_children if c.type == "identifier"), None)
        return first is not None and first.id == node.id
    for holder in (
        "initialized_identifier",
        "initialized_variable_definition",
        "formal_parameter",
        "function_signature",
        "class_definition",
        "declared_identifier",
    ):
        if parent.type == holder:
            named = parent.child_by_field_name("name")
            if named is not None:
                if named.id == node.id:
                    return True
            else:
                first = next(
                    (c for c in parent.named_children if c.type == "identifier"), None
                )
                if first is not None and first.id == node.id:
                    return True
    # An assignment to the name means the declaration matched is not the
    # constant it appears to be. Counting it refuses, which is the safe way.
    if parent.type == "assignment_expression":
        left = parent.child_by_field_name("left")
        if left is not None and left.id == node.id:
            return True
    return False


def _dart_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """First argument of a ``boolVariation`` call.

    The GATE's Dart grammar parses a method call into a flat
    `identifier (selector (argument_part (arguments (argument ...))))` chain
    rather than the `call_expression` the engine sees, so this walks that shape
    instead: the argument's `arguments` ancestor is reached through
    `argument_part`, and the callee is the identifier of the PRECEDING
    selector.
    """
    return _own_owner_read(identifier, accessors, "dart", _dart_is_removable_argument)


def _dart_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    """``value`` is the key: an identifier, or the whole ``argument`` an
    ``Owner.NAME`` fills (this grammar has no node for the member access)."""
    argument = value if value.type == "argument" else value.parent
    if argument is None or argument.type != "argument":
        return False
    arguments = argument.parent
    if arguments is None or arguments.type != "arguments":
        return False
    if not arguments.named_children or arguments.named_children[0].id != argument.id:
        return False
    argument_part = arguments.parent
    if argument_part is None or argument_part.type != "argument_part":
        return False
    selector = argument_part.parent
    if selector is None or selector.type != "selector":
        return False
    parent = selector.parent
    if parent is None:
        return False
    # The callee is the selector immediately before this one -- either
    # `client.boolVariation(...)` (a preceding `unconditional_assignable_selector`)
    # or a bare `boolVariation(...)` (the identifier before the selector).
    previous = None
    for child in parent.named_children:
        if child.id == selector.id:
            break
        previous = child
    if previous is None:
        return False
    if value.type == "argument" and _text_of(previous).startswith("?"):
        return False  # `client?.boolVariation(A.key)`: no reader rule folds it
    if previous.type == "selector":
        previous = next(
            (
                c
                for c in _walk(previous)
                if c.type == "identifier"
            ),
            None,
        )
    if previous is None or previous.type != "identifier":
        return False
    callee = _text_of(previous)
    return callee in _DART_FLAG_READ_CALLEES or callee in accessors


def _text_of(node: Node) -> str:
    return node.text.decode("utf-8")


# ===========================================================================
# Python  --  `OLD_CHECKOUT = "old-checkout"` at module level
# ===========================================================================
#
# THE OTHER WEAK-CONSTANT LANGUAGE. Python has no constant at all: the
# UPPER_CASE name is a convention with nothing behind it, so `OLD_CHECKOUT` can
# be rebound anywhere. As in Ruby, the entire safety argument is Gate 2's
# bound-exactly-once half — a rebinding is an `assignment` with the name on the
# left and is counted, which pushes the total past one and withholds the file.
#
# Restricted to MODULE level, which is both where the convention lives and what
# `python_const.toml` matches: a name assigned inside a function is an ordinary
# local, and a class-body constant is reached as an ATTRIBUTE (`Flags.OLD`), a
# different node shape that neither half handles.

#: Callees whose FIRST argument `python_const.toml` resolves. `variation` is
#: generic over the flag's type in this SDK, so its rules additionally require a
#: BOOLEAN LITERAL default as the only available type evidence -- see
#: :func:`_python_is_removable_read`, which mirrors that exactly. Widening
#: either half without the other is how a non-boolean flag would get folded to
#: a boolean.
_PYTHON_FLAG_READ_CALLEES = frozenset({"variation", "get_boolean_value"})

#: Fields and parents that introduce a Python name.
_PYTHON_NAME_FIELD_PARENTS = ("function_definition", "class_definition")
_PYTHON_BINDING_PARENTS = (
    "parameters",
    "default_parameter",
    "typed_parameter",
    "typed_default_parameter",
    "list_splat_pattern",
    "dictionary_splat_pattern",
    "as_pattern_target",
    "global_statement",
    "nonlocal_statement",
    "aliased_import",
)


def python_key_literal(value: Node | None) -> Node | None:
    """The string literal a key constant's ``value`` is, or None.

    One definition with the ``right:`` of ``python_const*.toml``: a string, or
    one pair of parentheses around it (``X = (\\n    "key"\\n)``, a formatter's
    layout) with any comment or line continuation inside, and neither bytes nor
    a template (``b"key"`` and ``t"key"`` never equal the key)."""
    if value is not None and value.type == "parenthesized_expression":
        inner = [c for c in value.named_children if not c.is_extra]
        value = inner[0] if len(inner) == 1 else None
    if value is None or value.type != "string" or not value.children:
        return None
    return None if re.search(rb"[bBtT]", value.children[0].text) else value


def _python_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every MODULE-LEVEL assignment whose value is ``flag_key``."""
    found: list[KeyConst] = []
    for statement in root.named_children if root.type == "module" else ():
        if statement.type != "expression_statement":
            continue
        assignments = [
            c for c in statement.named_children if c.type == "assignment"
        ]
        if len(assignments) != 1:
            continue
        assignment = assignments[0]
        left = assignment.child_by_field_name("left")
        right = assignment.child_by_field_name("right")
        if left is None or right is None or left.type != "identifier":
            continue
        right = python_key_literal(right)
        if right is None:
            continue
        content = next(
            (c for c in right.named_children if c.type == "string_content"), None
        )
        # An f-string carries `interpolation` children; a concatenation of
        # adjacent literals is a `concatenated_string`. Requiring exactly one
        # `string_content` and no interpolation keeps both out.
        if content is None or any(
            c.type == "interpolation" for c in right.named_children
        ):
            continue
        if _text(content, source_bytes) != flag_key:
            continue
        found.append(
            KeyConst(
                name=_text(left, source_bytes),
                declaration=statement,
                name_nodes=(left,),
            )
        )
    return found


def _python_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    # A capture pattern (`case X:`, `case [X]:`) binds X: a `dotted_name` of
    # one name directly in a `case_pattern`. A dotted value pattern
    # (`case a.X:`) binds nothing.
    if (
        parent.type == "dotted_name"
        and len(parent.named_children) == 1
        and parent.parent is not None
        and parent.parent.type == "case_pattern"
    ):
        return True
    if parent.type in _PYTHON_NAME_FIELD_PARENTS:
        name = parent.child_by_field_name("name")
        if name is not None and name.id == node.id:
            return True
    if parent.type in _PYTHON_BINDING_PARENTS:
        return True
    # Any rebinding counts, and MUST: it is the only thing standing in for the
    # compile-time guarantee Python does not have. Covers `X = ...`,
    # `X: str = ...`, `X += ...`, `for X in ...`, `with ... as X`,
    # `except ... as X` (all `as_pattern`), and tuple targets.
    if parent.type in ("assignment", "augmented_assignment"):
        left = parent.child_by_field_name("left")
        if left is not None and (left.id == node.id or _contains(left, node)):
            return True
    if parent.type == "for_statement":
        left = parent.child_by_field_name("left")
        if left is not None and (left.id == node.id or _contains(left, node)):
            return True
    if parent.type in ("pattern_list", "tuple_pattern", "list_pattern"):
        return True
    if parent.type == "as_pattern":
        alias = parent.child_by_field_name("alias")
        if alias is not None and (alias.id == node.id or _contains(alias, node)):
            return True
        # `with open() as f` puts the target in an `as_pattern_target` child.
        return parent.named_children and parent.named_children[-1].id == node.id
    return False


def _contains(ancestor: Node, node: Node) -> bool:
    return any(child.id == node.id for child in _walk(ancestor))


#: The `not_contains` filters the positioned Python key-constant rule templates
#: (`python_const_key_positions.toml`, `python_xconst_key_positions.toml`) carry,
#: by the name of what they decline. :func:`python_declined_by_const_rules` must
#: decline exactly these; a test parses the TOML and compares.
PYTHON_CONST_RULE_FILTERS = {
    "list_splat": "((list_splat) @spread)",
    "dictionary_splat": "((dictionary_splat) @spread)",
    "comment": "((comment) @comment)",
}


#: The `not_enclosing_node` filters the same templates carry (whitespace is not
#: significant; the test normalises it): a call inside a decorator whose own call
#: is the accessor (``@flag_is_active(request, OLD)``, left for `python_gates`),
#: or is ``method_decorator``. :func:`python_declined_by_const_rules` mirrors both.
PYTHON_CONST_NOT_ENCLOSING = {
    "gate": (
        "((decorator (call function: [(attribute attribute: (identifier) @gate_fn) "
        "(identifier) @gate_fn])) @gate (#eq? @gate_fn \"@sdk_fn\"))"
    ),
    "adapter": (
        "((decorator (call function: [(attribute attribute: (identifier) @adapter_fn) "
        "(identifier) @adapter_fn])) @adapted (#eq? @adapter_fn \"method_decorator\"))"
    ),
}


def _python_callee_name(call: Node) -> str:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "attribute":
        function = function.child_by_field_name("attribute")
    return function.text.decode("utf-8") if function is not None and function.type == "identifier" else ""


def python_declined_by_const_rules(call: Node) -> bool:
    """Whether the positioned key-constant rules decline ``call``: a ``*args``,
    a ``**kwargs`` or a comment anywhere within it, or a call inside a decorator
    gate on the same accessor or on ``method_decorator``."""
    wanted = {"list_splat", "dictionary_splat", "comment"}
    if any(n.type in wanted for n in _walk(call)):
        return True
    callee = _python_callee_name(call)
    ancestor = call.parent
    while ancestor is not None:
        if ancestor.type == "decorator":
            gate = next((c for c in ancestor.named_children if c.type == "call"), None)
            if gate is not None and _python_callee_name(gate) in (callee, "method_decorator"):
                return True
        ancestor = ancestor.parent
    return False


def python_positioned_read(argument: Node, accessors: frozenset[str]) -> bool:
    """Whether ``argument`` is the key of a positioned accessor's read the rules remove.

    ``argument`` is the argument NODE (an identifier, or an attribute for a key
    of another module). It counts only in the slot the accessor was declared
    with (``get[1]``), and only when the rules would not decline the call."""
    arguments = argument.parent
    if arguments is None or arguments.type != "argument_list":
        return False
    index = next((i for i, c in enumerate(arguments.named_children) if c.id == argument.id), None)
    if not index:
        return False
    call = arguments.parent
    if call is None or call.type != "call" or python_declined_by_const_rules(call):
        return False
    function = call.child_by_field_name("function")
    if function is not None and function.type == "attribute":
        function = function.child_by_field_name("attribute")
    if function is None or function.type != "identifier":
        return False
    return rule_synthesis.positions_of(accessors).get(function.text.decode("utf-8")) == index


def _python_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """A read ``python_const.toml`` removes: the key is the first argument of a
    read callee, or the argument at the index a positioned accessor
    (``get[1]``) names.

    Mirrors those rules exactly, INCLUDING the boolean-literal requirement on
    `variation`: that SDK read is generic over the flag's type, so the literal
    default is the only evidence the flag is a boolean at all. `get_boolean_value`
    is boolean by name and needs none.
    """
    if python_positioned_read(identifier, accessors):
        return True
    call = _first_argument_of(identifier, "identifier", "argument_list")
    if call is None or call.type != "call":
        return False
    return _python_is_removable_call(call, accessors)


def _python_is_removable_call(call: Node, accessors: frozenset[str]) -> bool:
    """Whether ``call`` is a read ``python_const.toml`` (or an accessor clone) removes.

    The key's position is the caller's business: an identifier here, an
    attribute for a reader of another module's constant.
    """
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "attribute":
        function = function.child_by_field_name("attribute")
    if function is None or function.type != "identifier":
        return False
    callee = function.text.decode("utf-8")
    if callee in accessors:
        # An accessor's clone comes from `rules/python_const_accessors.toml`,
        # which anchors the key and NOTHING else. Requiring the boolean literal
        # here would withhold every file whose wrapper hides the default -- the
        # shape the accessor feature exists for, and #2617 all over again.
        return True
    if callee not in _PYTHON_FLAG_READ_CALLEES:
        return False
    if callee == "get_boolean_value":
        return True
    arguments = call.child_by_field_name("arguments")
    if arguments is None:
        return False
    positional = arguments.named_children
    # `variation(KEY, ctx, False)` -- third argument a boolean literal.
    if len(positional) >= 3 and positional[2].type in ("true", "false"):
        return True
    # `variation(KEY, context=ctx, default=False)` -- a `default=` keyword whose
    # value is a boolean literal, anywhere in the list.
    for argument in positional:
        if argument.type != "keyword_argument":
            continue
        name = argument.child_by_field_name("name")
        value = argument.child_by_field_name("value")
        if (
            name is not None
            and value is not None
            and name.text.decode("utf-8") == "default"
            and value.type in ("true", "false")
        ):
            return True
    return False


# ===========================================================================
# Kotlin  --  `const val FLAG_KEY = "old-checkout"`
# ===========================================================================
#
# THE ONE LANGUAGE WHERE THE RESOLUTION IS NOT A RULE. Kotlin's rules match a
# SENTINEL that `kotlin_sentinel` substitutes for the callee before the engine
# runs, so they never see the key at all -- which is why resolving a hoisted key
# lives in `kotlin_sentinel.const_val_keys` and only the DECLARATION DELETE is a
# rule (`kt_const.toml`). This profile is the dangling-reference half, and it is
# what makes Kotlin hold the same invariant as the other ten rather than a
# weaker one: the pre-pass already refuses a name bound more than once, but only
# this sees a reference that is not a flag read.
#
# `const` is REQUIRED, and not as a formality: in this grammar a plain `val` and
# a `var` are shaped IDENTICALLY (the keyword is an anonymous node), so without
# the modifier check a MUTABLE `var` would be resolved as a constant. `const
# val` is Kotlin's genuine compile-time constant.

#: The callees the pre-pass marks (`kotlin_sentinel.READ_CALLEES`), the same
#: object, so the gate cannot drift from the fold. The run's ``accessors`` are
#: added on top of it by :func:`_kotlin_is_removable_read`, and Kotlin is the
#: one language that needed NOTHING else for that to be safe: its fold is the
#: sentinel pre-pass, not a rule, and `kotlin_sentinel._callee_spans` has marked
#: `{SDK_FUNCTION_NAME, *accessors}` since accessors existed. So until #2730
#: this gate was the ONLY thing withholding an accessor's read of a hoisted key
#: -- the pre-pass would have folded it, `resolve_consts` was just never true
#: for such a file. The other nine languages needed a rule clone as well.
#: `getBooleanValue` is NOT import-gated here, on purpose: an import-less read
#: of a hoisted key is admitted, and the pre-pass then refuses the flag on it.
#: Withholding it here would keep the key unresolved, so nothing would refuse.
_KOTLIN_FLAG_READ_CALLEES = kotlin_sentinel.READ_CALLEES


_SWIFT_FLAG_READ_CALLEES = frozenset({"boolVariation"})

#: Parents under which a Swift `simple_identifier` INTRODUCES the name.
#:
#: `pattern` is the shared one and covers three constructs at once -- a
#: `property_declaration`'s name, a `for … in` variable and a `catch let` -- all
#: of which wrap the name in `pattern`. `guard_statement`/`if_statement` are
#: how the grammar spells an optional binding (`guard let X = …`), where the
#: name is a DIRECT child of the statement with no `pattern` around it.
#:
#: Deliberately over-inclusive. This set only ever raises the binding COUNT,
#: and the gate withholds when the count is not exactly one -- so a false
#: positive costs a file that could have been cleaned, while a miss costs a
#: WRONG-BRANCH FOLD. `parameter` is counted whole for the same reason: a Swift
#: parameter carries both an argument label and a local name, and separating
#: them buys nothing the gate can use.
_SWIFT_BINDING_PARENTS = (
    "pattern",
    "parameter",
    "lambda_parameter",
    "guard_statement",
    "if_statement",
    "function_declaration",
)


def _swift_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every `let` property declaration whose initialiser is exactly ``flag_key``.

    Must accept exactly what `swift_const.toml` accepts -- looser here and the
    delete rule strands a live reference, tighter and a file is withheld the
    rules could have cleaned. That file names four scopes (`source_file`,
    `class_body`, `enum_class_body`, `statements`); this walk does not filter on scope at all,
    which is the safe direction of the two: a declaration seen HERE but not
    matched by the rules is simply never deleted.

    `var` is excluded to match the rules. Its value cannot be read off the
    declaration, so the key it names is not knowable -- the same call every
    other language makes for a reassignable binding.
    """
    consts: list[KeyConst] = []
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type != "property_declaration":
            continue
        binding = next(
            (c for c in node.named_children if c.type == "value_binding_pattern"), None
        )
        if binding is None or _text(binding, source_bytes) != "let":
            continue
        # EXACTLY ONE binding. `let a = "x", b = "y"` is one declaration holding
        # several name/value pairs, and the delete rule removes the declaration
        # whole, so a key in one pair would take its siblings with it. The rules
        # anchor each pattern to its own literal for the same reason.
        patterns = [c for c in node.named_children if c.type == "pattern"]
        if len(patterns) != 1:
            continue
        pattern = patterns[0]
        name_node = next(
            (c for c in pattern.named_children if c.type == "simple_identifier"), None
        )
        if name_node is None:
            continue
        literal = next(
            (c for c in node.named_children if c.type == "line_string_literal"), None
        )
        if literal is None:
            continue
        # The literal's text carries its quotes, so read the content child. An
        # interpolated key has more than one child and is not a fixed key.
        content = literal.named_children
        if len(content) != 1 or _text(content[0], source_bytes) != flag_key:
            continue
        consts.append(
            KeyConst(
                name=_swift_name(name_node, source_bytes),
                declaration=node,
                name_nodes=(name_node,),
            )
        )
    return consts


def _swift_name(node: Node, source_bytes: bytes) -> str:
    """The name an identifier spells. Backticks may wrap any Swift name
    without changing it (`` `k` `` is `k`), and the grammar keeps them in the
    node's text, so a name is compared without them -- or a backticked
    binding of the constant's name is invisible to the count."""
    text = _text(node, source_bytes)
    if len(text) > 2 and text[0] == "`" and text[-1] == "`":
        return text[1:-1]
    return text


def _swift_is_reference(node: Node, source_bytes: bytes, name: str) -> bool:
    return node.type == "simple_identifier" and _swift_name(node, source_bytes) == name


def _swift_opens_a_supertype(node: Node) -> bool:
    """Whether the members of something other than ``node``'s own body are in
    unqualified scope inside it: an inheritance clause on a type, or any
    `extension` -- whose members are the extended type's, declared wherever
    that is. A `where Self: X` constraint, the other way to bring X's members
    in, is written only on an extension (or a method in one) among the
    declarations that hold code, so the extension test covers it; a `where`
    on a generic type constrains its parameters, not `Self`."""
    if node.type not in ("class_declaration", "protocol_declaration"):
        return False
    return any(c.type in ("extension", "inheritance_specifier") for c in node.children)


def _swift_adds_a_supertype(extension: Node, source_bytes: bytes) -> bool:
    """Whether an `extension` gives its type a supertype: an inheritance
    clause (`extension S: P {}`), or a `where Self: X` / `where Self == X`
    constraint. A `where T: Q` on a generic parameter adds nothing."""
    if any(c.type == "inheritance_specifier" for c in extension.children):
        return True
    for clause in (c for c in extension.named_children if c.type == "type_constraints"):
        for constraint in (c for c in clause.named_children if c.type == "type_constraint"):
            for inner in constraint.named_children:
                constrained = inner.child_by_field_name("constrained_type")
                if constrained is not None and _swift_name(constrained, source_bytes) == "Self":
                    return True
    return False


@dataclass(frozen=True)
class _SwiftSupertypes:
    """What one Swift file says about which of its types have a supertype."""

    #: Last names of the types an extension here gives a supertype.
    extended: frozenset[str]
    #: Names of the types declared here with an inheritance clause.
    clause: frozenset[str]
    #: An extension here adds a supertype to a name this file cannot tie to
    #: one of its own types by its full path, so it may extend any of them.
    anything: bool

    def has_one(self, name: str) -> bool:
        return self.anything or name in self.extended or name in self.clause


def _swift_supertypes(root: Node, source_bytes: bytes) -> _SwiftSupertypes:
    """Which types of THIS file may have a supertype.

    A type declared with no inheritance clause still gains the protocol's
    extension members when an extension adds the conformance, and they are
    in unqualified scope in the type's ORIGINAL body too.

    An extension is TIED to a type of this file only when its full written
    path is a nesting chain declared here: `extension S` needs a TOP-LEVEL
    `S` (a nested or function-local `S` is not visible at file scope), and
    `extension Keys.V` needs `V` declared in `Keys`'s body (or in an
    extension of `Keys`). A tied extension counts for its type, matched on
    the read's path by LAST name, which is coarser and can only withhold
    more. Any other extension (spelled through a typealias from this file or
    another, `extension T: P {}`, `extension NS.T: P {}`; module-qualified,
    `extension App.S: P {}`, since this file cannot tell a module name from
    a type's; or of an outside type, `extension UIViewController: P {}`)
    cannot be tied, so it counts for every type here. An extension of sugar
    (`[Int]`, `Int?`) names a standard-library type, never one declared
    here, so it is not counted."""
    chains: set[tuple[str, ...]] = set()
    clause: set[str] = set()
    adding: list[list[str]] = []
    for node in _walk(root):
        own = _swift_type_name(node, source_bytes)
        if own is not None:
            chain = _swift_type_chain(node, source_bytes)
            if chain is not None:
                chains.add(chain)
            if any(c.type == "inheritance_specifier" for c in node.children):
                clause.add(own)
            continue
        if node.type != "class_declaration" or not any(c.type == "extension" for c in node.children):
            continue
        if not _swift_adds_a_supertype(node, source_bytes):
            continue
        written = node.child_by_field_name("name")
        if written is None or written.type != "user_type":
            continue
        segments = [_swift_name(c, source_bytes) for c in written.named_children if c.type == "type_identifier"]
        if segments:
            adding.append(segments)
    aliases = {
        _swift_name(name, source_bytes)
        for node in _walk(root)
        if node.type == "typealias_declaration"
        for name in [node.child_by_field_name("name")]
        if name is not None
    }
    anything = any(
        tuple(segments) not in chains or any(s in aliases for s in segments) for segments in adding
    )
    return _SwiftSupertypes(
        frozenset(segments[-1] for segments in adding), frozenset(clause), anything
    )


def _swift_type_chain(node: Node, source_bytes: bytes) -> tuple[str, ...] | None:
    """The dotted path a type declared here is reachable by from file scope
    (`("Keys", "V")` for `struct V` in `enum Keys`, or in an `extension
    Keys`); None for a type declared inside a function or anything else
    that is not a type body."""
    own = _swift_type_name(node, source_bytes)
    if own is None:
        return None
    body = node.parent
    if body is None:
        return None
    if body.type == "source_file":
        return (own,)
    holder = body.parent
    if body.type not in ("class_body", "enum_class_body", "protocol_body") or holder is None:
        return None
    if any(c.type == "extension" for c in holder.children):
        written = holder.child_by_field_name("name")
        if written is None or written.type != "user_type" or holder.parent is None or holder.parent.type != "source_file":
            return None
        outer = tuple(_swift_name(c, source_bytes) for c in written.named_children if c.type == "type_identifier")
        return (*outer, own) if outer else None
    outer_chain = _swift_type_chain(holder, source_bytes)
    return None if outer_chain is None else (*outer_chain, own)


def _swift_type_name(node: Node, source_bytes: bytes) -> str | None:
    """The name a struct/class/enum/actor/protocol declaration introduces;
    None for an extension (or anything else)."""
    if node.type not in ("class_declaration", "protocol_declaration"):
        return None
    if any(c.type == "extension" for c in node.children):
        return None
    name = node.child_by_field_name("name")
    return None if name is None else _swift_name(name, source_bytes)


def _swift_is_static_member(member: Node, source_bytes: bytes) -> bool:
    """A `static` or `class` member: a type-level context. The grammar puts
    `class func`'s `class` straight under the declaration, not in its
    modifiers."""
    if any(not c.is_named and c.type in ("static", "class") for c in member.children):
        return True
    return any(
        m.type == "property_modifier" and _text(m, source_bytes) in ("static", "class")
        for mods in member.named_children if mods.type == "modifiers"
        for m in mods.named_children
    )


def _swift_withholds(root: Node, source_bytes: bytes, consts: list[KeyConst]) -> bool:
    """The Swift hazards the per-reference count cannot see.

    1. **A backtick.** The rules compare the name as WRITTEN, so a backticked
       declaration and a plain read (or the reverse) never match: the fold
       skips the read and the delete strands it.
    2. **A supertype's member.** Unqualified lookup tries every enclosing
       type's members, its superclass's and its protocols' extensions' before
       an outer scope. So a read below a type (or extension) that the
       declaration's own scope does not hold, and that inherits anything,
       may mean a member declared in another file or outside the checkout.
       The `enclosing_node` filter cannot see that member and would fold this
       flag's value over a different string. A type with no inheritance
       clause of its own counts too when an extension in this file gives it
       a supertype (`extension S: P {}`), or when one here extends a name
       this file cannot tie to its own types. One added in ANOTHER file
       stays invisible here.
    3. **An instance context in the holder.** A `static let` cannot be used
       from an instance method, initializer, accessor or computed property of
       its own type: that does not compile. So a bare read there that does
       compile means an instance member something else supplies (a
       supertype, a conformance added in another file, a macro), and it is
       withheld whatever this file says about the holder's supertypes.
    4. **A mention outside the declaration's scope node.** The fold rules
       reach only reads inside the node that holds the declaration (the file,
       a type body, a function's statements). A read elsewhere, such as in the
       type's own body when the constant is declared in an extension of it,
       would be left behind by the delete.
    """
    types: _SwiftSupertypes | None = None
    for const in consts:
        declared = const.name_nodes[0]
        if _text(declared, source_bytes) != const.name:
            return True
        scope = const.declaration.parent
        if scope is None:
            return True
        holder = scope.parent if scope.type != "source_file" else None
        if holder is not None and holder.type not in ("class_declaration", "protocol_declaration"):
            holder = None
        if holder is not None and not _swift_is_static_member(const.declaration, source_bytes):
            holder = None  # an instance constant: the holder's own member wins in an instance context
        for node in _walk(root):
            if node.id == declared.id or not _swift_is_reference(node, source_bytes, const.name):
                continue
            if own_file_keys.access_of(node, "swift") is not None:
                continue  # `Owner.NAME`: no unqualified lookup, judged as a reference
            current = node.parent
            member: Node | None = None
            nested = False
            while current is not None and current.id != scope.id:
                if _swift_opens_a_supertype(current):
                    return True
                own = _swift_type_name(current, source_bytes)
                if own is not None:
                    nested = True
                    if types is None:
                        types = _swift_supertypes(root, source_bytes)
                    if types.has_one(own):
                        return True
                member = current
                current = current.parent
            if current is None:
                return True  # outside the scope the rules fold in: the delete would strand it
            if holder is None or nested or member is None:
                continue
            if not _swift_is_static_member(member, source_bytes):
                return True
    return False


def _swift_is_binding(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type in _SWIFT_BINDING_PARENTS


def _swift_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """First argument of a ``boolVariation`` call -- what the const rules fold.

    Swift puts a `call_suffix` between the argument list and the call, which no
    other language here does, so `_first_argument_of` returns the SUFFIX and the
    call is one level further up.
    """
    return _own_owner_read(identifier, accessors, "swift", _swift_is_removable_argument)


def _swift_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    suffix = _first_argument_of(value, "value_argument", "value_arguments")
    if suffix is None or suffix.type != "call_suffix":
        return False
    call = suffix.parent
    if call is None or call.type != "call_expression":
        return False
    callee = call.named_children[0] if call.named_children else None
    if callee is None:
        return False
    # The three callee shapes swift_const.toml matches: a method
    # (`client.boolVariation`), a bare accessor (`useFlag`), and a negated bare
    # accessor in older grammars, which wrapped the callee rather than the call
    # in the `!` (see rules/swift.toml).
    if callee.type == "navigation_expression":
        suffixes = [c for c in callee.named_children if c.type == "navigation_suffix"]
        if not suffixes:
            return False
        callee = next(
            (c for c in suffixes[-1].named_children if c.type == "simple_identifier"),
            None,
        )
    elif callee.type == "prefix_expression":
        callee = next(
            (c for c in callee.named_children if c.type == "simple_identifier"), None
        )
    if callee is None or callee.type != "simple_identifier":
        return False
    # A backticked key is never removed: the rules compare it as written.
    if b"`" in value.text:
        return False
    # The reader rules fold a qualified key, and none through `client?.`.
    if value.type != "simple_identifier" and b"?" in call.named_children[0].text:
        return False
    name = callee.text.decode("utf-8")
    return name in _SWIFT_FLAG_READ_CALLEES or name in accessors


def _kotlin_key_consts(root: Node, source_bytes: bytes, flag_key: str) -> list[KeyConst]:
    """Every ``const val`` whose value is ``flag_key``.

    Shares its reading with `kotlin_sentinel.const_val_keys`, which is the half
    that decides what the pre-pass rewrites -- the two must agree on what counts
    as a resolvable constant or the delete rule can strand a live reference.
    """
    return [
        KeyConst(name=name, declaration=node, name_nodes=(name_node,))
        for name, node, name_node, key in kotlin_sentinel.const_val_declarations(root)
        if key == flag_key
    ]


def _kotlin_is_binding(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("variable_declaration", "parameter"):
        first = next((c for c in parent.named_children if c.type == "identifier"), None)
        return first is not None and first.id == node.id
    for holder in ("function_declaration", "class_declaration", "object_declaration"):
        if parent.type == holder:
            name = parent.child_by_field_name("name")
            if name is not None and name.id == node.id:
                return True
    if parent.type == "assignment":
        left = parent.child_by_field_name("left")
        if left is not None and left.id == node.id:
            return True
    return False


def _kotlin_is_removable_read(identifier: Node, accessors: frozenset[str]) -> bool:
    """First argument of a read the pre-pass marks (``boolVariation``, ``getBooleanValue``).

    ``accessors`` are matched here for a reason unique to Kotlin: the pre-pass
    has ALWAYS marked them (`kotlin_sentinel._callee_spans`), so this gate was
    the only thing withholding a wrapper's read of a hoisted key. No rule clone
    was needed on the Kotlin side. See :func:`path_is_safe`.
    """
    return _own_owner_read(identifier, accessors, "kt", _kotlin_is_removable_argument)


def _kotlin_is_removable_argument(value: Node, accessors: frozenset[str]) -> bool:
    if value.type != "identifier" and len(value.parent.named_children) != 1:
        return False  # `key = Keys.NAME`: the pre-pass resolves a proven owner unlabelled only
    call = _first_argument_of(value, "value_argument", "value_arguments")
    if call is None or call.type != "call_expression":
        return False
    callee = call.named_children[0] if call.named_children else None
    if callee is None:
        return False
    # An OPTIONAL call is skipped by the pre-pass (`_is_optional_call`), so it
    # is never sentinel-ified and never folded. Counting it as removable here
    # would let the delete rule take a declaration that call still reads --
    # this half must not be more permissive than the pre-pass.
    if kotlin_sentinel._is_optional_call(callee):
        return False
    # `client.boolVariation(...)` is a navigation expression whose LAST
    # identifier is the method; a bare `boolVariation(...)` is the identifier.
    if callee.type == "navigation_expression":
        identifiers = [c for c in callee.named_children if c.type == "identifier"]
        callee = identifiers[-1] if identifiers else None
    if callee is None or callee.type != "identifier":
        return False
    name = callee.text.decode("utf-8")
    return name in _KOTLIN_FLAG_READ_CALLEES or name in accessors


# ===========================================================================
# The registry
# ===========================================================================

_PROFILES.update(
    {
        "csharp": _Profile(
            key_consts=_csharp_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("identifier",)),
            is_binding=_csharp_is_binding,
            is_removable_read=_csharp_is_removable_read,
        ),
        "go": _Profile(
            key_consts=_go_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("identifier",)),
            is_binding=_go_is_binding,
            is_removable_read=_go_is_removable_read,
            withholds=_go_withholds,
            fold_only_withholds=_go_fold_only_withholds,
            local_scope=_go_local_scope,
        ),
        **{
            language: _Profile(
                key_consts=_ts_key_consts,
                is_reference=_ts_is_reference,
                # Reuses `ts_syntax`'s own binding traversal rather than a
                # second copy of its field rules — see `binding_nodes` there.
                binding_ids=_ts_binding_ids,
                is_removable_read=_ts_is_removable_read,
                withholds=_ts_withholds,
                fold_only_withholds=_ts_fold_only_withholds,
                local_scope=_ts_local_scope,
                withholds_reason=_ts_withholds_reason,
            )
            for language in ("ts", "tsx", "js")
        },
        "swift": _Profile(
            key_consts=_swift_key_consts,
            is_reference=_swift_is_reference,
            is_binding=_swift_is_binding,
            is_removable_read=_swift_is_removable_read,
            withholds=_swift_withholds,
        ),
        "kt": _Profile(
            key_consts=_kotlin_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("identifier",)),
            is_binding=_kotlin_is_binding,
            is_removable_read=_kotlin_is_removable_read,
        ),
        "python": _Profile(
            key_consts=_python_key_consts,
            # A string whose whole content is the name counts too: `__all__`
            # listing it, or `globals()["NAME"]`, reaches the constant by
            # name, so deleting it breaks `from m import *` or the lookup.
            # It is neither a binding nor a removable read, so the file is
            # withheld.
            is_reference=lambda n, b, name: _is_named_identifier(
                n, b, name, ("identifier", "string_content")
            ),
            is_binding=_python_is_binding,
            is_removable_read=_python_is_removable_read,
        ),
        "dart": _Profile(
            key_consts=_dart_key_consts,
            # `'$NAME'` is its own leaf type. No rule substitutes the short
            # form, so it is never a removable read.
            is_reference=lambda n, b, name: _is_named_identifier(
                n, b, name, ("identifier", "identifier_dollar_escaped")
            ),
            is_binding=_dart_is_binding,
            is_removable_read=_dart_is_removable_read,
            withholds=_dart_withholds,
        ),
        "ruby": _Profile(
            key_consts=_ruby_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("constant",)),
            is_binding=_ruby_is_binding,
            is_removable_read=_ruby_is_removable_read,
            withholds=_ruby_withholds,
        ),
        "php": _Profile(
            key_consts=_php_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("name",)),
            is_binding=_php_is_binding,
            is_removable_read=_php_is_own_removable_read,
        ),
        "java": _Profile(
            key_consts=_java_key_consts,
            is_reference=lambda n, b, name: _is_named_identifier(n, b, name, ("identifier",)),
            is_binding=_java_is_binding,
            is_removable_read=_java_is_removable_read,
            fold_only_withholds=_java_fold_only_withholds,
            local_scope=_java_local_scope,
        ),
    }
)

_KEY_ARGUMENTS.update(
    {
        "swift": _swift_is_removable_argument,
        "java": _java_is_removable_argument,
        "kt": _kotlin_is_removable_argument,
        "dart": _dart_is_removable_argument,
        "php": _php_is_removable_argument,
        "ruby": _ruby_is_removable_argument,
    }
)

# ERB shares RUBY's profile object outright, and that is the honest spelling of
# what is going on: `.erb` takes `ruby_const.toml` through `rule_base`, so the
# rules this gate has to mirror are Ruby's, node for node. A copy would be a
# second thing to keep in step with those rules for no benefit at all.
#
# **The TREE it is handed is NOT the template's.** `syntax.const_path_is_safe`
# substitutes the CODE VIEW — every `code` token of the template, joined — and
# parses THAT as Ruby before calling in here. Without that step a Ruby profile
# over a template tree finds no constant in any file and reports every one
# trivially safe, which is the vacuous gate this module's docstring warns
# about: `ruby_const.toml` would run over `.erb` with no shadow check at all.
# It is the one place where "no profile" and "a profile that can never match"
# fail identically, and neither is visible from the outside.
#
# Dropping the markup on the way is correct rather than merely convenient: a
# constant's name appearing in the page's TEXT is not a reference to it, and
# counting one would withhold a file over a word.
#
# Assigned after the update above rather than inside it, because a dict literal
# cannot read the mapping it is building.
#
# What the RUNTIME actually uses this entry for is MEMBERSHIP, not lookup:
# `syntax.const_path_is_safe` rebinds `language` to `"ruby"` before calling in
# here, so `_PROFILES["ruby"]` is what gets fetched. The `erb` key earns its
# place by making `supported_languages()` contain `"erb"`, which is the test
# that decides whether the code view is derived at all. Sharing Ruby's object
# rather than copying it is still the right spelling — it is what
# `test_the_erb_profile_is_rubys_own_object` pins — but do not read this line as
# the thing that answers an `erb` question. Anything that calls `key_consts`
# for `erb` directly owes it the same derivation.
_PROFILES["erb"] = _PROFILES["ruby"]

# Blade the same way, over PHP: `.blade.php` takes `php_const.toml` through
# `rule_base`, and `syntax.const_path_is_safe` judges the view's code view
# (`blade_code.code_view`, the PHP it compiles to) under PHP's profile.
_PROFILES["blade"] = _PROFILES["php"]
