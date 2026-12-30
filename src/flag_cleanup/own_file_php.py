"""PHP: which class's constant ``X::NAME`` reads, in a file declaring ``NAME``.

``php_const.toml`` folds ``X::NAME`` below the class declaring ``NAME`` and
``self::``/``static::``/``parent::`` anywhere in the file, whatever ``X`` is.
Most such reads do mean that constant, so the question for them is the other
way round than elsewhere in :mod:`flag_cleanup.own_file_keys`: the read is
withheld only when it is PROVEN to read another class's constant. A read the
shipped rules do not reach (outside the declaring class, through its name) is
folded by a clone, and needs the positive proof.

``X`` is resolved to classes, and each class to the declaration PHP finds:

* a name, through the ``use`` clauses and the namespace it stands in;
* ``self``, the class the code is written in (through closures), or in a trait
  every class using it;
* ``static`` and ``$this``, that class and every class inheriting from it, by
  resolved name and through any chain;
* ``parent``, what that class extends;
* a class holds its own constant, else its traits', else its parent's and
  interfaces'.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_php as xp
from flag_cleanup.tree_walk import preorder

_OWN, _OTHER, _UNSURE = "own", "other", "unsure"


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def declares(node: Node, name: str) -> Node | None:
    """The ``const_declaration`` directly in the class-like ``node`` that gives
    it a constant ``name``, or None."""
    body = node.child_by_field_name("body") or next(
        (c for c in node.named_children if c.type in ("declaration_list", "enum_declaration_list")), None
    )
    for child in body.named_children if body is not None else ():
        if child.type != "const_declaration":
            continue
        for element in child.named_children:
            if element.type == "const_element" and _text(next(iter(element.named_children), None)) == name:
                return child
    return None


class _Classes:
    """The classes of one file, over the checkout's class index."""

    def __init__(self, root: Node | None, path: str | None, name: str, index: xp._Index | None = None):
        """Without a ``root``, the classes of ``index`` alone."""
        self.name = name
        self.path = path
        self.sections = [] if root is None else xp._sections(root)
        self.imports = [] if root is None else xp._imports(root)
        self.local: dict[str, list[xp._ClassInfo]] = {}
        self.key_of: dict[int, str] = {}
        self.declaring: list[tuple[str, Node, Node]] = []
        for node in preorder(root) if root is not None else ():
            if node.type == "anonymous_class":
                key = f"@{node.start_byte}"
            elif node.type in xp._CLASS_LIKES and node.child_by_field_name("name") is not None:
                section = xp._section_at(self.sections, node.start_byte)
                if section is None:
                    continue
                key = xp._join(section.namespace, [_text(node.child_by_field_name("name"))])
            else:
                continue
            self.key_of[node.id] = key
            self.local.setdefault(key, []).append(xp._class_info(key, node, self.sections, self.imports))
            declaration = declares(node, name)
            if declaration is not None:
                self.declaring.append((key, node, declaration))
        self._index: xp._Index | None = index

    @property
    def index(self) -> xp._Index:
        if self._index is None:
            self._index = (
                xp._Index({}, True) if self.path is None else xp.php_index(str(Path(self.path).parent))
            )
        return self._index

    def infos(self, key: str) -> list[xp._ClassInfo]:
        return [*self.local.get(key, ()), *self.index.by_fqn.get(key, ())]

    def everyone(self) -> dict[str, list[xp._ClassInfo]]:
        """Every class of the checkout, the anonymous ones under keys no name has."""
        found = {key: self.infos(key) for key in {*self.local, *self.index.by_fqn}}
        found.update({f"@@{at}": [info] for at, info in enumerate(self.index.anonymous)})
        return found

    # --- what a class's ``NAME`` is ---

    def holders(self, key: str | None) -> set[str | None]:
        """The classes whose declaration ``key::NAME`` may find; None among
        them for one that cannot be told."""
        return self._found(key, frozenset()) or {None}

    def _held(self, key: str, infos: list[xp._ClassInfo]) -> set[str | None]:
        return self._found_in(key, infos, frozenset()) or {None}

    def _found(self, key: str | None, seen: frozenset[str]) -> set[str | None]:
        """:meth:`holders`, but empty for a class that surely has no ``NAME``:
        an unrelated trait beside the one that declares it leaves no doubt."""
        if key in seen:
            return set()
        if key is None or key in self.index.aliases:
            return {None}
        return self._found_in(key, self.infos(key), seen)

    def _found_in(self, key: str, infos: list[xp._ClassInfo], seen: frozenset[str]) -> set[str | None]:
        if not infos:
            return {None}
        found: set[str | None] = set()
        for info in infos:
            if self.name in info.constants:
                found.add(key)
                continue
            for roles in (("uses",), ("extends", "implements")):
                inherited: set[str | None] = set()
                for role, parent, _simple in info.links:
                    if role in roles:
                        inherited |= self._found(parent, seen | {key})
                certain = inherited - {None}
                if certain:
                    found |= inherited
                    break
                found |= inherited
        return found

    def outside(self, key: str | None) -> bool:
        """A class no file of the checkout declares: a library's, which cannot
        inherit from one here."""
        return key is not None and not self.infos(key) and not self.index.incomplete and key not in self.index.aliases

    def inherits(self, info: xp._ClassInfo, owner: str) -> bool:
        """Whether ``info`` inherits from ``owner``: by resolved name through
        any chain, or through a parent nothing here declares, or that cannot be
        resolved, that has ``owner``'s simple name."""
        simple = owner.rsplit("\\", 1)[-1]
        pending = list(info.links)
        seen: set[str] = set()
        while pending:
            _role, parent, written = pending.pop()
            if parent == owner:
                return True
            infos = [] if parent is None else self.infos(parent)
            if (not infos or parent in self.index.aliases) and written == simple:
                return True
            if parent is None or parent in seen:
                continue
            seen.add(parent)
            pending.extend(link for each in infos for link in each.links)
        return False

    def heirs(self, owner: str) -> list[set[str | None]]:
        """What ``NAME`` is in each class inheriting from ``owner`` that may
        not find ``owner``'s. Only a class declaring ``NAME`` can change it."""
        everyone = self.everyone()
        if not any(
            self.name in info.constants for key, infos in everyone.items() if key != owner for info in infos
        ):
            return []
        return [
            self._held(key, infos)
            for key, infos in everyone.items()
            if key != owner and any(self.inherits(info, owner) for info in infos)
        ]

    def users(self, trait: str) -> list[tuple[str, list[xp._ClassInfo]]]:
        """The classes using ``trait``, directly or through another trait."""
        everyone = self.everyone()
        found: dict[str, list[xp._ClassInfo]] = {}
        pending, seen = [trait], {trait}
        while pending:
            wanted = pending.pop()
            for key, infos in everyone.items():
                if key in seen or not any(
                    role == "uses" and parent == wanted for info in infos for role, parent, _ in info.links
                ):
                    continue
                seen.add(key)
                if all(info.kind == "trait_declaration" for info in infos):
                    pending.append(key)
                else:
                    found[key] = infos
        return list(found.items())

    # --- what ``X`` may be ---

    def candidates(self, scope: Node, holder: str, final: bool) -> list[set[str | None]] | None:
        """What ``X::NAME`` finds for each class ``X`` may be, or None when
        ``X`` is some object's class."""
        form = _text(scope).lower()
        if scope.type in xp._CLASS_NAMES and form not in ("self", "static", "parent"):
            key = xp._resolve_class(self.sections, self.imports, scope)
            if key == holder:
                return [{holder}]
            return [{key} if self.outside(key) else self.holders(key)]
        if form == "$this":
            form = "static"
        if form not in ("self", "static", "parent"):
            return None
        cls = xp._lexical_class(scope)
        here = None if cls is None else self.key_of.get(cls.id)
        if here is None:
            return None
        if cls.type != "trait_declaration":
            if form == "parent":
                # The class's own constant is never what its parent's is.
                return [{"@parent"}] if here == holder else self._parents(self.local[here])
            found = [{holder} if here == holder else self.holders(here)]
            sealed = final or cls.type in ("anonymous_class", "enum_declaration") or any(
                c.type == "final_modifier" for c in cls.children
            )
            return found if form == "self" or sealed else [*found, *self.heirs(here)]
        users = self.users(here)
        if form == "parent":
            return [each for _key, infos in users for each in self._parents(infos)] or None
        found = [self._held(key, infos) for key, infos in users]
        if form == "static" and not final:
            found += [each for key, _infos in users for each in self.heirs(key)]
        return found or [self.holders(here)]

    def _parents(self, infos: list[xp._ClassInfo]) -> list[set[str | None]]:
        parents = {parent for info in infos for role, parent, _ in info.links if role == "extends"}
        return [{parent} if self.outside(parent) else self.holders(parent) for parent in parents] or [{None}]


