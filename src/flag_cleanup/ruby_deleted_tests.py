"""What still uses the name of a Ruby test method the run deleted.

``alias_method :test_b, :test_a`` looks ``test_a`` up when the class is loaded, so one left
behind raises ``NameError`` and no test of the file runs; a call left behind raises when it runs.

:func:`settle` compares the file the run started from with the one it wrote, so it covers
every pass that deletes a test. A line that only gives the deleted test another name is the
same test again: it goes too, when nothing uses the new name. Any other use is reported, and
the flag is refused with its line named.

A use is counted only where Ruby's own lookup would find the deleted test: a call without a
receiver, on ``self`` or on the test's class, ``super``, and a symbol or string where it names
a method (``send``, ``private``, ``undef_method``, a list that is walked). The lookup goes
through superclasses and mixins, in every file of the checkout, and a nearer or a farther
method of the same name that is still there answers it. ``client.test_a`` on anything else is
another method.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property

from tree_sitter import Node

from flag_cleanup import mock_stubs, ruby_made_tests, unused
from flag_cleanup.read_once import ReadOnce
from flag_cleanup.unused import _parse, _walk

#: Calls whose symbol or string argument names a method of the receiver.
_NAMING = frozenset({
    "send", "public_send", "__send__", "method", "public_method", "instance_method", "public_instance_method",
    "alias_method", "undef_method", "remove_method", "define_method", "define_singleton_method", "private", "public", "protected", "module_function", "private_class_method", "new",
})
_MIXING = frozenset({"include", "prepend", "extend"})
_SCOPES = frozenset({"class", "module"})
#: Calls that run their block inside the class they are called on.
_REOPENING = frozenset({"class_eval", "class_exec", "module_eval", "module_exec"})
#: Methods Ruby calls with the class that includes the module or is built on the class.
_CLASS_HOOKS = frozenset({"included", "extended", "prepended", "inherited"})
#: What a list still is after these.
_SAME_LIST = frozenset({"freeze", "dup", "to_a", "sort", "uniq", "reverse", "shuffle", "compact"})
_WALKING = frozenset({
    "each", "map", "collect", "flat_map", "each_with_index", "each_with_object", "each_entry", "reverse_each",
    "each_slice", "cycle", "sum", "inject", "reduce", "all?", "any?", "none?",
})
#: What Minitest calls or answers itself: another name for a test that takes one of these over
#: does more than rename.
_INHERITED = frozenset({
    "setup", "teardown", "before_setup", "after_setup", "before_teardown", "after_teardown", "run", "name",
    "initialize", "to_s", "inspect", "passed?", "skipped?", "result_code", "location",
})

#: The names of the classes and modules a class is in and its own. An unnamed class has its
#: position for a name.
Scope = tuple[str, ...]


@dataclass(frozen=True)
class _Written:
    """A constant as the code spells it, and the classes around the place it is spelled in."""

    parts: Scope
    around: Scope
    absolute: bool = False


@dataclass(frozen=True)
class Settled:
    content: str
    #: Each other name of a deleted test that went with it, as the report spells it.
    aliases: tuple[str, ...] = ()
    #: Why the flag is refused, or ``None``.
    reason: str | None = None


class _File:
    """The classes and modules of one file, with the methods each defines and what each is
    built on. A class spelled from outside (``HomeTest.class_eval do``) is a :class:`_Written`."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.root = _parse(source, "ruby")
        #: Each scope the file opens, and whether it is a module.
        self.scopes: dict[Scope, bool] = {(): False}
        self.methods: list[tuple[Scope | _Written, str, int]] = []
        #: Each name given by ``alias``, ``alias_method`` or ``define_method``, and where.
        self.renamed: list[tuple[Scope | _Written, str, int]] = []
        #: ``(class, how, what)``, where ``how`` is ``superclass`` or a call of ``_MIXING``.
        self.parents: list[tuple[Scope | _Written, str, _Written]] = []
        for node in _walk(self.root):
            if not node.is_named:
                continue  # The keyword `class` has the same type as the class.
            if node.type in _SCOPES:
                own = _own_scope(node)
                self.scopes[own] = node.type == "module"
                self._built_on(own, node.child_by_field_name("superclass"))
            elif node.type == "method":
                self.methods.append((_owner(node), _text(node.child_by_field_name("name")), node.start_byte))
            elif node.type == "alias":
                self.renamed.append((_owner(node), _named(node.child_by_field_name("name")) or "", node.start_byte))
            elif node.type == "call":
                self._call(node)

    def _built_on(self, own: Scope, above: Node | None) -> None:
        for held in above.named_children if above is not None else ():
            for base in _arguments(held)[:1] if _makes_class(held) else [held]:
                if _constant(base):
                    self.parents.append((own, "superclass", _written(base)))

    def _call(self, node: Node) -> None:
        name, arguments = _text(node.child_by_field_name("method")), _arguments(node)
        if _makes_class(node):
            own = _made_scope(node)
            self.scopes[own] = _text(node.child_by_field_name("receiver")) == "Module"
            if _text(node.child_by_field_name("receiver")) == "Class" and arguments and _constant(arguments[0]):
                self.parents.append((own, "superclass", _written(arguments[0])))
            return
        if name in ("send", "public_send", "__send__") and arguments and _named(arguments[0]) in _MIXING:
            name, arguments = _named(arguments[0]), arguments[1:]
        receiver = node.child_by_field_name("receiver")
        owner = _written(receiver) if receiver is not None and _constant(receiver) else _owner(node)
        if name in _MIXING:
            self.parents += [(owner, name, _written(a)) for a in arguments if _constant(a)]
        elif (made := ruby_made_tests.name_of(node)) is not None:
            self.methods.append((owner, made, node.start_byte))
        elif name in ("alias_method", "define_method") and arguments:
            self.renamed.append((owner, _named(arguments[0]) or "", node.start_byte))
        elif name == "test" and receiver is None and node.child_by_field_name("block") is not None and arguments:
            # ActiveSupport defines the method this way.
            title = _named(arguments[0])
            if title is not None:
                self.methods.append((owner, "test_" + re.sub(r"\s+", "_", title), node.start_byte))

    def tests(self) -> dict[tuple[Scope | _Written, str], int]:
        """How often each class defines each of its tests."""
        found: dict[tuple[Scope | _Written, str], int] = {}
        for owner, name, _ in self.methods:
            if name.startswith("test_"):
                found[(owner, name)] = found.get((owner, name), 0) + 1
        return found


