"""Laravel Pennant's route middleware, ``EnsureFeaturesAreActive::using('k')``.

It answers 400 unless every feature named is active. Served ``true`` the flag
lets every request through, so its key leaves the call, and a call left with no
feature leaves the route or group::

    Route::middleware(EnsureFeaturesAreActive::using('k'))->group(fn);  // Route::group([], fn);
    Route::get('/a', A::class)->middleware(['auth', EnsureFeaturesAreActive::using('k')]);
                                                                        // ->middleware(['auth'])

Served ``false`` the routes under it are the removed feature. Which of them to
delete, with the controllers and links they are for, is not decided here: the
line stays and is named as a route gate (:data:`cross_file_keys.ROUTE_GATE`), as is one standing
in a shape this cannot take apart (a variable, a condition, ``withoutMiddleware``)
and one spelled in a string (``'features:k'``, by an alias the checkout maps).

A feature class goes only when no gate can still ask for it, and that is not
judged by the forms known here: every mention of the middleware in the checkout
has to be one of a few forms that provably name other flags
(:meth:`_File._judge`). Any other mention keeps the class (:func:`keep_classes`).
A checkout that never spells the middleware has no gates.

The key is the string itself, or a feature class, constant or enum case the
cross-file resolution proved to hold it (:func:`cross_file_php.written_key`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import cross_file_php as cp
from flag_cleanup import key_const, mock_stubs, syntax

_ROUTE = frozenset({"illuminate\\support\\facades\\route", "route"})
#: What a route chain may start with, so ``Route::middleware(G)->x()`` may
#: become ``Route::x()``. ``group`` too, given its attributes.
_STARTS = frozenset(
    {
        "as", "controller", "domain", "middleware", "name", "namespace", "prefix", "scopebindings",
        "withoutscopedbindings", "withoutmiddleware", "get", "post", "put", "patch", "delete", "options",
        "any", "match", "resource", "resources", "apiresource", "apiresources", "group",
    }
)

#: Registrations: they return the route, whose ``middleware()`` adds to a list.
#: On a group or resource not yet registered the next call replaces the last.
_VERBS = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "any", "match", "view", "redirect", "permanentredirect", "fallback"}
)

Edit = tuple[int, int, bytes]


def _others(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _without(element: Node) -> Edit | None:
    """The cut taking ``element`` out of its list, or None beside a comment."""
    around = element.parent.named_children
    if any(c.type == "comment" for c in around):
        return None
    at = next(i for i, c in enumerate(around) if c.id == element.id)
    if at + 1 < len(around):
        return element.start_byte, around[at + 1].start_byte, b""
    if at:
        return around[at - 1].end_byte, element.end_byte, b""
    return element.start_byte, element.end_byte, b""


#: The middleware's class name, wherever it is spelled. PHP folds its case.
_NAME = "EnsureFeaturesAreActive"
_SPELLED = re.compile(_NAME, re.IGNORECASE)
_BLADE_COMMENT = re.compile(r"\{\{--.*?--\}\}", re.DOTALL)
_QUALIFIED = frozenset({"namespace_name", "qualified_name", "relative_name"})
#: Where a ``name`` in the parent's ``name`` field is no class.
_MEMBERS = frozenset(
    {
        "member_call_expression", "nullsafe_member_call_expression", "member_access_expression",
        "nullsafe_member_access_expression", "scoped_call_expression", "method_declaration",
    }
)


#: How a mention of the middleware is judged.
_OTHER, _GATE, _UNREAD = "other", "gate", "unread"
#: A feature's name in a closed list. No ``%s``, ``{id}`` or empty part, which
#: something may still fill in.
_FEATURE = re.compile(r"\\*\w[\w.\\/-]*")
_PENNANT_CLASS = re.compile(rf"\\*Laravel\\Pennant\\Middleware\\{_NAME}(?::(.*))?", re.IGNORECASE | re.DOTALL)


class _Constants:
    """The string a class constant or a string enum's case holds, wherever the
    checkout declares it."""

    def __init__(self, repo_dir: str):
        self.repo_dir = repo_dir
        self.known: dict[str, dict[str, set[str | None]]] = {}

    def value(self, owner: str, name: str) -> str | None:
        """``owner`` fully qualified and lowercased. None unless every
        declaration of it in the checkout gives ``name`` the one literal."""
        if owner not in self.known:
            self.known[owner] = self._declared(owner)
        values = self.known[owner].get(name, {None})
        return next(iter(values)) if len(values) == 1 else None

    def _declared(self, owner: str) -> dict[str, set[str | None]]:
        short = owner.split("\\")[-1]
        spelled = re.compile(rf"\b(?:class|enum|interface|trait)\s+{re.escape(short)}\b", re.IGNORECASE)
        found: list[dict[str, str | None]] = []
        for path in xk.mention_files(self.repo_dir, (), exclude=(), also=spelled):
            if not path.lower().endswith(cp.PHP_EXTENSIONS):
                continue
            text = xk._searchable_text(Path(path), [])
            if text is None or spelled.search(text) is None:
                continue
            file = _File(text, "", frozenset())
            if file.root.has_error:
                return {}
            for declared in xk.walk(file.root):
                if declared.type in _CLASSES and file._class_around(declared) == owner:
                    found.append(self._values(declared))
        names = {name for each in found for name in each}
        return {name: {each.get(name) for each in found} for name in names}

    @staticmethod
    def _values(declared: Node) -> dict[str, str | None]:
        values: dict[str, str | None] = {}
        body = declared.child_by_field_name("body")
        for member in body.named_children if body is not None else ():
            elements = member.named_children if member.type == "const_declaration" else [member]
            for each in elements:
                if each.type not in ("const_element", "enum_case"):
                    continue
                parts = _others(each)
                name = next(c for c in parts if c.type == "name")
                text = cp._string_text(parts[-1])
                values[cp._text(name)] = text[0] if text is not None and text[1] else None
        return values


#: What holds a value as it is written.
_HOLDERS = frozenset(
    {
        "argument", "array_element_initializer", "assignment_expression", "return_statement", "const_element",
        "property_element",
    }
)
#: Calls that say where a middleware stands among others, not on a route.
_ORDERS = frozenset({"addpersistentmiddleware", "prependtoprioritylist", "appendtoprioritylist", "priority"})
#: The HTTP kernel's properties mapping aliases to middleware.
_KERNEL = frozenset({"middlewareAliases", "routeMiddleware"})
_SCHEMA = frozenset({"illuminate\\support\\facades\\schema", "schema"})


def _called(argument: Node | None) -> str:
    """The function or method ``argument`` is given to, lowercased."""
    call = argument.parent.parent if argument is not None and argument.type == "argument" else None
    name = call.child_by_field_name("name") or call.child_by_field_name("function") if call is not None else None
    return cp._text(name).lower() if name is not None else ""


_CLASSES = ("class_declaration", "interface_declaration", "trait_declaration", "enum_declaration")


class _File:
    def __init__(
        self, source: str, flag_key: str, texts: frozenset[str], classes: frozenset[str] = frozenset(),
        constants: _Constants | None = None, test: bool = False,
    ):
        self.data = source.encode("utf-8")
        self.root = syntax._parse(source, "php")
        self.sections = cp._sections(self.root)
        self.imports = cp._imports(self.root)
        self.flag_key = flag_key
        self.texts = texts
        #: The feature classes of the flag, fully qualified and lowercased.
        self.classes = classes
        self.elsewhere = constants
        self.test = test
        self.constants = {
            (self._class_around(c.declaration), c.name)
            for c in key_const.key_consts(self.root, self.data, "php", flag_key)
        }

    def _class_around(self, node: Node) -> str | None:
        while node is not None and node.type not in _CLASSES:
            if node.type == "anonymous_class":
                return f"@{node.id}"
            node = node.parent
        name = node.child_by_field_name("name") if node is not None else None
        section = cp._section_at(self.sections, node.start_byte) if node is not None else None
        return cp._join(section.namespace, [cp._text(name)]).lower() if name is not None and section is not None else None

    def _owner(self, scope: Node) -> str | None:
        """The class ``scope`` names, or None when it cannot be told."""
        if scope.type == "relative_scope":
            return self._class_around(scope) if cp._text(scope).lower() == "self" else None
        return cp._resolve_class(self.sections, self.imports, scope) if scope.type in cp._CLASS_NAMES else None

    def _class_text(self, value: Node) -> str | None:
        """The class ``X::class`` names."""
        if value.type != "class_constant_access_expression" or len(value.named_children) != 2:
            return None
        return self._owner(value.named_children[0]) if cp._text(value.named_children[1]).lower() == "class" else None

    def _lists_flag(self, names: str) -> bool:
        """Whether ``names``, what stands after ``features:``, holds the flag.
        ``using('a,b')`` joins into the same text."""
        each = [part.strip() for part in names.split(",")]
        return self.flag_key in each or any(part.lstrip("\\").lower() in self.classes for part in each)

    def _names_flag(self, argument: Node) -> bool:
        if argument.type != "argument" or not argument.named_children:
            return False
        value = argument.named_children[-1]  # after its name, if it has one
        if value.type in cp._STRINGS:
            text = cp._string_text(value)
            return text is not None and text[1] and self._lists_flag(text[0])
        if cp._text(value) in self.texts or self._class_text(value) in self.classes:
            return True
        if value.type == "name":
            return (None, cp._text(value)) in self.constants
        if value.type != "class_constant_access_expression" or len(value.named_children) != 2:
            return False
        owner = self._owner(value.named_children[0])
        return owner is not None and (owner, cp._text(value.named_children[1])) in self.constants

    def _judge_argument(self, argument: Node) -> str:
        """Whether an argument of ``using(…)`` names the flag, another one, or
        cannot be told: a literal, ``X::class``, ``Z::K``, ``Z::K->value``."""
        if self._names_flag(argument):
            return _GATE
        if argument.type != "argument" or len(argument.named_children) != 1:
            return _UNREAD
        value = argument.named_children[0]
        if value.type in ("string", "encapsed_string"):
            text = cp._string_text(value)
            return _OTHER if text is not None and text[1] else _UNREAD
        if self._class_text(value) is not None:
            return _OTHER
        if value.type == "member_access_expression" and cp._text(value.child_by_field_name("name")) == "value":
            value = value.child_by_field_name("object")
        if value.type != "class_constant_access_expression" or len(value.named_children) != 2 or self.elsewhere is None:
            return _UNREAD
        owner = self._owner(value.named_children[0])
        text = self.elsewhere.value(owner, cp._text(value.named_children[1])) if owner is not None else None
        if text is None:
            return _UNREAD
        return _GATE if self._lists_flag(text) else _OTHER

    def _judge_list(self, names: str) -> str:
        """The same of ``names``, a list as it stands after ``features:``."""
        if self._lists_flag(names):
            return _GATE
        return _OTHER if all(_FEATURE.fullmatch(part.strip()) for part in names.split(",")) else _UNREAD

    def _is_class_name(self, name: Node) -> bool:
        """Whether a ``name`` node can stand for a class: no variable's, no member's."""
        parent = name.parent
        if parent.type == "variable_name":
            return False
        if parent.type == "class_constant_access_expression":
            return parent.named_children[0].id == name.id
        named = parent.child_by_field_name("name") if parent.type in _MEMBERS else None
        return named is None or named.id != name.id

    def mentions(self) -> list[tuple[int, Node]]:
        """``(byte, node)`` wherever the file spells the middleware's class,
        under its name or one it is imported as. Not in a comment."""
        aliases = {
            i.alias.lower() for i in self.imports if i.aliased and i.target.split("\\")[-1].lower() == _NAME.lower()
        }
        spelled = re.compile("|".join([_NAME, *(rf"\b{re.escape(a)}\b" for a in sorted(aliases))]).encode(), re.IGNORECASE)
        found = []
        for hit in spelled.finditer(self.data):
            node = self.root.descendant_for_byte_range(hit.start(), hit.end())
            if node is None or node.type == "comment":
                continue
            original = hit.group().lower() == _NAME.lower().encode()
            if node.type == "name":
                if node.end_byte - node.start_byte != len(hit.group()) or not self._is_class_name(node):
                    continue
                top = node
                while top.parent.type in _QUALIFIED:
                    top = top.parent
                if not original and top.start_byte != node.start_byte:
                    continue  # an import's alias is the first part of a name
            elif not original and node.type != "text":
                continue
            found.append((hit.start(), node))
        return found

    def judged(self, closed: frozenset[str] = frozenset()) -> list[tuple[int, str]]:
        """``(byte, how it is judged)`` for each mention of the middleware.
        ``closed``: the aliases all of whose spellings can be read."""
        return [(at, _UNREAD if self.root.has_error else self._judge(node, closed)) for at, node in self.mentions()]

    def _judge(self, node: Node, closed: frozenset[str]) -> str:
        """Whether this mention asks for the flag, cannot, or may: the forms
        listed here are the only ones that cannot."""
        if node.type in ("string_content", "string", "encapsed_string"):
            value = node.parent if node.type == "string_content" else node
            text = cp._string_text(value) if value.type in ("string", "encapsed_string") else None
            named = _PENNANT_CLASS.fullmatch(text[0]) if text is not None and text[1] else None
            if named is None:
                return _UNREAD
            if named.group(1) is not None:
                return self._judge_list(named.group(1)) if self._stands_alone(value) else _UNREAD
            return _OTHER if self._alias(value) in closed else _UNREAD
        if node.type != "name":
            return _UNREAD
        above = node.parent
        while above is not None and above.type in (*_QUALIFIED, "namespace_use_clause", "namespace_use_group"):
            above = above.parent
        if above is None:
            return _UNREAD
        if above.type == "namespace_use_declaration":
            return _OTHER
        if above.type == "scoped_call_expression":
            return self._judge_call(above, node)
        if above.type != "class_constant_access_expression" or cp._text(above.named_children[-1]).lower() != "class":
            return _UNREAD
        joined = above.parent
        if joined.type == "binary_expression":
            left, right = joined.child_by_field_name("left"), joined.child_by_field_name("right")
            text = cp._string_text(right) if right.type in ("string", "encapsed_string") else None
            if left.id != above.id or text is None or not text[1] or not text[0].startswith(":"):
                return _UNREAD
            dot = cp._text(joined.child_by_field_name("operator")) == "."
            return self._judge_list(text[0][1:]) if dot and self._stands_alone(joined) else _UNREAD
        if self._alias(above) in closed:
            return _OTHER
        holder = joined
        listed = holder.type == "array_element_initializer" and len(holder.named_children) == 1
        if listed:
            holder = holder.parent.parent
        handed = _called(holder)
        if handed in _ORDERS:
            return _OTHER
        # A test that takes the middleware off asks for nothing.
        return _OTHER if self.test and not listed and handed == "withoutmiddleware" else _UNREAD

    def _judge_call(self, call: Node, node: Node) -> str:
        scope, name = call.child_by_field_name("scope"), call.child_by_field_name("name")
        arguments = call.child_by_field_name("arguments")
        if scope is None or arguments is None or not scope.start_byte <= node.start_byte < scope.end_byte:
            return _UNREAD
        if cp._text(name).lower() == "wheninactive":
            return _OTHER  # what a closed gate answers, whichever it is
        if cp._text(name).lower() != "using":
            return _UNREAD
        each = {self._judge_argument(a) for a in _others(arguments)}
        return next((how for how in (_UNREAD, _GATE) if how in each), _OTHER)

    @staticmethod
    def _stands_alone(value: Node) -> bool:
        """Whether nothing is joined to ``value`` where it stands, and no plain
        function (``implode``, ``str_replace``) is handed it."""
        holder = value.parent
        if holder.type not in _HOLDERS or holder.named_children[-1].id != value.id:
            return False
        while holder is not None and not holder.type.endswith("_statement"):
            if holder.type == "function_call_expression":
                return False
            holder = holder.parent
        return True

    def _alias(self, value: Node) -> str | None:
        """The alias ``value``, the middleware's class, is registered under."""
        key = self._alias_key(value)
        text = cp._string_text(key) if key is not None else None
        return text[0] if text is not None and text[1] and text[0] else None

    @staticmethod
    def _alias_key(value: Node) -> Node | None:
        """The key of ``value`` where Laravel takes aliases: ``alias([…])``, the
        kernel's property, ``aliasMiddleware('beta', …)``. Any other array may
        hold the class for something that puts a feature behind it."""
        holder = value.parent
        if holder.type == "array_element_initializer":
            if len(holder.named_children) != 2 or holder.named_children[1].id != value.id:
                return None
            given = holder.parent.parent
            kernel = given.type == "property_element" and cp._text(given.named_children[0]).lstrip("$") in _KERNEL
            mapped = _called(given) == "alias" and given.parent.parent.type == "member_call_expression"
            return holder.named_children[0] if kernel or mapped else None
        given = _others(holder.parent) if _called(holder) == "aliasmiddleware" else []
        if len(given) != 2 or given[1].id != holder.id or any(a.type != "argument" or len(a.named_children) != 1 for a in given):
            return None
        return given[0].named_children[0]

    def registrations(self) -> dict[int, str]:
        """The aliases the file maps to the class, ``'beta' => X::class`` or
        ``aliasMiddleware('beta', X::class)``, by the byte of the key."""
        found = {}
        for _at, node in self.mentions():
            value = node
            while value.type in (*_QUALIFIED, "name", "string_content") and value.parent is not None:
                value = value.parent
            if value.type not in ("string", "encapsed_string") and (
                value.type != "class_constant_access_expression" or cp._text(value.named_children[-1]).lower() != "class"
            ):
                continue
            alias = self._alias(value)
            if alias is not None:
                found[self._alias_key(value).start_byte] = alias
        return found

    def _no_middleware(self, word: Node) -> bool:
        """Whether a string that is an alias's bare name is something else: an
        array's key, or a table (Pennant's own is named ``features``)."""
        holder = word.parent
        if holder.type == "array_element_initializer" and len(holder.named_children) == 2:
            key = holder.named_children[0]
            return key.id == word.id or cp._string_text(key) == ("table", True)
        call = holder.parent.parent if holder.type == "argument" else None
        scope = call.child_by_field_name("scope") if call is not None and call.type == "scoped_call_expression" else None
        return scope is not None and self._owner(scope) in _SCHEMA

    def spellings(self, aliases: frozenset[str]) -> list[tuple[int, str, str]]:
        """``(byte, alias, how it is judged)`` wherever a string spells one of
        ``aliases`` as a middleware: ``'beta:a,b'`` is judged by its list. The
        alias alone, or with something joined to it, may ask for any flag."""
        keys = self.registrations()
        found = []
        for node in xk.walk(self.root):
            if node.type == "text":
                for alias in aliases:
                    for hit in re.finditer(rf"""(['"]){re.escape(alias)}(?:\1|:((?:(?!\1)[^\n])*)\1)""", cp._text(node)):
                        read = hit.group(2) is not None and not self.root.has_error
                        how = self._judge_list(hit.group(2)) if read else _UNREAD
                        found.append((node.start_byte + len(cp._text(node)[: hit.start()].encode()), alias, how))
                continue
            if node.type not in cp._STRINGS or node.start_byte in keys:
                continue
            text = cp._string_text(node)
            for part in text[0].split("|") if text is not None else ():
                alias, colon, names = part.partition(":")
                if alias not in aliases or not colon and part != alias:
                    continue
                if part == text[0] == alias and text[1] and self._no_middleware(node):
                    continue
                read = colon and text[1] and self._stands_alone(node) and not self.root.has_error
                found.append((node.start_byte, alias, self._judge_list(names) if read else _UNREAD))
        return found

    def gates(self) -> list[tuple[Node, Node]]:
        """``(using call, its argument naming the flag)``, in order."""
        found = []
        for call in xk.walk(self.root):
            if cp.is_route_gate(call, self.sections, self.imports):
                arguments = call.child_by_field_name("arguments")
                found += [(call, a) for a in arguments.named_children if self._names_flag(a)]
        return sorted(found, key=lambda g: g[1].start_byte)

    def _is_route(self, scope: Node | None) -> bool:
        return (
            scope is not None
            and scope.type in cp._CLASS_NAMES
            and cp._resolve_class(self.sections, self.imports, scope) in _ROUTE
        )

    def edits(self, call: Node, argument: Node) -> list[Edit] | None:
        """What drops the flag from the gate, or None for a shape not known."""
        given = _others(argument.parent)
        value = argument.named_children[0]
        if any(a.type != "argument" or len(a.named_children) != 1 or a.named_children[0].type == "variadic_unpacking" for a in given):
            return None  # named or spread
        if value.type not in cp._STRINGS and cp._text(value) not in self.texts:
            return None  # a constant of this file
        if len(_others(argument.parent)) > 1:
            cut = _without(argument)
            return [cut] if cut is not None else None
        holder = call.parent
        if holder is None:
            return None
        if holder.type == "argument" and len(holder.named_children) == 1:
            return self._from_call(holder)
        if holder.type != "array_element_initializer":
            return None
        array = holder.parent
        if len(holder.named_children) == 2:
            key = cp._string_text(holder.named_children[0]) if holder.named_children[0].type in cp._STRINGS else None
            cut = _without(holder) if key == ("middleware", True) else None
            return [cut] if cut is not None else None
        role = array.parent
        if role is None or array.type != "array_creation_expression":
            return None
        if role.type == "argument" and len(role.named_children) == 1:
            if self._middleware_call(role) is None:
                return None
            if len(_others(array)) == 1:
                return self._from_call(role)
        elif not self._middleware_list(array, role):
            return None
        cut = _without(holder)
        return [cut] if cut is not None else None

    @staticmethod
    def _middleware_list(array: Node, role: Node) -> bool:
        """``'middleware' => [...]``, or what a ``middleware()`` method returns."""
        if role.type == "array_element_initializer" and len(role.named_children) == 2:
            key = role.named_children[0]
            return (
                role.named_children[1].id == array.id
                and key.type in cp._STRINGS
                and cp._string_text(key) == ("middleware", True)
            )
        if role.type != "return_statement":
            return False
        body = role.parent
        method = body.parent if body is not None else None
        name = method.child_by_field_name("name") if method is not None and method.type == "method_declaration" else None
        return name is not None and cp._text(name).lower() == "middleware"

    @staticmethod
    def _middleware_call(argument: Node) -> Node | None:
        call = argument.parent.parent if argument.parent is not None else None
        name = call.child_by_field_name("name") if call is not None else None
        if name is None or call.type not in ("member_call_expression", "scoped_call_expression"):
            return None
        return call if cp._text(name).lower() == "middleware" else None

    def _from_call(self, argument: Node) -> list[Edit] | None:
        """``argument`` out of ``middleware(…)``, or that call out of its chain."""
        call = self._middleware_call(argument)
        if call is None:
            return None
        if len(_others(argument.parent)) > 1:
            cut = _without(argument)
            return [cut] if cut is not None else None
        if any(n.type == "comment" for n in (*call.children, *argument.parent.children)):
            return None
        if call.type == "member_call_expression":
            start = call.child_by_field_name("object")
            here, before = start, set()
            while here is not None:
                name = here.child_by_field_name("name") if here.type in ("member_call_expression", "scoped_call_expression") else None
                before.add(cp._text(name).lower() if name is not None else "")
                if here.type != "member_call_expression":
                    break
                here = here.child_by_field_name("object")
            if "middleware" in before and not before & _VERBS:
                return None  # without this call the earlier one would count
            if here is not None and here.type == "scoped_call_expression" and self._is_route(here.child_by_field_name("scope")):
                return [(start.end_byte, call.end_byte, b"")]
            statement = call.parent
            if (
                cp._text(start) == "$this"
                and statement is not None
                and statement.type == "expression_statement"
                and statement.parent.type == "compound_statement"
            ):
                return [self._line(statement)]
            return None
        chained = call.parent
        after = chained.child_by_field_name("object") if chained is not None and chained.type == "member_call_expression" else None
        following = chained.child_by_field_name("name") if after is not None else None
        if (
            after is None
            or after.id != call.id
            or not self._is_route(call.child_by_field_name("scope"))
            or following is None
            or following.type != "name"
            or cp._text(following).lower() not in _STARTS
            or any(n.type == "comment" for n in chained.children)
        ):
            return None
        edits: list[Edit] = [(call.child_by_field_name("name").start_byte, following.start_byte, b"")]
        if cp._text(following).lower() == "group":
            # The registrar's `group($routes)`; the facade's takes attributes first.
            given = cp._arguments(chained)
            if len(given) != 1 or given[0] is None:
                return None
            edits.append((given[0].start_byte, given[0].start_byte, b"[], "))
        return edits

    def _line(self, node: Node) -> Edit:
        """``node`` with its whole line, when it stands alone on it."""
        start = self.data.rfind(b"\n", 0, node.start_byte) + 1
        end = self.data.find(b"\n", node.end_byte)
        end = len(self.data) if end < 0 else end + 1
        if self.data[start:node.start_byte].strip() or self.data[node.end_byte:end].strip():
            return node.start_byte, node.end_byte, b""
        return start, end, b""

    def unused_import(self, names: set[str]) -> Edit | None:
        """A ``use`` line importing one of ``names`` that nothing else spells."""
        for use in xk.walk(self.root):
            if use.type != "namespace_use_declaration":
                continue
            clauses = use.named_children
            if len(clauses) != 1 or clauses[0].type != "namespace_use_clause":
                continue
            bound = re.findall(r"\w+", cp._text(clauses[0]))[-1]
            if bound.lower() not in names:
                continue
            rest = (self.data[: use.start_byte] + self.data[use.end_byte :]).decode("utf-8")
            if re.search(rf"\b{re.escape(bound)}\b", rest, re.IGNORECASE) is None:
                return self._line(use)
        return None


