"""Keep the type a C# conditional gave its arms.

``null``, ``default``, ``new(…)``, ``[…]``, a lambda and a method's name take
their type from where they stand. In ``c ? a : null`` that is the other arm, so folding the
conditional to such an arm can leave code that does not compile
(``var x = null;``), or that compiles and means something else: ``int? n =
<read> ? Count() : default`` was ``0`` and ``int? n = default`` is ``null``.

The pass runs on both sides of the engine:

* :meth:`Arms.mark`, last before the engine, puts a mark on each such arm of a
  conditional whose condition reads the flag, and works out the type T the
  conditional had (:func:`natural_type`). ``null`` and ``default`` become a raw
  string literal, which the engine treats as it treats ``null`` (a plain one is
  an assertion's message to it); the others keep their content and carry the
  mark as a type name. Each mark has a start and an end of its own, so taking it
  out reads nothing around it.
* :meth:`Arms.settle`, right after it, replaces every mark. An arm still in its
  conditional gets its own text back. A kept one gets T written on it
  (``default(T)``, ``new T(…)``, ``(T)[…]``), or stays as it was where it means
  the same at its place (:func:`place_of`), or the flag is refused:
  :func:`decide` is that choice, one table.

An arm with a type of its own needs the same where that is not the
conditional's: ``var x = <read> ? 2.5 : 1`` is a ``double``. Such an arm is
marked, and gets a cast, only when both types are read and differ and the place
can tell them apart (:func:`decide_typed`).

T is read only where the source writes it, and written only where its name means
the same type (:meth:`_Types.spelled`). ``default(T)`` rather than ``(T)null``
because it warns neither with nullable annotations on nor off.

:func:`refusals` is a net over the first half of the problem, independent of the
marks: a file that holds a typeless value in a place that gives it no type, where
the customer's had none, is refused. It cannot see a value whose place gives it
*another* type; only the marks cover that.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_receiver_types, mock_stubs, source_index, syntax

#: What every mark starts with, unless the checkout holds it already.
_PREFIX = "__FfTypeless"

_FUNCTIONS = ("method_declaration", "local_function_statement", "operator_declaration", "conversion_operator_declaration")
_LAMBDAS = ("lambda_expression", "anonymous_method_expression")
_TYPES = ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")
_MEMBERS = (*_FUNCTIONS, "constructor_declaration", "property_declaration", "indexer_declaration", "field_declaration",
            "destructor_declaration", "event_declaration", "global_statement")

#: What passes an expression's type, or the lack of one, on as it is.
_AROUND = ("parenthesized_expression", "checked_expression")
#: An arm that may be a method group: its declaration tells.
_NAMES = ("identifier", "member_access_expression", "generic_name")

_VALUE_KEYWORDS = frozenset({
    "bool", "byte", "sbyte", "char", "decimal", "double", "float", "int", "uint", "long", "ulong", "short", "ushort",
    "nint", "nuint",
})
_KEYWORDS = _VALUE_KEYWORDS | {"string", "object", "dynamic"}
#: The number types each one converts to by itself. `nint` and `nuint` are left out.
_WIDER = {
    "sbyte": {"short", "int", "long", "float", "double", "decimal"},
    "byte": {"short", "ushort", "int", "uint", "long", "ulong", "float", "double", "decimal"},
    "short": {"int", "long", "float", "double", "decimal"},
    "ushort": {"int", "uint", "long", "ulong", "float", "double", "decimal"},
    "char": {"ushort", "int", "uint", "long", "ulong", "float", "double", "decimal"},
    "int": {"long", "float", "double", "decimal"},
    "uint": {"long", "ulong", "float", "double", "decimal"},
    "long": {"float", "double", "decimal"},
    "ulong": {"float", "double", "decimal"},
    "float": {"double"},
    "double": set(),
    "decimal": set(),
}
#: Platform types by simple name: namespace, and whether it is a value type.
_PLATFORM = {
    **dict.fromkeys(("Guid", "DateTime", "DateTimeOffset", "DateOnly", "TimeOnly", "TimeSpan"), ("System", True)),
    **dict.fromkeys(("Uri", "Version", "Exception", "Func", "Action", "Predicate", "Lazy"), ("System", False)),
    **dict.fromkeys(
        ("List", "HashSet", "Dictionary", "IEnumerable", "ICollection", "IList", "IReadOnlyCollection", "IReadOnlyList",
         "ISet", "IDictionary", "IReadOnlyDictionary", "Queue", "Stack", "SortedSet", "SortedDictionary", "LinkedList"),
        ("System.Collections.Generic", False),
    ),
    **dict.fromkeys(("Task",), ("System.Threading.Tasks", False)),
    **dict.fromkeys(("CancellationToken",), ("System.Threading", True)),
    **dict.fromkeys(("CancellationTokenSource",), ("System.Threading", False)),
    **dict.fromkeys(("StringBuilder",), ("System.Text", False)),
    **dict.fromkeys(("Stream", "MemoryStream"), ("System.IO", False)),
    **dict.fromkeys(("HttpClient", "HttpRequestMessage", "HttpResponseMessage"), ("System.Net.Http", False)),
    **dict.fromkeys(("Stopwatch",), ("System.Diagnostics", False)),
    **dict.fromkeys(("JsonSerializerOptions",), ("System.Text.Json", False)),
    **dict.fromkeys(("Expression",), ("System.Linq.Expressions", False)),
    **dict.fromkeys(
        ("Half", "Int128", "UInt128", "Index", "Range", "Memory", "ReadOnlyMemory", "ArraySegment"), ("System", True),
    ),
    **dict.fromkeys(("BigInteger", "Complex"), ("System.Numerics", True)),
    **dict.fromkeys(("JsonElement",), ("System.Text.Json", True)),
    **dict.fromkeys(("ImmutableArray",), ("System.Collections.Immutable", True)),
    **dict.fromkeys(("KeyValuePair",), ("System.Collections.Generic", True)),
    **dict.fromkeys(("Rune",), ("System.Text", True)),
    **dict.fromkeys(
        ("InvalidOperationException", "ArgumentException", "ArgumentNullException", "ArgumentOutOfRangeException",
         "NotSupportedException", "NotImplementedException", "FormatException", "TimeoutException",
         "UnauthorizedAccessException", "OperationCanceledException"),
        ("System", False),
    ),
    **dict.fromkeys(("KeyNotFoundException",), ("System.Collections.Generic", False)),
    **dict.fromkeys(("IOException", "FileNotFoundException"), ("System.IO", False)),
    **dict.fromkeys(("HttpRequestException",), ("System.Net.Http", False)),
}
#: Platform types a collection expression can build.
_COLLECTIONS = frozenset({
    "List", "HashSet", "IEnumerable", "ICollection", "IList", "IReadOnlyCollection", "IReadOnlyList", "SortedSet",
})
_DELEGATES = frozenset({"Func", "Action", "Predicate"})
#: Platform classes `new(…)` can only mean themselves for.
_CONCRETE = frozenset({
    "StringBuilder", "HttpClient", "MemoryStream", "HttpRequestMessage", "HttpResponseMessage", "Stopwatch",
    "CancellationTokenSource", "JsonSerializerOptions", "List", "HashSet", "Dictionary", "Queue", "Stack", "SortedSet",
    "SortedDictionary", "LinkedList",
    # Classes others derive from, accepted: the other branch may have been one.
    "Exception", "InvalidOperationException", "ArgumentException", "ArgumentNullException", "ArgumentOutOfRangeException",
    "NotSupportedException", "NotImplementedException", "FormatException", "TimeoutException", "KeyNotFoundException",
    "UnauthorizedAccessException", "OperationCanceledException", "IOException", "FileNotFoundException", "HttpRequestException",
})
#: The one platform struct whose `default` differs from what a `default` of a
#: type converting to it becomes: a DateTime's takes the machine's time zone.
_SHIFTING = "DateTimeOffset"
#: Package types known to convert from other types by a conversion of their own.
_CONVERTING = frozenset({
    "StringValues", "JToken", "JValue", "JObject", "JArray", "JContainer", "JProperty", "BsonValue", "RedisValue",
    "RedisKey", "Option", "Maybe", "Result", "Either", "OneOf",
})


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _flat(text: str) -> str:
    return "".join(text.split())


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _within(node: Node, kinds: tuple[str, ...]) -> Node | None:
    current = node.parent
    while current is not None and current.type not in kinds:
        current = current.parent
    return current


def _bare(node: Node) -> Node:
    """``node`` without the parentheses, ``checked`` and ``!`` around it."""
    while node.type in (*_AROUND, "postfix_unary_expression") and node.named_children:
        if node.type == "postfix_unary_expression" and not _text(node).rstrip().endswith("!"):
            break
        node = node.named_children[0]
    return node


def _wrapped(node: Node) -> Node:
    """The outermost parentheses, ``checked`` and ``!`` around ``node``."""
    while node.parent is not None and (
        node.parent.type in _AROUND
        or (node.parent.type == "postfix_unary_expression" and _text(node.parent).rstrip().endswith("!"))
    ):
        node = node.parent
    return node


def _arms(conditional: Node) -> tuple[Node, Node] | None:
    a, b = conditional.child_by_field_name("consequence"), conditional.child_by_field_name("alternative")
    return (a, b) if a is not None and b is not None else None


def _branches(node: Node) -> list[Node]:
    """The values the conditional or ``switch`` expression ``node`` picks from;
    a ``throw`` is none. Empty for any other expression."""
    if node.type == "conditional_expression":
        found = list(_arms(node) or ())
    elif node.type == "switch_expression":
        found = [a.named_children[-1] for a in node.named_children if a.type == "switch_expression_arm"]
    else:
        return []
    return [n for n in found if _bare(n).type != "throw_expression"]


def _picked_by(node: Node) -> Node | None:
    """The conditional or ``switch`` expression ``node`` is a value of."""
    outer = node.parent
    if outer is not None and outer.type == "switch_expression_arm":
        outer = outer.parent
    return outer if outer is not None and node in _branches(outer) else None


def typeless_kind(node: Node) -> str | None:
    """How the expression ``node`` lacks a type of its own, or ``None``."""
    node = _bare(node)
    if node.type == "null_literal":
        return "null"
    if node.type == "default_expression":
        return None if node.child_by_field_name("type") is not None else "default"
    if node.type == "implicit_object_creation_expression":
        return "new"
    if node.type == "collection_expression":
        return "collection"
    if node.type in _LAMBDAS:
        return "lambda"
    if node.type == "tuple_expression":
        return "tuple" if any(
            typeless_kind(a.named_children[-1]) for a in node.named_children if a.type == "argument" and a.named_children
        ) else None
    branches = _branches(node)
    return "conditional" if branches and all(typeless_kind(a) for a in branches) else None


def _leaves(arm: Node) -> list[Node]:
    """The values ``arm`` ends in: itself, or those of a conditional or a
    ``switch`` expression."""
    arm = _bare(arm)
    branches = _branches(arm)
    return [leaf for a in branches for leaf in _leaves(a)] if branches else [arm]


# ---------------------------------------------------------------------------
# Types


@dataclass(frozen=True)
class Written:
    """A type as some file spells it."""

    text: str
    path: str
    at: Node


#: :func:`natural_type`: the conditional takes its type from its place.
NONE = "none"


@dataclass
class _Declared:
    kind: str  # class, struct, interface, record, enum, delegate
    namespace: str
    outer: tuple[str, ...]
    node: Node
    path: str

    @property
    def value(self) -> bool:
        return self.kind in ("struct", "enum")

    @property
    def full(self) -> str:
        return ".".join(part for part in (self.namespace, *self.outer, _text(self.node.child_by_field_name("name")).lstrip("@")) if part)

    @property
    def levels(self) -> tuple[int, ...]:
        """How many type parameters each type around it has: `A.C` and `A<T>.C`
        are two types."""
        return tuple(len(_type_parameters(owner)) for owner in _owners(self.node))


_DECLARATIONS = {
    "class_declaration": "class", "struct_declaration": "struct", "interface_declaration": "interface",
    "record_declaration": "record", "enum_declaration": "enum", "delegate_declaration": "delegate",
}
_HEAD = re.compile(r"\b(?:record\s+(?:struct|class)|class|struct|interface|record|enum)\s+@?(\w+)|\bdelegate\s+[^;(){}=]*?\b(\w+)\s*(?:<[^<>()]*>)?\s*\(")


def _base_names(node: Node) -> set[str]:
    """The names of the base types the type declaration ``node`` lists,
    without their namespaces and type arguments."""
    found = set()
    for base in next((c.named_children for c in node.children if c.type == "base_list"), ()):
        if base.type == "primary_constructor_base_type":  # `record Leaf(int A) : Root(A)`
            base = base.named_children[0]
        while base.type in ("qualified_name", "alias_qualified_name"):
            base = base.child_by_field_name("name")
        if base.type in ("identifier", "generic_name"):
            found.add(_text(base if base.type == "identifier" else base.named_children[0]).lstrip("@"))
    return found


class _Types:
    """The checkout's types and methods, off the customer's text."""

    def __init__(self, repo_dir: str, originals: dict[str, str]) -> None:
        self.repo_dir = repo_dir
        self.originals = originals
        self._texts: dict[str, str] = {}
        self._roots: dict[str, Node | None] = {}
        self._heads: dict[str, set[str]] | None = None
        #: Per project: the namespaces and the aliases its `global using` lines name.
        self._globals: dict[str, tuple[set[str], set[str]]] = {}
        self._aliases: set[str] = set()
        #: The aliases any file declares with `dynamic` in what they stand for.
        self.dynamic_aliases: set[str] = set()
        self._projects: dict[str, str] = {}
        self._declared: dict[str, list[_Declared] | None] = {}
        self._implicit: dict[str, bool] = {}
        self._methods: dict[str, list[tuple[Node, str]] | None] = {}
        self._derived: dict[str, bool] = {}
        #: What :func:`_type_of` found per expression, and how deep it was then.
        self.read: dict[tuple, tuple[Written | None, int]] = {}
        #: What :func:`_is_dynamic` answered per expression, and how deep it was then.
        self.dynamic: dict[tuple, tuple[bool | None, int]] = {}
        #: The marks a cast may name, with what they stand for.
        self.marks: dict[str, _Arm] = {}
        #: While a typed arm is judged: no member of a type with an unseen base.
        self.strict = False
        #: Whether a variable that may hold a null has its type too.
        self.loose = False
        #: While an expression is read: whether every argument in it has to be
        #: proven not to be ``dynamic``. ``None``: nothing is being read.
        self.proven: bool | None = None

    def text(self, path: str) -> str:
        path = os.path.abspath(path)
        if path not in self._texts:
            text = self.originals.get(path)
            if text is None:
                try:
                    text = Path(path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
            self._texts[path] = text.removeprefix("\ufeff")  # a mark before the first `using`
        return self._texts[path]

    def root(self, path: str) -> Node | None:
        path = os.path.abspath(path)
        if path not in self._roots:
            root = syntax._parse(self.text(path), "csharp")
            self._roots[path] = None if root.has_error else root
        return self._roots[path]

    def _index(self) -> dict[str, set[str]]:
        if self._heads is None:
            self._heads = {}
            for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
                path = os.path.abspath(str(source.path))
                text = self.originals.get(path)
                if text is None:
                    try:
                        text = Path(path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                text = text.removeprefix("\ufeff")
                for match in _HEAD.finditer(text):
                    self._heads.setdefault(match.group(1) or match.group(2), set()).add(path)
                if "dynamic" in text:
                    self.dynamic_aliases.update(re.findall(r"\busing\s+(?:unsafe\s+)?@?(\w+)\s*=[^;]*\bdynamic\b", text))
                if "global" in text:
                    known = self._globals.setdefault(self.project(path), (set(), set()))
                    for names, more in zip(known, self._usings(text, global_only=True)):
                        names.update(more)
            for source in source_index.files(self.repo_dir, (".csproj", ".props", ".targets"), with_ignored=True):
                self._aliases.update(re.findall(r"""\bAlias\s*(?:=\s*["']|>)\s*(\w+)""", self.text(str(source.path))))
        return self._heads

    @staticmethod
    def _usings(text: str, global_only: bool = False) -> tuple[set[str], set[str]]:
        """The namespaces a file imports and the aliases it declares."""
        spaces, aliases = set(), set()
        for match in re.finditer(r"^[ \t]*(global\s+)?using\s+(static\s+)?(?:@?(\w+)\s*=\s*)?(?:global::)?([\w.]+)[^;\n]*;", text, re.M):
            if global_only and not match.group(1):
                continue
            if match.group(3):
                aliases.add(match.group(3))
            elif not match.group(2):
                spaces.add(match.group(4))
        return spaces, aliases

    def declared(self, name: str) -> list[_Declared] | None:
        """Every declaration of a type ``name``; ``None`` when a file that may
        hold one does not parse."""
        if name not in self._declared:
            found: list[_Declared] | None = []
            for path in sorted(self._index().get(name, ())):
                root = self.root(path)
                if root is None:
                    found = None
                    break
                for node in _walk(root):
                    kind = _DECLARATIONS.get(node.type)
                    if kind is None or _text(node.child_by_field_name("name")).lstrip("@") != name:
                        continue
                    if kind == "record" and any(c.type == "struct" for c in node.children):
                        kind = "struct"
                    found.append(_Declared(kind, _namespace(node), _outer(node), node, path))
            self._declared[name] = found
        return self._declared[name]

    def visible(self, name: str, path: str, at: Node) -> list[_Declared]:
        """The checkout types ``name`` can mean at ``at`` in ``path``, looked
        up as C# does: the types around it, its namespaces from the inside out,
        then what the file and its project import. Several where that does not
        settle it, none where the name may mean something else."""
        flat = name.removeprefix("global::")
        simple = flat.rpartition(".")[2].lstrip("@")
        found = self.declared(simple) or []
        if name.startswith("global::"):
            return [d for d in found if d.full == flat]
        spaces, aliases, inside = self.imports(path)
        if flat.split(".")[0].lstrip("@") in aliases:
            return []
        if "." in flat:
            named = flat.count(".")
            return [d for d in found if f".{d.full}".endswith(f".{flat}") and not any(d.levels[-named:])]
        around, namespace = _outer(at), _namespace(at)
        levels = tuple(len(_type_parameters(owner)) for owner in _owners(at))
        if any(d.outer and d.outer[-1] in self._bases(at) for d in found):
            return []  # a base of a type around it may hand one down
        for depth in range(len(around), 0, -1):
            nested = [d for d in found if d.outer == around[:depth] and d.levels == levels[:depth] and d.namespace == namespace]
            if nested:
                return nested
        found = [d for d in found if not d.outer]
        parts = namespace.split(".") if namespace else []
        levels = [{".".join(parts[:n])} for n in range(len(parts), 0, -1)] + [{""}, spaces]
        if inside:  # a `using` inside a namespace comes before its parents
            levels = [*levels[:1], set().union(*levels[1:])]
        return next((hits for level in levels if (hits := [d for d in found if d.namespace in level])), [])

    def _bases(self, at: Node) -> set[str]:
        """The names of the base types, transitively, of the types around ``at``."""
        seen: set[str] = set()
        waiting = list(_owners(at))
        while waiting:
            for name in _base_names(waiting.pop()) - seen:
                seen.add(name)
                waiting += [d.node for d in self.declared(name) or ()]
        return seen

    def whole(self, node: Node) -> list[_Declared] | None:
        """The parts of the type declared at ``node``."""
        name = _text(node.child_by_field_name("name")).lstrip("@")
        this, size = _Declared("", _namespace(node), _outer(node), node, ""), len(_type_parameters(node))
        return _one(d for d in self.declared(name) or ()
                    if d.full == this.full and d.levels == this.levels and len(_type_parameters(d.node)) == size)

    def meant(self, name: str, path: str, at: Node) -> list[_Declared] | None:
        """The parts of the one checkout type ``name`` can mean there."""
        return _one(self.visible(name, path, at))

    def imports(self, path: str) -> tuple[set[str], set[str], bool]:
        """What the file of ``path`` and its project import: the namespaces,
        the aliases, and whether the file does so inside a namespace."""
        self._index()
        text = self.text(path)
        spaces, aliases = self._usings(text)
        more, named = self._globals.get(self.project(path), (set(), set()))
        root = self.root(path)
        inside = root is None or any(
            n.parent is not None and n.parent.type != "compilation_unit" for n in _walk_heads(root) if n.type == "using_directive"
        )
        return spaces | more, aliases | named | self._aliases, inside

    def scope(self, path: str, at: Node) -> set[str]:
        """Every namespace whose types a plain name can reach at ``at``."""
        parts = _namespace(at).split(".")
        return self.imports(path)[0] | {".".join(parts[:n]) for n in range(len(parts) + 1)}

    def project(self, path: str) -> str:
        """The folder of the project ``path`` belongs to, whose ``global
        using`` lines alone reach it."""
        folder = os.path.dirname(os.path.abspath(path))
        if folder not in self._projects:
            root = os.path.abspath(source_index.checkout_root(self.repo_dir))
            current = folder
            while current != root and os.path.dirname(current) != current and not any(Path(current).glob("*.csproj")):
                current = os.path.dirname(current)
            self._projects[folder] = current
        return self._projects[folder]

    def implicit_usings(self, path: str) -> bool:
        """Whether the project of ``path`` turns the SDK's own usings on."""
        folder = os.path.dirname(os.path.abspath(path))
        if folder not in self._implicit:
            root = source_index.checkout_root(self.repo_dir)
            on = False
            for current in (Path(folder), *Path(folder).parents):
                for file in (*sorted(current.glob("*.csproj")), current / "Directory.Build.props"):
                    try:
                        on = on or re.search(r"<ImplicitUsings>\s*(?:enable|true)", file.read_text(errors="replace"), re.I) is not None
                    except OSError:
                        continue
                if str(current) == str(root):
                    break
            self._implicit[folder] = on
        return self._implicit[folder]

    # -- what a type is

    def kind(self, written: Written) -> str:
        """``ref``, ``value``, ``nullable`` (a value type's ``?``) or ``unknown``."""
        text = _flat(written.text).replace("global::", "")
        if text.endswith("?"):
            inner = self.kind(Written(text[:-1], written.path, written.at))
            return {"ref": "ref", "value": "nullable"}.get(inner, "unknown")
        if text.endswith("]"):
            return "ref"
        if text in _KEYWORDS:
            return "value" if text in _VALUE_KEYWORDS else "ref"
        if text.startswith("("):
            return "value"
        name = text.split("<", 1)[0].rpartition(".")[2].lstrip("@")
        if _type_parameter(name, written.at):
            return _constrained(name, written.at, self) or "unknown"
        parts = self.declared(name)
        if parts is None:
            return "unknown"
        if parts:
            kinds = {d.value for d in self.visible(text.split("<", 1)[0], written.path, written.at)}
            return "unknown" if len(kinds) != 1 else "value" if True in kinds else "ref"
        if name == "Nullable":
            return "nullable"
        if name not in _PLATFORM:
            return "ref" if re.match(r"I[A-Z][a-z]", name) else "unknown"  # an interface, by its name
        return "value" if _PLATFORM[name][1] else "ref"

    def certain(self, written: Written) -> bool:
        """Whether each name in the type means one declaration of the checkout,
        a type parameter, or nothing the checkout declares."""
        for name in re.findall(r"(?:global::)?@?[A-Za-z_][\w.]*", _flat(written.text)):
            simple = name.rpartition(".")[2].lstrip("@")
            if name in _KEYWORDS or _type_parameter(simple, written.at) or self.declared(simple) == []:
                continue
            if self.meant(name, written.path, written.at) is None:
                return False
        return True

    def simple(self, written: Written) -> str:
        """The type's own name: no namespace, arguments or annotation. Empty
        for an array or a tuple."""
        text = _flat(written.text).rstrip("?")
        return "" if text.startswith("(") or text.endswith("]") else text.split("<", 1)[0].rpartition(".")[2].lstrip("@")

    def converts(self, written: Written) -> bool | None:
        """Whether the type, or a base of it, declares a conversion; ``None``
        when it is neither a keyword nor the checkout's, or a type parameter."""
        name = self.simple(written)
        if name in _KEYWORDS:
            return False
        parts = self.declared(name) if name and not _type_parameter(name, written.at) else None
        if not parts:
            return None
        waiting, seen = list(parts), {name}
        while waiting:
            node = waiting.pop().node
            if any(n.type == "conversion_operator_declaration" for n in _walk(node)):
                return True
            for base in _base_names(node) - seen:
                seen.add(base)
                waiting += self.declared(base) or ()
        return False

    def derives(self, own: Written, wanted: Written) -> bool:
        """Whether the checkout's type ``own`` has ``wanted`` as a base,
        through base lists that were all read."""
        texts = [_flat(w.text).rstrip("?") for w in (own, wanted)]
        if not all(re.fullmatch(r"(?:global::)?[\w.]+", t) for t in texts) or any(_type_parameter(t, w.at) for t, w in zip(texts, (own, wanted))):
            return False
        waiting, target = [self.meant(texts[0], own.path, own.at) or []], self.meant(texts[1], wanted.path, wanted.at)
        seen: set[str] = set()
        while waiting and target:
            parts = waiting.pop()
            if not parts or parts[0].full in seen:
                continue
            seen.add(parts[0].full)
            bases = [self.meant(name, part.path, part.node) for part in parts for name in _base_names(part.node)]
            if any(b and b[0].full == target[0].full for b in bases):
                return True
            waiting += [b for b in bases if b]
        return False

    def derived(self, name: str) -> bool:
        """Whether a type of the checkout may derive from one called ``name``."""
        if name not in self._derived:
            head = re.compile(rf"\b(?:class|record|struct|interface)\s[^{{;:]*:((?:(?!\bwhere\b)[^{{;])*)")
            self._derived[name] = any(
                re.search(rf"\b{re.escape(name)}\b", match.group(1))
                for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True)
                if name in (text := self.text(str(source.path)))
                for match in head.finditer(text)
            )
        return self._derived[name]

    def concrete(self, written: Written) -> bool:
        """Whether a value of the type is surely of the type itself."""
        name = self.simple(written)
        parts = self.meant(_flat(written.text).rstrip("?").split("<", 1)[0], written.path, written.at) if self.declared(name) else None
        if parts is None:
            return self.declared(name) == [] and name in _CONCRETE and not self.derived(name)
        if self.converts(written) is not False:
            return False
        return parts[0].value or parts[0].kind in ("class", "record") and not self.derived(name) and not any(
            _text(m) == "abstract" for d in parts for m in d.node.children)

    def builds_collection(self, written: Written) -> bool:
        text = _flat(written.text).rstrip("?")
        if text.endswith("[]"):
            return True
        name = text.split("<", 1)[0].rpartition(".")[2]
        return "<" in text and name in _COLLECTIONS and self.declared(name) == []

    def is_delegate(self, written: Written) -> bool:
        name = _flat(written.text).rstrip("?").split("<", 1)[0].rpartition(".")[2]
        parts = self.declared(name)
        return parts == [] and name in _DELEGATES and "[" not in written.text.rpartition(">")[2] or bool(parts) and all(d.kind == "delegate" for d in parts)

    # -- spelling it elsewhere

    def spelled(self, written: Written, path: str, at: Node) -> str | None:
        """How ``written`` is spelled at ``at`` in ``path``, or ``None`` when
        no name there is proven to mean the same type."""
        text = re.sub(r"\s+", " ", written.text).strip()
        if text.endswith("?") and self.kind(written) != "nullable":
            if self.kind(written) != "ref" and not _type_parameter(text[:-1].rstrip(), written.at):
                return None
            text = text[:-1].rstrip()
        if "?" in text.rstrip("?") and _flat(text) not in _flat(self.text(path)):
            return None
        if re.search(r"\b(?:var|delegate)\b|\*", text) or _commented(text):
            return None
        out, last = [], 0
        for match in re.finditer(r"(?:global::)?@?[A-Za-z_]\w*(?:\s*\.\s*@?[A-Za-z_]\w*)*", text):
            before = text[:match.start()].rstrip()
            if before and before[-1] not in "(,<[":
                continue  # a tuple element's name
            name = self._name(_flat(match.group()), written, path, at)
            if name is None:
                return None
            out.append(text[last:match.start()] + name)
            last = match.end()
        return "".join(out) + text[last:]

    def _name(self, name: str, written: Written, path: str, at: Node) -> str | None:
        if name in _KEYWORDS:
            return name
        if name.startswith("global::"):
            return name
        simple = name.rpartition(".")[2].lstrip("@")
        if "." not in name and _type_parameter(simple, written.at):
            return name if written.path == path and _binder(simple, written.at) == _binder(simple, at) else None
        parts = self.declared(simple)
        if parts is None:
            return None
        hidden = _hidden(simple, at)
        if parts:
            if written.path == path and _outer(written.at) == _outer(at) and _namespace(written.at) == _namespace(at):
                return None if _type_parameter(simple, at) else name  # read in the same scope
            one = self.meant(name, written.path, written.at)
            if one is None:
                return None
            there = None if hidden else self.meant(simple, path, at)
            if there is not None and _identity(there) == _identity(one):
                return simple
            if any(_has_type_parameters(owner) for owner in _owners(one[0].node)):
                return None
            return f"global::{one[0].full}"
        if written.path == path and not hidden:
            return name
        if any(name.split(".")[0] in self.imports(file)[1] for file in (written.path, path)):
            return None
        if simple in _PLATFORM:
            namespace = _PLATFORM[simple][0]
            if not hidden and (namespace in self.scope(path, at) or self.implicit_usings(path)):
                return simple
            return f"global::{namespace}.{simple}"
        if hidden or "." in name:
            return None
        # A package's type: the site must import all that may supply it.
        needed = {n for n in self.scope(written.path, written.at) if n and not self._ours(n)}
        return name if needed <= self.scope(path, at) else None

    def _ours(self, namespace: str) -> bool:
        return namespace.split(".")[0] == "System"

    # -- members and methods

    def open(self, parts: list[_Declared] | None) -> bool:
        """Whether a base of the type with these ``parts`` is none of the
        checkout's, so that a member of it may be the one meant. Of a class,
        an interface (by its name) hands none down."""
        seen, waiting = set(), list(parts or ())
        while waiting:
            part = waiting.pop()
            for name in _base_names(part.node) - seen:
                declared = self.declared(name)
                if not declared and (declared is None or part.kind == "interface" or not re.match(r"I[A-Z][a-z]", name)):
                    return True
                seen.add(name)
                waiting += declared
        return False

    def members(self, parts: list[_Declared] | None, member: str) -> list[tuple[Node, str]]:
        """The declarations of ``member`` in the type with these ``parts``."""
        found = []
        for part in parts or ():
            body = part.node.child_by_field_name("body")
            for node in body.named_children if body is not None else ():
                if node.type in ("field_declaration", "event_field_declaration"):
                    declaration = next((c for c in node.named_children if c.type == "variable_declaration"), None)
                    for declarator in declaration.named_children if declaration is not None else ():
                        if declarator.type == "variable_declarator" and _text(declarator.child_by_field_name("name")) == member:
                            found.append((node, part.path))
                elif _text(node.child_by_field_name("name")) == member:
                    found.append((node, part.path))
            parameters = next((c for c in part.node.named_children if c.type == "parameter_list"), None)
            for parameter in parameters.named_children if parameters is not None else ():
                if parameter.type == "parameter" and _text(parameter.child_by_field_name("name")) == member:
                    found.append((parameter, part.path))
        return found

    def inherited(self, parts: list[_Declared], member: str) -> list[tuple[Node, str]]:
        """The declarations of ``member`` in every checkout type a base of the
        type with these ``parts`` may be."""
        found, seen, waiting = [], set(), list(parts)
        while waiting:
            for name in _base_names(waiting.pop().node) - seen:
                seen.add(name)
                declared = self.declared(name) or []
                waiting += declared
                found += self.members(declared, member)
        return found

    def methods(self, name: str) -> list[tuple[Node, str]] | None:
        """Every method or local function the checkout declares by ``name``,
        with its file; ``None`` when a file that may hold one does not parse."""
        if name not in self._methods:
            self._methods[name] = self._find_methods(name)
        return self._methods[name]

    def _find_methods(self, name: str) -> list[tuple[Node, str]] | None:
        found = []
        head = re.compile(rf"(?<![\w.])@?{re.escape(name)}\s*(?:<[^<>()]*>)?\s*\(")
        for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
            path = os.path.abspath(str(source.path))
            text = self.text(path)
            if name not in text or not head.search(text):
                continue
            root = self.root(path)
            if root is None:
                return None
            found += [(n, path) for n in _walk(root) if n.type in ("method_declaration", "local_function_statement")
                      and _text(n.child_by_field_name("name")).lstrip("@") == name]
        return found


