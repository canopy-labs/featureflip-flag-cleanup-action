"""Which tests a Moq setup of the flag's accessor belongs to (C#).

Two readings that keep :mod:`flag_cleanup.cs_matcher_verifications` from
refusing a flag over a setup no verification can fail on:

* the setup's key is a parameter of its own ``[Theory]``, and every row is an
  ``[InlineData]`` with a string literal there (:meth:`Tests.row_keys`);
* the setup stands in one test and every ``VerifyAll()`` (or bare ``Verify()``)
  of its file in another, on a mock that test made itself: xUnit makes a new
  object of the class for each test (:meth:`Tests.verified_by_others`). NUnit
  shares one object, so only a ``[Fact]`` or an xUnit ``[Theory]`` counts. No
  code outside those tests can verify the setup, because the class does nothing
  with the mock but call Moq's own members on it (:func:`_of_one_test`).

Anything else is unread, and the caller refuses as before.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_gate_tests as gates
from flag_cleanup import cs_moq_reach as reach
from flag_cleanup import source_index

#: Attributes of a theory that give it no rows and change nothing about them.
_NO_ROWS = frozenset({"Theory", "Trait", "SuppressMessage"})
_PLAIN_LITERAL = re.compile(r'"[^"\\]*"')
#: The checkout's own meaning for one of xUnit's attribute names, or for ``Mock``.
_OWN_NAME = re.compile(r"\b(?:class\s+|using\s+)@?(?:InlineData|Theory|Fact)(?:Attribute)?\s*(?:=|[:{(])|\b(?:class|record|struct)\s+@?Mock\b")
#: The same in a project file: ``<Using Include="…" Alias="Fact" />``, or an alias a property names.
_PROJECT_ALIAS = re.compile(r"\bAlias\s*(?:=\s*[\"']|>)\s*(?:@?(?:InlineData|Theory|Fact)(?:Attribute)?\s*[\"'<]|\$\()")
#: What an argument beside the key may be, so that no row reaches it.
_LITERALS = frozenset({
    "string_literal", "verbatim_string_literal", "raw_string_literal", "character_literal", "integer_literal", "real_literal",
    "boolean_literal", "null_literal",
})
_VERIFY_EVERY = re.compile(r"\bVerifyAll\b|\bVerify\s*\(\s*\)")
_OTHER_VERIFIERS = re.compile(r"\bVerifiable\b|\bMockRepository\b|\\u")
#: What gives the mock back for its ``.Object``: ``Mock.Get``, or an alias it may be called through.
_MOCK_OF = re.compile(r"\bMock\s*\.\s*Get\b|\busing\s+static\b[^;]*\bMock\s*;|=[\s\w.:]*\bMock\s*;")
#: Moq's members that hand the mock to nothing: properties, methods, and methods that return the mock itself.
_PROPERTIES = frozenset({"Object", "Invocations", "Behavior", "CallBase", "DefaultValue", "Name"})
_METHODS = frozenset({
    "Setup", "SetupGet", "SetupSet", "SetupAdd", "SetupRemove", "SetupSequence", "Verify", "VerifyGet", "VerifySet", "VerifyAdd",
    "VerifyRemove", "VerifyAll", "VerifyNoOtherCalls", "Reset", "Raise", "RaiseAsync",
})
_RETURN_MOCK = frozenset({"SetupAllProperties", "SetupProperty"})


def _own_method(node: Node) -> Node | None:
    """The method of a type whose code holds ``node``."""
    return next((a for a in reach._above(node) if a.type in ("method_declaration", *reach._TYPES)), None)


class Tests:
    """The two readings, over the C# files ``texts`` of the checkout ``root``.
    What is asked of the whole checkout is read once."""

    def __init__(self, texts: dict[str, str], root: str) -> None:
        self._texts = {path: text for path, text in texts.items() if path.endswith(".cs")}
        self._views = [text for path, text in texts.items() if not path.endswith(".cs")]
        self._root = root
        self._known: dict[tuple, object] = {}

    def _once(self, key: tuple, compute: Callable):
        if key not in self._known:
            self._known[key] = compute()
        return self._known[key]

    def _own_names(self) -> bool:
        """Whether an attribute name of xUnit, or ``Mock``, may mean something else here."""

        def read() -> bool:
            if any(_OWN_NAME.search(text) for text in self._texts.values()):
                return True
            for file in source_index.files(self._root, (".csproj", ".props", ".targets", ".projitems"), with_ignored=True):
                try:
                    if _PROJECT_ALIAS.search(Path(file.path).read_text(encoding="utf-8", errors="replace")):
                        return True
                except OSError:
                    return True
            return False

        return self._once(("own names",), read)

    def _file(self, path: str) -> tuple[reach._Part, list[reach._Part]]:
        return self._once(("file", path), lambda: reach._read(path, self._texts[path]))

    def _parts(self, path: str) -> list[reach._Part]:
        return self._file(path)[1]

    def _spelled(self, name: str) -> int:
        """How often the C# files spell ``name`` where it may be a method."""

        def count() -> int:
            word = re.compile(rf"\b{re.escape(name)}\b")
            found = 0
            for path, text in self._texts.items():
                text = reach.cs._unescaped(text) if "\\u" in text or "\\U" in text else text
                if name in text and (words := len(word.findall(text))):
                    top = self._file(path)[0]
                    for node in reach.cs._descendants(top.node):
                        if node.type == "comment":
                            words -= len(word.findall(top.tx(node)))
                        elif node.type == "identifier" and top.tx(node) == name and _names_no_method(node):
                            words -= 1
                    found += words
            return found

        return self._once(("spelled", name), count)

    def _called(self, method: Node) -> bool:
        """Whether the checkout may run ``method`` other than as the test it
        is: any file spells its name again where it is no type (a derived
        class or another part of the class needs no ``.``), a Razor file
        spells it and its class, or it is no plain method (``virtual``,
        ``override``, ``static``)."""
        if {gates._text(c) for c in method.children if c.type == "modifier"} & {"virtual", "override", "abstract", "static", "partial"}:
            return True
        name = reach.cs._unescaped(gates._text(method.child_by_field_name("name"))).lstrip("@")
        owner = next((a.child_by_field_name("name") for a in reach._above(method) if a.type in reach._TYPES), None)
        both = [re.compile(rf"\b{re.escape(n)}\b") for n in (name, gates._text(owner).lstrip("@") if owner is not None else name)]
        return self._spelled(name) != 1 or any(all(word.search(view) for word in both) for view in self._views)

    def _attributes(self, method: Node) -> set[str] | None:
        """The names of ``method``'s attributes, or ``None`` when one cannot be read."""
        if any(c.type.startswith("preproc") or c.is_missing or c.type == "ERROR" for c in reach._own(method) if c.type != "block"):
            return None
        if self._own_names():
            return None
        return {gates._attribute_name(gates._text(a.child_by_field_name("name"))) for a in gates._attributes(method)}

    def row_keys(self, path: str, call: Node) -> set[str] | None:
        """The string literals the first argument of ``call``, a parameter of
        its test, takes, as written; ``None`` when they cannot all be read, or
        when a row or a matcher may stand for another argument too."""
        given = [a.named_children for a in call.child_by_field_name("arguments").named_children if a.type == "argument"]
        if not given or any(len(a) != 1 for a in given) or given[0][0].type != "identifier" or any(a[0].type not in _LITERALS for a in given[1:]):
            return None
        used = given[0][0]
        name = gates._text(used).lstrip("@")
        method = _own_method(call)
        if method is None or method.type != "method_declaration" or path not in self._texts:
            return None
        part = next((p for p in self._parts(path) if p.node.start_byte < method.start_byte < p.node.end_byte), None)
        if part is None:
            return None
        # The part has a tree of its own: the same place in it.
        used = part.node.descendant_for_byte_range(used.start_byte, used.end_byte)
        bound = reach._bound(used, part)
        parameters = method.child_by_field_name("parameters")
        declared = [p for p in parameters.named_children if p.type == "parameter"] if parameters is not None else []
        at = next((i for i, p in enumerate(declared) if bound is not None and p.start_byte == bound.start_byte), None)
        if at is None or gates._reassigned(method, name) or gates._reassigned(method, "@" + name):
            return None
        attributes = self._attributes(method)
        if attributes is None or "Theory" not in attributes or attributes - _NO_ROWS != {"InlineData"} or self._called(method):
            return None
        keys: set[str] = set()
        for row in (a for a in gates._attributes(method) if gates._attribute_name(gates._text(a.child_by_field_name("name"))) == "InlineData"):
            values = [a for c in row.named_children if c.type == "attribute_argument_list" for a in c.named_children if a.type == "attribute_argument"]
            if at >= len(values) or not _PLAIN_LITERAL.fullmatch(gates._text(values[at])):
                return None
            keys.add(gates._text(values[at]))
        return keys

    def verified_by_others(self, path: str, call: Node) -> bool:
        """Whether every verification of all setups is in another test of
        ``path`` than ``call``'s setup, on a mock each test has of its own."""
        test = _own_method(call)
        if path not in self._texts or test is None or not self._is_xunit_test(test, path):
            return False
        verifying = self._once(("verifying", path), lambda: self._verifying(path))
        if verifying is None or test.start_byte in verifying:
            return False
        data = self._texts[path].encode()
        setup = next((n for n in reach._above(call) if n.type == "invocation_expression" and reach.cs._callee(n, data) in reach.cs._MOQ_SETUPS), None)
        receiver = setup.child_by_field_name("function").child_by_field_name("expression") if setup is not None else None
        return receiver is not None and _of_one_test(receiver, self._parts(path))

    def _verifying(self, path: str) -> set[int] | None:
        """Where the tests of ``path`` that verify every setup of a mock of
        their own start; ``None`` when anything else may verify one."""
        text = self._texts[path]
        if _OTHER_VERIFIERS.search(text) or self._once(("mock of",), lambda: any(_MOCK_OF.search(t) for t in self._texts.values())):
            return None
        parts = self._parts(path)
        tests: set[int] = set()
        for found in _VERIFY_EVERY.finditer(text):
            at = len(text[: found.start()].encode("utf-8"))
            part = next((p for p in reversed(parts) if p.node.start_byte < at < p.node.end_byte), None)
            name = part.node.descendant_for_byte_range(at, at) if part is not None else None
            method = _own_method(name) if name is not None else None
            if (
                name is None
                or name.type != "identifier"
                or name.parent.type != "member_access_expression"
                or name.parent.child_by_field_name("name") != name
                or name.parent.parent.type != "invocation_expression"
                or name.parent.parent.child_by_field_name("function") != name.parent
                or method is None
                or not self._is_xunit_test(method, path)
                or not _of_one_test(name.parent.child_by_field_name("expression"), parts)
            ):
                return None
            tests.add(method.start_byte)
        return tests

    def _is_xunit_test(self, method: Node, path: str) -> bool:
        if method.type != "method_declaration":
            return False
        names = self._attributes(method)
        text = self._texts[path]
        if names is None or not ("Fact" in names or "Theory" in names and re.search(r"\busing\s+Xunit\s*;", text) and "NUnit" not in text):
            return False
        return not self._called(method)


