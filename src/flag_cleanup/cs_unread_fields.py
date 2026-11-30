"""Find the C# private fields a fold left unread.

A service reads its flags through an injected client::

    private readonly IFeatureManager _featureManager;
    public FeeService(IFeatureManager featureManager) { _featureManager = featureManager; }

When every read of the field was a flag read the run folded, the field, the
statement storing it and the constructor parameter stay with nothing reading
them (IDE0052, an error under ``EnforceCodeStyleInBuild``), and every caller
still builds a client to pass. This module only finds the field: it is
removed, with the parameter and every caller's argument, when
:func:`flag_cleanup.ctor_param_csharp.plan_field` proves every caller, and is
otherwise named in the pull request.

The differential of :mod:`flag_cleanup.primary_constructor` decides it: a field
is reported only if it was read BEFORE the run and is read nowhere AFTER it, a
read being any mention of its name in its class other than its declaration and
a plain store (``_f = …;``, ``this._f = …;``). Counting is by identifier and
errs towards "still read". A ``partial`` class is skipped, since its other
parts may read the field from files this pass does not see, unless it is partial
only for a .NET generator that reads no field
(:func:`flag_cleanup.ctor_param_csharp.generator_partial`: ``[GeneratedRegex]``,
``[LoggerMessage]``).
"""

from __future__ import annotations

from collections.abc import Iterator

from tree_sitter import Node

from flag_cleanup import ctor_param_csharp
from flag_cleanup.unused import _parse

_TYPES = frozenset({"class_declaration", "struct_declaration", "record_declaration"})


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _stored(identifier: Node) -> bool:
    """Whether ``identifier`` is the whole left side of a plain ``=`` statement,
    alone or as ``this.<name>``: a write, not a read."""
    left = identifier
    parent = left.parent
    if parent is not None and parent.type == "member_access_expression":
        receiver = parent.child_by_field_name("expression")
        if receiver is None or receiver.type not in ("this_expression", "this"):
            return False
        left, parent = parent, parent.parent
    if parent is None or parent.type != "assignment_expression" or parent.child_by_field_name("left") != left:
        return False
    operator = next((c for c in parent.children if not c.is_named), None)
    return operator is not None and _text(operator) == "=" and parent.parent is not None and (
        parent.parent.type == "expression_statement"
    )


def _fields(source: str) -> dict[tuple[str, str], int]:
    """``(class, field) -> reads`` for every private instance field declared
    alone in a non-partial class, struct or record of ``source``."""
    root = _parse(source.removeprefix("﻿"), "csharp")
    found: dict[tuple[str, str], int] = {}
    for declaration in _walk(root):
        if declaration.type not in _TYPES:
            continue
        if "partial" in _modifiers(declaration) and not ctor_param_csharp.generator_partial(declaration):
            continue
        name = declaration.child_by_field_name("name")
        body = declaration.child_by_field_name("body")
        if name is None or body is None:
            continue
        for member in body.named_children:
            if member.type != "field_declaration":
                continue
            if _modifiers(member) & {"public", "protected", "internal", "static", "const"}:
                continue
            variable = next((c for c in member.named_children if c.type == "variable_declaration"), None)
            declarators = [c for c in (variable.named_children if variable else []) if c.type == "variable_declarator"]
            if len(declarators) != 1:
                continue
            bound = declarators[0].child_by_field_name("name") or next(
                (c for c in declarators[0].named_children if c.type == "identifier"), None
            )
            if bound is None:
                continue
            field = _text(bound)
            reads = sum(
                1
                for n in _walk(declaration)
                if n.type == "identifier" and _text(n) == field and n != bound and not _stored(n)
            )
            key = (_text(name), field)
            # Two types of one name in a file: counted together, erring to "read".
            found[key] = found.get(key, 0) + reads + (1 if key in found else 0)
    return found


def unread_fields(before: str, after: str) -> list[str]:
    """Each private field read in ``before`` and not in ``after``, as
    ``Class._field``, in the order they appear in ``after``."""
    old = _fields(before)
    return [f"{cls}.{field}" for (cls, field), reads in _fields(after).items() if reads == 0 and old.get((cls, field), 0) > 0]