_CONSTANT = re.compile(r"[A-Z]\w*(?:::[A-Z]\w*)*")
_OPENS = re.compile(
    r"\b(?:class|module)\s+(?:::)?([A-Z][\w:]*)|\b([A-Z]\w*)\s*=\s*(?:Class|Module|Struct|Data)\b"
    r"|([A-Z][\w:]*)\s*\.\s*(?:\w+\(?\s*:)?(?:include|prepend|extend)\b"
)
_BUILDS = re.compile(
    r"\bclass\b[^\n<]*<(?!<)([^\n]*)|\bClass\.new\b([^\n]*)"
    r"|\b(?:include|prepend|extend)\b((?:[^\n]*,\s*\n)*[^\n]*)"
)


class _Source:
    """A file of the checkout: which classes it is about by its text, and parsed when needed."""

    def __init__(self, text: str) -> None:
        self.text = text
        #: The last names of the classes it opens, and of what those are built on. Read off the
        #: text, so there can be too many, and the parsed file decides.
        self.opens = {_last(next(filter(None, m.groups()))) for m in _OPENS.finditer(text)}
        self.builds = {_last(c) for m in _BUILDS.finditer(text) for c in _CONSTANT.findall(next(filter(None, m.groups()), ""))}

    @cached_property
    def file(self) -> _File:
        return _File(self.text)


def checkout(repo_dir: str) -> ReadOnce[_Source]:
    """The files :func:`settle` looks in, one for all the files of a run."""
    return ReadOnce(repo_dir, ".rb", _Source)


