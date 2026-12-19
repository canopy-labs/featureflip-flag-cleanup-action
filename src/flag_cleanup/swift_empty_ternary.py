"""Give the empty literal a ternary fold keeps the type the dead arm had.

``let m = enabled ? parse(config).filter { $0.on } : []`` folds, with the flag
off, to ``let m = false ? parse(config).filter { $0.on } : []``: the engine
cannot keep ``[]`` alone, because an empty collection literal has no type of its
own and ``let m = []`` does not compile. The dead arm says what the type was,
when it is a call to a function the repository declares once with an explicit
array return type. This pass writes that type down::

    let m: [Manifest] = []

and only when every part of that is proven here:

* the ternary is the whole value of a single-name ``let``/``var`` that has no
  annotation, its condition is a boolean literal this run wrote, and the arm
  that stays is exactly ``[]``;
* the dropped arm is a call of a function named ``f``, followed only by
  ``.filter`` and ``.sorted`` (the calls that keep an array's type), each with
  its closure or arguments inside the arm;
* ``f`` is the only declaration of that name in the checkout: no overload, no
  member, local, parameter or type of that name anywhere in a Swift file. It is
  a top-level function of the same file, generic in nothing (no type
  parameters, no ``where``), declared ``-> [T]`` on one line;
* every type name in ``[T]`` is declared nowhere in the checkout or exactly once
  at the top level, so no nested type can mean something else at the binding.

Anything else keeps the ternary standing, and the refusal that follows names it.
A library overload of ``f`` that the checkout does not declare is not visible
here (README).
"""

from __future__ import annotations

import re
from collections import Counter

from tree_sitter import Node

from flag_cleanup import source_index, swift_ternary, wrapper_swift
from flag_cleanup.kotlin_sentinel import Rewrite
from flag_cleanup.tree_walk import preorder

#: Calls that return the receiver array's own type.
_KEEPING = frozenset({"filter", "sorted"})
_TYPE_DECLARATIONS = frozenset(
    {"class_declaration", "protocol_declaration", "typealias_declaration", "type_parameter", "associatedtype_declaration"}
)


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _literal_ternaries(root: Node) -> list[Node]:
    out = []
    for node in preorder(root):
        if node.type != "ternary_expression":
            continue
        condition = node.child_by_field_name("condition")
        if condition is not None and condition.type == "boolean_literal":
            out.append(node)
    return out


def _squash(text: str) -> str:
    return "".join(text.split())


def _chain_root(arm: Node) -> str | None:
    """The function a ``f(...)`` call chain followed only by ``.filter`` and
    ``.sorted`` starts from, or None for any other expression."""
    node = arm
    while True:
        if node.type != "call_expression" or not node.named_children:
            return None
        head = node.named_children[0]
        if head.type == "simple_identifier":
            suffixes = [c for c in node.named_children[1:]]
            if len(suffixes) == 1 and suffixes[0].type == "call_suffix" and any(
                c.type == "value_arguments" for c in suffixes[0].named_children
            ):
                return _text(head)
            return None
        if head.type != "navigation_expression":
            return None
        target = head.child_by_field_name("target")
        suffix = head.child_by_field_name("suffix")
        name = suffix.child_by_field_name("suffix") if suffix is not None else None
        if target is None or name is None or _text(name) not in _KEEPING:
            return None
        node = target


def _chain_methods(arm: Node) -> set[str]:
    """The names of the ``.filter``/``.sorted`` calls in the chain (``_chain_root`` has vouched for it)."""
    names: set[str] = set()
    node = arm
    while node.type == "call_expression" and node.named_children and node.named_children[0].type == "navigation_expression":
        head = node.named_children[0]
        suffix = head.child_by_field_name("suffix")
        name = suffix.child_by_field_name("suffix") if suffix is not None else None
        if name is not None:
            names.add(_text(name))
        node = head.child_by_field_name("target")
        if node is None:
            break
    return names


class _Checkout:
    """Every Swift declaration of a name, and of the types a return type names."""

    def __init__(self, repo_dir: str) -> None:
        self.trees: dict[str, Node] = {}
        for item in source_index.files(repo_dir, (".swift",), with_ignored=True):
            try:
                text = item.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            self.trees[item.resolved] = wrapper_swift.parse(text)

    def function_declarations(self, name: str) -> list[tuple[str, Node]] | None:
        """Every place ``name`` is declared or bound, or None when it is also a type."""
        found: list[tuple[str, Node]] = []
        for path, tree in self.trees.items():
            for node in preorder(tree):
                if node.type == "type_identifier" and _text(node) == name:
                    return None
                if node.type == "simple_identifier" and _text(node) == name and swift_ternary._is_binding(node):
                    found.append((path, node))
        return found

    def declares_method(self, name: str) -> bool:
        """Whether any Swift file declares a function (a member, an extension's or a protocol's
        included) called ``name``: it may overload the library method of that name."""
        for tree in self.trees.values():
            for node in preorder(tree):
                if node.type in ("function_declaration", "protocol_function_declaration"):
                    declared = node.child_by_field_name("name")
                    if declared is not None and _text(declared) == name:
                        return True
        return False

    def type_is_unshadowed(self, name: str) -> bool:
        """``name`` is declared nowhere here, or once at the top level."""
        count = 0
        for tree in self.trees.values():
            for node in preorder(tree):
                if node.type != "type_identifier" or _text(node) != name:
                    continue
                parent = node.parent
                if parent is not None and parent.type in _TYPE_DECLARATIONS:
                    if parent.type == "type_parameter" or parent.parent is None or parent.parent.type != "source_file":
                        return False
                    count += 1
        return count <= 1