def _namespace(node: Node) -> str:
    names: list[str] = []
    current: Node | None = node
    root = node
    while current is not None:
        if current.type == "namespace_declaration":
            names.insert(0, _flat(_text(current.child_by_field_name("name"))))
        root, current = current, current.parent
    for child in root.children:
        if child.type == "file_scoped_namespace_declaration":
            names.insert(0, _flat(_text(child.child_by_field_name("name"))))
    return ".".join(names)


def _owners(node: Node) -> list[Node]:
    found = []
    current = node.parent
    while current is not None:
        if current.type in _TYPES:
            found.insert(0, current)
        current = current.parent
    return found


def _one(declared: Iterable[_Declared]) -> list[_Declared] | None:
    """``declared`` when it is one type: a single declaration, or its parts."""
    parts = list(declared)
    if len({(d.full, d.levels, d.kind) for d in parts}) != 1:
        return None
    if len(parts) > 1 and not all(any(_text(m) == "partial" for m in d.node.children) for d in parts):
        return None
    return parts


def _identity(parts: list[_Declared]) -> tuple[str, tuple[int, ...]]:
    return parts[0].full, parts[0].levels


def _walk_heads(root: Node) -> Iterator[Node]:
    """The file's nodes down to its type declarations, not into them."""
    for child in root.children:
        yield child
        if child.type in ("namespace_declaration", "declaration_list", "file_scoped_namespace_declaration"):
            yield from _walk_heads(child)


def _outer(node: Node) -> tuple[str, ...]:
    return tuple(_text(owner.child_by_field_name("name")) for owner in _owners(node))


def _has_type_parameters(node: Node) -> bool:
    return any(c.type == "type_parameter_list" for c in node.children)


def _type_parameter(name: str, at: Node | None) -> bool:
    return cs_receiver_types._type_parameter(name, at)


def _binder(name: str, at: Node) -> tuple | None:
    """What declares the type parameter ``name`` in scope at ``at``: the types
    around it, its own name, its type parameters and its parameters."""
    current: Node | None = at
    while current is not None:
        listed = next((c for c in current.children if c.type == "type_parameter_list"), None)
        if listed is not None and any(_text(p.child_by_field_name("name") or p).strip() == name for p in listed.named_children):
            return (_namespace(current), _outer(current), _text(current.child_by_field_name("name")), _flat(_text(listed)),
                    _flat(_text(current.child_by_field_name("parameters"))))
        current = current.parent
    return None


def _constrained(name: str, at: Node, types: _Types) -> str | None:
    """The kind of the type parameter ``name``, off its ``where`` clause in any
    part of the type; ``None`` when a part cannot be read."""
    current: Node | None = at
    while current is not None:
        listed = next((c for c in current.children if c.type == "type_parameter_list"), None)
        if listed is not None and any(_text(p.child_by_field_name("name") or p).strip() == name for p in listed.named_children):
            break
        current = current.parent
    if current is None:
        return "unknown"
    nodes = [current]
    if current.type in _TYPES:
        # `Bag` and `Bag<T>` are two types.
        this, size = _Declared("", _namespace(current), _outer(current), current, ""), len(listed.named_children)
        every = types.declared(_text(current.child_by_field_name("name")).lstrip("@"))
        parts = [d.node for d in every or () if d.full == this.full and d.levels == this.levels and any(
            c.type == "type_parameter_list" and len(c.named_children) == size for c in d.node.children)]
        if not parts or len(parts) > 1 and not all(any(_text(m) == "partial" for m in n.children) for n in parts):
            return None
        nodes = parts
    for child in (c for node in nodes for c in node.children if c.type == "type_parameter_constraints_clause"):
        head, _, rest = _text(child).partition(":")
        if head.split()[-1:] == [name]:
            return {"class": "ref", "class?": "ref", "struct": "value", "unmanaged": "value"}.get(rest.split(",")[0].strip(), "unknown")
    return "unknown"


def _hidden(name: str, at: Node) -> bool:
    """Whether a member, type parameter or nested type of a type around ``at``
    is called ``name``."""
    if _type_parameter(name, at):
        return True
    for owner in _owners(at):
        body = owner.child_by_field_name("body")
        for node in body.named_children if body is not None else ():
            names = [node.child_by_field_name("name")]
            if node.type in ("field_declaration", "event_field_declaration"):
                names = [d.child_by_field_name("name") for c in node.named_children for d in c.named_children
                         if d.type == "variable_declarator"]
            if any(_text(n) == name for n in names if n is not None):
                return True
    return False


# ---------------------------------------------------------------------------
# What type an expression has


def _type_of(node: Node, path: str, types: _Types, depth: int = 0) -> Written | None:
    """The type of the expression ``node``, where the source writes it or C#
    derives it from one that is written."""
    if depth > 12:
        return None
    if types.proven is None:
        return _in_turn(types, lambda: _type_of(node, path, types, depth))
    node = _bare(node)
    key = (node, path, types.strict, types.loose, types.proven)
    found, reached = types.read.get(key, (None, 99))
    if found is None and depth < reached:  # deeper down, the limit may have cut it off
        found = _read_type(node, path, types, depth)
        types.read[key] = found, depth
    return found


def _in_turn(types: _Types, read: Callable[[], Written | None]) -> Written | None:
    """What ``read`` finds with every argument proven, else without."""
    return _where(types, True, read) or _where(types, False, read)


def _where(types: _Types, proven: bool, read: Callable[[], Written | None]) -> Written | None:
    before, types.proven = types.proven, proven
    try:
        return read()
    finally:
        types.proven = before


def _read_type(node: Node, path: str, types: _Types, depth: int) -> Written | None:
    """The type of ``node``. What a rule derives from another type (an element, a
    sum) needs every argument on the way proven not to be ``dynamic``. A call of a
    method the checkout declares has the type that returns without the proof too,
    nothing is derived from it then, and only an argument proven to be ``dynamic``
    makes it unread (see :func:`_is_dynamic`). Known to be wrong: ``Num(x)`` beside a ``2.5``, where a method of
    another file makes the ``out var x`` ``dynamic``, is written ``(double)Num(x)``."""
    from flag_cleanup import cs_value_types  # it imports this module

    if node.type in ("invocation_expression", "element_access_expression") and _may_be_dynamic(node, path, types, depth) \
            and not _calls_local(node):
        return None
    found = _by_value(_written_type(node, path, types, depth))
    if found is None and types.proven:
        found = _by_value(cs_value_types.type_of(node, path, types, depth))
    if found is None:
        return None
    if not _in_reach(found, node):
        return None
    return _lifted(found, types) if _after_a_question(node) and not _goes_on(node) else found


def _by_value(found: Written | None) -> Written | None:
    """``found`` without its ``ref``, which no value has."""
    by_reference = found and re.match(r"(?:scoped\s+)?ref\s+(?:readonly\s+)?", found.text)
    if by_reference:
        found = Written(found.text[by_reference.end():], found.path, found.at)
    return found if found is None or found.text != "var" else None


def _after_a_question(node: Node) -> bool:
    """Whether ``node`` goes on after a ``?.``, as ``.B`` and ``.C`` in
    ``a?.B.C`` do: all of it is null where ``a`` is."""
    inner: Node | None = node
    while inner is not None and inner.type != "conditional_access_expression":
        if inner.type == "postfix_unary_expression" and _text(inner).rstrip().endswith("!"):
            inner = inner.named_children[0]
        elif inner.type in ("member_access_expression", "invocation_expression", "element_access_expression"):
            inner = inner.child_by_field_name("function") or inner.child_by_field_name("expression")
        else:
            return False
    return inner is not None


def _goes_on(node: Node) -> bool:
    """Whether ``node`` is the ``a?.B`` of ``a?.B.C``, whose ``.C`` is only
    reached where ``a`` isn't null: ``B`` has its own type there."""
    while node.parent is not None and node.parent.type == "postfix_unary_expression" and _text(node.parent).rstrip().endswith("!"):
        node = node.parent
    around = node.parent
    return around is not None and (
        around.type in ("member_access_expression", "element_access_expression") and around.child_by_field_name("expression") == node
        or around.type == "conditional_access_expression" and around.child_by_field_name("condition") == node)