def _applied(data: bytes, edits: list[Edit]) -> str:
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8")


def drop(source: str, flag_key: str, texts: frozenset[str] = frozenset()) -> str:
    """``source`` without the flag in each gate whose shape is known."""
    names: set[str] = set()
    skipped = 0
    while True:
        file = _File(source, flag_key, texts)
        gates = file.gates()[skipped:]
        if file.root.has_error or not gates:
            break
        call, argument = gates[0]
        edits = file.edits(call, argument)
        if edits is None:
            skipped += 1
            continue
        names |= {w.lower() for n in (call.child_by_field_name("scope"), argument) for w in re.findall(r"\w+", cp._text(n))}
        source = _applied(file.data, edits)
    while names and (cut := _File(source, flag_key, texts).unused_import(names)) is not None:
        source = _applied(source.encode("utf-8"), [cut])
    return source


#: The middleware named in a string by its class.
_CLASS_NAME = r"\\*Laravel\\+Pennant\\+Middleware\\+EnsureFeaturesAreActive"
_USING = re.compile(rf"{_NAME}\s*::\s*using\s*\(([^()]*)\)", re.IGNORECASE)
_QUOTED = r"""(['"]){0}:((?:(?!\1)[^\n])*)\1"""

#: ``(path, line, text)``
Row = tuple[str, int, str]


