"""Whether a configured accessor reads the key of a Java or Kotlin enum entry it is handed WHOLE.

``isFeatureEnabled(FeatureFlag.NEW_CHECKOUT)`` reads a flag through an
accessor that takes the enum itself and reads its key inside. The key-const
resolution proves that ``FeatureFlag.NEW_CHECKOUT`` is the entry holding this
flag's key. This module answers the rest: does every function the call can
reach read that key, and only that key, off the entry?

The proof is a WHITELIST over every repository declaration of the accessor's
name whose first parameter can take the entry (the enum's type, or a
repository type above it). Each one must pass on its own; one that reads the
key never vouches for another. A declaration passes when:

* it has a body in which the parameter appears only as

  - a read of the entry's proven key (``flag.key``, ``flag.key()``,
    ``flag.getKey()``),
  - the whole argument of a call that provably reaches only repository
    declarations: an unqualified call, a call on ``this``, or a call on a
    name declared with a repository type. Every repository declaration of
    the callee's name that can take the entry at that position is then judged
    by this same rule, to a depth of :data:`_DEPTH`; a cycle refuses.

  and at least one of those is a key read or such a call. Anything else
  refuses, a comparison included (``flag == X``, ``when (flag)``, ``switch``):
  testing identity lets one entry bypass the key read. So do a scope function
  or lambda that captures it (``with(flag) { name }``, ``listOf(flag)``), a
  library call, any other member (``name``, ``ordinal``, a second key-like
  property), interpolation, a copy, a method reference;
* or it has no body (an interface or abstract method), so its
  implementations, which share its name, are the ones judged. An interface
  that a lambda or method reference can implement (a Java interface with one
  abstract method, any Kotlin interface with one abstract function and no
  abstract property, a Kotlin ``fun interface``) refuses: those
  implementations cannot be found by name.

A Kotlin default argument that mentions the entry's parameter refuses, on the
accessor and on every callee judged, body-less ones included (an override
inherits its base's defaults): it is code run with the entry outside the body
the whitelist walks. A call reaches only the overloads that can take its
number of arguments, so a forward to another arity of the same name is judged
as a callee, not refused as a cycle.

A Kotlin function renamed for Java by ``@JvmName("<name>")`` is a declaration
of that name too. A declaration whose first parameter could take anything
(``Any``, ``Object``, ``Enum<*>``, a type parameter, a vararg, a type the
repository does not declare), a file mentioning a name the proof needs that
does not parse, and an enum with a supertype outside the repository each
refuse.

A Kotlin call ``accessor(x)`` can also invoke a VALUE of that name: a
function-typed property, parameter or local, or an object with an ``invoke``
operator. So for a Kotlin caller nothing else in the repository may be
spelled with the accessor's name: no property, parameter, local, lambda
parameter, class or object, callable reference or other value use, renaming
import to it, import of it from a package that declares no top-level ``fun``
of that name, and no Java field or zero-parameter ``get<Accessor>()``. A
library value of that name reached through an implicit receiver is the
residue. Java cannot call a value, so a Java caller skips this check.

The entry holds that flag's key in its first constructor argument or in a
property named ``key`` or ``flagName``
(:attr:`~flag_cleanup.cross_file_keys.KeyDeclaration.whole_key`).
"""

from __future__ import annotations

import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, syntax

#: Simple type names an enum entry can never be passed as.
_CLOSED = frozenset(
    {
        "String", "CharSequence", "Int", "Long", "Short", "Byte", "Char", "Boolean", "Double",
        "Float", "Integer", "Character", "Number", "UInt", "ULong", "List", "MutableList", "Set",
        "MutableSet", "Map", "MutableMap", "Collection", "Iterable", "Array", "Sequence", "Pair",
        "Triple", "boolean", "int", "long", "short", "byte", "char", "double", "float",
    }
)

_UNKNOWN = "?"

#: How deep a chain of repository calls handing the entry on is followed.
_DEPTH = 6

_JVM_NAME = re.compile(r'@(?:kotlin\.jvm\.)?JvmName\s*\(\s*"([^"\\]+)"\s*\)')


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _plain(node: Node) -> str:
    return _text(node).strip("`")


# --- one callable declaration -------------------------------------------------


@dataclass(eq=False)
class _Callable:
    """One function or method declaration, as the proof needs it."""

    language: str  # "kt" | "java"
    #: The names a caller in each language reaches it by.
    kotlin_name: str | None
    java_name: str | None
    #: (name, simple type or :data:`_UNKNOWN`) per parameter.
    parameters: tuple[tuple[str, str], ...]
    body: Node | None
    #: Simple names of the types it is a member of, innermost first (empty
    #: when top-level or local). An anonymous object or class counts as a
    #: type no rule can see through.
    enclosing: tuple[str, ...]
    #: Inside an anonymous object, a local scope or a lambda.
    anonymous: bool
    top_level: bool
    package: str
    #: Declared without a body in an interface a lambda or method reference can implement.
    sam: bool
    node: Node
    #: The file's explicit single imports, by local name (Kotlin) or the
    #: static single imports' class, by member name (Java).
    imports: dict[str, str] = field(default_factory=dict)
    #: The types it is directly a member of: its class, or an anonymous
    #: object's or class's declared supertypes. Empty when top-level or local.
    types: tuple[str, ...] = ()
    #: (file, offset): the same declaration however often it is scanned.
    where: tuple[str, int] = ("", 0)

    def named(self, name: str) -> bool:
        """Whether a caller in either language may reach it by ``name``.

        A Kotlin function renamed by ``@JvmName`` answers to both names, from
        either language: counting it under both only ever adds a declaration
        to judge.
        """
        return name in (self.kotlin_name, self.java_name)


def _kotlin_type_name(node: Node | None) -> str:
    """The simple name a Kotlin type spells, or ``?`` for anything else."""
    if node is None:
        return _UNKNOWN
    if node.type == "nullable_type" and node.named_children:
        return _kotlin_type_name(node.named_children[0])
    if node.type != "user_type":
        return _UNKNOWN
    names = [c for c in node.named_children if c.type == "identifier"]
    return _plain(names[-1]) if names else _UNKNOWN


def _java_type_name(kind: Node | None, generic: set[str]) -> str:
    if kind is not None and kind.type == "scoped_type_identifier":
        kind = [c for c in kind.named_children if c.type == "type_identifier"][-1]
    if kind is not None and kind.type == "generic_type":
        kind = kind.named_children[0] if kind.named_children else None
    if kind is not None and kind.type in ("boolean_type", "integral_type", "floating_point_type"):
        return _text(kind)
    if kind is not None and kind.type == "type_identifier" and _text(kind) not in generic:
        return _text(kind)
    return _UNKNOWN


def _kotlin_keywords(node: Node) -> set[str]:
    return {c.type for c in node.children if not c.is_named}


def _kotlin_is_sam(interface: Node) -> bool:
    """Whether a lambda or method reference can implement this Kotlin interface.

    A ``fun interface`` from Kotlin, and, from Java, any interface with
    exactly one abstract function and no abstract property.
    """
    keywords = _kotlin_keywords(interface)
    if "interface" not in keywords:
        return False
    if "fun" in keywords:
        return True
    body = next((c for c in interface.named_children if c.type == "class_body"), None)
    abstract_funs = 0
    for member in body.named_children if body is not None else ():
        if member.type == "function_declaration" and not any(c.type == "function_body" for c in member.named_children):
            abstract_funs += 1
        elif member.type == "property_declaration" and not any(
            c.type in ("getter", "setter", "property_delegate", "=") for c in member.children
        ):
            return False  # an abstract property: no lambda implements that
    return abstract_funs == 1


def _java_is_sam(interface: Node) -> bool:
    body = interface.child_by_field_name("body")
    abstract = 0
    for member in body.named_children if body is not None else ():
        if member.type != "method_declaration" or member.child_by_field_name("body") is not None:
            continue
        name = member.child_by_field_name("name")
        if name is not None and _text(name) in ("equals", "hashCode", "toString"):
            continue
        abstract += 1
    return abstract == 1


def _kotlin_callables(root: Node, names: set[str], path: str) -> list[_Callable]:
    from flag_cleanup import cross_file_kotlin

    package = cross_file_kotlin._package(root)
    imports: dict[str, str] = {}
    for imp in cross_file_kotlin._imports(root):
        if not imp.star and imp.local is not None:
            imports[imp.local] = imp.target
    found: list[_Callable] = []
    for node in cross_file_kotlin._walk(root):
        if node.type != "function_declaration":
            continue
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        kotlin_name = _plain(name_node)
        modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
        renamed = _JVM_NAME.search(_text(modifiers)) if modifiers is not None else None
        java_name = renamed.group(1) if renamed else kotlin_name
        if kotlin_name not in names and java_name not in names:
            continue
        generic = {
            _text(i)
            for p in node.named_children
            if p.type == "type_parameters"
            for t in p.named_children
            if t.type == "type_parameter"
            for i in t.named_children
            if i.type == "identifier"
        }
        parameters_node = next((c for c in node.named_children if c.type == "function_value_parameters"), None)
        parameters: list[tuple[str, str]] = []
        vararg = False
        for child in parameters_node.named_children if parameters_node is not None else ():
            if child.type == "parameter_modifiers":
                vararg = vararg or "vararg" in _text(child)
                continue
            if child.type != "parameter":
                continue
            ident = next((c for c in child.named_children if c.type == "identifier"), None)
            typed = [c for c in child.named_children if c.type != "identifier"]
            type_name = _kotlin_type_name(typed[0] if typed else None)
            if vararg or type_name in generic:
                type_name = _UNKNOWN
            vararg = False
            parameters.append((_plain(ident) if ident is not None else "", type_name))
        enclosing: list[str] = []
        anonymous = False
        sam = False
        parent = node.parent
        first_type = True
        types: tuple[str, ...] = ()
        while parent is not None:
            if parent.type in ("class_declaration", "object_declaration"):
                ident = next((c for c in parent.named_children if c.type == "identifier"), None)
                enclosing.append(_plain(ident) if ident is not None else _UNKNOWN)
                if first_type:
                    types = (enclosing[-1],)
                    if parent.type == "class_declaration":
                        sam = _kotlin_is_sam(parent)
                first_type = False
            elif parent.type == "companion_object" and first_type:
                first_type = False  # its class's name follows; a companion member is static
                anonymous = anonymous or False
            elif parent.type == "object_literal":
                if first_type:
                    from flag_cleanup import cross_file_kotlin as _k

                    types = tuple(_k._supertypes(parent)) or (_UNKNOWN,)
                anonymous = True
                first_type = False
            elif parent.type in ("function_body", "lambda_literal", "anonymous_function"):
                anonymous = True
            parent = parent.parent
        body = next((c for c in node.named_children if c.type == "function_body"), None)
        found.append(
            _Callable(
                "kt",
                kotlin_name,
                java_name,
                tuple(parameters),
                body,
                tuple(enclosing),
                anonymous,
                node.parent is not None and node.parent.type == "source_file",
                package,
                sam and body is None,
                node,
                imports,
                types if types else ((enclosing[0],) if enclosing else ()),
                (path, node.start_byte),
            )
        )
    return found


def _java_callables(root: Node, names: set[str], path: str) -> list[_Callable]:
    package_node = next((c for c in root.named_children if c.type == "package_declaration"), None)
    package = ""
    if package_node is not None:
        named = [c for c in package_node.named_children if c.type in ("scoped_identifier", "identifier")]
        package = _text(named[0]) if named else ""
    imports: dict[str, str] = {}
    for imp in root.named_children:
        if imp.type == "import_declaration" and "static" in _text(imp) and not _text(imp).rstrip(";").endswith("*"):
            target = _text(imp).removeprefix("import").strip().removeprefix("static").strip().rstrip(";").strip()
            if "." in target:
                owner, member = target.rsplit(".", 1)
                imports[member] = owner.rsplit(".", 1)[-1]
    found: list[_Callable] = []
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type != "method_declaration":
            continue
        name_node = node.child_by_field_name("name")
        if name_node is None or _text(name_node) not in names:
            continue
        generic: set[str] = set()
        type_parameters = node.child_by_field_name("type_parameters")
        if type_parameters is not None:
            for t in type_parameters.named_children:
                generic |= {_text(i) for i in t.named_children if i.type in ("type_identifier", "identifier")}
        params_node = node.child_by_field_name("parameters")
        parameters: list[tuple[str, str]] = []
        for child in params_node.named_children if params_node is not None else ():
            if child.type == "receiver_parameter":
                continue
            if child.type != "formal_parameter":
                parameters.append(("", _UNKNOWN))  # a spread (varargs) parameter
                continue
            ident = child.child_by_field_name("name")
            parameters.append(
                (_text(ident) if ident is not None else "", _java_type_name(child.child_by_field_name("type"), generic))
            )
        enclosing: list[str] = []
        anonymous = False
        sam = False
        first_type = True
        types: tuple[str, ...] = ()
        parent = node.parent
        while parent is not None:
            if parent.type in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
                ident = parent.child_by_field_name("name")
                enclosing.append(_text(ident) if ident is not None else _UNKNOWN)
                if first_type:
                    types = (enclosing[-1],)
                    if parent.type == "interface_declaration":
                        sam = _java_is_sam(parent)
                first_type = False
            elif parent.type == "object_creation_expression":
                if first_type:
                    types = (_java_type_name(parent.child_by_field_name("type"), set()),)
                anonymous = True
                first_type = False
            elif parent.type in ("lambda_expression", "block") and first_type is False:
                pass
            parent = parent.parent
        body = node.child_by_field_name("body")
        found.append(
            _Callable(
                "java",
                _text(name_node),
                _text(name_node),
                tuple(parameters),
                body,
                tuple(enclosing),
                anonymous,
                False,
                package,
                sam and body is None,
                node,
                imports,
                types,
                (path, node.start_byte),
            )
        )
    return found


# --- the repository, per name -------------------------------------------------


@dataclass
class _Scan:
    """Every declaration of the names asked for, and the facts around them."""

    callables: list[_Callable]
    #: Some file spelling one of the names did not parse.
    unparsed: bool = False
    #: Kotlin: a value of the accessor's name (see the module docstring).
    kotlin_value: bool = False
    #: Kotlin packages declaring a top-level ``fun`` of the accessor's name.
    top_level_packages: set[str] = field(default_factory=set)
    #: Kotlin packages an ``import <package>.<accessor>`` names.
    imported_from: set[str] = field(default_factory=set)
    #: The first file that did not parse (see :attr:`unparsed`).
    unparsed_path: str = ""


def _kotlin_value_uses(root: Node, accessor: str, scan: _Scan) -> None:
    """Record, for the accessor's name, anything a Kotlin call could invoke instead of a ``fun``."""
    from flag_cleanup import cross_file_kotlin

    for node in cross_file_kotlin._walk(root):
        if node.type == "import":
            named = node.named_children
            target = cross_file_kotlin._dotted(named[0]) if named else ""
            alias = named[-1] if len(named) > 1 and named[-1].type == "identifier" else None
            if alias is not None and _plain(alias) == accessor:
                scan.kotlin_value = True
            elif alias is None and target.rsplit(".", 1)[-1] == accessor and "." in target:
                scan.imported_from.add(target.rsplit(".", 1)[0])
            continue
        if node.type != "identifier" or _plain(node) != accessor or cross_file_kotlin._in_header(node):
            continue
        parent = node.parent
        if parent is not None and parent.type == "function_declaration":
            if parent.parent is not None and parent.parent.type == "source_file":
                scan.top_level_packages.add(cross_file_kotlin._package(root))
        elif parent is not None and parent.type == "call_expression" and parent.named_children[0].id == node.id:
            pass  # `accessor(x)`
        elif (
            parent is not None
            and parent.type == "navigation_expression"
            and parent.named_children[-1].id == node.id
            and parent.parent is not None
            and parent.parent.type == "call_expression"
            and parent.parent.named_children[0].id == parent.id
        ):
            pass  # `receiver.accessor(x)`
        else:
            scan.kotlin_value = True


def _java_value_uses(root: Node, accessor: str, scan: _Scan) -> None:
    getter = "get" + accessor[:1].upper() + accessor[1:]
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type == "variable_declarator" and node.parent is not None and node.parent.type == "field_declaration":
            name = node.child_by_field_name("name")
            if name is not None and _text(name) == accessor:
                scan.kotlin_value = True  # a Kotlin caller can invoke a field holding a function
        elif node.type == "method_declaration":
            name = node.child_by_field_name("name")
            parameters = node.child_by_field_name("parameters")
            if name is not None and _text(name) == getter and parameters is not None and not parameters.named_children:
                scan.kotlin_value = True  # Kotlin's property `accessor`, which may hold a function


def _declaration_spellings(text: str, names: frozenset[str]) -> list[tuple[int, int]]:
    """Byte spans of ``names`` where source may DECLARE a function or value of one.

    A word that follows ``fun``, ``val``, ``var`` or a ``@JvmName``, or a Java
    return type and precedes a parameter list. Read from the text, so it holds
    however the parse went wrong; any doubt is a span.
    """
    data = text.encode("utf-8")
    alternatives = b"|".join(re.escape(n.encode("utf-8")) for n in sorted(names))
    patterns = (
        rb"\bfun\b[^\n=({]*?`?\b(" + alternatives + rb")\b",
        rb"\bva[lr]\s+(?:[\w.<>?, ]+\.)?`?(" + alternatives + rb")\b",
        rb'@(?:kotlin\.jvm\.)?JvmName\s*\(\s*"(' + alternatives + rb')"',
        rb"[\w>\]]\s+(" + alternatives + rb")\s*\(",
    )
    return sorted({m.span(1) for pattern in patterns for m in re.finditer(pattern, data)})


#: Declarations whose name a :func:`_declaration_spellings` span may be.
_DECLARING = frozenset(
    {"function_declaration", "variable_declaration", "property_declaration", "class_parameter", "parameter", "method_declaration"}
)


def _spellings_parsed(root: Node, text: str, names: frozenset[str]) -> bool:
    """Whether, in a file that did not parse whole, every spelling that may declare one of
    ``names`` is the name of a declaration that itself parsed.

    The grammar fails on some lines it should not (kotlin-ng flags a one-line
    ``class C { fun f(): Boolean = false }``); the rest of the file still parses.
    A declaration hidden inside the error is exactly a spelling no clean node owns.
    """
    for start, end in _declaration_spellings(text, names):
        node = root.descendant_for_byte_range(start, end)
        if node is None or node.type == "ERROR" or node.is_missing:
            return False
        owner = node.parent
        if owner is not None and owner.type in _DECLARING and owner.has_error:
            return False  # a declaration of the name, itself broken
        ancestor = owner
        while ancestor is not None:
            if ancestor.type == "ERROR":
                return False  # swallowed by the error: it may be a declaration
            ancestor = ancestor.parent
    return True


def _scan(repo_dir: str, names: frozenset[str], accessor: str | None, *, tolerant: bool = False) -> _Scan:
    """Every repository declaration of ``names``; with ``accessor``, its Kotlin value facts too.

    A file spelling one of the names that does not parse makes the scan
    :attr:`~_Scan.unparsed`. ``tolerant`` narrows that to a file where a
    spelling that may DECLARE one of them is not a declaration that parsed
    (:func:`_spellings_parsed`); what such a file only calls cannot change
    what a declaration does, and its clean declarations are scanned.

    Memoised per transform, keyed by the names: the run only removes code,
    and declarations of these names are not what it removes.
    """
    memo = source_index.transform_memo("jvm_entry_accessors.scan")
    key = (source_index.checkout_root(repo_dir), names, accessor, tolerant)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import cross_file_kotlin

    word = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
    scan = _Scan([])
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            scan.unparsed = True
            scan.unparsed_path = str(source.path)
            break
        if not word.search(text):
            continue
        java = source.path.suffix == ".java"
        root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
        if root.has_error and not (tolerant and _spellings_parsed(root, text, names)):
            scan.unparsed = True
            scan.unparsed_path = str(source.path)
            break
        where = str(source.path)
        scan.callables.extend(
            _java_callables(root, set(names), where) if java else _kotlin_callables(root, set(names), where)
        )
        if accessor is not None:
            (_java_value_uses if java else _kotlin_value_uses)(root, accessor, scan)
    if memo is not None:
        memo[key] = scan
    return scan


def _closure(repo_dir: str, names: set[str]) -> tuple[frozenset[str], bool]:
    """(these types and every type above them, by simple name; whether all are the repository's)."""
    from flag_cleanup import cross_file_java, cross_file_kotlin

    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    pending = list(names)
    seen: set[str] = set()
    complete = True
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        declared = name in kotlin.aliases or name in kotlin.by_name or name in java.by_name
        if not declared or java.spelled_where_unparsed(name) or kotlin.may_declare_type(name):
            complete = False
        pending.extend(kotlin.aliases.get(name, ()))
        for info in kotlin.by_name.get(name, ()):
            pending.extend(info.supertypes)
        for jinfo in java.by_name.get(name, ()):
            pending.extend(jinfo.supertypes)
    return frozenset(seen), complete


def _enum_closure(repo_dir: str, owner: str, module: str) -> tuple[frozenset[str], bool]:
    """(the enum and every type above it; whether all are the repository's).

    A library supertype (a toggle framework's ``Feature``) makes it incomplete:
    a library method taking it could receive the entry.
    """
    from flag_cleanup import cross_file_java, cross_file_kotlin

    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    direct: set[str] = set()
    for info in kotlin.by_name.get(owner, ()):
        if info.top_level and info.package == module:
            direct.update(info.supertypes)
    for jinfo in java.by_name.get(owner, ()):
        if jinfo.top_level and jinfo.package == module:
            direct.update(jinfo.supertypes)
    above, complete = _closure(repo_dir, direct) if direct else (frozenset(), True)
    return frozenset({owner}) | above, complete


def _declared_type(repo_dir: str, name: str) -> bool:
    from flag_cleanup import cross_file_java, cross_file_kotlin

    return bool(cross_file_kotlin._kotlin_index(repo_dir).by_name.get(name)) or bool(
        cross_file_java._type_index(repo_dir).by_name.get(name)
    )


# --- the judgement ------------------------------------------------------------


@dataclass
class _Proof:
    repo_dir: str
    #: Types the entry is: the enum and everything above it.
    accepting: frozenset[str]
    #: Member spellings that read the entry's key.
    keys: frozenset[str]
    #: Type closures asked for so far, by simple name.
    closures: dict[str, tuple[frozenset[str], bool]] = field(default_factory=dict)
    #: String-key mode: judge test-only declarations too (the calling file is test code).
    tests: bool = False
    #: The enum holding the entry, by simple name, and its package (entry mode only).
    owner: str = ""
    module: str = ""


def _key_names(spellings: frozenset[str]) -> frozenset[str]:
    """Every member spelling, in either language, that reads the entry's key."""
    names: set[str] = set()
    for spelling in spellings:
        name = spelling.removesuffix("()")
        names.add(name)
        if name.startswith("get") and len(name) > 3:
            names.add(name[3].lower() + name[4:])  # Java `getKey()` is Kotlin's `key`
        else:
            names.add("get" + name[:1].upper() + name[1:])  # Kotlin's `key` is Java's `getKey()`
    return frozenset(names)


def _interpolates(body: Node, parameter: str, callable_: "_Callable | None" = None, repo_dir: str | None = None) -> bool:
    """Whether a Kotlin string in ``body`` interpolates ``$parameter`` bare (no node marks it).

    With ``callable_``, a string handed to a call whose value nothing reads (a log line,
    ``logi("read $key")``) does not count: a statement whose value is discarded cannot
    change what the accessor returns."""
    pattern = re.compile(rf"\${re.escape(parameter)}\b")
    stack = [body]
    while stack:
        node = stack.pop()
        if node.type in ("string_literal", "multiline_string_literal"):
            if pattern.search(_text(node)) and not (callable_ is not None and _discarded_argument(node, callable_, repo_dir)):
                return True
            continue
        stack.extend(node.children)
    return False


def _discarded_argument(node: Node, callable_: "_Callable", repo_dir: str | None = None) -> bool:
    """Whether ``node`` (a Kotlin string) is a whole argument of a call whose value nothing reads."""
    argument = node.parent
    if argument is None or argument.type != "value_argument":
        return False
    stack = [node]
    while stack:
        inner = stack.pop()
        if (
            inner.type == "interpolation"
            and repo_dir is not None
            and len(inner.named_children) == 1
            and _log_read_hole(inner.named_children[0], callable_, repo_dir)
        ):
            continue  # an SDK's read of the same key: it changes nothing a read then sees
        if inner.type in ("lambda_literal", "anonymous_function", "call_expression", "assignment"):
            return False  # (a template that runs code of its own may change state)
        stack.extend(inner.named_children)
    arguments = argument.parent
    call = arguments.parent if arguments is not None and arguments.type == "value_arguments" else None
    return (
        call is not None
        and call.type == "call_expression"
        and _result(call, callable_) == "discarded"
        and repo_dir is not None
        and _allowed_statement_call(call, callable_, repo_dir)
    )


def _in_discarded_template(node: Node, callable_: "_Callable", repo_dir: str | None = None) -> bool:
    """Whether ``node`` sits inside a ``${…}`` of a Kotlin string that is a whole argument of a
    call whose value nothing reads."""
    current = node.parent
    while current is not None and current.type not in ("string_literal", "multiline_string_literal"):
        if current.type in ("function_declaration", "lambda_literal", "anonymous_function", "class_body"):
            return False
        current = current.parent
    return current is not None and _discarded_argument(current, callable_, repo_dir)


_REFUSE = "refuse"
_KEY = "key"
#: A key read whose value nothing reads (a log line): neither a refusal nor the read.
_DISCARDED = "discarded"
#: Another member of the entry handed beside its key to a known SDK's typed read
#: (:func:`_sdk_sibling`): neither a refusal nor the read.
_SIBLING = "sibling"


def _within_lambda(node: Node, body: Node, language: str) -> bool:
    lambdas = (
        ("lambda_literal", "anonymous_function", "object_literal")
        if language == "kt"
        else ("lambda_expression", "object_creation_expression", "method_reference")
    )
    parent = node.parent
    while parent is not None and parent.id != body.id:
        if parent.type in lambdas:
            return True
        parent = parent.parent
    return False


def _kotlin_declared_type(name: str, at: Node) -> str | None:
    """The simple type ``name`` is declared with where ``at`` reads it, or None when unknown.

    A parameter of an enclosing function, a constructor property or a property
    of an enclosing class, a local declared before ``at``, or a top-level
    property: each only with an explicit type. A lambda parameter or an
    inferred type is unknown.
    """
    node = at
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("lambda_literal", "anonymous_function"):
            for c in parent.named_children:
                if c.type == "lambda_parameters" and name in {_plain(i) for i in c.named_children if i.type == "variable_declaration" for i in i.named_children if i.type == "identifier"}:
                    return None
        if parent.type == "function_declaration":
            params = next((c for c in parent.named_children if c.type == "function_value_parameters"), None)
            for p in params.named_children if params is not None else ():
                if p.type == "parameter":
                    ident = next((c for c in p.named_children if c.type == "identifier"), None)
                    if ident is not None and _plain(ident) == name:
                        typed = [c for c in p.named_children if c.type != "identifier"]
                        found = _kotlin_type_name(typed[0] if typed else None)
                        return None if found == _UNKNOWN else found
        if parent.type in ("statements", "block", "class_body", "source_file"):
            for sibling in parent.named_children:
                if sibling.type == "property_declaration" and (parent.type != "block" or sibling.start_byte < at.start_byte):
                    var = next((c for c in sibling.named_children if c.type == "variable_declaration"), None)
                    ident = next((c for c in var.named_children if c.type == "identifier"), None) if var else None
                    if ident is not None and _plain(ident) == name:
                        typed = [c for c in var.named_children if c.type != "identifier"]
                        found = _kotlin_type_name(typed[0] if typed else None)
                        return None if found == _UNKNOWN else found
        if parent.type in ("class_declaration",):
            ctor = next((c for c in parent.named_children if c.type == "primary_constructor"), None)
            for p in (c for c in (ctor.named_children if ctor is not None else ()) if c.type == "class_parameters"):
                for cp in p.named_children:
                    ident = next((c for c in cp.named_children if c.type == "identifier"), None)
                    if ident is not None and _plain(ident) == name:
                        typed = [c for c in cp.named_children if c.type in ("user_type", "nullable_type")]
                        found = _kotlin_type_name(typed[0] if typed else None)
                        return None if found == _UNKNOWN else found
        if parent.type in ("class_declaration", "object_declaration", "object_literal", "companion_object") and any(
            c.type == "delegation_specifiers" for c in parent.named_children
        ):
            return None  # a supertype's member of that name would win over anything further out
        node = parent
    return None


def _kotlin_member_type(name: str, at: Node) -> str | None:
    """The declared type of property ``name`` of the class around ``at``, or None.

    Only the innermost class or object, its constructor properties and its
    body's properties: ``this.x`` names nothing else (an inherited ``x`` is
    unknown here).
    """
    node = at.parent
    while node is not None and node.type not in ("class_declaration", "object_declaration", "object_literal"):
        node = node.parent
    if node is None or node.type == "object_literal":
        return None
    ctor = next((c for c in node.named_children if c.type == "primary_constructor"), None)
    for params in (c for c in (ctor.named_children if ctor is not None else ()) if c.type == "class_parameters"):
        for parameter in params.named_children:
            ident = next((c for c in parameter.named_children if c.type == "identifier"), None)
            if ident is not None and _plain(ident) == name:
                typed = [c for c in parameter.named_children if c.type in ("user_type", "nullable_type")]
                found = _kotlin_type_name(typed[0] if typed else None)
                return None if found == _UNKNOWN else found
    body = next((c for c in node.named_children if c.type == "class_body"), None)
    for member in body.named_children if body is not None else ():
        if member.type != "property_declaration":
            continue
        var = next((c for c in member.named_children if c.type == "variable_declaration"), None)
        ident = next((c for c in var.named_children if c.type == "identifier"), None) if var else None
        if ident is not None and _plain(ident) == name:
            typed = [c for c in var.named_children if c.type != "identifier"]
            found = _kotlin_type_name(typed[0] if typed else None)
            return None if found == _UNKNOWN else found
    return None


def _java_declared_type(name: str, at: Node) -> str | None:
    node = at
    while node.parent is not None:
        parent = node.parent
        if parent.type == "lambda_expression":
            params = parent.child_by_field_name("parameters")
            if params is not None and name in _text(params):
                return None
        if parent.type in ("method_declaration", "constructor_declaration"):
            params = parent.child_by_field_name("parameters")
            for p in params.named_children if params is not None else ():
                ident = p.child_by_field_name("name")
                if ident is not None and _text(ident) == name:
                    found = _java_type_name(p.child_by_field_name("type"), set())
                    return None if found == _UNKNOWN else found
        if parent.type == "block":
            for sibling in parent.named_children:
                if sibling.type == "local_variable_declaration" and sibling.start_byte < at.start_byte:
                    for d in sibling.named_children:
                        ident = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                        if ident is not None and _text(ident) == name:
                            found = _java_type_name(sibling.child_by_field_name("type"), set())
                            return None if found == _UNKNOWN else found
        if parent.type in ("class_body", "interface_body", "enum_body"):
            for sibling in parent.named_children:
                if sibling.type == "field_declaration":
                    for d in sibling.named_children:
                        ident = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                        if ident is not None and _text(ident) == name:
                            found = _java_type_name(sibling.child_by_field_name("type"), set())
                            return None if found == _UNKNOWN else found
            owner = parent.parent
            if owner is not None and (
                owner.type == "object_creation_expression"
                or owner.child_by_field_name("superclass") is not None
                or owner.child_by_field_name("interfaces") is not None
                or any(c.type in ("superclass", "super_interfaces", "extends_interfaces") for c in owner.named_children)
            ):
                return None  # an inherited field of that name would win over anything further out
        node = parent
    return None


def _call_site(node: Node, language: str) -> tuple[str, str | None, int, Node] | None:
    """(callee name, receiver kind or type, position, call) when ``node`` is a whole call argument.

    The receiver is ``""`` for an unqualified call, ``"this"`` for one on
    ``this``, a simple type name for one on a name declared with that type (or
    on a type name itself), and None when nothing here can tell.
    """
    parent = node.parent
    if language == "kt":
        if parent is None or parent.type != "value_argument" or [c.id for c in parent.named_children] != [node.id]:
            return None
        arguments = parent.parent
        call = arguments.parent if arguments is not None else None
        if call is None or call.type != "call_expression" or not call.named_children:
            return None
        first_arguments = next((c for c in call.named_children if c.type == "value_arguments"), None)
        if first_arguments is None or first_arguments.id != arguments.id:
            return None  # an argument of a call inside the callee expression
        position = [c.id for c in arguments.named_children if c.type == "value_argument"].index(parent.id)
        callee = call.named_children[0]
        if callee.type == "identifier":
            return _plain(callee), "", position, call
        if callee.type == "navigation_expression" and len(callee.named_children) == 2:
            operator = "".join(c.type for c in callee.children if not c.is_named)
            receiver, member = callee.named_children
            if operator != "." or member.type != "identifier":
                return _plain(member) if member.type == "identifier" else "", None, position, call
            if receiver.type == "this_expression":
                return _plain(member), "this", position, call
            if receiver.type == "identifier":
                declared = _kotlin_declared_type(_plain(receiver), call)
                return _plain(member), declared if declared is not None else ("@" + _plain(receiver)), position, call
            if (
                receiver.type == "navigation_expression"
                and len(receiver.named_children) == 2
                and receiver.named_children[0].type == "this_expression"
                and receiver.named_children[1].type == "identifier"
                and "".join(c.type for c in receiver.children if not c.is_named) == "."
            ):
                # `this.property.name(…)`: the property's declared type, in the class itself.
                return _plain(member), _kotlin_member_type(_plain(receiver.named_children[1]), call), position, call
            return _plain(member), None, position, call
        return None
    if parent is None or parent.type != "argument_list":
        return None
    call = parent.parent
    if call is None or call.type != "method_invocation":
        return None
    name = call.child_by_field_name("name")
    position = [c.id for c in parent.named_children].index(node.id)
    obj = call.child_by_field_name("object")
    if name is None:
        return None
    if obj is None:
        return _text(name), "", position, call
    if obj.type == "this":
        return _text(name), "this", position, call
    if obj.type == "identifier":
        declared = _java_declared_type(_text(obj), call)
        return _text(name), declared if declared is not None else ("@" + _text(obj)), position, call
    if obj.type == "field_access" and obj.child_by_field_name("object") is not None and obj.child_by_field_name("object").type == "this":
        field_name = obj.child_by_field_name("field")
        declared = _java_declared_type(_text(field_name), call) if field_name is not None else None
        return _text(name), declared, position, call
    return _text(name), None, position, call


def _takes_at(proof: _Proof, callable_: _Callable, position: int) -> bool:
    return position < len(callable_.parameters) and callable_.parameters[position][1] in proof.accepting


def _member_declared(proof: _Proof, callees: _Scan, types: frozenset[str], name: str, position: int) -> bool:
    """Whether one of ``types`` declares a member ``name`` taking the entry at ``position``."""
    return any(
        c.named(name) and not c.anonymous and c.types and c.types[0] in types and _takes_at(proof, c, position)
        for c in callees.callables
    )