def verdict(member: Node, scope: Node, path: str | None) -> tuple[str, bool]:
    """``(own | other | unsure, whether a clone of the reader rules may fold
    it)`` for the read ``scope::member``."""
    root = member
    while root.parent is not None:
        root = root.parent
    name = _text(member)
    classes = _Classes(root, path, name)
    if not classes.declaring:
        return _OTHER, False  # the file's constant is a namespace's, never a class's
    if len(classes.declaring) > 1:
        return _UNSURE, False
    holder, cls, declaration = classes.declaring[0]
    final = any(c.type == "final_modifier" for c in declaration.children)
    found = classes.candidates(scope, holder, final)
    if found is None:
        return _UNSURE, False
    if any(None not in each and holder not in each for each in found):
        return _OTHER, False
    if any(each != {holder} for each in found):
        return _UNSURE, False
    written = xp._segments(scope) if scope.type in xp._CLASS_NAMES else None
    plain = written is not None and _text(scope) == xp._spelled(*written)
    return _OWN, (
        plain
        and xp._top_level(cls)
        # Two declarations of one class: which one runs is a run-time fact.
        and len(classes.local[holder]) == 1
        and len(classes.index.by_fqn.get(holder, ())) <= 1
        and holder not in classes.index.aliases
    )


#: Functions and reflection methods that take a constant's name as text.
_BY_NAME = frozenset({
    "constant", "defined", "getconstant", "hasconstant", "getreflectionconstant",
})


def named_in_text(root: Node, name: str) -> bool:
    """Whether a string (or inline HTML) of the file spells the constant
    ``name`` for a lookup at run time: ``constant('Keys::NAME')``,
    ``'self::NAME'``, ``$reflection->getConstant('NAME')``."""
    member = re.compile(rf"::\s*{re.escape(name)}(?!\w)")
    for node in preorder(root):
        if node.type == "text":
            if member.search(_text(node)):
                return True
            continue
        spelled = xp._string_text(node)
        if spelled is None:
            continue
        text, whole = spelled
        if member.search(text) or (whole and text.endswith(f"\\{name}")):
            return True
        if whole and text == name and _looked_up(node):
            return True
    return False


def _looked_up(string: Node) -> bool:
    arguments = string.parent.parent if string.parent is not None and string.parent.type == "argument" else None
    call = arguments.parent if arguments is not None else None
    if call is None:
        return False
    callee = call.child_by_field_name("function") or call.child_by_field_name("name")
    return _text(callee).lstrip("\\").lower() in _BY_NAME