def _in_text(file: _File, source: str, aliases: frozenset[str]) -> list[int]:
    """Where ``source``'s text names the flag to the middleware: ``'features:k'``,
    ``EnsureFeaturesAreActive::class . ':k'``, or ``using('k')`` in a view."""
    names = "|".join([*(re.escape(a) for a in sorted(aliases)), _CLASS_NAME])
    classes = "|".join([_NAME, *(re.escape(i.alias) for i in file.imports if i.aliased and i.target.lower() == cp._ROUTE_GATE)])
    found = [
        hit.start()
        for pattern in (_QUOTED.format(f"(?:{names})"), rf"\b(?:{classes})\s*::\s*class\s*\.\s*" + _QUOTED.format(""))
        for hit in re.finditer(pattern, source, re.IGNORECASE)
        if file._lists_flag(hit.group(2))
    ]
    key = re.compile(rf"""(['"]){re.escape(file.flag_key)}\1""")
    return found + [hit.start() for hit in _USING.finditer(source) if key.search(hit.group(1))]


@dataclass(frozen=True)
class Staying:
    """What of the middleware stays in the checkout."""

    #: Each line that names the flag to it.
    gates: tuple[Row, ...] = ()
    #: Each other mention that may ask for it.
    unread: tuple[Row, ...] = ()


