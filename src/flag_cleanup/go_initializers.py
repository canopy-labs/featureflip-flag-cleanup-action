"""Go ``if`` initializers that went with code the flag kept from running.

Gate 1 counts Go's ``if`` initializers before and after the run and refuses
when the count falls (see ``_lost_side_effects`` in :mod:`flag_cleanup.syntax`):
``if v := prime(); <read> { … }`` runs ``prime()`` whatever the flag says, and
folding that ``if`` away loses the call. A whole-file count cannot tell that
initializer from one inside code the fold deleted because it never ran:
``if err := run(); err != nil {`` in the removed branch, or in the tail after a
kept ``return``. Those went with their code, and that is the point of the
removal.

:func:`dead_code_initializers` counts the second kind from the engine's own
edits, which Gate 1 then excuses. Each edit replaces a matched node with its
replacement, and the initializers in the first and not the second went with
that edit. One of them is NOT excused: the matched node's OWN initializer,
when the node is an ``if`` the edit folded rather than an unreachable statement
it deleted. That is the ``if v := prime(); <read>`` shape, and it is what the
count is for. Anything else that lowers the count (an edit made outside the
engine, a match the parse below cannot read) is not excused either, so the
count still refuses it.
"""

from __future__ import annotations

from collections.abc import Iterable

from tree_sitter import Node

from flag_cleanup.syntax import _parse, _walk

#: The engine's Go rules that delete a statement because nothing can reach it.
#: Its own initializer never runs, so it goes with the statement. Any other
#: rule that matches an ``if`` folds it, and must keep the initializer.
_UNREACHABLE_RULES = frozenset(
    {
        "delete_statement_after_return",
        "delete_statement_after_returning_block",
        "delete_statement_after_terminating_switch",
        "delete_statement_after_terminating_select",
        "delete_statement_after_terminating_type_switch",
    }
)

#: The engine's Go rules that drop an ``if`` initializer binding a boolean
#: literal, after inlining it (``if on := true; on {`` is ``if true {``). The
#: literal ran nothing, so its initializer is excused like dead code.
_INLINED_LITERAL_RULES = frozenset({"delete_if_initializer_declaration"})


#: The engine's Go rules that fold an ``if INIT; <literal>`` and keep what the
#: initializer does: as a statement in front of the arm the literal selects, as
#: ``_ = f()`` when nothing it declares can be read, or not at all when it does no
#: work. The initializer left the ``if`` header and its effect did not leave the
#: program, so the header's own initializer is excused here, not refused as lost.
#: An engine without these rules never names them, and the count refuses as before.
_KEPT_ARM: dict[str, str | None] = {
    # A `true` fold keeps the consequence...
    "simplify_if_statement_true_initializer_hoist": "consequence",
    "simplify_if_statement_true_initializer": "consequence",
    "simplify_if_statement_true_initializer_nested": "consequence",
    "simplify_if_statement_true_initializer_empty": "consequence",
    "simplify_if_statement_true_initializer_empty_hoist": "consequence",
    "simplify_else_if_true_initializer": "consequence",
    "simplify_else_if_true_initializer_nested": "consequence",
    "simplify_else_if_true_initializer_empty": "consequence",
    # ...a `false` fold keeps the alternative (a block, or an `else if`)...
    "simplify_if_statement_false_initializer_hoist": "alternative",
    "simplify_if_statement_false_initializer": "alternative",
    "simplify_if_statement_false_initializer_nested": "alternative",
    "simplify_if_statement_false_initializer_empty": "alternative",
    "simplify_if_statement_false_initializer_empty_hoist": "alternative",
    "simplify_if_statement_false_else_if_initializer_hoist": "alternative",
    "simplify_if_statement_false_else_if_initializer": "alternative",
    "simplify_else_if_false_initializer": "alternative",
    "simplify_else_if_false_initializer_nested": "alternative",
    "simplify_else_if_false_initializer_empty": "alternative",
    "simplify_else_if_false_else_if_initializer": "alternative",
    # ...and these keep no arm at all.
    "delete_if_statement_false_work_free_initializer": None,
    "blank_if_statement_false_initializer_1": None,
    "blank_if_statement_false_initializer_2": None,
    "blank_if_statement_false_initializer_3": None,
    "blank_if_statement_false_initializer_4": None,
    "keep_if_statement_false_initializer_statement": None,
}
_KEPT_INITIALIZER_RULES = frozenset(_KEPT_ARM)


#: The one listed rule that keeps nothing of the initializer, by design: a
#: work-free ``x := 1`` does no work, so there is no text of it to find afterwards.
_WORK_FREE_RULE = "delete_if_statement_false_work_free_initializer"