def settle(before: str, after: str, path: str, files: ReadOnce[_Source]) -> Settled | None:
    """``after`` without the other names of the tests that went from ``before``; ``None``
    when nothing uses the name of one."""
    if before == after or "test" not in before:
        return None
    old, new = _File(before), _File(after)
    left = new.tests()
    # A class that is gone from the file counts as moved, not deleted: no pass deletes a whole
    # class. One that did would have to report the uses of its tests here.
    lost = {
        (owner, name) for (owner, name), count in old.tests().items()
        if left.get((owner, name), 0) < count and (isinstance(owner, _Written) or owner in new.scopes)
    }
    if not lost:
        return None
    own = os.path.realpath(path)
    world, others = _related_files(new, own, lost, files)
    gone = {(scope, name) for owner, name in lost for scope in world.scopes_of(owner)}
    named = {name: name for _, name in gone}
    dropped: list[Node] = []
    rows: list[tuple[int, str]] = []
    while True:
        uses = [
            (node, name) for node, name in world.uses(own, gone)
            if not any(d.start_byte <= node.start_byte < d.end_byte for d in dropped)
        ]
        alias = next((
            (name, only) for node, name in uses
            if (only := _only_renames(node, name, after)) is not None and not world.answers(_owner(node), only[1])
        ), None)
        if alias is None:
            break
        name, (statement, other) = alias
        dropped.append(statement)
        world.drop(own, statement)
        scope = _owner(statement)
        gone.add((scope, other))
        named[other] = named[name]
        rows.append((statement.start_byte, f"{'::'.join(scope)}#{other}, another name for {named[name]}"))
    if uses:
        node, name = min(uses, key=lambda use: use[0].start_byte)
        return Settled(after, reason=_reason(f"line {_original_line(before, after, node)}", name, named[name]))
    # Code outside a class reaches only the test it names the class of.
    reached = {(scope, name) for scope, name in gone if scope}
    spelled = _spelled({name for _, name in reached})
    for other in others:
        file, text = files.texts()[other]
        for node, name in world.uses(other, reached) if spelled.search(text) else ():
            where = f"line {node.start_point[0] + 1} of {os.path.relpath(file, files.repo_dir)}"
            return Settled(after, reason=_reason(where, name, named[name]))
    if not dropped:
        return None
    content, data = after, after.encode("utf-8")
    for statement in sorted(dropped, key=lambda s: -s.start_byte):
        text = _text(statement)
        start, end = _with_comments(statement, data)
        content = unused._delete_method(content, unused.Candidate(text, start, end, mock_stubs.TEST, text))
    return Settled(content, tuple(text for _, text in sorted(rows)))


def _spelled(names: Iterable[str]) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(names)))})(?![\w?!])" if names else r"(?!)")


def _related_files(
    new: _File, own: str, lost: set[tuple[Scope | _Written, str]], files: ReadOnce[_Source]
) -> tuple[_World, list[str]]:
    """The classes that can lead to the deleted tests, and the other files, sorted, that open
    one of them or name one the tests are in."""
    sources = {key: files.made(key) for key in files.texts() if key != own}
    everything = [_Source(new.source), *sources.values()]
    # Every class a deleted test runs in, then everything those are built on.
    classes = {(owner.parts if isinstance(owner, _Written) else owner)[-1] for owner, _ in lost if owner}
    below = _closed(classes, lambda names: {n for s in everything if s.builds & names for n in s.opens})
    around = _closed(below, lambda names: {n for s in everything if s.opens & names for n in s.builds})
    names_one = _spelled(below)
    tests = _spelled({name for _, name in lost} | {name for _, name, _ in new.renamed if name})
    held = {
        key: source.file for key, source in sources.items()
        if source.opens & around or (tests.search(source.text) and names_one.search(source.text))
    }
    return _World({own: new, **held}), sorted(held)


def _closed(names: set[str], step: Callable[[set[str]], set[str]]) -> set[str]:
    found, pending = set(names), set(names)
    while pending:
        pending = step(pending) - found
        found |= pending
    return found


