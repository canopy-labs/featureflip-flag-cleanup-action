"""What an application does with its flag client and with what that holds.

GrowthBook's ``getFeatures()``, ``getPayload()``, ``getDecryptedPayload()`` and
``getForcedFeatures()`` hand out what the client holds itself: whoever writes
into it sets flags, and so may whoever is given the client.
:mod:`flag_cleanup.ts_other_keys` lets a test of other flags pass only where no
application code does either, so both are followed from where they are taken, as
a whitelist: whatever is not listed here refuses.

* **The client** may have its methods called, be handed to a component or
  function of the SDK, be the key of a ``Map`` or ``WeakMap`` a module keeps to
  itself, and be handed to a plain function, whose parameter is then the client.
* **Its content** may be read where it is taken: compared, gone through, spread
  into a new object, handed to a plain function of the same file, or handed
  back to the client, itself or in an object written out there. A plain
  function may return it, itself or as ``{...content}``: its calls then give
  content too, and it may be used in no other way.
* **An object holding content** may bring in no features of its own
  (:meth:`Flow._holds`).

A plain function is ``function f`` or ``const f = () =>`` at the top of a
module, never written again and called by its name. Objects, classes, methods
and modules taken whole are never followed.

Content has a kind: ``payload`` (its ``dateUpdated`` is a string), ``entries``
(the ``[name, value]`` pairs ``Object.entries`` makes), ``entry`` (one of them,
whose first part is a string) or ``value``. A string holds nothing that could
be written into, so it is not followed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from tree_sitter import Node

from flag_cleanup import cross_file_keys, mock_stubs, ts_scope
from flag_cleanup import ts_other_keys as other
from flag_cleanup import wrapper_ts as wt
from flag_cleanup.ts_scope import text as _text

_Use = tuple[Node, ts_scope.File, str]
_Home = tuple[str, str]
CLIENT = "client"
_KINDS = ("payload", "entries", "entry", "value")

#: Global functions that only read what they are given.
_READERS = re.compile(
    r"(?:Object\.(?:keys|is|hasOwn)|JSON\.stringify|Boolean|String|Number|parseInt|parseFloat|isNaN|Date\.parse"
    r"|Number\.\w+|Array\.isArray)\Z"
)
#: Methods that answer with a string, a number, a boolean or the names.
_PLAIN = frozenset(
    {
        "has", "hasOwnProperty", "toString", "startsWith", "endsWith", "includes", "indexOf", "join", "keys", "split",
        "trim", "toLowerCase", "toUpperCase", "localeCompare",
    }
)
#: Methods that go through what they are called on, and whether they answer
#: with one part of it, with several, or with what the callback does.
_VISITS = {"forEach": "", "some": "", "every": "", "findIndex": "", "find": "one", "findLast": "one", "filter": "all", "map": "own"}
_TESTED = frozenset(
    {
        "expression_statement", "if_statement", "while_statement", "do_statement", "for_statement", "switch_statement",
        "switch_case", "unary_expression", "computed_property_name",
    }
)
_LOGICAL = frozenset({"&&", "||", "??"})
#: The methods of a map that ask it by key.
_KEYED = frozenset({"get", "set", "has", "delete"})
#: The client's setters that take content back in an object.
_TAKE_BACK = frozenset({"setPayload", "setFeatures", "initSync", "init"})
#: What the SDK gives the client by: a hook, and the context it reads.
_GIVES = frozenset({"useGrowthBook", "GrowthBookContext"})
#: What sets a flag inside a payload or a feature.
_SETTING = frozenset({"payload", "features", "defaultValue", "rules", "force", "encryptedFeatures"})
_NAMES = frozenset(
    {"identifier", "property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"}
)
#: What hands names of another module on (one the file imports, where it names
#: none), and what takes a module whole.
_HANDS_ON = re.compile(r"(?<![\w$])export\s*(?:(\*)(\s*as\s+[\w$]+)?|\{([^}]*)\})(?:\s*from\s*['\"]([^'\"\n]+))?")
_WHOLE = re.compile(
    r"(?:\*\s*as\s+[\w$]+\s*from\s*"
    r"|(?<![\w$])(?:require|import|requireActual|importActual)\s*(?:<[^()]*(?:\([^()]*\)[^()]*)?>)?\s*\(\s*)['\"`]([^'\"`\n]+)"
)
_LIMIT = 2000


def _element(kind: str) -> str:
    """The kind of what going through a value of ``kind`` gives."""
    return "entry" if kind == "entries" else "value"


def _at(pattern: Node) -> list[tuple[int, Node]]:
    """The parts of an array pattern with their places, holes counted."""
    found, place = [], 0
    for child in pattern.children:
        if child.type == ",":
            place += 1
        elif child.is_named and child.type != "comment":
            found.append((place, child))
    return found


def _outer(node: Node) -> Node:
    """``node`` with the parentheses, casts and ``await`` around it."""
    while node.parent is not None and (node.parent.type in wt._TRANSPARENT or node.parent.type == "await_expression"):
        node = node.parent
    return node


def _same(one: Node | None, two: Node | None) -> bool:
    one, two = other._bare(one), other._bare(two)
    return one is not None and two is not None and one.type == "identifier" and _text(one) == _text(two)


def _called(function: Node) -> Node | None:
    """The call of ``function``, if it is called where it stands."""
    outer = _outer(function)
    call = outer.parent
    return call if call is not None and call.type == "call_expression" and call.child_by_field_name("function") == outer else None


def _asked(node: Node, parent: Node) -> bool:
    """Whether only it is asked whether there is a ``node``."""
    if parent.type == "binary_expression":
        return parent.child_by_field_name("left") == node and _text(parent.child_by_field_name("operator") or parent) == "&&"
    return (parent.type in ("if_statement", "ternary_expression") and parent.child_by_field_name("condition") == node) or (
        parent.type == "unary_expression" and _text(parent).startswith("!")
    )


def _visited(function: Node) -> str | None:
    """What the method answers with that is given ``function`` to go through
    something (:data:`_VISITS`); ``None`` for any other function."""
    outer = _outer(function)
    call = outer.parent.parent if outer.parent is not None and outer.parent.type == "arguments" else None
    if call is None or call.type != "call_expression" or other._entries(outer.parent)[0] != outer:  # type: ignore[arg-type]
        return None
    return _VISITS.get(other._property(other._bare(call.child_by_field_name("function"))) or "")


def _spread(arguments: Node) -> bool:
    return any(a.type == "spread_element" for a in other._entries(arguments))


def _label(entry: Node) -> str | None:
    """The member an entry of an object pattern takes."""
    if entry.type == "object_assignment_pattern":
        entry = entry.child_by_field_name("left") or entry
    if entry.type != "pair_pattern":
        return _text(entry) if entry.type == "shorthand_property_identifier_pattern" else None
    return other._label(entry)


class Flow:
    """Follows the client and its content for one :class:`ts_other_keys.Judge`."""

    def __init__(self, judge: other.Judge) -> None:
        self.on = judge
        self._seen: set[tuple[str, int, int, str]] = set()
        #: What refused: nothing followed after it says anything.
        self._failed: other._Unproven | None = None
        #: By file and name: the uses that mean each binding of it.
        self._meaning: dict[tuple[str, str], dict[int, list[Node]]] = {}
        #: By file: what :meth:`_mentions` found there.
        self._words: dict[str, dict[str, list[Node]]] = {}
        #: The functions that return content, each with the modules that have it.
        self.functions: dict[_Home, set[str]] = {}
        #: The callbacks content is gone through with, whose answer is only tested.
        self._testing: set[tuple[str, int]] = set()
        #: What has to turn out to be the client, or content.
        self._owed: list[tuple[Node, ts_scope.File, tuple[str, ...]]] = []
        texts = [(p, judge.texts[p]) for p in judge.every if p in judge.texts]
        self._links = [(p, m) for p, text in texts if "export" in text for m in _HANDS_ON.finditer(text)]
        self._whole = {p: specs for p, text in texts if (specs := set(_WHOLE.findall(text)))}

    @staticmethod
    def _unknown(node: Node, file: ts_scope.File) -> other._Unproven:
        name = file.path.rpartition("/")[2]
        return other._Unproven(node, f"{name} may change flags through the client it hands on, or through what that holds")

    # --- where the client is ---------------------------------------------------

    def clients(self) -> None:
        """Follow the client from every place where the application has it."""
        for path, name in sorted(self.on.clients):
            home = self.on._file(path)
            modules = self._modules((path, name), renamed=True)
            self._never_whole(modules)
            if other._default_export(home, name):
                raise self._unknown(home.root, home)
            for file in self._spelling({n for names in modules.values() for n in names}):
                taken = {name} if file.path == path else {
                    i.local for i in file.imports if not i.type_only and i.specifier
                    and any(i.imported in modules.get(m, ()) for m in self._targets(file.path, i.specifier))
                }
                for bound in (b for local in taken for b in other._bindings(file, local)):
                    if ts_scope._in_import(bound) or (file.path == path and other._at_top(bound)):
                        self.follow(*((use, file, CLIENT) for use in self._named(bound, file) if not other._binds(use)))
        for path, name in sorted(self.on.makers):
            file = self.on._file(path)
            function = other._function(file, name)
            for made in map(other._bare, (other._returns(function) or ()) if function is not None else ()):
                bound = file.binding_of(made) if made is not None and made.type == "identifier" else None
                for use in self._named(bound, file) if bound is not None else ():
                    if (_outer(use).parent or use).type != "return_statement" or other._around(use, other._SCOPES) != function:
                        self.follow((use, file, CLIENT))
        for file in self._spelling(set(_GIVES)):
            if any(sdk in self.on.texts[file.path] for sdk in other.SDK):
                self.follow(*((call, file, CLIENT) for call in self._hooked(file)))

    def _hooked(self, file: ts_scope.File) -> Iterator[Node]:
        """The calls of the SDK's hook that gives the client. Whatever else
        gives it, or the hook used in another way, refuses."""
        local = {i.local for i in file.imports if i.specifier in other.SDK and i.imported in _GIVES}
        for name in sorted(local | set(_GIVES)):
            for node in self._mentions(file).get(name, ()):
                call = _called(node) if node.type == "identifier" else None
                if call is not None and self._of_sdk(node, file, "useGrowthBook"):
                    yield call
                elif not wt._in_type(node) and not ts_scope._in_import(node):
                    raise self._unknown(node, file)

    def given(self, function: Node, place: int, file: ts_scope.File) -> None:
        """Follow the client a test hands to ``function``."""
        found = self._function(function, file)
        if found is None:
            raise other._Unproven(function, "it hands the client on")
        self.follow(*self._parameter(found[0], place, found[1], CLIENT))
        self.settle()

    def _spelling(self, names: set[str]) -> Iterator[ts_scope.File]:
        """The application's files that spell one of ``names``."""
        word = re.compile(rf"(?<![\w$])(?:{'|'.join(map(re.escape, sorted(names)))})(?![\w$])")
        for path in self.on.every:
            if word.search(self.on.texts.get(path, "")) and self._ours(path):
                yield self.on._file(path)

    def _ours(self, path: str) -> bool:
        return "/__mocks__/" not in path and not self.on.test_code(path)

    # --- modules -----------------------------------------------------------------

    def _targets(self, path: str, spec: str) -> list[str]:
        target = self.on.load(path, spec)
        return [target] if target else self.on.variants(path, spec) if target is None else []

    def _modules(self, home: _Home, renamed: bool = False) -> dict[str, set[str]]:
        """The modules another one can take ``home`` from, and by which names."""
        found = {home[0]: {home[1]}}
        file = self.on._file(home[0])
        for use in other._every_name(file).get(home[1], ()):
            alias = use.parent.child_by_field_name("alias") if use.parent is not None and use.parent.type == "export_specifier" else None
            if alias is not None and alias != use:
                if not renamed:
                    raise self._unknown(use, file)
                found[home[0]].add(_text(alias))
        size = 0
        while size != (size := sum(map(len, found.values()))):
            for path, link in self._links:
                if link[4]:
                    names = {n for m in self._targets(path, link[4]) for n in found.get(m, ())}
                elif any(n in self.on.texts[path] for kept in found.values() for n in kept):
                    names = {
                        i.local for i in self.on._file(path).imports
                        if i.specifier and any(i.imported in found.get(m, ()) for m in self._targets(path, i.specifier))
                    }
                else:
                    continue
                if link[1]:
                    new, alias = names, bool(link[2])
                else:
                    pairs = [p for part in link[3].split(",") if (p := part.split()) and p[0] in names]
                    new, alias = {p[-1] for p in pairs}, any(p[-1] == "default" or (p[-1] != p[0] and not renamed) for p in pairs)
                if new and alias:
                    raise self._unknown(self.on._file(path).root, self.on._file(path))
                if new:
                    found.setdefault(path, set()).update(new)
        return found

    def _never_whole(self, modules: dict[str, set[str]]) -> None:
        for path in self._whole:
            if self.takes_whole(path, set(modules)) and self._ours(path):
                raise self._unknown(self.on._file(path).root, self.on._file(path))

    def takes_whole(self, path: str, modules: set[str]) -> bool:
        """Whether a file takes one of ``modules`` as an object."""
        specs = {s for s in self._whole.get(path, ()) if modules.intersection(self._targets(path, s))}
        return bool(specs) and any(
            node.type in ("string", "template_string") and _text(node)[1:-1] in specs and not wt._in_type(node) and node.parent is not None
            and (
                node.parent.type == "import_require_clause"
                or (node.parent.type == "arguments" and not self._mocks(node.parent.parent))
                or any(n.type == "namespace_import" for n in cross_file_keys.walk(node.parent) if node.parent.type == "import_statement")
            )
            for node in cross_file_keys.walk(self.on._file(path).root)
        )

    @staticmethod
    def _mocks(call: Node | None) -> bool:
        """Whether a module is only named, to be mocked."""
        name = other._property(call.child_by_field_name("function")) if call is not None else None
        return name in ("mock", "doMock", "unstable_mockModule") or name in other._UNMOCKS

    # --- following -----------------------------------------------------------------

    def follow(self, *uses: _Use) -> None:
        if self._failed is not None:
            raise self._failed
        try:
            self._follow(list(uses))
        except other._Unproven as why:
            self._failed = why
            raise

    def _follow(self, todo: list[_Use]) -> None:
        steps, limit = 0, _LIMIT + len(todo)
        while todo:
            node, file, kind = todo.pop()
            node = _outer(node)
            place = (file.path, node.start_byte, node.end_byte, kind)
            if place in self._seen:
                continue
            self._seen.add(place)
            steps += 1
            if node.parent is None or steps > limit:
                raise self._unknown(node, file)
            if kind == CLIENT:
                todo += self._client(node, node.parent, file)
            else:
                todo += self._content(node, node.parent, file, kind)

    def settle(self) -> None:
        """What had to be the client, or content, has been followed as that,
        and flags are set from content only as it is: its names, or a copy
        made of it, could turn every flag on."""
        for node, file, kinds in self._owed:
            node = _outer(node)
            if not any((file.path, node.start_byte, node.end_byte, kind) in self._seen for kind in kinds):
                raise self._unknown(node, file)
        self._owed.clear()
        for node, file, way in self.on.set_from:
            if self._is_content(node, file) and way is not True and (way is False or not self._is_content(way, file)):
                raise self._unknown(node, file)

    def _is_content(self, node: Node, file: ts_scope.File) -> bool:
        node = _outer(node)
        return any((file.path, node.start_byte, node.end_byte, kind) in self._seen for kind in _KINDS)

    def _client(self, node: Node, parent: Node, file: ts_scope.File) -> list[_Use]:
        if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node:
            name, call = other._property(parent), _called(parent)
            if name not in (None, "valueOf") and call is not None:
                if name in other._SETTERS or (name == "init" and other._init_sets(mock_stubs.ts_arguments(call))):
                    self.on._site(call, file, set())
                payload = name in ("getPayload", "getDecryptedPayload")
                return [(call, file, "payload" if payload else "value")] if name in other._HELD else []
            binding = _outer(parent).parent
            bound = _called(binding) if other._property(binding) == "bind" and name in other._READS and binding is not None else None
            if bound is not None and len(given := mock_stubs.ts_arguments(bound)) == 1 and _same(given[0], node):
                return []
        elif _asked(node, parent):
            return []
        elif parent.type == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
            function = other._bare(parent.parent.child_by_field_name("function"))
            place, method = other._entries(parent).index(node), other._property(function)
            owner = other._bare(function.child_by_field_name("object")) if function is not None and method is not None else None
            if (
                self._of_sdk(function, file)
                or (method == "bind" and owner is not None and _same(owner.child_by_field_name("object"), node))
                or (method in _KEYED and place == 0 and self._keeps_keys(owner, file))
            ):
                return []
            found = self._function(function, file)
            if found is not None and not _spread(parent):
                return self._parameter(found[0], place, found[1], CLIENT)
        elif parent.type == "jsx_expression" and parent.parent is not None and parent.parent.type == "jsx_attribute":
            element = parent.parent.parent
            if element is not None and self._of_sdk(element.child_by_field_name("name"), file):
                return []
        elif parent.type == "variable_declarator" and other._bare(node).type == "call_expression" and other._is_const(parent):  # type: ignore[union-attr]
            name_node = parent.child_by_field_name("name")
            if name_node is not None and name_node.type == "identifier" and not other._at_top(name_node):
                return [(use, file, CLIENT) for use in self._named(name_node, file)]
        raise self._unknown(node, file)

    def _of_sdk(self, name: Node | None, file: ts_scope.File, wanted: str | None = None) -> bool:
        """Whether ``name`` is taken from the SDK."""
        imported = other._import(file, _text(name)) if name is not None and name.type == "identifier" else None
        return imported is not None and imported.specifier in other.SDK and wanted in (None, imported.imported)

    def _keeps_keys(self, name: Node | None, file: ts_scope.File) -> bool:
        """Whether ``name`` is a map of the module's own, only asked by key."""
        declarator = other._const(file, _text(name)) if name is not None and name.type == "identifier" else None
        value = other._bare(declarator.child_by_field_name("value")) if declarator is not None else None
        bound = declarator.child_by_field_name("name") if declarator is not None else None
        if value is None or value.type != "new_expression" or bound is None or not other._at_top(bound):
            return False
        made = _text(value.child_by_field_name("constructor") or value)
        return (
            made in ("Map", "WeakMap") and not other._bindings(file, made)
            and other._around(bound, frozenset({"export_statement"})) is None
            and all(
                use.parent is not None and other._property(use.parent) in _KEYED and _called(use.parent) is not None
                for use in self._named(bound, file)
            )
        )

    def _content(self, node: Node, parent: Node, file: ts_scope.File, kind: str) -> list[_Use]:
        kept = parent.type
        operators = {c.type for c in parent.children}
        if wt._write_target(parent) == node:
            raise self._unknown(node, file)
        if kept in ("member_expression", "subscript_expression"):
            return self._member(node, parent, file, kind)
        if kept in _TESTED:
            return []
        if kept == "binary_expression":
            return [(parent, file, kind)] if operators & _LOGICAL else []
        if kept == "ternary_expression":
            return [] if parent.child_by_field_name("condition") == node else [(parent, file, kind)]
        if kept == "template_substitution" and parent.parent is not None and (
            parent.parent.parent is not None and parent.parent.parent.type != "call_expression"  # a tag function takes it
        ):
            return []
        if kept == "variable_declarator":
            return self._bound(parent.child_by_field_name("name"), file, kind)
        if kept in ("assignment_expression", "augmented_assignment_expression"):
            return [*self._bound(other._bare(parent.child_by_field_name("left")), file, kind), (parent, file, kind)]
        if kept == "for_in_statement":
            return [] if "in" in operators else self._bound(parent.child_by_field_name("left"), file, _element(kind))
        if kept in ("return_statement", "arrow_function"):
            return self._returned(node, parent if kept == "arrow_function" else other._around(parent, other._SCOPES), file, kind)
        if kept in ("spread_element", "pair") and parent.parent is not None and parent.parent.type == "object":
            return self._holds(node, parent.parent, file, kept == "spread_element")
        if kept == "object":
            return self._holds(node, parent, file, False)
        if kept == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
            return self._argument(node, parent, parent.parent, file, kind)
        raise self._unknown(node, file)

    def _holds(self, node: Node, made: Node, file: ts_scope.File, spread: bool) -> list[_Use]:
        """The uses of an object that ``node`` is spread into, or a member of.
        A member only where the object goes straight back to the client, or is
        returned at once beside a spread of the same content. Nothing beside
        the content may bring in features: no name worked out, no other
        spread but a parameter's (:meth:`Judge._site` asks its callers), and
        what sets a flag only as content itself."""
        whole = _outer(made)
        back = self._goes_back(whole, file)
        returned = whole.parent is not None and whole.parent.type in ("return_statement", "arrow_function")
        spreads = [other._first(e) for e in other._entries(made) if e.type == "spread_element"]
        root = other._root(node if node.type != "binary_expression" else node.child_by_field_name("left"))
        beside = returned and any(_same(s, root) for s in spreads)
        if not spread and (not (back or beside) or (other._bare(node) or node).type == "object"):
            raise self._unknown(node, file)
        for one in spreads:
            if one is not None and not (back and self._is_parameter(one, file)):
                self._owed.append((one, file, _KINDS))
        for entry in other._entries(made):
            if entry.type == "spread_element":
                continue
            name = other._label(entry)
            value = other._bare(entry.child_by_field_name("value")) if entry.type == "pair" else entry
            if name is None or value is None:
                raise self._unknown(entry, file)
            if name in _SETTING:
                taken = other._property(value)
                if (
                    (value.type not in ("identifier", "shorthand_property_identifier", "call_expression") and taken != name)
                    or (not back and (taken != name or not any(_same(s, other._root(value)) for s in spreads)))
                ):
                    raise self._unknown(entry, file)
                self._owed.append((value, file, _KINDS))
        return [(made, file, "value")] if spread and not back else []

    def _goes_back(self, whole: Node, file: ts_scope.File) -> bool:
        """Whether an object is written out as what the client's own setter,
        or a new client, is given."""
        call = whole.parent.parent if whole.parent is not None and whole.parent.type == "arguments" else None
        if call is None or len(mock_stubs.ts_arguments(call)) == 0 or other._entries(whole.parent)[0] != whole:  # type: ignore[arg-type]
            return False
        if call.type == "new_expression":
            return self.on.sdk_class(call.child_by_field_name("constructor"), file)
        function = other._bare(call.child_by_field_name("function"))
        owner = function.child_by_field_name("object") if function is not None and other._property(function) in _TAKE_BACK else None
        if owner is not None:
            self._owed.append((owner, file, (CLIENT,)))
        return owner is not None

    @staticmethod
    def _is_parameter(node: Node, file: ts_scope.File) -> bool:
        bound = other._meant(node, other._bindings(file, _text(node))) if node.type == "identifier" else []
        holder = other._around(bound[0], frozenset({"formal_parameters", "statement_block"})) if len(bound) == 1 else None
        return holder is not None and holder.type == "formal_parameters"

    def _member(self, node: Node, member: Node, file: ts_scope.File, kind: str) -> list[_Use]:
        if member.child_by_field_name("object") != node:
            return []  # it is the name another value is asked for
        name = other._property(member)
        if (call := _called(member)) is not None:
            return self._method(call, name, file, kind)
        outer = _outer(member)
        index = member.child_by_field_name("index")
        if (outer.parent is None or wt._write_target(outer.parent) != outer) and (
            (kind == "payload" and name == "dateUpdated") or (kind == "entries" and name == "length")
            or (kind == "entry" and index is not None and _text(index) == "0")
        ):
            return []
        return [(member, file, "entry" if kind == "entries" else "value")]

    def _method(self, call: Node, name: str | None, file: ts_scope.File, kind: str) -> list[_Use]:
        arguments = mock_stubs.ts_arguments(call)
        if name in _PLAIN:
            return []
        if name in ("get", "at"):
            return [(call, file, _element(kind))]
        if name in ("values", "entries") and not arguments:
            return [(call, file, "value" if name == "values" else "entries")]
        if name == "slice":
            return [(call, file, kind)]
        function = other._bare(arguments[0]) if arguments and name in _VISITS else None
        if function is None or function.type not in other._FUNCTIONS:
            raise self._unknown(call, file)
        uses = self._parameter(function, 0, file, _element(kind)) + self._parameter(function, 2, file, kind)
        answer = _VISITS[name or ""]
        if answer != "own":
            self._testing.add((file.path, function.start_byte))
        return [*uses, (call, file, _element(kind) if answer == "one" else kind)] if answer in ("one", "all") else uses

    def _argument(self, node: Node, arguments: Node, call: Node, file: ts_scope.File, kind: str) -> list[_Use]:
        given = other._entries(arguments)
        function = other._bare(call.child_by_field_name("function"))
        if function is not None and other._property(function) in other._SETS:
            self._owed.append((function.child_by_field_name("object") or function, file, (CLIENT,)))
            return []  # what the client held already
        callee = mock_stubs.ts_callee(call)
        root = other._root(function)
        if root is not None and root.type == "identifier" and not other._bindings(file, _text(root)):
            if _READERS.match(callee) and (callee != "JSON.stringify" or len(given) == 1 or _text(given[1]) in ("null", "undefined")):
                return []
            if callee in ("Object.values", "Object.entries"):
                return [(call, file, "entries" if callee == "Object.entries" else "value")]
        found = self._function(function, file)
        if found is None or found[1].path != file.path or _spread(arguments):
            raise self._unknown(node, file)
        return self._parameter(found[0], given.index(node), file, kind)

    def _function(self, name: Node | None, file: ts_scope.File) -> tuple[Node, ts_scope.File] | None:
        """The plain function that ``name`` means, and its file."""
        home = self.on.home(_text(name), file) if name is not None and name.type == "identifier" else None
        function = other._function(home[0], home[1]) if home is not None else None
        return (function, home[0]) if function is not None and home is not None else None

    def _parameter(self, function: Node, place: int, file: ts_scope.File, kind: str) -> list[_Use]:
        """The uses of what a function takes at ``place``."""
        if function.type != "arrow_function" and re.search(r"(?<![\w$.])arguments(?![\w$])", _text(function)):
            raise self._unknown(function, file)
        single = function.child_by_field_name("parameter")
        listed = function.child_by_field_name("parameters")
        patterns = [single] if single is not None else [
            p.child_by_field_name("pattern") or p for p in (other._entries(listed) if listed is not None else ())
        ]
        patterns = [p for p in patterns if p.type != "this"]
        if patterns and patterns[-1].type == "rest_pattern" and place >= len(patterns) - 1:
            raise self._unknown(function, file)
        if place >= len(patterns):
            return []
        if kind != CLIENT:
            return self._bound(patterns[place], file, kind)
        if patterns[place].type != "identifier":
            raise self._unknown(function, file)
        return [(use, file, CLIENT) for use in self._named(patterns[place], file)]

    def _bound(self, pattern: Node | None, file: ts_scope.File, kind: str) -> list[_Use]:
        """The uses of every name ``pattern`` keeps a part of the value in."""
        if pattern is None:
            return []
        if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
            return self._uses(pattern, file, kind)
        if pattern.type in ("assignment_pattern", "object_assignment_pattern"):
            return self._bound(pattern.child_by_field_name("left"), file, kind)
        if pattern.type == "rest_pattern":
            return self._bound(other._first(pattern), file, "value")
        if pattern.type == "array_pattern":
            return [
                use for place, part in _at(pattern) if kind != "entry" or place or part.type == "rest_pattern"
                for use in self._bound(part, file, _element(kind))
            ]
        if pattern.type != "object_pattern":
            raise self._unknown(pattern, file)
        return [
            use for entry in other._entries(pattern) if kind != "payload" or _label(entry) != "dateUpdated"
            for use in self._bound(entry.child_by_field_name("value") if entry.type == "pair_pattern" else entry, file, "value")
        ]

    def _named(self, name: Node, file: ts_scope.File) -> list[Node]:
        """Every other node that means the variable or function ``name`` binds.
        Which binding each use of a name means is worked out once per name."""
        word = _text(name)
        bound = other._bindings(file, word)
        if name not in bound:
            raise self._unknown(name, file)
        if (file.path, word) not in self._meaning:
            binds = {n.id for n in bound}
            meaning: dict[int, list[Node]] = {}
            for use in other._every_name(file).get(word, ()):
                if use.id not in binds and not wt._in_type(use):
                    for one in other._meant(use, bound):
                        meaning.setdefault(one.id, []).append(use)
            self._meaning[file.path, word] = meaning
        found = {
            use.id: use for one in (name, *other._meant(name, bound)) for use in self._meaning[file.path, word].get(one.id, ())
        }
        return [use for use in found.values() if use != name]

    def _uses(self, name: Node, file: ts_scope.File, kind: str) -> list[_Use]:
        """The uses of a variable that keeps content: one of the function that
        got it, used there or while that goes through something."""
        function = other._around(name, other._SCOPES)
        if function is None or any(
            other._around(n, other._SCOPES) != function for n in other._meant(name, other._bindings(file, _text(name)))
        ):
            raise self._unknown(name, file)
        found = self._named(name, file)
        for use in found:
            around = other._around(use, other._SCOPES)
            while around is not None and around != function:
                if _visited(around) is None:
                    raise self._unknown(use, file)
                around = other._around(around, other._SCOPES)
        return [(use, file, kind) for use in found]

    # --- what returns content ----------------------------------------------------

    def _returned(self, node: Node, function: Node | None, file: ts_scope.File, kind: str) -> list[_Use]:
        """The calls of a plain function that returns content."""
        if function is None:
            raise self._unknown(node, file)
        if (file.path, function.start_byte) in self._testing:
            return []
        declared = function if function.type == "function_declaration" else _outer(function).parent
        name = declared.child_by_field_name("name") if declared is not None else None
        if (
            name is None or name.type != "identifier" or not other._at_top(name)
            or other._function(file, _text(name)) != function or any(c.type == "async" for c in function.children)
        ):
            raise self._unknown(node, file)
        home = (file.path, _text(name))
        if home not in self.functions:
            if other._default_export(file, home[1]):
                raise self._unknown(node, file)
            modules = self._modules(home)
            self._never_whole(modules)
            self.functions[home] = set(modules)
        return [(call, reader, kind) for reader in self._spelling({home[1]}) for call in self.calls(home, reader)]

    def calls(self, home: _Home, file: ts_scope.File) -> list[Node]:
        """The calls, in ``file``, of a function that returns content. Any
        other mention of it refuses."""
        name = home[1]
        if file.path != home[0] and not any(
            i.imported == name and i.specifier and (
                self.functions[home].intersection(self._targets(file.path, i.specifier))
                or (self.on.load(file.path, i.specifier) is None and not self.on.outside(file.path, i.specifier))
            )
            for i in file.imports
        ):
            return []
        found = []
        for node in self._mentions(file).get(name, ()):
            parent = node.parent
            if parent is None or wt._in_type(node):
                continue
            if node.type == "identifier" and (call := _called(node)) is not None:
                found.append(call)
            elif not (
                (parent.type in ("import_specifier", "export_specifier") and parent.child_by_field_name("alias") is None)
                or (file.path == home[0] and parent.child_by_field_name("name") == node and other._at_top(node))
                or (name in other._HELD and other._property(parent) == name and _called(parent) is not None)
            ):
                raise self._unknown(node, file)
        return found

    def _mentions(self, file: ts_scope.File) -> dict[str, list[Node]]:
        """Every name in ``file``, and every string a member is asked for by."""
        if file.path not in self._words:
            words = self._words[file.path] = {}
            for node in cross_file_keys.walk(file.root):
                if node.type in _NAMES:
                    words.setdefault(_text(node), []).append(node)
                elif node.type == "string" and node.parent is not None and node.parent.type == "subscript_expression":
                    words.setdefault(_text(node)[1:-1], []).append(node)
        return self._words[file.path]