def _in_reach(found: Written, node: Node) -> bool:
    """Whether every type parameter in ``found`` is one ``node`` stands in
    itself, and no other type's or method's."""
    if found.at == node:
        return True
    return all(_binder(name, found.at) == _binder(name, node) for name in set(re.findall(r"\w+", found.text)) - _KEYWORDS
               if _type_parameter(name, found.at))


def _written_type(node: Node, path: str, types: _Types, depth: int) -> Written | None:
    """The type of the expression ``node``, where the source writes it."""
    kind = node.type

    def written(text: str, at: Node = node, where: str = path) -> Written:
        return Written(text, where, at)

    if kind in ("object_creation_expression", "cast_expression", "default_expression"):
        named = node.child_by_field_name("type")
        return written(_text(named)) if named is not None else None
    if kind == "as_expression":
        named = node.child_by_field_name("right")
        return written(_text(named)) if named is not None else None
    if kind == "array_creation_expression":
        named = node.child_by_field_name("type")
        return written(re.sub(r"\[[^\],]*\]", "[]", _text(named), count=1)) if named is not None and "," not in _text(named) else None
    if kind == "implicit_array_creation_expression" and "," not in _text(node).split("]")[0]:
        listed = next((c for c in node.named_children if c.type == "initializer_expression"), None)
        element = _common_type([v for v in listed.named_children if v.type != "comment"], path, types, depth) if listed else None
        return Written(element.text + "[]", element.path, element.at) if element is not None else None
    if kind in ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"):
        return None if _text(node).endswith("u8") else written("string")
    if kind == "boolean_literal":
        return written("bool")
    if kind == "character_literal":
        return written("char")
    if kind == "integer_literal":
        digits = _text(node).replace("_", "").lower()
        if suffixed := re.fullmatch(r"(\d+)(u|ul|lu)", digits):
            return written("uint" if suffixed[2] == "u" and int(suffixed[1]) < 2**32 else "ulong")
        if digits.endswith("l") and digits[:-1].isdigit() and int(digits[:-1]) < 2**63:
            return written("long")
        return written("int") if digits.isdigit() and int(digits) < 2**31 else None
    if kind == "real_literal":
        return written({"m": "decimal", "f": "float"}.get(_text(node)[-1].lower(), "double"))
    if kind == "prefix_unary_expression" and _text(node).startswith("-"):
        found = _type_of(node.named_children[0], path, types, depth + 1)
        return found if found is not None and _flat(found.text) in ("int", "long", "float", "double", "decimal") else None
    if kind == "await_expression":
        awaited = _bare(node.named_children[0])
        called = awaited.child_by_field_name("function") if awaited.type == "invocation_expression" else None
        if called is not None and called.type == "member_access_expression" and _text(called.child_by_field_name("name")) == "ConfigureAwait":
            awaited = called.child_by_field_name("expression")
        return _awaited(_type_of(awaited, path, types, depth + 1))
    if kind == "with_expression":
        return _type_of(node.named_children[0], path, types, depth + 1)
    if kind == "assignment_expression" and _text(node.named_children[0].next_sibling) == "=":
        return _type_of(node.named_children[0], path, types, depth + 1)
    if kind in ("conditional_expression", "switch_expression"):
        return _common_type(_branches(node), path, types, depth)
    if kind == "identifier":
        bound = _designated(node)
        return _name_type(node, path, types, depth) if bound is None else _designated_type(node, bound, path, types, depth)
    if kind == "member_access_expression":
        receiver, name = node.child_by_field_name("expression"), node.child_by_field_name("name")
        if receiver is None or name is None or name.type != "identifier":
            return None
        owner = _owner_of(receiver, path, types, depth) or _static_owner(receiver, path, types)
        if owner and (held := _nullable_receiver(node, path, types, depth)) is not None:
            return _of_nullable(held, _text(name))
        return _member_type(owner, _text(name).lstrip("@"), types) or _substituted(node, path, types, depth)
    if kind == "conditional_access_expression" and len(node.named_children) == 2:
        receiver, binding = node.named_children
        if binding.type != "member_binding_expression":
            return None
        return _member_type(_owner_of(receiver, path, types, depth), _text(binding.named_children[-1]), types)
    if kind == "invocation_expression":
        return _call_type(node, path, types, depth) or _substituted(node, path, types, depth) \
            or _platform_call(node, path, types) or _selected(node, path, types, depth)
    return None


def _lifted(found: Written | None, types: _Types) -> Written | None:
    """``found`` as ``a?.B`` gives it."""
    if found is None:
        return None
    kind = types.kind(found)
    return Written(found.text + "?", found.path, found.at) if kind == "value" else found if kind in ("ref", "nullable") else None


def _awaited(found: Written | None) -> Written | None:
    match = re.fullmatch(r"(?:[\w.:]+\.)?(?:Task|ValueTask)\s*<(.+)>\??", found.text.strip(), re.S) if found else None
    return Written(match.group(1).strip(), found.path, found.at) if match else None


def _owner_of(receiver: Node, path: str, types: _Types, depth: int) -> list[_Declared] | None:
    """The checkout type ``receiver`` is of."""
    receiver = _bare(receiver)
    if _text(receiver) == "this":
        return _around(receiver, types)
    found = _type_of(receiver, path, types, depth + 1)
    if found is None:
        return None
    text = _flat(found.text).rstrip("?")
    if not re.fullmatch(r"(?:global::)?[\w.]+", text) or _type_parameter(text, found.at):
        return None
    return types.meant(text, found.path, found.at)


def _nullable_receiver(access: Node, path: str, types: _Types, depth: int = 0) -> Written | None:
    """The type of ``x`` in the ``x.M`` that ``access`` is, where it is a
    nullable value: ``.`` reaches the members of ``Nullable`` there, and of the
    struct's own only ``?.`` does."""
    if access.type != "member_access_expression":
        return None
    found = _type_of(access.child_by_field_name("expression"), path, types, depth + 1)
    return found if found is not None and types.kind(found) == "nullable" else None


def _of_nullable(held: Written, name: str) -> Written | None:
    """The type of ``Nullable``'s own ``name``, or what that method returns."""
    if name in ("Value", "GetValueOrDefault") and _flat(held.text).endswith("?"):
        return _unlifted(held)
    known = {"HasValue": "bool", "Equals": "bool", "ToString": "string", "GetHashCode": "int"}.get(name)
    return Written(known, held.path, held.at) if known is not None else None


def _static_owner(receiver: Node, path: str, types: _Types) -> list[_Declared] | None:
    """The checkout type ``receiver`` names, where no variable or member of the
    site has that name."""
    text = _flat(_text(receiver))
    if not re.fullmatch(r"(?:global::)?[\w.]+", text):
        return None
    first, around = text.removeprefix("global::").split(".")[0], _around(receiver, types)
    hiding = types.members(around, first) + types.inherited(around or [], first)
    if not text.startswith("global::") and (_is_local(receiver, first) or any(n.type not in _DECLARATIONS for n, _ in hiding)):
        return None
    return types.meant(text, path, receiver)


def _is_local(node: Node, name: str) -> bool:
    """Whether the member around ``node`` may bind ``name`` to a variable."""
    member = _within(node, _MEMBERS)
    return member is not None and _binds_in(member, name)


@functools.lru_cache(maxsize=256)
def _binds_in(member: Node, name: str) -> bool:
    for n in _walk(member):
        if n.type in ("implicit_parameter", "single_variable_designation"):
            named: Node | None = n
        elif n.type == "foreach_statement":
            named = n.child_by_field_name("left")
        elif n.type in ("variable_declarator", "parameter", "declaration_pattern", "catch_declaration", "declaration_expression",
                        "recursive_pattern", "var_pattern"):
            named = n.child_by_field_name("name")
        else:
            continue
        if named is not None and _text(named) == name:
            return True
    return cs_receiver_types._binds_otherwise(member, name)


def _is_group(node: Node, path: str, types: _Types) -> bool | None:
    """Whether the name ``node`` is a method group; ``None`` where no
    declaration tells."""
    last = node.child_by_field_name("name") if node.type == "member_access_expression" else node
    name = _text(last if last is None or last.type != "generic_name" else last.named_children[0])
    if name in ("Value", "HasValue") and _nullable_receiver(node, path, types) is not None:
        return False
    if node.type != "member_access_expression" and _is_local(node, name):
        return False
    if node.type != "member_access_expression" and _local_functions(node, name):
        return True
    found = _members_named(node, name, path, types)
    return all(n.type == "method_declaration" for n, _ in found) if found else None


def _members_named(node: Node, name: str, path: str, types: _Types) -> list[tuple[Node, str]]:
    """The checkout's members ``node`` (``name``, or ``x.name``) may be."""
    owner = _around(node, types)
    if _nullable_receiver(node, path, types) is not None:
        return []
    if node.type == "member_access_expression" and _text(node.child_by_field_name("expression")) not in ("this", "base"):
        receiver = node.child_by_field_name("expression")
        owner = _owner_of(receiver, path, types, 0) or _static_owner(receiver, path, types)
    return types.members(owner, name) or (types.inherited(owner, name) if owner else [])


def _constant(node: Node, path: str, types: _Types) -> bool:
    """Whether ``node`` is a constant: a literal, ``default``, or an enum member
    or ``const`` of the checkout, or an operator on them."""
    node = _bare(node)
    if node.type.endswith("_literal") or node.type == "default_expression":
        return True
    if node.type in ("prefix_unary_expression", "binary_expression", "cast_expression", "conditional_expression"):
        return all(_constant(n, path, types) for n in node.named_children if n != node.child_by_field_name("type"))
    if node.type not in ("identifier", "member_access_expression"):
        return False
    name = _text(node.child_by_field_name("name") or node)
    if node.type == "identifier" and _is_local(node, name):
        return any(n.type == "variable_declarator" and _text(n.child_by_field_name("name")) == name
                   and _has_const(n.parent.parent) for n in _walk(_within(node, _MEMBERS)))
    return any(n.type == "enum_member_declaration" or _has_const(n) for n, _ in _members_named(node, name, path, types))


def _varies(node: Node, path: str, types: _Types) -> bool:
    """Whether ``node`` is proven not to be a constant, nor a ``switch``, whose
    constant arms are converted one by one. Neither this nor
    :func:`_constant` holds for a name no declaration in the checkout explains."""
    node = _bare(node)
    if node.type == "invocation_expression":
        return _text(node.child_by_field_name("function")) != "nameof"
    if node.type == "object_creation_expression":  # `new int()` is the constant 0
        given = node.child_by_field_name("arguments")
        return given is None or bool(given.named_children)
    if node.type in ("element_access_expression", "await_expression", "assignment_expression",
                     "conditional_access_expression", "postfix_unary_expression"):
        return True
    if node.type in ("prefix_unary_expression", "binary_expression", "cast_expression", "conditional_expression"):
        return any(_varies(n, path, types) for n in node.named_children if n != node.child_by_field_name("type"))
    if node.type not in ("identifier", "member_access_expression"):
        return False
    name = _text(node.child_by_field_name("name") or node)
    if node.type == "identifier" and _is_local(node, name):
        bound = _sole_binding(node, name)
        return bound is not None and not (bound.type == "variable_declarator" and _has_const(bound.parent.parent))
    found = _members_named(node, name, path, types)
    return bool(found) and all(n.type != "enum_member_declaration" and not _has_const(n) for n, _ in found)


def _has_const(declaration: Node) -> bool:
    return any(_text(c) == "const" for c in declaration.children)


def _around(node: Node, types: _Types) -> list[_Declared] | None:
    """The type ``node`` stands in."""
    owners = _owners(node)
    return types.whole(owners[-1]) if owners else None


def _holding(node: Node, name: str, types: _Types) -> list[_Declared] | None:
    """The type around ``node`` whose member the bare ``name`` is: the innermost
    that has one. A base no file shows may have it, so no type around one counts."""
    owners = [types.whole(o) for o in reversed(_owners(node))]
    for owner in owners:
        if types.members(owner, name) or types.inherited(owner or [], name):
            return owner
        if owner is None or types.open(owner):
            break
    return owners[0] if owners else None


def _member_type(owner: list[_Declared] | None, name: str, types: _Types, *, as_written: bool = False) -> Written | None:
    """The type of the member ``name`` of ``owner``. One of a generic base has it
    with what the base lists give the base's parameters; ``as_written`` asks for
    the text at its declaration instead, which means nothing outside of it."""
    own = types.members(owner, name)
    found = own or (types.inherited(owner, name) if owner else [])
    if len(found) != 1 or types.strict and types.open(owner):
        return None
    node, path = found[0]
    if node.type == "enum_member_declaration":
        enum = owner[0]
        return Written(".".join((*enum.outer, _text(enum.node.child_by_field_name("name")))), path, enum.node)
    if node.type in ("field_declaration", "event_field_declaration"):
        node = next(c for c in node.named_children if c.type == "variable_declaration")
    elif node.type not in ("property_declaration", "parameter"):
        return None
    named = node.child_by_field_name("type")
    if named is None:
        return None
    if not own and not as_written and any(_type_parameter(word, node) for word in re.findall(r"\w+", _text(named))):
        own_parameters = {p: Written(p, owner[0].path, owner[0].node) for p in _type_parameters(owner[0].node)}
        return _put_in((owner, own_parameters), name, None, types)
    return Written(_text(named), path, node)


def _name_type(node: Node, path: str, types: _Types, depth: int) -> Written | None:
    name = _text(node)
    found = cs_receiver_types._bound(node, name, path, cs_receiver_types._checkout(types.repo_dir), 0)
    if found is not None:
        return Written(found[1], path, found[2]) if found[0] == "written" else None
    member = _within(node, _MEMBERS)
    around = (n.parent for n in _named_in(member).get(name, ())) if member is not None else ()
    declared = [n for n in around if n.type == "variable_declarator" and _text(n.child_by_field_name("name")) == name]
    if len(declared) == 1 and _sole_binding(node, name) == declared[0]:
        named = declared[0].parent.child_by_field_name("type")
        if named is not None and named.type == "implicit_type" and len(declared[0].named_children) == 2:
            return _type_of(declared[0].named_children[1], path, types, depth + 1)
        return None
    if declared or (member is not None and cs_receiver_types._binds_otherwise(member, name)):
        return None
    return _member_type(_holding(node, name, types), name, types)


def _call_type(call: Node, path: str, types: _Types, depth: int) -> Written | None:
    """What a method the checkout declares returns, when its receiver's type is
    known and every method the call may be of, by the number of its arguments,
    returns the same: an overload, one of a base, or an extension method."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "identifier":
        if local := _local_functions(call, _text(function)):
            return _returned([n for n in local if _takes(n, call)], [path] * len(local), call)
        if _is_local(call, _text(function)):
            return _func_result(function, path, types)  # a delegate, which hides a method of the name
        name = _text(function)
        owner = _holding(call, name, types)
    else:
        receiver, named = cs_receiver_types.call_parts(call)
        if receiver is None or named is None or named.type != "identifier":
            return None
        name = _text(named)
        if name == "ConfigureAwait":
            return None  # no task any more: see the `await`
        owner = _owner_of(receiver, path, types, depth)
        if owner is None and function.type == "member_access_expression":
            owner = _static_owner(receiver, path, types)
        if owner and (held := _nullable_receiver(function, path, types, depth)) is not None:
            return _of_nullable(held, name)
    found = types.members(owner, name) + types.inherited(owner or [], name)
    if not found or any(n.type != "method_declaration" for n, _ in found) or types.strict and types.open(owner):
        return None
    declared = types.methods(name)
    if declared is None:
        return None
    found = [(n, p) for n, p in found if _takes(n, call)]
    if function.type != "identifier" and not _is_enough(found, call, owner):
        found += [(n, p) for n, p in declared if _extends(n) and _takes(n, call, 1) and _may_extend(n, p, owner, types)]
    return _returned([n for n, _ in found], [p for _, p in found], call)


def _is_enough(members: list[tuple[Node, str]], call: Node, owner: list[_Declared]) -> bool:
    """Whether ``call`` is proven to be of one of the type's own ``members``, so
    that no extension method is asked: a public one that isn't generic takes a
    call without arguments. With one, it may not convert. What an interface has
    is only offered by a value of an interface type."""
    return not _text(call.child_by_field_name("arguments")).strip("() \t\r\n") and any(
        not _type_parameters(m) and (_owners(m)[-1].type == "interface_declaration" and owner[0].kind == "interface" or any(_text(c) == "public" for c in m.children))
        for m, _ in members)


def _local_functions(node: Node, name: str) -> list[Node]:
    """The local functions ``name`` may be at ``node``: those of the closest
    member or local function around it that has any."""
    member = _within(node, _MEMBERS)
    while member is not None:
        found = [n.parent for n in _named_in(member).get(name, ()) if n.parent.type == "local_function_statement"
                 and n == n.parent.child_by_field_name("name")]
        if found or member.type != "local_function_statement":
            return found
        member = _within(member.parent, _MEMBERS)
    return []


def _calls_local(call: Node) -> bool:
    """Whether ``call`` may be of a local function: its type is the declared one
    whatever the arguments are."""
    function = call.child_by_field_name("function")
    return function is not None and function.type == "identifier" and bool(_local_functions(call, _text(function)))


def _may_be_dynamic(call: Node, path: str, types: _Types, depth: int) -> bool:
    """Whether an argument of ``call``, or an index in the brackets of ``a[i]``,
    makes the result ``dynamic``, whatever is declared. A rule that derives a type
    needs each one proven static; a call of a checkout's method only loses the
    type it is declared with by one that is proven ``dynamic``. One given by
    ``ref``, ``out`` or ``in`` never does it."""
    if types.proven:
        return any(_is_dynamic(v, path, types, depth) is not False for v in _by_value_given(call))
    return any(_is_dynamic(v, path, types, depth) for v in _by_value_given(call))


def _by_value_given(call: Node) -> list[Node]:
    listed = call.child_by_field_name("arguments") or call.child_by_field_name("subscript")
    given = [a for a in listed.named_children if a.type == "argument"] if listed is not None else []
    return [a.named_children[-1] for a in given if a.named_children  # `this` is no named node
            and not any(c.type in ("ref", "out", "in") for c in a.children)]


#: What always has a type of its own that isn't read.
_STATIC = ("array_creation_expression", "anonymous_object_creation_expression", "typeof_expression", "sizeof_expression", "tuple_expression")


def _is_dynamic(value: Node, path: str, types: _Types, depth: int) -> bool | None:
    """``True``: ``value`` is proven to be ``dynamic``. ``False``: it is proven to
    have another type, or to take one from where it stands. ``None``: unknown, as
    the word can stand in another file, or in a package."""
    value = _bare(value)
    key = (value, path, types.strict, types.loose)
    found, reached = types.dynamic.get(key, (None, 99))
    if found is None and depth < reached:  # deeper down, the limit may have cut it off
        found = _dynamic_by_form(value, path, types, depth)
        types.dynamic[key] = (found, depth)
    return found


def _dynamic_by_form(value: Node, path: str, types: _Types, depth: int) -> bool | None:
    if value.type in _STATIC or value.type.endswith("_literal") or typeless_kind(value) is not None:
        return False
    if depth > 12:
        return None
    ask = functools.partial(_is_dynamic, path=path, types=types, depth=depth + 1)
    operator = _text(value.child_by_field_name("operator")) if value.type == "binary_expression" else None
    sides = [value.child_by_field_name(side) for side in ("left", "right")] if operator is not None else []
    if picked := sides if operator == "??" else _branches(value):  # what it is tested by doesn't matter
        answers = [ask(v) for v in picked]
        return True if True in answers else None if None in answers else False
    if value.type == "prefix_unary_expression" and _text(value).startswith("^"):
        return False
    if value.type == "invocation_expression" and _text(value.child_by_field_name("function")) == "nameof":
        return False if types.methods("nameof") == [] else None
    held = _where(types, True, lambda: _type_of(value, path, types, depth + 1))
    if held is not None:
        return not _names_no_dynamic(held, types)
    from flag_cleanup import cs_platform_members  # it imports this module

    if value.type in ("identifier", "member_access_expression") and _is_group(value, path, types) or cs_platform_members.is_known_value(value, path, types):
        return False
    # What is done with a `dynamic` value gives another one.
    if value.type in ("prefix_unary_expression", "postfix_unary_expression", "await_expression"):
        used = value.named_children
    elif operator is not None:
        used = sides
    elif value.type == "invocation_expression":
        used = [cs_receiver_types.call_parts(value)[0]]
        if used[0] is not None or _call_type(value, path, types, depth + 1) is not None:
            used += _by_value_given(value)
    else:
        used = [value.child_by_field_name("expression"), value.child_by_field_name("condition")]
        if value.type == "element_access_expression" and (held := _type_of(used[0], path, types, depth + 1)) is not None \
                and not held.text.rstrip("?").endswith("]"):  # of an array it is the element
            used += _by_value_given(value)
    return True if any(ask(v) for v in used if v is not None) else None


def _names_no_dynamic(held: Written, types: _Types) -> bool:
    """Whether the type ``held`` is not ``dynamic``, nor an alias of it."""
    types.imports(held.path)  # which reads the aliases
    return _flat(held.text).rstrip("?").lstrip("@") not in ("dynamic", *types.dynamic_aliases)


def _binds(n: Node) -> Node | None:
    """What declares a variable by the name ``n``: ``n`` itself or its parent."""
    if n.type in ("implicit_parameter", "single_variable_designation"):
        return n
    parent = n.parent
    if n.type != "identifier" or parent is None:
        return None
    if parent.type in ("parenthesized_variable_designation", "tuple_pattern"):
        return n
    if _is_product(parent):
        return None
    if parent.type in _BINDING and n in (parent.child_by_field_name("name"), parent.child_by_field_name("left")):
        return parent
    return parent if parent.type in ("let_clause", "join_into_clause") and n == parent.named_children[0] else None


def _is_product(node: Node) -> bool:
    """Whether ``node`` is an argument ``a * b``, which the grammar takes for
    the declaration of a pointer ``b``: C# has one only after an ``out``."""
    named = node.child_by_field_name("type") if node.type == "declaration_expression" else None
    return named is not None and named.type == "pointer_type" and not (
        node.parent is not None and node.parent.type == "argument" and re.match(r"out\b", _text(node.parent)))