class _World:
    """The classes of some files, with Ruby's method lookup over them."""

    def __init__(self, files: dict[str, _File]) -> None:
        self.files = files
        self.known: dict[Scope, bool] = {}
        for file in files.values():
            for scope, module in file.scopes.items():
                self.known[scope] = self.known.get(scope, False) or module
        #: Where each class defines each method: the file and the position.
        self.defined: dict[tuple[Scope, str], list[tuple[str, int]]] = {}
        #: The same for each name given another way than with ``def``.
        self.renamed: dict[tuple[Scope, str], list[tuple[str, int]]] = {}
        self.parents: dict[Scope, list[tuple[str, _Written]]] = {}
        for key, file in files.items():
            for owner, name, at in file.methods:
                for scope in self.scopes_of(owner):
                    self.defined.setdefault((scope, name), []).append((key, at))
            for owner, name, at in file.renamed:
                for scope in self.scopes_of(owner):
                    self.renamed.setdefault((scope, name), []).append((key, at))
            for owner, how, what in file.parents:
                for scope in self.scopes_of(owner):
                    self.parents.setdefault(scope, []).append((how, what))
        self._orders: dict[Scope, list[tuple[Scope, bool]]] = {}
        self._below: dict[Scope, list[Scope]] | None = None

    def scopes_of(self, owner: Scope | _Written) -> list[Scope]:
        """The classes ``owner`` can be: the one Ruby's constant lookup finds, else each one
        whose name ends the way it is spelled."""
        if not isinstance(owner, _Written):
            return [owner]
        if owner.absolute:
            return [owner.parts] if owner.parts in self.known else []
        for depth in range(len(owner.around), -1, -1):
            if (*owner.around[:depth], *owner.parts) in self.known:
                return [(*owner.around[:depth], *owner.parts)]
        return [scope for scope in self.known if scope[-len(owner.parts) :] == owner.parts]

    def order(self, scope: Scope, seen: frozenset[Scope] = frozenset()) -> list[tuple[Scope, bool]]:
        """The classes and modules a method of ``scope`` is looked up in, in order, each with
        whether it is certain to be one of them."""
        if scope in self._orders:
            return self._orders[scope]
        if scope in seen:
            return []
        before: list[tuple[Scope, bool]] = []
        after: list[tuple[Scope, bool]] = []
        above: list[tuple[Scope, bool]] = []
        for how, what in self.parents.get(scope, ()):
            found = self.scopes_of(what)
            sure = len(found) == 1 and how != "extend"
            held = [(s, sure and c) for one in found for s, c in self.order(one, seen | {scope})]
            if how == "superclass":
                above += held
            elif how == "prepend":
                before = held + before
            else:
                after = held + after
        result: dict[Scope, bool] = {}
        for one, sure in (*before, (scope, True), *after, *above):
            result[one] = result.get(one, False) or sure
        if not seen:
            self._orders[scope] = list(result.items())
        return list(result.items())

    def below(self, scope: Scope) -> list[Scope]:
        """``scope`` and every class built on it or including it."""
        if self._below is None:
            self._below = {}
            for known in self.known:
                for above, _ in self.order(known):
                    self._below.setdefault(above, []).append(known)
        return self._below.get(scope, [scope]) if scope else [scope]

    def answers(self, scope: Scope | _Written, name: str) -> bool:
        """Whether ``scope`` or a class above it has a method ``name``, which another name for
        a test would take over."""
        return name in _INHERITED or any(
            (above, name) in self.defined or (above != one and (above, name) in self.renamed)
            for one in self.scopes_of(scope) for above, _ in self.order(one)
        )

    def drop(self, key: str, statement: Node) -> None:
        """Forget the names ``statement`` of the file ``key`` gives: it goes too."""
        self.renamed = {
            what: left for what, held in self.renamed.items()
            if (left := [(k, at) for k, at in held if k != key or not statement.start_byte <= at < statement.end_byte])
        }

    def _finds(
        self, start: Scope, name: str, gone: set[tuple[Scope, str]], *,
        past: Scope | None = None, until: tuple[str, int] | None = None,
    ) -> bool:
        """Whether looking ``name`` up on ``start`` found a deleted test and finds nothing now.
        ``past`` is the class whose method calls ``super``, ``until`` the place in the body of
        ``start`` that looks it up while the class is loaded."""
        order = [*self.order(start), ((), True)] if start else [((), True)]
        if past is not None:
            order = order[next((n + 1 for n, (s, _) in enumerate(order) if s == past), len(order)) :]
        hit = False
        for scope, sure in order:
            held = self.defined.get((scope, name), []) + self.renamed.get((scope, name), [])
            if until is not None and scope == start:
                held = [(key, at) for key, at in held if key == until[0] and at < until[1]]
            if held and sure:
                return False
            hit = hit or (scope, name) in gone
        return hit

    def uses(self, key: str, gone: set[tuple[Scope, str]]) -> Iterator[tuple[Node, str]]:
        """Each place of the file ``key`` that uses one of ``gone``."""
        names = {name for _, name in gone}
        for node in _walk(self.files[key].root):
            name = _super_of(node) if node.type == "super" else _named(node)
            if name not in names:
                continue
            if node.type == "super":
                if any(
                    self._finds(start, name, gone, past=scope)
                    for scope in self.scopes_of(_owner(node)) for start in self.below(scope)
                ):
                    yield node, name
                continue
            looked = _looked_up_on(node)
            if looked is None:
                continue
            owner, exact = looked
            for scope in self.scopes_of(owner):
                loading = not exact and _runs_while_loading(node) and not self.known.get(scope, False)
                starts = [scope] if exact or loading else self.below(scope)
                until = (key, node.start_byte) if loading else None
                if any(self._finds(start, name, gone, until=until) for start in starts):
                    yield node, name
                    break


