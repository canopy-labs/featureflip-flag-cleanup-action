"""A PHP constant whose declaration the run deleted must be read nowhere.

Which reads fold is decided before the engine runs, by resolving each mention
to the class that declares the constant. A lookup that resolution does not know
(a constant reached through a trait was one) leaves ``Keys::NAME`` standing
with its declaration gone, and PHP stops with an undefined constant. This check
asks none of that: it compares each file's constants before and after, and
refuses the flag when the finished checkout still reads a deleted one.

``X::NAME`` counts when a class ``X`` may be, by its own name or as ``self``,
``static``, ``parent`` or ``$this``, was the declaring class or gets its
constants from it (traits, parents, interfaces, through any chain), and finds
no ``NAME`` of its own or on that way any more. Another class's constant of the
same name still has its declaration, so it is no survivor. ``X::NAME`` in a
string or in a Blade view counts the same way, ``$object::NAME`` always, and a
namespace constant's name wherever it may mean that constant. A comment does
not, nor a name built at run time.

A private constant is read only inside the class declaring it, a trait's inside
the trait and the classes using it, and inside every trait those classes use:
PHP copies a trait's methods into the class. A mention anywhere else never read
it, and a constant of that name the class's parent has is another one. An
anonymous class's constant is asked for in the traits it uses. A file such a
class includes runs in its scope: there, ``self::NAME`` or ``X::NAME`` outside
any class is a read of a private constant too.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import cross_file_php as xp
from flag_cleanup import own_file_php, source_index, syntax

#: ``::`` and a constant's name, with what PHP allows between them.
_MEMBER = "::" + xp._GAP + "*{name}(?![0-9A-Za-z_\x80-\U0010ffff])"

#: A trait's declaration, in lowercased text.
_TRAIT = xp._declaring("trait")

#: A file run in the scope of the method naming it.
_INCLUDES = re.compile(r"\b(?:include|require)(?:_once)?\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Constant:
    """One class constant, enum case or namespace constant."""

    #: The declaring class, None for a namespace constant.
    owner: str | None
    namespace: str
    name: str


@dataclass(frozen=True)
class _Declared:
    #: The owner's name as written, for the reason.
    written: str
    private: bool = False
    #: Declared in a trait, whose constant is its users' own.
    trait: bool = False
    #: The traits its class uses, whose methods run as the class's own; None
    #: for one that cannot be resolved.
    uses: tuple[str | None, ...] = ()
    #: Of an anonymous class, how it is known in the class index: by what it
    #: extends, implements and uses.
    links: tuple[tuple[str, str | None, str], ...] | None = None


def _private(cls: Node, name: str) -> bool:
    declaration = own_file_php.declares(cls, name)
    return declaration is not None and any(
        c.type == "visibility_modifier" and xp._text(c).lower() == "private" for c in declaration.children
    )


def _used(info: xp._ClassInfo) -> tuple[str | None, ...]:
    return tuple(parent for role, parent, _simple in info.links if role == "uses")


def _constants(source: str) -> dict[_Constant, _Declared]:
    """Every constant and enum case ``source`` declares."""
    root = syntax._parse(source, "php")
    sections = xp._sections(root)
    imports = xp._imports(root)
    found: dict[_Constant, _Declared] = {}
    for namespace, owner, node in xp._class_likes(root, sections):
        uses = _used(xp._class_info("", node, sections, imports))
        for name in xp._constant_names(node):
            found[_Constant(xp._join(namespace, [owner]), namespace, name)] = _Declared(
                owner,
                _private(node, name),
                node.type == "trait_declaration",
                uses,
            )
    # Only a trait's code reads an anonymous class's constant from outside it
    # by any name this check knows.
    alike: dict[tuple, int] = defaultdict(int)
    for node in xp._typed(root, {"anonymous_class"}, None):
        info = xp._class_info("", node, sections, imports)
        if not (uses := _used(info)):
            continue
        alike[info.links] += 1
        for name in info.constants:
            found[_Constant(f"@{info.links}{alike[info.links]}", "", name)] = _Declared(
                "class@anonymous", private=True, uses=uses, links=info.links
            )
    for node in xp._typed(root, {"const_declaration"}, None):
        section = xp._section_at(sections, node.start_byte)
        if section is None or node.parent is None or node.parent.type in xp._BODIES:
            continue
        for element in node.named_children:
            if element.type == "const_element" and element.named_children:
                found[_Constant(None, section.namespace, xp._text(element.named_children[0]))] = _Declared("")
    return found


class _Checkout:
    """The finished checkout's classes, and who gets constants from whom. One
    for a whole :func:`refusals`: the class index costs a look at every file."""

    def __init__(self, repo_dir: str):
        self.repo_dir = repo_dir

    @cached_property
    def index(self) -> xp._Index:
        return xp.php_index(self.repo_dir)

    @cached_property
    def _trait_files(self) -> dict[str, tuple[set[str], set[str]]]:
        """Every file declaring a trait, by its text: those traits' short names
        and every word in it, lowercased."""
        found = {}
        for file in source_index.files(self.repo_dir):
            path = file.resolved
            if not path.endswith(xp.PHP_EXTENSIONS) or xp.vendored(Path(path)):
                continue
            lowered = _read(path).lower()
            if "trait" in lowered and (declared := set(_TRAIT.findall(lowered))):
                found[path] = declared, set(xp._WORD.findall(lowered))
        return found

    def files_of(self, traits: tuple[str | None, ...]) -> set[str]:
        """The files that may declare one of ``traits`` or one they use, without
        the class index: it takes a parse of every file."""
        files = self._trait_files
        if None in traits:
            return set(files)
        found: set[str] = set()
        names, fresh = set(), {trait.rsplit("\\", 1)[-1] for trait in traits}
        while fresh:
            names |= fresh
            near = {path for path, (declared, _words) in files.items() if not declared.isdisjoint(fresh)} - found
            found |= near
            fresh = set().union(*(files[path][1] for path in near)) - names
        return found

    @cached_property
    def by_simple(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = defaultdict(list)
        for key in self.index.by_fqn:
            found[key.rsplit("\\", 1)[-1]].append(key)
        return found

    @cached_property
    def _named_by(self) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
        """Who names a class: as any parent, as a trait, and by its simple name
        alone where the parent cannot be resolved here."""
        parents, traits, unknown = defaultdict(set), defaultdict(set), defaultdict(set)
        anonymous = ((f"@@{at}", (info,)) for at, info in enumerate(self.index.anonymous))
        for key, infos in (*self.index.by_fqn.items(), *anonymous):
            for info in infos:
                for role, parent, simple in info.links:
                    if parent is not None:
                        parents[parent].add(key)
                        if role == "uses":
                            traits[parent].add(key)
                    if parent is None or parent not in self.index.by_fqn or parent in self.index.aliases:
                        unknown[simple].add(key)
        return parents, traits, unknown

    def infos(self, key: str) -> list[xp._ClassInfo]:
        if key.startswith("@@"):
            return [self.index.anonymous[int(key[2:])]]
        return list(self.index.by_fqn.get(key, ()))

    def heirs(self, owner: str) -> set[str]:
        """``owner`` and every class that is or may be one of its heirs."""
        parents, _traits, unknown = self._named_by
        return _closure({owner, *unknown.get(owner.rsplit("\\", 1)[-1], ())}, parents)

    def users(self, trait: str) -> set[str]:
        """``trait``, the classes using it, and the traits on the way."""
        return _closure({trait}, self._named_by[1])

    def used(self, classes: set[str]) -> set[str]:
        """The traits ``classes`` use, directly or through another trait."""
        found: set[str] = set()
        pending = list(classes)
        while pending:
            for info in self.infos(pending.pop()):
                fresh = {parent for role, parent, _ in info.links if role == "uses" and parent is not None} - found
                found |= fresh
                pending += fresh
        return found


def _closure(start: set[str], edges: dict[str, set[str]]) -> set[str]:
    found, pending = set(start), list(start)
    while pending:
        fresh = edges.get(pending.pop(), set()) - found
        found |= fresh
        pending += fresh
    return found


class _Fate:
    """What became of one deleted class constant, class by class."""

    def __init__(self, checkout: _Checkout, constant: _Constant, declared: _Declared):
        self.checkout = checkout
        self.owner = constant.owner
        self.name = constant.name
        self.private = declared.private
        self.trait = declared.trait
        self.links = declared.links

    @cached_property
    def classes(self) -> own_file_php._Classes:
        return own_file_php._Classes(None, None, self.name, self.checkout.index)

    @cached_property
    def lost_by(self) -> set[str]:
        """The classes that got the constant from the deleted declaration and
        find none now."""
        return {
            key
            for key in (self.holding if self.links is not None else self.checkout.heirs(self.owner))
            if key in self.classes.index.aliases or not self._holds(key, self._sources(key))
        }

    def _sources(self, key: str) -> list[xp._ClassInfo]:
        """What ``key`` may get a constant of the name from. For a class that
        had the private one as its own, not its parents: a parent's is another
        constant, or a private one the class cannot read."""
        infos = self.checkout.infos(key)
        return self.own_sources(infos) if key in self.holding else infos

    def own_sources(self, infos: list[xp._ClassInfo]) -> list[xp._ClassInfo]:
        if not self.private:
            return infos
        return [replace(i, links=tuple(link for link in i.links if link[0] == "uses")) for i in infos]

    @cached_property
    def holding(self) -> set[str]:
        """The classes that have the constant as their own, if private."""
        if self.links is not None:
            anonymous = enumerate(self.checkout.index.anonymous)
            return {f"@@{at}" for at, i in anonymous if i.links == self.links and self.name not in i.constants}
        return self.checkout.users(self.owner) if self.trait else {self.owner}

    @cached_property
    def scopes(self) -> set[str]:
        """The classes and traits in whose bodies it can be read, if private."""
        return self.holding | self.checkout.used(self.holding)

    @cached_property
    def words(self) -> frozenset[str]:
        """The last segment of every class a read may be written through or in:
        the declaring class and its heirs, what those inherit from (``static`` in
        a parent, ``self`` or ``parent`` in a trait), and every alias."""
        near = set(self.holding if self.links is not None else self.checkout.heirs(self.owner))
        pending = list(near)
        while pending:
            for info in self.checkout.infos(pending.pop()):
                fresh = {parent for parent in info.parents if parent is not None} - near
                near |= fresh
                pending += fresh
        return frozenset(key.rsplit("\\", 1)[-1] for key in near | self.classes.index.aliases)

    def _holds(self, key: str, infos: list[xp._ClassInfo]) -> bool:
        return bool(self.classes._held(key, infos) - {None})

    def lost(self, key: str | None) -> bool:
        # Which class an alias stands for is a run-time fact.
        return key is not None and (key in self.classes.index.aliases or key in self.lost_by)

    def named(self, written: str) -> bool:
        """A class named in text: whole when qualified, else by its last segment."""
        spelled = re.sub(r"\\+", r"\\", written).strip("\\").lower()
        if "\\" in spelled or spelled in self.classes.index.aliases:
            return self.lost(spelled)
        if self.links is not None:
            return False
        simple = self.owner.rsplit("\\", 1)[-1] == spelled and self.lost(self.owner)
        return simple or any(self.lost(key) for key in self.checkout.by_simple.get(spelled, ()))


class _File:
    """One file of the finished checkout, asked about one deleted constant."""

    def __init__(self, reader: xp._Reader, fate: _Fate, near: bool = True):
        self.reader = reader
        self.fate = fate
        #: Whether a class here may read it; else only an included file's code.
        self.near = near

    def _here(self, node: Node) -> tuple[str | None, list[xp._ClassInfo], str]:
        """The class ``node`` is written in: its key (None for an anonymous
        one), what is known of it, and its kind."""
        cls = xp._lexical_class(node)
        if cls is None:
            return None, [], ""
        sections, imports = self.reader.sections, self.reader.imports
        if cls.type == "anonymous_class":
            return None, [xp._class_info("", cls, sections, imports)], cls.type
        section = xp._section_at(sections, cls.start_byte)
        name = cls.child_by_field_name("name")
        if section is None or name is None:
            return None, [], ""
        key = xp._join(section.namespace, [xp._text(name)])
        return key, self.fate.checkout.infos(key), cls.type

    def relative(self, node: Node, keyword: str) -> bool:
        """``self``, ``static`` or ``parent`` where ``node`` stands."""
        fate, checkout = self.fate, self.fate.checkout
        key, infos, kind = self._here(node)
        if key is None:
            if keyword == "parent":
                return self._parent_lost(infos)
            return any(
                fate.classes.inherits(info, fate.owner) and not fate._holds("", fate.own_sources([info]))
                for info in infos
            )
        start = {key}
        if kind == "trait_declaration":
            users = {k for k in checkout.users(key) if any(i.kind != "trait_declaration" for i in checkout.infos(k))}
            start = users or start
        if keyword == "parent":
            return any(self._parent_lost(checkout.infos(k)) for k in start)
        if keyword == "static" and not fate.private:
            start = set().union(*(checkout.heirs(k) for k in start))
        return any(fate.lost(k) for k in start)

    def _parent_lost(self, infos: list[xp._ClassInfo]) -> bool:
        return any(
            self.fate.lost(parent) for info in infos for role, parent, _simple in info.links if role == "extends"
        )

    def _visible(self, node: Node) -> bool:
        """Whether code at ``node`` may read the constant."""
        if not self.near:
            return False
        if not self.fate.private:
            return True
        key, infos, _kind = self._here(node)
        if key is not None:
            return key in self.fate.scopes
        return any(
            role == "uses" and parent in self.fate.holding for info in infos for role, parent, _simple in info.links
        )

    def _included(self, node: Node, written: str, named: Callable[[], bool]) -> bool:
        """Whether ``written::NAME`` outside any class is ``self::NAME`` or
        names the private constant's class: only code run in a class's scope
        can say that, such as an included file."""
        if xp._lexical_class(node) is not None:
            return False
        return written in ("self", "static", "$this") or (self.fate.private and written != "parent" and named())

    def reads(self, member: Node) -> bool:
        """Whether the constant access ending in ``member`` is a survivor."""
        scope = member.parent.named_children[0]
        written = xp._text(scope).lower()
        if self._included(
            member, written, lambda: scope.type in xp._CLASS_NAMES and self.fate.lost(self.reader.resolve(scope))
        ):
            return True
        if not self._visible(member):
            return False
        if scope.type == "relative_scope":
            return self.relative(scope, written)
        if written == "$this":
            return self.relative(scope, "static")
        if scope.type in xp._CLASS_NAMES:
            return self.fate.lost(self.reader.resolve(scope))
        # An object's class. A private constant is found only when that class
        # is the one the code stands in.
        return not self.fate.private or self.relative(scope, "self")

    def text(self, node: Node, written: str) -> bool:
        """Whether ``written::NAME`` in the text ``node`` is a survivor."""
        keyword = written.lower()
        if node.type != "text" and self._included(node, keyword, lambda: self.fate.named(written)):
            return True
        if not self._visible(node):
            return False
        return self.relative(node, keyword) if keyword in ("self", "static", "parent") else self.fate.named(written)

    def lines(self) -> Iterator[int]:
        for node in self.reader.names.get(self.fate.name, ()):
            if xp._position(node) == "member" and self.reads(node):
                yield node.start_point[0] + 1
        token = re.compile(rf"([\w\\]+)\s*::\s*{re.escape(self.fate.name)}(?!\w)")
        for node in self.reader.texts:
            if node.type == "comment":
                continue
            text = xp._text(node)
            for hit in token.finditer(text):
                if self.text(node, hit[1]):
                    yield node.start_point[0] + text.count("\n", 0, hit.start()) + 1


def _read(path: str) -> str:
    """A file's text, whatever its encoding: only its code is asked about.
    Empty for one this run deleted."""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class _Deleted:
    """One deleted constant and the search for what still reads it."""

    def __init__(self, checkout: _Checkout, path: str, constant: _Constant, declared: _Declared):
        self.checkout = checkout
        self.path = path
        self.constant = constant
        self.declared = declared
        self.fate = None if constant.owner is None else _Fate(checkout, constant, declared)
        self.spelled = (
            xk.mention_pattern({constant.name})
            if self.fate is None
            else re.compile(_MEMBER.format(name=re.escape(constant.name)), re.DOTALL)
        )
        scope = r"\$this|\b(?i:self|static)"
        owner = re.escape((constant.owner or "").rsplit("\\", 1)[-1])
        self.in_scope = re.compile(rf"(?:{scope}|(?i:{owner})){xp._GAP}*{self.spelled.pattern}", re.DOTALL)
        #: The same after anything but a class's name.
        self.through_object = re.compile(
            rf"(?:\$\w+|(?:->|::)\s*\w+|[^\w\s]|{scope}){xp._GAP}*{self.spelled.pattern}", re.DOTALL
        )

    @property
    def label(self) -> str:
        return f"{self.declared.written}::{self.constant.name}" if self.fate else self.constant.name

    @cached_property
    def files(self) -> set[str] | None:
        """The only files that can read it, or None when any may."""
        if not self.declared.private or self.declared.trait:
            return None
        files = {str(Path(self.path).resolve())}
        if self.declared.uses:
            files |= self.checkout.files_of(self.declared.uses)
        return files

    @cached_property
    def included(self) -> bool:
        """Whether one of ``files`` includes another, which may then read it."""
        return any(_INCLUDES.search(_read(path)) for path in self.files or ())

    def near(self, path: str) -> bool:
        return self.files is None or path in self.files

    def spelled_in(self, source: str, path: str) -> bool:
        """Whether ``source`` can hold a survivor, asked of its text before it
        is parsed: many files read some other class's constant of the name."""
        if self.constant.name not in source or self.spelled.search(source) is None:
            return False
        if not self.near(path):
            return self.in_scope.search(source) is not None
        if self.fate is None or self.through_object.search(source) is not None:
            return True
        return not self.fate.words.isdisjoint(xp._WORD.findall(source.lower()))

    def line(self, reader: xp._Reader) -> int | None:
        if self.fate is not None:
            return min(_File(reader, self.fate, self.near(reader.path)).lines(), default=None)
        reader._index = self.checkout.index
        decl = xk.KeyDeclaration(self.path, self.constant.name, None, self.constant.namespace)
        return min(
            (
                node.start_point[0] + 1
                for node in reader.names.get(self.constant.name, ())
                if xp._judge(reader, node, decl, frozenset()) is not None
            ),
            default=None,
        )