def _names_no_method(name: Node) -> bool:
    """Whether the identifier ``name`` is a type, a namespace, a constructor
    or what a member is taken from, none of which a method can be."""
    node = name
    while node.parent.type in ("qualified_name", "nullable_type", "array_type", "generic_name") or (
        node.parent.type == "member_access_expression" and node.parent.child_by_field_name("name") == node
    ):
        node = node.parent
    above = node.parent
    if above.type in ("type_argument_list", "base_list", "typeof_expression", "using_directive", *(
        ("namespace_declaration", "file_scoped_namespace_declaration") if above.child_by_field_name("name") == node else ()
    )):
        return True
    if above.type in (*reach._TYPES, "constructor_declaration", "enum_declaration") and above.child_by_field_name("name") == node:
        return True
    return above.child_by_field_name("type") == node or above.type == "member_access_expression" and above.child_by_field_name("expression") == node


def _of_one_test(mock: Node, parts: list[reach._Part]) -> bool:
    """Whether ``mock`` names a local, or a private instance field or property
    of its class, that only ever holds a ``new`` mock and that the class hands
    to nothing: every mention of it calls one of Moq's own members."""
    part = next((p for p in reversed(parts) if p.node.start_byte < mock.start_byte < p.node.end_byte), None)
    if part is None:
        return False
    mock = part.node.descendant_for_byte_range(mock.start_byte, mock.end_byte)
    if mock.type == "member_access_expression" and part.tx(mock.child_by_field_name("expression")) == "this":
        mock, bound = mock.child_by_field_name("name"), None
    else:
        bound = reach._bound(mock, part) if mock.type == "identifier" else None
    if mock.type != "identifier":
        return False
    name = part.tx(mock)
    local = bound
    if bound is None:
        if any(part.tx(c) == "partial" for c in part.node.children):
            return False
        found = [
            (declared, holder)
            for holder in (n for c in reach._children(part.node, "declaration_list") for n in c.named_children)
            for declared in [d for c in reach._children(holder, "variable_declaration") for d in reach._children(c, "variable_declarator")] or [holder]
            if declared.type in ("variable_declarator", "property_declaration") and part.tx(declared.child_by_field_name("name")) == name
        ]
        if len(found) != 1:
            return False
        bound, holder = found[0]
        if {part.tx(c) for c in holder.children if c.type == "modifier"} & {"static", "public", "protected", "internal", "required"}:
            return False
    elif bound.type != "variable_declarator":
        return False
    typed = (bound.parent if bound.type == "variable_declarator" else bound).child_by_field_name("type")
    values = [reach._initial(bound)]
    for mention in reach.cs._descendants(part.node):
        if mention.type != "identifier" or part.tx(mention) != name or not _may_name(mention, local, part):
            continue
        given = _kept(mention, part)
        if given is False:
            return False
        values.append(given)
    values = [v for v in values if v is not None]
    return bool(values) and all(
        v.type == "implicit_object_creation_expression" and _is_mock(typed, part)
        or v.type == "object_creation_expression" and _is_mock(v.child_by_field_name("type"), part)
        for v in values
    )