def _with_comments(statement: Node, data: bytes) -> tuple[int, int]:
    """``statement`` with the comment on its line and those on the lines right above it. By
    text: a comment that comes first in a class is not in the class's body."""
    start = data.rfind(b"\n", 0, statement.start_byte) + 1
    while start and data[data.rfind(b"\n", 0, start - 1) + 1 : start].lstrip().startswith(b"#"):
        start = data.rfind(b"\n", 0, start - 1) + 1
    start += len(data[start:]) - len(data[start:].lstrip(b" \t"))
    end = data.find(b"\n", statement.end_byte)
    return start, len(data[: end if end >= 0 else len(data)].rstrip())


def _reason(where: str, name: str, test: str) -> str:
    called = f"`{name}`" if name == test else f"`{name}`, another name for `{test}`"
    return (
        f"{where} uses {called}, a test of the branch this removal deletes, and would fail "
        "once it is gone, so rewrite that line or delete the test first"
    )


def _original_line(before: str, after: str, node: Node) -> int:
    """``node``'s line in the file as the customer has it, by its text when only one line has it."""
    line = node.start_point[0]
    text = after.split("\n")[line]
    held = [n for n, other in enumerate(before.split("\n"), 1) if other == text]
    return held[0] if len(held) == 1 else line + 1


def _looked_up_on(node: Node) -> tuple[Scope | _Written, bool] | None:
    """The class ``node`` looks its name up in, and whether that is the very class rather than
    whichever one built on it the code runs for; ``None`` when ``node`` names no test."""
    parent = node.parent
    if parent is None:
        return None
    if parent.type in ("alias", "undef"):
        return _owner(node), False
    if node.type in ("identifier", "constant"):
        if parent.type == "call" and _is(parent.child_by_field_name("method"), node):
            return _of_receiver(parent, naming=False)
        if parent.type in ("method", "singleton_method") and _is(parent.child_by_field_name("name"), node):
            return None
        return None if _is_local(node) else (_owner(node), False)
    if parent.type in ("array", "symbol_array", "string_array"):
        return (_owner(node), False) if _walked(parent) else None
    if parent.type == "argument_list" and parent.parent.type == "call":
        if _text(parent.parent.child_by_field_name("method")) in _NAMING:
            return _of_receiver(parent.parent, naming=True)
    return None


def _of_receiver(call: Node, naming: bool) -> tuple[Scope | _Written, bool] | None:
    receiver = call.child_by_field_name("receiver")
    if receiver is None or receiver.type == "self" or (naming and _is_hooked_class(receiver)):
        return _owner(call), False
    while receiver.type == "call" and receiver.child_by_field_name("receiver") is not None:
        receiver = receiver.child_by_field_name("receiver")
    return (_written(receiver), True) if _constant(receiver) else None