def refusals(changed, repo_dir: str, deleted: Callable[[object], bool]) -> dict[str, str]:
    """``{declaring file: reason}`` for each deleted constant the checkout
    still reads. ``changed`` are the run's summaries, ``deleted(s)`` says a
    summary's file was deleted whole."""
    checkout = _Checkout(repo_dir)
    gone: list[_Deleted] = []
    for summary in changed:
        if not summary.path.endswith(xp.PHP_EXTENSIONS):
            continue
        before = _constants(summary.original_content)
        after = {} if not before or deleted(summary) else _constants(summary.content)
        for constant, declared in before.items():
            if constant not in after:
                gone.append(_Deleted(checkout, summary.path, constant, declared))
    if not gone:
        return {}
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    found: dict[str, str] = {}
    paths = (
        [f.resolved for f in source_index.files(repo_dir) if f.resolved.endswith(xp.PHP_EXTENSIONS)]
        if any(each.files is None or each.included for each in gone)
        else sorted(set().union(*(each.files for each in gone)))
    )
    for path in paths:
        asked = [d for d in gone if (d.near(path) or d.included) and d.path not in found]
        if not asked or xp.vendored(Path(path)):
            continue
        source = _read(path)
        asked = [d for d in asked if d.spelled_in(source, path)]
        if not asked:
            continue
        reader = xp._Reader(syntax._parse(source, "php"), path, repo_dir)
        for each in asked:
            if each.path in found or (line := each.line(reader)) is None:
                continue
            text = source.splitlines()[line - 1].strip()
            found[each.path] = (
                f"the run would delete the constant `{each.label}`, which "
                f"{os.path.relpath(path, root)}:{line} `{text}` still reads"
            )
    return found

