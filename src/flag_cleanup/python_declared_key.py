"""What a Python accessor declared with the position of its key says about a call's keywords.

``has("other-flag", organization, actor=user)`` asks about ``other-flag``, but nothing in the call
says so: ``actor`` may be the parameter ``has`` reads its key from, and the key proof takes ``user``
for the removed key when any file of the checkout binds a name spelled that way to something that
may hold it. A position written out in the ``accessors`` input (``has[0]``, ``flag_is_active[1]``) is the
customer's word that the key is that argument. Where another flag's plain string fills it, a
keyword then counts only when this file shows that it is the key: the literal, or a name bound to
it here or imported here from where it is bound. That contradicts the declaration, so it refuses.

Without a written position nothing changes, and neither does a call with a splat, or with
anything but a plain string in the position.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from tree_sitter import Node

from flag_cleanup import python_locals

_SPLATS = frozenset({"list_splat", "dictionary_splat"})
_WORD = re.compile(r"[A-Za-z_]\w*")


class Declared:
    """One flag's answers. ``spellings`` are the key and its alias, ``holders`` the names some
    file binds directly to it, and ``bindings`` what one file binds: ``(target, source)`` pairs."""

    def __init__(
        self, spellings: Iterable[str], holders: Callable[[], set[str]],
        bindings: Callable[[str, str], Iterable[tuple[str, str]]], own: Callable[[str, str], set[str]],
    ) -> None:
        self._spellings = frozenset(spellings)
        self._holders = holders
        self._bindings = bindings
        self._own = own
        self._shown: dict[str, tuple[bytes, frozenset[str]]] = {}

    def about_another_flag(self, items: list[Node], positions: frozenset[int]) -> bool:
        """Whether a call's arguments hand another flag's key at every one of ``positions``."""
        positional = [c for c in items if c.type != "keyword_argument"]
        return not any(c.type in _SPLATS for c in items) and all(
            p < len(positional) and self._another(positional[p]) for p in positions
        )

    def _another(self, argument: Node) -> bool:
        if argument.type != "string" or not argument.text or argument.text[:1] not in (b'"', b"'"):
            return False
        held = [c for c in argument.named_children if c.type not in ("string_start", "string_end")]
        if any(c.type != "string_content" or c.named_children for c in held):
            return False  # an escape may spell the key
        return "".join(_text(c) for c in held) not in self._spellings

    def shown(self, path: str, node: Node) -> frozenset[str]:
        """The names the file of ``node`` shows to hold the key, each also with the ``.`` an
        attribute's has in front."""
        root = node
        while root.parent is not None:
            root = root.parent
        data = root.text or b""  # root-text-ok: only searched for names
        kept = self._shown.get(path)
        if kept is None or kept[0] != data:
            kept = self._shown[path] = (data, self._read(path, root, data.decode("utf-8", "replace")))
        return kept[1]

    def _read(self, path: str, root: Node, text: str) -> frozenset[str]:
        everywhere = {n.lstrip(".") for n in self._holders()}
        found = {n.lstrip(".") for n in self._own(path, text)}
        modules: set[str] = set()
        bound: list[tuple[set[str], set[str]]] = []  # (the names an assignment binds, those it spells)
        starred = False
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type in ("import_statement", "import_from_statement"):
                module = node.child_by_field_name("module_name")
                for one in node.named_children:
                    if module is not None and one.id == module.id:
                        continue
                    if one.type == "wildcard_import":
                        starred = True
                        continue
                    name = one.child_by_field_name("name") if one.type == "aliased_import" else one
                    local = one.child_by_field_name("alias") if one.type == "aliased_import" else one
                    modules.add(_text(local).split(".")[0])
                    if module is not None and _text(name) in everywhere:
                        found.add(_text(local))
            elif node.type in ("assignment", "named_expression"):
                left = node.child_by_field_name("left") or node.child_by_field_name("name")
                bound.append((set(_WORD.findall(_text(left))), set(_WORD.findall(_text(node.child_by_field_name("right") or node.child_by_field_name("value"))))))
            stack.extend(node.children)
        if starred:
            found |= everywhere & set(_WORD.findall(text))
        # `keys.KEY` and `Flags.KEY` of an imported module or class, or of what is made of one
        # here (`k = keys`, `s = Flags()`).
        while more := {name for names, spelled in bound if spelled & modules for name in names} - modules:
            modules |= more
        if modules and everywhere:
            read = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(modules)))})((?:\s*\.\s*\w+)+)")
            for match in read.finditer(text):
                found |= everywhere & set(_WORD.findall(match[1]))
        pairs = [(target.lstrip("."), source.lstrip(".")) for target, source in self._bindings(path, text)]
        while more := {target for target, source in pairs if source in found and target not in found}:
            found |= more
        return frozenset(found | {f".{n}" for n in found})


def keywords(
    items: list[Node], handed: list[Node], positions: frozenset[int], key: str, path: str,
    names: "python_locals.Lazy", declared: Declared | None,
) -> list[Node]:
    """Those of ``handed``, a call's keyword values that may be the key by their names, that
    count. The one place this is decided."""
    if not handed or declared is None or not declared.about_another_flag(items, positions):
        return handed
    from flag_cleanup.wrapper_python import _hands_key_py

    shown = declared.shown(path, items[0])
    return [value for value in handed if _hands_key_py(value, key, shown, names)]


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""