def _read_as_a_type(name: Node) -> bool:
    """Whether the grammar takes the value ``name``, or the ``name`` of
    ``name.B``, for a type: in ``name * b`` (:func:`_is_product`), and in
    ``(name)`` before a ``*``, ``&``, ``+``, ``-`` or ``[``, which C# reads as
    a cast only of a type that can be no value."""
    whole = name
    while whole.parent.type == "qualified_name" and whole == whole.parent.named_children[0]:
        whole = whole.parent
    outer = whole.parent
    if outer.type == "pointer_type":
        return _is_product(outer.parent)
    if outer.type != "cast_expression" or whole != outer.child_by_field_name("type"):
        return False
    value = outer.child_by_field_name("value")
    return value.type == "collection_expression" or value.type == "prefix_unary_expression" and _text(value)[0] in "*&+-"


def _in_scope(name: Node, bound: Node) -> bool:
    """Whether ``name`` stands in the scope of the variable ``bound`` declares."""
    scope = bound.parent.parent if bound.type == "parameter" else bound.parent if bound.type == "implicit_parameter" \
        else bound if bound.type == "foreach_statement" else _scope(bound)
    return scope is None or scope.start_byte <= name.start_byte < scope.end_byte


def _scope(node: Node) -> Node | None:
    """The part of the code that sees a variable declared at ``node``. One in
    the condition of an ``if``, a ``switch`` or a ``lock`` is seen by the code
    after it, one in the head of a loop or a ``using`` is not, nor one in a
    statement that is a body without braces."""
    while (parent := node.parent) is not None:
        if parent.type in _HEADS or parent.type == "switch_section" and not node.type.endswith("_statement"):
            return parent
        if parent.type in _SCOPES:
            return parent
        if parent.type in ("if_statement", "lock_statement") and node.type.endswith("_statement"):
            return node
        node = parent
    return None


#: The statements whose head declares for themselves alone.
_HEADS = ("for_statement", "foreach_statement", "while_statement", "do_statement", "using_statement", "fixed_statement")


_SCOPES = ("block", "switch_body", "switch_expression_arm", "catch_clause", "query_expression", "arrow_expression_clause",
           "compilation_unit", *_LAMBDAS, *(m for m in _MEMBERS if m != "global_statement"))


#: By parent: where a name in it is a value. ``None``: anywhere but in front
#: of a ``=``; a field: there alone; a number: that child; ``-1``: the last.
_VALUES: dict[str, str | int | tuple | None] = dict.fromkeys((
    "anonymous_object_creation_expression", "arrow_expression_clause", "await_expression", "binary_expression", "checked_expression",
    "collection_expression", "conditional_expression", "expression_element", "expression_statement", "global_statement",
    "initializer_expression", "interpolation", "makeref_expression", "ordering", "order_by_clause", "parenthesized_expression",
    "postfix_unary_expression", "prefix_unary_expression", "range_expression", "ref_expression", "return_statement", "select_clause",
    "group_clause", "spread_element", "switch_statement", "throw_expression", "throw_statement", "when_clause", "where_clause",
    "with_initializer", "yield_statement", "array_rank_specifier", "catch_filter_clause", "lock_statement", "using_statement",
    "while_statement", "do_statement", "if_statement", "for_statement", "assignment_expression", "lambda_expression",
))
_VALUES.update({
    "as_expression": 0, "is_expression": 0, "is_pattern_expression": 0, "switch_expression": 0, "conditional_access_expression": 0,
    "element_access_expression": 0, "invocation_expression": 0, "member_access_expression": 0, "with_expression": 0,
    "argument": -1, "cast_expression": -1, "foreach_statement": "right", "switch_expression_arm": -1, "variable_declarator": -1,
    "from_clause": -1, "let_clause": -1, "join_clause": -1, "property_declaration": "value",
})


def uses_a_variable(name: Node) -> bool:
    """Whether the identifier ``name``, which declares nothing, stands where C#
    reads a value or gives one, so that it is a variable's wherever one of that
    name is in scope. A type, a label, a member and the name of a tuple's
    element or of an argument are none."""
    parent = name.parent
    if parent is None:
        return False
    if _is_product(parent) or _read_as_a_type(name):
        return True
    if parent.type not in _VALUES or _names_a_member(name):
        return False
    whole = name
    while whole.parent.type == "member_access_expression":
        whole = whole.parent
    if whole.parent.type == "subpattern" and whole == whole.parent.named_children[0] and len(whole.parent.named_children) > 1:
        return False  # `{ A.B: 1 }`
    where = _VALUES[parent.type]
    if parent.type == "join_clause":  # `join e in X on Y equals Z`
        return name in parent.named_children[1:]
    if isinstance(where, str):
        return name == parent.child_by_field_name(where)
    if where is not None:
        return name == [c for c in parent.named_children if c.type != "comment"][where]
    return parent.type != "lambda_expression" or name == parent.child_by_field_name("body")


def _names_a_member(name: Node) -> bool:
    """Whether ``name`` is what follows a dot, or the label of an argument or
    of a value in ``new … { A = … }`` or ``with { A = … }``."""
    parent = name.parent
    if parent.type in ("member_access_expression", "argument", "qualified_name"):
        return name == parent.child_by_field_name("name")
    if parent.type == "assignment_expression":
        return parent.parent.type == "initializer_expression" and name == parent.child_by_field_name("left")
    labelled = name.next_sibling is not None and _text(name.next_sibling) == "="
    return parent.type == "member_binding_expression" or parent.type in ("anonymous_object_creation_expression", "with_initializer") and labelled


def _outermost(node: Node) -> Node | None:
    """The member of a type around ``node``, whatever local functions are
    between; the file for a statement outside of every type."""
    member = _within(node, _MEMBERS)
    while member is not None and (outer := _within(member, _MEMBERS)) is not None:
        member = outer
    return member.parent if member is not None and member.type == "global_statement" else member


@functools.lru_cache(maxsize=64)
def _named_in(member: Node) -> dict[str, list[Node]]:
    """Every name inside ``member``, by its text."""
    found: dict[str, list[Node]] = {}
    for n in _walk(member):
        if n.type in ("identifier", "implicit_parameter", "single_variable_designation"):
            found.setdefault(_text(n), []).append(n)
    return found


def _sole_binding(node: Node, name: str) -> Node | None:
    """What declares the variable ``name`` at ``node``: the only declaration
    of one whose scope holds ``node``. That fixes its type, whatever it is
    given later."""
    member = _outermost(node)
    named = _named_in(member).get(name, ()) if member is not None else ()
    found = [bound for n in named if (bound := _binds(n)) is not None and _in_scope(node, bound)]
    return found[0] if len(found) == 1 else None


def _given_again(name: Node, bound: Node) -> bool:
    """Whether the variable ``name`` that ``bound`` declares gets another value."""
    return any(n.type in ("identifier", "implicit_parameter") and _text(n) == _text(name) and _binds(n) is None and not _names_a_member(n)
               and _reassigns(n) and _in_scope(n, bound) for n in _walk(_outermost(name)))


_BINDING = ("variable_declarator", "parameter", "declaration_pattern", "recursive_pattern", "var_pattern", "catch_declaration",
            "declaration_expression", "foreach_statement", "from_clause", "join_clause", "local_function_statement")


def _reassigns(name: Node) -> bool:
    """Whether the variable ``name`` is given a value where it stands."""
    parent = name.parent
    if parent.type == "assignment_expression":
        return name == parent.child_by_field_name("left")
    if parent.type in ("postfix_unary_expression", "prefix_unary_expression"):
        return "++" in _text(parent) or "--" in _text(parent)
    if parent.type != "argument":
        return False
    listed = parent.parent
    return re.match(r"(?:ref|out)\b", _text(parent)) is not None or listed.type == "tuple_expression" and \
        listed.parent.type == "assignment_expression" and listed == listed.parent.child_by_field_name("left")


def _func_result(name: Node, path: str, types: _Types) -> Written | None:
    """What a call of the parameter or local ``name``, written ``Func<…, R>``, gives: R."""
    bound = _sole_binding(name, _text(name))
    if bound is None or bound.type not in ("parameter", "variable_declarator"):
        return None
    if name.start_byte < bound.end_byte:
        return None
    named = (bound if bound.type == "parameter" else bound.parent).child_by_field_name("type")
    if re.fullmatch(r"(?:(?:global::)?System\.)?Func<.+>\??", _flat(_text(named))) is None \
            or types.declared("Func") != [] or "Func" in types.imports(path)[1] or _type_parameter("Func", bound):
        return None
    return Written(_type_arguments(_text(named))[-1], path, bound)


def _designated(name: Node) -> Node | None:
    """The pattern or the ``out var`` that may declare the variable ``name``."""
    member = _outermost(name)
    around = (n.parent for n in _named_in(member).get(_text(name), ())) if member is not None else ()
    return next((n for n in around if n.type in ("declaration_pattern", "declaration_expression")
                 and _text(n.child_by_field_name("name")) == _text(name) and _in_scope(name, n)), None)


def _holds_for(test: Node, name: Node) -> bool:
    """Whether ``name`` stands where ``test``, in the condition of a ``? :``
    alone or joined by ``&&``, was true: in its second value, or after a ``&&``."""
    whole = _wrapped(test)
    while whole.parent.type == "binary_expression" and _text(whole.parent.child_by_field_name("operator")) == "&&":
        whole = _wrapped(whole.parent)
    conditional = whole.parent
    if conditional.type != "conditional_expression" or whole != conditional.child_by_field_name("condition"):
        return False
    value = conditional.child_by_field_name("consequence")
    return value.start_byte <= name.start_byte < value.end_byte or test.end_byte < name.start_byte < whole.end_byte


def _designated_type(name: Node, bound: Node, path: str, types: _Types, depth: int) -> Written | None:
    """The type of the variable ``name`` that ``bound`` declares: the one its
    pattern tests for, the one written on it, or that of the parameter it is
    given to. Of a class only where the test it is in was true and nothing gives
    it another value: elsewhere it may be null, which the type does not say."""
    if _sole_binding(name, _text(name)) != bound:
        return None
    named = bound.child_by_field_name("type")
    if named is None:
        return None
    test = bound.parent
    if bound.type == "declaration_pattern":
        if test.type == "switch_expression_arm":
            holds = bound.end_byte < name.start_byte < test.end_byte
        else:
            holds = test.type == "is_pattern_expression" and _holds_for(test, name)
        found = Written(_text(named), path, named) if named.type != "implicit_type" else None
    else:
        call = test.parent.parent if test.type == "argument" and _text(test).startswith("out") else None
        if call is None or call.type != "invocation_expression":
            return None
        holds = _holds_for(call, name)
        if named.type != "implicit_type":
            found = Written(_text(named), path, named)
        else:
            from flag_cleanup import cs_lost_declarations  # it imports this module

            found = _dictionary_value(call, path, types, depth) or cs_lost_declarations._given_out(test, call, path, types)
    if found is None or types.kind(found) in ("value", "nullable") or types.loose or holds and not _given_again(name, bound):
        return found
    return None


def _dictionary_value(call: Node, path: str, types: _Types, depth: int = 0) -> Written | None:
    """The value type of the dictionary that the call ``x.TryGetValue(…)`` reads."""
    receiver, method = cs_receiver_types.call_parts(call)
    if receiver is None or _text(method) != "TryGetValue":
        return None
    held = _type_of(receiver, path, types, depth + 1)
    head = _flat(held.text).split("<")[0].rpartition(".")[2] if held is not None else ""
    arguments = _type_arguments(held.text) if head in ("Dictionary", "IDictionary", "IReadOnlyDictionary") else []
    if len(arguments) != 2 or types.declared(head) != [] or head in types.imports(held.path)[1]:
        return None
    return Written(arguments[1], held.path, held.at)


#: Platform types whose name means the same everywhere the checkout declares none of it.
_CARRIERS = frozenset({"Task", "ValueTask", "List", "IEnumerable", "ICollection", "IReadOnlyCollection", "IReadOnlyList", "IList"})


def _instance(written: Written, types: _Types) -> tuple[list[_Declared], dict[str, Written]] | None:
    """The checkout type ``written`` names, by the number of its type arguments
    too, and what each of its type parameters stands for."""
    match = re.fullmatch(r"((?:global::)?[\w.]+)(?:<(.+)>)?\??", _flat(written.text))
    if match is None or _commented(written.text) or _type_parameter(match[1], written.at):
        return None
    arguments = [Written(a, written.path, written.at) for a in _type_arguments(" ".join(written.text.split()))]  # `(int Id, …)` needs its spaces
    parts = _one(d for d in types.visible(match[1], written.path, written.at) if len(_type_parameters(d.node)) == len(arguments))
    return (parts, dict(zip(_type_parameters(parts[0].node), arguments))) if parts else None


def _type_parameters(node: Node) -> list[str]:
    listed = next((c for c in node.children if c.type == "type_parameter_list"), None)
    return [_text(c.child_by_field_name("name") or c).split()[-1] for c in listed.named_children] if listed is not None else []


def _substituted(node: Node, path: str, types: _Types, depth: int) -> Written | None:
    """The type of a member, or of a method's call, of a checkout type with type
    arguments, or with a base that has some, with those put in. Only when every
    member of the name in the type and its bases says the same."""
    call = node.type == "invocation_expression"
    access = node.child_by_field_name("function") if call else node
    if access is None or access.type != "member_access_expression":
        return None
    receiver, named = access.child_by_field_name("expression"), access.child_by_field_name("name")
    start = _type_of(receiver, path, types, depth + 1) if named is not None and named.type == "identifier" else None
    first = _instance(start, types) if start is not None else None
    if first is None or types.open(first[0]):
        return None
    name = _text(named)
    if types.kind(start) == "nullable":
        return _of_nullable(start, name)
    if call:
        methods = types.methods(name)
        if methods is None or any(_extends(m) and _takes(m, node, 1) and _may_extend(m, p, first[0], types) for m, p in methods):
            return None
    return _put_in(first, name, node if call else None, types)


def _put_in(first: tuple[list[_Declared], dict[str, Written]], name: str, call: Node | None, types: _Types) -> Written | None:
    """The type of the member ``name`` that the type ``first`` or its bases
    declare, or of the method the ``call`` is of, with the type arguments put in."""
    found: list[Written] = []
    waiting, seen = [first], set()
    while waiting:
        parts, bound = waiting.pop(0)
        if (parts[0].full, *(a.text for a in bound.values())) in seen:
            continue
        seen.add((parts[0].full, *(a.text for a in bound.values())))
        for member, where in types.members(parts, name):
            if parts[0].full != first[0][0].full and parts[0].kind != "interface" and member.type != "parameter" \
                    and not {_text(c) for c in member.children} & {"public", "protected", "internal"}:
                continue  # private: not inherited
            if (member.type == "method_declaration") != (call is not None):
                return None
            if call is not None and not _takes(member, call):
                continue
            result = _with_arguments(member, where, bound, types)
            if result is None:
                return None
            found.append(result)
        for part in parts:
            for base in _bases_of(part.node):
                simple = types.simple(Written(_text(base), part.path, base))
                if types.declared(simple) == []:
                    continue  # an interface no source shows, which hands a class none
                inherited = _based(base, part.path, bound, types)
                if inherited is None:
                    return None
                waiting.append(inherited)
    if not found or any(_flat(f.text).rstrip("?") != _flat(found[0].text).rstrip("?") or not _same(f, found[0], types) for f in found):
        return None
    return found[0]


def _bases_of(node: Node) -> list[Node]:
    """The types in the base list of the type declaration ``node``."""
    listed = next((c.named_children for c in node.children if c.type == "base_list"), ())
    return [b.named_children[0] if b.type == "primary_constructor_base_type" else b for b in listed if b.type not in ("argument_list", "comment")]


def _based(base: Node, path: str, bound: dict[str, Written], types: _Types) -> tuple[list[_Declared], dict[str, Written]] | None:
    """The type ``base`` names in a base list, where ``bound`` holds."""
    found = _instance(Written(_text(base), path, base), types)
    if found is None:
        return None
    arguments = {}
    for parameter, argument in found[1].items():
        words, labels = _words(argument.text)
        if labels & set(bound):
            return None
        # A type names its own parameters in its base list as anywhere in it.
        if any(bound[w].text != w or _binder(w, bound[w].at) != _binder(w, base) for w in words & set(bound)):
            argument = _put_into(argument.text, words, path, base, bound, types)
            if argument is None:
                return None
        arguments[parameter] = argument
    return found[0], arguments


def _words(text: str) -> tuple[set[str], set[str]]:
    """The type names in the type ``text``, and the names of tuple elements: ``X`` in ``(T X, T Y)``."""
    labels = set(re.findall(r"(?<=[\w>\])?]) @?(\w+)(?=\s*[,)])", text))
    return set(re.findall(r"\w+", text)) - labels, labels


def _with_arguments(member: Node, path: str, bound: dict[str, Written], types: _Types) -> Written | None:
    """The type ``member`` is written with, ``bound`` put in: of one type
    parameter alone, or in a platform type."""
    if member.type in ("field_declaration", "event_field_declaration"):
        member = next(c for c in member.named_children if c.type == "variable_declaration")
    named = member.child_by_field_name("returns") or member.child_by_field_name("type")
    text = " ".join(_text(named).split())
    words, labels = _words(text)
    if not text or text == "void" or words & set(_type_parameters(member)) or labels & set(bound):
        return None
    used = words & set(bound)
    if not used:
        return Written(_text(named), path, member)
    return _put_into(text, words, path, member, bound, types)


def _put_into(text: str, words: set[str], path: str, at: Node, bound: dict[str, Written], types: _Types) -> Written | None:
    """The type ``text``, written at ``at``, with ``bound`` put in. The others of
    its ``words`` have to mean the same where the arguments are written."""
    used = sorted(words & set(bound))
    given = bound[used[0]]
    if any((bound[u].path, bound[u].at) != (given.path, given.at) for u in used) or any(
            not _means_same(w, Written(w, path, at), given, types) for w in words - set(used)):
        return None
    for parameter in used:
        argument, limit = bound[parameter], _constrained(parameter, at, types)
        # An unconstrained `T?` stays one where another unconstrained type parameter is put in.
        told = types.kind(argument) != "unknown" or limit == "unknown" and _type_parameter(argument.text, argument.at)
        if (not told or limit is None) and re.search(rf"\b{parameter}\?", text):
            return None
        if argument.text.endswith("]") and re.search(rf"\b{parameter}\s*\[", text) and re.search(r"\[[\s,]*,", text + argument.text):
            return None  # an array of `int[,]` is an `int[][,]`

    def put(match: re.Match) -> str:
        argument = bound[match[1]]
        if not match[2] or argument.text.endswith("?"):
            return argument.text
        # `T?` of a value type is only its `Nullable` where T must be one.
        return argument.text + ("" if types.kind(argument) == "value" and _constrained(match[1], at, types) != "value" else "?")

    return Written(re.sub(rf"\b({'|'.join(used)})\b(\??)", put, text), given.path, given.at)


