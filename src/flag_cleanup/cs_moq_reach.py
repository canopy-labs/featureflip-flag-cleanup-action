"""Whether an xUnit fixture's ``VerifyAll()`` checks a Moq setup (C#).

A setup of the flag's accessor for any key stays when the run folds the only
call it answered, and Moq's ``VerifyAll()`` then fails on it. (A bare
``Verify()`` checks only setups marked ``Verifiable()``, which
:mod:`flag_cleanup.cs_matcher_verifications` refuses before asking here.)

Two shapes in another file count, and no other. An xUnit fixture of the test's
class that the checkout declares has the mock, and its own ``Dispose`` or
``DisposeAsync`` calls ``VerifyAll`` on it. Or the fixture comes from a package
and holds the mock or is given it, or a declared fixture hands it to a base of
its own from a package: what that code verifies cannot be read. A name that
stands for no single declaration is no evidence, and the flag folds.

Any other ``VerifyAll`` in another file that the test's code may reach never
refuses: the setup and that line are listed to be run (:meth:`Reach.may_check`).
It goes by names alone, so it lists more than fails, and leaves out only what
plainly cannot: another mock, another test.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_matcher_verifications as cs
from flag_cleanup import mock_stubs, source_index

_REFERENCE = re.compile(r"<ProjectReference\b[^>]*?\bInclude\s*=\s*[\"']([^\"']+)")
_HEAD = re.compile(r"\b(?:class|record|struct|interface)\s+@?(\w+)")
_INTERFACE = cs._INTERFACE
#: Moq's own types: what a call takes from them is no mock.
_MOQ_TYPES = frozenset({"Times", "It", "MockBehavior"})
#: A library's fixture classes known to verify no mock.
_INERT = frozenset({"WebApplicationFactory"})
#: What xUnit runs once the tests of a fixture are over.
_AFTER = frozenset({"Dispose", "DisposeAsync"})
#: The attributes of NUnit's and MSTest's teardowns.
_TEARDOWN = frozenset(
    name + suffix
    for name in ("TearDown", "OneTimeTearDown", "TestCleanup", "ClassCleanup") for suffix in ("", "Attribute")
)
_MOCK_NAME = re.compile(r"\bMock<[^;=()]*>\??\s+@?(\w+)|@?(\w+)\s*=\s*new\s+(?:Moq\.)?Mock\s*[<(]")
_LATER = ("lambda_expression", "anonymous_method_expression", "local_function_statement")
_TYPES = ("class_declaration", "record_declaration", "struct_declaration", "interface_declaration")
_SCOPES = ("block", "extension_declaration", "foreach_statement", "for_statement", "lambda_expression", "method_declaration", "constructor_declaration",
           "local_function_statement", "accessor_declaration")
_SELF = ("this", "this_expression", "base", "base_expression")


@dataclass(eq=False)
class _Part:
    """One declaration of a type: what it is called and which names it sees."""

    path: str
    data: bytes
    node: Node
    #: Its namespace, the types around it and its name; how many of those are types.
    space: tuple[str, ...]
    types: int
    aliases: dict[str, tuple[str, ...]]
    #: The locals and parameters of its code, by the scope (start, end) each is declared in.
    scopes: dict[tuple[int, int], dict[str, Node]]
    #: The types the file's `[assembly: AssemblyFixture(typeof(…))]` name.
    assembly: list[Node]

    def tx(self, node: Node | None) -> str:
        return cs._unescaped(cs._tx(node, self.data)).lstrip("@")

    def spelled(self, node: Node | None) -> tuple[tuple[str, ...], list[Node]]:
        """A type's (or a static qualifier's) dotted name and type arguments."""
        while node is not None and node.type == "nullable_type":
            node = node.named_children[0]
        if node is None:
            return (), []
        last = node.child_by_field_name("name") if node.type == "qualified_name" else node
        name = re.sub(r"\s+|<.*|^global::|@", "", self.tx(node), flags=re.S)
        generic = next((c for c in last.named_children if c.type == "type_argument_list"), None)
        return tuple(name.split(".")), generic.named_children if generic is not None else []


@dataclass(eq=False)
class _Type:
    key: tuple
    parts: list[_Part]
    #: ``name -> (declaration, its part)`` of each field, property, method and primary parameter.
    members: dict[str, list[tuple[Node, _Part]]] = field(default_factory=lambda: defaultdict(list))


@dataclass(frozen=True, eq=False)
class _In:
    """Code of a type: the part it stands in, and its type parameters' arguments."""

    type: _Type
    part: _Part
    given: dict[str, tuple[Node, _In]]