def _is_mock(typed: Node | None, part: reach._Part) -> bool:
    """Whether a type is spelled ``Mock<…>`` or ``Moq.Mock<…>``."""
    name, arguments = part.spelled(typed)
    return name in (("Mock",), ("Moq", "Mock")) and bool(arguments)


def _may_name(mention: Node, local: Node | None, part: reach._Part) -> bool:
    """Whether an identifier of the mock's name may be the mock: ``local``'s
    declaration, or a member of the class when that is ``None``."""
    above = mention.parent
    if above.type in ("variable_declarator", "property_declaration") and above.child_by_field_name("name") == mention or above.type == "name_colon":
        return False
    if above.type == "member_access_expression" and above.child_by_field_name("name") == mention:
        return local is None
    bound = reach._bound(mention, part)
    return bound is None if local is None else bound is not None and bound.start_byte == local.start_byte


def _kept(name: Node, part: reach._Part) -> Node | bool | None:
    """What a mention of the mock does with it: the value a plain assignment
    gives it, ``None`` for a call of Moq's own members, ``False`` for anything
    that may hand it on."""
    target = name
    if name.parent.type == "member_access_expression" and name.parent.child_by_field_name("name") == name:
        target = name.parent
        if part.tx(target.child_by_field_name("expression")) != "this":
            return False
    above = target.parent
    if above.type == "assignment_expression" and above.child_by_field_name("left") == target:
        end = above.parent
        alone = end.type == "expression_statement" or end.type == "arrow_expression_clause" and end.parent.type == "constructor_declaration"
        return above.child_by_field_name("right") if alone and part.tx(above.child_by_field_name("operator") or above.children[1]) == "=" else False
    if above.type != "member_access_expression" or above.child_by_field_name("expression") != target:
        return False
    member = re.sub(r"\s*<.*", "", part.tx(above.child_by_field_name("name")), flags=re.S)
    if member in _PROPERTIES:
        return None
    call = above.parent
    if call.type != "invocation_expression" or call.child_by_field_name("function") != above:
        return False
    return None if member in _METHODS or member in _RETURN_MOCK and call.parent.type == "expression_statement" else False