def _without_blade_comments(path: str, source: str) -> str:
    if not path.lower().endswith(".blade.php"):
        return source
    return _BLADE_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), source)


def _rows(
    path: str, source: str, file: _File, aliases: frozenset[str], closed: frozenset[str]
) -> tuple[list[Row], list[Row]]:
    comments = [(n.start_byte, n.end_byte) for n in xk.walk(file.root) if n.type == "comment"]
    named = {argument.start_point[0] for _call, argument in file.gates()}
    for at in _in_text(file, source, aliases):
        byte = len(source[:at].encode("utf-8"))
        if not any(a <= byte < b for a, b in comments):
            named.add(source.count("\n", 0, at))
    judged = [(file.data.count(b"\n", 0, at), how) for at, how in file.judged(closed)]
    judged += [(file.data.count(b"\n", 0, at), how) for at, _alias, how in file.spellings(aliases) if how == _GATE]
    named |= {line for line, how in judged if how == _GATE}
    unread = {line for line, how in judged if how == _UNREAD} - named
    written = source.split("\n")
    return tuple([(path, line + 1, written[line].strip()) for line in sorted(lines)] for lines in (named, unread))


def feature_classes(resolution: xk.Resolution) -> frozenset[str]:
    """The flag's feature classes, fully qualified and lowercased."""
    return frozenset(
        cp._join(d.module, [d.name]).lower() for d in resolution.declarations if d.kind == xk.FEATURE_CLASS
    )


