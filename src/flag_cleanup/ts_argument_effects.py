"""What a removed TypeScript or JavaScript read's arguments did when they were evaluated.

``flags.isEnabled("key", i++)`` counts whatever the flag says. Folded, the call
goes, and its arguments with it. Two answers, asked of the finished rewrite for
each read it removed (:func:`flag_cleanup.ts_callback_reads.gone`):

- an argument that certainly acts (an assignment, ``++``/``--``, ``await``,
  ``yield``, ``delete``) refuses the flag and names the line;
- a call or a ``new`` most often only builds the evaluation context, and nothing
  here can tell. It goes with the read, and the pull request names it, unless
  the customer listed it in ``side-effect-free-calls``.

Code inside a function or a class written in an argument does not run at the
read: whether the function is ever called is ``ts_callback_reads``' question. A
member read counts as none, as everywhere else in this tool. Go keeps such work
as a statement of its own (:mod:`flag_cleanup.go_read_effects`), and a wrapper's
call with work in its arguments is not folded at all.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator

from tree_sitter import Node

from flag_cleanup import inert_calls, ts_new, ts_scope
from flag_cleanup.ts_callback_reads import Gone, _name, assumed, short
from flag_cleanup.ts_refers import FUNCTIONS, arguments

#: The ``bindings`` kind of a call that went with the read it was an argument of.
DROPPED_CALL = "dropped argument call"
#: The one of a value a removed read was handed, taken for the evaluation context by its name.
ASSUMED_CONTEXT = "assumed evaluation context"

_ACTS = {
    "assignment_expression": "an assignment",
    "augmented_assignment_expression": "an assignment",
    "update_expression": "an update",
    "await_expression": "an `await`",
    "yield_expression": "a `yield`",
}
_CALLS = frozenset({"call_expression", "new_expression"})


def _evaluated(node: Node) -> Iterator[Node]:
    """``node`` and all of it that runs when it is evaluated, in source order."""
    pending = [node]
    while pending:
        current = pending.pop()
        if current.type in FUNCTIONS or current.type == "class":
            continue
        yield current
        pending.extend(reversed(current.named_children))


def _act(node: Node) -> str | None:
    if node.type == "unary_expression" and ts_scope.text(node).startswith("delete"):
        return "a `delete`"
    return _ACTS.get(node.type)


def _spelled(node: Node) -> str:
    return "".join(ts_new.plain(ts_scope.text(node)).split())


def _vanished(found: Gone, wanted: Callable[[Node], bool]) -> Iterator[tuple[Node, Node]]:
    """``(read, node)`` for each node of a removed read's arguments that
    ``wanted`` takes and the result holds fewer of than the customer's file:
    one that only moved is still there."""
    fewer = Counter(_spelled(n) for n in _all(found.root) if wanted(n))
    fewer.subtract(_spelled(n) for n in _all(found.after) if wanted(n))
    seen: set[int] = set()
    holding = [c for c in found.reads if any(wanted(n) for a in arguments(c) for n in _evaluated(a))]
    for call in found.lost(holding):
        for argument in arguments(call):
            for node in _evaluated(argument):
                if not wanted(node) or node.id in seen:
                    continue
                seen.add(node.id)
                if fewer[_spelled(node)] > 0:
                    fewer[_spelled(node)] -= 1
                    yield call, node


def _all(root: Node) -> Iterator[Node]:
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.named_children)


def reason(found: Gone) -> str | None:
    """Why the rewrite refuses: an argument of a removed read certainly acts."""
    for call, node in _vanished(found, lambda n: _act(n) is not None):
        return (
            f"line {call.start_point[0] + 1} (`{short(call)}`) reads the flag, and its argument holds "
            f"{_act(node)} (`{short(node)}`): folding the read removes the call, so that would no longer "
            "happen. Move it to a statement of its own before the read, then run again"
        )
    return None


def dropped(found: Gone) -> list[str]:
    """``"<line>: <call>"`` for each call that no longer runs because the read
    it was an argument of is gone. A call inside another is part of it."""
    free = inert_calls.declared() | set(found.names)

    def named(node: Node) -> bool:
        if node.type not in _CALLS:
            return False
        return _name(node.child_by_field_name("function") or node.child_by_field_name("constructor")) not in free

    rows, covered = [], []
    for _call, node in _vanished(found, named):
        if any(start <= node.start_byte and node.end_byte <= end for start, end in covered):
            continue
        covered.append((node.start_byte, node.end_byte))
        rows.append(f"{node.start_point[0] + 1}: {short(node)}")
    return rows


def contexts(found: Gone) -> list[str]:
    """``"<line>: <argument>"`` for each argument, no call, that only its name
    says is no callback, of a removed read nothing took the value of."""
    return [
        f"{argument.start_point[0] + 1}: {short(argument)}" for _call, argument in assumed(found)
        if not any(n.type in _CALLS for n in _evaluated(argument))
    ]