@dataclass(frozen=True)
class _Target:
    """What a call can run: members of a type (and its subtypes' overrides), or top-level functions."""

    #: The static type the member is looked up on, or None for a top-level call.
    receiver: str | None
    #: For a top-level Kotlin call, the package whose ``fun`` it is.
    package: str = ""


def _target(
    proof: _Proof, callees: _Scan, caller: _Callable, name: str, receiver: str | None, position: int
) -> _Target | None:
    """What a call ``[receiver.]name(…)`` from ``caller`` runs, when it is provably the repository's."""
    if receiver is None:
        return None
    if receiver.startswith("@"):
        # Not a name declared here: a type named so (a static or object call).
        receiver = receiver[1:]
        if not _declared_type(proof.repo_dir, receiver):
            return None
    if receiver in ("", "this"):
        if caller.anonymous:
            return None  # a lambda, a local scope or an anonymous object: its receivers are unknown
        if caller.types:
            types, complete = _closure_of(proof, caller.types[0])
            if not complete:
                return None  # a library supertype may declare `name`
            if _member_declared(proof, callees, types, name, position):
                return _Target(caller.types[0])
        if receiver == "this":
            return None
        if caller.language == "kt":
            # A top-level `fun` of this package, or imported by name.
            imported = caller.imports.get(name)
            if imported is not None and (imported.rsplit(".", 1)[-1] != name or "." not in imported):
                return None  # a renaming import
            home = imported.rsplit(".", 1)[0] if imported is not None else caller.package
            if any(c.named(name) and c.top_level and c.package == home and _takes_at(proof, c, position) for c in callees.callables):
                return _Target(None, home)
            return None
        owner = caller.imports.get(name)  # `import static pkg.Owner.name`
        if owner is None:
            return None
        types, complete = _closure_of(proof, owner)
        return _Target(owner) if complete and _member_declared(proof, callees, types, name, position) else None
    types, complete = _closure_of(proof, receiver)
    if not complete or not _member_declared(proof, callees, types, name, position):
        return None
    return _Target(receiver)


def _closure_of(proof: _Proof, name: str) -> tuple[frozenset[str], bool]:
    cached = proof.closures.get(name)
    if cached is None:
        cached = proof.closures[name] = _closure(proof.repo_dir, {name})
    return cached


def _reached(proof: _Proof, callees: _Scan, target: _Target, name: str, position: int) -> list[_Callable]:
    """Every repository declaration the call may run: the member on the receiver's
    type, its supertypes and every subtype overriding it (an anonymous object
    or class included), or the top-level functions of that package."""
    if target.receiver is None:
        return [c for c in callees.callables if c.named(name) and c.top_level and c.package == target.package]
    above, _ = _closure_of(proof, target.receiver)
    found = []
    for c in callees.callables:
        if not c.named(name) or not c.types:
            continue
        if any(t in above or target.receiver in _closure_of(proof, t)[0] for t in c.types):
            found.append(c)
    return found


def _argument_count(call: Node, language: str) -> int:
    """How many arguments a call passes (a Kotlin trailing lambda counts as one)."""
    if language == "kt":
        arguments = next((c for c in call.named_children if c.type == "value_arguments"), None)
        listed = len([c for c in arguments.named_children if c.type == "value_argument"]) if arguments else 0
        return listed + sum(1 for c in call.named_children if c.type == "annotated_lambda")
    arguments = call.child_by_field_name("arguments")
    return len(arguments.named_children) if arguments is not None else 0


def _default_mentions(callable_: _Callable, parameter: str) -> bool:
    """Whether a Kotlin default argument of ``callable_`` mentions the entry's parameter.

    A default value is code that runs with the entry in scope, outside the
    body the whitelist walks (``forced: Boolean = flag == X``, ``id: String =
    flag.name``), so any mention there refuses. Checked on a body-less
    declaration too: an override inherits its base's defaults. Java has no
    default arguments; an overload forwarding the entry is a call, judged like
    any other.
    """
    if callable_.language != "kt":
        return False
    parameters = next((c for c in callable_.node.named_children if c.type == "function_value_parameters"), None)
    for child in parameters.named_children if parameters is not None else ():
        if child.type in ("parameter", "parameter_modifiers", "line_comment", "block_comment"):
            continue  # a parameter's own name and type, or its modifiers
        stack = [child]
        while stack:
            node = stack.pop()
            if node.type == "identifier" and _plain(node) == parameter:
                return True
            stack.extend(node.named_children)
    return False


def _judge(
    proof: _Proof, scan: _Scan, callable_: _Callable, position: int, depth: int, stack: tuple[tuple[str, int], ...]
) -> bool:
    """Whether ``callable_``, handed the entry at ``position``, reads its key and nothing else of it."""
    if callable_.where in stack or depth > _DEPTH:
        return False
    parameter = callable_.parameters[position][0]
    if not parameter:
        return False
    if _default_mentions(callable_, parameter):
        return False
    if _defaults_refusal(callable_, proof.repo_dir) is not None:
        return False  # a default the call leaves out runs code, whatever it does with the entry
    if callable_.body is None:
        return not callable_.sam
    if callable_.language == "kt" and _interpolates(callable_.body, parameter):
        return False
    texts = {f"{parameter}.{k}" for k in proof.keys} | {f"{parameter}.{k}()" for k in proof.keys}
    with _same_key(callable_, frozenset(texts), proof, parameter):
        return _judge_body(proof, scan, callable_, parameter, depth, stack)


def _judge_body(
    proof: _Proof, scan: _Scan, callable_: _Callable, parameter: str, depth: int, stack: tuple[tuple[str, int], ...]
) -> bool:
    selected = _selector(proof, callable_, parameter, depth, stack) if callable_.language == "kt" else None
    if selected is not None:
        return selected
    if _body_refusal(callable_, proof.repo_dir, returns_read=True, depth=depth) is not None:
        return False  # a statement beside the read may change what it returns
    verdicts: list[str] = []
    walk = [callable_.body]
    while walk:
        node = walk.pop()
        walk.extend(node.named_children)
        if node.type != "identifier" or (_plain(node) if callable_.language == "kt" else _text(node)) != parameter:
            continue
        if callable_.language == "kt" and _in_discarded_template(node, callable_, proof.repo_dir):
            verdicts.append(_DISCARDED)  # inside a log line's template: its value is never read
            continue
        verdict = _use(proof, scan, callable_, node, depth, stack + (callable_.where,))
        if verdict == _REFUSE:
            return False
        verdicts.append(verdict)
    return _KEY in verdicts


def _use(
    proof: _Proof, scan: _Scan, callable_: _Callable, node: Node, depth: int, stack: tuple[tuple[str, int], ...]
) -> str:
    """How one mention of the entry's parameter is used (see the module docstring)."""
    language = callable_.language
    if _within_lambda(node, callable_.body, language):
        return _REFUSE
    parent = node.parent
    if parent is None:
        return _REFUSE
    if language == "kt":
        if parent.type == "navigation_expression" and parent.named_children[0].id == node.id:
            operator = "".join(c.type for c in parent.children if not c.is_named)
            member = parent.named_children[-1] if len(parent.named_children) == 2 else None
            if operator not in (".", "?.") or member is None or member.type != "identifier":
                return _REFUSE
            called = parent.parent is not None and parent.parent.type == "call_expression"
            if _plain(member) in proof.keys:
                if called:
                    arguments = next((c for c in parent.parent.named_children if c.type == "value_arguments"), None)
                    if arguments is None or arguments.named_children or len(parent.parent.named_children) != 2:
                        return _REFUSE
                return _key_read(proof, callable_, parent.parent if called else parent, depth, stack)
            if called:
                arguments = next((c for c in parent.parent.named_children if c.type == "value_arguments"), None)
                if arguments is None or arguments.named_children or len(parent.parent.named_children) != 2:
                    return _REFUSE
            return _SIBLING if _sdk_sibling(proof, callable_, parent.parent if called else parent, node) else _REFUSE
    else:
        if parent.type == "field_access" and parent.child_by_field_name("object") == node:
            field_node = parent.child_by_field_name("field")
            if field_node is not None and _text(field_node) in proof.keys:
                return _key_read(proof, callable_, parent, depth, stack)
            return _SIBLING if _sdk_sibling(proof, callable_, parent, node) else _REFUSE
        if parent.type == "method_invocation" and parent.child_by_field_name("object") == node:
            method = parent.child_by_field_name("name")
            arguments = parent.child_by_field_name("arguments")
            if method is not None and _text(method) in proof.keys and arguments is not None and not arguments.named_children:
                return _key_read(proof, callable_, parent, depth, stack)
            if arguments is not None and not arguments.named_children:
                return _SIBLING if _sdk_sibling(proof, callable_, parent, node) else _REFUSE
            return _REFUSE
    site = _call_site(node, language)
    if site is None:
        return _REFUSE
    name, receiver, position, call = site
    if not name:
        return _REFUSE
    arity = _argument_count(call, language)
    callees = _scan(proof.repo_dir, frozenset({name}), None)
    if callees.unparsed:
        return _REFUSE
    target = _target(proof, callees, callable_, name, receiver, position)
    if target is None:
        return _REFUSE
    # Overloads that cannot take this many arguments are not what the call
    # runs: a Java method called from Java takes exactly its count, anything
    # else at least as many (the rest may have defaults, or `@JvmOverloads`).
    # One with a parameter of unknown type may be a vararg and is always kept.
    # A forward to a same-named overload of another arity is then not a cycle.
    reached = [
        c
        for c in _reached(proof, callees, target, name, position)
        if position < len(c.parameters)
        and (
            any(kind == _UNKNOWN for _name, kind in c.parameters)
            or (len(c.parameters) == arity if c.language == "java" and language == "java" else len(c.parameters) >= arity)
        )
    ]
    judged = False
    for callee in reached:
        kind = callee.parameters[position][1]
        if kind in proof.accepting:
            if not _judge(proof, callees, callee, position, depth + 1, stack):
                return _REFUSE
            judged = True
        elif kind in _CLOSED or (kind != _UNKNOWN and _declared_type(proof.repo_dir, kind)):
            continue  # the entry cannot be passed to it
        else:
            return _REFUSE
    return _KEY if judged else _REFUSE


# --- a String key handed to an accessor ---------------------------------------
#
# ``isEnabled("new-checkout")`` folds to the served value of ``new-checkout``
# only if every function the call can reach reads THAT key. A repository
# declaration that builds another key from it (``"android_" + key``), or
# decides by the key itself (``when (key)``, ``key == "x"``), returns
# something else. The same question is asked of the key an entry hands over
# (``flag.key``), once the entry proof has found it.

#: Simple type names a String argument can be passed as.
_STRING_HOLDERS = frozenset(
    {"String", "CharSequence", "Any", "Object", "Comparable", "Serializable", "Constable", "ConstantDesc", _UNKNOWN}
)

#: Literal argument node types: a call handed one beside the key tests the key
#: against it (``startsWith(key, "x")``) rather than reading it.
_STRING_LITERALS = frozenset(
    {"string_literal", "multiline_string_literal", "character_literal", "text_block"}
)


@dataclass(frozen=True)
class KeyFinding:
    """Why one repository declaration does not hand its key, untouched, to a read."""

    path: str
    line: int
    #: What the declaration does with the key, as a predicate: "compares the key (`==`)".
    why: str


#: Kotlin Multiplatform targets whose ``<target>Test`` source set only tests compile.
_KMP_TARGETS = (
    "jvm", "js", "wasm", "wasmJs", "wasmWasi", "android", "androidNativeArm32", "androidNativeArm64",
    "androidNativeX86", "androidNativeX64", "ios", "iosArm64", "iosX64", "iosSimulatorArm64", "macos",
    "macosArm64", "macosX64", "tvos", "tvosArm64", "tvosX64", "tvosSimulatorArm64", "watchos", "watchosArm32",
    "watchosArm64", "watchosX64", "watchosSimulatorArm64", "watchosDeviceArm64", "linux", "linuxX64",
    "linuxArm64", "mingw", "mingwX64", "native", "apple", "desktop", "common",
)
#: A Gradle or Maven source set that only tests compile. An explicit list: a production flavour
#: or build type may end in ``Test`` (``src/internalTest/``).
_TEST_SETS = frozenset(
    {"test", "androidTest", "testFixtures", "androidUnitTest", "androidInstrumentedTest"}
    | {target + "Test" for target in _KMP_TARGETS}
)
_TEST_SOURCE_SET = re.compile(r"(?:\A|/)src/(" + "|".join(sorted(_TEST_SETS)) + r")/")
#: A top-level test directory of a layout without source sets.
_TEST_ROOT = re.compile(r"\Atests?/")


def is_test_path(path: str, repo_dir: str) -> bool:
    """Whether a Kotlin or Java file is test code: in a test source set, or under a top-level
    ``test/`` or ``tests/`` of a checkout with no ``src/`` source sets on that path.

    A ``fixtures`` package in the main source set is production code.
    """
    try:
        relative = Path(path).resolve().relative_to(Path(source_index.checkout_root(repo_dir)).resolve()).as_posix()
    except ValueError:
        return False
    if _TEST_SOURCE_SET.search(relative):
        return True
    return "/src/" not in "/" + relative and _TEST_ROOT.search(relative) is not None


def _test_support(path: str, repo_dir: str, proof: "_Proof | None" = None) -> bool:
    """Whether a declaration at ``path`` is left out: test code, unless the caller is test code too."""
    if proof is not None and proof.tests:
        return False
    return is_test_path(path, repo_dir)


def _holds_string(repo_dir: str, kind: str) -> bool:
    """Whether a parameter of type ``kind`` can be handed a String."""
    if kind in _STRING_HOLDERS:
        return True
    from flag_cleanup import cross_file_kotlin

    if kind in cross_file_kotlin._kotlin_index(repo_dir).aliases:
        above, complete = _closure(repo_dir, {kind})
        return not complete or bool(above & _STRING_HOLDERS)
    return False


def _string_proof(repo_dir: str, tests: bool = False) -> _Proof:
    """A proof whose ``accepting`` types are those a String can be passed as."""
    return _Proof(repo_dir, _STRING_HOLDERS, frozenset(), tests=tests)


def _finding(callable_: _Callable, why: str) -> KeyFinding:
    return KeyFinding(callable_.where[0], callable_.node.start_point[0] + 1, why)


def _parenthesised(node: Node) -> Node:
    while node.parent is not None and node.parent.type == "parenthesized_expression":
        node = node.parent
    return node


def _operator(node: Node) -> str:
    return " ".join(_text(c) for c in node.children if not c.is_named)


def _kotlin_literal(node: Node) -> bool:
    return node.type in ("boolean_literal", "null_literal") or (node.type == "identifier" and _text(node) in ("true", "false", "null"))


def _kotlin_prefixed(node: Node) -> bool:
    """Whether a Kotlin call or index really sits under a prefix operator.

    The grammar binds ``!remote.getBoolean(key)`` as ``(!remote).getBoolean(key)``:
    the operator lands on the innermost receiver, so it is looked for there.
    """
    while node.type in ("call_expression", "navigation_expression", "index_expression") and node.named_children:
        node = node.named_children[0]
    return node.type == "unary_expression" and bool(node.children) and not node.children[0].is_named


def _result(node: Node, callable_: _Callable, repo_dir: str | None = None) -> str | None:
    """``"result"`` when ``node`` is what ``callable_`` returns, ``"discarded"`` when it is
    an expression statement whose value nothing reads, else None.

    Looked through: parentheses, ``!!``, a cast, a literal ``?:`` fallback and
    ``== true``, none of which turns one key's value into another's.
    """
    language = callable_.language
    if language == "kt" and _kotlin_prefixed(node):
        return None
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("parenthesized_expression", "cast_expression", "as_expression"):
            node = parent
        elif language == "kt" and parent.type == "unary_expression" and _operator(parent) == "!!":
            node = parent
        elif (
            language == "kt"
            and parent.type == "binary_expression"
            and len(parent.named_children) == 2
            and parent.named_children[0].id == node.id
            and (
                (_operator(parent) == "?:" and _kotlin_literal(parent.named_children[1]))
                or (_operator(parent) == "==" and _text(parent.named_children[1]) == "true")
            )
        ):
            node = parent
        else:
            break
    parent = node.parent
    if parent is None:
        return None
    if language == "kt":
        if parent.id == (callable_.body.id if callable_.body is not None else -1):
            return "result"  # an expression body
        if parent.type == "return_expression":
            return "result"
        if parent.type == "property_declaration" and _returned_val(parent, callable_, repo_dir):
            return "result"  # `val v = read; …; return v`
        if parent.type == "block" and parent.parent is not None and callable_.body is not None and parent.parent.id == callable_.body.id:
            return "discarded"
        return None
    if parent.type == "return_statement":
        return "result"
    if parent.type == "expression_statement":
        return "discarded"
    return None


def _returned_val(declaration: Node, callable_: _Callable, repo_dir: str | None = None) -> bool:
    """Whether a Kotlin ``val v = …`` in the function's own block is what it returns: the body
    is that block, its only ``return`` is its last statement and returns ``v`` bare, and
    nothing in it is a lambda or local function that could return instead. A ``val`` is
    never reassigned, and a name cannot be redeclared in the scope that declares it."""
    body = callable_.body
    block = body.named_children[0] if body is not None and body.type == "function_body" and len(body.named_children) == 1 else None
    if block is None or block.type != "block" or declaration.parent is None or declaration.parent.id != block.id:
        return False
    if "val" not in {c.type for c in declaration.children} or "by" in {c.type for c in declaration.children}:
        return False
    names = [c for c in declaration.named_children if c.type == "variable_declaration"]
    ident = next((c for c in names[0].named_children if c.type == "identifier"), None) if len(names) == 1 else None
    if ident is None:
        return False
    statements = [c for c in block.named_children if c.type not in ("line_comment", "block_comment")]
    if len(statements) == 1 and statements[0].type == "statements":
        statements = [c for c in statements[0].named_children if c.type not in ("line_comment", "block_comment")]
    last = statements[-1] if statements else None
    if last is None or last.type != "return_expression" or len(last.named_children) != 1:
        return False
    value = last.named_children[0]
    if value.type != "identifier" or _plain(value) != _plain(ident):
        return False
    template = re.compile(rf"\${re.escape(_plain(ident))}\b")
    stack = list(block.named_children)
    while stack:
        node = stack.pop()
        if node.type in ("lambda_literal", "anonymous_function", "function_declaration", "jump_expression") or (
            node.type == "return_expression" and node.id != last.id
        ):
            return False
        if node.type in ("string_literal", "multiline_string_literal") and template.search(_text(node)):
            if repo_dir is not None and _discarded_argument(node, callable_, repo_dir):
                continue  # the whole argument of a log line: its value reaches nothing
            return False  # a bare `$enabled` template is a read no node marks
        if (
            node.type == "identifier"
            and _plain(node) == _plain(ident)
            and node.id not in (ident.id, value.id)
        ):
            return False  # read elsewhere too (`require(enabled)`, `if (!enabled) throw …`)
        stack.extend(node.named_children)
    return True


def _describe(node: Node, language: str) -> str:
    """What a use of the key that is not a whole call argument does with it, as a clause."""
    parent = node.parent
    kind = parent.type if parent is not None else ""
    if kind == "binary_expression":
        op = _operator(parent)
        if op == "+":
            return "builds another string from the key (`+`)"
        if op in ("==", "!=", "===", "!==", "<", ">", "<=", ">=", "in", "!in"):
            return f"compares the key (`{op}`)"
        return f"uses the key as an operand of `{op}`"
    if kind in ("when_subject", "switch_expression", "switch_statement", "switch_block_statement_group", "switch_label"):
        return "branches on the key (`when`)" if language == "kt" else "branches on the key (`switch`)"
    if kind in ("interpolation", "string_literal", "multiline_string_literal", "template_expression"):
        return "interpolates the key into a string"
    if language == "kt" and kind == "navigation_expression" and parent.named_children[0].id == node.id:
        member = _plain(parent.named_children[-1])
        called = parent.parent is not None and parent.parent.type == "call_expression"
        return f"calls `{member}` on the key" if called else f"reads `{member}` of the key"
    if language == "java" and kind == "method_invocation" and parent.child_by_field_name("object") == node:
        name = parent.child_by_field_name("name")
        return f"calls `{_text(name) if name is not None else '?'}` on the key"
    if language == "java" and kind == "field_access" and parent.child_by_field_name("object") == node:
        return "reads a field of the key"
    if kind in ("variable_declaration", "property_declaration", "variable_declarator", "assignment", "assignment_expression"):
        return "binds the key to another name"
    if kind in ("index_expression", "array_access"):
        return "indexes into the key"
    if kind in ("value_argument", "argument_list", "value_arguments"):
        return "hands the key to a call this cannot follow (a named or spread argument, or a constructor)"
    return f"uses the key in a `{kind}`" if kind else "uses the key where this cannot follow"


def _arguments(call: Node, language: str) -> list[Node]:
    if language == "kt":
        arguments = next((c for c in call.named_children if c.type == "value_arguments"), None)
        return [
            c.named_children[-1]
            for c in (arguments.named_children if arguments is not None else ())
            if c.type == "value_argument" and c.named_children
        ]
    arguments = call.child_by_field_name("arguments")
    return list(arguments.named_children) if arguments is not None else []


#: Instance methods that test a string rather than read a value under it.
_PREDICATES = frozenset(
    {"equals", "equalsIgnoreCase", "startsWith", "endsWith", "matches", "isEmpty", "isBlank", "isNullOrEmpty",
     "isNullOrBlank", "contentEquals", "regionMatches"}
)

#: Argument node types that are a boolean, number or null literal.
_PLAIN_LITERALS = frozenset(
    {"boolean_literal", "null_literal", "integer_literal", "long_literal", "real_literal", "hex_literal",
     "bin_literal", "unsigned_literal", "true", "false", "decimal_integer_literal", "hex_integer_literal",
     "octal_integer_literal", "binary_integer_literal", "decimal_floating_point_literal", "hex_floating_point_literal"}
)


def _plain_literal(node: Node) -> bool:
    if node.type in _PLAIN_LITERALS:
        return True
    if node.type == "identifier" and _text(node) in ("true", "false", "null"):
        return True  # kotlin-ng spells these as identifiers
    if node.type in ("unary_expression", "prefix_expression") and node.named_children:
        return _text(node).lstrip().startswith("-") and _plain_literal(node.named_children[-1])
    return False


def _receiver_node(call: Node, language: str) -> Node | None:
    """The receiver expression of a member call, or None for an unqualified call."""
    if language == "kt":
        callee = call.named_children[0] if call.named_children else None
        if callee is not None and callee.type == "navigation_expression" and len(callee.named_children) == 2:
            return callee.named_children[0]
        return None
    return call.child_by_field_name("object")


#: Library types whose methods test or hold strings rather than read a flag under one.
_STDLIB_TYPES = frozenset(
    {"String", "CharSequence", "Regex", "Pattern", "Matcher", "TextUtils", "StringUtils", "Objects", "Strings",
     "Array", "Iterable", "Sequence", "Any", "Object", "Comparable", "Optional"}
)
_COLLECTION_SUFFIX = re.compile(r"(?:Set|List|Map|Collection|Array|Multimap|Multiset|Table)\Z")
#: Calls that build a collection, a pattern or a string holder: a receiver they initialise is no object to read from.
_STDLIB_FACTORIES = frozenset(
    {"setOf", "listOf", "mapOf", "arrayOf", "mutableSetOf", "mutableListOf", "mutableMapOf", "hashSetOf",
     "hashMapOf", "linkedSetOf", "linkedMapOf", "sortedSetOf", "sortedMapOf", "arrayListOf", "emptySet",
     "emptyList", "emptyMap", "setOfNotNull", "listOfNotNull", "buildSet", "buildList", "buildMap", "Regex",
     "toRegex", "compile", "asList", "of", "copyOf", "toSet", "toList", "toMap", "lazy"}
)


@dataclass(frozen=True)
class _Binding:
    """A name resolved to its declaration in scope: a parameter, a local, or a property of the
    enclosing class or file."""

    #: Simple name of the declared type, or None when it is inferred.
    kind: str | None
    #: The initializer, or the getter's or delegate's body; None for a parameter.
    value: Node | None
    #: The declaration's type was spelled through a name this cannot see past (an import alias).
    aliased: bool = False
    #: The declaring node (a Kotlin ``property_declaration``, a Java local or field
    #: declaration), or None for a parameter.
    declaration: Node | None = None


def _kotlin_property(node: Node, name: str) -> _Binding | None:
    """``node``, a ``property_declaration``, when it declares ``name``."""
    var = next((c for c in node.named_children if c.type == "variable_declaration"), None)
    ident = next((c for c in var.named_children if c.type == "identifier"), None) if var is not None else None
    if ident is None or _plain(ident) != name:
        return None
    typed = [c for c in var.named_children if c.type not in ("identifier",)]
    kind = _kotlin_type_name(typed[0]) if typed else None
    value = None
    for child in node.named_children:
        if child.type in ("variable_declaration", "modifiers", "type_constraints"):
            continue
        if child.type == "getter":
            body = next((c for c in child.named_children if c.type == "function_body"), None)
            value = body.named_children[0] if body is not None and body.named_children else body
        elif child.type == "property_delegate":
            value = child
        elif value is None and child.type != "setter":
            value = child
    return _Binding(None if kind == _UNKNOWN and not typed else kind, value, declaration=node)


def _kotlin_class_member(owner: Node, name: str) -> tuple[_Binding | None, bool]:
    """``name`` as a constructor property or body property of one Kotlin class or object, and
    whether the class has no supertype that could declare it instead."""
    ctor = next((c for c in owner.named_children if c.type == "primary_constructor"), None)
    plain_parameter = False
    for params in (c for c in (ctor.named_children if ctor is not None else ()) if c.type == "class_parameters"):
        for cp in params.named_children:
            ident = next((c for c in cp.named_children if c.type == "identifier"), None)
            if ident is not None and _plain(ident) == name:
                if not ({"val", "var"} & {c.type for c in cp.children}):
                    # A plain constructor parameter is in scope only in initialisers, never
                    # in a member function: there the name is a body property, or something
                    # this does not see (an inherited member, an outer scope's).
                    plain_parameter = True
                    continue
                typed = [c for c in cp.named_children if c.type in ("user_type", "nullable_type", "function_type")]
                return _Binding(_kotlin_type_name(typed[0] if typed else None), None), True
    body = next((c for c in owner.named_children if c.type == "class_body"), None)
    for member in body.named_children if body is not None else ():
        bodies = [member]
        if member.type == "companion_object":
            inner = next((c for c in member.named_children if c.type == "class_body"), None)
            bodies = list(inner.named_children) if inner is not None else []
        for candidate in bodies:
            if candidate.type == "property_declaration":
                found = _kotlin_property(candidate, name)
                if found is not None:
                    return found, True
    if plain_parameter:
        return None, False
    return None, not any(c.type == "delegation_specifiers" for c in owner.named_children)