def staying(
    repo_dir: str,
    flag_key: str,
    key_texts: Mapping[str, frozenset[str]],
    contents: Mapping[str, str],
    classes: frozenset[str] = frozenset(),
) -> Staying:
    """The middleware's lines in the checkout. ``key_texts`` and ``contents``
    (a text not yet on disk) by resolved path."""
    texts: dict[str, str] = {}

    def read(pattern: re.Pattern[str]) -> None:
        for path in (*xk.mention_files(repo_dir, (), exclude=(), also=pattern), *contents):
            if path in texts or not path.lower().endswith(cp.PHP_EXTENSIONS) or cp.vendored(Path(path)):
                continue
            text = contents[path] if path in contents else xk._searchable_text(Path(path), [])
            if text is not None and pattern.search(text):
                texts[path] = _without_blade_comments(path, text)

    from flag_cleanup.piranha_runner import _php_test_file

    constants = _Constants(repo_dir)
    files: dict[str, _File] = {}

    def parse() -> None:
        for path, text in texts.items():
            if path not in files:
                files[path] = _File(
                    text, flag_key, key_texts.get(path, frozenset()), classes, constants, _php_test_file(path, repo_dir)
                )

    read(_SPELLED)
    parse()
    if not any(file.mentions() for file in files.values()):
        return Staying()
    aliases = frozenset(alias for file in files.values() for alias in file.registrations().values())
    if aliases:
        read(re.compile(rf"""['"|](?:{"|".join(re.escape(a) for a in sorted(aliases))})['":|{{$]"""))
        parse()
    closed = aliases - {
        alias for file in files.values() for _at, alias, how in file.spellings(aliases) if how == _UNREAD
    }
    gates: list[Row] = []
    unread: list[Row] = []
    for path, file in sorted(files.items()):
        named, other = _rows(path, texts[path], file, aliases, closed)
        gates += named
        unread += other
    return Staying(tuple(gates), tuple(unread))