def _means_same(name: str, written: Written, there: Written, types: _Types) -> bool:
    """Whether the type ``name``, as ``written``, is the same where ``there`` is."""
    if name in _KEYWORDS or name in _CARRIERS and types.declared(name) == []:
        return True
    if not types.declared(name):
        return types._name(name, written, there.path, there.at) == name
    one, other = types.meant(name, written.path, written.at), types.meant(name, there.path, there.at)
    return one is not None and other is not None and _identity(one) == _identity(other)


#: What the SDK's own usings import that is asked for here.
_IMPLICIT = frozenset({"System", "System.IO", "System.Linq", "System.Threading.Tasks"})


def _means_platform(name: Node, simple: str, namespace: str, path: str, types: _Types) -> bool:
    """Whether the receiver ``name`` is the platform's type ``simple``."""
    text = _flat(_text(name)).removeprefix("global::")
    if text not in (simple, f"{namespace}.{simple}") or types.declared(simple) != [] or _is_local(name, simple):
        return False
    around = _around(name, types)
    if simple in types.imports(path)[1] or _hidden(simple, name) or types.inherited(around or [], simple):
        return False
    return text != simple or namespace in types.scope(path, name) or namespace in _IMPLICIT and types.implicit_usings(path)


def _platform_call(call: Node, path: str, types: _Types) -> Written | None:
    """What the few platform methods give whose type argument the call writes."""
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return None
    receiver, named = function.child_by_field_name("expression"), function.child_by_field_name("name")
    method = _flat(_text(named)).split("<")[0]
    arguments = _type_arguments(_text(named)) if named.type == "generic_name" else []
    if method == "Empty" and len(arguments) == 1 and _means_platform(receiver, "Array", "System", path, types):
        return Written(arguments[0] + "[]", path, named)
    if method not in ("Serialize", "Deserialize") or not _means_platform(receiver, "JsonSerializer", "System.Text.Json", path, types):
        return None
    if method == "Serialize":
        return Written("string", path, named)
    if len(arguments) != 1:
        return None
    given = Written(arguments[0], path, named)
    kind = types.kind(given)
    if kind in ("value", "nullable") or given.text.endswith("?"):
        return given
    return Written(given.text + "?", path, named) if kind == "ref" else None


def _selected(call: Node, path: str, types: _Types, depth: int) -> Written | None:
    """``List<X>`` for ``array.Select(x => new X …).ToList()``."""
    chain = []
    for method in ("ToList", "Select"):
        function = call.child_by_field_name("function") if call.type == "invocation_expression" else None
        if function is None or function.type != "member_access_expression" or _text(function.child_by_field_name("name")) != method:
            return None
        methods = types.methods(method)
        if methods is None or any(_extends(m) for m, _ in methods):
            return None
        chain.append([a for a in call.child_by_field_name("arguments").named_children if a.type == "argument"])
        call = function.child_by_field_name("expression")
    if chain[0] or len(chain[1]) != 1 or types.declared("List") != [] or "List" in types.imports(path)[1]:
        return None
    if not ("System.Linq" in types.scope(path, call) or types.implicit_usings(path)):
        return None
    lambda_ = chain[1][0].named_children[-1]
    made = lambda_.child_by_field_name("body") if lambda_.type == "lambda_expression" else None
    found = _type_of(call, path, types, depth + 1)
    if made is None or made.type != "object_creation_expression" or found is None or not _flat(found.text).rstrip("?").endswith("[]") \
            or any(_text(c) == "async" for c in lambda_.children):
        return None
    return Written(f"List<{_text(made.child_by_field_name('type'))}>", path, made)


def _extends(method: Node) -> bool:
    """Whether ``method`` is an extension method."""
    return _in_a_block(method) or re.match(r"\(\s*(?:\[[^\]]*\]\s*)*this\b", _text(method.child_by_field_name("parameters"))) is not None


def _may_extend(method: Node, path: str, owner: list[_Declared] | None, types: _Types) -> bool:
    """Whether the extension ``method`` may be one for the checkout type
    ``owner``. It isn't where it is written for a type that ``owner`` is proven
    not to be: neither its name nor that of any base."""
    listed = next((c for c in method.parent.parent.named_children if c.type == "receiver_parameter"), None) if _in_a_block(method) \
        else _parameters(method)[0]
    named = next((c for c in listed.named_children if c.type not in ("modifier", "attribute_list")), None) if listed is not None else None
    if named is None or not owner:
        return True
    extended = Written(_text(named), path, named)
    simple = types.simple(extended)
    if not re.fullmatch(r"(?:global::)?[\w.]+(?:<.*>)?\??", _flat(extended.text)) or simple in _EVERY_TYPES \
            or _type_parameter(simple, method) or simple in types.imports(path)[1]:
        return True
    declared, seen, waiting = types.declared(simple), set(), list(owner)
    while waiting:
        part = waiting.pop()
        if simple == _text(part.node.child_by_field_name("name")).lstrip("@"):
            return True
        for base in _bases_of(part.node):
            written = Written(_text(base), part.path, base)
            if (key := (part.path, _flat(written.text))) in seen:
                continue
            seen.add(key)
            found, named = _instance(written, types), types.simple(written)
            shown, count = types.declared(named), len(_type_arguments(written.text))
            # One no file shows may be it, or have it as a base, but for a type of the checkout.
            if found is None and (shown is None or _commented(written.text) or not declared or named in types.imports(part.path)[1]
                                  or any(len(_type_parameters(d.node)) == count for d in shown)):
                return True
            waiting += found[0] if found is not None else ()
    return declared is None


#: What a type may be without a word of it in its base list.
_EVERY_TYPES = frozenset({"object", "Object", "dynamic", "ValueType", "Enum", "Delegate", "MulticastDelegate", "IEquatable"})


def _in_a_block(method: Node) -> bool:
    """Whether ``method`` stands in an ``extension(X x) { … }``."""
    return method.parent is not None and method.parent.type == "extension_body"


def _returned(methods: list[Node], paths: list[str], call: Node) -> Written | None:
    texts = {_flat(_text(m.child_by_field_name("returns") or m.child_by_field_name("type"))) for m in methods}
    if len(texts) != 1:
        return None
    method, path = methods[0], paths[0]
    text = _text(method.child_by_field_name("returns") or method.child_by_field_name("type"))
    at = method.child_by_field_name("parameters") or method
    if text == "void" or any(_type_parameter(name, at) for name in re.findall(r"\w+", text)):
        return None
    return Written(text, path, at)


def _parameters(method: Node) -> list[Node]:
    listed = method.child_by_field_name("parameters") or next((c for c in method.named_children if c.type == "parameter_list"), None)
    return [p for p in listed.named_children if p.type == "parameter"] if listed is not None else []


def _takes(method: Node, call: Node, more: int = 0) -> bool:
    """Whether ``method`` takes as many arguments as ``call`` gives, and ``more``."""
    arguments = call.child_by_field_name("arguments") or next((c for c in call.children if c.type == "argument_list"), None)
    more = 0 if _in_a_block(method) else more  # the block has the value it extends
    given = more + len([a for a in arguments.named_children if a.type == "argument"]) if arguments is not None else 0
    parameters = _parameters(method)
    if "params " in _text(method.child_by_field_name("parameters")):
        return True
    required = [p for p in parameters if len(p.named_children) and "=" not in _text(p)]
    return len(required) <= given <= len(parameters)


def _common_type(values: list[Node], path: str, types: _Types, depth: int = 0) -> Written | None:
    """The type a conditional or an array of ``values`` has: the one every
    value is of or converts to. The typeless ones take it. One read by a rule
    that needs a proof doesn't go together with one that is read without."""
    if types.proven is None:
        return _in_turn(types, lambda: _common_type(values, path, types, depth))
    typed = [a for a in values if typeless_kind(a) is None]
    found = [_type_of(a, path, types, depth + 1) for a in typed]
    if not found or any(f is None for f in found):
        return None
    common = found[0]
    if len({_flat(f.text) for f in found}) != 1:
        common = _widest(list(zip(typed, found)), types)
    if common is None or not all(_converts(leaf, common, types) for a in values if a not in typed for leaf in _leaves(a)):
        return None
    return common


def _widest(values: list[tuple[Node, Written]], types: _Types) -> Written | None:
    """The one type among those of ``values`` all the others convert to."""
    fit = [t for _, t in values if all(_same(o, t, types) or _widens(n, o, t, types) for n, o in values)]
    return fit[0] if fit and all(_same(t, fit[0], types) for t in fit) else None


def _widens(node: Node, own: Written, wanted: Written, types: _Types) -> bool:
    """Whether the value ``node`` of type ``own`` is proven to convert to
    ``wanted`` without a conversion operator."""
    a, b = _flat(own.text), _flat(wanted.text)
    lifted = types.kind(wanted) == "nullable" and b.endswith("?")
    if lifted and types.kind(own) == "value" and _same(own, _unlifted(wanted), types):
        return True
    if a.rstrip("?") in _WIDER and b.rstrip("?") in _WIDER:
        if a.endswith("?") and not b.endswith("?"):
            return False
        return b.rstrip("?") in _WIDER[a.rstrip("?")] or b.rstrip("?") in ("uint", "ulong") and _literal(node) is not None
    if _literal(node) == 0 and types.kind(_unlifted(wanted) if lifted else wanted) == "value":
        parts = types.meant(b.rstrip("?"), wanted.path, wanted.at)
        return bool(parts) and parts[0].kind == "enum"
    if types.kind(wanted) != "ref" or types.converts(own) or types.converts(wanted):
        return False
    if b.rstrip("?") == "object":
        return a.rstrip("?") not in ("object", "dynamic") and types.kind(own) != "unknown"
    from flag_cleanup import cs_value_types  # it imports this module

    return types.derives(own, wanted) or cs_value_types.has_platform_base(own, wanted, types)


def _unlifted(written: Written) -> Written:
    return Written(written.text.rstrip().removesuffix("?"), written.path, written.at)


def _literal(node: Node) -> int | None:
    """The value of the plain ``int`` literal ``node`` in a ``? :``, whose type
    a `uint`, a `ulong` or an enum beside it changes; a ``switch`` has no type then."""
    outer, node = _picked_by(_wrapped(node)), _bare(node)
    digits = _text(node).replace("_", "")
    plain = node.type == "integer_literal" and digits.isdigit() and outer is not None and outer.type == "conditional_expression"
    return int(digits) if plain else None


def _converts(leaf: Node, target: Written, types: _Types) -> bool | None:
    """Whether the typeless ``leaf`` (a method group where it is none of the
    others) converts to ``target``; ``None``: unknown."""
    kind = typeless_kind(leaf) or "group"
    if kind in ("default", "new"):
        return True
    if kind == "null":
        if _type_parameter(types.simple(target), target.at):
            return True  # it would not have compiled
        return {"ref": True, "nullable": True, "value": False}.get(types.kind(target))
    if kind == "collection":
        return True if types.builds_collection(target) else False if _flat(target.text) in _KEYWORDS else None
    if kind in ("lambda", "group"):
        return True if types.is_delegate(target) or kind == "lambda" and types.simple(target) == "Expression" else False if _flat(target.text) in _KEYWORDS else None
    return None


def natural_type(others: list[Node], leaf: Node, path: str, types: _Types) -> tuple[Written | None, bool | None]:
    """The type of the values beside ``leaf``, and whether it is the
    conditional's own: ``False`` when they have none or ``leaf`` does not convert
    to it, so that the conditional takes the type of its place; ``None`` when
    that cannot be told."""
    if all(typeless_kind(n) is not None or n.type in _NAMES and _is_group(n, path, types) for n in others):
        return None, False
    found = _common_type(others, path, types)
    return found, _converts(leaf, found, types) if found is not None else None


# ---------------------------------------------------------------------------
# What type a place gives

@dataclass(frozen=True)
class Place:
    """Where a value stands. ``typed``: converts it to the type ``text``, or to
    that of the expression ``node`` (either may be missing). ``element``: of the
    tuple ``node``, the one at ``index``. ``argument``: ``node`` is it.
    ``returned``: by the lambda ``node``. ``combined``: ``+=`` or ``-=`` to
    ``node``. ``interpolated``: a hole. ``coalesced``: left of a ``??`` whose
    right side is ``node``; ``fallback``: right of the ``??`` ``node``.
    ``beside``: an element of ``new[] {…}``; ``picked``: a value of the
    conditional or ``switch`` ``node``; ``added`` and ``compared``: an operand;
    each with the ``others``. ``with``: the value of the
    ``with { A = … }`` part ``node``. ``pattern``: tested by ``is`` or a ``switch``.
    ``untyped``: anything else. ``dropped``: what the removed branch gave there,
    as :func:`natural_type` has it."""

    kind: str
    text: str | None = None
    node: Node | None = None
    others: tuple[Node, ...] = ()
    index: int = 0
    dropped: tuple[Written | None, bool | None] | None = None


def place_of(node: Node) -> Place:
    """The place the expression ``node`` stands in."""
    node = _wrapped(node)
    parent = node.parent
    if parent is None:
        return Place("untyped")
    kind = parent.type
    if kind == "variable_declarator":
        named = parent.parent.child_by_field_name("type") if parent.parent is not None else None
        return Place("untyped") if named is None or named.type == "implicit_type" else Place("typed", _text(named), named)
    if kind == "property_declaration":
        named = parent.child_by_field_name("type")
        return Place("typed", _text(named), named)
    if kind == "parameter":
        named = parent.child_by_field_name("type")
        return Place("typed", _text(named), named) if named is not None else Place("untyped")
    if kind == "assignment_expression" and node == parent.child_by_field_name("right"):
        left = parent.child_by_field_name("left")
        operator = "".join(_text(c) for c in parent.children if not c.is_named)
        if operator in ("+=", "-="):
            return Place("combined", node=left)
        if _text(left) == "_" or operator not in ("=", "??="):
            return Place("untyped")
        return Place("typed", node=left)
    if kind == "cast_expression":
        named = parent.child_by_field_name("type")
        return Place("typed", _text(named), named)
    if kind == "interpolation":
        return Place("interpolated")
    if kind in ("return_statement", "yield_statement", "arrow_expression_clause"):
        return _returned_place(parent)
    if kind in _LAMBDAS:
        return Place("returned", node=parent)
    if kind == "argument":
        listed = parent.parent
        if listed is not None and listed.type == "tuple_expression":
            return _element_place(listed, [a for a in listed.named_children if a.type == "argument"].index(parent))
        return Place("argument", node=parent)
    if kind in ("is_pattern_expression", "is_expression", "switch_statement"):
        return Place("pattern")
    if kind == "switch_expression":
        return Place("pattern") if parent.named_children[0] == node else Place("untyped")
    if (outer := _picked_by(node)) is not None:
        return Place("picked", node=outer, others=tuple(n for n in _branches(outer) if n != node))
    if kind == "binary_expression":
        operator, right = _text(parent.child_by_field_name("operator")), parent.child_by_field_name("right")
        others = (parent.child_by_field_name("left") if node == right else right,)
        if operator == "??":
            return Place("fallback", node=parent) if node == right else Place("coalesced", node=right)
        return Place({"+": "added", "==": "compared", "!=": "compared"}.get(operator, "untyped"), node=parent, others=others)
    if kind == "with_initializer" and node == parent.named_children[-1] and len(parent.named_children) == 2:
        return Place("with", node=parent)
    if kind == "initializer_expression" and parent.parent is not None:
        maker = parent.parent
        if maker.type == "array_creation_expression":
            named = maker.child_by_field_name("type")
            return Place("typed", re.sub(r"\[[^\]]*\]$", "", _text(named)), named)
        if maker.type == "variable_declarator":
            return Place("typed")
        if maker.type == "implicit_array_creation_expression":
            return Place("beside", others=tuple(n for n in parent.named_children if n != node and n.type != "comment"))
        if maker.type == "object_creation_expression":
            named = maker.child_by_field_name("type")
            match = re.fullmatch(r"(?:[\w.:]+\.)?(?:List|HashSet|SortedSet)\s*<(.+)>", _text(named), re.S)
            return Place("typed", match.group(1).strip(), named) if match else Place("untyped")
    return Place("untyped")


def _element_place(listed: Node, index: int) -> Place:
    """The place of the element at ``index`` of the tuple ``listed``."""
    outer = listed.parent
    if outer is not None and outer.type == "assignment_expression" and listed == outer.child_by_field_name("right"):
        left = outer.child_by_field_name("left")
        if left.type == "tuple_expression":
            targets = [a.named_children[-1] for a in left.named_children if a.type == "argument"]
            target = targets[index] if index < len(targets) else None
            if target is None or _text(target) == "_":
                return Place("untyped")
            if target.type != "declaration_expression":
                return Place("typed", node=target)
            named = target.child_by_field_name("type")
            return Place("untyped") if named is None or named.type == "implicit_type" else Place("typed", _text(named), named)
    return Place("element", node=listed, index=index)


def _returned_place(node: Node) -> Place:
    function = _within(node, (*_FUNCTIONS, *_LAMBDAS, "property_declaration", "indexer_declaration"))
    if function is None:
        return Place("untyped")
    if function.type in _LAMBDAS:
        return Place("returned", node=function)
    named = function.child_by_field_name("returns") or function.child_by_field_name("type")
    if named is None:
        return Place("untyped")
    text = _text(named)
    wrapper = None
    if node.type == "yield_statement":
        wrapper = r"(?:[\w.:]+\.)?I(?:Async)?Enumer(?:able|ator)\s*<(.+)>\??"
    elif any(_text(c) == "async" for c in function.children):
        wrapper = r"(?:[\w.:]+\.)?\w+\s*<(.+)>"
    if wrapper is not None:
        match = re.fullmatch(wrapper, text.strip(), re.S)
        return Place("typed", match.group(1).strip() if match else None, named)
    return Place("typed", text, named)


def _parameter(place: Place, path: str, types: _Types) -> tuple[Written | None, bool]:
    """The written, non-generic type of the parameter the argument is for, when
    the checkout declares one method (or one constructor of the type) with that
    many parameters it can be for; and whether the call is proven to be of it."""
    argument = place.node
    listed = argument.parent
    call = listed.parent if listed is not None else None
    if call is not None and call.type == "object_creation_expression" and (given := _tuple_part(argument, call, path, types)) is not None:
        return given, True
    if call is not None and call.type == "invocation_expression":
        from flag_cleanup import cs_platform_members  # it imports this module

        if (given := _agreed(place, call, path, types) or cs_platform_members.parameter_of(argument, call, path, types)) is not None:
            return given, True
    if call is not None and call.type in ("object_creation_expression", "implicit_object_creation_expression", "constructor_initializer"):
        if call.type == "constructor_initializer":
            owner = _owners(call)[-1]
            names = _base_names(owner) if any(_text(c) == "base" for c in call.children) else {_text(owner.child_by_field_name("name"))}
            found = [types.meant(name, path, call) for name in names]
            parts = next((f for f in found if f and f[0].kind != "interface"), [])
        else:
            made = given_type(place_of(call), path, types) if call.type == "implicit_object_creation_expression" else Written(
                _text(call.child_by_field_name("type")), path, call)
            parts = (types.meant(_flat(made.text).rstrip("?").split("<")[0], made.path, made.at) if made is not None else None) or []
        makers = [(n, p.path) for p in parts for n in _makers(p.node) if _takes(n, call)]
        if len(makers) != 1 or parts[0].kind == "record" and len(_parameters(makers[0][0])) == 1:
            return None, False  # a record has a copy constructor too
        (method, where), proven = makers[0], True
    elif call is not None and call.type == "invocation_expression":
        function = call.child_by_field_name("function")
        receiver, named = (None, function) if function.type == "identifier" else cs_receiver_types.call_parts(call)
        if named is None or named.type != "identifier":
            return None, False
        if _nullable_receiver(function, path, types) is not None:
            return None, False
        methods = [(n, p) for n, p in types.methods(_text(named)) or [] if _extends(n) or _takes(n, call)]
        owner = _around(call, types) if receiver is None or _text(receiver) == "this" else (
            _owner_of(receiver, path, types, 0) or _static_owner(receiver, path, types))
        methods = [(n, p) for n, p in methods if not _extends(n) or _may_extend(n, p, owner, types)]
        if len(methods) > 1 and owner:  # an interface's and those of the classes that implement it
            own = types.members(owner, _text(named)) + types.inherited(owner, _text(named))
            methods = [m for m in methods if _extends(m[0]) or any(n == m[0] for n, _ in own)]
        if len(methods) != 1:
            return None, False
        method, where = methods[0]
        proven = receiver is None and method.type == "local_function_statement" or any(
            n == method for n, _ in types.members(owner, _text(named)) + types.inherited(owner or [], _text(named)))
    else:
        return None, False
    given = [a for a in listed.named_children if a.type == "argument"]
    label = argument.child_by_field_name("name")
    parameters = _parameters(method)
    signature = next((c for c in method.children if c.type == "parameter_list"), None)
    if re.search(r"\bparams\b", _text(signature)) or _extends(method) or not _takes(method, call):
        return None, False
    chosen = [p for p in parameters if _text(p.child_by_field_name("name")) == _text(label)] if label is not None \
        else parameters[given.index(argument):][:1]
    if not chosen or chosen[0].child_by_field_name("type") is None:
        return None, False
    text = _text(chosen[0].child_by_field_name("type"))
    if any(_type_parameter(n, chosen[0]) for n in re.findall(r"\w+", text)):
        return None, False
    return Written(text, where, chosen[0]), proven