def _repository_class_member(repo_dir: str, kind: str, name: str) -> _Binding | None:
    """``name`` as a property of the ONE Kotlin class the repository declares as ``kind``, or None."""
    from flag_cleanup import cross_file_kotlin

    pattern = re.compile(rf"\b(?:class|object)\s+{re.escape(kind)}\b")
    owners: list[Node] = []
    for source in source_index.files(repo_dir, (".kt", ".kts"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if not pattern.search(text):
            continue
        root = cross_file_kotlin._parse(text)
        owners.extend(
            n for n in cross_file_kotlin._walk(root)
            if n.type in ("class_declaration", "object_declaration")
            and any(c.type == "identifier" and _plain(c) == kind for c in n.named_children)
        )
    if len(owners) != 1:
        return None
    found, _closed = _kotlin_class_member(owners[0], name)
    return found


def _kotlin_binding(name: str, at: Node, repo_dir: str | None = None) -> _Binding | None:
    """Where the Kotlin name ``name`` read at ``at`` is declared, or None when it is not
    provably one of the declarations this reads (a lambda parameter, an inherited member,
    something imported)."""
    node = at
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("lambda_literal", "anonymous_function", "object_literal"):
            return None
        if parent.type in ("block", "statements"):
            for sibling in parent.named_children:
                if sibling.start_byte >= at.start_byte:
                    break
                if sibling.type == "property_declaration":
                    found = _kotlin_property(sibling, name)
                    if found is not None:
                        return found
        if parent.type == "function_declaration":
            params = next((c for c in parent.named_children if c.type == "function_value_parameters"), None)
            for p in params.named_children if params is not None else ():
                ident = next((c for c in p.named_children if c.type == "identifier"), None) if p.type == "parameter" else None
                if ident is not None and _plain(ident) == name:
                    typed = [c for c in p.named_children if c.type != "identifier"]
                    return _Binding(_kotlin_type_name(typed[0] if typed else None), None)
        if parent.type == "function_declaration" and repo_dir is not None and _kotlin_extension(parent):
            # Inside `fun T.f()`, a bare name may be a member of `T`: one of the repository's.
            kind = next((_kotlin_type_name(c) for c in parent.children if c.type in ("user_type", "nullable_type")), _UNKNOWN)
            member = _repository_class_member(repo_dir, kind, name) if kind != _UNKNOWN else None
            if member is not None:
                return member
        if parent.type in ("class_declaration", "object_declaration", "companion_object"):
            found, closed = _kotlin_class_member(parent, name)
            if found is not None:
                return found
            if not closed:
                return None  # a supertype may declare it
        if parent.type == "source_file":
            for member in parent.named_children:
                if member.type == "property_declaration":
                    found = _kotlin_property(member, name)
                    if found is not None:
                        return found
            return None
        node = parent
    return None


def _java_binding(name: str, at: Node) -> _Binding | None:
    """Where the Java name ``name`` read at ``at`` is declared (parameter, earlier local, field
    of an enclosing class), or None."""
    node = at
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("lambda_expression", "object_creation_expression"):
            return None
        if parent.type == "block":
            for sibling in parent.named_children:
                if sibling.start_byte >= at.start_byte:
                    break
                if sibling.type == "local_variable_declaration":
                    for d in sibling.named_children:
                        ident = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                        if ident is not None and _text(ident) == name:
                            kind = sibling.child_by_field_name("type")
                            spelled = _java_type_name(kind, set())
                            return _Binding(
                                None if kind is not None and _text(kind) == "var" else spelled,
                                d.child_by_field_name("value"),
                                declaration=sibling,
                            )
        if parent.type in ("method_declaration", "constructor_declaration"):
            params = parent.child_by_field_name("parameters")
            for p in params.named_children if params is not None else ():
                ident = p.child_by_field_name("name")
                if ident is not None and _text(ident) == name:
                    return _Binding(_java_type_name(p.child_by_field_name("type"), set()), None)
        if parent.type in ("class_body", "enum_body"):
            for sibling in parent.named_children:
                if sibling.type == "field_declaration":
                    for d in sibling.named_children:
                        ident = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                        if ident is not None and _text(ident) == name:
                            return _Binding(
                                _java_type_name(sibling.child_by_field_name("type"), set()),
                                d.child_by_field_name("value"),
                                declaration=sibling,
                            )
            owner = parent.parent
            if owner is not None and (
                owner.child_by_field_name("superclass") is not None
                or owner.child_by_field_name("interfaces") is not None
                or any(c.type in ("superclass", "super_interfaces") for c in owner.named_children)
            ):
                return None  # an inherited field of that name would win
        node = parent
    return None


def _binding(name: str, at: Node, callable_: _Callable, repo_dir: str | None = None) -> _Binding | None:
    found = _kotlin_binding(name, at, repo_dir) if callable_.language == "kt" else _java_binding(name, at)
    if found is not None and found.kind is not None and callable_.language == "kt":
        target = callable_.imports.get(found.kind)
        if target is not None and target.rsplit(".", 1)[-1] != found.kind:
            return _Binding(found.kind, found.value, aliased=True, declaration=found.declaration)
    return found


def _stdlib_type(kind: str) -> bool:
    return kind in _STDLIB_TYPES or bool(_COLLECTION_SUFFIX.search(kind))


def _constructed_class(value: Node | None, language: str) -> str | None:
    """The class a ``Foo(…)`` / ``new Foo(…)`` initializer constructs, or None for anything else."""
    if value is None:
        return None
    while value.type == "parenthesized_expression" and value.named_children:
        value = value.named_children[0]
    if language == "java":
        if value.type != "object_creation_expression" or any(c.type == "class_body" for c in value.named_children):
            return None
        return _java_type_name(value.child_by_field_name("type"), set()) if value.child_by_field_name("type") is not None else None
    if value.type != "call_expression" or not value.named_children or any(c.type == "annotated_lambda" for c in value.named_children):
        return None
    callee = value.named_children[0]
    if callee.type == "navigation_expression" and callee.named_children:
        callee = callee.named_children[-1]
    if callee.type != "identifier" or not _plain(callee)[:1].isupper():
        return None
    return _plain(callee)


def _factory(value: Node | None, language: str) -> bool:
    """Whether an initializer calls a collection, pattern or string factory (``setOf``, ``Regex``,
    ``Pattern.compile``)."""
    if value is None:
        return False
    stack = [value]
    while stack:
        node = stack.pop()
        if node.type in ("call_expression", "method_invocation"):
            if language == "java":
                callee = node.child_by_field_name("name")
            else:
                callee = node.named_children[0] if node.named_children else None
                if callee is not None and callee.type == "navigation_expression" and callee.named_children:
                    callee = callee.named_children[-1]
            if callee is not None and callee.type == "identifier" and _plain(callee) in _STDLIB_FACTORIES:
                return True
        stack.extend(node.named_children)
    return False


def _receiver_refusal(call: Node, callable_: _Callable, repo_dir: str) -> str | None:
    """Why a library call's receiver is not provably an object to read a flag from, or None.

    It must be a name (or ``this.name``) declared in scope, a parameter, a local
    or a property of the enclosing class or file, whose declared type, or the
    class its initializer constructs, is not a string, pattern, collection or
    string-utility type, and whose initializer calls no collection or pattern
    factory. An unqualified call inside a Kotlin extension is its receiver's
    member only when the file imports nothing of that name and the repository
    declares no top-level function of it.
    """
    language = callable_.language
    receiver = _receiver_node(call, language)
    if receiver is None:
        if language != "kt" or not _kotlin_extension(callable_.node):
            return "on no object this can resolve"
        name = _call_name(call, language)
        root = callable_.node
        while root.parent is not None:
            root = root.parent
        for imp in (c for c in root.named_children if c.type == "import"):
            named = imp.named_children
            local = named[-1] if len(named) > 1 and named[-1].type == "identifier" else None
            target = _text(named[0]) if named else ""
            star = _text(imp).rstrip().endswith("*")
            if (local is not None and _plain(local) == name) or target.rsplit(".", 1)[-1] == name or star:
                return "that an import of the file may be (a library function rather than the receiver's member)"
        tops = _scan(repo_dir, frozenset({name}), None, tolerant=True)
        if tops.unparsed or any(c.top_level for c in tops.callables if c.named(name)):
            return "that a top-level function of the repository may be"
        kind = next((_kotlin_type_name(c) for c in callable_.node.children if c.type in ("user_type", "nullable_type")), _UNKNOWN)
        if kind == _UNKNOWN or _stdlib_type(kind):
            return f"on `{kind}`, which holds or tests strings rather than reading flags"
        return None
    while receiver.type == "parenthesized_expression" and receiver.named_children:
        receiver = receiver.named_children[0]
    name_node = receiver
    if receiver.type in ("navigation_expression", "field_access") and len(receiver.named_children) == 2:
        if receiver.named_children[0].type not in ("this_expression", "this"):
            return "on an object reached through another (a chain this cannot resolve)"
        name_node = receiver.named_children[1]
    if name_node.type != "identifier":
        return "on an expression this cannot resolve to a declaration"
    found = _binding(_plain(name_node), call, callable_, repo_dir)
    if found is None:
        return f"on `{_plain(name_node)}`, which resolves to no parameter, local or property this can read"
    if found.aliased:
        return f"on `{_plain(name_node)}`, whose type is spelled through an import alias"
    if found.kind is None and found.value is not None and _never_reassigned(found, _plain(name_node), language):
        # `val remoteConfig = Firebase.remoteConfig`: its value is the SDK client.
        chain, why = _sdk_chain(found.value, callable_, repo_dir)
        if why is not None:
            return f"on `{_plain(name_node)}`, initialised {why}"
        if chain is not None:
            name = _call_name(call, language)
            if name not in chain.reads:
                return f"on `{_plain(name_node)}`, a `{chain.spelling}`, and `{name}` is not one of that SDK's reads ({chain.sdk})"
            return None
    kind = found.kind or _constructed_class(found.value, language)
    if kind is None or kind == _UNKNOWN:
        return f"on `{_plain(name_node)}`, whose type is neither declared nor a constructor call"
    from flag_cleanup import cross_file_kotlin

    if kind in cross_file_kotlin._kotlin_index(repo_dir).aliases:
        return f"on `{_plain(name_node)}`, whose type is a typealias"
    if _stdlib_type(kind):
        return f"on `{_plain(name_node)}`, a `{kind}`, which holds or tests strings rather than reading flags"
    if _factory(found.value, language):
        return f"on `{_plain(name_node)}`, built by a collection or pattern factory"
    return None


@dataclass(frozen=True)
class _SdkChain:
    """A spelling whose value is an SDK's own flag client, and that client's reads.

    ``spelling`` is the receiver as written: segments joined by ``.``, a
    property bare, a call with no arguments as ``name()``, a call with one
    argument (a string literal or a name, never the key) as ``name(_)``.
    """

    sdk: str
    spelling: str
    languages: frozenset[str]
    #: Per segment the file must import by name: the qualified names that
    #: count (an import of the name itself, or ``<package>.*``). The root is
    #: always one; a Kotlin extension property is another.
    imports: tuple[tuple[str, tuple[str, ...]], ...]
    #: Methods of the client that return a flag's value under the key.
    reads: frozenset[str]
    #: Segments that are Kotlin extension properties (``Firebase.remoteConfig``):
    #: a repository extension of that name on the root would replace it.
    extensions: tuple[str, ...] = ()


_KT, _BOTH = frozenset({"kt"}), frozenset({"kt", "java"})

_FIREBASE_READS = frozenset({"getBoolean", "getString", "getLong", "getDouble"})
_LAUNCHDARKLY_READS = frozenset({"boolVariation", "stringVariation", "intVariation", "doubleVariation", "jsonValueVariation"})
_OPENFEATURE_READS = frozenset(
    {"getBooleanValue", "getStringValue", "getIntegerValue", "getLongValue", "getDoubleValue", "getObjectValue"}
)

#: Receivers whose value is an SDK's singleton flag client. Each entry is a
#: static or singleton accessor the SDK documents as returning its client.
#: Wrapper results (``getValue`` on Firebase, ``*Detail``/``*Details``) are
#: not reads: the accessor would return the wrapper, not the flag's value.
_SDK_CHAINS = (
    # Firebase Remote Config, Kotlin extensions: `Firebase.remoteConfig` is the
    # singleton FirebaseRemoteConfig; reads are getBoolean/getString/getLong/getDouble.
    # https://firebase.google.com/docs/remote-config/android/get-started
    # https://firebase.google.com/docs/reference/kotlin/com/google/firebase/remoteconfig/package-summary
    # https://firebase.google.com/docs/android/kotlin-migration (the `ktx` packages before the move)
    _SdkChain(
        "Firebase Remote Config",
        "Firebase.remoteConfig",
        _KT,
        (
            ("Firebase", ("com.google.firebase.Firebase", "com.google.firebase.ktx.Firebase")),
            ("remoteConfig", ("com.google.firebase.remoteconfig.remoteConfig", "com.google.firebase.remoteconfig.ktx.remoteConfig")),
        ),
        _FIREBASE_READS,
        extensions=("remoteConfig",),
    ),
    # Firebase Remote Config: "getInstance() Returns a singleton instance of Firebase Remote Config."
    # https://firebase.google.com/docs/reference/android/com/google/firebase/remoteconfig/FirebaseRemoteConfig
    _SdkChain(
        "Firebase Remote Config",
        "FirebaseRemoteConfig.getInstance()",
        _BOTH,
        (("FirebaseRemoteConfig", ("com.google.firebase.remoteconfig.FirebaseRemoteConfig",)),),
        _FIREBASE_READS,
    ),
    # LaunchDarkly Android: `LDClient.get()` "Returns the singleton LDClient instance created by init".
    # https://launchdarkly.github.io/android-client-sdk/com/launchdarkly/sdk/android/LDClient.html
    _SdkChain(
        "LaunchDarkly",
        "LDClient.get()",
        _BOTH,
        (("LDClient", ("com.launchdarkly.sdk.android.LDClient",)),),
        _LAUNCHDARKLY_READS,
    ),
    # OpenFeature Java: `OpenFeatureAPI.getInstance()` is the API singleton, `getClient()` its client.
    # https://github.com/open-feature/java-sdk#readme
    # https://openfeature.dev/docs/reference/technologies/server/java
    _SdkChain(
        "OpenFeature",
        "OpenFeatureAPI.getInstance().getClient()",
        _BOTH,
        (("OpenFeatureAPI", ("dev.openfeature.sdk.OpenFeatureAPI",)),),
        _OPENFEATURE_READS,
    ),
    # OpenFeature Kotlin: `OpenFeatureAPI` is the API singleton, `getClient()` its client
    # (the package was `dev.openfeature.sdk` before 0.6.0).
    # https://github.com/open-feature/kotlin-sdk#readme
    # https://openfeature.dev/docs/reference/technologies/client/kotlin
    _SdkChain(
        "OpenFeature",
        "OpenFeatureAPI.getClient()",
        _KT,
        (("OpenFeatureAPI", ("dev.openfeature.kotlin.sdk.OpenFeatureAPI", "dev.openfeature.sdk.OpenFeatureAPI")),),
        _OPENFEATURE_READS,
    ),
    # Statsig Android: the `Statsig` singleton; `Statsig.checkGate(name)` returns the gate's value.
    # https://docs.statsig.com/client/androidClientSDK
    _SdkChain(
        "Statsig",
        "Statsig",
        _BOTH,
        (("Statsig", ("com.statsig.androidsdk.Statsig",)),),
        frozenset({"checkGate"}),
    ),
    # ConfigCat Java/Android: `ConfigCatClient.get(sdkKey)` returns the client for that SDK key;
    # `getValue(Boolean.class, key, default)` reads.
    # https://configcat.com/docs/sdk-reference/android/
    # https://configcat.com/docs/sdk-reference/java/
    _SdkChain(
        "ConfigCat",
        "ConfigCatClient.get(_)",
        _BOTH,
        (("ConfigCatClient", ("com.configcat.ConfigCatClient",)),),
        frozenset({"getValue"}),
    ),
)


def _chain_argument(node: Node) -> bool:
    """Whether a chain call's one argument is a plain string literal or a (dotted) name."""
    while node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    if node.type == "string_literal":
        return not any(c.type in ("interpolation", "string_interpolation", "interpolated_identifier", "interpolated_expression") for c in node.named_children)
    if node.type == "identifier":
        return True
    if node.type in ("navigation_expression", "field_access") and len(node.named_children) == 2:
        return node.named_children[1].type == "identifier" and _operator(node) == "." and _chain_argument(node.named_children[0])
    return False


def _chain_segments(node: Node, language: str) -> list[str] | None:
    """The receiver ``node`` spelled as :attr:`_SdkChain.spelling` segments, or None when it is
    anything but names, ``.`` and calls with at most one plain argument."""
    if node.type == "identifier":
        return [_plain(node)]
    if language == "kt":
        if node.type == "navigation_expression" and len(node.named_children) == 2 and _operator(node) == ".":
            head, member = node.named_children
            inner = _chain_segments(head, language) if member.type == "identifier" else None
            return inner + [_plain(member)] if inner is not None else None
        if node.type == "call_expression" and len(node.named_children) == 2 and node.named_children[1].type == "value_arguments":
            callee, arguments = node.named_children
            if callee.type != "navigation_expression":
                return None
            inner = _chain_segments(callee, language)
            listed = [c for c in arguments.named_children if c.type == "value_argument"]
            if inner is None or len(listed) != len(arguments.named_children) or len(listed) > 1:
                return None
            if listed and not (len(listed[0].named_children) == 1 and _chain_argument(listed[0].named_children[0])):
                return None
            return inner[:-1] + [inner[-1] + ("(_)" if listed else "()")]
        return None
    if node.type == "field_access" and node.child_by_field_name("object") is not None:
        inner = _chain_segments(node.child_by_field_name("object"), language)
        field_name = node.child_by_field_name("field")
        return inner + [_text(field_name)] if inner is not None and field_name is not None else None
    if node.type == "method_invocation" and node.child_by_field_name("object") is not None:
        if node.child_by_field_name("type_arguments") is not None:
            return None
        inner = _chain_segments(node.child_by_field_name("object"), language)
        name = node.child_by_field_name("name")
        arguments = node.child_by_field_name("arguments")
        listed = list(arguments.named_children) if arguments is not None else []
        if inner is None or name is None or len(listed) > 1 or (listed and not _chain_argument(listed[0])):
            return None
        return inner + [_text(name) + ("(_)" if listed else "()")]
    return None


def _file_root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _imports_from_sdk(root: Node, language: str, name: str, qualified: tuple[str, ...]) -> str | None:
    """Why the file's imports do not provably bind ``name`` to one of ``qualified``, or None.

    It must import one of them by name, or its package with ``.*``, and import
    nothing else under ``name``. A Java static import on demand, or a static
    import of ``name``, may bring a field that obscures the type.
    """
    from flag_cleanup import cross_file_kotlin

    packages = {q.rsplit(".", 1)[0] for q in qualified}
    bound = False
    if language == "kt":
        for imp in (c for c in root.named_children if c.type == "import"):
            named = imp.named_children
            if not named:
                continue
            target = cross_file_kotlin._dotted(named[0])
            alias = _plain(named[-1]) if len(named) > 1 and named[-1].type == "identifier" else None
            star = _text(imp).rstrip().endswith("*")
            if alias == name or (alias is None and not star and target.rsplit(".", 1)[-1] == name and target not in qualified):
                return "an import of the file binds to something else"
            if (alias is None and not star and target in qualified) or (star and target in packages):
                bound = True
        return None if bound else "the file does not import from the SDK"
    for imp in (c for c in root.named_children if c.type == "import_declaration"):
        named = [c for c in imp.named_children if c.type in ("scoped_identifier", "identifier")]
        target = _text(named[0]) if named else ""
        star = any(c.type == "asterisk" for c in imp.named_children)
        static = any(c.type == "static" or _text(c) == "static" for c in imp.children)
        if static and (star or target.rsplit(".", 1)[-1] == name):
            return "a static import may name"
        if not star and target.rsplit(".", 1)[-1] == name and target not in qualified:
            return "an import of the file binds to something else"
        if (not star and target in qualified) or (star and target in packages):
            bound = True
    return None if bound else "the file does not import from the SDK"


def _spelled_as_use(node: Node, language: str) -> bool:
    """Whether a Kotlin or Java name is USED here, not declared: a receiver, a type, a callee,
    a whole call argument."""
    parent = node.parent
    if parent is None:
        return False
    if language == "kt":
        if parent.type == "navigation_expression" and parent.named_children and parent.named_children[0].id == node.id:
            return True
        if parent.type == "user_type":
            return True
        if parent.type == "value_argument" and parent.named_children[-1].id == node.id:
            return True
        return parent.type == "call_expression" and parent.named_children[0].id == node.id
    if parent.type == "argument_list":
        return True
    if parent.type in ("method_invocation", "field_access"):
        return parent.child_by_field_name("object") is not None and parent.child_by_field_name("object").id == node.id
    if node.type == "type_identifier":
        return parent.type != "type_parameter"
    return False


def _extension_property(repo_dir: str, names: tuple[str, ...]) -> str | None:
    """A Kotlin file of the repository declaring a property named one of ``names`` WITH a
    receiver type, whatever the type (``val Any.remoteConfig``, ``val <T> T.remoteConfig``,
    a member extension of any class), or one that spells a name under a parse error.

    Any such property may be what ``Firebase.remoteConfig`` resolves to: a member
    extension wins over an import in its class and its subclasses, and a top-level one
    of the caller's package wins over a star import.
    """
    from flag_cleanup import cross_file_kotlin

    word = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b")
    for source in source_index.files(repo_dir, (".kt", ".kts"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return str(source.path)
        if not word.search(text):
            continue
        stack = [cross_file_kotlin._parse(text)]
        while stack:
            node = stack.pop()
            stack.extend(node.named_children)
            if node.type == "ERROR" and word.search(_text(node)):
                return str(source.path)
            if node.type != "property_declaration":
                continue
            variable = next((c for c in node.named_children if c.type in ("variable_declaration", "multi_variable_declaration")), None)
            if variable is None:
                continue
            ident = next((c for c in variable.named_children if c.type == "identifier"), None)
            if ident is None or _plain(ident) not in names:
                continue
            before = [c for c in node.children if c.start_byte < variable.start_byte]
            if any(c.type == "." or c.type in ("user_type", "nullable_type", "parenthesized_type", "function_type") for c in before):
                return str(source.path)
    return None


def _declares_name(repo_dir: str, name: str, extensions: tuple[str, ...]) -> str | None:
    """A file of the repository that may declare ``name`` itself (a class, an object, a
    property, a local, a parameter, an import alias), or a Kotlin extension
    ``<name>.<extension>``, or None.

    A WHITELIST: every spelling of ``name`` outside an import must be a use
    (a receiver, a type, a callee); anything else may be a declaration. A
    spelling under a parse error counts as one.
    """
    memo = source_index.transform_memo("jvm_entry_accessors.declares_name")
    key = (source_index.checkout_root(repo_dir), name, extensions)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import cross_file_kotlin

    found: str | None = _extension_property(repo_dir, extensions) if extensions else None
    if found is not None:
        if memo is not None:
            memo[key] = found
        return found
    word = re.compile(rf"\b{re.escape(name)}\b")
    extension = (
        re.compile(
            rf"\b(?:val|var|fun)\s+(?:<[^>\n]*>\s*)?(?:[\w.]+\.)?`?{re.escape(name)}`?\s*\??\s*\.\s*`?(?:"
            + "|".join(re.escape(e) for e in extensions)
            + r")`?\b"
        )
        if extensions
        else None
    )
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            found = str(source.path)
            break
        if not word.search(text):
            continue
        if extension is not None and extension.search(text):
            found = str(source.path)
            break
        java = source.path.suffix == ".java"
        language = "java" if java else "kt"
        root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
        stack = [root]
        while stack and found is None:
            node = stack.pop()
            if node.type in ("import", "import_declaration", "package_header", "package_declaration"):
                continue  # judged per calling file (`_imports_from_sdk`)
            stack.extend(node.children)
            if node.type == "ERROR" and name in _text(node):
                found = str(source.path)
            elif node.type in ("identifier", "type_identifier") and _plain(node) == name and not _spelled_as_use(node, language):
                found = str(source.path)
        if found is not None:
            break
    if memo is not None:
        memo[key] = found
    return found


def _imported_by_name(root: Node, name: str, imports: tuple[tuple[str, tuple[str, ...]], ...]) -> bool:
    """Whether a Java file imports ``name`` by a single-type import of one of the SDK's names."""
    qualified = dict(imports).get(name, ())
    for imp in (c for c in root.named_children if c.type == "import_declaration"):
        named = [c for c in imp.named_children if c.type in ("scoped_identifier", "identifier")]
        if named and not any(c.type == "asterisk" for c in imp.named_children) and _text(named[0]) in qualified:
            return True
    return False


def _never_reassigned(found: _Binding, name: str, language: str) -> bool:
    """Whether a binding's value is always its initializer: a Kotlin ``val`` that is not
    ``open``, ``override`` or ``abstract``, or a Java local or field that is ``final`` or
    never assigned after its declaration (a field also ``private``, so no other file
    can assign it). Anything else may hold another value of the client's type, a
    repository or library implementation included."""
    declaration = found.declaration
    if declaration is None:
        return False
    if language == "kt":
        if declaration.type != "property_declaration" or not any(c.type == "val" for c in declaration.children):
            return False
        modifiers = next((c for c in declaration.named_children if c.type == "modifiers"), None)
        words = set(_text(modifiers).split()) if modifiers is not None else set()
        return not words & {"open", "override", "abstract", "expect", "actual"}
    modifiers = next((c for c in declaration.named_children if c.type == "modifiers"), None)
    words = set(_text(modifiers).split()) if modifiers is not None else set()
    if "final" in words:
        return True
    if declaration.type == "field_declaration" and "private" not in words:
        return False
    root = _file_root(declaration)
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "field_access":
                left = left.child_by_field_name("field")
            if left is not None and _text(left) == name:
                return False
    return True


def _jvm_facades(repo_dir: str, name: str) -> set[str] | None:
    """The packages of the repository's Kotlin files whose facade class is ``name``, or None
    when a file spelling it as a facade cannot be read or parsed."""
    from flag_cleanup import cross_file_kotlin

    pattern = re.compile(r'@\s*file\s*:\s*(?:kotlin\.jvm\.)?JvmName\s*\(\s*"' + re.escape(name) + r'"\s*\)')
    packages: set[str] = set()
    for source in source_index.files(repo_dir, (".kt", ".kts"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if pattern.search(text):
            packages.add(cross_file_kotlin._package(cross_file_kotlin._parse(text)))
    return packages


def _java_package(root: Node) -> str:
    declaration = next((c for c in root.named_children if c.type == "package_declaration"), None)
    named = [c for c in declaration.named_children if c.type in ("scoped_identifier", "identifier")] if declaration is not None else []
    return _text(named[0]) if named else ""


def _sdk_chain(receiver: Node | None, callable_: _Callable, repo_dir: str) -> tuple[_SdkChain | None, str | None]:
    """(the SDK chain ``receiver`` provably is, None) or (None, why it is not one), or
    (None, None) when it spells none of :data:`_SDK_CHAINS`.

    The spelling must match an entry whole; its root, and any Kotlin extension
    segment, must be imported from the SDK by the file; the repository may
    spell the root only as a use; and no repository Kotlin extension may
    replace an extension segment. A library supertype member of the root's
    name is not looked for.
    """
    if receiver is None:
        return None, None
    while receiver.type == "parenthesized_expression" and receiver.named_children:
        receiver = receiver.named_children[0]
    language = callable_.language
    segments = _chain_segments(receiver, language)
    if segments is None:
        return None, None
    spelled = ".".join(segments)
    chain = next((c for c in _SDK_CHAINS if c.spelling == spelled and language in c.languages), None)
    if chain is None:
        return None, None
    root = segments[0]
    for name, qualified in chain.imports:
        why = _imports_from_sdk(_file_root(callable_.node), language, name, qualified)
        if why is not None:
            return None, f"on `{spelled}`, whose `{name}` {why}"
    if language == "java" and not _imported_by_name(_file_root(callable_.node), root, chain.imports):
        # A star import loses to a type of the caller's own package, and a Kotlin
        # file's `@file:JvmName` facade is one that no Java or Kotlin declaration spells.
        facades = _jvm_facades(repo_dir, root)
        if facades is None or _java_package(_file_root(callable_.node)) in facades:
            return None, f"on `{spelled}`, whose `{root}` a Kotlin file of the same package names as its facade class (`@file:JvmName`)"
    declared = _declares_name(repo_dir, root, chain.extensions)
    if declared is not None:
        return None, f"on `{spelled}`, whose `{root}` the repository declares or rebinds ({os.path.relpath(declared, repo_dir)})"
    return chain, None


def _call_name(call: Node, language: str) -> str:
    if language == "java":
        name = call.child_by_field_name("name")
        return _text(name) if name is not None else ""
    callee = call.named_children[0] if call.named_children else None
    if callee is not None and callee.type == "navigation_expression" and callee.named_children:
        callee = callee.named_children[-1]
    return _plain(callee) if callee is not None and callee.type == "identifier" else ""


#: ``Boolean::class``, ``Boolean::class.java``: a KClass or Class, never a string.
_KOTLIN_CLASS_LITERAL = re.compile(r"[A-Za-z_][\w.]*(?:<[\w.<>,?*]*>)?::class(?:\.(?:java|javaObjectType|javaPrimitiveType))?")

#: The two ``BuildConfig`` fields that cannot be strings.
_BUILD_CONFIG_SIBLINGS = frozenset({"BuildConfig.DEBUG", "BuildConfig.VERSION_CODE"})


def _starts_with_string(value: Node | None) -> bool:
    """Whether an initializer, getter body or delegate begins with a string (``"x"``, ``"a" + b``,
    ``lazy { "x" }``)."""
    node = value
    while node is not None:
        if node.type in _STRING_LITERALS or node.type in ("string_content", "interpolation"):
            return True
        if not node.named_children:
            return False
        node = node.named_children[0] if node.type != "call_expression" or node.named_children[0].type != "identifier" else (
            node.named_children[-1] if node.named_children[-1].type == "annotated_lambda" else None
        )
    return False


def _inert_sibling(argument: Node, callable_: _Callable) -> bool:
    """Whether an argument handed beside the key provably is no string the call tests it against.

    A boolean, number or null literal; ``BuildConfig.DEBUG`` or
    ``BuildConfig.VERSION_CODE``; or a name (or ``this.name``) that resolves to
    a parameter, local or property whose declared type cannot hold a string
    and whose initializer, getter or delegate does not begin with one, or, with
    no declared type, whose initializer is a literal or a constructor call.
    Anything else, an unresolvable name included, may be a string.
    """
    while argument.type == "parenthesized_expression" and argument.named_children:
        argument = argument.named_children[0]
    if _plain_literal(argument):
        return True
    if "".join(_text(argument).split()) in _BUILD_CONFIG_SIBLINGS:
        return True
    if argument.type == "class_literal" or _KOTLIN_CLASS_LITERAL.fullmatch("".join(_text(argument).split())):
        return True  # a Class or KClass, never a string
    name_node = argument
    if argument.type in ("navigation_expression", "field_access") and len(argument.named_children) == 2:
        if argument.named_children[0].type not in ("this_expression", "this"):
            return False
        name_node = argument.named_children[1]
    if name_node.type != "identifier":
        return False
    found = _binding(_plain(name_node), argument, callable_)
    if found is None or found.aliased or _starts_with_string(found.value):
        return False
    if found.kind is not None:
        return found.kind not in _STRING_HOLDERS and found.kind != _UNKNOWN
    value = found.value
    return value is not None and (_plain_literal(value) or _constructed_class(value, callable_.language) not in (None, "String"))


def _kotlin_extension(node: Node) -> bool:
    """Whether a Kotlin ``function_declaration`` has a receiver type (``fun T.name(…)``)."""
    if node.type != "function_declaration":
        return False
    seen_type = False
    for child in node.children:
        if child.type in ("user_type", "nullable_type", "parenthesized_type"):
            seen_type = True
        elif child.type == "." and seen_type:
            return True
        elif child.type in ("identifier", "function_value_parameters"):
            return False
    return False


def _library_receiver(repo_dir: str, receiver: str | None) -> bool:
    """Whether a call on ``receiver`` provably runs no repository member.

    The receiver's static type is known, the repository declares no type of
    that name, and no repository type names it as a direct supertype (so none
    can be the value at run time). A static call on a type the repository does
    not declare counts too.
    """
    if receiver is None or receiver in ("", "this"):
        return False
    if receiver.startswith("@"):
        receiver = receiver[1:]
        if not receiver[:1].isupper():
            return False  # a value this cannot type
    if _declared_type(repo_dir, receiver):
        return False
    from flag_cleanup import cross_file_java, cross_file_kotlin

    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    # A typealias of the type names it too (`typealias SP = android.content.SharedPreferences`).
    names = {receiver} | {
        alias for alias, targets in kotlin.aliases.items()
        if any(str(t).rsplit(".", 1)[-1] == receiver for t in targets)
    }
    for infos in (*kotlin.by_name.values(), *java.by_name.values()):
        if any(names & set(info.supertypes) for info in infos):
            return False
    return not _repository_implements(repo_dir, receiver)


def _key_use(
    proof: _Proof, callable_: _Callable, node: Node, depth: int, stack: tuple[tuple[str, int], ...]
) -> tuple[KeyFinding | None, str]:
    """Whether ``node``, the key inside ``callable_``, reaches a read untouched, and where.

    ``(None, "result")`` for a read whose value ``callable_`` returns,
    ``(None, "discarded")`` for a call whose value nothing reads (a log line:
    it cannot change what is returned), ``(finding, "")`` otherwise.
    """
    language = callable_.language
    if callable_.body is not None and _within_lambda(node, callable_.body, language):
        return _finding(callable_, "uses the key inside a lambda or an anonymous object"), ""
    node = _parenthesised(node)
    parent = node.parent
    if (
        language == "kt"
        and parent is not None
        and parent.type == "index_expression"
        and len(parent.named_children) == 2
        and parent.named_children[1].id == node.id
    ):
        target = _map_name(parent.named_children[0])
        if target is None or not _stdlib_map(target, callable_, proof.repo_dir):
            # Only a plain name (or `this.name`) bound to a standard map: any other target
            # (`cache.apply { clear() }`, `wiped()`) runs code before the index reads.
            return _finding(callable_, "indexes a value with the key that is not a name bound to a standard map"), ""
        if _result(parent, callable_, proof.repo_dir) != "result":
            return _finding(callable_, "indexes a map with the key, and the value read is not what it returns"), ""
        return None, "result"
    site = _call_site(node, language)
    if site is None:
        return _finding(callable_, _describe(node, language)), ""
    name, receiver, position, call = site
    if not name:
        return _finding(callable_, "hands the key to a call this cannot name"), ""
    place = _result(call, callable_, proof.repo_dir)
    if place is None:
        return _finding(callable_, f"hands the key to `{name}`, whose result is not what it returns"), ""
    from flag_cleanup import key_proof as _kp

    if _kp.openfeature_read_refused(proof.repo_dir, "jvm", name):
        return _finding(callable_, f"hands the key to `{name}`, an OpenFeature read, and your repository implements or registers an OpenFeature provider or hook, which may answer something else"), ""
    if place == "discarded":
        if not _allowed_statement_call(call, callable_, proof.repo_dir):
            return _finding(callable_, f"hands the key to `{name}`, whose value nothing reads and which is no known logging call or pure function of the repository, so it may change what the read then returns"), ""
        return None, place  # its value is never read, and it writes nothing the read may see
    callees = _scan(proof.repo_dir, frozenset({name}), None, tolerant=True)
    if callees.unparsed:
        return _finding(callable_, f"hands the key to `{name}`, which {os.path.relpath(callees.unparsed_path)} may declare but does not parse"), ""
    arity = _argument_count(call, language)
    production = _Scan(
        [
            c
            for c in callees.callables
            if c.named(name)
            and position < len(c.parameters)
            and _holds_string(proof.repo_dir, c.parameters[position][1])
            and (
                any(kind == _UNKNOWN for _n, kind in c.parameters)
                or (len(c.parameters) == arity if c.language == "java" and language == "java" else len(c.parameters) >= arity)
            )
            and not _test_support(c.where[0], proof.repo_dir, proof)
        ]
    )
    # A Kotlin extension or top-level function of that name may be what a call
    # on a library receiver runs (`remote.readFlag(key)`): no receiver type
    # rules it out, so each is judged.
    loose = [c for c in production.callables if c.language == "kt" and (c.top_level or _kotlin_extension(c.node))]
    if loose:
        for callee in loose:
            found = _judge_key(proof, callee, position, depth + 1, stack)
            if found is not None:
                return found, ""
    # A known SDK chain's value is the SDK's own client, so no repository
    # member runs on it (an extension is in `loose`, judged above).
    chain, chain_why = _sdk_chain(_receiver_node(call, language), callable_, proof.repo_dir)
    if not production.callables or _library_receiver(proof.repo_dir, receiver) or chain is not None:
        if loose:
            return None, place
        # A read the repository does not declare: the SDK's, a store's, a map's.
        # Sound by construction: only a member of an object, handed nothing but the
        # key and plain literals, under a name that is no string test.
        why = chain_why or (None if chain is not None else _receiver_refusal(call, callable_, proof.repo_dir))
        if why is not None:
            return _finding(callable_, f"hands the key to `{name}` {why}, which may test the key rather than read it"), ""
        if chain is not None and name not in chain.reads:
            return _finding(callable_, f"hands the key to `{name}` on `{chain.spelling}`, which is not one of that SDK's reads ({chain.sdk})"), ""
        if name in _PREDICATES or name.startswith("compare"):
            return _finding(callable_, f"hands the key to `{name}`, which tests the key rather than reading it"), ""
        from flag_cleanup import key_proof

        if key_proof.negation(name):
            return _finding(callable_, f"hands the key to `{name}`, which may answer the flag's opposite"), ""
        if _typed_sdk_read(call, callable_, proof.repo_dir, name, position):
            # A known SDK's typed read: its signature types every other argument, and
            # the compiler holds the call to it (`sdk_signatures`).
            return None, place
        if _typed_sdk_read(call, callable_, proof.repo_dir, name, position, extensions=False):
            return _finding(callable_, f"hands the key to `{name}`, whose SDK runs a provider or hook your repository implements, which may answer something else"), ""
        others = [
            a for i, a in enumerate(_arguments(call, language))
            if i != position and not _entry_default(a, i, call, callable_, proof.repo_dir)
        ]
        if not all(_inert_sibling(a, callable_) for a in others):
            return _finding(callable_, f"hands the key to `{name}` beside a string, or an argument that may be one, which may test the key rather than read it"), ""
        return None, place
    if _library_read(call, callable_, proof.repo_dir, name, position):
        # A documented library read on a value of the library's type, which no class of
        # the repository can be: none of the repository's `name` declarations runs.
        if loose:
            return None, place
        others = [
            a for i, a in enumerate(_arguments(call, language))
            if i != position and not _entry_default(a, i, call, callable_, proof.repo_dir)
        ]
        if not all(_inert_sibling(a, callable_) for a in others):
            return _finding(callable_, f"hands the key to `{name}` beside a string, or an argument that may be one, which may test the key rather than read it"), ""
        return None, place
    target = _target(proof, production, callable_, name, receiver, position)
    if target is None:
        return _finding(callable_, f"hands the key to `{name}`, and which declaration that runs cannot be told"), ""
    wanted = {c.where for c in production.callables}
    reached = [c for c in _reached(proof, production, target, name, position) if c.where in wanted]
    if not reached:
        return _finding(callable_, f"hands the key to `{name}`, and which declaration that runs cannot be told"), ""
    reached, noops = _split_noops(reached, position)
    if noops and not any(c.body is not None for c in reached):
        return _finding(noops[0], "never reads the key"), ""
    for callee in reached:
        found = _judge_key(proof, callee, position, depth + 1, stack)
        if found is not None:
            return found, ""
    return None, place


_JVM_COMMENTS = frozenset({"line_comment", "block_comment", "comment"})


def _jvm_returned(callable_: _Callable) -> list[Node] | None:
    """What a body whose only statement is a ``return`` (or a Kotlin ``= expr``) hands back."""
    body = callable_.body
    if body is None:
        return None
    parts = [c for c in body.named_children if c.type not in _JVM_COMMENTS]
    if callable_.language == "kt" and body.type == "function_body":
        if len(parts) != 1:
            return None
        if parts[0].type != "block":
            return parts  # `= expr`
        body = parts[0]
        parts = [c for c in body.named_children if c.type not in _JVM_COMMENTS]
        if len(parts) == 1 and parts[0].type == "statements":
            parts = [c for c in parts[0].named_children if c.type not in _JVM_COMMENTS]
        if len(parts) != 1 or parts[0].type != "return_expression":
            return None
    elif body.type == "block":
        if len(parts) != 1 or parts[0].type != "return_statement":
            return None
    else:
        return None
    values = [c for c in parts[0].named_children if c.type not in _JVM_COMMENTS]
    return values if len(values) == 1 else None


def _kotlin_default(callable_: _Callable, name: str) -> Node | None:
    """The default argument a Kotlin parameter ``name`` declares, if any."""
    holder = next((c for c in callable_.node.named_children if c.type == "function_value_parameters"), None)
    children = [c for c in (holder.named_children if holder is not None else ()) if c.type not in _JVM_COMMENTS]
    for i, child in enumerate(children):
        if child.type != "parameter":
            continue
        ident = next((c for c in child.named_children if c.type == "identifier"), None)
        if ident is None or _plain(ident) != name:
            continue
        following = children[i + 1] if i + 1 < len(children) else None
        return following if following is not None and following.type not in ("parameter", "parameter_modifiers") else None
    return None


def is_noop(callable_: _Callable, position: int) -> bool:
    """Whether ``callable_``, handed a key at ``position``, is a no-op provider: it never
    mentions the key and its only path returns a literal or another of its parameters
    (one whose default, if any, is a literal), so no field, call or branch decides it.
    Such a declaration turns the flag off rather than reading another key."""
    values = _jvm_returned(callable_)
    if values is None or position >= len(callable_.parameters):
        return False
    parameter = callable_.parameters[position][0]
    if parameter and (_default_mentions(callable_, parameter) or (callable_.language == "kt" and _interpolates(callable_.body, parameter))):
        return False
    walk = [callable_.body]
    while walk:
        node = walk.pop()
        walk.extend(node.named_children)
        if parameter and node.type == "identifier" and (_plain(node) if callable_.language == "kt" else _text(node)) == parameter:
            return False
    others = {name for i, (name, _kind) in enumerate(callable_.parameters) if name and i != position}
    for value in values:
        value = _parenthesised(value)
        if value.type in ("boolean_literal", "null_literal", "identifier", "false", "null") and _text(value) in ("false", "null"):
            continue  # "flag off": never `true` or another value
        spelled = (_plain(value) if callable_.language == "kt" else _text(value)) if value.type == "identifier" else None
        if spelled in others:
            default = _kotlin_default(callable_, spelled) if callable_.language == "kt" else None
            if default is None or _plain_literal(default):
                continue
        return False
    return True


def _split_noops(callables: list[_Callable], position: int) -> tuple[list[_Callable], list[_Callable]]:
    rest: list[_Callable] = []
    noops: list[_Callable] = []
    for callable_ in callables:
        (noops if is_noop(callable_, position) else rest).append(callable_)
    return rest, noops


#: Kotlin's standard maps and the factories that build them: an index of one calls the map's
#: own `get`, and a member always wins over an extension of the same name.
_STDLIB_MAPS = frozenset({"Map", "MutableMap", "HashMap", "LinkedHashMap", "SortedMap", "TreeMap", "ConcurrentHashMap"})
_STDLIB_MAP_FACTORIES = frozenset({"mutableMapOf", "mapOf", "hashMapOf", "linkedMapOf", "sortedMapOf", "emptyMap", "buildMap"})


_TYPE_KEYWORD = re.compile(r"\b(?:class|object|interface)\b|\bnew\s+[\w.]+\s*(?:<[^>]*>)?\s*\(")


def _supertype_sections(text: str) -> list[str]:
    """The supertype part of every Kotlin or Java type header in ``text`` (after the name,
    type parameters and a primary constructor's balanced parameter list, up to the body's
    `{`), and every anonymous `new T(…) {`'s `T`. A constructor parameter's `: Type` is
    never in one."""
    sections: list[str] = []
    for match in _TYPE_KEYWORD.finditer(text):
        if text[:match.start()].rstrip().endswith("::"):
            continue  # `Foo::class`: a class literal, never a header
        if match.group(0).startswith("new"):
            end = match.end()
            depth = 1
            while end < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                end += 1
            rest = text[end:end + 40].lstrip()
            if rest.startswith("{"):
                sections.append(match.group(0))
            continue
        i = match.end()
        name = re.match(r"\s*(\w+)?", text[i:])
        i += name.end() if name else 0
        while i < len(text):
            skip = re.match(r"\s*(?:@\w+(?:\([^)]*\))?|private|public|internal|protected|constructor)\b", text[i:])
            if skip and skip.end():
                i += skip.end()
                continue
            j = i
            while j < len(text) and text[j] in " \t\r\n":
                j += 1
            if j < len(text) and text[j] in "<(":
                opening, closing = text[j], ">" if text[j] == "<" else ")"
                depth = 0
                while j < len(text):
                    if text[j] == '"':
                        # A string (a default value, an annotation argument) holds no bracket.
                        end_quote = re.compile(r'(?<!\\)"').search(text, j + 1)
                        j = end_quote.end() if end_quote else len(text)
                        continue
                    if text[j] == "-" and text[j + 1:j + 2] == ">" and opening == "<":
                        j += 2  # a function type's arrow inside type parameters
                        continue
                    depth += 1 if text[j] == opening else -1 if text[j] == closing else 0
                    j += 1
                    if depth == 0:
                        break
                i = j
                continue
            break
        end = text.find("{", i)
        sections.append(text[i:(end if end != -1 and end - i < 600 else i + 600)])
    return sections


def _repository_maps(repo_dir: str) -> bool:
    """Whether a Kotlin or Java class of the repository extends, implements or delegates
    (`by`) a map type, so a value declared as a map may be one of its own."""
    memo = source_index.run_memo("jvm_entry_accessors.repository_maps")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    maps = re.compile(r"\b(?:java\.util\.|kotlin\.collections\.)?(?:Mutable|Hash|LinkedHash|Tree|Sorted|Navigable|Abstract|AbstractMutable|ConcurrentHash|Concurrent|Weak|Identity|Enum)?Map\b")
    found = False
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "Map" in text and any(maps.search(section) for section in _supertype_sections(text)):
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def _map_name(target: Node) -> Node | None:
    """The name an index target spells: ``name`` or ``this.name``; None for anything else."""
    target = _parenthesised(target)
    if target.type == "identifier":
        return target
    if (
        target.type == "navigation_expression"
        and len(target.named_children) == 2
        and target.named_children[0].type == "this_expression"
        and target.named_children[1].type == "identifier"
        and "".join(c.type for c in target.children if not c.is_named) == "."
    ):
        return target.named_children[1]
    return None


def _boolean_map(target: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether an index target is a standard map (:func:`_stdlib_map`) whose values are
    declared ``Boolean`` (``Map<String, Boolean>``, ``mutableMapOf<String, Boolean>()``)."""
    name = _map_name(target)
    if name is None or not _stdlib_map(name, callable_, repo_dir):
        return False
    found = _binding(_plain(name), name, callable_, repo_dir)
    holder = found.declaration if found is not None else None
    text = _text(holder) if holder is not None else ""
    return re.search(r"<\s*String\s*,\s*Boolean\??\s*>", text) is not None


_LIBRARY_DEPTH = 4


def _library_type(expression: Node, callable_: _Callable, repo_dir: str, depth: int = 0) -> str | None:
    """The qualified library type a Kotlin expression evaluates to, when it is provably a
    value of a type in :data:`flag_cleanup.sdk_signatures.JVM_LIBRARY`'s table (nullable or
    not), or None:

    - a name declared as the type, written bare and imported by name, that no file of the
      repository declares (an import or a static receiver of the type itself counts too);
    - ``x.m(…)`` / ``x?.m(…)`` where ``x`` is such a type and the table gives ``m``'s exact
      signature and return type;
    - ``x?.takeIf { … }`` / ``takeUnless``: ``x``'s type;
    - ``a ?: null`` and ``a ?: run { …; null }``: ``a``'s type;
    - a call of a private function of the same class or file with no parameters, whose
      declared type is one, or whose expression body is one of these.
    """
    from flag_cleanup import sdk_signatures

    if callable_.language != "kt" or depth > _LIBRARY_DEPTH:
        return None
    expression = _parenthesised(expression)
    kind = expression.type
    if kind == "identifier":
        name = _plain(expression)
        owners = {m.owner for m in sdk_signatures.JVM_LIBRARY if m.owner.rsplit(".", 1)[-1] == name}
        found = _binding(name, expression, callable_, repo_dir)
        simple = None
        if found is not None:
            if found.aliased or not found.kind or found.kind == _UNKNOWN:
                return None
            simple = found.kind.rstrip("?")
            owners = {m.owner for m in sdk_signatures.JVM_LIBRARY if m.owner.rsplit(".", 1)[-1] == simple}
        elif owners:
            simple = name  # the type itself: a static call's receiver
        if not owners or simple is None or _declared_type(repo_dir, simple) or _type_parameter_named(expression, simple):
            return None
        root = _file_root(expression)
        matches = [o for o in owners if _imports_from_sdk(root, "kt", simple, (o,)) is None]
        return matches[0] if len(matches) == 1 else None
    if kind == "binary_expression" and len(expression.named_children) == 2:
        operator = "".join(c.type for c in expression.children if not c.is_named)
        if operator != "?:":
            return None
        left, right = expression.named_children
        if not _null_fallback(right):
            return None
        return _library_type(left, callable_, repo_dir, depth + 1)
    if kind == "call_expression" and expression.named_children:
        callee = expression.named_children[0]
        rest = expression.named_children[1:]
        if callee.type == "navigation_expression" and len(callee.named_children) == 2:
            operator = "".join(c.type for c in callee.children if not c.is_named)
            receiver, member = callee.named_children
            if operator not in (".", "?.") or member.type != "identifier":
                return None
            owner = _library_type(receiver, callable_, repo_dir, depth + 1)
            if owner is None:
                return None
            method = _plain(member)
            if method in ("takeIf", "takeUnless") and len(rest) == 1 and rest[0].type == "annotated_lambda":
                return owner
            if len(rest) != 1 or rest[0].type != "value_arguments":
                return None
            arguments = [c for c in rest[0].named_children if c.type == "value_argument"]
            if any(len(c.named_children) != 1 for c in arguments):
                return None  # a named or spread argument
            signature = sdk_signatures.jvm_library(owner, method, len(arguments))
            return signature.returns if signature is not None and signature.returns != "boolean" else None
        if callee.type == "identifier" and len(rest) == 1 and rest[0].type == "value_arguments" and not rest[0].named_children:
            return _library_function_type(_plain(callee), callable_, repo_dir, depth)
    return None


def _null_fallback(node: Node) -> bool:
    """``null``, or ``run { …; null }``: a fallback that adds no type of its own."""
    node = _parenthesised(node)
    if node.type == "identifier" and _plain(node) == "null":
        return True
    if node.type == "call_expression" and len(node.named_children) == 2:
        callee, lam = node.named_children
        if callee.type == "identifier" and _plain(callee) == "run" and lam.type == "annotated_lambda":
            literal = next((c for c in lam.named_children if c.type == "lambda_literal"), None)
            statements = [c for c in (literal.named_children if literal is not None else ()) if c.type not in _JVM_COMMENTS]
            last = statements[-1] if statements else None
            return last is not None and last.type == "identifier" and _plain(last) == "null"
    return False


def _library_function_type(name: str, callable_: _Callable, repo_dir: str, depth: int) -> str | None:
    """The library type a call of ``name()`` with no arguments, from inside ``callable_``,
    returns: it must reach exactly one declaration, a private function of the same file
    and enclosing type taking no parameters (so nothing else in the repository is it)."""
    scan = _scan(repo_dir, frozenset({name}), None, tolerant=True)
    if scan.unparsed:
        return None
    named = [c for c in scan.callables if c.named(name)]
    if len(named) != 1:
        return None
    target = named[0]
    if (
        target.language != "kt"
        or target.parameters
        or target.where[0] != callable_.where[0]
        or target.enclosing != callable_.enclosing
        or target.anonymous
        or not any(c.type == "modifiers" and "private" in _text(c).split() for c in target.node.children)
    ):
        return None
    written = _return_type(target)
    if written is not None:
        from flag_cleanup import sdk_signatures

        simple = written.rstrip("?")
        owners = [m.owner for m in sdk_signatures.JVM_LIBRARY if m.owner.rsplit(".", 1)[-1] == simple]
        root = _file_root(target.node)
        matches = [o for o in dict.fromkeys(owners) if not _declared_type(repo_dir, simple) and _imports_from_sdk(root, "kt", simple, (o,)) is None]
        return matches[0] if len(matches) == 1 else None
    body = target.body
    if body is None or body.type != "function_body":
        return None
    parts = [c for c in body.named_children if c.type not in _JVM_COMMENTS]
    if len(parts) != 1 or not any(c.type == "=" for c in body.children):
        return None
    return _library_type(parts[0], target, repo_dir, depth + 1)


def _library_read(call: Node, callable_: _Callable, repo_dir: str, name: str, position: int) -> bool:
    """Whether ``call`` is a documented boolean read of a library key-value store
    (:data:`flag_cleanup.sdk_signatures.JVM_LIBRARY`) with the key at its key position, on
    a receiver whose type :func:`_library_type` proves, a type no class of the repository
    extends, implements or delegates."""
    signature = _library_signature(call, callable_, repo_dir, name)
    return signature is not None and signature.returns == "boolean" and signature.key == position


def _library_signature(call: Node, callable_: _Callable, repo_dir: str, name: str):
    """The documented library method (:data:`flag_cleanup.sdk_signatures.JVM_LIBRARY`) a Kotlin
    call runs, on a receiver whose type :func:`_library_type` proves and no class of the
    repository extends, implements or delegates, or None."""
    from flag_cleanup import sdk_signatures

    receiver = _receiver_node(call, callable_.language)
    if receiver is None:
        return None
    owner = _library_type(receiver, callable_, repo_dir)
    if owner is None:
        return None
    signature = sdk_signatures.jvm_library(owner, name, _argument_count(call, callable_.language))
    if signature is None or _repository_implements(repo_dir, owner.rsplit(".", 1)[-1]):
        return None
    return signature


def _stdlib_map(target: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether a Kotlin index's target is a name bound to a standard map (declared as one, or
    built by a standard map factory), a type and factory your repository declares neither."""
    if callable_.language != "kt" or target.type != "identifier":
        return False
    found = _binding(_plain(target), target, callable_, repo_dir)
    if found is None or found.aliased:
        return False
    holder = found.declaration
    if holder is not None and any(c.type == "getter" for c in holder.named_children):
        return False  # a custom getter runs code on every read (`get() { store.clear(); … }`)
    delegate = next((c for c in holder.named_children if c.type == "property_delegate"), None) if holder is not None else None
    if delegate is not None and not re.fullmatch(
        r"by\s*lazy\s*\{\s*(?:" + "|".join(sorted(_STDLIB_MAP_FACTORIES)) + r")\s*(?:<[^>]*>)?\s*\(\s*\)\s*\}", _text(delegate).strip()
    ):
        return False  # a delegate other than `by lazy { mutableMapOf() }` may run anything
    if found.kind:
        # A declared map type may hold a repository subclass whose `get` is its own.
        return found.kind in _STDLIB_MAPS and not _declared_type(repo_dir, found.kind) and not _repository_maps(repo_dir)
    value = found.value
    callee = value.named_children[0] if value is not None and value.type == "call_expression" and value.named_children else None
    if callee is None or callee.type != "identifier" or _plain(callee) not in _STDLIB_MAP_FACTORIES:
        return False
    # A `var` may be reassigned to any map, a repository subclass's included; a `val`
    # holds only the map the factory built.
    holder = found.declaration
    if not (holder is not None and "val" in {c.type for c in holder.children}) and _repository_maps(repo_dir):
        return False
    declared = _scan(repo_dir, frozenset({_plain(callee)}), None, tolerant=True)
    return not declared.unparsed and not any(c.named(_plain(callee)) for c in declared.callables)


#: Methods that change the object they are called on.
_MUTATORS = frozenset(
    {"put", "set", "add", "remove", "clear", "putIfAbsent", "putAll", "addAll", "removeAll", "retainAll",
     "merge", "replace", "replaceAll", "getOrPut", "plusAssign", "minusAssign", "push", "pop", "offer", "poll"}
)


def _mutator(name: str) -> bool:
    return name in _MUTATORS or name.startswith("compute")


#: Logging calls that change no state a read can see. Static loggers: the class (imported by
#: name) and its methods.
_JVM_STATIC_LOGS = {
    "android.util.Log": frozenset({"v", "d", "i", "w", "e", "wtf", "println"}),
    "timber.log.Timber": frozenset({"v", "d", "i", "w", "e", "wtf"}),
}
_JVM_LOG_LEVELS = frozenset({"trace", "debug", "info", "warn", "error"})
#: Logger fields made by a known factory, `val`/`final`: (factory class, method) -> (logger
#: type, its logging methods).
_JVM_LOGGER_FACTORIES = {
    ("org.slf4j.LoggerFactory", "getLogger"): ("org.slf4j.Logger", _JVM_LOG_LEVELS),
    ("org.apache.logging.log4j.LogManager", "getLogger"): ("org.apache.logging.log4j.Logger", _JVM_LOG_LEVELS | {"fatal"}),
    ("java.util.logging.Logger", "getLogger"): (
        "java.util.logging.Logger", frozenset({"finest", "finer", "fine", "config", "info", "warning", "severe"})
    ),
    ("mu.KotlinLogging", "logger"): ("mu.KLogger", _JVM_LOG_LEVELS),
    ("io.github.oshai.kotlinlogging.KotlinLogging", "logger"): ("io.github.oshai.kotlinlogging.KLogger", _JVM_LOG_LEVELS),
}
_JVM_PURE_DEPTH = 4
#: Types whose `toString` is the library's: a value of one is inert as a log argument. FINAL
#: types only: an interface (`CharSequence`) may be implemented by a class whose `toString`
#: runs code.
_JVM_PLAIN_TYPES = frozenset(
    {"String", "Boolean", "Int", "Long", "Short", "Byte", "Char", "Double", "Float", "boolean", "int", "long",
     "short", "byte", "char", "double", "float", "Integer", "Character"}
)


def _imported_as(root: Node, language: str, simple: str, qualified: str, repo_dir: str) -> bool:
    """Whether ``simple`` names ``qualified`` in the file: imported by name (which shadows a
    type of that name elsewhere in the repository, and its own package's), or through its
    package's ``.*`` when no type of the repository has that name."""
    if _imports_from_sdk(root, language, simple, (qualified,)) is not None:
        return False
    if _explicitly_imported(root, language, qualified):
        return not _declares_type_in_file(root, simple)
    return not _declared_type(repo_dir, simple)


def _explicitly_imported(root: Node, language: str, qualified: str) -> bool:
    from flag_cleanup import cross_file_kotlin

    if language == "kt":
        for imp in (c for c in root.named_children if c.type == "import"):
            named = imp.named_children
            if named and not _text(imp).rstrip().endswith("*") and cross_file_kotlin._dotted(named[0]) == qualified and not (
                len(named) > 1 and named[-1].type == "identifier"
            ):
                return True
        return False
    for imp in (c for c in root.named_children if c.type == "import_declaration"):
        named = [c for c in imp.named_children if c.type in ("scoped_identifier", "identifier")]
        if named and _text(named[0]) == qualified and not any(c.type == "asterisk" for c in imp.named_children):
            return True
    return False


def _declares_type_in_file(root: Node, simple: str) -> bool:
    for node in _walk_nodes(root):
        if node.type in ("class_declaration", "interface_declaration", "object_declaration", "enum_declaration", "record_declaration"):
            name = node.child_by_field_name("name") or next((c for c in node.named_children if c.type in ("identifier", "type_identifier")), None)
            if name is not None and _plain(name) == simple:
                return True
    return False


def _repository_implements(repo_dir: str, simple: str) -> bool:
    """Whether a Kotlin or Java class, object or interface of the repository (named or
    anonymous) may extend, implement or delegate the type ``simple``: a value declared as
    that type may then be one of its own. A text superset of the headers that can."""
    memo = source_index.run_memo("jvm_entry_accessors.repository_implements")
    key = (source_index.checkout_root(repo_dir), simple)
    if memo is not None and key in memo:
        return memo[key]
    sources: list[str] = []
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            sources.append(Path(source.path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    # A Kotlin typealias of the type names it too (`typealias SP = android.content.SharedPreferences`).
    names = {simple}
    alias = re.compile(rf"\btypealias\s+(\w+)\s*(?:<[^>]*>)?\s*=\s*(?:[\w.]+\.)?{re.escape(simple)}\b")
    for text in sources:
        if "typealias" in text:
            names.update(alias.findall(text))
    name = re.compile(rf"(?<![\w.])(?:[\w.]+\.)?(?:{'|'.join(re.escape(n) for n in sorted(names))})\b")
    from flag_cleanup import cross_file_java, cross_file_kotlin

    # The type index parses headers whole (annotations, strings, delegation lambdas); the text
    # sections add anonymous objects and Java anonymous classes, which it does not list.
    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    names |= {alias for alias, targets in kotlin.aliases.items() if any(str(t).rsplit(".", 1)[-1] == simple for t in targets)}
    found = any(
        names & {str(t).rsplit(".", 1)[-1] for t in info.supertypes}
        for infos in (*kotlin.by_name.values(), *java.by_name.values())
        for info in infos
    ) or any(
        any(n in text for n in names) and any(name.search(section) for section in _supertype_sections(text))
        for text in sources
    )
    if memo is not None:
        memo[key] = found
    return found


def _jvm_sink(call: Node, callable_: _Callable, repo_dir: str, inert: frozenset[str]) -> bool:
    """Whether ``call`` is a known logging or printing call every argument of which is inert
    (:func:`_inert_value`): a static logger (Android's ``Log``, Timber, ``System.out``/``err``,
    Kotlin's ``println``), a method of a ``val``/``final`` logger field a known factory
    makes (``LoggerFactory.getLogger``, ``KotlinLogging.logger``, ``LogManager.getLogger``,
    ``Logger.getLogger``), or the Xposed framework's ``log`` in a module class
    (:func:`_libxposed_log`). No class of the repository may implement the logger's type, and
    a trailing lambda is never inert."""
    language = callable_.language
    if language == "kt" and any(c.type == "annotated_lambda" for c in call.named_children):
        return False
    if not all(_inert_value(a, callable_, inert, repo_dir) for a in _arguments(call, language)):
        return False
    name = _call_name(call, language)
    receiver = _receiver_node(call, language)
    root = _file_root(call)
    if receiver is None:
        if language == "kt" and name in ("println", "print"):
            return _library_name_ok(name, call, callable_, repo_dir)
        if language == "kt" and name == "log":
            return _libxposed_log(call, callable_, repo_dir)
        return False
    receiver = _parenthesised(receiver)
    spelled = re.sub(r"\s+", "", _text(receiver))
    if spelled in ("System.out", "System.err") and name in ("println", "print", "printf", "format"):
        return _library_name(language, "System", call, callable_, repo_dir)
    if receiver.type != "identifier":
        return False
    simple = _plain(receiver)
    for qualified, methods in _JVM_STATIC_LOGS.items():
        if qualified.rsplit(".", 1)[-1] == simple and name in methods:
            # "No binding found" is no proof nothing hides the logger: the name must have no
            # repository declaration of any kind, in a scope whose receivers are all known.
            if _library_name(language, simple, call, callable_, repo_dir) and _imported_as(root, language, simple, qualified, repo_dir):
                return True
    found = _binding(simple, call, callable_, repo_dir)
    holder = found.declaration if found is not None else None
    if found is None or found.aliased or holder is None or found.value is None:
        return False
    fixed = "val" in {c.type for c in holder.children} or (
        language == "java" and any(c.type == "modifiers" and "final" in _text(c).split() for c in holder.children)
    )
    value = found.value
    if not fixed or value.type not in ("call_expression", "method_invocation"):
        return False
    factory = _receiver_node(value, language)
    if factory is None or factory.type != "identifier":
        return False
    for (owner, method), (logger, levels) in _JVM_LOGGER_FACTORIES.items():
        if (
            name in levels
            and owner.rsplit(".", 1)[-1] == _plain(factory)
            and method == _call_name(value, language)
            and _imported_as(root, language, _plain(factory), owner, repo_dir)
            and not _repository_implements(repo_dir, logger.rsplit(".", 1)[-1])
        ):
            return True
    return False


def _library_name(language: str, name: str, site: Node, callable_: _Callable, repo_dir: str) -> bool:
    if language == "kt":
        return _library_name_ok(name, site, callable_, repo_dir)
    return _java_library_name_ok(name, site, callable_, repo_dir)


def _parameter_types(callable_: _Callable) -> dict[str, str]:
    return {name: kind for name, kind in callable_.parameters if name}


def _inert_value(node: Node, callable_: _Callable, inert: frozenset[str], repo_dir: str | None = None) -> bool:
    """A value that runs no code when read or printed: a literal; a parameter of a plain type
    (``String``, a primitive: its ``toString`` is the library's) or a local of the body this
    accepted (``inert``); a string template or a concatenation of those. No call, lambda,
    property or field read (a getter may run), ``this``.

    Kotlin, with ``repo_dir``, also: a ``const val`` in scope (a constant has no getter);
    a level constant of Android's ``Log``; the class name of ``this``
    (:func:`_inert_class_name`); and ``if (c) a else b`` over inert parts, its condition
    one :func:`_inert_condition` accepts."""
    node = _parenthesised(node)
    if node.type in _PLAIN_LITERALS or node.type == "number_literal" or (
        node.type == "identifier" and _plain(node) in ("true", "false", "null")
    ):
        return True
    if node.type in _STRING_LITERALS:
        accepted = (lambda hole: _log_read_hole(hole, callable_, repo_dir)) if repo_dir is not None and callable_.language == "kt" else None
        return all(_inert_name(n, callable_, inert, repo_dir) for n in _string_holes(node, accepted))
    if node.type == "identifier":
        if _inert_name(_plain(node), callable_, inert, repo_dir):
            return True
        return repo_dir is not None and callable_.language == "kt" and _kotlin_constant(node, callable_, repo_dir)
    if node.type == "binary_expression" and _operator(node) == "+" and len(node.named_children) == 2:
        return all(_inert_value(c, callable_, inert, repo_dir) for c in node.named_children)
    if repo_dir is None or callable_.language != "kt":
        return False
    if node.type == "navigation_expression":
        return _log_level(node, callable_, repo_dir) or _inert_class_name(node, callable_, repo_dir)
    if node.type == "if_expression":
        parts = node.named_children
        if len(parts) != 3 or "else" not in {c.type for c in node.children}:
            return False
        branches = [_single_expression(b) for b in parts[1:]]
        return _inert_condition(parts[0], callable_, inert, repo_dir) and all(
            b is not None and _inert_value(b, callable_, inert, repo_dir) for b in branches
        )
    return False


def _generated_build_config(node: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether ``BuildConfig`` here can only be a generated class (:func:`_library_name_ok`)."""
    return _library_name_ok("BuildConfig", node, callable_, repo_dir)


def _single_expression(branch: Node) -> Node | None:
    """The one expression a Kotlin ``if`` branch is (``a`` or ``{ a }``), or None."""
    if branch.type == "control_structure_body" and len(branch.named_children) == 1:
        branch = branch.named_children[0]
    if branch.type != "block":
        return branch
    parts = [c for c in branch.named_children if c.type not in _JVM_COMMENTS]
    if len(parts) == 1 and parts[0].type == "statements":
        parts = [c for c in parts[0].named_children if c.type not in _JVM_COMMENTS]
    return parts[0] if len(parts) == 1 else None


def _kotlin_constant(node: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether a Kotlin name resolves to a ``const val``: a compile-time constant, inlined
    where it is read, which no getter can stand behind. Every repository declaration the
    name may resolve to at that site must be one (:func:`_name_refusal`), and so must the
    one it resolves to lexically."""
    name = _plain(node)
    _functions, why = _name_refusal(name, node, callable_, repo_dir, allow="const")
    if why is not None:
        return False
    found = _kotlin_binding(name, node, repo_dir)
    declaration = found.declaration if found is not None else None
    if declaration is None or declaration.type != "property_declaration":
        return False
    modifiers = next((c for c in declaration.named_children if c.type == "modifiers"), None)
    return modifiers is not None and "const" in _text(modifiers).split() and "val" in {c.type for c in declaration.children}


#: Android's ``Log`` priority constants (``public static final int``).
_ANDROID_LOG_LEVELS = frozenset({"VERBOSE", "DEBUG", "INFO", "WARN", "ERROR", "ASSERT"})


def _log_level(node: Node, callable_: _Callable, repo_dir: str) -> bool:
    """``Log.INFO`` and its siblings, ``Log`` being Android's (imported, no repository type
    of the name, no value of the name in scope)."""
    parts = node.named_children
    if len(parts) != 2 or parts[0].type != "identifier" or parts[1].type != "identifier":
        return False
    if _plain(parts[0]) != "Log" or _plain(parts[1]) not in _ANDROID_LOG_LEVELS:
        return False
    if "".join(c.type for c in node.children if not c.is_named) != ".":
        return False
    return _library_name_ok("Log", node, callable_, repo_dir) and _imported_as(_file_root(node), "kt", "Log", "android.util.Log", repo_dir)


#: The class name of ``this``, read through the standard library's reflection: ``KClass``
#: and ``Class`` are final library types whose ``simpleName`` runs no repository code.
_CLASS_NAMES = frozenset(
    {"this::class.simpleName", "this::class.qualifiedName", "this::class.java.simpleName", "this::class.java.name",
     "javaClass.simpleName", "javaClass.name", "this.javaClass.simpleName", "this.javaClass.name"}
)


def _inert_class_name(node: Node, callable_: _Callable, repo_dir: str) -> bool:
    """``this::class.simpleName``, ``javaClass.simpleName`` and the like. ``java`` and
    ``javaClass`` are the standard library's extension properties, so each spelled must be
    a library name (:func:`_library_name_ok`); ``simpleName`` and ``name`` are members of
    the library's final ``KClass``/``Class``, which always win."""
    spelled = "".join(_text(node).split())
    if spelled not in _CLASS_NAMES:
        return False
    for name in ("java", "javaClass"):
        if name in re.split(r"[.:]+", spelled) and not _library_name_ok(name, node, callable_, repo_dir):
            return False
    return True


def _inert_condition(node: Node, callable_: _Callable, inert: frozenset[str], repo_dir: str) -> bool:
    """A Kotlin condition that runs no code: a boolean literal; a ``Boolean`` parameter or an
    inert local; ``!``, ``&&`` and ``||`` of those; ``x == null`` / ``x != null`` of a
    parameter or local (a reference test, never ``equals``); or a constant of Android's
    generated ``BuildConfig`` (a ``static final`` field) when the repository declares no type
    of that name."""
    node = _parenthesised(node)
    while node.type == "parenthesized_expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    if node.type == "identifier":
        name = _plain(node)
        if name in ("true", "false"):
            return True
        kind = _parameter_types(callable_).get(name)
        return name in inert or (kind is not None and kind.rstrip("?") in ("Boolean", "boolean") and not _repository_type(repo_dir, kind.rstrip("?")))
    if node.type in ("unary_expression", "prefix_expression") and _operator(node) == "!" and len(node.named_children) == 1:
        return _inert_condition(node.named_children[0], callable_, inert, repo_dir)
    if node.type in ("binary_expression", "conjunction_expression", "disjunction_expression") and len(node.named_children) == 2:
        operator = _operator(node)
        left, right = node.named_children
        if operator in ("&&", "||"):
            return _inert_condition(left, callable_, inert, repo_dir) and _inert_condition(right, callable_, inert, repo_dir)
        if operator in ("==", "!="):
            if _plain(right) == "null" and right.type == "identifier":
                value = left
            elif _plain(left) == "null" and left.type == "identifier":
                value = right
            else:
                return False
            if value.type != "identifier":
                return False
            name = _plain(value)
            return name in inert or name in _parameter_types(callable_) or name in _locals_of(callable_)
        return False
    if node.type == "navigation_expression":
        parts = node.named_children
        return (
            len(parts) == 2
            and parts[0].type == "identifier"
            and _plain(parts[0]) == "BuildConfig"
            and parts[1].type == "identifier"
            and re.fullmatch(r"[A-Z][A-Z0-9_]*", _plain(parts[1])) is not None
            and "".join(c.type for c in node.children if not c.is_named) == "."
            and _generated_build_config(node, callable_, repo_dir)
        )
    return False


def _inert_name(name: str, callable_: _Callable, inert: frozenset[str], repo_dir: str | None = None) -> bool:
    """A local this accepted, or a parameter of a plain library type (``String``, a
    primitive) that the repository does not also declare (a repository ``String`` of the
    caller's package would be what the parameter is)."""
    if name in inert:
        return True
    kind = _parameter_types(callable_).get(name)
    return kind is not None and kind.rstrip("?") in _JVM_PLAIN_TYPES and repo_dir is not None and not _repository_type(repo_dir, kind.rstrip("?"))


def _repository_type(repo_dir: str, name: str) -> bool:
    """Whether the repository may declare a type (class, object, interface, typealias, Java
    type, nested or not) of this simple name. Memoised per transform."""
    memo = source_index.transform_memo("jvm_entry_accessors.repository_type")
    key = (source_index.checkout_root(repo_dir), name)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import cross_file_java, cross_file_kotlin

    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    found = (
        _declared_type(repo_dir, name)
        or name in kotlin.aliases
        or kotlin.may_declare_type(name)
        or java.spelled_where_unparsed(name)
    )
    if memo is not None:
        memo[key] = found
    return found


def _string_holes(node: Node, accepted=None) -> list[str]:
    """The names a Kotlin string template reads (``$x``, ``${x}``); ``["<code>"]`` for a hole
    that is not a bare name (``${f()}``, ``${a.b}``), which no caller accepts. A hole whose
    one expression ``accepted`` returns true for is left out."""
    holes: list[str] = []
    for child in node.named_children:
        if child.type == "interpolation":
            inner = [c for c in child.named_children]
            if accepted is not None and len(inner) == 1 and accepted(inner[0]):
                continue
            holes.append(_plain(inner[0]) if len(inner) == 1 and inner[0].type == "identifier" else "<code>")
    text = "".join(_text(c) for c in node.named_children if c.type == "string_content")
    holes.extend(re.findall(r"(?<!\\)\$([A-Za-z_]\w*)", text))
    return holes


def _body_statements(callable_: _Callable) -> list[Node] | None:
    """The statements of a block body, or ``[]`` for a Kotlin expression body."""
    body = callable_.body
    if body is None:
        return None
    if callable_.language == "kt":
        if body.type == "function_body" and any(c.type == "=" for c in body.children):
            return []
        block = body.named_children[0] if body.type == "function_body" and body.named_children else body
        if block.type != "block":
            return None
        parts = [c for c in block.named_children if c.type not in _JVM_COMMENTS]
        if len(parts) == 1 and parts[0].type == "statements":
            parts = [c for c in parts[0].named_children if c.type not in _JVM_COMMENTS]
        return parts
    if body.type != "block":
        return None
    return [c for c in body.named_children if c.type not in _JVM_COMMENTS]


def _body_refusal(callable_: _Callable, repo_dir: str, *, returns_read: bool = True, depth: int = 0, stack: tuple = ()) -> str | None:
    """Why ``callable_``'s body is not a sequence of allowed statements followed by one
    return (of the read, judged by the key proof; of an inert value or nothing, for a pure
    helper when ``returns_read`` is false). Allowed before it, and nothing else:

    - a known logging call as a statement, its arguments inert (:func:`_jvm_sink`);
    - a local ``val`` (Kotlin) or a local variable (Java) bound to an inert value, which
      later statements may read; or, once, bound to the read the final ``return`` hands back;
    - a call, as a statement, that can only run the repository's own pure functions
      (:func:`_pure_call`), or a private function-typed property proven a sink
      (:func:`_function_property_refusal`);
    - a Kotlin ``if`` whose condition runs no code and whose branches hold only these.

    Any other statement (an assignment, an ``if``, a loop, a ``try``, a call bound or
    tested), a second ``return`` anywhere, or a lambda refuses."""
    statements = _body_statements(callable_)
    if statements is None:
        return "has a body this cannot read as statements"
    language = callable_.language
    if not statements:
        if not returns_read and callable_.body is not None:
            expression = [c for c in callable_.body.named_children if c.type not in _JVM_COMMENTS]
            if expression and not _inert_value(expression[0], callable_, frozenset(), repo_dir):
                value = _parenthesised(expression[0])
                if value.type not in ("call_expression", "method_invocation"):
                    return "returns a value this cannot prove inert"
                why = _pure_call(value, callable_, repo_dir, depth, stack, frozenset())
                if why is not None:
                    return f"returns `{_text(value)[:60]}`, which {why}"
        return None  # an expression body: the read itself (judged by the key proof)
    final = statements[-1]
    is_return = final.type in ("return_expression", "return_statement")
    if returns_read and not is_return:
        return "does not end in a return of the read"
    returned = None
    if is_return and final.named_children:
        returned = _parenthesised(final.named_children[0])
    inert: set[str] = set()
    read_vals: set[str] = set()
    for statement in (statements[:-1] if is_return else statements):
        if statement.type == "property_declaration" and language == "kt":
            names = [c for c in statement.named_children if c.type == "variable_declaration"]
            ident = next((c for c in names[0].named_children if c.type == "identifier"), None) if len(names) == 1 else None
            value = next((c for c in statement.named_children if c.type not in ("variable_declaration", "modifiers")), None)
            if ident is None or value is None or "val" not in {c.type for c in statement.children} or "by" in {c.type for c in statement.children}:
                return "declares a local this cannot read"
            if _inert_value(value, callable_, frozenset(inert), repo_dir):
                inert.add(_plain(ident))
                continue
            if _sdk_chain(value, callable_, repo_dir)[0] is not None:
                continue  # the SDK's own singleton client
            if returns_read and not read_vals and returned is not None and returned.type == "identifier" and _plain(returned) == _plain(ident) and not _has_code(value):
                read_vals.add(_plain(ident))  # `val enabled = <read>; …; return enabled`
                continue
            return f"binds `{_plain(ident)}` to a value that may run code"
        if statement.type == "local_variable_declaration" and language == "java":
            declarators = [c for c in statement.named_children if c.type == "variable_declarator"]
            for declarator in declarators:
                ident = declarator.child_by_field_name("name")
                value = declarator.child_by_field_name("value")
                if ident is not None and value is not None and _inert_value(value, callable_, frozenset(inert), repo_dir):
                    inert.add(_text(ident))
                    continue
                if ident is not None and value is not None and _sdk_chain(value, callable_, repo_dir)[0] is not None:
                    continue  # the SDK's own singleton client (`OpenFeatureAPI.getInstance().getClient()`)
                return f"binds `{_text(ident) if ident is not None else '?'}` to a value that may run code"
            continue
        why = _side_statement_refusal(statement, callable_, repo_dir, frozenset(inert | read_vals), depth, stack)
        if why is not None:
            return why
    for node in _walk_nodes(callable_.body):
        if node.type in ("return_expression", "return_statement") and node.id != final.id:
            return "returns from more than one place"
        if node.type in ("lambda_literal", "anonymous_function", "object_literal", "lambda_expression"):
            return "holds a lambda or an object"
    if not returns_read and returned is not None and not _inert_value(returned, callable_, frozenset(inert), repo_dir):
        return "returns a value this cannot prove inert"
    return None


def _has_code(node: Node) -> bool:
    """Whether an expression holds a lambda or an object (code that may run later)."""
    return any(n.type in ("lambda_literal", "anonymous_function", "object_literal", "lambda_expression") for n in _walk_nodes(node))


def _pure_expression_call(node: Node, callable_: _Callable, repo_dir: str, depth: int, stack: tuple) -> bool:
    node = _parenthesised(node)
    return node.type in ("call_expression", "method_invocation") and _pure_call(node, callable_, repo_dir, depth, stack, frozenset()) is None


def _pure_call(call: Node, callable_: _Callable, repo_dir: str, depth: int, stack: tuple, inert: frozenset[str]) -> str | None:
    """Why a call is not one that can only run the repository's own pure functions, or None.

    Repository-only: unqualified or on ``this``, declared (under every declaration of the
    name in the repository) in the caller's own class, or at the top level of its package
    or of the package an explicit import of the name names (:func:`_repository_import`);
    the caller's class has no supertype the repository does not declare, and the file
    imports nothing else of that name and nothing with ``*``. A call on a repository
    ``object`` is judged by :func:`_object_call_refusal`. Pure: every such declaration's
    body passes :func:`_body_refusal` as a helper, to a depth of four; its arguments inert."""
    language = callable_.language
    name = _call_name(call, language)
    receiver = _receiver_node(call, language)
    if not name:
        return "calls something this cannot name"
    if language == "kt" and receiver is not None and receiver.type == "identifier":
        return _object_call_refusal(call, receiver, callable_, repo_dir, depth, stack, inert)
    if receiver is not None and _parenthesised(receiver).type not in ("this_expression", "this"):
        return f"calls `{name}` on `{_text(receiver)}`, which is no known logging call"
    if language == "kt" and any(c.type == "annotated_lambda" for c in call.named_children):
        return f"hands `{name}` a lambda"
    if not all(_inert_value(a, callable_, inert, repo_dir) for a in _arguments(call, language)):
        return f"hands `{name}` an argument that may run code"
    if depth >= _JVM_PURE_DEPTH:
        return f"calls `{name}` through more functions than this follows"
    if language == "kt":
        # Every repository declaration the name may resolve to here, of any kind, is a
        # candidate unless a closed argument excludes it (:func:`_name_refusal`); every
        # candidate must be a function, and every one is judged.
        functions, why = _name_refusal(name, call, callable_, repo_dir)
        if why is not None:
            return f"calls `{name}`, which {why.removeprefix(f'names `{name}`, which ')}" if why.startswith(f"names `{name}`, which ") else why
        if not functions:
            return f"calls `{name}`, which is no known logging call and no function of the repository the call can see"
        declared = _scan(repo_dir, frozenset({name}), None, tolerant=True)
        if declared.unparsed:
            return f"calls `{name}`, which a file that does not parse may declare"
        by_where = {c.where: c for c in declared.callables if c.named(name)}
        for decl in functions:
            callee = by_where.get((decl.path, decl.at))
            if callee is None:
                return f"calls `{name}`, whose declaration at {os.path.relpath(decl.path)} this cannot read"
            if callee.where in stack:
                return f"calls `{name}`, which calls itself"
            if callee.body is None:
                return f"calls `{name}`, whose body cannot be read"
            why = _target_refusal(callee, repo_dir, callable_)
            if why is not None:
                return f"calls `{name}`, which {why}"
            why = _body_refusal(callee, repo_dir, returns_read=False, depth=depth + 1, stack=stack + (callee.where,))
            if why is not None:
                return f"calls `{name}`, which {why}"
        return None
    root = _file_root(call)
    imported = None
    if _imports_name_or_star(root, language, name):
        return f"calls `{name}`, which an import of the file may name"
    if callable_.enclosing and not _repository_supertypes_only(callable_, repo_dir):
        return f"calls `{name}` in a class with a supertype outside the repository, which may declare it"
    declared = _scan(repo_dir, frozenset({name}), None, tolerant=True)
    if declared.unparsed:
        return f"calls `{name}`, which a file that does not parse may declare"
    callees = [c for c in declared.callables if c.named(name)]
    if not callees:
        return f"calls `{name}`, which is no known logging call and no function of the repository"
    owned = [c for c in callees if c.enclosing and c.enclosing == callable_.enclosing and c.where[0] == callable_.where[0]]
    if owned:
        # A member of the caller's own class is what an unqualified call runs, ahead of any
        # top-level function or import of the name; a private one cannot be overridden either.
        callees = owned if all(_is_private(c) for c in owned) else owned + [c for c in callees if c.enclosing and c not in owned]
    for callee in callees:
        own = callee.enclosing == callable_.enclosing and callee.where[0] == callable_.where[0]
        package = callee.top_level and callee.package in (callable_.package, imported)
        if callee.enclosing and not own:
            # Another class's member of that name (an override, a same-named method) may be
            # what runs: it must be pure too.
            pass
        elif not (own or package):
            return f"calls `{name}`, declared outside the caller's class and package"
        if callee.where in stack:
            return f"calls `{name}`, which calls itself"
        if callee.body is None:
            return f"calls `{name}`, whose body cannot be read"
        why = _target_refusal(callee, repo_dir, callable_)
        if why is not None:
            return f"calls `{name}`, which {why}"
        why = _body_refusal(callee, repo_dir, returns_read=False, depth=depth + 1, stack=stack + (callee.where,))
        if why is not None:
            return f"calls `{name}`, which {why}"
    return None


def _is_private(callable_: _Callable) -> bool:
    return any(c.type == "modifiers" and "private" in _text(c).split() for c in callable_.node.children)


def _imports_name_or_star(root: Node, language: str, name: str) -> bool:
    from flag_cleanup import cross_file_kotlin

    if language == "kt":
        for imp in (c for c in root.named_children if c.type == "import"):
            named = imp.named_children
            if _text(imp).rstrip().endswith("*"):
                return True
            target = cross_file_kotlin._dotted(named[0]) if named else ""
            alias = _plain(named[-1]) if len(named) > 1 and named[-1].type == "identifier" else None
            if (alias or target.rsplit(".", 1)[-1]) == name:
                return True
        return False
    for imp in (c for c in root.named_children if c.type == "import_declaration"):
        if any(c.type == "asterisk" for c in imp.named_children):
            return True
        named = [c for c in imp.named_children if c.type in ("scoped_identifier", "identifier")]
        if named and _text(named[0]).rsplit(".", 1)[-1] == name:
            return True
    return False


def _repository_supertypes_only(callable_: _Callable, repo_dir: str) -> bool:
    """Whether every supertype of the caller's class is one the repository declares."""
    node = callable_.node.parent
    while node is not None and node.type not in ("class_declaration", "object_declaration", "companion_object", "enum_declaration", "interface_declaration"):
        node = node.parent
    if node is None:
        return True
    supertypes: list[str] = []
    for child in node.children:
        if child.type in ("delegation_specifiers", "superclass", "super_interfaces", "extends_interfaces"):
            for t in _walk_nodes(child):
                if t.type in ("user_type", "type_identifier", "scoped_type_identifier"):
                    supertypes.append(re.sub(r"<.*", "", _text(t), flags=re.S).rsplit(".", 1)[-1].strip())
                    break
            for t in (c for c in _walk_nodes(child) if c.type in ("delegation_specifier", "type_list")):
                for u in t.named_children:
                    supertypes.append(re.sub(r"<.*", "", _text(u), flags=re.S).split("(")[0].rsplit(".", 1)[-1].strip())
    return all(s and _declared_type(repo_dir, s) for s in supertypes)


def _allowed_statement_call(call: Node, callable_: _Callable, repo_dir: str) -> bool:
    """A call whose value nothing reads that the body rule accepts: a known logging call, a
    private function-typed property proven a sink, or a repository-only pure call, reading
    only literals, plain parameters and locals."""
    return _statement_call_why(call, callable_, repo_dir) is None


def _statement_call_why(call: Node, callable_: _Callable, repo_dir: str) -> str | None:
    """Why :func:`_allowed_statement_call` does not accept ``call``, or None."""
    inert = frozenset(_locals_of(callable_))
    if _jvm_sink(call, callable_, repo_dir, inert):
        return None
    if callable_.language == "kt" and _invoked_property(call) is not None:
        return _function_property_refusal(call, callable_, repo_dir, inert, 0, ())
    return _pure_call(call, callable_, repo_dir, 0, (), inert)


def _interpolation_why(body: Node, parameter: str, callable_: _Callable, repo_dir: str) -> str:
    """For a refusal of a Kotlin template holding the key: when the template is a whole
    argument of a statement call this could not prove harmless, ``" handed to `f`, which
    <why>"``; else ``""``."""
    pattern = re.compile(rf"\${re.escape(parameter)}\b")
    for node in _walk_nodes(body):
        if node.type not in ("string_literal", "multiline_string_literal") or not pattern.search(_text(node)):
            continue
        argument = node.parent
        arguments = argument.parent if argument is not None and argument.type == "value_argument" else None
        call = arguments.parent if arguments is not None and arguments.type == "value_arguments" else None
        if call is None or call.type != "call_expression" or _result(call, callable_) != "discarded":
            return ""
        why = _statement_call_why(call, callable_, repo_dir)
        return f" handed to `{_call_name(call, 'kt') or _text(call)[:30]}`, which {why}" if why else ""
    return ""


# --- what a followed Kotlin name can resolve to -------------------------------------------


def _annotated(node: Node) -> bool:
    """Whether a Kotlin declaration carries an annotation (``@JvmName``, ``@JvmStatic``, …),
    which may rename it for Java callers or change how it is called."""
    modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
    return modifiers is not None and any(c.type == "annotation" for c in modifiers.named_children)


def _open_file(node: Node) -> bool:
    """Whether a file on a followed chain is one this does not read: any spelling of
    ``context(`` (context receivers, which this grammar does not parse; a comment or string
    spelling it over-refuses), any parse error, a star import or an import alias (either
    may bring in a declaration of any name). Memoised by text."""
    from flag_cleanup import cross_file_kotlin

    root = _file_root(node)
    text = _text(root)
    memo = source_index.transform_memo("jvm_entry_accessors.open_file")
    key = hash(text)
    if memo is not None and key in memo:
        return memo[key]
    found = (
        re.search(r"\bcontext\s*\(", text) is not None
        or any(n.type == "ERROR" for n in _walk_nodes(root))
        or any(imp.star or imp.local != imp.target.rsplit(".", 1)[-1] for imp in cross_file_kotlin._imports(root))
    )
    if memo is not None:
        memo[key] = found
    return found


def _defaults_refusal(callee: _Callable, repo_dir: str) -> str | None:
    """Why a Kotlin callee's default arguments may run code when a call leaves them out."""
    if callee.language != "kt":
        return None
    parameters = next((c for c in callee.node.named_children if c.type == "function_value_parameters"), None)
    children = list(parameters.children) if parameters is not None else []
    for index, child in enumerate(children):
        if child.type == "=" and index + 1 < len(children):
            value = children[index + 1]
            if not _inert_value(value, callee, frozenset(), repo_dir):
                return f"has a default argument that may run code (`{_text(value)[:40]}`)"
    return None


#: Initialisers that run no code of the repository: an empty standard collection.
_EMPTY_FACTORIES = frozenset(
    {"mutableMapOf", "hashMapOf", "linkedMapOf", "mutableListOf", "arrayListOf", "mutableSetOf", "hashSetOf",
     "linkedSetOf", "emptyMap", "emptyList", "emptySet", "mapOf", "listOf", "setOf"}
)


def _inert_initializer(value: Node) -> bool:
    value = _parenthesised(value)
    if _plain_literal(value) or value.type == "number_literal" or value.type == "lambda_literal":
        return True
    if value.type in _STRING_LITERALS:
        return not any(c.type == "interpolation" for c in value.named_children) and "$" not in _text(value)
    if value.type == "call_expression" and value.named_children and value.named_children[0].type == "identifier":
        arguments = next((c for c in value.named_children if c.type == "value_arguments"), None)
        return (
            _plain(value.named_children[0]) in _EMPTY_FACTORIES
            and (arguments is None or not arguments.named_children)
            and not any(c.type == "annotated_lambda" for c in value.named_children)
        )
    return False


def _static_init_refusal(owner: Node) -> str | None:
    """Why first touching a Kotlin ``object`` (its body) or a file's facade (its top level) may
    run code: an ``init`` block, a companion, a delegated property, an initialiser that is not
    a literal, a lambda or an empty standard collection, or a file annotation."""
    if owner.type == "source_file":
        members = list(owner.named_children)
        if any(c.type == "file_annotation" for c in members):
            return "is in a file with a file annotation"
    else:
        body = next((c for c in owner.named_children if c.type == "class_body"), None)
        members = list(body.named_children) if body is not None else []
    for member in members:
        if member.type in ("anonymous_initializer", "companion_object"):
            return "runs an initialiser when first used"
        if member.type != "property_declaration":
            continue
        if any(c.type == "property_delegate" for c in member.named_children):
            return "holds a delegated property, which runs code when first used"
        value = next((c for c in member.named_children if c.type not in ("variable_declaration", "modifiers", "getter", "setter", "type_constraints")), None)
        if value is not None and not _inert_initializer(value):
            return f"initialises a property with code that runs when first used (`{_text(value)[:40]}`)"
    return None


def _target_refusal(target: _Callable, repo_dir: str, caller: _Callable) -> str | None:
    """Why a followed Kotlin declaration cannot be judged by its body alone: an annotation, a
    default argument that runs code, context receivers in its file, or an initialiser its first
    use runs (its object's, or its file facade's when it is top-level)."""
    if target.language != "kt":
        return None
    if _open_file(target.node):
        return "is in a file this does not read (context receivers, a parse error, a star import or an import alias)"
    if _annotated(target.node):
        return "carries an annotation"
    why = _defaults_refusal(target, repo_dir)
    if why is not None:
        return why
    if target.top_level:
        return _static_init_refusal(_file_root(target.node))
    holder = target.node.parent
    while holder is not None and holder.type not in ("class_declaration", "object_declaration", "companion_object", "object_literal"):
        holder = holder.parent
    if holder is not None and holder.type in ("object_declaration", "companion_object"):
        inside = caller.where[0] == target.where[0] and holder.start_byte <= caller.where[1] < holder.end_byte
        if not inside:  # not already running inside that object
            return _static_init_refusal(holder)
    return None


# --- resolution: what a followed Kotlin name can be ----------------------------------------
#
# A followed name is accepted only when EVERY repository declaration of that name, of any
# kind, is either judged (a function whose body passes) or excluded by one of three closed
# arguments (:func:`_candidates`), and the call site's implicit receivers are all known
# (:func:`_kotlin_receivers`). Nothing is enumerated as "what could shadow": a declaration
# not positively excluded is a candidate, and a candidate that is not a function refuses.


@dataclass(frozen=True)
class _Decl:
    """One repository declaration of a name, of any kind."""

    path: str
    package: str
    #: "function", "value" (property, parameter, local, enum entry) or "type" (class,
    #: object, companion, interface, typealias, Java type).
    kind: str
    #: Innermost class-like owner's simple name (a companion counts as its class, an
    #: anonymous object as ``_UNKNOWN``), or None when top-level or local.
    owner: str | None
    top_level: bool
    #: (start, end) bytes of the function, lambda or block a local is visible in.
    scope: tuple[int, int] | None
    #: A function or property declared with a receiver type.
    receiver: bool
    #: A Kotlin ``const val``.
    const: bool
    java: bool
    #: Start byte of the declaring node (a property's ``property_declaration``).
    at: int
    #: A member another declaration may override or implement: ``open``, ``abstract`` or
    #: ``override``, or declared in an interface.
    virtual: bool = False


_KT_DECLARING = frozenset(
    {"function_declaration", "variable_declaration", "parameter", "class_parameter", "catch_block", "setter",
     "class_declaration", "object_declaration", "companion_object", "type_alias", "enum_entry"}
)
_KT_TYPES = frozenset({"class_declaration", "object_declaration", "companion_object", "type_alias", "enum_entry"})
_KT_LOCAL_SCOPES = frozenset(
    {"function_body", "lambda_literal", "anonymous_function", "function_value_parameters", "lambda_parameters",
     "catch_block", "for_statement", "setter", "getter", "block"}
)
_JAVA_DECLARING = {
    "method_declaration": "function",
    "constructor_declaration": "type",
    "class_declaration": "type",
    "interface_declaration": "type",
    "enum_declaration": "type",
    "record_declaration": "type",
    "annotation_type_declaration": "type",
    "variable_declarator": "value",
    "formal_parameter": "value",
    "spread_parameter": "value",
    "enum_constant": "value",
    "catch_formal_parameter": "value",
    "inferred_parameters": "value",
}


def _all_declarations(repo_dir: str, name: str) -> tuple[tuple[_Decl, ...], bool]:
    """Every Kotlin and Java declaration of ``name`` in the repository, of any kind, and
    whether some file spelling it could not be read or spells it inside a parse error (then
    anything may be declared there). Memoised per transform."""
    memo = source_index.transform_memo("jvm_entry_accessors.all_declarations")
    key = (source_index.checkout_root(repo_dir), name)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import cross_file_java, cross_file_kotlin

    word = re.compile(rf"\b{re.escape(name)}\b")
    found: list[_Decl] = []
    unknown = False
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unknown = True
            continue
        if not word.search(text):
            continue
        java = source.path.suffix == ".java"
        root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
        package = cross_file_java._package(root) if java else cross_file_kotlin._package(root)
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type in ("import", "package_header", "import_list", "import_declaration", "package_declaration"):
                continue
            stack.extend(node.children)
            if node.type == "ERROR" and _may_declare(_text(node), name):
                unknown = True
            if node.type not in ("identifier", "type_identifier") or _plain(node) != name or node.parent is None:
                continue
            decl = (_java_decl if java else _kotlin_decl)(node, str(source.path), package)
            if decl is not None:
                found.append(decl)
    result = (tuple(found), unknown)
    if memo is not None:
        memo[key] = result
    return result


def _may_declare(text: str, name: str) -> bool:
    """Whether unparsed ``text`` may declare ``name``: it spells the name somewhere other
    than as a qualifier (``Timber.d(…)``, ``Timber?.x``, ``Timber::class``). A declared name
    is never followed by ``.`` or ``::`` in either language: a class, object, interface,
    alias, function, property, parameter, enum entry or label name is followed by its
    parameters, type, body, a comma or nothing; an extension ``fun Timber.f()`` declares
    ``f``. A backquoted spelling counts as a possible declaration."""
    for match in re.finditer(rf"(?<![\w`]){re.escape(name)}(?![\w`])", text):
        if not re.match(r"\s*(?:\?\.|\.|::)", text[match.end():]):
            return True
    return bool(re.search(rf"`{re.escape(name)}`", text))


def _owner_name(node: Node) -> str:
    if node.type == "companion_object":
        outer = node.parent
        while outer is not None and outer.type not in ("class_declaration", "object_declaration"):
            outer = outer.parent
        node = outer if outer is not None else node
    if node.type == "object_literal":
        return _UNKNOWN
    ident = next((c for c in node.named_children if c.type in ("identifier", "type_identifier")), None)
    return _plain(ident) if ident is not None else _UNKNOWN


def _kotlin_decl(node: Node, path: str, package: str) -> _Decl | None:
    parent = node.parent
    if parent.type not in _KT_DECLARING:
        return None
    if parent.type == "function_declaration" and parent.child_by_field_name("name") is not None and parent.child_by_field_name("name").id != node.id:
        return None
    if parent.type != "function_declaration" and next((c for c in parent.named_children if c.type in ("identifier", "type_identifier")), None) != node:
        return None
    kind = "function" if parent.type == "function_declaration" else "type" if parent.type in _KT_TYPES else "value"
    holder = parent.parent if parent.type == "variable_declaration" else parent
    receiver = False
    const = False
    if parent.type == "function_declaration":
        receiver = _kotlin_extension(parent)
    elif holder is not None and holder.type == "property_declaration":
        before = [c for c in holder.children if c.start_byte < parent.start_byte]
        receiver = any(c.type == "." or c.type in ("user_type", "nullable_type", "parenthesized_type", "function_type") for c in before)
        modifiers = next((c for c in holder.named_children if c.type == "modifiers"), None)
        const = modifiers is not None and "const" in _text(modifiers).split() and "val" in {c.type for c in holder.children}
    at = holder.start_byte if holder is not None else parent.start_byte
    virtual = _virtual_member(holder if holder is not None and holder.type == "property_declaration" else parent)
    outer = parent if parent.type in ("catch_block", "setter") else parent.parent
    while outer is not None:
        if outer.type in _KT_LOCAL_SCOPES:
            scope = outer
            while scope.parent is not None and scope.type not in ("function_declaration", "lambda_literal", "anonymous_function", "catch_block", "for_statement", "setter", "getter"):
                scope = scope.parent
            return _Decl(path, package, kind, None, False, (scope.start_byte, scope.end_byte), receiver, const, False, at, virtual)
        if outer.type in ("class_body", "enum_class_body"):
            return _Decl(path, package, kind, _owner_name(outer.parent), False, None, receiver, const, False, at, virtual)
        if outer.type in ("class_declaration", "object_declaration") and parent.type == "class_parameter":
            return _Decl(path, package, kind, _owner_name(outer), False, None, receiver, const, False, at, virtual)
        if outer.type == "source_file":
            return _Decl(path, package, kind, None, True, None, receiver, const, False, at, virtual)
        outer = outer.parent
    return _Decl(path, package, kind, None, True, None, receiver, const, False, at, virtual)


def _virtual_member(node: Node) -> bool:
    """Whether a Kotlin declaration may be overridden or implemented elsewhere: ``open``,
    ``abstract`` or ``override``, or a member of an interface."""
    modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
    if modifiers is not None and {"open", "abstract", "override"} & set(_text(modifiers).split()):
        return True
    outer = node.parent
    while outer is not None and outer.type not in ("class_declaration", "object_declaration", "companion_object", "source_file", "function_body", "lambda_literal"):
        outer = outer.parent
    return outer is not None and outer.type == "class_declaration" and _is_interface(outer)


def _is_interface(node: Node) -> bool:
    return any(c.type == "interface" for c in node.children)


def _final_class(node: Node) -> bool:
    """Whether a Kotlin class can have no subclass and no entry body this does not see: no
    ``open``, ``abstract`` or ``sealed``, not an interface, and, for an enum class, no entry
    with a body. Objects and companion objects are final."""
    if node.type != "class_declaration":
        return True
    if _is_interface(node):
        return False
    modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
    if modifiers is not None and {"open", "abstract", "sealed"} & set(_text(modifiers).split()):
        return False
    body = next((c for c in node.named_children if c.type == "enum_class_body"), None)
    return body is None or not any(e.type == "enum_entry" and any(c.type == "class_body" for c in e.named_children) for e in body.named_children)


def _opened_class(node: Node, repo_dir: str) -> bool:
    """Whether a Kotlin class without ``open`` may still have a subclass: it carries an
    annotation (a compiler plugin such as all-open or kotlin-spring opens annotated classes
    and their members), or any repository class names it as a supertype
    (:func:`_repository_implements`, a text superset that covers every way a class was
    opened without modelling any of them)."""
    return _annotated(node) or _repository_implements(repo_dir, _owner_name(node))


def _java_decl(node: Node, path: str, package: str) -> _Decl | None:
    parent = node.parent
    kind = _JAVA_DECLARING.get(parent.type)
    if kind is None:
        return None
    named = parent.child_by_field_name("name")
    if named is not None and named.id != node.id:
        return None
    outer = parent.parent
    while outer is not None:
        if outer.type in ("block", "lambda_expression", "formal_parameters", "catch_clause", "constructor_body", "for_statement", "enhanced_for_statement"):
            return _Decl(path, package, kind, None, False, (outer.start_byte, outer.end_byte), False, False, True, parent.start_byte)
        if outer.type in ("class_body", "interface_body", "enum_body", "enum_body_declarations", "record_declaration_body"):
            owner = outer.parent
            while owner is not None and owner.type not in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "object_creation_expression"):
                owner = owner.parent
            name = _plain(owner.child_by_field_name("name")) if owner is not None and owner.child_by_field_name("name") is not None else _UNKNOWN
            return _Decl(path, package, kind, name, False, None, False, False, True, parent.start_byte)
        if outer.type == "program":
            return _Decl(path, package, kind, None, True, None, False, False, True, parent.start_byte)
        outer = outer.parent
    return _Decl(path, package, kind, None, True, None, False, False, True, parent.start_byte)


def _kotlin_receivers(node: Node, repo_dir: str, vouched: Node | None = None, supertypes: bool = False) -> frozenset[str] | None:
    """Every class whose members an unqualified name at ``node`` may resolve to (by simple
    name), or None when the scope is open.

    With ``supertypes``, an enclosing class or object may also declare supertypes when every
    type above it resolves, file by file, to the repository's own Kotlin type
    (:func:`_resolved_supertypes`; a Java type's getters are Kotlin properties no declaration
    spells): those types join the receivers, so a member, nested type or companion member
    any of them declares is a candidate too.

    Closed only when every enclosing class, object, companion object and enum entry
    declares NO supertype at all (a repository's or a library's alike: no supertype is
    resolved), an extension function's receiver is ``Any``, there is no anonymous object
    and no lambda but ``vouched`` (whose receiver is known to be none), and the file is
    one this reads (:func:`_open_file`). The receivers are then exactly the enclosing
    classes, objects, enum entries and each enclosing class's companion, whose members the
    repository scan sees, plus ``Any``, which declares no name this follows."""
    if _open_file(node):
        return None
    names: set[str] = set()
    current = node.parent
    while current is not None:
        kind = current.type
        if kind in ("lambda_literal", "anonymous_function"):
            if vouched is None or current.id != vouched.id:
                return None
        elif kind == "object_literal":
            return None
        elif kind in ("class_declaration", "object_declaration", "companion_object", "enum_entry"):
            if any(c.type == "delegation_specifiers" for c in current.named_children):
                if not supertypes or kind not in ("class_declaration", "object_declaration"):
                    return None
                above = _resolved_supertypes(current, repo_dir)
                if above is None:
                    return None
                names.update(above)
            if not _final_class(current) or (kind == "class_declaration" and _opened_class(current, repo_dir)):
                return None  # `this` may be a subclass or an entry whose overrides this does not see
            if kind == "enum_entry":
                ident = next((c for c in current.named_children if c.type == "identifier"), None)
                names.add(_plain(ident) if ident is not None else _UNKNOWN)
            else:
                names.add(_owner_name(current))
            body = next((c for c in current.named_children if c.type in ("class_body", "enum_class_body")), None)
            for member in body.named_children if body is not None else ():
                if member.type == "companion_object" and any(c.type == "delegation_specifiers" for c in member.named_children):
                    return None
        elif kind == "function_declaration" and _kotlin_extension(current):
            receiver = next((_kotlin_type_name(c) for c in current.children if c.type in ("user_type", "nullable_type")), _UNKNOWN)
            if receiver != "Any":
                return None
        current = current.parent
    return frozenset(names)


def _written_supertypes(node: Node) -> list[str] | None:
    """Each supertype of a Kotlin class or object as written (``Store``, ``com.lib.Store``),
    or None when one is not a plain dotted type name."""
    found: list[str] = []
    for specifiers in (c for c in node.named_children if c.type == "delegation_specifiers"):
        for specifier in (c for c in specifiers.named_children if c.type == "delegation_specifier"):
            head = specifier.named_children[0] if specifier.named_children else None
            if head is not None and head.type in ("constructor_invocation", "explicit_delegation"):
                head = head.named_children[0] if head.named_children else None
            if head is None or head.type != "user_type":
                return None
            parts = [c for c in head.named_children if c.type != "type_arguments"]
            if not parts or any(c.type != "identifier" for c in parts):
                return None
            found.append(".".join(_plain(c) for c in parts))
    return found


def _resolved_supertypes(node: Node, repo_dir: str) -> frozenset[str] | None:
    """Every type above a Kotlin class or object, by simple name, when each one resolves, in
    the file that writes it, to the repository's one Kotlin class or interface of that name:
    an explicit import must name the package the repository declares it in, and a supertype
    written bare without one must be declared in that file's own package (``_open_file``
    already refused star imports). A typealias, a nested or Java type, a type the repository
    declares twice, and a class in the chain whose companion object declares supertypes of
    its own leave it unresolved (None): a library type spelled like one of the repository's
    would otherwise bring members this never sees."""
    from flag_cleanup import cross_file_kotlin

    seen: set[str] = set()
    pending = [node]
    while pending:
        current = pending.pop()
        written = _written_supertypes(current)
        if written is None:
            return None
        root = current
        while root.parent is not None:
            root = root.parent
        imports = {imp.local: imp.target for imp in cross_file_kotlin._imports(root)}
        package = cross_file_kotlin._package(root)
        for spelled in written:
            simple = spelled.rsplit(".", 1)[-1]
            if "." in spelled:
                home = spelled.rsplit(".", 1)[0]
            elif spelled in imports:
                target = imports[spelled]
                if target.rsplit(".", 1)[-1] != spelled:
                    return None  # a renaming import
                home = target.rsplit(".", 1)[0]
            else:
                home = package
            declared = _kotlin_type_node(repo_dir, simple, home)
            if declared is None:
                return None
            body = next((c for c in declared.named_children if c.type == "class_body"), None)
            if any(
                m.type == "companion_object" and any(c.type == "delegation_specifiers" for c in m.named_children)
                for m in (body.named_children if body is not None else ())
            ):
                return None
            if simple not in seen:
                seen.add(simple)
                pending.append(declared)
    return frozenset(seen)


def _declared_supertypes(node: Node) -> list[str]:
    from flag_cleanup import cross_file_kotlin

    if not any(c.type == "delegation_specifiers" for c in node.named_children):
        return []
    found = list(cross_file_kotlin._supertypes(node))
    return found if found else [_UNKNOWN]


def _closed_scope(node: Node, repo_dir: str, callable_: "_Callable | None" = None) -> bool:
    """Whether every implicit receiver at ``node`` is known (:func:`_kotlin_receivers`)."""
    return _kotlin_receivers(node, repo_dir, _vouched(callable_)) is not None


def _vouched(callable_: "_Callable | None") -> Node | None:
    """The lambda a pseudo-callable stands for (:func:`_lambda_refusal`), whose own receiver
    is known to be none."""
    return callable_.node if callable_ is not None and callable_.node.type == "lambda_literal" else None


def _candidates(
    name: str,
    site: Node,
    path: str,
    receivers: frozenset[str],
    visible: frozenset[str],
    decls: tuple[_Decl, ...],
    owner: str | None = None,
) -> tuple[list[_Decl], list[_Decl]]:
    """(the declarations a use of ``name`` at ``site`` may resolve to, the ones excluded).

    Three closed arguments exclude a declaration, and nothing else does:
    - a LOCAL (or parameter) of a function, lambda or block that does not enclose the site;
    - a MEMBER of a class that is not an implicit receiver at the site (``receivers``), or,
      for a call qualified by an ``object`` (``owner``), a member of any other type;
    - a TOP-LEVEL declaration of a package the site does not see (``visible``: its own and
      those an explicit import of the name names), Java types included.
    A qualified call also excludes every non-extension declaration that is not a member of
    ``owner``: ``R.f`` resolves only to R's members and to extensions."""
    taken: list[_Decl] = []
    left: list[_Decl] = []
    for decl in decls:
        if decl.scope is not None:
            keep = owner is None and decl.path == path and decl.scope[0] <= site.start_byte < decl.scope[1]
        elif owner is not None:
            keep = decl.owner == owner or decl.receiver
        elif decl.owner is not None:
            keep = decl.owner in receivers or decl.owner == _UNKNOWN
        else:
            keep = decl.package in visible
        (taken if keep else left).append(decl)
    return taken, left


#: Members of every Kotlin class, which any class may override.
_ANY_MEMBERS = frozenset({"toString", "hashCode", "equals"})


def _visible_packages(root: Node, name: str) -> tuple[frozenset[str], frozenset[str]] | None:
    """(the packages whose top-level ``name`` a site in this file may see: its own and those
    an explicit import of ``name`` names; those imported packages alone), or None with a
    star import or an import renaming something to ``name`` (anything may then come in)."""
    from flag_cleanup import cross_file_kotlin

    imported: set[str] = set()
    for imp in cross_file_kotlin._imports(root):
        if imp.star:
            return None
        if imp.local == name:
            if imp.target.rsplit(".", 1)[-1] != name:
                return None
            imported.add(imp.target.rsplit(".", 1)[0] if "." in imp.target else "")
    return frozenset({cross_file_kotlin._package(root)} | imported), frozenset(imported)


def _name_refusal(name: str, site: Node, callable_: _Callable, repo_dir: str, *, allow: str = "function") -> tuple[list[_Decl], str | None]:
    """(the functions an unqualified ``name`` at ``site`` may resolve to, why it cannot be
    followed). ``allow``: "function" (a call: functions are returned to be judged, any other
    candidate refuses), "const" (a value read: every candidate must be a ``const val``) or
    "none" (a library name: any candidate refuses)."""
    receivers = _kotlin_receivers(site, repo_dir, _vouched(callable_))
    if receivers is None:
        return [], f"names `{name}` where the scope is open (a supertype, a class that is not final, a lambda, an extension receiver, or a file this does not read), so an implicit receiver this cannot see may declare it"
    seen = _visible_packages(_file_root(site), name)
    if seen is None:
        return [], f"names `{name}` in a file whose imports may bring another `{name}`"
    visible, imported = seen
    decls, unknown = _all_declarations(repo_dir, name)
    if unknown:
        return [], f"names `{name}`, which a file that does not parse or cannot be read may declare"
    if name in _ANY_MEMBERS:
        return [], f"names `{name}`, a member of every class that a subclass may override"
    taken, _left = _candidates(name, site, callable_.where[0], receivers, visible, decls)
    for package in imported:
        # An explicit import wins over the file's own package; one of a library is unseen.
        if not any(d.top_level and d.package == package and not d.java for d in taken):
            return [], f"names `{name}`, which an import of the file brings from outside the repository"
    functions: list[_Decl] = []
    for decl in taken:
        if allow == "function" and decl.kind == "function" and not decl.java:
            if decl.virtual:
                return [], f"names `{name}`, which may resolve to an open, abstract or overriding member at {os.path.relpath(decl.path)}, whose override this does not see"
            functions.append(decl)
        elif allow == "const" and decl.kind == "value" and decl.const:
            continue
        elif allow == "const" and decl.kind == "function":
            continue  # a value read never runs a function of the name
        else:
            what = {"function": "a function", "value": "a value", "type": "a class, object or type"}[decl.kind]
            return [], f"names `{name}`, which may resolve to {what} declared at {os.path.relpath(decl.path)}"
    return functions, None


def _library_name_ok(name: str, site: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether a Kotlin name the code means as a LIBRARY's can only be that one.

    Each library name has its expected import (:data:`_LIBRARY_IMPORTS`): ``Log`` and
    ``Timber`` their exact class import; ``println``, ``javaClass``, ``java`` and ``System``
    none at all (the default imports); ``BuildConfig`` an import whose prefix names no
    repository type, or none (the file's own package's generated class). The scope must be
    closed (:func:`_kotlin_receivers`, which also refuses star imports and aliases), and no
    repository declaration of the name may be a candidate there (:func:`_candidates`, with
    the imported package, or the file's own, as the one it sees)."""
    from flag_cleanup import cross_file_kotlin

    receivers = _kotlin_receivers(site, repo_dir, _vouched(callable_), supertypes=True)
    if receivers is None:
        return False
    root = _file_root(site)
    imports = [imp for imp in cross_file_kotlin._imports(root) if imp.local == name]
    expected = _LIBRARY_IMPORTS.get(name)
    if expected == "":
        if imports:
            return False
        visible = frozenset({cross_file_kotlin._package(root)})
    elif name == "BuildConfig":
        if len(imports) > 1:
            return False
        if imports:
            prefix = imports[0].target.rsplit(".", 1)[0] if "." in imports[0].target else ""
            last = prefix.rsplit(".", 1)[-1]
            decls, unknown = _all_declarations(repo_dir, last) if last else ((), False)
            if unknown or any(d.kind == "type" for d in decls) or last[:1].isupper():
                return False  # `pkg.Settings.BuildConfig`: a member of a type, not a package's class
            visible = frozenset({prefix})
        else:
            visible = frozenset({cross_file_kotlin._package(root)})
    elif expected is not None:
        if [imp.target for imp in imports] != [expected]:
            return False
        visible = frozenset({expected.rsplit(".", 1)[0]})
    else:
        return False
    decls, unknown = _all_declarations(repo_dir, name)
    if unknown:
        return False
    taken, _left = _candidates(name, site, callable_.where[0], receivers, visible, decls)
    return not taken


#: The import each library name the rules rely on must have: a class, or "" for none at all.
_LIBRARY_IMPORTS = {
    "Log": "android.util.Log",
    "Timber": "timber.log.Timber",
    "println": "",
    "print": "",
    "javaClass": "",
    "java": "",
    "System": "",
    "BuildConfig": None,
}


def _java_library_name_ok(name: str, site: Node, callable_: _Callable, repo_dir: str) -> bool:
    """The Java form of :func:`_library_name_ok`: no enclosing class with any supertype, no
    anonymous class, no on-demand import in the file, the name's expected import (``Log``:
    exactly ``android.util.Log``; ``System``: none), and no repository declaration of the
    name a candidate there."""
    from flag_cleanup import cross_file_java

    current = site.parent
    names: set[str] = set()
    while current is not None:
        if current.type == "object_creation_expression" and any(c.type == "class_body" for c in current.named_children):
            return False
        if current.type in ("class_declaration", "enum_declaration", "record_declaration", "interface_declaration"):
            if any(c.type in ("superclass", "super_interfaces", "extends_interfaces") for c in current.named_children):
                return False
            named = current.child_by_field_name("name")
            if named is not None:
                names.add(_text(named))
        current = current.parent
    root = _file_root(site)
    if any(any(c.type == "asterisk" for c in imp.named_children) for imp in root.named_children if imp.type == "import_declaration"):
        return False
    imported = _explicitly_imported_package(root, name)
    expected = {"Log": "android.util.Log", "Timber": "timber.log.Timber", "System": ""}.get(name)
    if expected is None:
        return False
    if expected == "":
        if imported is not None:
            return False
        visible = frozenset({cross_file_java._package(root)})
    else:
        if imported is None or f"{imported}.{name}" != expected:
            return False
        visible = frozenset({imported})
    decls, unknown = _all_declarations(repo_dir, name)
    if unknown:
        return False
    taken, _left = _candidates(name, site, callable_.where[0], frozenset(names), visible, decls)
    return not taken


def _explicitly_imported_package(root: Node, name: str) -> str | None:
    """The package a Java single-type import of ``name`` names, or None."""
    for imp in (c for c in root.named_children if c.type == "import_declaration"):
        named = [c for c in imp.named_children if c.type in ("scoped_identifier", "identifier")]
        if named and not any(c.type == "asterisk" for c in imp.named_children) and _text(named[0]).rsplit(".", 1)[-1] == name:
            if not any(_text(c) == "static" for c in imp.children):
                return _text(named[0]).rsplit(".", 1)[0]
    return None


def _side_statements_refusal(
    statements: list[Node], callable_: _Callable, repo_dir: str, inert: frozenset[str], depth: int, stack: tuple
) -> str | None:
    """Why a run of statements whose values nothing reads may change what a read returns, or
    None. Each is a Kotlin local ``val`` bound to an inert value (later statements may read
    it), or a statement :func:`_side_statement_refusal` accepts."""
    known = set(inert)
    for statement in statements:
        if statement.type in _JVM_COMMENTS:
            continue
        if statement.type == "property_declaration" and callable_.language == "kt":
            names = [c for c in statement.named_children if c.type == "variable_declaration"]
            ident = next((c for c in names[0].named_children if c.type == "identifier"), None) if len(names) == 1 else None
            value = next((c for c in statement.named_children if c.type not in ("variable_declaration", "modifiers")), None)
            kinds = {c.type for c in statement.children}
            if ident is None or value is None or "val" not in kinds or "by" in kinds:
                return "declares a local this cannot read"
            if not _inert_value(value, callable_, frozenset(known), repo_dir):
                return f"binds `{_plain(ident)}` to a value that may run code"
            known.add(_plain(ident))
            continue
        why = _side_statement_refusal(statement, callable_, repo_dir, frozenset(known), depth, stack)
        if why is not None:
            return why
    return None


def _side_statement_refusal(
    statement: Node, callable_: _Callable, repo_dir: str, inert: frozenset[str], depth: int, stack: tuple
) -> str | None:
    """Why one statement whose value nothing reads may change state, or None.

    Accepted: a known logging call (:func:`_jvm_sink`); a call of a private function-typed
    property every value of which is proven a sink (:func:`_function_property_refusal`); a
    call that can only run the repository's own pure functions (:func:`_pure_call`); and,
    in Kotlin, an ``if`` whose condition runs no code (:func:`_inert_condition`) and whose
    branches hold only such statements."""
    language = callable_.language
    call = statement
    if language == "java":
        call = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else statement
    if call.type in ("call_expression", "method_invocation"):
        if _jvm_sink(call, callable_, repo_dir, inert):
            return None
        why: str | None
        if language == "kt" and _invoked_property(call) is not None:
            why = _function_property_refusal(call, callable_, repo_dir, inert, depth, stack)
        else:
            why = _pure_call(call, callable_, repo_dir, depth, stack, inert)
        return None if why is None else f"runs `{_text(call)[:60]}` beside the read, which {why}"
    if language == "kt" and statement.type == "if_expression":
        parts = statement.named_children
        if not parts or not _inert_condition(parts[0], callable_, inert, repo_dir):
            return f"tests a condition that may run code (`{_text(statement).splitlines()[0][:60]}`)"
        for branch in parts[1:]:
            if branch.type == "control_structure_body" and len(branch.named_children) == 1:
                branch = branch.named_children[0]
            if branch.type == "block":
                inner = [c for c in branch.named_children if c.type not in _JVM_COMMENTS]
                if len(inner) == 1 and inner[0].type == "statements":
                    inner = list(inner[0].named_children)
            else:
                inner = [branch]
            why = _side_statements_refusal(inner, callable_, repo_dir, inert, depth, stack)
            if why is not None:
                return why
        return None
    return f"runs a statement beside the read that may change what it returns (`{_text(statement).splitlines()[0][:60]}`)"


def _invoked_property(call: Node) -> Node | None:
    """The name ``p`` of a Kotlin ``p?.invoke(…)``, ``p.invoke(…)`` or ``this.p?.invoke(…)``, or None."""
    callee = call.named_children[0] if call.named_children else None
    if callee is None or callee.type != "navigation_expression" or len(callee.named_children) != 2:
        return None
    target, member = callee.named_children
    if member.type != "identifier" or _plain(member) != "invoke":
        return None
    if target.type == "navigation_expression" and len(target.named_children) == 2 and target.named_children[0].type in ("this_expression", "this"):
        if "".join(c.type for c in target.children if not c.is_named) != ".":
            return None
        target = target.named_children[1]
    return target if target.type == "identifier" else None


#: What a Kotlin property may not be for its values to be the ones this reads.
_OPEN_PROPERTY = frozenset({"lateinit", "open", "override", "abstract", "expect", "actual", "external"})


def _function_property_refusal(
    call: Node, callable_: _Callable, repo_dir: str, inert: frozenset[str], depth: int, stack: tuple
) -> str | None:
    """Why ``p?.invoke(…)`` on a function-typed property may change state, or None.

    ``p`` must resolve to a ``private`` property of the caller's class, object or file,
    declared with a function type, with no getter, setter, delegate or ``lateinit``, and
    every mention of it in its file must be a call of it, its declaration, or a plain
    ``p = value`` (:func:`_property_values`). Every value it can hold must be ``null``, a
    lambda, or a parameter of one function of the same scope that every caller in the
    repository hands a lambda (:func:`_forwarded_lambdas`); every such lambda is judged
    with its parameters inert exactly where this call's arguments are
    (:func:`_lambda_refusal`). Anything else (a function reference, a variable, a Java
    caller, a reference to the property) refuses."""
    name_node = _invoked_property(call)
    if name_node is None:
        return "calls a function value this cannot name"
    name = _plain(name_node)
    if any(c.type == "annotated_lambda" for c in call.named_children):
        return f"hands the function value `{name}` a lambda"
    arguments = next((c for c in call.named_children if c.type == "value_arguments"), None)
    for argument in arguments.named_children if arguments is not None else ():
        if argument.type == "value_argument" and (len(argument.named_children) != 1 or _text(argument).lstrip().startswith("*")):
            return f"hands the function value `{name}` a named or spread argument"
    bound = tuple(_inert_value(a, callable_, inert, repo_dir) for a in _arguments(call, "kt"))
    found = _kotlin_binding(name, call)
    declaration = found.declaration if found is not None else None
    if declaration is None or declaration.type != "property_declaration" or declaration.parent is None:
        return f"calls the function value `{name}`, which this cannot resolve to a property of its own scope"
    if declaration.parent.type not in ("class_body", "source_file"):
        return f"calls the function value `{name}`, a local this does not follow"
    modifiers = next((c for c in declaration.named_children if c.type == "modifiers"), None)
    words = set(_text(modifiers).split()) if modifiers is not None else set()
    if "private" not in words or words & _OPEN_PROPERTY:
        return f"calls the function value `{name}`, which is not a private property only its own file can assign"
    if any(c.type in ("getter", "setter", "property_delegate") for c in declaration.named_children):
        return f"calls the function value `{name}`, whose accessors or delegate this does not follow"
    if _annotated(declaration) or _open_file(declaration):
        return f"calls the function value `{name}`, whose declaration carries an annotation or sits beside context receivers"
    receivers = _kotlin_receivers(call, repo_dir, _vouched(callable_))
    seen = _visible_packages(_file_root(call), name)
    decls, unknown = _all_declarations(repo_dir, name)
    if receivers is None or seen is None or unknown:
        return f"calls the function value `{name}` where another declaration of that name may be what runs"
    taken, _left = _candidates(name, call, callable_.where[0], receivers, seen[0], decls)
    for decl in taken:
        if (decl.path, decl.at) != (callable_.where[0], declaration.start_byte):
            return f"calls the function value `{name}`, which may resolve to another declaration at {os.path.relpath(decl.path)}"
    spelled = _string_spelling(repo_dir, name)
    if spelled is not None:
        return f"calls the function value `{name}`, whose name {os.path.relpath(spelled)} spells in a string (reflection may set it)"
    variable = next((c for c in declaration.named_children if c.type == "variable_declaration"), None)
    typed = [c for c in variable.named_children if c.type != "identifier"] if variable is not None else []
    if not typed or not _plain_function_type(typed[0]):
        return f"calls `{name}`, which is not declared with a function type that has no receiver"
    if depth >= _JVM_PURE_DEPTH:
        return f"calls the function value `{name}` through more functions than this follows"
    path = callable_.where[0]
    key = (path, declaration.start_byte)
    if key in stack:
        return f"calls the function value `{name}`, which calls itself"
    values = _property_values(declaration, name)
    if isinstance(values, str):
        return f"calls the function value `{name}`, which {values}"
    for value in values:
        value = _parenthesised(value)
        while value.type == "parenthesized_expression" and len(value.named_children) == 1:
            value = value.named_children[0]
        if value.type == "identifier" and _plain(value) == "null":
            continue
        if value.type == "lambda_literal":
            why = _lambda_refusal(value, bound, path, repo_dir, depth + 1, stack + (key,))
        elif value.type == "identifier":
            lambdas = _forwarded_lambdas(value, declaration, repo_dir)
            if isinstance(lambdas, str):
                return f"calls the function value `{name}`, which {lambdas}"
            why = None
            for lam, where in lambdas:
                why = _lambda_refusal(lam, bound, where, repo_dir, depth + 1, stack + (key,))
                if why is not None:
                    break
        else:
            return f"calls the function value `{name}`, which is assigned `{_text(value)[:40]}`, no lambda this can read"
        if why is not None:
            return f"calls the function value `{name}`, which may hold a lambda that {why}"
    return None


def _string_spelling(repo_dir: str, name: str) -> str | None:
    """A Kotlin or Java file of the repository holding the string literal ``"name"``, or None."""
    literal = re.compile(rf'"{re.escape(name)}"')
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return str(source.path)
        if literal.search(text):
            return str(source.path)
    return None


def _plain_function_type(kind: Node) -> bool:
    """Whether a Kotlin type is a function type with no receiver (``(A, B) -> R``, nullable
    or parenthesised): a lambda of a type with one (``T.(A) -> R``) has an implicit
    ``this`` whose members its unqualified calls may run."""
    while kind.type in ("nullable_type", "parenthesized_type") and kind.named_children:
        kind = kind.named_children[0]
    return kind.type == "function_type" and bool(kind.named_children) and kind.named_children[0].type == "function_type_parameters"


def _property_values(declaration: Node, name: str) -> list[Node] | str:
    """Every value a private property can be given: its initializer and each ``name = value``
    in its file, or why some mention of it is not one this can follow (a reference to it,
    a compound assignment, a read into anything but a call)."""
    values: list[Node] = []
    initializer = None
    variable = next((c for c in declaration.named_children if c.type == "variable_declaration"), None)
    own = next((c for c in variable.named_children if c.type == "identifier"), None) if variable is not None else None
    for child in declaration.named_children:
        if child.type not in ("variable_declaration", "modifiers"):
            initializer = child
    if initializer is not None:
        values.append(initializer)
    stack = [_file_root(declaration)]
    while stack:
        node = stack.pop()
        if node.type in ("import", "package_header", "import_list"):
            continue
        stack.extend(node.named_children)
        if node.type == "ERROR" and re.search(rf"\b{re.escape(name)}\b", _text(node)):
            return "a part of its file that does not parse names"
        if node.type != "identifier" or _plain(node) != name or (own is not None and node.id == own.id):
            continue
        target = node
        parent = node.parent
        if (
            parent is not None
            and parent.type == "navigation_expression"
            and len(parent.named_children) == 2
            and parent.named_children[0].type in ("this_expression", "this")
            and parent.named_children[1].id == node.id
        ):
            target = parent
            parent = parent.parent
        if parent is None:
            return "is named where this cannot follow"
        outer = parent.parent
        if (
            parent.type == "navigation_expression"
            and len(parent.named_children) == 2
            and parent.named_children[0].id == target.id
            and parent.named_children[1].type == "identifier"
            and _plain(parent.named_children[1]) == "invoke"
            and outer is not None
            and outer.type == "call_expression"
            and outer.named_children[0].id == parent.id
        ):
            continue  # a call: what it runs is the question, not a write
        if parent.type == "assignment" and len(parent.named_children) == 2 and parent.named_children[0].id == target.id and _operator(parent) == "=":
            values.append(parent.named_children[1])
            continue
        return f"is used at line {node.start_point[0] + 1} in a way this cannot follow"
    return values


def _forwarded_lambdas(value: Node, declaration: Node, repo_dir: str) -> list[tuple[Node, str]] | str:
    """The lambdas a property assigned a function's parameter can hold: that parameter's
    argument at every call of the function in the repository, each a lambda; or why not.

    The function must declare the parameter (no default, not shadowed by a local) and
    sit beside the property, unopen; the assignment must be in its own body, outside any
    lambda or local function. Every Kotlin mention of its name in the repository must be
    its declaration or a call handing a lambda at that position (positionally or as the
    trailing lambda); a Java mention, another declaration of the name, a reference to it
    (``::f``) or a file that does not parse refuses."""
    parameter = _plain(value)
    function = value.parent
    while function is not None and function.type != "function_declaration":
        if function.type in ("lambda_literal", "anonymous_function", "object_literal", "class_declaration", "object_declaration"):
            return f"is assigned `{parameter}` inside code this cannot follow"
        function = function.parent
    if function is None or function.parent is None or function.parent.id != declaration.parent.id:
        return f"is assigned `{parameter}`, no parameter of a function beside it"
    modifiers = next((c for c in function.named_children if c.type == "modifiers"), None)
    if modifiers is not None and set(_text(modifiers).split()) & _OPEN_PROPERTY:
        return "is assigned in a function another declaration may override"
    if _annotated(function):
        return "is assigned in a function with an annotation, which may rename it for its callers"
    name_node = function.child_by_field_name("name")
    if name_node is None:
        return "is assigned in a function this cannot name"
    function_name = _plain(name_node)
    parameters_node = next((c for c in function.named_children if c.type == "function_value_parameters"), None)
    children = list(parameters_node.children) if parameters_node is not None else []
    parameters = [c for c in children if c.type == "parameter"]
    position = None
    for index, p in enumerate(parameters):
        ident = next((c for c in p.named_children if c.type == "identifier"), None)
        if ident is not None and _plain(ident) == parameter:
            typed = [c for c in p.named_children if c.type != "identifier"]
            if not typed or not _plain_function_type(typed[0]):
                return f"is assigned `{parameter}`, a parameter whose type is not a function type with no receiver"
            position = index
            after = children[children.index(p) + 1] if children.index(p) + 1 < len(children) else None
            if after is not None and after.type == "=":
                return f"is assigned `{parameter}`, a parameter with a default"
    if position is None or any(c.type == "parameter_modifiers" for c in children):
        return f"is assigned `{parameter}`, no plain parameter of `{function_name}`"
    body = next((c for c in function.named_children if c.type == "function_body"), None)
    for node in _walk_nodes(body) if body is not None else ():
        if node.type == "variable_declaration" and any(c.type == "identifier" and _plain(c) == parameter for c in node.named_children):
            return f"is assigned `{parameter}`, which a local of `{function_name}` shadows"
    return _calls_handing_lambdas(repo_dir, function_name, (_file_root(function), function.start_byte), position, len(parameters))


def _calls_handing_lambdas(repo_dir: str, name: str, own: tuple[Node, int], position: int, count: int) -> list[tuple[Node, str]] | str:
    from flag_cleanup import cross_file_kotlin

    own_text = _text(own[0])
    word = re.compile(rf"\b{re.escape(name)}\b")
    lambdas: list[tuple[Node, str]] = []
    declarations = 0
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return f"is assigned from `{name}`, whose callers include a file this cannot read"
        if not word.search(text):
            continue
        where = str(source.path)
        if source.path.suffix == ".java":
            return f"is assigned from `{name}`, which {os.path.relpath(where)} names (a Java caller this does not read)"
        root = cross_file_kotlin._parse(text)
        if root.has_error:
            return f"is assigned from `{name}`, which {os.path.relpath(where)} may call but does not parse"
        for imp in cross_file_kotlin._imports(root):
            if imp.target.rsplit(".", 1)[-1] == name and imp.local != name:
                return f"is assigned from `{name}`, which {os.path.relpath(where)} imports under another name"
        if _open_file(root):
            return f"is assigned from `{name}`, which {os.path.relpath(where)} may call from a scope with context receivers"
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type in ("import", "package_header", "import_list"):
                continue
            stack.extend(node.named_children)
            if node.type != "identifier" or _plain(node) != name:
                continue
            parent = node.parent
            if parent is not None and parent.type == "function_declaration" and parent.child_by_field_name("name") is not None and parent.child_by_field_name("name").id == node.id:
                if text == own_text and parent.start_byte == own[1]:
                    declarations += 1
                    continue
                return f"is assigned from `{name}`, which {os.path.relpath(where)} declares again"
            call = None
            if parent is not None and parent.type == "call_expression" and parent.named_children[0].id == node.id:
                call = parent
            elif (
                parent is not None
                and parent.type == "navigation_expression"
                and parent.named_children[-1].id == node.id
                and parent.parent is not None
                and parent.parent.type == "call_expression"
                and parent.parent.named_children[0].id == parent.id
            ):
                call = parent.parent
            if call is None:
                return f"is assigned from `{name}`, which {os.path.relpath(where)}:{node.start_point[0] + 1} names other than in a call"
            arguments = next((c for c in call.named_children if c.type == "value_arguments"), None)
            positional = [c for c in (arguments.named_children if arguments is not None else ()) if c.type == "value_argument"]
            if any(len(a.named_children) != 1 or _text(a).lstrip().startswith("*") for a in positional):
                return f"is assigned from `{name}`, which a call hands a named or spread argument"
            trailing = next((c for c in call.named_children if c.type == "annotated_lambda"), None)
            if position < len(positional):
                argument = positional[position].named_children[0]
            elif trailing is not None and position == len(positional) == count - 1:
                argument = next((c for c in trailing.named_children if c.type == "lambda_literal"), None)
            else:
                argument = None
            if argument is None or argument.type != "lambda_literal":
                return f"is assigned from `{name}`, which {os.path.relpath(where)}:{call.start_point[0] + 1} hands something other than a lambda"
            lambdas.append((argument, where))
    if declarations != 1:
        return f"is assigned from `{name}`, whose declaration this cannot find again"
    return lambdas


def _lambda_refusal(lam: Node, bound: tuple[bool, ...], path: str, repo_dir: str, depth: int, stack: tuple) -> str | None:
    """Why a lambda invoked with arguments inert where ``bound`` says may change state, or
    None. Its parameters (one per argument; ``it`` for one) are inert exactly where the
    arguments are; its statements must pass :func:`_side_statements_refusal` with no
    lambda, object, ``return``, ``throw`` or jump of their own."""
    from flag_cleanup import cross_file_kotlin

    key = (path, lam.start_byte)
    if key in stack:
        return "calls itself"
    if depth > _JVM_PURE_DEPTH:
        return "calls through more functions than this follows"
    parameters = next((c for c in lam.named_children if c.type == "lambda_parameters"), None)
    names: list[str] = []
    if parameters is not None:
        for p in parameters.named_children:
            if p.type != "variable_declaration":
                return "destructures a parameter"
            ident = next((c for c in p.named_children if c.type == "identifier"), None)
            if ident is None:
                return "has a parameter this cannot name"
            names.append(_plain(ident))
    elif len(bound) == 1:
        names = ["it"]
    if len(names) != len(bound):
        return "takes a different number of parameters than it is called with"
    if _open_file(lam):
        return "sits in a file with context receivers, whose members its calls may run"
    outer = lam.parent
    while outer is not None and outer.type not in ("class_body", "source_file"):
        if outer.type in ("lambda_literal", "anonymous_function", "object_literal"):
            # An enclosing lambda may have a receiver whose members its calls would run.
            return "sits inside another lambda or object, whose receiver this cannot tell"
        if outer.type == "function_declaration" and _kotlin_extension(outer):
            kind = next((_kotlin_type_name(c) for c in outer.children if c.type in ("user_type", "nullable_type")), _UNKNOWN)
            if kind != "Any":
                return "sits in an extension function, whose receiver's members its calls may run"
        outer = outer.parent
    statements = [c for c in lam.named_children if c.type != "lambda_parameters" and c.type not in _JVM_COMMENTS]
    if len(statements) == 1 and statements[0].type == "statements":
        statements = [c for c in statements[0].named_children if c.type not in _JVM_COMMENTS]
    for statement in statements:
        for node in _walk_nodes(statement):
            if node.type in ("lambda_literal", "anonymous_function", "object_literal", "return_expression", "jump_expression", "throw_expression"):
                return f"holds code this does not follow (`{_text(node).splitlines()[0][:40]}`)"
    root = _file_root(lam)
    imports: dict[str, str] = {}
    for imp in cross_file_kotlin._imports(root):
        if not imp.star and imp.local is not None:
            imports[imp.local] = imp.target
    enclosing: list[str] = []
    parent = lam.parent
    while parent is not None:
        if parent.type in ("class_declaration", "object_declaration"):
            ident = next((c for c in parent.named_children if c.type == "identifier"), None)
            enclosing.append(_plain(ident) if ident is not None else _UNKNOWN)
        elif parent.type == "object_literal":
            enclosing.append(_UNKNOWN)
        parent = parent.parent
    pseudo = _Callable(
        "kt",
        None,
        None,
        tuple((n, _UNKNOWN) for n in names),
        lam,
        tuple(enclosing),
        True,
        False,
        cross_file_kotlin._package(root),
        False,
        lam,
        imports,
        (enclosing[0],) if enclosing else (),
        key,
    )
    inert = frozenset(n for n, b in zip(names, bound) if b and n != "_")
    return _side_statements_refusal(statements, pseudo, repo_dir, inert, depth, stack + (key,))


#: The libxposed module base classes whose final ``log(priority, tag, msg[, tr])`` writes
#: to the framework's log (``XposedInterfaceWrapper`` declares it ``final``).
_LIBXPOSED_BASES = ("io.github.libxposed.api.XposedModule", "io.github.libxposed.api.XposedInterfaceWrapper")
#: What may stand between an unqualified ``log(…)`` and the module class's body.
_LIBXPOSED_PATH = frozenset(
    {"block", "statements", "if_expression", "control_structure_body", "function_body", "annotated_lambda",
     "value_argument", "value_arguments", "call_expression"}
)


def _libxposed_log(call: Node, callable_: _Callable, repo_dir: str) -> bool:
    """An unqualified ``log(…)`` (three or four arguments) in a class whose ONE supertype is
    libxposed's module base, imported by name: its member ``log`` is the framework's final
    logging method. Nothing in the class may declare anything named ``log`` (a member, a
    local, a parameter, a value), and the call must sit in a member function's body, in
    no lambda but the one being judged (``callable_``), whose receiver this knows."""
    if callable_.language != "kt" or not 3 <= len(_arguments(call, "kt")) <= 4:
        return False
    node = call
    while True:
        parent = node.parent
        if parent is None:
            return False
        if parent.type == "class_body":
            break
        if parent.type == "lambda_literal":
            if parent.id != callable_.node.id:
                return False
        elif parent.type == "function_declaration":
            if parent.parent is None or parent.parent.type != "class_body" or _kotlin_extension(parent):
                return False
        elif parent.type not in _LIBXPOSED_PATH:
            return False
        node = parent
    owner = parent.parent
    if owner is None or owner.type != "class_declaration":
        return False
    specifiers = [s for c in owner.named_children if c.type == "delegation_specifiers" for s in c.named_children]
    if len(specifiers) != 1:
        return False
    spelled = re.sub(r"\s+", "", _text(specifiers[0]))
    match = re.fullmatch(r"([\w.]+)\(\)", spelled)
    if match is None:
        return False
    root = _file_root(call)
    base = match.group(1)
    if "." in base:
        if base not in _LIBXPOSED_BASES:
            return False
    elif not any(
        q.rsplit(".", 1)[-1] == base and _imported_as(root, "kt", base, q, repo_dir) for q in _LIBXPOSED_BASES
    ):
        return False
    # The module class's one library supertype is the framework's, accepted; everything
    # else about the scope must be known: the class is not `inner`, its companion has no
    # supertype, and every class around it is closed (:func:`_kotlin_receivers`). Then no
    # repository declaration named `log`, of any kind, may be one the call can resolve to
    # (:func:`_candidates`), and the file may import none: where the framework's member does
    # not take the arguments, such a one would run instead.
    modifiers = next((c for c in owner.named_children if c.type == "modifiers"), None)
    if modifiers is not None and {"inner", "open", "abstract", "sealed"} & set(_text(modifiers).split()):
        return False
    if _opened_class(owner, repo_dir):
        return False
    for base in _LIBXPOSED_BASES:
        # A vendored copy of the framework's API is code this has not read.
        simple = base.rsplit(".", 1)[-1]
        found, unknown = _all_declarations(repo_dir, simple)
        if unknown or any(d.kind == "type" for d in found) or _repository_type(repo_dir, simple):
            return False
    body = next((c for c in owner.named_children if c.type == "class_body"), None)
    if any(m.type == "companion_object" and _declared_supertypes(m) for m in (body.named_children if body is not None else ())):
        return False
    outer = _kotlin_receivers(owner, repo_dir)
    if outer is None or _open_file(call):
        return False
    seen = _visible_packages(root, "log")
    if seen is None or seen[1]:
        return False
    decls, unknown = _all_declarations(repo_dir, "log")
    if unknown:
        return False
    taken, _left = _candidates("log", call, callable_.where[0], outer | {_owner_name(owner)}, seen[0], decls)
    return not taken


def _object_call_refusal(
    call: Node, receiver: Node, callable_: _Callable, repo_dir: str, depth: int, stack: tuple, inert: frozenset[str]
) -> str | None:
    """Why ``R.name(…)`` on a repository ``object R`` may run code that is not pure, or None.

    ``R`` must be a bare name every repository spelling of which is the one top-level
    ``object R`` or a use of it (:func:`_repository_objects`), bound in the calling file
    (an explicit import of it, or its own package with no import of the name), read where
    no enclosing scope can bring another ``R`` (:func:`_closed_scope`), in a file with no
    star import and no import of ``name``. ``R`` has no supertype and declares a member
    ``name``; every member of ``R`` of that name and every top-level extension of it in
    the repository (which runs when no member applies) must be pure (:func:`_body_refusal`)."""
    name = _call_name(call, "kt")
    spelled = _plain(receiver)
    if any(c.type == "annotated_lambda" for c in call.named_children):
        return f"hands `{spelled}.{name}` a lambda"
    if not all(_inert_value(a, callable_, inert, repo_dir) for a in _arguments(call, "kt")):
        return f"hands `{spelled}.{name}` an argument that may run code"
    if depth >= _JVM_PURE_DEPTH:
        return f"calls `{spelled}.{name}` through more functions than this follows"
    callee = call.named_children[0]
    if "".join(c.type for c in callee.children if not c.is_named) not in (".", "?."):
        return f"calls `{name}` on `{spelled}` in a way this cannot follow"
    receivers = _kotlin_receivers(call, repo_dir, _vouched(callable_))
    if receivers is None:
        return f"calls `{spelled}.{name}` where an implicit receiver this cannot see may declare another `{spelled}`"
    if _all_declarations(repo_dir, spelled)[1]:
        return f"calls `{name}` on `{spelled}`, which a file that does not parse may declare"
    root = _file_root(call)
    packages = _repository_objects(repo_dir, spelled)
    if packages is None:
        return f"calls `{name}` on `{spelled}`, which is no one repository object"
    from flag_cleanup import cross_file_kotlin

    bound: set[str] | None = None
    for imp in cross_file_kotlin._imports(root):
        if imp.star:
            return f"calls `{spelled}.{name}` in a file with a star import, which may bring another `{name}`"
        if imp.local == name:
            return f"calls `{spelled}.{name}`, which an import of the file may name"
        if imp.local == spelled:
            if imp.target.rsplit(".", 1)[-1] != spelled:
                return f"calls `{name}` on `{spelled}`, an import alias"
            bound = (bound or set()) | {imp.target.rsplit(".", 1)[0] if "." in imp.target else ""}
    if bound is not None:
        if not bound <= packages:
            return f"calls `{name}` on `{spelled}`, which the file imports from elsewhere"
    elif cross_file_kotlin._package(root) not in packages:
        return f"calls `{name}` on `{spelled}`, which the file does not import"
    declared = _scan(repo_dir, frozenset({name}), None, tolerant=True)
    if declared.unparsed:
        return f"calls `{spelled}.{name}`, which a file that does not parse may declare"
    members = [c for c in declared.callables if c.named(name) and c.types[:1] == (spelled,) and not c.anonymous and c.language == "kt"]
    if not members:
        return f"calls `{spelled}.{name}`, which `{spelled}` does not declare"
    if name in _STDLIB_SCOPE_NAMES:
        return f"calls `{spelled}.{name}`, which the standard library also declares for every value"
    count = len(_arguments(call, "kt"))
    if not any(_takes_positional(m, count) for m in members):
        return f"calls `{spelled}.{name}` with arguments no member of `{spelled}` takes, so an extension may run"
    holder = members[0].node.parent
    while holder is not None and holder.type != "object_declaration":
        holder = holder.parent
    if holder is None or any(c.type == "delegation_specifiers" for c in holder.named_children):
        return f"calls `{spelled}.{name}` on an object with a supertype, which may declare it"
    # `R.name` resolves only to R's members and to extensions of the name: every one of
    # those, of any kind, is a candidate; a function is judged, anything else refuses.
    decls, unknown = _all_declarations(repo_dir, name)
    if unknown:
        return f"calls `{spelled}.{name}`, which a file that does not parse may declare"
    taken, _left = _candidates(name, call, callable_.where[0], receivers, frozenset(), decls, owner=spelled)
    by_where = {c.where: c for c in declared.callables if c.named(name)}
    targets: list[_Callable] = []
    for decl in taken:
        target = by_where.get((decl.path, decl.at)) if decl.kind == "function" and not decl.java and not decl.virtual else None
        if target is None:
            return f"calls `{spelled}.{name}`, which may resolve to a declaration at {os.path.relpath(decl.path)} that is no function this can judge"
        targets.append(target)
    for target in targets:
        if target.where in stack:
            return f"calls `{spelled}.{name}`, which calls itself"
        if target.body is None:
            return f"calls `{spelled}.{name}`, whose body cannot be read"
        why = _target_refusal(target, repo_dir, callable_)
        if why is not None:
            return f"calls `{spelled}.{name}`, which {why}"
        why = _body_refusal(target, repo_dir, returns_read=False, depth=depth + 1, stack=stack + (target.where,))
        if why is not None:
            return f"calls `{spelled}.{name}`, which {why}"
    return None


#: Standard-library extensions of every value, which a call on an object may run.
_STDLIB_SCOPE_NAMES = frozenset(
    {"let", "run", "also", "apply", "with", "takeIf", "takeUnless", "to", "toString", "hashCode", "equals", "use",
     "javaClass", "repeat", "require", "check", "error", "TODO", "lazy", "synchronized", "runCatching"}
)


def _takes_positional(callee: _Callable, count: int) -> bool:
    """Whether a Kotlin function can take ``count`` positional arguments: at least its
    parameters without a default, at most all of them, and no ``vararg``."""
    parameters = next((c for c in callee.node.named_children if c.type == "function_value_parameters"), None)
    children = list(parameters.children) if parameters is not None else []
    if any(c.type == "parameter_modifiers" for c in children):
        return False
    total = sum(1 for c in children if c.type == "parameter")
    defaults = sum(1 for c in children if c.type == "=")
    return total - defaults <= count <= total


def _repository_import(root: Node, name: str, declared: "_Scan") -> str | None:
    """The package an explicit, unaliased Kotlin ``import <package>.<name>`` of the file names,
    when the repository declares a top-level function ``name`` there, the file has no star
    import, and no other import binds ``name``; else None."""
    from flag_cleanup import cross_file_kotlin

    package = None
    for imp in cross_file_kotlin._imports(root):
        if imp.star:
            return None
        if imp.local == name:
            if package is not None or imp.target.rsplit(".", 1)[-1] != name or "." not in imp.target:
                return None
            package = imp.target.rsplit(".", 1)[0]
    if package is None:
        return None
    if not any(c.top_level and c.package == package and c.language == "kt" for c in declared.callables if c.named(name)):
        return None
    return package


def _negated_receiver(receiver: Node) -> Node:
    """The name under a ``!`` the grammar puts on a call's receiver: ``!Config.f(k)`` parses
    as ``(!Config).f(k)`` (:func:`_kotlin_prefixed`), and means ``!(Config.f(k))``."""
    if receiver.type == "unary_expression" and _operator(receiver) == "!" and len(receiver.named_children) == 1:
        return receiver.named_children[0]
    return receiver


def _negated_use(node: Node) -> bool:
    """Whether a Kotlin name is the receiver of a call under a ``!`` (:func:`_negated_receiver`)."""
    parent = node.parent
    outer = parent.parent if parent is not None else None
    return (
        parent is not None
        and outer is not None
        and parent.type == "unary_expression"
        and _negated_receiver(parent).id == node.id
        and outer.type == "navigation_expression"
        and outer.named_children[0].id == parent.id
    )


def _repository_objects(repo_dir: str, name: str) -> frozenset[str] | None:
    """The packages of the repository's top-level Kotlin ``object name`` declarations, or None
    unless every repository spelling of ``name`` is one of them or a use of one.

    A WHITELIST, like :func:`_declares_name`: a class, interface, typealias, Java type,
    nested object, property, parameter, local or lambda parameter spelled ``name`` (any
    one may be what ``name.f(…)`` resolves to: a value before a type, a member of an
    implicit receiver before an import), a spelling under a parse error, or a file this
    cannot read or parse whole answers None.
    """
    memo = source_index.transform_memo("jvm_entry_accessors.repository_objects")
    memo_key = (source_index.checkout_root(repo_dir), name)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    result = _scan_repository_objects(repo_dir, name)
    if memo is not None:
        memo[memo_key] = result
    return result


def _scan_repository_objects(repo_dir: str, name: str) -> frozenset[str] | None:
    from flag_cleanup import cross_file_java, cross_file_kotlin

    kotlin = cross_file_kotlin._kotlin_index(repo_dir)
    java = cross_file_java._type_index(repo_dir)
    infos = kotlin.by_name.get(name, ())
    if (
        not infos
        or not all(info.top_level for info in infos)
        or name in kotlin.aliases
        or kotlin.may_declare_type(name)
        or kotlin.may_declare_name(name)
        or java.by_name.get(name)
        or java.spelled_where_unparsed(name)
    ):
        return None
    word = re.compile(rf"\b{re.escape(name)}\b")
    packages: set[str] = set()
    objects = 0
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if not word.search(text):
            continue
        java_file = source.path.suffix == ".java"
        language = "java" if java_file else "kt"
        root = syntax._parse(text, "java") if java_file else cross_file_kotlin._parse(text)
        if root.has_error:
            return None
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type in ("import", "import_declaration", "package_header", "package_declaration"):
                continue
            stack.extend(node.children)
            if node.type not in ("identifier", "type_identifier") or _plain(node) != name:
                continue
            parent = node.parent
            if (
                not java_file
                and parent is not None
                and parent.type == "object_declaration"
                and parent.parent is not None
                and parent.parent.type == "source_file"
                and next((c for c in parent.named_children if c.type == "identifier"), None) == node
            ):
                objects += 1
                packages.add(cross_file_kotlin._package(root))
            elif not _spelled_as_use(node, language) and not (not java_file and _negated_use(node)):
                return None
    if objects != len(infos):
        return None
    return frozenset(packages)


def _key_reads_in(call: Node, callable_: _Callable, parameter: str) -> bool:
    """Whether the key's parameter is a whole argument of ``call`` (a key use, judged on its own)."""
    language = callable_.language
    return any(
        _parenthesised(a).type == "identifier" and (_plain(a) if language == "kt" else _text(a)) == parameter
        for a in _arguments(call, language)
    )


def _locals_of(callable_: _Callable) -> set[str]:
    names: set[str] = set()
    for node in _walk_nodes(callable_.body) if callable_.body is not None else ():
        if node.type in ("variable_declaration", "variable_declarator"):
            ident = next((c for c in node.named_children if c.type == "identifier"), None)
            if ident is not None:
                names.add(_plain(ident))
    return names


def _local_of(node: Node, callable_: _Callable) -> bool:
    return node.type == "identifier" and _plain(node) in _locals_of(callable_)


def _writes_beyond_locals(callable_: _Callable) -> bool:
    locals_ = _locals_of(callable_)
    for node in _walk_nodes(callable_.body):
        if node.type in ("assignment", "assignment_expression", "update_expression", "postfix_expression", "prefix_expression"):
            target = node.named_children[0] if node.named_children else None
            if node.type in ("postfix_expression", "prefix_expression") and not any(
                c.type in ("++", "--") or _text(c) in ("++", "--") for c in node.children
            ):
                continue
            if target is None or not (target.type == "identifier" and _plain(target) in locals_):
                return True
        if node.type in ("call_expression", "method_invocation"):
            called = _call_name(node, callable_.language)
            receiver = _receiver_node(node, callable_.language)
            if called and _mutator(called) and receiver is not None and not _local_of(receiver, callable_):
                return True
    return False


def _return_type(callable_: _Callable) -> str | None:
    """The return type a Java method or Kotlin function declares, as written; None when
    a Kotlin function declares none (an inferred type)."""
    node = callable_.node
    if callable_.language == "java":
        written = node.child_by_field_name("type")
        return re.sub(r"\s+", "", _text(written)) if written is not None else None
    seen_parameters = False
    for child in node.children:
        if child.type == "function_value_parameters":
            seen_parameters = True
        elif seen_parameters and child.type in ("user_type", "nullable_type"):
            return re.sub(r"\s+", "", _text(child))
        elif seen_parameters and child.type in ("function_body", "type_constraints"):
            return None
    return None


def _typed_sdk_read(
    call: Node, callable_: _Callable, repo_dir: str, name: str, position: int, extensions: bool = True, reads=None
) -> bool:
    """Whether ``call`` is a known SDK's typed boolean read with the key at its key
    position, on a receiver declared (never inferred, never through an import alias) as
    the SDK's type: written bare and imported from the SDK, or written qualified with the
    SDK's own package; a type the repository declares under that name is not the SDK's.
    ``reads`` (a type name -> ``Read`` list lookup) replaces the boolean-read table."""
    from flag_cleanup import sdk_signatures

    lookup = reads if reads is not None else sdk_signatures.jvm_reads

    language = callable_.language
    receiver = _receiver_node(call, language)
    while receiver is not None and receiver.type == "parenthesized_expression" and receiver.named_children:
        receiver = receiver.named_children[0]
    if receiver is not None and receiver.type in ("navigation_expression", "field_access") and len(receiver.named_children) == 2:
        if receiver.named_children[0].type not in ("this_expression", "this"):
            return False
        receiver = receiver.named_children[1]
    if receiver is None or receiver.type != "identifier":
        return False
    spelled_name = _plain(receiver)
    found = _binding(spelled_name, call, callable_, repo_dir)
    if found is None or found.aliased or not found.kind or found.kind == _UNKNOWN:
        return False
    if _declared_type(repo_dir, found.kind) or _type_parameter_named(call, found.kind):
        return False
    if _passes_code(call, language):
        return False  # a fallback lambda may test the key (`isEnabled(f, (name, ctx) -> …)`)
    written = _written_receiver_type(found, spelled_name, callable_)
    if written is None:
        return False
    qualifier = written.rsplit(".", 1)[0] if "." in written else None
    root = _file_root(call)
    arguments = _arguments(call, language)
    for read in lookup(found.kind):
        if read.reads.get(name) != position:
            continue
        if extensions and read.sdk in sdk_signatures.EXTENSIBLE:
            from flag_cleanup import key_proof

            if key_proof.repository_extends_sdk(repo_dir, "jvm", (".kt", ".kts", ".java")):
                continue  # a provider or hook of the repository's may answer
        if read.boolean_argument is not None and not (
            read.boolean_argument < len(arguments)
            and re.sub(r"\s+", "", _text(arguments[read.boolean_argument])).removeprefix("java.lang.")
            in ("Boolean.class", "boolean.class", "Boolean::class.java", "Boolean::class.javaObjectType")
        ):
            continue
        if qualifier is not None:
            if written in read.origins:
                return True
            continue
        if _imports_from_sdk(root, language, found.kind, read.origins) is None:
            return True
    return False


_BOOLEAN_OPERATORS = frozenset({"==", "!=", "===", "!==", "<", ">", "<=", ">=", "&&", "||"})


def _inferred_boolean(callable_: _Callable, repo_dir: str) -> bool:
    """Whether a Kotlin function with no written return type has an expression body whose
    type is provably Boolean: a fallback `?: true`/`?: false`, a comparison or a logical
    operator, or a known SDK's typed boolean read handed the key."""
    body = callable_.body
    if callable_.language != "kt" or body is None or body.type != "function_body" or not any(c.type == "=" for c in body.children):
        return False
    parts = [c for c in body.named_children if c.type not in _JVM_COMMENTS]
    if len(parts) != 1:
        return False
    expression = _parenthesised(parts[0])
    if expression.type == "binary_expression" and len(expression.named_children) == 2:
        operator = _operator(expression)
        right = expression.named_children[1]
        if operator == "?:":
            # The fallback alone types nothing (`store.lookup(k) ?: false` is `Any`): the
            # left side must be a proven Boolean read too.
            left = _parenthesised(expression.named_children[0])
            return right.type == "identifier" and _plain(right) in ("true", "false") and _boolean_read(left, callable_, repo_dir)
        return operator in _BOOLEAN_OPERATORS
    if expression.type == "call_expression" and callable_.parameters:
        parameter = callable_.parameters[0][0]
        name = _call_name(expression, "kt")
        positions = [
            i for i, a in enumerate(_arguments(expression, "kt"))
            if _parenthesised(a).type == "identifier" and _plain(a) == parameter
        ]
        return any(_typed_sdk_read(expression, callable_, repo_dir, name, i) for i in positions)
    return False


def _boolean_read(node: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether an expression is provably a Boolean (or ``Boolean?``) read: an index of a
    standard ``Map<String, Boolean>``, a known SDK's typed boolean read handed the key, or a
    call of a repository function declared to return ``Boolean``."""
    if node.type == "index_expression" and len(node.named_children) == 2:
        return _boolean_map(node.named_children[0], callable_, repo_dir)
    if node.type != "call_expression":
        return False
    name = _call_name(node, "kt")
    parameter = callable_.parameters[0][0] if callable_.parameters else None
    positions = [
        i for i, a in enumerate(_arguments(node, "kt"))
        if parameter and _parenthesised(a).type == "identifier" and _plain(a) == parameter
    ]
    if any(_typed_sdk_read(node, callable_, repo_dir, name, i) for i in positions):
        return True
    receiver = _receiver_node(node, "kt")
    if receiver is not None and _parenthesised(receiver).type != "this_expression":
        return False
    declared = _scan(repo_dir, frozenset({name}), None, tolerant=True)
    callees = [c for c in declared.callables if c.named(name)]
    return bool(callees) and not declared.unparsed and all(
        _return_type(c) in ("Boolean", "Boolean?", "boolean", "java.lang.Boolean", "kotlin.Boolean") for c in callees
    )


def _type_parameter_named(node: Node, name: str) -> bool:
    """Whether a class or function around ``node`` declares a type parameter ``name``, which
    shadows any imported type of that name (`class Flags<LDClient : Legacy>`)."""
    current = node.parent
    while current is not None:
        if current.type in ("class_declaration", "function_declaration", "method_declaration", "interface_declaration", "constructor_declaration", "object_declaration", "record_declaration"):
            for holder in current.children:
                if holder.type != "type_parameters":
                    continue
                for parameter in _walk_nodes(holder):
                    if parameter.type != "type_parameter":
                        continue
                    ident = next((c for c in parameter.named_children if c.type in ("identifier", "type_identifier")), None)
                    if ident is not None and _plain(ident) == name:
                        return True
        current = current.parent
    return False


def _passes_code(call: Node, language: str) -> bool:
    """Whether a call hands over code to run: a lambda, a function reference or an object."""
    code = ("lambda_expression", "method_reference", "lambda_literal", "anonymous_function", "callable_reference", "object_literal", "object_creation_expression")
    arguments = list(_arguments(call, language))
    if language == "kt":
        arguments += [c for c in call.named_children if c.type == "annotated_lambda"]
    return any(node.type in code for argument in arguments for node in _walk_nodes(argument))


def _written_receiver_type(found: _Binding, name: str, callable_: _Callable) -> str | None:
    """The type a receiver's declaration writes, as written (``LDClient``,
    ``com.acme.legacy.LDClient``), generics and nullability dropped; None when unread."""
    holder = found.declaration
    if holder is None:
        # A parameter: the callable's own, or (Kotlin) the enclosing class's constructor's.
        candidates = [n for n in _walk_nodes(callable_.node) if n.type in ("parameter", "formal_parameter")]
        owner = callable_.node.parent
        while owner is not None and owner.type not in ("class_declaration", "object_declaration"):
            owner = owner.parent
        if owner is not None:
            candidates += [n for n in _walk_nodes(owner) if n.type in ("class_parameter", "formal_parameter")]
        for node in candidates:
            ident = next((c for c in node.named_children if c.type in ("identifier", "simple_identifier")), None)
            if ident is None and node.type == "formal_parameter":
                ident = node.child_by_field_name("name")
            if ident is not None and _plain(ident) == name:
                holder = node
                break
    if holder is None:
        return None
    for node in _walk_nodes(holder):
        if node.type in ("user_type", "scoped_type_identifier", "type_identifier", "generic_type"):
            text = re.sub(r"<.*", "", _text(node), flags=re.S)
            return re.sub(r"\s+", "", text).rstrip("?")
    return None


def _walk_nodes(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))

def _declares_again(node: Node, language: str) -> bool:
    """Whether ``node``, an identifier spelling the key's name, declares another binding of it."""
    parent = node.parent
    if parent is None:
        return False
    if language == "kt":
        return parent.type in ("variable_declaration", "parameter", "class_parameter", "lambda_parameters")
    return parent.type in ("variable_declarator", "formal_parameter", "catch_formal_parameter", "enhanced_for_statement", "lambda_expression", "inferred_parameters")


def _lambda_implementable(repo_dir: str, callable_: _Callable) -> bool:
    """Whether a lambda in this repository may implement the interface ``callable_`` is declared in.

    Java's interfaces with one abstract method always may. Kotlin converts a
    lambda only to a ``fun interface``; any other Kotlin interface takes one
    only from Java, so it may when a Java file names the interface.
    """
    if callable_.language == "java":
        return True
    node = callable_.node.parent
    while node is not None and node.type != "class_declaration":
        node = node.parent
    if node is None or "fun" in _kotlin_keywords(node):
        return True
    name = callable_.types[0] if callable_.types else ""
    if not name:
        return True
    word = re.compile(rf"\b{re.escape(name)}\b")
    for source in source_index.files(repo_dir, (".java",), with_ignored=True):
        try:
            if word.search(Path(source.path).read_text(encoding="utf-8")):
                return True
        except (OSError, UnicodeDecodeError):
            return True
    return False


def _judge_key(
    proof: _Proof, callable_: _Callable, position: int, depth: int, stack: tuple[tuple[str, int], ...]
) -> KeyFinding | None:
    """Whether ``callable_``, handed a key at ``position``, hands it untouched to a read (None) or why not."""
    if callable_.where in stack:
        return _finding(callable_, "hands the key back to itself")
    if depth > _DEPTH:
        return _finding(callable_, "hands the key on through more calls than this follows")
    parameter = callable_.parameters[position][0]
    if not parameter:
        return _finding(callable_, "takes the key as a parameter this cannot name")
    if _default_mentions(callable_, parameter):
        return _finding(callable_, "mentions the key in a default argument")
    why = _defaults_refusal(callable_, proof.repo_dir)
    if why is not None:
        return _finding(callable_, why)  # run on every call that leaves it out
    if callable_.body is None:
        if callable_.sam and _lambda_implementable(proof.repo_dir, callable_):
            return _finding(callable_, "is a function a lambda can implement, whose body cannot be found")
        return None
    with _same_key(callable_, frozenset({parameter})):
        return _judge_key_body(proof, callable_, parameter, depth, stack)


def _judge_key_body(
    proof: _Proof, callable_: _Callable, parameter: str, depth: int, stack: tuple[tuple[str, int], ...]
) -> KeyFinding | None:
    if callable_.language == "kt" and _interpolates(callable_.body, parameter, callable_, proof.repo_dir):
        return _finding(callable_, "interpolates the key into a string" + _interpolation_why(callable_.body, parameter, callable_, proof.repo_dir))
    uses = 0
    results = 0
    walk = [callable_.body]
    while walk:
        node = walk.pop()
        walk.extend(reversed(node.named_children))  # in source order: the first use is the one named
        if node.type != "identifier" or (_plain(node) if callable_.language == "kt" else _text(node)) != parameter:
            continue
        if _declares_again(node, callable_.language):
            return _finding(callable_, f"declares another `{parameter}` that hides the key")
        if callable_.language == "kt" and _in_discarded_template(node, callable_, proof.repo_dir):
            uses += 1  # (inside a log line's template: its value is never read)
            continue
        found, place = _key_use(proof, callable_, node, depth, stack + (callable_.where,))
        if found is not None:
            return found
        uses += 1
        results += place == "result"
    if not uses:
        return _finding(callable_, "never reads the key")
    if not results:
        return _finding(callable_, "never returns a read of the key (it only hands it to a call whose value nothing reads)")
    why = _body_refusal(callable_, proof.repo_dir)
    return _finding(callable_, why) if why is not None else None


def _kotlin_values(root: Node, accessor: str) -> int | None:
    """The line of a Kotlin declaration of a VALUE named ``accessor`` a call could invoke, or None.

    A property, parameter or local whose type is not a plain value type, a
    class or object of that name, or an import renamed to it. A Boolean
    ``isEnabled`` property cannot be handed a key, so it does not count.
    """
    from flag_cleanup import cross_file_kotlin

    for node in cross_file_kotlin._walk(root):
        if node.type == "import":
            named = node.named_children
            alias = named[-1] if len(named) > 1 and named[-1].type == "identifier" else None
            if alias is not None and _plain(alias) == accessor:
                return node.start_point[0] + 1
            continue
        if node.type != "identifier" or _plain(node) != accessor or node.parent is None:
            continue
        parent = node.parent
        if parent.type in ("class_declaration", "object_declaration"):
            return node.start_point[0] + 1
        if parent.type in ("variable_declaration", "parameter", "class_parameter"):
            typed = [c for c in parent.named_children if c.type not in ("identifier", "modifiers", "binding_pattern_kind")]
            kind = _kotlin_type_name(typed[0] if typed else None)
            if kind == _UNKNOWN or kind not in _CLOSED:
                return node.start_point[0] + 1
    return None


def _java_values(root: Node, accessor: str) -> int | None:
    """The line of a Java field of that name, or of a getter Kotlin reads as a property of it,
    whose type is not a plain value type; None when there is none."""
    getters = {"get" + accessor[:1].upper() + accessor[1:]}
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type == "field_declaration":
            kind = _java_type_name(node.child_by_field_name("type"), set())
            for d in node.named_children:
                name = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                if name is not None and _text(name) == accessor and kind not in _CLOSED:
                    return node.start_point[0] + 1
        elif node.type == "method_declaration":
            name = node.child_by_field_name("name")
            parameters = node.child_by_field_name("parameters")
            if name is not None and _text(name) in getters and parameters is not None and not parameters.named_children:
                if _java_type_name(node.child_by_field_name("type"), set()) not in _CLOSED:
                    return node.start_point[0] + 1
    return None


def key_calls(path: str, accessor: str, key: str, constants: frozenset[str]) -> frozenset[int] | None:
    """The argument counts of the calls of ``accessor`` in one Kotlin or Java file whose
    first argument is ``key`` (a string literal spelling it) or names one of ``constants``
    (``KEY``, ``Keys.KEY``); empty when there is none, None when the file does not parse whole.

    What decides whether a file reads the flag through the accessor: a
    folded-text mention is not one (``button.isEnabled = true`` beside the key).
    """
    from flag_cleanup import cross_file_kotlin

    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    java = path.endswith(".java")
    root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
    if root.has_error:
        return None
    language = "java" if java else "kt"
    found: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if java and node.type == "method_invocation":
            name = node.child_by_field_name("name")
            named = name is not None and _text(name) == accessor
        elif not java and node.type == "call_expression" and node.named_children:
            callee = node.named_children[0]
            if callee.type == "navigation_expression" and callee.named_children:
                callee = callee.named_children[-1]
            named = callee.type == "identifier" and _plain(callee) == accessor
        else:
            continue
        arguments = _arguments(node, language) if named else []
        if arguments and _spells_key(arguments[0], key, constants):
            found.add(_argument_count(node, language))
    return frozenset(found)


def _spells_key(argument: Node, key: str, constants: frozenset[str]) -> bool:
    """Whether a call's argument is the key: its literal, or a name ending in one of its constants."""
    while argument.type == "parenthesized_expression" and argument.named_children:
        argument = argument.named_children[0]
    if argument.type == "string_literal":
        inner = "".join(_text(c) for c in argument.named_children)
        return inner == key and all(c.type in ("string_content", "string_fragment") for c in argument.named_children)
    last = argument
    while last.type in ("navigation_expression", "field_access", "scoped_identifier") and last.named_children:
        last = last.named_children[-1]
    return last.type == "identifier" and _plain(last) in constants


def _takes_arity(callable_: _Callable, arities: frozenset[int], java_caller: bool) -> bool:
    """Whether a call passing one of ``arities`` arguments may run ``callable_`` (any, when unknown)."""
    if not arities or any(kind == _UNKNOWN for _n, kind in callable_.parameters):
        return True
    count = len(callable_.parameters)
    if callable_.language == "java" and java_caller:
        return count in arities
    return any(count >= arity for arity in arities)


def key_refusal(
    repo_dir: str,
    accessor: str,
    kotlin_caller: bool,
    arities: frozenset[int] = frozenset(),
    *,
    test_caller: bool = False,
    caller: str | None = None,
    receivers: "frozenset[str] | None" = None,
) -> KeyFinding | None:
    """Why ``accessor("<key>")`` may not read that key, or None when every declaration does.

    Every repository declaration of ``accessor`` (Kotlin or Java, outside the
    test directories) that can be handed a String first is judged: the key
    may appear only as the whole argument of a read that is what the
    declaration returns (or a statement nothing reads, such as a log line),
    where the read is either one the repository does not declare and that is
    handed no string literal beside it, or a repository call judged the same
    way. A declaration that never reads the key refuses too. With
    ``kotlin_caller``, a Kotlin value of the name (a function-typed property,
    say) refuses, since its body cannot be found. An accessor the repository
    does not declare is the SDK's, and refuses nothing. ``arities`` (from
    :func:`key_calls`) leaves out declarations no call passing that many
    arguments can run, such as a one-parameter ``isEnabled(id)`` beside an
    SDK's ``isEnabled(key, context, default)``. A declaration in test code
    (:func:`is_test_path`) is judged only for a ``test_caller``: a production
    call never runs a test fake, a test's call may. Memoised per run.
    """
    memo = source_index.run_memo("jvm_entry_accessors.key_refusal")
    memo_key = (source_index.checkout_root(repo_dir), accessor, kotlin_caller, arities, test_caller)
    if memo is not None and memo_key in memo:
        found, noops = memo[memo_key]
    else:
        found, noops = _key_refusal(repo_dir, accessor, kotlin_caller, arities, test_caller)
        if memo is not None:
            memo[memo_key] = (found, noops)
    if found is None and noops:
        # No-op providers alone: they refuse unless each implements a type declared outside
        # the repository that the calling file names, whose own implementation reads.
        from flag_cleanup import key_proof

        if not key_proof.external_receiver(
            receivers, list(noops), lambda kind: _repository_declares(repo_dir, kind), _overrides
        ):
            return _finding(noops[0], "never reads the key")
    return found


def _supertypes(callable_: _Callable) -> set[str]:
    """The simple names of the supertypes the class ``callable_`` is a member of lists."""
    from flag_cleanup import key_proof

    owner = callable_.node.parent
    while owner is not None and owner.type not in ("class_declaration", "object_declaration", "enum_declaration", "record_declaration"):
        owner = owner.parent
    if owner is None:
        return set()
    if callable_.language == "kt":
        listed = next((c for c in owner.named_children if c.type == "delegation_specifiers"), None)
        spelled = [_text(c) for c in listed.named_children if c.type == "delegation_specifier"] if listed is not None else []
    else:
        spelled = []
        superclass = owner.child_by_field_name("superclass")
        if superclass is not None:
            spelled += [_text(c) for c in superclass.named_children]
        interfaces = owner.child_by_field_name("interfaces")
        types = next((c for c in interfaces.named_children if c.type == "type_list"), None) if interfaces is not None else None
        if types is not None:
            spelled += [_text(c) for c in types.named_children]
    return {key_proof.base_name(s.split(" by ", 1)[0]) for s in spelled} - {""}


def _overrides(callable_: _Callable, kind: str) -> bool:
    """Whether ``callable_`` overrides a member of ``kind``: marked ``override`` (Kotlin) or
    ``@Override`` (Java), in a class that lists ``kind`` among its supertypes."""
    if kind not in _supertypes(callable_):
        return False
    if callable_.language == "kt":
        modifiers = next((c for c in callable_.node.named_children if c.type == "modifiers"), None)
        return modifiers is not None and any(
            c.type == "member_modifier" and _text(c).strip() == "override" for c in modifiers.named_children
        )
    modifiers = next((c for c in callable_.node.named_children if c.type == "modifiers"), None)
    return modifiers is not None and any(
        c.type in ("marker_annotation", "annotation") and _text(c).lstrip("@").rsplit(".", 1)[-1] == "Override"
        for c in modifiers.named_children
    )


def _repository_declares(repo_dir: str, name: str) -> bool:
    """Whether a Kotlin or Java file declares a type ``name``, or a ``typealias name``."""
    from flag_cleanup import key_proof

    suffixes = (".kt", ".kts", ".java")
    types = r"\b(?:class|interface|object|enum|record)\s+([A-Za-z_]\w*)"
    return key_proof.declares_through_aliases(
        repo_dir, suffixes, types, r"\btypealias\s+([A-Za-z_]\w*)(?:<[^>]*>)?\s*=\s*([\w.]+)", name
    ) or key_proof.declares_through_aliases(
        repo_dir, suffixes, types, r"\bimport\s+([\w.]+)\s+as\s+(\w+)", name, target_first=True
    )


def key_receivers(path: str, accessor: str, key: str, constants: frozenset[str]) -> frozenset[str] | None:
    """The declared types of the receivers of one file's :func:`key_calls`, or None when one is
    an unqualified call or a receiver whose type is not written where it is declared."""
    from flag_cleanup import cross_file_kotlin

    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    java = path.endswith(".java")
    root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
    if root.has_error:
        return None
    language = "java" if java else "kt"
    kinds: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if java and node.type == "method_invocation":
            name = node.child_by_field_name("name")
            named = name is not None and _text(name) == accessor
        elif not java and node.type == "call_expression" and node.named_children:
            callee = node.named_children[0]
            if callee.type == "navigation_expression" and callee.named_children:
                callee = callee.named_children[-1]
            named = callee.type == "identifier" and _plain(callee) == accessor
        else:
            continue
        arguments = _arguments(node, language) if named else []
        if not arguments or not _spells_key(arguments[0], key, constants):
            continue
        receiver = _receiver_node(node, language)
        if receiver is None or receiver.type not in ("identifier", "simple_identifier"):
            return None
        spelled = _plain(receiver) if language == "kt" else _text(receiver)
        kind = (_kotlin_declared_type if language == "kt" else _java_declared_type)(spelled, receiver)
        if not kind or kind == _UNKNOWN:
            return None
        kinds.add(kind)
    return frozenset(kinds)


def _key_refusal(
    repo_dir: str, accessor: str, kotlin_caller: bool, arities: frozenset[int], test_caller: bool
) -> tuple[KeyFinding | None, tuple[_Callable, ...]]:
    """``(finding, ())``, or ``(None, no-op providers)`` when those are all the declarations."""
    from flag_cleanup import cross_file_kotlin

    scan = _scan(repo_dir, frozenset({accessor}), None, tolerant=True)
    if scan.unparsed:
        return KeyFinding(scan.unparsed_path, 1, f"is in a file that may declare `{accessor}` but does not parse"), ()
    if kotlin_caller:
        word = re.compile(rf"\b{re.escape(accessor)}\b")
        for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
            if not test_caller and is_test_path(str(source.path), repo_dir):
                continue
            try:
                text = Path(source.path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if not word.search(text):
                continue
            java = source.path.suffix == ".java"
            root = syntax._parse(text, "java") if java else cross_file_kotlin._parse(text)
            line = (_java_values if java else _kotlin_values)(root, accessor)
            if line is not None:
                return KeyFinding(str(source.path), line, f"is a value named `{accessor}` that a call may invoke, whose body cannot be judged"), ()
    proof = _string_proof(repo_dir, tests=test_caller)
    readers = 0
    noops: list[_Callable] = []
    for callable_ in scan.callables:
        if not callable_.named(accessor) or not callable_.parameters:
            continue
        if _test_support(callable_.where[0], repo_dir, proof) or not _holds_string(repo_dir, callable_.parameters[0][1]):
            continue
        if not _takes_arity(callable_, arities, java_caller=not kotlin_caller):
            continue
        returned = _return_type(callable_)
        if returned is None and _inferred_boolean(callable_, repo_dir):
            returned = "Boolean"
        if returned not in ("boolean", "Boolean", "Boolean?", "java.lang.Boolean", "kotlin.Boolean"):
            # Folded to a `true`/`false` literal, a read of a string or a number would
            # become a boolean the caller then compares (`"blue".equals(true)`).
            return _finding(callable_, f"returns {'a `' + returned + '`' if returned else 'a type it does not declare'}, not a boolean"), ()
        if is_noop(callable_, 0):
            # A no-op provider turns the flag off rather than reading another key: it
            # refuses nothing beside a declaration that reads the key.
            noops.append(callable_)
            continue
        found = _judge_key(proof, callable_, 0, 0, ())
        if found is not None:
            return found, ()
        readers += callable_.body is not None
    return None, (() if readers else tuple(noops))


def _entry_key_read(argument: Node, parameter: str, proof: _Proof, language: str) -> bool:
    """Whether ``argument`` is exactly a read of the entry's key: ``flag.key``, ``flag.key()``."""
    argument = _parenthesised(argument)
    if language == "kt":
        if argument.type == "call_expression" and len(argument.named_children) == 2:
            arguments = argument.named_children[1]
            if arguments.type != "value_arguments" or arguments.named_children:
                return False
            argument = argument.named_children[0]
        if argument.type != "navigation_expression" or len(argument.named_children) != 2:
            return False
        if "".join(c.type for c in argument.children if not c.is_named) not in (".", "?."):
            return False
        owner, member = argument.named_children
        return owner.type == "identifier" and _plain(owner) == parameter and member.type == "identifier" and _plain(member) in proof.keys
    if argument.type == "field_access":
        owner, member = argument.child_by_field_name("object"), argument.child_by_field_name("field")
    elif argument.type == "method_invocation":
        owner, member = argument.child_by_field_name("object"), argument.child_by_field_name("name")
        arguments = argument.child_by_field_name("arguments")
        if arguments is None or arguments.named_children:
            return False
    else:
        return False
    return (
        owner is not None and owner.type == "identifier" and _text(owner) == parameter
        and member is not None and _text(member) in proof.keys
    )


def _sdk_sibling(proof: _Proof, callable_: _Callable, member: Node, node: Node) -> bool:
    """Whether ``member``, a read of another member of the entry (``flag.defaultValue()``),
    is a whole argument of a known SDK's typed read (:func:`_typed_sdk_read`) beside the
    entry's key at the SDK's key position (``boolVariation(flag.key(), ctx,
    flag.defaultValue())``). The SDK's signature types it, as it types any other argument
    there, and the fold drops the whole read: its value cannot reach the result. A member
    handed to the key position itself is never one."""
    language = callable_.language
    site = _call_site(member, language)
    if site is None:
        return False
    name, _receiver, position, call = site
    if not name:
        return False
    parameter = _plain(node) if language == "kt" else _text(node)
    if language == "kt":
        listed = next((c for c in call.named_children if c.type == "value_arguments"), None)
        if listed is None or any(
            c.type != "value_argument" or len(c.named_children) != 1 for c in listed.named_children
        ):
            return False  # a named or spread argument: positions are not the signature's
    arguments = _arguments(call, language)
    keyed = [
        at for at, argument in enumerate(arguments)
        if at != position and _entry_key_read(argument, parameter, proof, language)
    ]
    if any(_typed_sdk_read(call, callable_, proof.repo_dir, name, at) for at in keyed):
        return True
    return language == "kt" and bool(keyed) and _store_default(proof, callable_, call, name, position, keyed, member)


def _store_default(
    proof: _Proof, callable_: _Callable, call: Node, name: str, position: int, keyed: list[int], member: Node
) -> bool:
    """Whether ``member`` is the entry's own stored property handed as the DEFAULT of a
    documented library store read whose key position holds the entry's key
    (``preferences.getBoolean(feature.key, feature.defaultValue)``): the signature types it,
    it is what the store answers only when it holds nothing under the key, and reading it
    runs no code."""
    signature = _library_signature(call, callable_, proof.repo_dir, name)
    if signature is None or signature.default != position or signature.key not in keyed:
        return False
    parts = member.named_children
    return (
        member.type == "navigation_expression"
        and len(parts) == 2
        and "".join(c.type for c in member.children if not c.is_named) == "."
        and parts[1].type == "identifier"
        and _entry_property(proof, _plain(parts[1]))
    )


def _key_read(
    proof: _Proof, callable_: _Callable, read: Node, depth: int, stack: tuple[tuple[str, int], ...]
) -> str:
    """An entry's key read (``flag.key``): a use only when the key then reaches a read untouched,
    judged as :func:`key_refusal` judges a key handed over as a String."""
    found, place = _key_use(_string_proof(proof.repo_dir), callable_, read, depth, stack)
    if found is not None:
        return _REFUSE
    return _KEY if place == "result" else _DISCARDED


# --- the key a template may read, the entry's stored properties, and provider selectors ---
#
# Three shapes a provider chain is written in, each sound on its own (see the module
# docstring of each helper): a log line whose template reads the same key from the SDK, the
# entry's stored default handed to a store read, and a selector that picks one of several
# providers, every one of which reads the key.

#: ``(callable's where, spellings of its key, entry proof, entry parameter)`` for the
#: callable being judged: what a template hole must hand an SDK read to be the SAME key
#: (:func:`_log_read_hole`), and, in entry mode, which entry's stored properties a store
#: read's default may be (:func:`_entry_default`).
_SAME_KEY: ContextVar[tuple[tuple[str, int], frozenset[str], "_Proof | None", str] | None] = ContextVar("_SAME_KEY", default=None)


class _same_key:
    """Within a judgement of ``callable_``, the spellings of the key it is handed."""

    def __init__(self, callable_: _Callable, texts: frozenset[str], proof: "_Proof | None" = None, parameter: str = "") -> None:
        self._value = (callable_.where, texts, proof, parameter)
        self._token = None

    def __enter__(self) -> None:
        self._token = _SAME_KEY.set(self._value)

    def __exit__(self, *exc) -> None:
        _SAME_KEY.reset(self._token)


def _log_read_hole(hole: Node, callable_: _Callable, repo_dir: str | None) -> bool:
    """Whether ``hole``, the one expression of a Kotlin ``${…}``, is a known SDK's read of an
    already-fetched value (:data:`flag_cleanup.sdk_signatures.JVM_LOG_READS`) handed exactly
    the key ``callable_`` is being judged for, on a receiver declared as the SDK's type and
    imported from it: ``${remoteConfig.getString(feature.key)}``. Such a read changes nothing
    a later read of the key answers, and prints a value whose ``toString`` is the library's."""
    from flag_cleanup import sdk_signatures

    same = _SAME_KEY.get()
    if repo_dir is None or callable_.language != "kt" or same is None or same[0] != callable_.where:
        return False
    hole = _parenthesised(hole)
    if hole.type != "call_expression" or len(hole.named_children) != 2 or hole.named_children[1].type != "value_arguments":
        return False
    callee = hole.named_children[0]
    if callee.type != "navigation_expression" or "".join(c.type for c in callee.children if not c.is_named) != ".":
        return False
    arguments = hole.named_children[1].named_children
    if len(arguments) != 1 or arguments[0].type != "value_argument" or len(arguments[0].named_children) != 1:
        return False
    if re.sub(r"\s+", "", _text(arguments[0].named_children[0])) not in same[1]:
        return False
    name = _call_name(hole, "kt")
    if not name or not _typed_sdk_read(hole, callable_, repo_dir, name, 0, extensions=False, reads=sdk_signatures.jvm_log_reads):
        return False
    # A repository subclass of the SDK's type may override the read.
    return not any(_repository_implements(repo_dir, r.type_name) for r in sdk_signatures.JVM_LOG_READS if name in r.reads)


def _kotlin_type_node(repo_dir: str, name: str, package: str | None = None) -> Node | None:
    """The one Kotlin type declaration of ``name`` in the repository (in ``package`` when
    given), when the repository declares exactly one of any language and every file
    spelling the name could be read, or None."""
    from flag_cleanup import cross_file_kotlin

    declarations, unknown = _all_declarations(repo_dir, name)
    types = [d for d in declarations if d.kind == "type"]
    if unknown or len(types) != 1 or types[0].java or (package is not None and (types[0].package != package or not types[0].top_level)):
        return None
    try:
        text = Path(types[0].path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    node = cross_file_kotlin._parse(text).descendant_for_byte_range(types[0].at, types[0].at)
    while node is not None and node.type != "class_declaration":
        node = node.parent
    return node if node is not None and node.start_byte == types[0].at else None


def _names_repository_type(callable_: _Callable, simple: str, repo_dir: str) -> bool:
    """Whether ``simple``, spelled in ``callable_``'s file, is the repository's one type of
    that name: imported by name from its package, or in the caller's own package with no
    import of the name (an explicit import or the own package outranks a star import)."""
    declarations, unknown = _all_declarations(repo_dir, simple)
    types = [d for d in declarations if d.kind == "type"]
    if unknown or len(types) != 1 or not types[0].top_level:
        return False
    imported = callable_.imports.get(simple)
    if imported is not None:
        return imported == f"{types[0].package}.{simple}"
    return types[0].package == callable_.package


def _plain_property(declaration: Node) -> bool:
    """Whether a Kotlin ``property_declaration`` is a ``val`` stored without a getter or delegate."""
    kinds = {c.type for c in declaration.children}
    return "val" in kinds and "getter" not in kinds and "setter" not in kinds and "property_delegate" not in kinds and "by" not in kinds


def _entry_default(argument: Node, at: int, call: Node, callable_: _Callable, repo_dir: str) -> bool:
    """Whether ``argument``, at ``at`` of a documented library store read, is that read's
    default (:attr:`~flag_cleanup.sdk_signatures.LibraryMethod.default`) spelled as a property
    the entry being judged stores: ``preferences.getBoolean(feature.key, feature.defaultValue)``.
    The signature types it, and it is answered only when the store holds no value under the
    key, so it cannot change which key is read."""
    same = _SAME_KEY.get()
    if same is None or same[0] != callable_.where or same[2] is None or callable_.language != "kt":
        return False
    proof, parameter = same[2], same[3]
    signature = _library_signature(call, callable_, repo_dir, _call_name(call, "kt"))
    if signature is None or signature.default != at:
        return False
    argument = _parenthesised(argument)
    parts = argument.named_children
    return (
        argument.type == "navigation_expression"
        and len(parts) == 2
        and "".join(c.type for c in argument.children if not c.is_named) == "."
        and parts[0].type == "identifier" and _plain(parts[0]) == parameter
        and parts[1].type == "identifier"
        and _entry_property(proof, _plain(parts[1]))
    )


def _entry_property(proof: _Proof, name: str) -> bool:
    """Whether ``name`` is a property the entry's own enum stores: a ``val`` of its primary
    constructor or of its body with no getter and no delegate, in an enum whose entries have
    no bodies (one could override it). Reading it runs no code."""
    if not proof.owner or name in proof.keys:
        return False
    memo = source_index.transform_memo("jvm_entry_accessors.entry_property")
    key = (source_index.checkout_root(proof.repo_dir), proof.owner, proof.module, name)
    if memo is not None and key in memo:
        return memo[key]
    found = False
    node = _kotlin_type_node(proof.repo_dir, proof.owner, proof.module)
    body = next((c for c in node.named_children if c.type == "enum_class_body"), None) if node is not None else None
    if node is not None and body is not None and not any(
        e.type == "enum_entry" and any(c.type == "class_body" for c in e.named_children) for e in body.named_children
    ):
        constructor = next((c for c in node.named_children if c.type == "primary_constructor"), None)
        for parameter in _walk_nodes(constructor) if constructor is not None else ():
            if parameter.type != "class_parameter":
                continue
            ident = next((c for c in parameter.named_children if c.type == "identifier"), None)
            if ident is not None and _plain(ident) == name:
                found = "val" in {c.type for c in parameter.children}
        for member in body.named_children:
            if member.type == "property_declaration" and _kotlin_property(member, name) is not None:
                found = _plain_property(member)
    if memo is not None:
        memo[key] = found
    return found


#: Standard-library collection types and factories a selector's providers may be held in.
_SELECTOR_COLLECTIONS = frozenset(
    {"List", "MutableList", "ArrayList", "CopyOnWriteArrayList", "Collection", "MutableCollection", "Iterable",
     "Set", "MutableSet", "HashSet", "LinkedHashSet", "CopyOnWriteArraySet"}
)
_SELECTOR_FACTORIES = frozenset({"listOf", "mutableListOf", "arrayListOf", "setOf", "mutableSetOf", "hashSetOf", "linkedSetOf"})
#: The standard-library steps a selector chain is made of; a repository function of one of
#: these names may be what a call runs, and refuses.
_SELECTOR_STEPS = frozenset({"filter", "sortedBy", "sortedByDescending", "first", "firstOrNull"})


def _selector(proof: _Proof, callable_: _Callable, parameter: str, depth: int, stack: tuple[tuple[str, int], ...]) -> bool | None:
    """The verdict on a Kotlin provider selector, or None when the body is not one::

        <providers>.filter { it.<m>(p) }
            [.sortedBy(E::<prop>) | .sortedByDescending { it.<prop> } ...]
            .firstOrNull()?.<n>(p) [?: p.<stored property> | ?: <boolean literal>]

    (``.first().<n>(p)`` too), as the whole expression body or the one ``return``. It
    passes when ``providers`` is a property of a standard collection of a repository
    interface ``E`` that no lambda can implement; every repository implementation of ``E``'s
    ``n`` passes this proof handed the entry (so whichever provider answers reads the key);
    every implementation of ``m`` is a pure predicate (:func:`_predicate_refusal`); a sort key
    is a property every declaration of which is stored, of a plain type; and the repository
    declares no function of a step's name. Anything else in that shape refuses."""
    expression = _sole_expression(callable_)
    if expression is None:
        return None
    fallback = None
    if expression.type == "binary_expression" and _operator(expression) == "?:" and len(expression.named_children) == 2:
        expression, fallback = expression.named_children
    steps = _chain_steps(expression)
    if steps is None or steps[0][0] != "filter":
        return None
    # From here on the body IS a selector: any departure refuses.
    collection = steps[0][3]
    forward_name, forward_operator, forward_args, _r = steps[-1]
    pick_name, pick_operator, pick_args, _r2 = steps[-2] if len(steps) >= 3 else ("", "", None, None)
    # Only `firstOrNull()`: `first()` throws when no provider answers, and a fold would
    # remove that failure.
    if pick_name != "firstOrNull" or pick_args is None or pick_args.named_children:
        return False
    if forward_operator != "?." or not _sole_argument_is(forward_args, parameter):
        return False
    if fallback is None or not _selector_fallback(proof, fallback, parameter):
        return False  # `Boolean?` is no read of the key
    element = _selector_element(collection, callable_, proof.repo_dir)
    if element is None or _selector_imports(callable_, collection, proof.repo_dir):
        return False
    declared = _scan(proof.repo_dir, frozenset(_SELECTOR_STEPS), None, tolerant=True)
    if declared.unparsed or any(c.named(n) for c in declared.callables for n in _SELECTOR_STEPS):
        return False
    filter_args = steps[0][2]
    predicate = _filter_predicate(filter_args, parameter)
    if predicate is None:
        return False
    for name, operator, arguments, _receiver in steps[1:-2]:
        if name not in ("sortedBy", "sortedByDescending") or operator != "." or not _sort_key(arguments, element, proof):
            return False
    for member, check in ((predicate, "predicate"), (forward_name, "forward")):
        callees = _scan(proof.repo_dir, frozenset({member}), None)
        if callees.unparsed:
            return False
        types, complete = _closure_of(proof, element)
        if not complete or not _member_declared(proof, callees, types, member, 0):
            return False
        judged = False
        for callee in _reached(proof, callees, _Target(element), member, 0):
            if not callee.parameters:
                continue
            kind = callee.parameters[0][1]
            if kind in proof.accepting:
                if len(callee.parameters) != 1:
                    return False  # another parameter's default may run code on every call
                if check == "forward":
                    if not _judge(proof, callees, callee, 0, depth + 1, stack + (callable_.where,)):
                        return False
                elif _predicate_refusal(proof, callee) is not None:
                    return False
                judged = True
            elif kind in _CLOSED or (kind != _UNKNOWN and _declared_type(proof.repo_dir, kind)):
                continue  # the entry cannot be passed to it
            else:
                return False
        if not judged:
            return False
    return True


#: Where an explicit import of a selector's collection type or factory may come from: the
#: packages Kotlin's default imports take them from.
_SELECTOR_PACKAGES = frozenset({"java.util", "java.util.concurrent", "kotlin.collections"})


def _selector_imports(callable_: _Callable, collection: Node, repo_dir: str) -> bool:
    """Whether the caller's file may bind a selector step, its collection type or its
    factory to something other than the standard library's: an explicit or star import
    outranks the default imports. Any star import refuses, as does an explicit import of a
    step's name (``filter``, ``firstOrNull``, …), or of the collection's written type or
    initialiser from a package other than ``java.util``, ``java.util.concurrent`` or
    ``kotlin.collections``."""
    from flag_cleanup import cross_file_kotlin

    root = _file_root(callable_.node)
    for imp in (c for c in root.named_children if c.type == "import"):
        if _text(imp).rstrip().endswith("*"):
            return True
    names = set(_SELECTOR_STEPS)
    if collection.type == "navigation_expression" and len(collection.named_children) == 2:
        collection = collection.named_children[1]
    found = _kotlin_binding(_plain(collection), collection, repo_dir) if collection.type == "identifier" else None
    holder = found.declaration if found is not None else None
    if holder is None:
        return True
    variable = next((c for c in holder.named_children if c.type == "variable_declaration"), None)
    written = next((c for c in variable.named_children if c.type == "user_type"), None) if variable is not None else None
    for node in (written, found.value):
        head = node.named_children[0] if node is not None and node.named_children else None
        if head is not None and head.type == "identifier":
            names.add(_plain(head))
    for imp in cross_file_kotlin._imports(root):
        if imp.local not in names:
            continue
        if imp.local in _SELECTOR_STEPS or imp.target.rsplit(".", 1)[-1] != imp.local:
            return True
        if imp.target.rsplit(".", 1)[0] not in _SELECTOR_PACKAGES:
            return True
    return False


def _sole_expression(callable_: _Callable) -> Node | None:
    """The one expression a Kotlin body is: an expression body, or a block holding only a
    ``return`` of it."""
    body = callable_.body
    if body is None or body.type != "function_body":
        return None
    parts = [c for c in body.named_children if c.type not in _JVM_COMMENTS]
    if any(c.type == "=" for c in body.children):
        return _parenthesised(parts[0]) if len(parts) == 1 else None
    statements = _body_statements(callable_)
    if statements is None or len(statements) != 1 or statements[0].type != "return_expression":
        return None
    values = statements[0].named_children
    return _parenthesised(values[0]) if len(values) == 1 else None


def _chain_steps(expression: Node) -> list[tuple[str, str, Node | None, Node]] | None:
    """A chain of member calls ``r.a(…).b { … }?.c(…)``, first step first, as
    ``(name, operator, value_arguments or annotated_lambda, receiver)``; None for anything
    else (a call with both, an index, a property)."""
    steps: list[tuple[str, str, Node | None, Node]] = []
    node = expression
    while node.type == "call_expression" and len(node.named_children) == 2:
        callee, arguments = node.named_children
        if callee.type != "navigation_expression" or len(callee.named_children) != 2 or arguments.type not in ("value_arguments", "annotated_lambda"):
            return None
        receiver, member = callee.named_children
        if member.type != "identifier":
            return None
        steps.append((_plain(member), "".join(c.type for c in callee.children if not c.is_named), arguments, receiver))
        node = receiver
    if not steps:
        return None
    steps.reverse()
    return steps


def _sole_argument_is(arguments: Node | None, parameter: str) -> bool:
    if arguments is None or arguments.type != "value_arguments":
        return False
    listed = arguments.named_children
    return (
        len(listed) == 1 and listed[0].type == "value_argument" and len(listed[0].named_children) == 1
        and listed[0].named_children[0].type == "identifier" and _plain(listed[0].named_children[0]) == parameter
    )


def _selector_fallback(proof: _Proof, fallback: Node, parameter: str) -> bool:
    """``?: true``/``?: false``, or ``?: p.<a property the entry stores>``."""
    fallback = _parenthesised(fallback)
    if fallback.type == "identifier":
        return _plain(fallback) in ("true", "false")
    parts = fallback.named_children
    return (
        fallback.type == "navigation_expression"
        and len(parts) == 2
        and "".join(c.type for c in fallback.children if not c.is_named) == "."
        and parts[0].type == "identifier" and _plain(parts[0]) == parameter
        and parts[1].type == "identifier" and _entry_property(proof, _plain(parts[1]))
    )


def _selector_element(collection: Node, callable_: _Callable, repo_dir: str) -> str | None:
    """The element type of the collection a selector filters: a property (``this.`` or
    bare) declared with, or initialised by, a standard collection type or factory of one
    repository interface no lambda can implement."""
    if collection.type == "navigation_expression" and len(collection.named_children) == 2 and collection.named_children[0].type == "this_expression":
        collection = collection.named_children[1]
    if collection.type != "identifier":
        return None
    found = _kotlin_binding(_plain(collection), collection, repo_dir)
    holder = found.declaration if found is not None else None
    if found is None or found.aliased or holder is None or holder.type != "property_declaration" or not _plain_property(holder):
        return None
    variable = next((c for c in holder.named_children if c.type == "variable_declaration"), None)
    written = next((c for c in variable.named_children if c.type == "user_type"), None) if variable is not None else None
    # Whatever the declared type, the list is what the initialiser builds: it must be a
    # standard factory or collection class called with no arguments, which no repository
    # declaration of that name can stand for (a repository `ArrayList` subclass's
    # `iterator()` would run on every `filter`).
    value = found.value
    if value is None or value.type != "call_expression" or not value.named_children:
        return None
    maker = value.named_children[0]
    arguments_node = next((c for c in value.named_children if c.type == "value_arguments"), None)
    if (
        maker.type != "identifier"
        or _plain(maker) not in (_SELECTOR_COLLECTIONS | _SELECTOR_FACTORIES)
        or arguments_node is None
        or arguments_node.named_children
        or any(c.type == "annotated_lambda" for c in value.named_children)
        or _repository_type(repo_dir, _plain(maker))
    ):
        return None
    declared = _scan(repo_dir, frozenset({_plain(maker)}), None, tolerant=True)
    if declared.unparsed or any(c.named(_plain(maker)) for c in declared.callables):
        return None
    if written is None:
        written = value  # `CopyOnWriteArrayList<E>()`, `mutableListOf<E>()`
    head = written.named_children[0] if written.named_children else None
    arguments = next((c for c in written.named_children if c.type == "type_arguments"), None)
    if head is None or head.type != "identifier" or arguments is None:
        return None
    outer = _plain(head)
    if outer not in (_SELECTOR_COLLECTIONS | _SELECTOR_FACTORIES) or _repository_type(repo_dir, outer):
        return None
    if written.type == "call_expression" and outer not in _SELECTOR_FACTORIES and not outer[:1].isupper():
        return None
    projections = [c for c in arguments.named_children if c.type == "type_projection"]
    if len(projections) != 1:
        return None
    inner = projections[0].named_children
    if len(inner) != 1 or inner[0].type != "user_type" or len(inner[0].named_children) != 1:
        return None
    element = _plain(inner[0].named_children[0])
    node = _kotlin_type_node(repo_dir, element)
    if node is None or not _is_interface(node) or _kotlin_is_sam(node) or not _names_repository_type(callable_, element, repo_dir):
        return None
    if _spells_class_literal(repo_dir, element):
        return None
    return element


def _spells_class_literal(repo_dir: str, name: str) -> bool:
    """Whether any Kotlin or Java file spells ``name::class`` or ``name.class``: a dynamic
    proxy or reflection may build an implementation no declaration shows."""
    pattern = re.compile(rf"(?<![\w.]){re.escape(name)}\s*(?:::\s*class|\.\s*class)\b")
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            if pattern.search(Path(source.path).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            return True
    return False


def _filter_predicate(arguments: Node | None, parameter: str) -> str | None:
    """``m`` of ``filter { it.m(p) }`` or ``filter { x -> x.m(p) }``, or None."""
    if arguments is None or arguments.type != "annotated_lambda":
        return None
    literal = next((c for c in arguments.named_children if c.type == "lambda_literal"), None)
    if literal is None:
        return None
    parts = [c for c in literal.named_children if c.type not in _JVM_COMMENTS]
    receiver_name = "it"
    if parts and parts[0].type == "lambda_parameters":
        names = [c for c in parts[0].named_children if c.type == "variable_declaration"]
        ident = next((c for c in names[0].named_children if c.type == "identifier"), None) if len(names) == 1 else None
        if ident is None or len(parts[0].named_children) != 1 or len(names[0].named_children) != 1:
            return None
        receiver_name = _plain(ident)
        parts = parts[1:]
    if len(parts) == 1 and parts[0].type == "statements":
        parts = list(parts[0].named_children)
    if len(parts) != 1 or receiver_name == parameter:
        return None
    steps = _chain_steps(parts[0])
    if steps is None or len(steps) != 1:
        return None
    name, operator, call_arguments, receiver = steps[0]
    if operator != "." or receiver.type != "identifier" or _plain(receiver) != receiver_name or not _sole_argument_is(call_arguments, parameter):
        return None
    return name


def _sort_key(arguments: Node | None, element: str, proof: _Proof) -> bool:
    """``(E::prop)`` or ``{ it.prop }`` / ``{ x -> x.prop }``, ``prop`` a property every
    declaration of which is stored and the element type's of a plain type."""
    if arguments is None:
        return False
    prop = None
    if arguments.type == "value_arguments":
        listed = arguments.named_children
        reference = listed[0].named_children[0] if len(listed) == 1 and listed[0].type == "value_argument" and len(listed[0].named_children) == 1 else None
        if (
            reference is not None and reference.type == "navigation_expression" and len(reference.named_children) == 2
            and "".join(c.type for c in reference.children if not c.is_named) == "::"
            and reference.named_children[0].type == "identifier" and _plain(reference.named_children[0]) == element
            and reference.named_children[1].type == "identifier"
        ):
            prop = _plain(reference.named_children[1])
    elif arguments.type == "annotated_lambda":
        literal = next((c for c in arguments.named_children if c.type == "lambda_literal"), None)
        parts = [c for c in literal.named_children if c.type not in _JVM_COMMENTS] if literal is not None else []
        receiver_name = "it"
        if parts and parts[0].type == "lambda_parameters":
            names = [c for c in parts[0].named_children if c.type == "variable_declaration"]
            ident = next((c for c in names[0].named_children if c.type == "identifier"), None) if len(names) == 1 else None
            if ident is None:
                return False
            receiver_name = _plain(ident)
            parts = parts[1:]
        if len(parts) == 1 and parts[0].type == "statements":
            parts = list(parts[0].named_children)
        if (
            len(parts) == 1 and parts[0].type == "navigation_expression" and len(parts[0].named_children) == 2
            and "".join(c.type for c in parts[0].children if not c.is_named) == "."
            and parts[0].named_children[0].type == "identifier" and _plain(parts[0].named_children[0]) == receiver_name
            and parts[0].named_children[1].type == "identifier"
        ):
            prop = _plain(parts[0].named_children[1])
    return prop is not None and _stored_everywhere(proof.repo_dir, element, prop)


def _stored_everywhere(repo_dir: str, element: str, prop: str) -> bool:
    """Whether reading ``prop`` off any ``element`` runs no code: the interface declares it
    as a ``val`` of a plain final type (so an override has that type too), every Kotlin
    property of the name in the repository is stored (no getter, no delegate; a constructor
    property cannot have one), and no Java file declares a getter of it, the only way a Java
    class implements a Kotlin property."""
    node = _kotlin_type_node(repo_dir, element)
    body = next((c for c in node.named_children if c.type == "class_body"), None) if node is not None else None
    own = [m for m in (body.named_children if body is not None else ()) if m.type == "property_declaration" and _kotlin_property(m, prop) is not None]
    if len(own) != 1 or not _plain_property(own[0]):
        return False
    variable = next((c for c in own[0].named_children if c.type == "variable_declaration"), None)
    written = next((c for c in variable.named_children if c.type == "user_type"), None) if variable is not None else None
    if written is None or _text(written) not in _JVM_PLAIN_TYPES or _repository_type(repo_dir, _text(written)):
        return False
    declarations, unknown = _all_declarations(repo_dir, prop)
    if unknown:
        return False
    getter = re.compile(rf"\b(?:get|is){re.escape(prop[:1].upper() + prop[1:])}\s*\(")
    for source in source_index.files(repo_dir, (".java",), with_ignored=True):
        try:
            if getter.search(Path(source.path).read_text(encoding="utf-8", errors="replace")):
                return False
        except OSError:
            return False
    for decl in declarations:
        if decl.java or decl.kind != "value":
            continue  # Java implements a Kotlin property only through the getter checked above
        try:
            text = Path(decl.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        from flag_cleanup import cross_file_kotlin

        at = cross_file_kotlin._parse(text).descendant_for_byte_range(decl.at, decl.at)
        while at is not None and at.type not in ("property_declaration", "class_parameter", "parameter", "variable_declaration", "enum_entry"):
            at = at.parent
        if at is not None and at.type == "property_declaration" and at.start_byte == decl.at and not _plain_property(at):
            return False
    return True


def _entry_reference(node: Node, proof: _Proof, callee: _Callable) -> bool:
    """``Owner.NAME``: an entry of the proof's own enum, the owner spelled by its simple name,
    naming the repository's enum in the file (:func:`_names_repository_type`) and bound to
    no value at that site."""
    node = _parenthesised(node)
    parts = node.named_children
    return (
        bool(proof.owner)
        and node.type == "navigation_expression"
        and len(parts) == 2
        and "".join(c.type for c in node.children if not c.is_named) == "."
        and parts[0].type == "identifier" and _plain(parts[0]) == proof.owner
        and parts[1].type == "identifier"
        and _plain(parts[1]) in _enum_entries(proof)
        and _kotlin_binding(proof.owner, node, proof.repo_dir) is None
        and _names_repository_type(callee, proof.owner, proof.repo_dir)
    )


def _enum_entries(proof: _Proof) -> frozenset[str]:
    """The entry names of the proof's own Kotlin enum (not a companion's property, whose
    getter may run code)."""
    node = _kotlin_type_node(proof.repo_dir, proof.owner, proof.module)
    body = next((c for c in node.named_children if c.type == "enum_class_body"), None) if node is not None else None
    names = set()
    for entry in body.named_children if body is not None else ():
        ident = next((c for c in entry.named_children if c.type == "identifier"), None) if entry.type == "enum_entry" else None
        if ident is not None:
            names.add(_plain(ident))
    return frozenset(names)


def _predicate_refusal(proof: _Proof, callee: _Callable) -> str | None:
    """Why a selector's predicate, handed the entry first, may have an effect or depend on more
    than which entry it is, or None. A body-less declaration passes unless a lambda can
    implement it. A body is log lines (:func:`_jvm_sink`) and then one value, built only
    from boolean literals, ``!``/``&&``/``||``, ``if``/``when`` over those, the entry
    compared with an entry of its own enum (``p == Owner.X``, ``when (p) { Owner.X -> … }``:
    an enum's ``equals`` is final), and a documented library read or lookup of a store
    (``preferences.contains(p.key)``) handed the entry's key."""
    parameter = callee.parameters[0][0]
    if not parameter or _default_mentions(callee, parameter):
        return "mentions the entry in a default argument"
    if callee.language != "kt":
        return "is not Kotlin"
    if callee.body is None:
        return "may be implemented by a lambda" if callee.sam else None
    statements = _body_statements(callee)
    if statements is None:
        return "has a body this cannot read as statements"
    if statements:
        *sides, final = statements
        if final.type != "return_expression" or len(final.named_children) != 1:
            return "does not end in a return of one value"
        value = final.named_children[0]
        for side in sides:
            if side.type not in ("call_expression",) or not _jvm_sink(side, callee, proof.repo_dir, frozenset()):
                return f"runs `{_text(side)[:60]}`"
            if any(n.type == "identifier" and _plain(n) == parameter for n in _walk_nodes(side)):
                return "logs the entry"
    else:
        value = _sole_expression(callee)
        if value is None:
            return "has a body this cannot read"
    with _same_key(callee, frozenset(f"{parameter}.{k}" for k in proof.keys), proof, parameter):
        return None if _pure_predicate(value, callee, parameter, proof) else f"returns `{_text(value)[:60]}`"


def _pure_predicate(node: Node, callee: _Callable, parameter: str, proof: _Proof) -> bool:
    node = _parenthesised(node)
    kind = node.type
    if kind == "identifier":
        return _plain(node) in ("true", "false")
    if kind == "unary_expression":
        return _operator(node) == "!" and len(node.named_children) == 1 and _pure_predicate(node.named_children[0], callee, parameter, proof)
    if kind == "binary_expression" and len(node.named_children) == 2:
        operator = _operator(node)
        left, right = (_parenthesised(c) for c in node.named_children)
        if operator in ("&&", "||"):
            return _pure_predicate(left, callee, parameter, proof) and _pure_predicate(right, callee, parameter, proof)
        if operator in ("==", "!=", "===", "!=="):
            for one, other in ((left, right), (right, left)):
                if one.type == "identifier" and _plain(one) == parameter and _entry_reference(other, proof, callee):
                    return True
        return False
    if kind == "if_expression":
        parts = node.named_children
        if len(parts) != 3 or "else" not in {c.type for c in node.children}:
            return False
        branches = [_single_expression(b) for b in parts[1:]]
        return _pure_predicate(parts[0], callee, parameter, proof) and all(
            b is not None and _pure_predicate(b, callee, parameter, proof) for b in branches
        )
    if kind == "when_expression":
        subject = next((c for c in node.named_children if c.type == "when_subject"), None)
        if subject is not None:
            inner = [c for c in subject.named_children if c.type not in _JVM_COMMENTS]
            if len(inner) != 1 or inner[0].type != "identifier" or _plain(inner[0]) != parameter:
                return False
        entries = [c for c in node.named_children if c.type == "when_entry"]
        if not entries or not any("else" in {c.type for c in e.children} for e in entries):
            return False
        for entry in entries:
            parts = [c for c in entry.named_children if c.type not in _JVM_COMMENTS]
            if not parts:
                return False
            *conditions, body = parts
            for condition in conditions:
                if condition.type == "when_condition" and len(condition.named_children) == 1:
                    condition = condition.named_children[0]
                if subject is not None and not _entry_reference(condition, proof, callee):
                    return False
                if subject is None and not _pure_predicate(condition, callee, parameter, proof):
                    return False
            branch = _single_expression(body) if body.type in ("control_structure_body", "block") else body
            if branch is None or not _pure_predicate(branch, callee, parameter, proof):
                return False
        return True
    if kind == "call_expression":
        name = _call_name(node, "kt")
        receiver = _receiver_node(node, "kt")
        if not name or receiver is None or any(c.type == "annotated_lambda" for c in node.named_children):
            return False
        if any(n.type == "identifier" and _plain(n) == parameter for n in _walk_nodes(receiver)):
            return False
        signature = _library_signature(node, callee, proof.repo_dir, name)
        if signature is None or signature.returns != "boolean":
            return False
        position = signature.key if signature.key is not None else signature.lookup
        if position is None:
            return False
        texts = _SAME_KEY.get()[1]
        for at, argument in enumerate(_arguments(node, "kt")):
            spelled = re.sub(r"\s+", "", _text(argument))
            if at == position:
                if spelled not in texts:
                    return False
            elif not _inert_value(argument, callee, frozenset(), proof.repo_dir):
                return False
        return True
    return False


# --- the entry point ----------------------------------------------------------


def takes_entry(
    repo_dir: str,
    accessor: str,
    owner: str,
    module: str,
    keys: frozenset[str],
    kotlin_caller: bool,
) -> bool:
    """Whether ``accessor(<entry of owner>)`` reaches only declarations that read the entry's key.

    ``keys`` are the entry's proven key spellings (``key``, ``key()``);
    ``kotlin_caller`` says the call is Kotlin, where a value of the accessor's
    name can be invoked too, and names are Kotlin names (a Java caller reaches
    a Kotlin function by its ``@JvmName``). See the module docstring for the
    rule. Memoised per transform.
    """
    memo = source_index.transform_memo("jvm_entry_accessors")
    memo_key = (source_index.checkout_root(repo_dir), accessor, owner, module, keys, kotlin_caller)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    verdict = _takes_entry(repo_dir, accessor, owner, module, keys, kotlin_caller)
    if memo is not None:
        memo[memo_key] = verdict
    return verdict


def _takes_entry(
    repo_dir: str, accessor: str, owner: str, module: str, keys: frozenset[str], kotlin_caller: bool
) -> bool:
    scan = _scan(repo_dir, frozenset({accessor}), accessor)
    if scan.unparsed:
        return False
    if kotlin_caller:
        if scan.kotlin_value:
            return False
        if any(package not in scan.top_level_packages for package in scan.imported_from):
            return False  # an import of something else of that name: a library property, say
    accepting, complete = _enum_closure(repo_dir, owner, module)
    if not complete:
        return False
    proof = _Proof(repo_dir, accepting, _key_names(keys), owner=owner, module=module)
    judged = False
    for callable_ in scan.callables:
        if not callable_.named(accessor) or not callable_.parameters:
            continue
        first = callable_.parameters[0][1]
        if first in accepting:
            if not _judge(proof, scan, callable_, 0, 0, ()):
                return False
            judged = True
        elif first in _CLOSED or (first != _UNKNOWN and _declared_type(repo_dir, first)):
            continue  # the entry cannot be passed to it
        else:
            return False
    return judged