@dataclass
class Prepass(mock_stubs.Prepass):
    """Drops the gates of a flag served ``true`` before the engine runs, so a
    feature class only they named is judged without them. The gate reads the
    flag: dropping one is a fold of its own."""

    removed_a_read: bool = False

    def apply(self, paths: list[str]) -> None:
        for path in dict.fromkeys(paths):
            if cp.vendored(Path(path).resolve()):
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            if "ensurefeaturesareactive" not in source.lower():
                continue
            after = drop(source, self.flag_key, self.key_texts.get(path, frozenset()))
            if after == source:
                continue
            key = os.path.abspath(path)
            self.spelled[key], self.originals[key], self.edited[key] = path, source, after
            self.removed_a_read = True
            mock_stubs._write_exact(path, after)

    def withdraw(self, paths) -> None:
        super().withdraw(paths)
        self.removed_a_read = bool(self.originals)


def keep_classes(resolution: xk.Resolution, left: Staying) -> xk.Resolution:
    """``resolution`` with no feature class to delete while a gate stays that
    asks for the flag, or may: without the class Pennant asks for a feature
    nothing defines, and the page opens or closes on what is stored. The
    mentions that may ask for it are listed when they kept a class, and beside
    a known gate on one: taking that gate out is then not the end of it."""
    if not left.gates and not left.unread:
        return resolution
    classes = {d.path for d in resolution.declarations if d.kind == xk.FEATURE_CLASS}
    told = classes & resolution.deletable or classes and left.gates
    rows = () if not told else tuple(xk.Refusal(p, n, xk.ROUTE_GATE_UNREAD, t) for p, n, t in left.unread)
    return replace(
        resolution,
        deletable=resolution.deletable - classes,
        blocked=resolution.blocked | classes,
        refusals=resolution.refusals + rows,
    )


def name_gates(resolution: xk.Resolution, judged: Staying, left: Staying) -> xk.Resolution:
    """``resolution`` listing each gate that stays (``left``, in the text the
    run leaves) as one, in place of what was refused on its line, or on that
    of a mention :func:`keep_classes` listed
    (``judged``, in the text the resolution read)."""
    unread = tuple(r for r in resolution.refusals if r.reason == xk.ROUTE_GATE_UNREAD)
    if not left.gates and not unread:
        return resolution
    lines = {(path, line) for path, line, _text in (*judged.gates, *(judged.unread if unread else ()))}
    rest = tuple(
        r for r in resolution.refusals
        if r.entry or (str(Path(r.path).resolve()), r.line) not in lines or r.reason == xk.ROUTE_GATE_UNREAD
    )
    named = tuple(xk.Refusal(path, line, xk.ROUTE_GATE, text) for path, line, text in left.gates)
    return replace(resolution, refusals=rest + named)