def _is_hooked_class(node: Node) -> bool:
    """Whether ``node`` is the class Ruby hands a module's ``included`` or a class's ``inherited``."""
    function = _function(node)
    if node.type != "identifier" or function is None or _text(function.child_by_field_name("name")) not in _CLASS_HOOKS:
        return False
    given = function.child_by_field_name("parameters")
    return given is not None and any(c.type == "identifier" and c.text == node.text for c in given.named_children)


def _walked(node: Node, depth: int = 3) -> bool:
    """Whether the list ``node`` is gone through, or handed to a call that names methods; a
    list that is only compared or searched calls nothing."""
    holder = node.parent
    if holder is None or not depth:
        return False
    if holder.type == "splat_argument" and holder.parent is not None:
        holder = holder.parent
    if holder.type == "argument_list":
        return _text(holder.parent.child_by_field_name("method")) in _NAMING
    if holder.type == "in":
        return True
    if holder.type == "call" and _is(holder.child_by_field_name("receiver"), node):
        method = _text(holder.child_by_field_name("method"))
        return method in _WALKING or (method in _SAME_LIST and _walked(holder, depth))
    if holder.type == "assignment" and _is(holder.child_by_field_name("right"), node):
        name, root = holder.child_by_field_name("left"), holder
        while root.parent is not None:
            root = root.parent
        return any(
            other.type == name.type and other.text == name.text and other.id != name.id and _walked(other, depth - 1)
            for other in _walk(root)
        )
    return False


def _runs_while_loading(node: Node) -> bool:
    """Whether ``node`` runs as part of a class's body, not in a method or a block of it."""
    holder = node.parent
    while holder is not None and holder.type not in _SCOPES:
        if holder.type in ("method", "singleton_method"):
            return False
        if holder.type in ("block", "do_block"):
            return _opens_class(holder)
        holder = holder.parent
    return True


def _only_renames(node: Node, name: str, source: str) -> tuple[Node, str] | None:
    """The statement ``node`` is in and the other name it gives ``name``, when it does nothing
    else and has its line to itself."""
    statement = node.parent
    if statement is None:
        return None
    if statement.type == "alias":
        old, other = statement.child_by_field_name("alias"), statement.child_by_field_name("name")
    elif statement.type == "argument_list" and statement.parent.type == "call":
        statement = statement.parent
        arguments = _arguments(statement)
        if len(arguments) == 1 and _text(statement.child_by_field_name("method")) == "instance_method":
            node, outer = statement, statement.parent
            if outer is None or outer.type != "argument_list":
                return None
            statement, wanted = outer.parent, "define_method"
            arguments = _arguments(statement)
        else:
            wanted = "alias_method"
        if len(arguments) != 2 or _text(statement.child_by_field_name("method")) != wanted:
            return None
        if any(statement.child_by_field_name(f) is not None for f in ("receiver", "block")):
            return None
        other, old = arguments
    else:
        return None
    second = _named(other) if other is not None else None
    if second is None or second == name or not _is(old, node):
        return None
    if statement.parent is None or statement.parent.type != "body_statement" or statement.parent.parent.type not in _SCOPES:
        return None
    data = source.encode("utf-8")
    lead = data[data.rfind(b"\n", 0, statement.start_byte) + 1 : statement.start_byte]
    end = data.find(b"\n", statement.end_byte)
    rest = data[statement.end_byte : end if end >= 0 else len(data)].strip()
    return (statement, second) if not lead.strip() and (not rest or rest.startswith(b"#")) else None


def _super_of(node: Node) -> str | None:
    function = _function(node)
    holder = node.parent
    while holder is not None and holder.type not in ("method", "singleton_method", *_SCOPES):
        # `define_method(:test_a) { super() }`
        if holder.type == "call" and _text(holder.child_by_field_name("method")) == "define_method" and _arguments(holder):
            return _named(_arguments(holder)[0]) if _arguments(holder)[0].type != "identifier" else None
        holder = holder.parent
    return _text(function.child_by_field_name("name")) if function is not None else None


def _function(node: Node) -> Node | None:
    holder = node.parent
    while holder is not None and holder.type not in ("method", "singleton_method", *_SCOPES):
        holder = holder.parent
    return holder if holder is not None and holder.type not in _SCOPES else None