def _tuple_part(argument: Node, call: Node, path: str, types: _Types) -> Written | None:
    """The type ``new ValueTuple<A, B>(…)`` writes for ``argument``."""
    text = _text(call.child_by_field_name("type"))
    parts, given = _type_arguments(text), [a for a in argument.parent.named_children if a.type == "argument"]
    if re.fullmatch(r"(?:(?:global::)?System\.)?ValueTuple<.+>", _flat(text)) is None or types.declared("ValueTuple") != [] \
            or "ValueTuple" in types.imports(path)[1] or len(parts) != len(given) or len(parts) > 7 \
            or any(a.child_by_field_name("name") is not None for a in given):
        return None
    return Written(parts[given.index(argument)], path, call)


def _agreed(place: Place, call: Node, path: str, types: _Types) -> Written | None:
    """The one type that every method ``x.M(…)`` may be writes for the argument
    at ``place``: those of the type of ``x`` and its bases, all of them read, or
    the checkout's extension methods where those have none of the name. Only
    where no branch had a type, as the call was then chosen without one, or the
    type of ``x`` has a single method of the name. In every other call a method
    no source shows may be the one, so a type that was read is written."""
    dropped, typed = place.dropped or (None, None)
    if dropped is not None:
        return None
    argument = place.node
    receiver, named = cs_receiver_types.call_parts(call)
    if receiver is None or named is None or named.type != "identifier":
        return None
    name, own = _text(named), _owner_of(receiver, path, types, 0)
    owner, every = own or _static_owner(receiver, path, types), types.methods(name)
    if owner is None or every is None or types.open(owner):
        return None
    members = types.members(owner, name) + types.inherited(owner, name)
    extensions = [(m, p) for m, p in every if _extends(m) and _takes(m, call, 1) and _may_extend(m, p, owner, types)]
    if members and _nullable_receiver(call.child_by_field_name("function"), path, types) is not None:
        return None
    if members:
        fit = [(m, p) for m, p in members if m.type != "method_declaration" or _takes(m, call)]
        if extensions or any(m.type != "method_declaration" for m, _ in fit):
            return None
    else:
        fit, held = extensions, _type_of(receiver, path, types) if own else None
        if held is None or not all(_extended(m, p, held, call, path, types) for m, p in fit):
            return None
    found = [_written_for(argument, m, p, 0 if members else 1) for m, p in fit]
    if not found or any(f is None or not types.certain(f) for f in found):
        return None
    first = found[0]
    # An interface that a class implements declares the class's own method again.
    single = members and len([m for m, _ in fit if owner[0].kind == "interface" or _owners(m)[-1].type != "interface_declaration"]) == 1
    if typed is not False and not single:
        return None
    return first if all(_flat(f.text).rstrip("?") == _flat(first.text).rstrip("?") and _same(f, first, types) for f in found) else None


def _extended(method: Node, where: str, held: Written, call: Node, path: str, types: _Types) -> bool:
    """Whether the extension ``method`` is in scope and extends the type ``held``."""
    named = _parameters(method)[0].child_by_field_name("type") if not _in_a_block(method) else None
    if named is None or _namespace(method) not in types.scope(path, call):
        return False
    wanted = Written(_text(named), where, named)
    return types.certain(wanted) and types.certain(held) and (_same(held, wanted, types) or types.derives(held, wanted))


def _written_for(argument: Node, method: Node, path: str, skipped: int) -> Written | None:
    """The non-generic type of the parameter of ``method`` that ``argument`` is
    for, after the ``skipped`` first."""
    if re.search(r"\bparams\b", _text(method.child_by_field_name("parameters"))):
        return None
    given, label = [a for a in argument.parent.named_children if a.type == "argument"], argument.child_by_field_name("name")
    parameters = _parameters(method)[skipped:]
    chosen = [p for p in parameters if _text(p.child_by_field_name("name")) == _text(label)] if label is not None \
        else parameters[given.index(argument):][:1]
    named = chosen[0].child_by_field_name("type") if chosen else None
    if named is None or any(_type_parameter(n, chosen[0]) for n in re.findall(r"\w+", _text(named))):
        return None
    return Written(_text(named), path, chosen[0])


def _makers(node: Node) -> list[Node]:
    """The constructors the type declaration ``node`` writes."""
    body = node.child_by_field_name("body")
    found = [n for n in (body.named_children if body is not None else ())
             if n.type == "constructor_declaration" and not any(_text(c) == "static" for c in n.children)]
    return found + ([node] if any(c.type == "parameter_list" for c in node.children) else [])


def _split(text: str) -> list[str]:
    """The parts of ``text`` between its commas, but for those in brackets."""
    found, depth, last = [], 0, 0
    for at, char in enumerate(text):
        depth += {"<": 1, "(": 1, "[": 1, ">": -1, ")": -1, "]": -1}.get(char, 0)
        if char == "," and depth == 0:
            found.append(text[last:at].strip())
            last = at + 1
    # A comma in a comment is none: no part of such a type may pass as a type.
    return [("/**/" if _commented(text) else "") + part for part in (*found, text[last:].strip())]


def _commented(text: str) -> bool:
    """Whether the type ``text`` has a comment or a directive in it: nothing else
    in a type has these characters. On one line, a ``//`` swallows the rest."""
    return "/" in text or "#" in text


def _type_arguments(text: str) -> list[str]:
    match = re.fullmatch(r"[^<]*<(.+)>\s*\??", text.strip(), re.S)
    return _split(match.group(1)) if match else []


def _lambda_returns(lambda_: Node, path: str, types: _Types) -> Written | None:
    """The type a value the lambda returns converts to: its own written one, or
    that of the delegate its place names."""
    named = lambda_.child_by_field_name("type")
    found = Written(_text(named), path, named) if named is not None else given_type(place_of(lambda_), path, types)
    if found is not None and named is None:
        if types.simple(found) == "Expression" and _type_arguments(found.text):
            found = Written(_type_arguments(found.text)[0], found.path, found.at)
        if not types.is_delegate(found):
            return None
        if types.declared(types.simple(found)):
            parts = types.meant(_flat(found.text).rstrip("?").split("<")[0], found.path, found.at)
            named = parts[0].node.child_by_field_name("type") if parts and not _has_type_parameters(parts[0].node) else None
            found = Written(_text(named), parts[0].path, named) if named is not None else None
        else:
            arguments = _type_arguments(found.text) if types.simple(found) == "Func" else []
            found = Written(arguments[-1], found.path, found.at) if arguments else None
    return _awaited(found) if any(_text(c) == "async" for c in lambda_.children) else found


def given_type(place: Place, path: str, types: _Types) -> Written | None:
    """The type ``place`` converts its value to, where the source writes it."""
    if place.kind == "typed":
        if place.text in types.marks:  # inside another marked arm
            around = types.marks[place.text]
            return around.found if around.found is not None and around.own else given_type(place_of(place.node.parent), path, types)
        if place.text is not None:
            return Written(place.text, path, place.node)
        return _target_type(place.node, path, types) if place.node is not None else None
    if place.kind == "element":
        whole = given_type(place_of(place.node), path, types)
        parts = _split(whole.text.strip()[1:-1]) if whole is not None and re.fullmatch(r"\(.*\)", whole.text.strip(), re.S) else []
        if place.index >= len(parts):
            return None
        return Written(re.sub(r"(?<=[\w>\])?])\s+@?\w+$", "", parts[place.index]), whole.path, whole.at)
    if place.kind == "returned":
        return _lambda_returns(place.node, path, types)
    if place.kind == "argument":
        found, proven = _parameter(place, path, types)
        return found if proven else None
    if place.kind in ("picked", "fallback"):
        return given_type(place_of(place.node), path, types)
    if place.kind == "with":
        whole = _type_of(place.node.parent.named_children[0], path, types)
        if whole is None or _type_arguments(whole.text):
            return None
        return _set_type(types.meant(_flat(whole.text).rstrip("?"), whole.path, whole.at), _text(place.node.named_children[0]), types)
    return None


def _target_type(target: Node, path: str, types: _Types) -> Written | None:
    """The type of what is assigned to: in ``new X { A = … }``, X's ``A``."""
    listed = target.parent.parent
    if listed is None or listed.type not in ("initializer_expression", "with_initializer"):
        return _type_of(target, path, types) or _untold_type(target, path, types)
    maker = listed.parent
    if target.type != "identifier" or maker is None:
        return None
    if maker.type == "object_creation_expression":
        named = maker.child_by_field_name("type")
        whole = Written(_text(named), path, named)
    elif maker.type == "implicit_object_creation_expression":
        whole = given_type(place_of(maker), path, types)
    else:
        whole = None
    if whole is None or _type_arguments(whole.text):
        return None
    return _set_type(types.meant(_flat(whole.text).rstrip("?"), whole.path, whole.at), _text(target), types)


def _untold_type(target: Node, path: str, types: _Types) -> Written | None:
    """The type of the inherited member ``target`` as its declaration writes it."""
    if target.type == "identifier":
        name = _text(target)
        return _set_type(_holding(target, name, types), name, types) if not _is_local(target, name) else None
    if target.type != "member_access_expression":
        return None
    receiver, name = target.child_by_field_name("expression"), target.child_by_field_name("name")
    return _set_type(_owner_of(receiver, path, types, 0), _text(name), types)


def _set_type(owner: list[_Declared] | None, name: str, types: _Types) -> Written | None:
    """The type of the member ``name`` that a value is put into. Where what
    stands for a base's ``T`` isn't read, it is as the base writes it: the place
    has a type, so a ``new()`` or ``null`` is fine there, and no name in it can be
    written anywhere else (``_Types.spelled``)."""
    return _member_type(owner, name, types) or _member_type(owner, name, types, as_written=True)


def _converting(place: Place, types: _Types) -> bool:
    """Whether ``place`` converts its value to some type, readable or not."""
    if place.kind in ("picked", "fallback", "element"):
        return _converting(place_of(place.node), types)
    if place.text in types.marks:
        return types.marks[place.text].found is not None or _converting(place_of(place.node.parent), types)
    return place.kind == "typed"


# ---------------------------------------------------------------------------
# The decision

LEAVE, WRITE, REFUSE = "leave", "write", "refuse"


def _same(a: Written, b: Written, types: _Types) -> bool:
    """Whether the two are one type, whatever the annotation."""
    one, other = _flat(a.text), _flat(b.text)
    if one != other and (one.rstrip("?") != other.rstrip("?") or types.kind(a) != "ref"):
        return False
    name = types.simple(a)
    if _type_parameter(name, a.at) or _type_parameter(name, b.at):
        return _binder(name, a.at) == _binder(name, b.at)
    if not name or not types.declared(name):
        return True
    mine, theirs = (types.meant(_flat(t.text).rstrip("?").split("<")[0], t.path, t.at) for t in (a, b))
    return mine is not None and theirs is not None and _identity(mine) == _identity(theirs)


def _is_string(node: Node, path: str, types: _Types) -> bool:
    node = _bare(node)
    if node.type == "binary_expression" and _text(node.child_by_field_name("operator")) == "+":
        return any(_is_string(n, path, types) for n in node.named_children)
    found = _type_of(node, path, types)
    return found is not None and types.simple(found) == "string"


def _tested(place: Place, path: str, types: _Types) -> bool:
    """Whether a statement runs on a comparison of two constants alone, which
    leaves code the compiler calls unreachable."""
    if place.kind != "compared" or not _constant(place.others[0], path, types):
        return False
    node = place.node
    while node.parent is not None and node.parent.type in ("parenthesized_expression", "prefix_unary_expression"):
        node = node.parent
    return node.parent is not None and node.parent.type in ("if_statement", "while_statement", "do_statement", "for_statement")


def _sums_nothing(kind: str, found: Written | None, place: Place, path: str, types: _Types) -> bool:
    """A number that may be missing, now always is: the compiler warns of the
    sum, where the other side is a number too. A text with nothing is the text.
    A number C# only derives (``s.Length``, ``n * 2``, a member of a ``foreach``'s
    ``var``) doesn't count: the value is right without a refusal, and the
    warning isn't worth one."""
    if kind != "null" or place.kind not in ("added", "combined") or found is None or types.kind(found) != "nullable":
        return False
    beside = place.node if place.kind == "combined" else place.others[0]
    other = _where(types, False, lambda: _type_of(beside, path, types))
    return other is not None and types.kind(other) in ("value", "nullable")


def decide(kind: str, found: Written | None, own: bool | None, place: Place, path: str, types: _Types) -> str:
    """The table: what becomes of a kept arm of ``kind`` at ``place``. ``found``
    is T, the type the other branch had, and ``own`` whether it was the
    conditional's (``False``: that took its type from its place). P is the type the place gives.

    With T known, writing it is always right and leaving the arm needs a proof;
    with T unknown, so does leaving it. What has none is refused."""
    given = given_type(place, path, types)  # P
    known = found is not None and own is True or found is not None and own is None and given is None and not _converting(place, types) \
        and place.kind != "argument" and place.kind != "combined"
    write = WRITE if known else REFUSE

    # 0. Whatever the place.
    if place.kind == "pattern":
        return REFUSE
    if _tested(place, path, types):
        return REFUSE
    if _sums_nothing(kind, found, place, path, types):
        return REFUSE
    if own is False:
        # The place gave the type before, too.
        if given is not None or _converting(place, types):
            return LEAVE
        if place.kind == "argument" and _of_a_package(place, path, types):
            return LEAVE
        if place.kind == "argument" and kind == "null" and _parameter(place, path, types)[0] is not None:
            return LEAVE
    if kind == "tuple":
        return LEAVE if found is not None and given is not None and _same(found, given, types) else REFUSE

    # 1. The place has a written type.
    if given is not None:
        if known and _same(found, given, types):
            return LEAVE
        if known:
            if kind != "null":
                return WRITE
            top = _flat(given.text).rstrip("?") in ("object", "dynamic")
            return LEAVE if top or types.converts(found) is False and types.converts(given) is False else WRITE
        if kind == "null":
            return REFUSE if types.converts(given) or types.simple(given) in _CONVERTING else LEAVE
        if kind == "default":
            value = types.kind(given) == "value" and not types.converts(given) and types.simple(given) not in (
                "", *_CONVERTING, _SHIFTING)  # "": a tuple converts each of its parts
            return LEAVE if value or _flat(given.text) == "string" else REFUSE
        if kind == "new":
            return LEAVE if types.concrete(given) else REFUSE
        if kind == "collection":
            array = _flat(given.text).rstrip("?").endswith("]")
            return LEAVE if array or types.builds_collection(given) and types.concrete(given) else REFUSE
        return LEAVE if types.is_delegate(given) or kind == "lambda" and types.simple(given) == "Expression" else REFUSE

    # 2. A type the source does not write here.
    if _converting(place, types):
        return WRITE if known else LEAVE if kind == "null" else REFUSE

    # 3. An argument that several methods could take, or one of a package.
    if place.kind == "argument":
        if not known and kind == "null":
            wanted = _parameter(place, path, types)[0]
            return LEAVE if wanted is not None and not types.converts(wanted) and types.simple(wanted) not in _CONVERTING else REFUSE
        return write

    # 4. `+=` and `-=`.
    if place.kind == "combined":
        left = _type_of(place.node, path, types)
        delegate = left is not None and types.is_delegate(left)
        if kind == "null":
            return LEAVE if delegate or left is not None and types.simple(left) == "string" else write
        # A lambda or a method can only be added as the left side's own delegate type.
        if kind in ("lambda", "group") and (not known or delegate and _same(found, left, types)):
            return LEAVE
        return write

    # 5. The other places.
    if kind == "null":
        if place.kind == "interpolated":
            return LEAVE
        if place.kind == "coalesced" and not known:
            right = _type_of(place.node, path, types)
            return LEAVE if right is not None and types.kind(right) == "ref" else REFUSE
        if place.kind in ("beside", "picked") or place.kind == "fallback" and not known:
            values = (place.node.child_by_field_name("left"),) if place.kind == "fallback" else place.others
            others = [o for o in (_type_of(n, path, types) for n in values) if o is not None]
            if known:
                return LEAVE if any(_same(found, o, types) for o in others) else WRITE
            return LEAVE if any(types.kind(o) == "ref" and not types.converts(o) and types.simple(o) not in _CONVERTING for o in others) else REFUSE
        if place.kind == "added" and not known:
            return LEAVE if _is_string(place.others[0], path, types) else REFUSE
    return write


#: What an empty ``[]`` can be given to with nothing but its class changed.
_READ_ONLY = frozenset({"IEnumerable", "IReadOnlyList", "IReadOnlyCollection"})


def _one_type(values: list[Node], path: str, types: _Types) -> Written | None:
    """The one type of all that ``values`` end in but ``null``."""
    leaves = [leaf for value in values for leaf in _leaves(value)]
    found = [_type_of(leaf, path, types) for leaf in leaves if typeless_kind(leaf) != "null"]
    if not found or any(f is None or _flat(f.text) != _flat(found[0].text) or not _same(f, found[0], types) for f in found):
        return None
    return found[0]


def _given_by_nest(value: Written, place: Place, path: str, types: _Types) -> bool:
    """Whether a conditional around ``place`` is of the type ``value?`` by
    another of its values, with nothing on the way there of a third type."""
    def fits(leaf: Node) -> bool:
        marked = types.marks.get(_text(leaf)[3:-3]) if leaf.type == "raw_string_literal" else None
        if marked is not None or typeless_kind(leaf) is not None:
            return (marked.kind if marked is not None else typeless_kind(leaf)) == "null"
        found = _type_of(leaf, path, types)
        return found is not None and _same(_unlifted(found), value, types)

    while place.kind == "picked":
        if not all(fits(leaf) for other in place.others for leaf in _leaves(other)):
            return False
        found = [_type_of(other, path, types) for other in place.others if typeless_kind(other) is None]
        if any(f is not None and types.kind(f) == "nullable" for f in found):
            return True
        place = place_of(place.node)
    return False


def _same_declared(a: Written, b: Written, types: _Types) -> bool:
    """Whether the two are one type: read off the same declaration, or by name."""
    if _flat(a.text) != _flat(b.text):
        return False
    return a.path == b.path and a.at == b.at or types.certain(a) and types.certain(b) and _same(a, b, types)


def _keeps_its_type(arm: Node, others: list[Node], path: str, types: _Types) -> bool:
    """Whether ``arm``, a conditional with a ``null`` in it, and the values
    beside it are all of one type, so that ``arm`` alone has it too."""
    sides = [[leaf for value in values for leaf in _leaves(value)] for values in ([arm], others)]
    if any(typeless_kind(leaf) not in (None, "null") for leaf in (*sides[0], *sides[1])):
        return False
    found = [[_type_of(leaf, path, types) for leaf in side if typeless_kind(leaf) is None] for side in sides]
    every = [f for side in found for f in side]
    return all(found) and None not in every and all(_same_declared(f, every[0], types) for f in every)


