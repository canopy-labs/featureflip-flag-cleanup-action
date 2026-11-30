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
    if callable_.body is None:
        return not callable_.sam
    if callable_.language == "kt" and _interpolates(callable_.body, parameter):
        return False
    if _body_refusal(callable_, proof.repo_dir, returns_read=True, depth=depth) is not None:
        return False  # a statement beside the read may change what it returns
    verdicts: list[str] = []
    walk = [callable_.body]
    while walk:
        node = walk.pop()
        walk.extend(node.named_children)
        if node.type != "identifier" or (_plain(node) if callable_.language == "kt" else _text(node)) != parameter:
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
        others = [a for i, a in enumerate(_arguments(call, language)) if i != position]
        if not all(_inert_sibling(a, callable_) for a in others):
            return _finding(callable_, f"hands the key to `{name}` beside a string, or an argument that may be one, which may test the key rather than read it"), ""
        return None, place
    if _library_read(call, callable_, proof.repo_dir, name, position):
        # A documented library read on a value of the library's type, which no class of
        # the repository can be: none of the repository's `name` declarations runs.
        if loose:
            return None, place
        others = [a for i, a in enumerate(_arguments(call, language)) if i != position]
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
    from flag_cleanup import sdk_signatures

    receiver = _receiver_node(call, callable_.language)
    if receiver is None:
        return False
    owner = _library_type(receiver, callable_, repo_dir)
    if owner is None:
        return False
    signature = sdk_signatures.jvm_library(owner, name, _argument_count(call, callable_.language))
    if signature is None or signature.returns != "boolean" or signature.key != position:
        return False
    return not _repository_implements(repo_dir, owner.rsplit(".", 1)[-1])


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
#: Types whose `toString` is the library's: a value of one is inert as a log argument.
_JVM_PLAIN_TYPES = frozenset(
    {"String", "Boolean", "Int", "Long", "Short", "Byte", "Char", "Double", "Float", "boolean", "int", "long",
     "short", "byte", "char", "double", "float", "Integer", "Character", "CharSequence"}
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
    Kotlin's ``println``), or a method of a ``val``/``final`` logger field a known factory
    makes (``LoggerFactory.getLogger``, ``KotlinLogging.logger``, ``LogManager.getLogger``,
    ``Logger.getLogger``). No class of the repository may implement the logger's type, and
    a trailing lambda is never inert."""
    language = callable_.language
    if language == "kt" and any(c.type == "annotated_lambda" for c in call.named_children):
        return False
    if not all(_inert_value(a, callable_, inert) for a in _arguments(call, language)):
        return False
    name = _call_name(call, language)
    receiver = _receiver_node(call, language)
    root = _file_root(call)
    if receiver is None:
        if language == "kt" and name in ("println", "print"):
            declared = _scan(repo_dir, frozenset({name}), None, tolerant=True)
            return not declared.unparsed and not any(c.named(name) for c in declared.callables)
        return False
    receiver = _parenthesised(receiver)
    spelled = re.sub(r"\s+", "", _text(receiver))
    if spelled in ("System.out", "System.err") and name in ("println", "print", "printf", "format"):
        return not _declared_type(repo_dir, "System")
    if receiver.type != "identifier":
        return False
    simple = _plain(receiver)
    for qualified, methods in _JVM_STATIC_LOGS.items():
        if qualified.rsplit(".", 1)[-1] == simple and name in methods:
            if _binding(simple, call, callable_, repo_dir) is None and _imported_as(root, language, simple, qualified, repo_dir):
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


def _parameter_types(callable_: _Callable) -> dict[str, str]:
    return {name: kind for name, kind in callable_.parameters if name}


def _inert_value(node: Node, callable_: _Callable, inert: frozenset[str]) -> bool:
    """A value that runs no code when read or printed: a literal; a parameter of a plain type
    (``String``, a primitive: its ``toString`` is the library's) or a local of the body this
    accepted (``inert``); a string template or a concatenation of those. No call, lambda,
    property or field read (a getter may run), ``this``."""
    node = _parenthesised(node)
    if node.type in _PLAIN_LITERALS or node.type == "number_literal" or (
        node.type == "identifier" and _plain(node) in ("true", "false", "null")
    ):
        return True
    if node.type in _STRING_LITERALS:
        return all(_inert_name(n, callable_, inert) for n in _string_holes(node))
    if node.type == "identifier":
        return _inert_name(_plain(node), callable_, inert)
    if node.type == "binary_expression" and _operator(node) == "+" and len(node.named_children) == 2:
        return all(_inert_value(c, callable_, inert) for c in node.named_children)
    return False


def _inert_name(name: str, callable_: _Callable, inert: frozenset[str]) -> bool:
    if name in inert:
        return True
    kind = _parameter_types(callable_).get(name)
    return kind is not None and kind.rstrip("?") in _JVM_PLAIN_TYPES


def _string_holes(node: Node) -> list[str]:
    """The names a Kotlin string template reads (``$x``, ``${x}``); ``["<code>"]`` for a hole
    that is not a bare name (``${f()}``, ``${a.b}``), which no caller accepts."""
    holes: list[str] = []
    for child in node.named_children:
        if child.type == "interpolation":
            inner = [c for c in child.named_children]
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
      (:func:`_pure_call`).

    Any other statement (an assignment, an ``if``, a loop, a ``try``, a call bound or
    tested), a second ``return`` anywhere, or a lambda refuses."""
    statements = _body_statements(callable_)
    if statements is None:
        return "has a body this cannot read as statements"
    language = callable_.language
    if not statements:
        if not returns_read and callable_.body is not None:
            expression = [c for c in callable_.body.named_children if c.type not in _JVM_COMMENTS]
            if expression and not _inert_value(expression[0], callable_, frozenset()) and not _pure_expression_call(expression[0], callable_, repo_dir, depth, stack):
                return "returns a value this cannot prove inert"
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
            if _inert_value(value, callable_, frozenset(inert)):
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
                if ident is not None and value is not None and _inert_value(value, callable_, frozenset(inert)):
                    inert.add(_text(ident))
                    continue
                if ident is not None and value is not None and _sdk_chain(value, callable_, repo_dir)[0] is not None:
                    continue  # the SDK's own singleton client (`OpenFeatureAPI.getInstance().getClient()`)
                return f"binds `{_text(ident) if ident is not None else '?'}` to a value that may run code"
            continue
        call = statement
        if language == "java":
            call = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else statement
        if call.type in ("call_expression", "method_invocation"):
            if _jvm_sink(call, callable_, repo_dir, frozenset(inert | read_vals)):
                continue
            why = _pure_call(call, callable_, repo_dir, depth, stack, frozenset(inert | read_vals))
            if why is None:
                continue
            return f"runs `{_text(call)[:60]}` beside the read, which {why}"
        return f"runs a statement beside the read that may change what it returns (`{_text(statement).splitlines()[0][:60]}`)"
    for node in _walk_nodes(callable_.body):
        if node.type in ("return_expression", "return_statement") and node.id != final.id:
            return "returns from more than one place"
        if node.type in ("lambda_literal", "anonymous_function", "object_literal", "lambda_expression"):
            return "holds a lambda or an object"
    if not returns_read and returned is not None and not _inert_value(returned, callable_, frozenset(inert)):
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
    name in the repository) in the caller's own class, or at the top level of its package;
    the caller's class has no supertype the repository does not declare, and the file
    imports nothing of that name and nothing with ``*``. Pure: every such declaration's
    body passes :func:`_body_refusal` as a helper, to a depth of four; its arguments inert."""
    language = callable_.language
    name = _call_name(call, language)
    receiver = _receiver_node(call, language)
    if not name:
        return "calls something this cannot name"
    if receiver is not None and _parenthesised(receiver).type not in ("this_expression", "this"):
        return f"calls `{name}` on `{_text(receiver)}`, which is no known logging call"
    if language == "kt" and any(c.type == "annotated_lambda" for c in call.named_children):
        return f"hands `{name}` a lambda"
    if not all(_inert_value(a, callable_, inert) for a in _arguments(call, language)):
        return f"hands `{name}` an argument that may run code"
    if depth >= _JVM_PURE_DEPTH:
        return f"calls `{name}` through more functions than this follows"
    root = _file_root(call)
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
        package = callee.top_level and callee.package == callable_.package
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
    """A call whose value nothing reads that the body rule accepts: a known logging call or a
    repository-only pure call, reading only literals, plain parameters and locals."""
    inert = frozenset(_locals_of(callable_))
    return _jvm_sink(call, callable_, repo_dir, inert) or _pure_call(call, callable_, repo_dir, 0, (), inert) is None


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


def _typed_sdk_read(call: Node, callable_: _Callable, repo_dir: str, name: str, position: int, extensions: bool = True) -> bool:
    """Whether ``call`` is a known SDK's typed boolean read with the key at its key
    position, on a receiver declared (never inferred, never through an import alias) as
    the SDK's type: written bare and imported from the SDK, or written qualified with the
    SDK's own package; a type the repository declares under that name is not the SDK's."""
    from flag_cleanup import sdk_signatures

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
    for read in sdk_signatures.jvm_reads(found.kind):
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
    if callable_.body is None:
        if callable_.sam and _lambda_implementable(proof.repo_dir, callable_):
            return _finding(callable_, "is a function a lambda can implement, whose body cannot be found")
        return None
    if callable_.language == "kt" and _interpolates(callable_.body, parameter, callable_, proof.repo_dir):
        return _finding(callable_, "interpolates the key into a string")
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
    return any(_typed_sdk_read(call, callable_, proof.repo_dir, name, at) for at in keyed)


def _key_read(
    proof: _Proof, callable_: _Callable, read: Node, depth: int, stack: tuple[tuple[str, int], ...]
) -> str:
    """An entry's key read (``flag.key``): a use only when the key then reaches a read untouched,
    judged as :func:`key_refusal` judges a key handed over as a String."""
    found, place = _key_use(_string_proof(proof.repo_dir), callable_, read, depth, stack)
    if found is not None:
        return _REFUSE
    return _KEY if place == "result" else _DISCARDED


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
    proof = _Proof(repo_dir, accepting, _key_names(keys))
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
