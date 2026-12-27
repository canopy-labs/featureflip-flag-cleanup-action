"""Test overrides of a Riverpod family provider for a removed Dart flag.

``isEnabledProvider(Flag.x).overrideWithValue(false)`` in a test pins the flag.
A fold leaves it standing, so the test may fail or set a value nothing reads.
Report only: each such call is named in the pull request with what it sets.
"""

from __future__ import annotations

import os

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import dart_entry_accessors, dart_namespace, source_index

_LONGEST = 80


def findings(
    repo_dir: str, accessors: tuple[str, ...], flag_key: str, resolution: xk.Resolution
) -> tuple[tuple[str, int, str, str], ...]:
    """A ``(path, line, TEST_OVERRIDE, "call\\nvalue")`` row for each override,
    in a test file, of a configured accessor applied to an enum entry this run
    read or to the key itself."""
    declared = set(resolution.entries) | {
        ref.declaration
        for refs in resolution.readers.values()
        for ref in refs
        if ref.declaration is not None
    }
    entries = {f"{d.owner}.{d.name}" for d in declared if d.entry}
    wanted = entries | {f"'{flag_key}'", f'"{flag_key}"'}
    if not accessors:
        return ()
    ctx = dart_entry_accessors._context(repo_dir)
    rows = []
    for listed in source_index.files(repo_dir, {".dart"}):
        path = str(listed.path)
        if not dart_entry_accessors._is_test_file(ctx, path):
            continue
        try:
            data = listed.path.read_bytes()
        except OSError:
            continue
        if b".override" not in data or not any(a.encode() in data for a in accessors):
            continue
        for node in xk.walk(dart_namespace.parse(data)):
            for line, call, value in _overrides(node, accessors, wanted):
                rows.append((os.path.relpath(path, repo_dir), line, xk.TEST_OVERRIDE, f"{call}\n{value}"))
    return tuple(sorted(rows))


def _overrides(node: Node, accessors: tuple[str, ...], wanted: set[str]):
    """``accessor(argument).override…(value)`` among the children of ``node``,
    which the grammar lays out side by side."""
    parts = node.named_children
    for name, applied, method, given in zip(parts, parts[1:], parts[2:], parts[3:]):
        accessor = _text(name).lstrip(".")
        setter = _text(method).lstrip(".")
        if accessor not in accessors or not setter.startswith("override"):
            continue
        key, value = _argument(applied), _argument(given)
        if key is None or value is None:
            continue
        spelled = "".join(_text(key).split())
        # `prefix.Owner.name` is the entry too.
        if spelled not in wanted and ".".join(spelled.split(".")[-2:]) not in wanted:
            continue
        if setter == "overrideWith" and value.named_children:
            closure = value.named_children[0]
            body = closure.named_children[-1] if closure.type == "function_expression" else None
            if body is not None and _text(body).startswith("=>"):
                value = body
        shown = " ".join(_text(value).removeprefix("=>").split())
        if len(shown) > _LONGEST:
            shown = shown[: _LONGEST - 1] + "…"
        yield name.start_point[0] + 1, f"{accessor}({spelled})", shown


def _argument(selector: Node) -> Node | None:
    """The one argument of a call selector, or None."""
    found = [n for n in xk.walk(selector) if n.type == "arguments"][:1]
    if not found or len(found[0].named_children) != 1:
        return None
    return found[0].named_children[0]


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")