def dead_code_initializers(edits: Iterable[tuple[str, str, str]]) -> int:
    """How many ``if`` initializers the engine's ``(rule, matched, replacement)``
    edits removed along with code that could not run."""
    total = 0
    for rule, matched, replacement in edits:
        if rule in _INLINED_LITERAL_RULES:
            total += 1
            continue
        removed = _initializers(matched) - _initializers(replacement)
        if rule not in _UNREACHABLE_RULES and not _kept(rule, matched, replacement) and _own_initializer(matched):
            removed -= 1
        total += max(0, removed)
    return total


#: The statement kinds an initializer can be, and so the nodes searched for it.
_STATEMENTS = frozenset(
    {
        "expression_statement",
        "assignment_statement",
        "short_var_declaration",
        "send_statement",
        "inc_statement",
        "dec_statement",
    }
)


def _tokens(node: Node) -> tuple[str, ...]:
    """The leaf texts of ``node`` in order, comments left out: what a statement
    says, not how it is spaced, so ``a - -b`` and ``a--b`` stay different."""
    if node.type == "comment":
        return ()
    if node.child_count == 0:
        return (node.text.decode(),)
    return tuple(t for child in node.children for t in _tokens(child))


#: Constructs whose bodies are not the statement list the fold wrote: a statement
#: inside one of them runs conditionally, later, or elsewhere, so it is never the
#: initializer kept in place.
_OPAQUE = frozenset(
    {
        "func_literal",
        "go_statement",
        "defer_statement",
        "if_statement",
        "for_statement",
        "expression_switch_statement",
        "type_switch_statement",
        "select_statement",
    }
)


def _statements(root: Node) -> list[tuple[str, ...]]:
    """The token sequence of every statement of the list ``root`` holds, and of
    plain blocks nested in it, but not of anything inside an :data:`_OPAQUE`
    construct."""
    if root.type in _OPAQUE:
        return []
    found: list[tuple[str, ...]] = []

    def visit(node: Node) -> None:
        if node.type in _OPAQUE:
            return
        if node.type in _STATEMENTS:
            found.append(_tokens(node))
        for child in node.children:
            visit(child)

    for child in root.children:
        visit(child)
    return found


def _kept(rule: str, matched: str, replacement: str) -> bool:
    """Whether ``rule`` is one that keeps the initializer's effect AND its
    ``replacement`` really holds the initializer as a statement: the statement
    itself (hoisted, or inside the block form), or ``_, … = <right-hand side>``
    when the names were blanked. Compared token by token over the parsed
    replacement, so the call spelled in a comment or a string, inside a longer
    name or another expression, or in the arm's own statement does not count.
    One statement is consumed per initializer, and a statement the matched arms
    already held is not counted again. The name alone is not proof. Any doubt
    answers no, which excuses less."""
    if rule not in _KEPT_ARM:
        return False
    if rule == _WORK_FREE_RULE:
        return True
    matched_root = _tree(matched)
    for node in _walk(matched_root):
        if node.type == "if_statement":
            init = node.child_by_field_name("initializer")
            if init is None or init.has_error:
                return False
            break
    else:
        return False
    replacement_root = _tree(replacement)
    if replacement_root.has_error:
        return False
    wanted = [_tokens(init)]
    if init.type == "short_var_declaration":
        left, right = init.child_by_field_name("left"), init.child_by_field_name("right")
        if left is not None and right is not None:
            names = sum(1 for c in left.children if c.type == "identifier")
            blanked: list[str] = []
            for k in range(names):
                if k:
                    blanked.append(",")
                blanked.append("_")
            wanted.append(tuple(blanked) + ("=",) + _tokens(right))
    # Statements of the arm the rule keeps: copies in the arm it deletes are gone.
    kept_arm = _KEPT_ARM[rule]
    arm = node.child_by_field_name(kept_arm) if kept_arm else None
    held = _statements(arm) if arm is not None else []
    have = _statements(replacement_root)
    return any(have.count(w) > held.count(w) for w in wanted)


def _tree(fragment: str) -> Node:
    """``fragment`` parsed as statements of a function body, or as the
    clauses of a ``switch`` when it starts with one."""
    text = fragment.strip()
    if text.startswith(("case ", "case\t", "default:", "default ")):
        text = f"switch {{\n{text}\n}}"
    return _parse(f"package p\n\nfunc _() {{\n{text}\n}}\n", "go")


def _initializers(fragment: str) -> int:
    if "if" not in fragment:
        return 0
    return sum(
        1
        for node in _walk(_tree(fragment))
        if node.type == "if_statement" and node.child_by_field_name("initializer") is not None
    )


def _own_initializer(matched: str) -> bool:
    """Whether the matched node is itself an ``if`` with an initializer. Any
    doubt answers yes, which excuses less."""
    text = matched.lstrip()
    if not text.startswith("if"):
        return False
    for node in _walk(_tree(matched)):
        if node.type == "if_statement":
            return node.child_by_field_name("initializer") is not None or node.has_error
    return True