def _unrelated(others: list[Node], path: str, types: _Types) -> bool:
    """Whether the values ``others`` are of checkout types none of which all
    the others convert to: a conditional of them takes the type of its place."""
    found = [_type_of(leaf, path, types) for n in others for leaf in _leaves(n) if typeless_kind(leaf) is None]
    if len(found) < 2 or None in found:
        return False
    named = [types.meant(_flat(f.text).rstrip("?"), f.path, f.at) if re.fullmatch(r"(?:global::)?[\w.]+\??", _flat(f.text)) else None for f in found]
    if any(not parts or parts[0].kind not in ("class", "record") or types.open(parts) or types.converts(f) is not False
           or _type_parameter(types.simple(f), f.at) for f, parts in zip(found, named)):
        return False
    return all(any(a[0].full != b[0].full and not types.derives(o, t) for o, a in zip(found, named)) for t, b in zip(found, named))


def _exact_tuple(arm: Node, others: list[Node], given: Written, path: str, types: _Types) -> bool:
    """Whether every value ``arm`` and ``others`` end in is a tuple whose
    elements are of just the types ``given`` writes, or a ``null`` for a
    ``string``, and those of ``arm`` name no element otherwise."""
    if re.fullmatch(r"\(.*\)", given.text.strip(), re.S) is None:
        return False
    parts = [re.fullmatch(r"(.*?)(?:(?<=[\w>\])?])\s+@?(\w+))?", part.strip(), re.S) for part in _split(given.text.strip()[1:-1])]
    wanted = [(Written(p[1], given.path, given.at), p[2]) for p in parts]
    kept = _leaves(arm)
    for value in (*kept, *(leaf for other in others for leaf in _leaves(other))):
        elements = [a for a in value.named_children if a.type == "argument"] if value.type == "tuple_expression" else []
        if len(elements) != len(wanted):
            return False
        for element, (want, name) in zip(elements, wanted):
            label = element.child_by_field_name("name")
            if value in kept and label is not None and _text(label).lstrip("@") != name:
                return False  # the compiler warns that it ignores the name
            if typeless_kind(element.named_children[-1]) == "null":
                if _flat(want.text) not in ("string", "string?"):
                    return False
                continue
            found = _type_of(element.named_children[-1], path, types)
            if found is None or not (types.certain(found) and types.certain(want) and _same(found, want, types)):
                return False
    return True


def _loses(own: str, wanted: str, arm: Node) -> bool:
    """Whether the number type ``wanted`` rounds some ``own``."""
    arm = _bare(arm)
    if arm.type == "integer_literal" and _text(arm).isdigit() and int(_text(arm)) <= 2**24:
        return False
    return wanted == "float" and own in ("int", "uint", "long", "ulong") or wanted == "double" and own in ("long", "ulong")


def _may_be_null(value: Node, path: str, types: _Types, seen: frozenset[str] = frozenset()) -> bool:
    """Whether the compiler may take ``value``, of a class its type does not
    call nullable, for null: by what it is, or, for a name, by what the member
    around it does to that name."""
    if value.type == "postfix_unary_expression" and _text(value).rstrip().endswith("!"):
        return False
    if value.type in _AROUND:
        return _may_be_null(value.named_children[0], path, types, seen)
    if value.type in ("null_literal", "default_expression", "as_expression", "conditional_access_expression",
                      "conditional_expression", "switch_expression"):
        return True
    if value.type == "invocation_expression":
        return value.child_by_field_name("function").type == "conditional_access_expression"
    if value.type not in ("identifier", "member_access_expression"):
        return False
    name = _named(value)
    if name in seen:
        return False
    member = _within(value, _MEMBERS)
    while member is not None and (outer := _within(member, _MEMBERS)) is not None:
        member = outer
    return any(_doubts(n, name, path, types, seen | {name}) for n in _walk(member or value))


def _named(node: Node | None) -> str:
    return _flat(_text(node)).replace("?.", ".").removeprefix("this.")


def _doubts(node: Node, name: str, path: str, types: _Types, seen: frozenset[str]) -> bool:
    """Whether ``node`` tests ``name`` for null, or may give it one."""
    kind = node.type

    def tested(value: Node | None) -> bool:
        """``name`` itself, or what it is a member of."""
        text = _named(_bare(value)) if value is not None else ""
        return bool(text) and f"{name}.".startswith(f"{text}.")

    def given(value: Node | None) -> bool:
        if value is None:
            return False
        if _may_be_null(value, path, types, seen):
            return True
        if _bare(value).type.endswith("_literal") or _bare(value).type in ("object_creation_expression", "implicit_object_creation_expression"):
            return False
        found = _type_of(value, path, types)
        return found is None or found.text.rstrip().endswith("?")

    if kind == "binary_expression":
        sides = [node.child_by_field_name("left"), node.child_by_field_name("right")]
        operator = _text(node.child_by_field_name("operator"))
        return operator in ("==", "!=") and any(tested(a) and _bare(b).type == "null_literal" for a, b in (sides, sides[::-1])) or \
            operator == "??" and tested(sides[0])
    if kind in ("is_pattern_expression", "is_expression", "switch_statement", "switch_expression"):
        return any(n.type in ("identifier", "member_access_expression") and tested(n) for n in _walk(node.named_children[0]))
    if kind == "conditional_access_expression":
        return tested(node.named_children[0])
    if kind == "argument_list":
        passed = [a.named_children[-1] for a in node.named_children if a.type == "argument" and a.named_children]
        return any(tested(a) for a in passed) and any(_bare(a).type == "null_literal" for a in passed)
    if kind == "argument":
        passed = node.named_children[-1]
        if passed.type == "declaration_expression":
            passed = passed.child_by_field_name("name")
        return re.match(r"(?:ref|out)\b", _text(node)) is not None and _named(passed) == name
    if kind == "assignment_expression" and node.child_by_field_name("left").type == "tuple_expression":
        return any(_named(a.named_children[-1]) == name for a in node.child_by_field_name("left").named_children if a.named_children)
    if kind == "assignment_expression" and _named(node.child_by_field_name("left")) == name:
        return _text(node.child_by_field_name("operator")) == "??=" or given(node.child_by_field_name("right"))
    if kind == "variable_declarator" and _text(node.child_by_field_name("name")) == name and len(node.named_children) > 1:
        declared = node.parent.child_by_field_name("type")
        started = node.named_children[-1]
        return given(started) if declared is not None and declared.type == "implicit_type" else _may_be_null(started, path, types, seen)
    return False


def decide_typed(own: Written, found: Written, arm: Node, at: Node, path: str, types: _Types) -> str:
    """What becomes of a kept ``arm`` of type ``own`` (K), where ``at`` stands,
    from a conditional of another type ``found`` (T): LEAVE where the place
    gives the same with K."""
    place, at = replace(place_of(at), dropped=(found, True)), _wrapped(at)
    k, t = _flat(own.text).rstrip("?"), _flat(found.text).rstrip("?")
    number = k in _WIDER and t in _WIDER and k != t
    lifted = not number and types.kind(found) == "nullable" and types.kind(own) == "value" and _same(own, _unlifted(found), types)
    if types.kind(found) == "ref" and types.kind(own) != "value" and (own.text.rstrip().endswith("?") or _may_be_null(arm, path, types)):
        return LEAVE  # the cast would warn of a null
    simple = lifted or types.kind(found) == "ref"  # the same value, by another name
    given = given_type(place, path, types)  # P

    def also(node: Node | None) -> bool:
        """Whether the operand ``node`` is of T, so that the arm converts to it."""
        other = _type_of(node, path, types) if node is not None else None
        return other is not None and (_same(other, found, types) or types.kind(other) == "nullable" and _same(_unlifted(other), found, types))

    if given is not None:
        if _same(found, given, types) or types.kind(given) == "nullable" and _same(found, _unlifted(given), types):
            return LEAVE
        if types.converts(given) or types.simple(given) in _CONVERTING:
            return WRITE
        p = _flat(given.text).rstrip("?")
        exact = number and p in _WIDER and (k == p or p in _WIDER[k]) and not _loses(k, t, arm)
        return LEAVE if simple or exact else WRITE
    if at.parent is not None and at.parent.type in ("throw_statement", "throw_expression"):
        return LEAVE
    if at.parent is not None and at.parent.type == "assignment_expression" and _text(at.parent.child_by_field_name("left")) == "_" \
            and not _is_local(at, "_"):
        return LEAVE  # a discard
    if _converting(place, types):
        return LEAVE if simple else WRITE
    if place.kind == "interpolated" or place.kind == "added" and _is_string(place.others[0], path, types):
        hole = at.parent
        plain = hole is None or not any(c.type == "interpolation_format_clause" for c in hole.children)
        whole = {"sbyte", "byte", "short", "ushort", "int", "uint"}
        prints = k in whole and t != "float" or k in ("long", "ulong") and t in ("long", "ulong", "decimal")
        return LEAVE if simple or number and plain and prints else WRITE
    if place.kind in ("picked", "beside"):
        others = [(n, _type_of(n, path, types)) for n in place.others]
        common = _widest([(arm, own), *others], types) if others and all(o is not None for _, o in others) else None
        return LEAVE if common is not None and _same(common, found, types) else WRITE
    if place.kind == "fallback":
        return LEAVE if also(place.node.child_by_field_name("left")) else WRITE
    if place.kind == "compared" and lifted:
        return LEAVE
    if place.kind == "combined":
        return LEAVE if lifted or number and also(place.node) else WRITE
    operation = at.parent
    if number and operation is not None and operation.type == "binary_expression" and \
            _text(operation.child_by_field_name("operator")) in ("+", "-", "*", "/", "%", "==", "!=", "<", ">", "<=", ">="):
        left, right = operation.child_by_field_name("left"), operation.child_by_field_name("right")
        return LEAVE if also(right if left == at else left) else WRITE
    return WRITE


def _boxes_nothing(given: Written | None, types: _Types) -> bool:
    """Whether a value converts to ``given`` alike, whichever of its types a
    conditional gave it before: not to ``object`` or an interface, which hold
    the type too, nor to one with conversions of its own."""
    if given is None or types.converts(given) or types.simple(given) in _CONVERTING:
        return False
    if types.kind(given) in ("value", "nullable") or _flat(given.text).rstrip("?") == "string":
        return True
    declared = types.declared(types.simple(given))
    return bool(declared) and all(d.node.type in ("class_declaration", "record_declaration") for d in declared)


def _of_a_package(argument: Place, path: str, types: _Types) -> bool:
    """Whether the argument is for a method or constructor the checkout does
    not declare."""
    call = argument.node.parent.parent
    if call.type == "constructor_initializer":
        bases = _base_names(_owners(call)[-1])
        return any(_text(c) == "base" for c in call.children) and bool(bases) and all(types.declared(b) == [] for b in bases)
    if call.type in ("object_creation_expression", "implicit_object_creation_expression"):
        named = call.child_by_field_name("type")
        made = Written(_text(named), path, call) if named is not None else given_type(place_of(call), path, types)
        return made is not None and types.declared(types.simple(made)) == []
    if call.type != "invocation_expression":
        return False
    function = call.child_by_field_name("function")
    receiver, named = (None, function) if function.type == "identifier" else cs_receiver_types.call_parts(call)
    methods = types.methods(_text(named if named is None or named.type != "generic_name" else named.named_children[0]))
    owner = _type_of(receiver, path, types) if receiver is not None else None
    if methods and owner is not None and types.declared(types.simple(owner)) == []:
        methods = [m for m in methods if _extends(m[0])]
    return methods == []


# ---------------------------------------------------------------------------
# The pass


@dataclass
class _Arm:
    """One marked arm, as the customer wrote it."""

    kind: str
    text: str
    line: int
    #: The conditional's other values, and whether it is a value of another.
    dropped: tuple[str, ...]
    nested: bool
    found: Written | None
    own: bool | None
    #: One value of a conditional that is itself the arm (``b ? 3 : null``).
    inner: bool
    #: The arm's own type, where it has one: ``kind`` is then ``typed``.
    has: Written | None = None
    #: What :meth:`Arms._stays` goes by. For a ``null``: the one type of all the other values.
    value: Written | None = None
    #: The arm is a conditional that has the type of the whole by itself.
    whole: bool = False
    #: The other values have no common type.
    placed: bool = False
    #: For a tuple: the written type every value fits exactly.
    exact: Written | None = None


class UntypedArm(Exception):
    """An arm a later engine run would keep has no type that can be written."""


@dataclass
class _File:
    """A marked file: the path it is edited under, its text before every pass,
    and each text it was marked as, with the exact one it was before."""

    path: str
    text: str
    marked: dict[str, str]


