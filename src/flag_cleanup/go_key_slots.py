"""A Go accessor called with the flag's key in a slot its rules do not read.

A plain accessor is read with its key first or second (the clones of
``go.toml``'s ``BoolVariation`` and ``Boolean`` templates), and one named with
its key's index (``GetFlagEnabled[2]``) in that slot alone. A store-backed
reader often takes a context and the store before the key, so with the plain
name in ``accessors`` every read through it is left untouched, and the run's
only word about it was that the file still names the flag. This names the call
and the spelling that would read it. It only reports: the slot is the
customer's to state, since matching the key in any slot would fold every call
that passes the key string for another reason.
"""

from __future__ import annotations

from collections.abc import Iterable

from flag_cleanup import key_const, rule_synthesis
from flag_cleanup.syntax import _parse, _walk
from flag_cleanup.wrapper_go import _callee_name, _plain_string


def unread_slots(source: str, flag_key: str, accessors: Iterable[str]) -> list[tuple[int, str, int]]:
    """``(line, callee, index)`` for each call of a plain accessor in ``accessors``
    whose argument at ``index`` (2 or later) is ``flag_key``, as a plain string
    literal or a constant the file declares for it. Lines count from 1."""
    accessors = tuple(accessors)
    plain = {a for a in accessors if rule_synthesis.plain_name(a) == a}
    if not plain or flag_key not in source:
        return []
    root = _parse(source, "go")
    consts = {c.name for c in key_const.key_consts(root, source.encode("utf-8"), "go", flag_key)}
    found = []
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        name = _callee_name(node)
        arguments = node.child_by_field_name("arguments")
        if name not in plain or arguments is None:
            continue
        named = [c for c in arguments.named_children if c.type != "comment"]
        for index, argument in enumerate(named[2:], start=2):
            if _plain_string(argument) == flag_key or (argument.type == "identifier" and argument.text.decode() in consts):
                found.append((node.start_point[0] + 1, name, index))
                break
    return sorted(found)


def hints(paths: Iterable[str], flag_key: str, accessors: Iterable[str]) -> list[tuple[str, int, str, int]]:
    """:func:`unread_slots` for each ``.go`` file of ``paths``, as ``(path, line, callee, index)``."""
    accessors = tuple(accessors)
    found = []
    for path in paths:
        if not path.endswith(".go"):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        found.extend((path, line, callee, index) for line, callee, index in unread_slots(source, flag_key, accessors))
    return found