class Reach:
    """What the checkout's test code does with a mock, each file read once."""

    def __init__(self, texts: dict[str, str], root: str) -> None:
        self._root = os.path.abspath(root)
        self._texts = {p: t for p, t in texts.items() if p.endswith(".cs")}
        self._projects = cs._Expectations(root)
        self._cache: dict[tuple, object] = {}
        #: The type of ``x`` for each value `x.Features`.
        self._held: dict[tuple, _In] = {}
        memo = source_index.run_memo("cs_moq_reach.parts")
        self._read: dict[str, tuple[str, _Part, list[_Part]]] = memo if memo is not None else {}

    def why(self, path: str, call: Node, data: bytes) -> str | None:
        """Why the setup describing ``call`` in ``path`` is verified by code
        outside its file, or ``None`` when nothing shows it is."""
        if not any("VerifyAll" in t or "Fixture" in t for t in self._texts.values()):
            return None
        setup = next(n for n in _above(call) if n.type == "invocation_expression" and cs._callee(n, data) in cs._MOQ_SETUPS)
        mock = setup.child_by_field_name("function").child_by_field_name("expression")
        holder = next((n for n in _above(call) if n.type in _TYPES), None)
        part = next((p for p in self._parts(path) if holder is not None and p.node.start_byte == holder.start_byte), None)
        if part is None or mock is None or (test := self._type_of(part)) is None:
            return None
        at = _In(test, part, {})
        mock = _plain(part.node.descendant_for_byte_range(mock.start_byte, mock.end_byte), part)
        value = self._value(mock, at)
        found = value and self._verified(value, at)
        if found:
            return (
                f"is a setup of a Moq mock the `VerifyAll` in {cs._relative(found, self._root)} checks, which fails "
                "once the last call goes"
            )
        unread = self._unread(_traced(mock, part), at) or value and self._once((test.key, value), lambda: self._given(value, at))
        return (
            f"is a setup of a Moq mock the test's fixture has: the run found no declaration of `{unread}` it can "
            "tell is the one meant, so whether it calls `VerifyAll()` cannot be read"
        ) if unread else None

    # What may check a setup.

    def may_check(self, path: str, call: Node, data: bytes) -> tuple[str, str, int] | None:
        """``(file, its path in the checkout, line index)`` of a ``VerifyAll`` in another file that the code run
        with the test of the setup describing ``call`` may reach, or ``None``.
        Calls are followed by name, each method once."""
        if not any("VerifyAll" in t for p, t in self._texts.items() if p != path):
            return None
        setup = next(n for n in _above(call) if n.type == "invocation_expression" and cs._callee(n, data) in cs._MOQ_SETUPS)
        holder = next((n for n in _above(call) if n.type in _TYPES), None)
        part = next((p for p in self._parts(path) if holder is not None and p.node.start_byte == holder.start_byte), None)
        if part is None or (test := self._type_of(part)) is None:
            return None
        chain = self._chain(_In(test, part, {}))[0]
        method = next((a for a in _above(setup) if a.type in ("method_declaration", "constructor_declaration")), None)
        of_test = method is not None and _is_test(method, part)
        mine, others = self._mocks(setup, method, [h.part.path for h in chain])
        roots = [
            (body, h.part) for h in chain for body in _bodies(h.part)
            # A setup in a helper or a constructor serves any test of the class.
            if not of_test or _is_teardown(body, h.part) or (h.part.path == part.path and body.start_byte == method.start_byte)
        ]
        fixtures = [self._resolve(a, h)[0] for h in chain for a in _fixture_types(h.part, "IClassFixture")]
        fixtures += [f for f, _name, project in self._fixtures() if project in self._sees(path)]
        roots += [
            (body, h.part) for f in fixtures if f is not None for h in self._chain(f)[0]
            for body in _bodies(h.part) if _is_teardown(body, h.part)
        ]
        own = {(h.part.path, body.start_byte) for h in chain for body in _bodies(h.part)}
        pending = [(body, at, True) for body, at in roots]
        seen = {(at.path, body.start_byte) for body, at in roots}
        while pending:
            body, at, root = pending.pop(0)
            for node in _own(body):
                if node.type in ("invocation_expression", "object_creation_expression", "implicit_object_creation_expression"):
                    if root and mine and self._of_another_mock(node, at, others):
                        continue
                    if node.type == "invocation_expression" and _name_called(node, at) == "VerifyAll":
                        if at.path != path:
                            named = node.child_by_field_name("function")  # its name ends it
                            return at.path, cs._relative(at.path, self._root), named.end_point[0]
                        continue
                    for found, there in self._run_by(node, body, at, path):
                        key = (there.path, found.start_byte)
                        if key in seen:
                            continue
                        # Another test, and what runs after it, is not this one's.
                        if key not in own and (_is_test(found, there) or _is_teardown(found, there) and _has_tests(found, there)):
                            continue
                        seen.add(key)
                        pending.append((found, there, False))
        return None

    def _mocks(self, setup: Node, method: Node | None, files: list[str]) -> tuple[set[str], set[str]]:
        """The names the setup's mock goes by, and the names in ``files`` that
        are known to be some other mock: given a mock of their own, and never
        anything else. No names for a mock a method is handed, which anything
        may be."""
        data = self._texts[files[0]].encode("utf-8")
        receiver = setup.child_by_field_name("function").child_by_field_name("expression")
        words = re.findall(r"\w+", cs._tx(receiver, data))
        mocks = {a or b for f in files for a, b in _MOCK_NAME.findall(self._texts[f])}
        parameters = method.child_by_field_name("parameters") if method is not None else None
        handed = {cs._tx(p.child_by_field_name("name"), data) for p in parameters.named_children} if parameters is not None else set()
        if not set(words) & mocks or set(words) & handed:
            return set(), set()
        mine = set(words)
        for name in words:
            for f in files:
                text = self._texts[f]
                # What it is taken from, and what is taken from it.
                for taken in re.findall(rf"\b{name}\s*=\s*([^;]+);", text):
                    mine.update(mocks.intersection(re.findall(r"\w+", taken)))
                mine.update(re.findall(rf"(\w+)\s*=\s*{name}\b", text))
        made: set[str] = set()
        shared: set[str] = set()
        for name in mocks:
            for f in files:
                for value in re.findall(rf"(?<![.\w]){name}\s*=(?!=)>?\s*([^;,]*)", self._texts[f]):
                    (made if re.match(r"new\s*(?:\(|(?:Moq\.)?Mock\s*[<(])", value) else shared).add(name)
                    if value in ("null", "null!", "default", "default!"):
                        shared.discard(name)
        return mine, made - shared - mine

    def _of_another_mock(self, node: Node, at: _Part, others: set[str]) -> bool:
        """Whether a call of the test's code is plainly about another mock. One
        of the class's own methods sees every field, whatever it is given."""
        function = node.child_by_field_name("function")
        if function is None or function.type == "identifier":
            return False
        if function.type == "member_access_expression" and function.child_by_field_name("expression").type in _SELF:
            return False
        # Every value the call names: a type, and the method called, are none.
        values: set[str] = set()
        pending = [node]
        while pending:
            each = pending.pop()
            if each.type == "identifier":
                values.add(at.tx(each))
            elif each.type == "member_access_expression":
                receiver, name = each.child_by_field_name("expression"), each.child_by_field_name("name")
                if receiver.type == "identifier" and at.tx(receiver) in _MOQ_TYPES:
                    continue
                called = each.parent.type == "invocation_expression" and each.parent.child_by_field_name("function") == each
                if not (receiver.type == "identifier" and self._is_type(at.tx(receiver))):
                    pending.append(receiver)
                if not called:
                    pending.append(name)
            else:
                typed = each.child_by_field_name("type")
                pending += [c for c in each.named_children if c != typed and c.type != "type_argument_list"]
        return bool(values) and values <= others

    def _is_type(self, name: str) -> bool:
        """Whether a file of the checkout declares a class or struct ``name``."""
        head = re.compile(rf"\b(?:class|struct|record)\s+{name}\b")
        return self._once(("is a type", name), lambda: any(name in t and head.search(t) for t in self._texts.values()))

    def _run_by(self, node: Node, body: Node, at: _Part, path: str) -> Iterator[tuple[Node, _Part]]:
        """The methods a call, or a creation, may run."""
        if node.type == "invocation_expression":
            name = _name_called(node, at)
            yield from self._declared_as(name, path) if name else ()
            return
        typed = node.child_by_field_name("type")
        if typed is None:
            declaration = next((a for a in _above(node) if a.type in ("variable_declaration", "property_declaration")), None)
            typed = declaration.child_by_field_name("type") if declaration is not None else None
        spelled = at.spelled(typed)[0]
        if not spelled or spelled[-1] == "Mock":
            return
        name = spelled[-1]
        yield from ((n, p) for n, p in self._declared_as(name, path) if n.type == "constructor_declaration")
        if re.search(r"\busing\b", at.tx(body)):  # a `using` disposes it
            found = self._lookup(spelled, 0, at)
            for here in self._chain(_In(found, found.parts[0], {}))[0] if found else ():
                yield from ((b, here.part) for b in _bodies(here.part) if here.part.tx(b.child_by_field_name("name")) in _AFTER)

    def _declared_as(self, name: str, path: str) -> list[tuple[Node, _Part]]:
        """Every method and constructor called ``name`` that ``path``'s project sees."""

        def read() -> list[tuple[Node, _Part]]:
            head = re.compile(rf"\b{re.escape(name)}\s*(?:<[^()]*>\s*)?\(")
            return [
                (body, part)
                for file, text in sorted(self._texts.items())
                if name in text and head.search(text) and self._project(file) in self._sees(path)
                for part in self._parts(file)
                for body in _bodies(part)
                if part.tx(body.child_by_field_name("name")) == name
            ]

        return self._once(("declared as", name, self._project(path)), read)

    def _once(self, key: tuple, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    # Declarations.

    def _file(self, path: str) -> tuple[_Part, list[_Part]]:
        """The file itself, and the types it declares."""
        text = self._texts.get(path, "")
        if path not in self._read or self._read[path][0] != text:
            self._read[path] = (text, *_read(path, text))
        return self._read[path][1:]

    def _parts(self, path: str) -> list[_Part]:
        return self._file(path)[1]

    def _sees(self, path: str) -> set[str]:
        """The folders of ``path``'s project and of those it references, however far."""

        def closure() -> set[str]:
            pending, seen = [project], {project}
            while pending:
                for file in Path(pending.pop()).glob("*.csproj"):
                    for include in _REFERENCE.findall(re.sub(r"<!--.*?-->", "", file.read_text("utf-8", "replace"), flags=re.S)):
                        to = os.path.dirname(os.path.normpath(os.path.join(file.parent, include.replace("\\", "/"))))
                        if to not in seen:
                            seen.add(to)
                            pending.append(to)
            return seen

        project = self._project(path)
        return self._once(("sees", project), closure)

    def _project(self, path: str) -> str:
        return self._once(("project", os.path.dirname(path)), lambda: os.path.normpath(self._projects._project(path) or self._root))

    def _heads(self) -> dict[str, set[str]]:
        """The files that may declare a type, by its simple name."""

        def read() -> dict[str, set[str]]:
            found = defaultdict(set)
            for path, text in self._texts.items():
                for head in _HEAD.findall(cs._unescaped(text)):
                    found[head].add(path)
            return found

        return self._once(("heads",), read)

    def _named(self, name: str) -> dict[tuple, _Type]:
        """Each type called ``name``, its partial declarations merged."""

        def merge() -> dict[tuple, _Type]:
            found: dict[tuple, _Type] = {}
            for part in (p for path in sorted(self._heads().get(name, ())) for p in self._parts(path)):
                if part.space[-1] != name:
                    continue
                key = (self._project(part.path), part.space, len(_parameters(part)))
                found.setdefault(key, _Type(key, [])).parts.append(part)
            for key, declared in list(found.items()):
                if len(declared.parts) > 1 and not all("partial" in {p.tx(m) for m in p.node.children} for p in declared.parts):
                    del found[key]  # two declarations of one name: neither is known to be meant
                for part in declared.parts:
                    _members(part, declared.members)
            return found

        return self._once(("named", name), merge)

    def _type_of(self, part: _Part) -> _Type | None:
        return self._named(part.space[-1]).get((self._project(part.path), part.space, len(_parameters(part))))

    def _files(self, part: _Part) -> list[_Part]:
        """``part``, and each file whose ``global using``s it has."""
        shared = self._once(("global",), lambda: [p for p, t in self._texts.items() if "global using" in t])
        return [part, *(self._file(path)[0] for path in shared if self._project(path) == self._project(part.path))]

    def _aliased(self, name: tuple[str, ...], part: _Part) -> tuple[str, ...]:
        """``name`` with the ``using`` alias it starts with read through, once.
        A name already written in full (``App.Tests.X`` under ``using App =
        App.Tests;``) is left as it is."""
        for f in self._files(part):
            if name and name[0] in f.aliases:
                target = f.aliases[name[0]]
                return name if name[: len(target)] == target else (*target, *name[1:])
        return name

    def _lookup(self, name: tuple[str, ...], arity: int, part: _Part) -> _Type | None:
        """The one type ``name`` stands for in ``part``."""
        name = self._aliased(name, part)
        found = [
            t for (project, space, count), t in (self._named(name[-1]).items() if name else ())
            if count == arity and space[-len(name):] == name and project in self._sees(part.path)
            and (t.parts[0].types <= len(name) or part.space[:len(space) - 1] == space[:-1])
        ]
        return found[0] if len(found) == 1 else None

    def _resolve(self, node: Node | None, at: _In) -> tuple[_In | None, str]:
        """The type a type name (or static qualifier) stands for, and its simple name."""
        name, arguments = at.part.spelled(node)
        if len(name) == 1 and name[0] in at.given:
            return self._resolve(*at.given[name[0]])
        found = self._lookup(name, len(arguments), at.part)
        if found is None:
            return None, name[-1] if name else ""
        part = found.parts[0]
        return _In(found, part, dict(zip(_parameters(part), ((a, at) for a in arguments)))), name[-1]

    def _chain(self, at: _In) -> tuple[list[_In], str | None]:
        """Every part of ``at``'s type and of its declared bases, nearest first, and the first class base no file declares."""
        found, pending, unread = [], [at], None
        while pending:
            now = pending.pop(0)
            if any(now.type == f.type for f in found):
                continue
            for part in now.type.parts:
                here = _In(now.type, part, now.given)
                found.append(here)
                for base in _bases(part):
                    to, name = self._resolve(base, here)
                    if to is not None:
                        pending.append(to)
                        continue
                    written = here.part.spelled(base)[0]
                    meant = self._aliased(written, here.part)
                    name = meant[-1] if meant else name
                    # A qualified or aliased name no lookup places is not the class of its last word.
                    if not _INTERFACE.fullmatch(name) and name not in _INERT and (
                        meant != written or len(meant) > 1 or name not in self._heads()
                    ):
                        unread = unread or name
        return found, unread

    # Values.

    def _member(self, name: str, at: _In) -> tuple[Node, _In] | None:
        """The declaration ``name`` means in ``at``: its type's, or the nearest base's."""
        for here in self._chain(at)[0]:
            for node, part in here.type.members.get(name, ()):
                return node, _In(here.type, part, here.given)
        return None

    def _typed(self, node: Node, at: _In) -> tuple[_In | None, str]:
        """The type of the value ``node``, as written where it is declared, and its name."""
        node = _plain(node, at.part, False)
        if node.type in _SELF:
            return at, at.type.key[1][-1]
        if node.type == "member_access_expression" and node.child_by_field_name("expression").type not in _SELF:
            holder, _name = self._typed(node.child_by_field_name("expression"), at)
            member = self._member(at.part.tx(node.child_by_field_name("name")), holder) if holder else None
            return self._written(*member) if member else self._resolve(node, at)
        if node.type not in ("identifier", "member_access_expression"):
            return None, ""
        bound = _bound(node, at.part) if node.type == "identifier" else None
        if bound is not None:
            return self._written(bound, at)
        member = self._member(at.part.tx(node if node.type == "identifier" else node.child_by_field_name("name")), at)
        return self._written(*member) if member else self._resolve(node, at)

    def _written(self, node: Node, at: _In) -> tuple[_In | None, str]:
        """The type a declaration writes."""
        return self._resolve((node.parent if node.type == "variable_declarator" else node).child_by_field_name("type"), at)

    def _value(self, node: Node | None, at: _In, depth: int = 0) -> tuple | None:
        """What ``node`` is: a local or parameter, a member of the instance
        its code runs on, a static, or a member ``in`` another value. Two equal
        values are one object (or elements of one collection)."""
        node = _plain(node, at.part) if node is not None else None
        if node is None or depth > 8:
            return None
        if node.type == "invocation_expression" and not node.child_by_field_name("arguments").named_children:
            node = node.child_by_field_name("function")
        inner = node.child_by_field_name("expression") if node.type == "member_access_expression" else None
        if inner is None and node.type != "identifier":
            return None
        bound = _bound(node, at.part) if inner is None else None
        if bound is not None:
            return self._value(_source(bound, at.part), at, depth + 1) or ("local", at.part.path, bound.start_byte)
        holder = at if inner is None or inner.type in _SELF else self._typed(inner, at)[0]
        member = self._member(at.part.tx(node.child_by_field_name("name") if inner is not None else node), holder) if holder else None
        if member is None:
            return None
        declared, there = member
        value = self._value(_forwarded(declared), there, depth + 1)
        if value is None and declared.type == "method_declaration":
            return None
        if value is None:
            holding = declared.parent.parent if declared.type == "variable_declarator" else declared
            kind = "static" if "static" in {there.part.tx(m) for m in holding.children} else "member"
            value = (kind, there.type.key, there.part.tx(declared.child_by_field_name("name") or declared))
        if holder == at or value[0] == "static":
            return value
        if value[0] != "member":
            return None
        value = ("in", self._value(inner, at, depth + 1) or (at.part.path, inner.start_byte), value)
        self._held[value] = holder
        return value

    # Fixtures.

    def _verified(self, value: tuple | None, at: _In) -> str | None:
        """The file of the fixture that has the mock and verifies it once its tests are over."""
        holder = self._fixture(value, at)
        for here in self._chain(holder)[0] if holder else ():
            for body in (m for c in _children(here.part.node, "declaration_list") for m in _children(c, "method_declaration")):
                if here.part.tx(body.child_by_field_name("name")) in _AFTER and any(
                    value[2] in self._values(r, here) for r in _receivers(body, here.part) if _reached(r, body, here.part)):
                    return here.part.path
        return None

    def _fixture(self, value: tuple | None, at: _In) -> _In | None:
        """The declared fixture of ``at`` that has ``value``."""
        holder = self._held.get(value)
        return holder if holder is not None and self._is_fixture(holder, holder.type.key[1][-1], at) else None

    def _values(self, node: Node, at: _In) -> set[tuple | None]:
        return {self._value(e, at) for e in _elements(node, at.part)}

    def _is(self, code: _In, base: _Type) -> bool:
        return any(c.type == base for c in self._chain(code)[0])

    def _fixtures(self) -> list[tuple[_In | None, str, str]]:
        """``(type, its name, project)`` of each collection or assembly fixture."""

        def read() -> list[tuple[_In | None, str, str]]:
            found = []
            for path in (p for p, t in self._texts.items() if "ICollectionFixture" in t or "AssemblyFixture" in t):
                file, parts = self._file(path)
                given = [(a, file) for a in file.assembly] + [(a, p) for p in parts for a in _fixture_types(p, "ICollectionFixture")]
                found += [(*self._resolve(typed, _In(_Type((), [part]), part, {})), self._project(path)) for typed, part in given]
            return found

        return self._once(("fixtures",), read)

    def _unread(self, node: Node, at: _In) -> str | None:
        """The undeclared fixture, or undeclared base of one, that has the
        member ``node`` (`_fx.Features`, `_fx.Track`) names."""
        if node.type != "member_access_expression" or node.child_by_field_name("expression").type in _SELF:
            return None
        holder, name = self._typed(node.child_by_field_name("expression"), at)
        if not self._is_fixture(holder, name, at):
            return None
        if holder is None:
            return None if name in self._heads() or name in _INERT else name
        return None if self._member(at.part.tx(node.child_by_field_name("name")), holder) else self._chain(holder)[1]

    def _is_fixture(self, holder: _In | None, name: str, at: _In) -> bool:
        classes = [self._resolve(a, h) for h in self._chain(at)[0] for a in _fixture_types(h.part, "IClassFixture")]
        shared = [(f, n) for f, n, project in self._fixtures() if project in self._sees(at.part.path)]
        return any(n == name and (f and f.type) == (holder and holder.type) for f, n in (*classes, *shared))

    def _given(self, mock_value: tuple, at: _In) -> str | None:
        """The undeclared fixture, or undeclared base of one, that the test's or the mock's owner's code gives the mock."""
        code = [(mock_value, h) for h in self._chain(at)[0]]
        holder = self._held.get(mock_value)
        code += [(mock_value[2], h) for h in self._chain(holder)[0]] if holder is not None else []
        base = self._chain(holder)[1] if holder is not None and self._is_fixture(holder, holder.type.key[1][-1], at) else None
        for value, here in code:
            for node, function, receiver, values in self._passed_in(here.part.node, here):
                holding = [i for i, v in enumerate(values) if value in v]
                to_base = base and self._is(holder, here.type) and (function is None or (
                    receiver is None or receiver.type in _SELF) and not self._member(cs._callee(node, here.part.data) or "", here))
                if holding and (name := base if to_base else holding != [0] and receiver is not None and self._unread(function, here)):
                    return name
        return None

    def _passed_in(self, body: Node, here: _In) -> list:
        return self._once(("passed", here.type.key, here.part.path, body.start_byte, body.end_byte), lambda: list(self._passed(body, here)))

    def _passed(self, body: Node, here: _In) -> Iterator[tuple[Node, Node | None, Node | None, list[set]]]:
        """Each call in ``body``: what is called, on what, and the values
        of the receiver and of each argument."""
        for node in _own(body):
            if node.type not in ("invocation_expression", "base_list", "constructor_initializer"):
                continue
            for arguments in _children(node, "argument_list")[:1]:
                given = [a.named_children[-1] for a in arguments.named_children if a.named_children]
                function = node.child_by_field_name("function")
                receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
                yield node, function, receiver, [
                    self._values(a, here) if a is not None else set() for a in (receiver, *given)
                ]


def _bodies(part: _Part) -> list[Node]:
    return [
        m for c in _children(part.node, "declaration_list")
        for m in _children(c, "method_declaration", "constructor_declaration")
    ]


def _attributes(method: Node, part: _Part) -> set[str]:
    return {
        part.tx(a.child_by_field_name("name")).rsplit(".", 1)[-1]
        for c in _children(method, "attribute_list") for a in c.named_children if a.type == "attribute"
    }


def _is_test(method: Node, part: _Part) -> bool:
    return bool(_attributes(method, part) & cs._TEST_ATTRIBUTES)


def _is_teardown(method: Node, part: _Part) -> bool:
    return part.tx(method.child_by_field_name("name")) in _AFTER or bool(_attributes(method, part) & _TEARDOWN)


def _has_tests(method: Node, part: _Part) -> bool:
    return any(_is_test(m, part) for m in method.parent.named_children if m.type == "method_declaration")


def _name_called(call: Node, part: _Part) -> str | None:
    """The name a call is of, ``x?.Foo<T>()`` included."""
    function = call.child_by_field_name("function")
    found = re.search(r"(\w+)\s*(?:<[^()]*>)?\s*$", part.tx(function)) if function is not None else None
    return found.group(1) if found else None


def _above(node: Node) -> Iterator[Node]:
    while (node := node.parent) is not None:
        yield node


def _own(node: Node) -> Iterator[Node]:
    """The nodes under ``node``, without the code of the types nested in it."""
    stack = list(reversed(node.children))
    while stack:
        node = stack.pop()
        if node.type not in _TYPES:
            yield node
            stack.extend(reversed(node.children))


def _reached(node: Node, body: Node, part: _Part) -> bool:
    """Whether running ``body`` runs ``node``: it stands in no lambda (bar
    `ForEach`'s) or local function."""
    for above in _above(node):
        if above == body:
            return True
        if above.type in _LATER and not (above.parent.type == "argument" and cs._callee(above.parent.parent.parent, part.data) == "ForEach"):
            return False
    return True


def _plain(node: Node, part: _Part, unwrap: bool = True) -> Node:
    """``node`` without parentheses and ``!``, and (``unwrap``) the
    mock that ``x.Object`` and ``Mock.Get(x)`` are of."""
    while True:
        inner = None
        if node.type in ("parenthesized_expression", "postfix_unary_expression"):
            inner = node.named_children[0] if node.named_children else None
        elif unwrap and node.type == "member_access_expression" and part.tx(node.child_by_field_name("name")) == "Object":
            inner = node.child_by_field_name("expression")
        elif unwrap and node.type == "invocation_expression" and re.fullmatch(r"(Moq\s*\.\s*)?Mock\s*\.\s*Get", part.tx(node.child_by_field_name("function"))):
            inner = next((a.named_children[-1] for a in node.child_by_field_name("arguments").named_children if a.named_children), None)
        if inner is None:
            return node
        node = inner


def _bound(node: Node, part: _Part) -> Node | None:
    """The declaration of the local or parameter an identifier names."""
    name = part.tx(node)
    for above in _above(node):
        if above.type in _TYPES:
            return None
        if name in (declared := part.scopes.get((above.start_byte, above.end_byte), {})):
            return declared[name]
    return None


def _initial(node: Node) -> Node | None:
    """The value a variable or property starts with."""
    value = node.child_by_field_name("value") if node.type == "property_declaration" else None
    if node.type == "variable_declarator" and node.named_child_count > 1:
        value = node.named_children[-1]
    return value if value is not None and value.type != "arrow_expression_clause" else None


def _traced(node: Node, part: _Part) -> Node:
    """``node``, or what the local it names was taken from."""
    for _step in range(8):
        node = _plain(node, part)
        bound = _bound(node, part) if node.type == "identifier" else None
        if bound is None or (source := _source(bound, part)) is None:
            break
        node = source
    return node


def _elements(node: Node, part: _Part) -> list[Node]:
    """What the collection ``node`` is (or a loop's variable runs over) is
    written with; of any other value, the value."""
    at = _traced(node, part)
    if at.type == "collection_expression":
        return [e.named_children[-1] for c in at.named_children for e in c.named_children if e.named_children]
    return [n for c in _children(at, "initializer_expression") for n in c.named_children] or [node]


def _source(node: Node, part: _Part) -> Node | None:
    """What a local is taken from: its value, or the collection a loop's variable is an element of."""
    if node.type == "foreach_statement":
        return node.child_by_field_name("right")
    above = next((a for a in _above(node) if a.type == "invocation_expression"), None) if "parameter" in node.type else None
    if above is not None and next(a for a in _above(node) if a.type in _SCOPES).type == "lambda_expression" and cs._callee(above, part.data) == "ForEach":
        over = above.child_by_field_name("function").child_by_field_name("expression")
        return above.child_by_field_name("arguments").named_children[0].named_children[-1] if part.spelled(over)[0][-1:] == ("Array",) else over
    return _initial(node)


def _forwarded(node: Node) -> Node | None:
    """The one expression a property or a method without parameters returns."""
    body = node.child_by_field_name("value") or node.child_by_field_name("body")
    if node.type not in ("property_declaration", "method_declaration") or any(_children(c, "parameter", "identifier") for c in _children(node, "parameter_list")):
        return None
    if (accessors := node.child_by_field_name("accessors")) is not None and len(accessors.named_children) == 1:
        body = accessors.named_children[0].named_children[-1] if accessors.named_children[0].named_children else None
    if body is not None and body.type == "block":
        body = body.named_children[0] if len(body.named_children) == 1 else None
    return body.named_children[0] if body is not None and body.type in ("return_statement", "arrow_expression_clause") and body.named_children else None


def _children(node: Node, *kinds: str) -> list[Node]:
    return [c for c in node.children if c.type in kinds]


def _parameters(part: _Part) -> list[str]:
    """A type's type parameters."""
    return [part.tx(n) for c in _children(part.node, "type_parameter_list") for n in c.named_children]


def _bases(part: _Part) -> list[Node]:
    return [b.named_children[0] if b.type == "primary_constructor_base_type" else b
            for c in _children(part.node, "base_list") for b in c.named_children if b.type != "argument_list"]


def _fixture_types(part: _Part, interface: str) -> list[Node]:
    return [a for b in _bases(part) if part.spelled(b)[0][-1:] == (interface,) for a in part.spelled(b)[1]]


def _receivers(body: Node, part: _Part) -> Iterator[Node]:
    """What each `VerifyAll` called in ``body`` is a member of."""
    for node in _own(body):
        if node.type != "identifier" or part.tx(node) != "VerifyAll" or node.parent.child_by_field_name("name") != node:
            continue
        called = next(a for a in _above(node) if a.type not in ("member_access_expression", "member_binding_expression", "conditional_access_expression"))
        if called.type != "invocation_expression":
            continue
        if node.parent.type == "member_access_expression":
            receiver = node.parent.child_by_field_name("expression")
            if part.spelled(receiver)[0][-1:] != ("Mock",):
                yield receiver
            else:  # `Mock.VerifyAll(a, b)`
                yield from (a.named_children[-1] for a in called.child_by_field_name("arguments").named_children if a.named_children)
        elif node.parent.type == "member_binding_expression":
            yield next(a for a in _above(node) if a.type == "conditional_access_expression").child_by_field_name("condition")


def _members(part: _Part, found: dict[str, list[tuple[Node, _Part]]]) -> None:
    for node in (n for c in _children(part.node, "declaration_list") for n in c.named_children):
        for declared in [d for c in _children(node, "variable_declaration") for d in _children(c, "variable_declarator")] or [node]:
            if declared.type in ("variable_declarator", "property_declaration", "method_declaration"):
                found[part.tx(declared.child_by_field_name("name"))].append((declared, part))
    for primary in _children(part.node, "parameter_list"):
        for parameter in _children(primary, "parameter", "identifier"):
            found[part.tx(parameter.child_by_field_name("name") or parameter)].append((parameter, part))


def _read(path: str, text: str) -> tuple[_Part, list[_Part]]:
    """One C# file, and the types it declares."""
    data = text.encode("utf-8")
    top = _Part(path, data, mock_stubs._PROFILES["csharp"].parse(text, "csharp"), (), 0, {}, {}, [])
    found: list[_Part] = []
    stack: list[tuple[Node, tuple[str, ...], int]] = [(top.node, (), 0)]
    while stack:
        node, space, types = stack.pop()
        name = node.child_by_field_name("name")
        if node.type == "using_directive":
            target = top.spelled(node.named_children[-1])[0]
            if name is not None:
                top.aliases[top.tx(name)] = target
            continue
        if node.type == "attribute" and top.spelled(name)[0][-1] == "AssemblyFixture":
            top.assembly += [n.child_by_field_name("type") for n in cs._descendants(node) if n.type == "typeof_expression"]
        if node.type in _TYPES or node.type == "namespace_declaration":
            space, types = space + top.spelled(name)[0], types + (node.type in _TYPES)
        if node.type in _TYPES:
            found.append(_Part(path, data, node, space, types, top.aliases, top.scopes, top.assembly))
        if node.type in ("variable_declarator", "parameter", "receiver_parameter", "implicit_parameter", "foreach_statement") or node.type == "identifier" and node.parent.type in ("tuple_pattern", "parameter_list"):
            scope = next((a for a in (node, *_above(node)) if a.type in _SCOPES + _TYPES), None)
            if scope is not None and scope.type not in _TYPES:
                declared = name or node.child_by_field_name("left") or node
                top.scopes.setdefault((scope.start_byte, scope.end_byte), {})[top.tx(declared)] = node
        inner = space
        for child in node.children:
            if child.type == "file_scoped_namespace_declaration":
                inner = top.spelled(child.child_by_field_name("name"))[0]
            else:
                stack.append((child, inner, types))
    return top, found