class Arms:
    """Marks the arms before the engine and replaces every mark after it."""

    def __init__(self, repo_dir: str) -> None:
        from flag_cleanup import cs_lost_declarations  # it imports this module

        self.repo_dir = repo_dir
        self.prefix = _PREFIX
        #: The variables a removed condition may take the declaration of.
        self.names = cs_lost_declarations.Names()
        self.arms: dict[str, _Arm] = {}
        self.files: dict[str, _File] = {}
        self.refused: dict[str, str] = {}
        #: Files whose marks could not be taken out to the byte.
        self.broken: set[str] = set()
        self.types: _Types | None = None
        #: By file: a local's value holding a cast of this pass, and without it.
        self.cast: dict[str, dict[str, str]] = {}
        #: By file: each type the flag's own fold wrote, with the code before
        #: and after it in the value it is on.
        self.written: dict[str, list[tuple[str, str, str]]] = {}

    # -- before the engine

    def mark(self, paths: Iterable[str], reads: tuple[str, ...], spans: dict[str, list], doubles: Iterable) -> None:
        """Mark the arms in ``paths`` of each conditional on a read (``reads``
        spell one) or on a call ``spans`` lists, and move ``spans`` along.
        ``doubles`` are the passes that edited files before this one."""
        originals: dict[str, str] = {}
        for stub_pass in doubles:
            for path, text in getattr(stub_pass, "originals", {}).items():
                originals.setdefault(path, text)
        self._mark(paths, reads, spans, originals)

    def mark_every(self, paths: Iterable[str], summaries: Iterable) -> None:
        """Mark every arm that may lose its type in ``paths``, whatever its condition: for a
        later engine run, which folds a parameter, a member or a theory's
        value the flag's own fold left constant. ``summaries`` hold what the
        run changed so far."""
        self._mark(paths, None, {}, {
            os.path.abspath(str(s.path)): self._restored(s.original_content) for s in summaries
        })

    def _mark(self, paths: Iterable[str], reads: tuple[str, ...] | None, spans: dict[str, list], originals: dict[str, str]) -> None:
        found: list[tuple[str, str, str, list, list]] = []

        def begin() -> tuple[_Types, str]:
            if self.types is None:
                self.prefix = _unused_prefix(self.repo_dir)
                self.types = _Types(self.repo_dir, originals)
                self.types.marks = self.arms
            for other, text in originals.items():
                self.types.originals.setdefault(other, text)
            return self.types, self.prefix

        for path in dict.fromkeys(map(str, paths)):
            if not path.endswith(".cs"):
                continue
            try:
                text = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            renames = self.names.mark(path, text, begin)
            named = _edited(text, renames)
            arms = list(_candidates(
                syntax._parse(named, "csharp"), reads, [_moved(span, renames) for span in spans.get(path, ())]
            )) if "?" in text or "switch" in text else []
            if arms or renames:
                found.append((path, text, named, renames, arms))
        if found:
            begin()
        for path, text, named, renames, arms in found:
            self._mark_file(path, text, named, renames, arms, spans)

    def _mark_file(self, path: str, text: str, named: str, renames: list, found: list, spans: dict[str, list]) -> None:
        """Mark in ``path`` the arms ``found`` in ``named``, which is ``text``
        with the edits ``renames``."""
        types, key = self.types, os.path.abspath(path)
        types.text(key)  # the customer's, before the marks are written
        edits: list[tuple[int, int, bytes]] = []
        marked: set[int] = set()
        for conditional, arm, others in found:
            nested = _picked_by(_wrapped(conditional)) is not None
            dropped, line = tuple(_flat(self.names.out(_text(n), self.prefix)) for n in others), conditional.start_point[0] + 1
            has = self._other_type(conditional, arm, others, key)
            unread = has is None and self._is_unread(conditional, arm, others, key)
            if unread:
                number = f"{self.prefix}{len(self.arms)}__"
                self.arms[number] = _Arm("typed", _text(arm), line, dropped, nested, None, True, False)
                edits += _marking(arm, self.arms[number], number)
            if has is not None:
                number = f"{self.prefix}{len(self.arms)}__"
                self.arms[number] = _Arm("typed", _text(arm), line, dropped, nested, has[1], True, False, has[0])
                edits += _marking(arm, self.arms[number], number)
            every = _leaves(arm)
            leaves = [n for n in every if typeless_kind(n) or self._is_group(n, others, key)]
            if not leaves or len(leaves) != len(every) and _type_of(arm, key, types) is not None:
                continue  # `b ? 3 : null` is typed by its place alone, like its `null`
            for leaf in leaves:
                if leaf.start_byte in marked:
                    continue  # an arm of an outer conditional on the flag too
                marked.add(leaf.start_byte)
                number = f"{self.prefix}{len(self.arms)}__"
                t, own = natural_type(others, leaf, key, types)
                self.arms[number] = _Arm(
                    typeless_kind(leaf) or "group", _text(leaf), line, dropped, nested, t, own,
                    len(leaves) != len(every),
                )
                self._proofs(self.arms[number], conditional, arm, others, key)
                edits += _marking(leaf, self.arms[number], number)
        if not edits and not renames:
            return
        marked_text = _edited(named, edits)
        if self._restored(marked_text) != text:
            self.broken.add(path)
            return
        if path in spans:
            spans[path] = [_moved(_moved(span, renames), edits) for span in spans[path]]
        self.files.setdefault(key, _File(path, types.originals.get(key, text), {})).marked[marked_text] = text
        mock_stubs._write_exact(path, marked_text)

    def _proofs(self, marked: _Arm, conditional: Node, arm: Node, others: list[Node], key: str) -> None:
        """Note on ``marked`` what only the customer's conditional can tell."""
        types = self.types
        if marked.kind == "null":
            marked.value = _one_type([arm, *others], key, types)
            marked.whole = marked.inner and not marked.nested and _keeps_its_type(arm, others, key, types)
        if marked.kind == "tuple":
            place = place_of(conditional)
            given = given_type(place, key, types) if place.kind == "typed" else None
            if given is not None and _exact_tuple(arm, others, given, key, types):
                marked.exact = given
        marked.placed = not marked.nested and not marked.inner and _unrelated(others, key, types)

    def _stays(self, arm: _Arm, itself: Node, node: Node, place: Place, key: str) -> bool:
        """Whether an arm the table has no answer for is proven to mean the
        same as it stands: ``itself``, in the value ``node`` at ``place``."""
        types = self.types
        given = given_type(place, key, types)
        if arm.value is not None and _given_by_nest(arm.value, place_of(itself), key, types):
            return True
        if arm.whole and place.kind == "untyped" and node.parent is not None and node.parent.type == "variable_declarator":
            return True
        if given is None or place.kind not in ("typed", "argument", "returned", "with"):
            return False
        if arm.placed:
            return True
        if arm.kind == "collection":
            return _flat(arm.text) == "[]" and types.simple(given) in _READ_ONLY and _type_arguments(given.text) and types.declared(types.simple(given)) == []
        return arm.exact is not None and place.kind == "typed" and given.path == arm.exact.path and _flat(given.text) == _flat(arm.exact.text)

    def _other_type(self, conditional: Node, arm: Node, others: list[Node], key: str) -> tuple[Written, Written] | None:
        """The types of ``arm`` and of its ``conditional``, when both are read
        and differ, and the place can tell."""
        types = self.types
        types.strict = True
        try:
            own = _type_of(arm, key, types)
            found = _common_type([arm, *others], key, types) if own is not None else None
        finally:
            types.strict = False
        if found is None or _flat(own.text) == _flat(found.text) or not (types.certain(own) and types.certain(found)):
            return None  # not proven different
        if _same(own, found, types):
            return None
        if conditional.type == "switch_expression" and _flat(own.text) in ("sbyte", "byte", "short", "ushort"):
            return None  # beside a literal, C# may convert each arm to it alone; a `? :` never does
        # Only a value of another conditional may be moved by the engine.
        if _picked_by(_wrapped(conditional)) is None and decide_typed(own, found, arm, conditional, key, types) == LEAVE:
            return None
        return own, found

    def _is_unread(self, conditional: Node, arm: Node, others: list[Node], key: str) -> bool:
        """Whether ``arm`` uses a variable that may be declared again, and
        it can't be read that it has the type of its ``conditional``."""
        if not self.names.in_code(_text(arm), self.prefix) or all(typeless_kind(n) for n in others):
            return False
        types = self.types
        types.loose = True
        try:
            own = _type_of(arm, key, types)
            found = _common_type([arm, *others], key, types) if own is not None else None
        finally:
            types.loose = False
        if own is None or found is None:
            return True
        return not _same(own, found, types) and (_type_of(arm, key, types) is None or _common_type([arm, *others], key, types) is None)

    def _is_group(self, leaf: Node, others: list[Node], key: str) -> bool:
        """Whether ``leaf`` is a method group: by its declaration, or as a name
        nothing declares beside a delegate."""
        if leaf.type not in _NAMES or all(typeless_kind(n) for n in others):
            return False
        group = _is_group(leaf, key, self.types)
        if group is None and _type_of(leaf, key, self.types) is None:
            found = _common_type(others, key, self.types)
            group = found is not None and self.types.is_delegate(found)
        return bool(group)

    # -- after it

    def settle(self, summaries: list, rewrite) -> list:
        """The summaries with every mark replaced, on disk too, and none in
        the "before" they carry."""
        if self.types is None:
            return summaries
        result, seen = [], set()
        for s in summaries:
            seen.add(os.path.abspath(str(s.path)))
            if self.prefix not in s.content and self.prefix not in s.original_content:
                result.append(s)
                continue
            before = self._before(str(s.path), s.original_content)
            content = before if s.content == s.original_content else self._settled(str(s.path), s.content)
            deleted = getattr(s, "deleted", False)
            if not deleted:
                mock_stubs._write_exact(str(s.path), content)
            result.append(rewrite(s.path, before, content, deleted))
        self._settle_files(key for key in self.files if key not in seen)
        syntax.respell_engine_views(self._restored)
        return result

    def _before(self, path: str, text: str) -> str:
        """The exact text ``path`` had before it was marked as ``text``."""
        if self.prefix not in text:
            return text
        file = self.files.get(os.path.abspath(path))
        if file is None or text not in file.marked:
            self.broken.add(path)
            return self._restored(text)
        return file.marked[text]

    def _settle_files(self, paths: Iterable[str]) -> None:
        for path in paths:
            text = mock_stubs._read_exact(path)
            if self.prefix in text:
                mock_stubs._write_exact(path, self._settled(path, text))

    def around(self, engine, summaries: list):
        """``engine`` (a pass's own run over ``(paths, rules)``), with every
        arm it may keep typed. An arm whose type cannot be written raises, and
        the pass puts its files back and keeps what it was removing."""

        def run(paths, rules):
            before = dict(self.refused)
            self.mark_every(paths, summaries)
            engine(paths, rules)
            # The pass may still throw this run away, so what it wrote is not
            # handed over: a name in it can then only refuse the flag.
            handed = {path: list(values) for path, values in self.written.items()}
            self._settle_files(paths)
            self.written = handed
            syntax.respell_engine_views(self._restored)
            if self.refused != before:
                reason = next(r for p, r in self.refused.items() if before.get(p) != r)
                self.refused = before
                raise UntypedArm(reason)

        return run

    def restore(self) -> None:
        """Put every marked file back, on the way out of a run that failed."""
        for file in self.files.values():
            mock_stubs._write_exact(file.path, file.text)

    def unmarked(self, value):
        """``value`` (report rows, a message) with the customer's text in place
        of the marks."""
        if isinstance(value, str):
            return self._restored(value)
        if isinstance(value, dict):
            return {self.unmarked(k): self.unmarked(v) for k, v in value.items()}
        if type(value) in (list, tuple, set, frozenset):
            return type(value)(self.unmarked(v) for v in value)
        return value

    def _restored(self, text: str) -> str:
        """``text`` with each mark's own start and end taken out again, and the
        customer's names. Nothing here reads the code around a mark."""
        return self.names.out(self._unwrapped(text), self.prefix)

    def _unwrapped(self, text: str) -> str:
        if self.prefix not in text:
            return text
        for number, arm in self.arms.items():
            if number in text:
                for new, old in _written_marks(arm, number):
                    text = text.replace(new, old)
        return text

    def _settled(self, path: str, text: str) -> str:
        """``text`` with every mark replaced, each judged where it now stands:
        the engine may have written an arm in several places, or in another
        file."""
        root = syntax._parse(text, "csharp")
        edits: list[tuple[int, int, bytes]] = []
        typed: list[tuple[int, int, bytes]] = []
        values: dict[int, Node] = {}
        for node in _walk(root):
            number = self._number(node)
            if number is not None:
                arm = self.arms[number]
                written = _replacing(node, arm, number, self._decide(path, node, arm))
                if arm.kind == "typed" and written:
                    typed += written
                    local = _within(node, ("variable_declarator",))
                    if local is not None:
                        values[local.start_byte] = local.named_children[-1]
                edits += written
                if written and (around := _type_written(node, arm, written)) is not None:
                    self.written.setdefault(os.path.abspath(path), []).append(tuple(map(self._restored, around)))
        for value in values.values():
            cast, bare = (
                self._restored(_edited(_text(value), [(a - value.start_byte, b - value.start_byte, new) for a, b, new in made
                                                      if value.start_byte <= a and b <= value.end_byte]))
                for made in (edits, [e for e in edits if e not in typed])
            )
            self.cast.setdefault(os.path.abspath(path), {})[cast] = bare
        settled = _edited(text, edits)
        for number, arm in self.arms.items():
            if number in settled and len({settled.count(new) for new, _ in _written_marks(arm, number)}) != 1:
                self.broken.add(path)  # one end of a mark is gone
        return self.names.settle(path, self._unwrapped(settled), self.prefix, self.types, self.refused.setdefault,
                                 self.written.setdefault(os.path.abspath(path), []))

    def _number(self, node: Node) -> str | None:
        if node.type == "raw_string_literal":
            text = _text(node)[3:-3]
        elif node.type in ("object_creation_expression", "cast_expression"):
            text = _text(node.child_by_field_name("type"))
        else:
            return None
        return text if text in self.arms else None

    def _marked_only(self, node: Node) -> bool:
        node = _bare(node)
        branches = _branches(node)
        if branches:
            return all(self._marked_only(a) for a in branches)
        return self._number(node) is not None

    def _decide(self, path: str, node: Node, arm: _Arm) -> str | None:
        """The type to write on the kept ``arm``, or ``None`` to leave it as
        the customer wrote it. A refusal is recorded."""
        kept, node = node.child_by_field_name("value"), _wrapped(node)
        itself = node
        while (outer := _picked_by(node)) is not None:
            others = [n for n in _branches(outer) if n != node]
            texts = {_flat(self._restored(_text(n))) for n in others}
            if texts & set(arm.dropped):
                return None  # its own conditional stays
            if arm.kind != "typed" and (all(self._marked_only(n) for n in others) or arm.inner):
                node = _wrapped(outer)
                continue
            if not arm.nested:
                return None  # its own, whose other value the run edited
            break  # the one its own was a value of, or its own: T is right in both, and so is an arm that may stay
        types, key, place = self.types, os.path.abspath(path), replace(place_of(node), dropped=(arm.found, arm.own))
        if arm.kind == "typed" and arm.has is None:
            if not _boxes_nothing(given_type(place, key, types), types):
                self.names.unread.append((arm.line, _text(kept)))
            return None
        if arm.kind == "typed":
            choice = decide_typed(arm.has, arm.found, kept, node, key, types)
            if choice == WRITE and (spelled := types.spelled(arm.found, key, node)) is not None:
                return spelled
            choice = LEAVE if choice == LEAVE else REFUSE
        else:
            choice = decide(arm.kind, arm.found, arm.own, place, key, types)
        if choice == WRITE:
            spelled = types.spelled(arm.found, key, node)
            if spelled is not None and not (arm.kind == "new" and types.kind(arm.found) == "nullable"):
                return spelled
            choice = decide(arm.kind, None, None, place, key, types)
        if choice == LEAVE:
            return None
        judged = place.kind == "pattern" or _tested(place, key, types) or _sums_nothing(arm.kind, arm.found, place, key, types)
        if arm.kind != "typed" and not judged and self._stays(arm, itself, node, place, key):
            return None
        if place.kind == "pattern":
            why = "it is tested by a pattern, which would then always or never match"
        elif _tested(place, key, types):
            why = "the comparison it is in would then always give the same"
        elif _sums_nothing(arm.kind, arm.found, place, key, types):
            why = "the sum it is in would then be always null"
        elif arm.own is False:
            why = "nothing there gives it a type"
        else:
            why = "the type the other branch gave it cannot be read from the source or written there"
        self._refuse(path, arm, why)
        return None

    def _refuse(self, path: str, arm: _Arm, why: str) -> None:
        self.refused.setdefault(path, _REASON.format(line=arm.line, arm=" ".join(self.names.out(arm.text, self.prefix).split())[:80], why=why))


_REASON = (
    "line {line}: the conditional on the flag would fold to `{arm}`, which took its type from the other branch, and {why}; "
    "give the value a declared type, or rewrite the conditional"
)

_RUN: contextvars.ContextVar[Arms | None] = contextvars.ContextVar("cs_typeless_arms", default=None)


@contextlib.contextmanager
def scope(repo_dir: str) -> Iterator[Arms]:
    """One transform's marks. Whatever ends it early puts the marked files
    back first (an earlier pass's own undo runs after this one), and no error
    leaves it quoting a mark."""
    arms = Arms(repo_dir)
    token = _RUN.set(arms)
    try:
        yield arms
    except BaseException as error:
        arms.restore()
        if arms.types is not None:
            error.args = arms.unmarked(error.args)
            if hasattr(error, "reasons"):
                error.reasons = arms.unmarked(error.reasons)
        raise
    finally:
        _RUN.reset(token)


def current() -> Arms:
    return _RUN.get()


def without_casts(path: str, value: str) -> str | None:
    """The local's ``value`` in ``path`` without the casts this pass wrote in
    it, or ``None`` when it wrote none: they run nothing, so a local nothing
    reads goes as it would without them."""
    arms = current()
    return arms.cast.get(os.path.abspath(path), {}).get(value) if arms is not None else None


def written(path: str) -> list[tuple[str, str, str]]:
    """Each type this pass wrote in ``path``, with the code before and after it
    in the value it is on."""
    arms = current()
    return arms.written.get(os.path.abspath(path), []) if arms is not None else []


def _texts(repo_dir: str) -> Iterator[tuple[str, bytes]]:
    """Every file of the checkout, whatever its type, read from the disk."""
    root = source_index.checkout_root(repo_dir)
    for folder, folders, names in os.walk(root):
        folders[:] = [f for f in folders if f != ".git"]
        for name in names:
            path = os.path.join(folder, name)
            try:
                if os.path.isfile(path):
                    with open(path, "rb") as handle:
                        yield path, handle.read()
            except OSError:
                continue


def _unused_prefix(repo_dir: str) -> str:
    """A prefix for the marks that no file of the checkout holds."""
    held = [data for _, data in _texts(repo_dir) if _PREFIX.encode() in data]
    prefix, number = _PREFIX, 0
    while any(prefix.encode() in data for data in held):
        number += 1
        prefix = f"{_PREFIX}X{number}_"
    return prefix


def left_marked(repo_dir: str, changed: Iterable) -> dict[str, str]:
    """``{path: reason}`` for every file still holding a mark, on disk or in
    what the run is about to write. Asked last, of the files themselves and not
    of the bookkeeping above, so that a mark can never reach a pull request."""
    arms = current()
    if arms is None or arms.types is None:
        return {}
    prefix = arms.prefix
    broken = dict.fromkeys(arms.broken, "the run could not take its own temporary marks out of it to the byte")
    held = {path for path, data in _texts(repo_dir) if prefix.encode() in data}
    held |= {str(s.path) for s in changed if prefix in s.content}
    return {**broken, **dict.fromkeys(held, "the run left one of its own temporary marks in it")}


def _edited(text: str, edits: list[tuple[int, int, bytes]]) -> str:
    data = text.encode("utf-8")
    for start, end, new in sorted(edits, reverse=True):
        data = data[:start] + new + data[end:]
    return data.decode("utf-8")


def _written_marks(arm: _Arm, number: str) -> list[tuple[str, str]]:
    """What marks ``arm``, start and end, each with the customer's text it
    stands for."""
    if arm.kind in ("null", "default"):
        return [(f'"""{number}"""', arm.text)]
    if arm.kind == "new":
        return [(f" {number}", "")]
    if arm.kind in ("lambda", "typed"):
        more = _is_read_as_a_call(arm.text)
        return [(f"({number})(" + "(" * more, ""), (f"/*{number}*/)" + ")" * more, "")]
    return [(f"({number})", "")]


@functools.lru_cache(maxsize=1024)
def _is_read_as_a_call(text: str) -> bool:
    """Whether the grammar takes ``(T)(text)`` for a call: of ``(T)(a * b)``,
    ``a*`` for the type of a pointer. Twice in parentheses it is the cast."""
    if "*" not in text:
        return False
    root = syntax._parse(f"class C {{ object o = (T)({text}); }}", "csharp")
    return not any(n.type == "cast_expression" and n.end_byte - n.start_byte == len(text.encode()) + 5 for n in _walk(root))


def _marking(leaf: Node, arm: _Arm, number: str) -> list[tuple[int, int, bytes]]:
    marks = [new.encode() for new, _ in _written_marks(arm, number)]
    if arm.kind in ("null", "default"):
        return [(leaf.start_byte, leaf.end_byte, marks[0])]
    if arm.kind == "new":
        return [(leaf.start_byte + 3, leaf.start_byte + 3, marks[0])]
    return [(at, at, mark) for at, mark in zip((leaf.start_byte, leaf.end_byte), marks)]


#: What a cast can stand before without parentheses.
_ALONE = ("integer_literal", "real_literal", "string_literal", "character_literal", "boolean_literal", "identifier",
          "member_access_expression", "invocation_expression", "object_creation_expression", *_AROUND)


#: How a plain ``int`` literal is written in another number type.
_SUFFIXES = {"double": ".0", "float": "f", "decimal": "m", "long": "L", "uint": "u", "ulong": "UL"}


def _type_written(node: Node, arm: _Arm, edits: list[tuple[int, int, bytes]]) -> tuple[str, str, str] | None:
    """The type that ``edits`` (:func:`_replacing`) write on the arm ``node``,
    with the rest of it before and after; ``None`` for a literal, which has none."""
    data = _text(node).encode()
    edits = sorted((a - node.start_byte, b - node.start_byte, new) for a, b, new in edits)
    if arm.kind in ("null", "default"):
        return "default(", edits[0][2].decode()[len("default("):-1], ")"
    if edits[0][0] == 0:
        return None
    start, end, new = edits[0]
    after = _edited(data[end:].decode(), [(a - end, b - end, c) for a, b, c in edits[1:]])
    return data[:start].decode(), new.decode(), after


def _as_literal(value: Node, written: str) -> str | None:
    """The plain number ``value`` (in parentheses) as a literal of the type
    ``written``: ``1.0`` for `double`. ``1m`` for `decimal`, which prints the
    digits it was written with."""
    match = re.fullmatch(r"\((-?)(\d+)(?:/\*\w+\*/)?\)", _text(value))
    if match is None or written not in _SUFFIXES or int(match[2]) > 2**24 or match[1] and (int(match[2]) == 0 or written in ("uint", "ulong")):
        return None  # `-0` is no `-0.0`
    return match[1] + match[2] + _SUFFIXES[written]


def _replacing(node: Node, arm: _Arm, number: str, written: str | None) -> list[tuple[int, int, bytes]]:
    """The edits that write the type ``written`` on a kept arm; without one its
    marks stay for :meth:`Arms._restored`."""
    if not written:
        return []
    if arm.kind in ("null", "default"):
        return [(node.start_byte, node.end_byte, f"default({written})".encode())]
    named = node.child_by_field_name("type")
    edits = [(named.start_byte, named.end_byte, written.encode())]
    more = arm.kind in ("lambda", "typed") and _is_read_as_a_call(arm.text)
    end = f"/*{number}*/)".encode() + b")" * more
    if arm.kind in ("lambda", "typed") and node.text.endswith(end):
        value = node.child_by_field_name("value")
        if arm.kind == "typed" and (literal := _as_literal(value, written)) is not None:
            return [(node.start_byte, node.end_byte, literal.encode())]
        alone = not more and arm.kind == "typed" and value.named_children[0].type in _ALONE
        edits.append((node.end_byte - len(end), node.end_byte, b"" if alone else b")"))
        if alone or more:
            edits.append((value.start_byte, value.start_byte + 1, b""))
    return edits


def _moved(span, edits: list[tuple[int, int, bytes]]):
    def at(offset: int) -> int:
        return offset + sum(len(new) - (end - start) for start, end, new in edits if end <= offset and start < offset or end < offset)

    if hasattr(span, "_replace"):
        return span._replace(start=at(span.start), end=at(span.end))
    return (at(span[0]), at(span[1]), *span[2:])


def _candidates(
    root: Node, reads: tuple[str, ...] | None, spans: Iterable
) -> Iterator[tuple[Node, Node, list[Node]]]:
    """``(conditional, arm, its other values)`` for each arm of each conditional or ``switch`` expression whose condition
    reads the flag, through a local or a wrapper too; of every one when ``reads``
    is ``None``."""
    places = [(s[0], s[1]) for s in spans]

    def reading(node: Node, bound: set[str]) -> bool:
        if reads is None or syntax.reads_flag(_text(node), reads) or any(node.start_byte <= a and b <= node.end_byte for a, b in places):
            return True
        return bool(bound) and any(n.type == "identifier" and _text(n) in bound for n in _walk(node))

    nodes = list(_walk(root))
    bound: set[str] = set()
    values = [(n.child_by_field_name("name"), n.named_children[-1]) for n in nodes
              if n.type == "variable_declarator" and len(n.named_children) > 1]
    values += [(n.child_by_field_name("left"), n.child_by_field_name("right")) for n in nodes if n.type == "assignment_expression"]
    while True:
        more = {_text(name) for name, value in values
                if name is not None and name.type == "identifier" and _text(name) not in bound and reading(value, bound)}
        if not more:
            break
        bound |= more
    for node in nodes:
        values = _branches(node)
        if not values or not reading(node.child_by_field_name("condition") or node.named_children[0], bound):
            continue
        for arm in values:
            yield node, arm, [n for n in values if n != arm]


# ---------------------------------------------------------------------------
# The net


def _untyped(source: str) -> Counter[str]:
    """Each typeless value of ``source`` in a place that gives it no type."""
    found: Counter[str] = Counter()
    for node in _walk(syntax._parse(source, "csharp")):
        if node.type == "implicit_array_creation_expression":
            values = [v for c in node.named_children if c.type == "initializer_expression" for v in c.named_children]
            if values and all(typeless_kind(v) for v in values):
                found[_flat(_text(node))] += 1
            continue
        kind = typeless_kind(node)
        if kind is None or node.parent is None or node != _bare(node):
            continue
        outer = _wrapped(node)
        parent = outer.parent
        if parent is None:
            continue
        if parent.type == "variable_declarator" and kind == "lambda":
            continue  # its natural type
        if parent.type in ("variable_declarator", "anonymous_object_creation_expression") and place_of(outer).kind == "untyped" or (
            parent.type in ("member_access_expression", "conditional_access_expression") and parent.named_children[0] == outer
        ) or (
            parent.type in ("is_pattern_expression", "is_expression", "switch_statement", "switch_expression")
            and place_of(outer).kind == "pattern"
        ) or (kind == "conditional" and place_of(outer).kind == "untyped"):
            found[_flat(_text(parent))] += 1
    return found


def refusals(changed: Iterable, deleted) -> dict[str, str]:
    """``{path: reason}`` for each file the run left holding a typeless value
    where nothing gives it a type, and the customer's held none."""
    reasons: dict[str, str] = {}
    for s in changed:
        if not str(s.path).endswith(".cs") or deleted(s):
            continue
        new = _untyped(s.content) - _untyped(s.original_content)
        if new:
            text = next(iter(new))
            line = next((i for i, l in enumerate(s.content.splitlines(), 1) if text in _flat(l)), 0)
            reasons[s.path] = f"line {line}: the rewrite leaves `{text[:80]}`, a value nothing there gives a type"
    return reasons