def _is_local(node: Node) -> bool:
    """Whether ``node`` is, or is read from, a local variable or a parameter."""
    holder = _function(node)
    if holder is None:
        holder = node
        while holder.parent is not None and holder.parent.type not in _SCOPES:
            holder = holder.parent
    for other in _walk(holder):
        if other.type != "identifier" or other.text != node.text or other.parent is None:
            continue
        if other.parent.type.endswith("_parameters") or other.parent.type.endswith("_parameter"):
            return True
        if other.parent.type in ("assignment", "operator_assignment") and _is(other.parent.child_by_field_name("left"), other):
            return True
        if other.parent.type in ("left_assignment_list", "exception_variable", "for"):
            return True
    return False


def _named(node: Node) -> str | None:
    """The method name an identifier, a symbol or a plain string spells."""
    if node.type in ("identifier", "constant"):
        return _text(node)
    if node.type == "simple_symbol":
        return _text(node)[1:]
    if node.type in ("string", "delimited_symbol", "bare_symbol", "bare_string"):
        inner = node.named_children
        return _text(inner[0]) if len(inner) == 1 and inner[0].type == "string_content" else None
    return None


def _around(node: Node) -> Scope:
    """The classes and modules written around ``node``, outermost first."""
    found: Scope = ()
    child, holder = node, node.parent
    while holder is not None:
        if holder.type in _SCOPES and _is(holder.child_by_field_name("body"), child):
            name = holder.child_by_field_name("name")
            found = (*_constant(name), *found)
            if _text(name).startswith("::"):
                return found
        child, holder = holder, holder.parent
    return found


def _own_scope(node: Node) -> Scope:
    name = node.child_by_field_name("name")
    return _constant(name) if _text(name).startswith("::") else (*_around(node), *_constant(name))


def _owner(node: Node) -> Scope | _Written:
    """The class whose body, or whose method, ``node`` is in."""
    child, holder = node, node.parent
    while holder is not None:
        if holder.type in _SCOPES and _is(holder.child_by_field_name("body"), child):
            return _own_scope(holder)
        if holder.type in ("block", "do_block"):
            call = holder.parent
            if _makes_class(call):
                return _made_scope(call)
            if _opens_class(holder) and not _is_hooked_class(call.child_by_field_name("receiver")):
                return _written(call.child_by_field_name("receiver"))
        child, holder = holder, holder.parent
    return ()


def _opens_class(block: Node) -> bool:
    """Whether ``block`` is the body of a class: ``Class.new(X) do``, ``X.class_eval do``."""
    call = block.parent
    if call is None or call.type != "call":
        return False
    receiver = call.child_by_field_name("receiver")
    return _makes_class(call) or (
        _text(call.child_by_field_name("method")) in _REOPENING and receiver is not None
        and (bool(_constant(receiver)) or _is_hooked_class(receiver))
    )


def _makes_class(node: Node | None) -> bool:
    if node is None or node.type != "call":
        return False
    made = _text(node.child_by_field_name("receiver")), _text(node.child_by_field_name("method"))
    return made in (("Class", "new"), ("Module", "new"), ("Struct", "new"), ("Data", "define"))


def _made_scope(call: Node) -> Scope:
    holder = call.parent
    if holder is not None and holder.type == "assignment" and _is(holder.child_by_field_name("right"), call):
        name = _constant(holder.child_by_field_name("left"))
        if name:
            return (*_around(call), *name)
    return (*_around(call), f"#{call.start_byte}")


def _written(node: Node) -> _Written:
    return _Written(_constant(node), _around(node), _text(node).startswith("::"))


def _constant(node: Node | None) -> Scope:
    text = _text(node) if node is not None and node.type in ("constant", "scope_resolution") else ""
    return tuple(part for part in text.split("::") if part)


def _last(name: str) -> str:
    return name.rstrip(":").rsplit("::", 1)[-1]


def _arguments(call: Node) -> list[Node]:
    held = call.child_by_field_name("arguments")
    return [c for c in held.named_children if c.type != "comment"] if held is not None else []


def _is(one: Node | None, other: Node) -> bool:
    return one is not None and one.id == other.id


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""