def _return_type(function: Node) -> str | None:
    """The one-line text of ``-> [T]`` when the function is plain and returns an
    array, else None."""
    if any(c.type in ("type_parameters", "type_constraints") for c in function.children):
        return None
    arrow = next((i for i, c in enumerate(function.children) if c.type == "->"), None)
    if arrow is None or arrow + 1 >= len(function.children):
        return None
    ty = function.children[arrow + 1]
    if ty.type != "array_type":
        return None
    text = _text(ty)
    if "\n" in text or ":" in text or "?" in text or "!" in text or "some" in text or "any" in text.split():
        return None
    return text


def _typed(root: Node, ternary: Node, checkout: _Checkout, path: str) -> str | None:
    """The array type to write for ``ternary`` (see the module doc), or None."""
    declaration = ternary.parent
    if declaration is None or declaration.type != "property_declaration":
        return None
    value = declaration.child_by_field_name("value")
    if value is None or value.id != ternary.id or len(declaration.children_by_field_name("name")) != 1:
        return None
    if any(c.type == "type_annotation" for c in declaration.children):
        return None
    pattern = declaration.child_by_field_name("name")
    if pattern is None or pattern.type != "pattern" or pattern.named_child_count != 1:
        return None
    # The arm the literal condition keeps must be the `[]`, and the other one
    # the call chain the run drops.
    live_field = "if_true" if _text(ternary.child_by_field_name("condition")) == "true" else "if_false"
    kept = ternary.child_by_field_name(live_field)
    dropped = ternary.child_by_field_name("if_false" if live_field == "if_true" else "if_true")
    if kept is None or dropped is None or kept.type != "array_literal" or _squash(_text(kept)) != "[]":
        return None
    name = _chain_root(dropped)
    if name is None:
        return None
    # A comment in the ternary would be lost with the dead arm.
    if any("comment" in n.type for n in preorder(ternary)):
        return None
    # A repository overload of a chained method may change the type the chain infers.
    if any(checkout.declares_method(m) for m in _chain_methods(dropped)):
        return None
    found = checkout.function_declarations(name)
    if not found or len(found) != 1:
        return None
    where, ident = found[0]
    function = ident.parent
    if where != path or function is None or function.type != "function_declaration":
        return None
    if function.parent is None or function.parent.type != "source_file":
        return None
    ty = _return_type(function)
    if ty is None:
        return None
    names = {_text(n) for n in preorder(function.children[[c.type for c in function.children].index("->") + 1]) if n.type == "type_identifier"}
    if not all(checkout.type_is_unshadowed(n) for n in names):
        return None
    return ty


def rewrite(summaries: list, repo_dir: str) -> tuple[list, dict[str, frozenset[tuple[str, str]]]]:
    """The summaries with each run-made ``let x = false ? f(...).filter {…} : []``
    given the declared type of ``f``, and, by path, the arms of each ternary so
    typed (squashed, as :func:`swift_ternary.unsafe_folds` reads them)."""
    changed = [s for s in summaries if str(s.path).endswith(".swift") and s.original_content != s.content]
    if not changed:
        return summaries, {}
    checkout: _Checkout | None = None
    approved: dict[str, set[tuple[str, str]]] = {}
    result = []
    for s in summaries:
        if s not in changed:
            result.append(s)
            continue
        after = wrapper_swift.parse(s.content)
        before = Counter(_text(n) for n in _literal_ternaries(wrapper_swift.parse(s.original_content)))
        edits: list[tuple[int, int, str]] = []
        arms: set[tuple[str, str]] = set()
        for node in _literal_ternaries(after):
            if before[_text(node)] > 0:
                before[_text(node)] -= 1
                continue
            if checkout is None:
                checkout = _Checkout(repo_dir)
            resolved = _resolve(s.path)
            ty = _typed(after, node, checkout, resolved)
            if ty is None:
                continue
            pattern = node.parent.child_by_field_name("name")
            edits.append((pattern.end_byte, pattern.end_byte, f": {ty}"))
            kept = node.child_by_field_name("if_true" if _text(node.child_by_field_name("condition")) == "true" else "if_false")
            edits.append((node.start_byte, node.end_byte, _text(kept)))
            arms.add(tuple(sorted((_squash(_text(node.child_by_field_name(f))) for f in ("if_true", "if_false")))))
        if not edits:
            result.append(s)
            continue
        data = s.content.encode("utf-8")
        for start, end, text in sorted(edits, reverse=True):
            data = data[:start] + text.encode("utf-8") + data[end:]
        content = data.decode("utf-8")
        from pathlib import Path

        Path(s.path).write_text(content, encoding="utf-8")
        result.append(Rewrite(s.path, s.original_content, content))
        approved[s.path] = arms
    return result, {p: frozenset(a) for p, a in approved.items()}


def _resolve(path: str) -> str:
    from pathlib import Path

    return str(Path(path).resolve())
