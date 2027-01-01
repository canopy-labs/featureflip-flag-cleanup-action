"""Python profile for keyless wrappers (see :mod:`flag_cleanup.wrapper_inline`).

A wrapper is a module-level function, or a method of a module-level class
(an instance method, a ``@staticmethod``, a ``@classmethod`` or a
``@property``), whose whole body is ``return <read>``, after an optional
docstring and locals that only feed the read's arguments. The read is one ``rules/python.toml`` folds in this run:
``variation(key, ctx, <bool literal>)`` (or ``default=<bool literal>``),
``get_boolean_value(key, ...)`` or a named accessor, with the key as a
literal, a same-file constant where Gate 2 let the const rules run, or a
constant of another file the cross-file resolution proved. Any other
decorator, ``async def`` and a parameter default that calls something make
it no wrapper: a decorator can change what the function returns.

**The mark carries the value.** A proven call (``flags.new_checkout(u)``, or a
property read ``self.enabled``) is replaced whole by
``<sentinel>(True)`` -- the sentinel is the marker of
:mod:`flag_cleanup.python_fold`, and ``python.toml``'s marker rule folds it
inside the cascade. Its arguments go with it, so a call whose arguments do
work is refused.

Python has no static types, so a call is proven only through a receiver the
file itself ties to the wrapper, and only where every token spelling that
receiver is one this module models (the same completeness rule the bound-read
inliner relies on):

* a function called bare in its own module, or in a module that imports it
  with ``from <its module> import name`` at the top level, or called as
  ``mod.name(...)`` through a top-level ``import <its module> [as mod]`` or
  ``from <package> import mod``, resolved like the cross-file key constants
  (:func:`flag_cleanup.cross_file_python_proofs._bindings`);
* a method called as ``self.name(...)`` (or ``cls.name(...)`` for a static or
  class method) inside a method of the owner class itself, or as
  ``Owner.name(...)`` for a static or class method, with ``Owner`` the class
  or a top-level ``from <its module> import Owner``.

A file that names ``globals``, ``vars``, ``locals``, ``exec``, ``eval``,
``__dict__`` or ``__getattribute__`` proves nothing. A test double --
``patch("pkg.mod.name")``, ``patch.object(obj, "name")``,
``MagicMock(name=...)``, ``m.name.return_value = ...``, or a mock of the
owner class for a method -- refuses the whole wrapper (``test-double``), unless
:mod:`flag_cleanup.python_patches` resolves every one.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys, key_const, mock_stubs, python_declared_key, python_locals, source_bytes, syntax
from flag_cleanup import wrapper_inline as wi

logger = logging.getLogger(__name__)

EXTENSIONS = (".py",)
#: Literal text only: an f-string's interpolation holds reads, not a name.
_STRINGS = frozenset({"string_content"})
_VARIATION = "variation"
_GET_BOOLEAN = "get_boolean_value"
#: Decorators that leave a method one this module can prove calls of.
_KINDS = {"staticmethod": "method", "classmethod": "method", "property": "property"}
_INERT = frozenset(_KINDS)
#: Names through which a file reaches a namespace without spelling a name.
_OPAQUE = re.compile(r"\b(?:globals|vars|locals|exec|eval|__dict__|__getattribute__|__builtins__)\b")
#: Callees whose arguments describe a double rather than call anything.
_MOCK_CALLEES = frozenset(
    {
        "patch", "object", "multiple", "dict", "spy", "create_autospec",
        "Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock", "PropertyMock",
    }
)
#: Calls that set or delete an attribute named by a string: a test's double
#: in a file with mock words, another declaration anywhere else.
_REBINDERS = frozenset({"setattr", "delattr", "__setattr__", "__delattr__"})
#: Class decorators that leave every method where the class put it.
_INERT_CLASS_DECORATORS = re.compile(
    r"(?:dataclasses\.)?dataclass(?:\(.*\))?|(?:typing\.)?final|(?:functools\.)?total_ordering", re.DOTALL
)
#: An attribute of a mock that configures or inspects it.
_MOCK_ATTRIBUTES = re.compile(
    r"return_value|side_effect|called|call_count|call_args|call_args_list|mock_calls|assert_\w+|reset_mock"
)
#: Positions where an attribute is written or deleted, not read.
_TARGETS = ("assignment", "augmented_assignment")
_PATTERNS = ("pattern_list", "tuple_pattern", "list_pattern", "as_pattern_target", "delete_statement")


def parse(source: str) -> Node:
    return syntax._parse(source, "python")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _read(path: str) -> str | None:
    from flag_cleanup import mock_stubs

    try:
        return mock_stubs._read_exact(path)
    except (OSError, UnicodeDecodeError):
        return None


def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")


def _named(node: Node | None) -> list[Node]:
    return [] if node is None else [c for c in node.named_children if c.type != "comment"]


def _plain_string(node: Node) -> str | None:
    """The text of a string with no interpolation, as the seed rules read it."""
    if node.type != "string":
        return None
    parts = [c for c in node.named_children if c.type not in ("string_start", "string_end")]
    return _text(parts[0]) if len(parts) == 1 and parts[0].type == "string_content" else None


def _callee_name(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "attribute":
        function = function.child_by_field_name("attribute")
    return _text(function) if function is not None and function.type == "identifier" else None


# --- Discovery ------------------------------------------------------------------


def read_test(
    path: str,
    source: str,
    flag_key: str,
    accessors: tuple[str, ...],
    const_ok: bool,
    external: Iterable[str],
    *,
    loose: bool = False,
) -> Callable[[Node], bool]:
    """Whether a ``call`` is a read of ``flag_key`` this run folds, in the
    shapes ``python.toml`` and its accessor and constant rules match.
    ``loose`` accepts any name as the key, for widening the undo snapshot."""
    root = parse(source)
    consts = (
        {c.name for c in key_const.key_consts(root, source.encode("utf-8"), "python", flag_key)}
        if const_ok
        else set()
    )
    texts = {" ".join(t.split()) for t in external}

    def is_key(node: Node) -> bool:
        if _plain_string(node) == flag_key:
            return True
        if node.type not in ("identifier", "attribute"):
            return False
        return loose or (node.type == "identifier" and _text(node) in consts) or " ".join(_text(node).split()) in texts

    def is_read(node: Node) -> bool:
        if node.type != "call":
            return False
        args = _named(node.child_by_field_name("arguments"))
        name = _callee_name(node)
        if not args or args[0].type == "keyword_argument" or not is_key(args[0]):
            return False
        if name == _VARIATION:
            if len(args) >= 3 and args[1].type != "keyword_argument" and args[2].type in ("true", "false"):
                return True
            return any(
                a.type == "keyword_argument"
                and _text(a.child_by_field_name("name")) == "default"
                and a.child_by_field_name("value").type in ("true", "false")
                for a in args[1:]
            )
        return name == _GET_BOOLEAN or name in accessors

    # A loose test is the undo snapshot's superset, judged before the real
    # one: `discover` stays quiet under it so each verdict is logged once.
    is_read.loose = loose  # type: ignore[attr-defined]
    return is_read


def _body_read(definition: Node, is_read: Callable[[Node], bool]) -> bool | str:
    """Whether the body is ``return <read>``, after an optional docstring and
    any number of locals that only feed the read's arguments.

    ``True`` when it is. A function that ends in ``return <read>`` but has a
    statement before it that inlining would drop answers with the reason, so
    the run can say why it was not inlined; any other body is ``False``.

    A preceding local qualifies when it is ``name = <value>`` with a value
    whose evaluation cannot do anything (literals, names and displays of
    them), and ``name`` is spelled exactly once more in the function, inside
    the read's arguments. Inlining replaces the wrapper's calls with the
    read's value and deletes the wrapper, so the local goes with the read it
    fed, exactly as the same value written inline in the read would. Any
    other statement -- a call such as a log line, a branch, a value that
    calls something -- runs on every call of the wrapper, and inlining would
    drop it.
    """
    statements = _named(definition.child_by_field_name("body"))
    if not statements or statements[-1].type != "return_statement":
        return False
    returned = _named(statements[-1])
    if len(returned) != 1 or not is_read(returned[0]):
        return False
    read = returned[0]
    preceding = statements[:-1]
    if preceding and _docstring_statement(preceding[0]):
        preceding = preceding[1:]
    for statement in preceding:
        why = _argument_local(definition, statement, read)
        if why is not None:
            return why
    return True


def _docstring_statement(statement: Node) -> bool:
    only = _named(statement) if statement.type == "expression_statement" else []
    return len(only) == 1 and only[0].type in ("string", "concatenated_string")


#: Expression nodes whose evaluation runs no code: no call, no operator
#: (an operator can be overloaded), no attribute or subscript (a property or
#: ``__getitem__`` can), no interpolation (``__format__`` can). A bare name
#: IS here, unlike the stranded-local pass's set: that pass deletes a local
#: from a function that goes on running, which can end an object's life
#: early, while here the whole call goes, so no object the function held
#: lives any shorter than it did.
_INERT_VALUES = frozenset(
    {
        "string", "string_start", "string_content", "string_end", "escape_sequence",
        "concatenated_string", "integer", "float", "true", "false", "none",
        "identifier", "dictionary", "pair", "list", "tuple", "set",
        "parenthesized_expression", "comment",
    }
)


def _argument_local(definition: Node, statement: Node, read: Node) -> str | None:
    """Why ``statement`` stops the function being a wrapper; ``None`` when it
    is a local that only feeds ``read``'s arguments (see :func:`_body_read`)."""
    shown = wi.text_of(statement)
    if len(shown) > 60:
        shown = shown[:57] + "..."
    only = _named(statement) if statement.type == "expression_statement" else []
    assignment = only[0] if len(only) == 1 and only[0].type == "assignment" else None
    if assignment is None:
        return f"`{shown}` before the return runs on every call, and inlining would drop it"
    left = assignment.child_by_field_name("left")
    value = assignment.child_by_field_name("right")
    if (
        left is None
        or left.type != "identifier"
        or value is None
        or assignment.child_by_field_name("type") is not None
    ):
        return f"`{shown}` is not a plain local that only feeds the read"
    if any(node.type not in _INERT_VALUES for node in cross_file_keys.walk(value)):
        return f"`{shown}` computes its value with code that inlining would drop"
    name = _text(left)
    arguments = read.child_by_field_name("arguments")
    spelled = sorted(
        (
            node
            for node in cross_file_keys.walk(definition)
            if node.type == "identifier" and _text(node) == name and not _only_labels(node)
        ),
        key=lambda node: node.start_byte,
    )
    if (
        len(spelled) != 2
        or spelled[0] != left
        or arguments is None
        or not arguments.start_byte <= spelled[1].start_byte < arguments.end_byte
    ):
        return f"`{name}` is used somewhere other than the read's arguments"
    return None


def _only_labels(node: Node) -> bool:
    """Whether an identifier only labels something: a keyword argument's
    name, or the member name of an attribute."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "keyword_argument":
        return parent.child_by_field_name("name") == node
    if parent.type == "attribute":
        return parent.child_by_field_name("attribute") == node
    return False


def _defaults_do_work(definition: Node) -> bool:
    """A parameter default holding a call, which runs where the function is
    defined; deleting the function would drop it."""
    for parameter in _named(definition.child_by_field_name("parameters")):
        value = parameter.child_by_field_name("value")
        if value is not None and any(n.type in ("call", "await") for n in cross_file_keys.walk(value)):
            return True
    return False


def _decorators(node: Node) -> list[str]:
    if node.type != "decorated_definition":
        return []
    return [_text(d).lstrip("@").strip() for d in node.named_children if d.type == "decorator"]


def first_parameter(definition: Node) -> Node | None:
    """The identifier of a method's first parameter (``self`` / ``cls``)."""
    params = _named(definition.child_by_field_name("parameters"))
    if not params:
        return None
    first = params[0]
    if first.type in ("typed_parameter", "default_parameter", "typed_default_parameter"):
        first = first.child_by_field_name("name") or next(iter(_named(first)), None)
    return first if first is not None and first.type == "identifier" else None


def _candidate(node: Node) -> tuple[Node, Node, list[str]] | None:
    """``(statement, function_definition, decorators)`` for a top-level or
    class-body statement that defines a function."""
    definition = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
    if definition is None or definition.type != "function_definition":
        return None
    if any(c.type == "async" for c in definition.children):
        return None
    return node, definition, _decorators(node)


def discover(path: str, source: str, is_read: Callable[[Node], bool]) -> list[wi.Wrapper]:
    root = parse(source)
    module = Path(path).stem
    found: list[wi.Wrapper] = []

    def add(statement: Node, definition: Node, owner: str, kind: str, static: bool, decorators: list[str]) -> None:
        verdict = _body_read(definition, is_read)
        if isinstance(verdict, str):
            if getattr(is_read, "loose", False):
                return
            logger.info(
                "%s:%d: `%s` returns the flag read but is not inlined as a keyless wrapper: %s",
                path,
                wi.line_of(statement),
                _text(definition.child_by_field_name("name")),
                verdict,
            )
            return
        if not verdict or _defaults_do_work(definition):
            return
        found.append(
            wi.Wrapper(
                path=path,
                language="python",
                name=_text(definition.child_by_field_name("name")),
                owner=owner,
                package=module,
                line=wi.line_of(statement),
                start=statement.start_byte,
                end=statement.end_byte,
                static=static,
                annotations=tuple(decorators),
                kind=kind,
            )
        )

    for statement in root.named_children:
        candidate = _candidate(statement)
        if candidate is not None:
            if not candidate[2]:
                add(statement, candidate[1], module, "function", True, [])
            continue
        cls = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
        if cls is None or cls.type != "class_definition":
            continue
        if not all(_INERT_CLASS_DECORATORS.fullmatch(d) for d in _decorators(statement)):
            # A class decorator can hand back something else under the name.
            continue
        owner = _text(cls.child_by_field_name("name"))
        for member in _named(cls.child_by_field_name("body")):
            candidate = _candidate(member)
            if candidate is None:
                continue
            _, definition, decorators = candidate
            if len(decorators) > 1 or (decorators and decorators[0] not in _KINDS):
                continue
            kind = _KINDS.get(decorators[0], "method") if decorators else "method"
            static = bool(decorators) and decorators[0] != "property"
            if not static and first_parameter(definition) is None:
                continue
            add(member, definition, owner, kind, static, decorators)
    return found


# --- The repository index -----------------------------------------------------


def _store(attribute: Node) -> bool:
    """Whether an attribute (or identifier) is written or deleted."""
    node, parent = attribute, attribute.parent
    while parent is not None and parent.type in _PATTERNS[:3]:
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type in _TARGETS or parent.type in ("for_statement", "for_in_clause"):
        return parent.child_by_field_name("left") == node
    return parent.type in _PATTERNS[3:]


def _mock_callee(node: Node) -> str | None:
    """The callee of the nearest call building a double (or setting an
    attribute by name) that holds ``node`` in its arguments."""
    current = node.parent
    while current is not None:
        if current.type == "call" and _callee_name(current) in _MOCK_CALLEES | _REBINDERS:
            arguments = current.child_by_field_name("arguments")
            if arguments is not None and arguments.start_byte <= node.start_byte < arguments.end_byte:
                return _callee_name(current)
        current = current.parent
    return None


def _in_mock_call(node: Node) -> bool:
    """Inside the arguments (or as a keyword) of a call building a double."""
    return _mock_callee(node) in _MOCK_CALLEES


def _scope(node: Node) -> Node:
    """The function, lambda, class or module a name token belongs to; a
    definition's own name belongs to the scope around it."""
    current = node.parent
    if current is not None and current.type in ("function_definition", "class_definition"):
        if current.child_by_field_name("name") == node:
            current = current.parent
    while current is not None and current.type not in ("function_definition", "lambda", "class_definition", "module"):
        current = current.parent
    return current if current is not None else node


def _docstring(content: Node) -> bool:
    """A string that is a whole statement: it runs nothing and names nothing,
    unless it holds a doctest (``>>>``), which a test runner executes."""
    if b">>>" in content.text:
        return False
    string = content.parent
    statement = string.parent if string is not None else None
    return (
        string is not None
        and string.type == "string"
        and statement is not None
        and statement.type == "expression_statement"
        and len(statement.named_children) == 1
    )


def _binds(node: Node) -> bool:
    """Whether an identifier spelling a name declares one: a definition, a
    parameter, an assignment or loop target, an alias or a ``global``."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("function_definition", "class_definition"):
        return parent.child_by_field_name("name") == node
    if parent.type in ("parameters", "lambda_parameters", "list_splat_pattern", "dictionary_splat_pattern"):
        return True
    if parent.type in ("typed_parameter", "default_parameter", "typed_default_parameter"):
        return parent.child_by_field_name("value") != node and parent.type != "type"
    if parent.type in ("global_statement", "nonlocal_statement", "named_expression", "keyword_pattern"):
        return parent.type != "named_expression" or parent.child_by_field_name("name") == node
    if parent.type == "aliased_import":
        return parent.child_by_field_name("alias") == node
    return _store(node)


@dataclass
class Index:
    repo_dir: str = ""
    #: ``(path, start byte)`` of every declaration of the wrapper's name: a
    #: definition, a parameter, a target (an attribute written included).
    declarations: list[tuple[str, int]] = field(default_factory=list)
    #: ``(path, line, text)`` of every test double of the wrapper.
    doubles: list[tuple[str, int, str]] = field(default_factory=list)
    #: A file mentioning the name could not be read or parsed whole there.
    unreadable: bool = False
    parsed: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)
    synthetic: list[tuple[str, int, str]] = field(default_factory=list)
    #: A method's owner: its ``class`` statement and every other top-level
    #: binding of the name in its module, or attribute write of it anywhere.
    owners: list[tuple[str, int]] = field(default_factory=list)
    #: The value the flag keeps, set by the shared loop: the mark carries it.
    treatment: bool | None = None

    @classmethod
    def build(cls, repo_dir: str, wrapper: wi.Wrapper) -> Index:
        index = cls(repo_dir=repo_dir)
        word = _word(wrapper.name)
        names = [wrapper.name] + ([wrapper.owner] if wrapper.kind != "function" else [])
        for path in cross_file_keys.mention_files(repo_dir, names, exclude=()):
            text = _read(path)
            if text is None:
                logger.info("cannot read %s, so no keyless wrapper qualifies", path)
                index.unreadable = True
                continue
            if path.endswith(EXTENSIONS):
                if word.search(text):
                    index.parsed.append(path)
                index._add(path, text, wrapper)
            elif word.search(text):
                index.unparsed.append(path)
        return index

    def _add(self, path: str, text: str, wrapper: wi.Wrapper) -> None:
        root = parse(text)
        name = wrapper.name
        word = _word(name)
        mocks = _MOCK_WORDS.search(text) is not None
        opaque = _OPAQUE.search(text) is not None or "__setattr__" in text
        home = str(Path(path).resolve()) == wrapper.path
        if root.has_error and any(n.type == "ERROR" and word.search(_text(n)) for n in cross_file_keys.walk(root)):
            logger.info("cannot parse the declarations of %s, so no keyless wrapper qualifies", path)
            self.unreadable = True
        for node in cross_file_keys.walk(root):
            if node.type == "string_content":
                spelled = _text(node)
                callee = _mock_callee(node)
                if word.search(spelled) and callee in _REBINDERS and not mocks:
                    # `setattr(obj, "name", ...)`: another value under the name.
                    self.declarations.append((path, node.start_byte))
                elif word.search(spelled) and callee is not None:
                    self.doubles.append((path, wi.line_of(node), wi.text_of(node.parent)))
                elif word.search(spelled) and opaque and not _docstring(node):
                    # A namespace written by a computed name can rebind it.
                    self.declarations.append((path, node.start_byte))
                elif (
                    wrapper.kind != "function"
                    and _word(wrapper.owner).search(spelled)
                    and callee is not None
                ):
                    # A patched class answers a mock for every member.
                    self.doubles.append((path, wi.line_of(node), wi.text_of(node.parent)))
                continue
            if node.type != "identifier":
                continue
            spelled = _text(node)
            if spelled == wrapper.owner and wrapper.kind != "function":
                if _in_mock_call(node) and not _binds(node):
                    self.doubles.append((path, wi.line_of(node), wi.text_of(node.parent or node)))
                elif (home and _binds(node) and _scope(node).type == "module") or (
                    _attribute_name(node) and _store(node.parent)
                ):
                    # The class, or anything rebinding its name after it.
                    self.owners.append((path, node.start_byte))
                continue
            if spelled != name:
                continue
            parent = node.parent
            label = parent is not None and parent.type == "keyword_argument" and parent.child_by_field_name("name") == node
            if label and _in_mock_call(node):
                self.doubles.append((path, wi.line_of(node), wi.text_of(parent)))
            elif parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node:
                above = parent.parent
                configures = (
                    above is not None
                    and above.type == "attribute"
                    and above.child_by_field_name("object") == parent
                    and _MOCK_ATTRIBUTES.fullmatch(_text(above.child_by_field_name("attribute")))
                )
                if mocks and (configures or _store(parent)):
                    self.doubles.append((path, wi.line_of(node), wi.text_of(above or parent)))
                elif _store(parent):
                    self.declarations.append((path, node.start_byte))
            elif _binds(node) or (wrapper.kind != "function" and _scope(node).type == "class_definition"):
                # For a method, any name in a class body may be a member of
                # that name: an import, a match capture, a `type` alias.
                self.declarations.append((path, node.start_byte))


#: Words of a file that builds doubles.
_MOCK_WORDS = re.compile(r"\b(?:mock|Mock|MagicMock|AsyncMock|patch|mocker|monkeypatch|create_autospec)\b")


def qualify(wrapper: wi.Wrapper, index: Index) -> tuple[wi.Wrapper | None, str | wi.Refused | None]:
    """The wrapper, or why it does not qualify. A double refuses first: its
    strings and keywords would otherwise read as declarations."""
    if index.doubles:
        path, line, text = index.doubles[0]
        return None, wi.Refused(wi.TEST_DOUBLE, path, line, text)
    if index.unreadable or len(index.declarations) != 1:
        return None, wi.NAME_NOT_UNIQUE
    if wrapper.kind != "function" and len(index.owners) != 1:
        return None, wi.NAME_NOT_UNIQUE
    return wrapper, None


def _patch_target(dotted: str, path: str, wrapper: wi.Wrapper, repo_dir: str) -> bool:
    """Whether ``patch("<dotted>")`` replaces ``wrapper``: the module it names
    is the wrapper's own, or one whose top-level import binds it under its own
    name, which is where a caller there finds it."""
    from flag_cleanup.cross_file_python_imports import _resolve
    from flag_cleanup.cross_file_python_syntax import _Module

    *parts, last = dotted.split(".")
    files = _resolve(repo_dir, path, _Module(0, tuple(parts))) if parts and last == wrapper.name else []
    if len(files) != 1:
        return False
    if files[0] == wrapper.path:
        return True
    source = _read(files[0])
    if source is None:
        return False
    bindings = _file(files[0], source, wrapper, repo_dir).bindings
    bare = [b for b in bindings if b.kind == "bare" and b.local == wrapper.name and _top_level(b.statement)]
    return len(bare) == 1 and not bare[0].ambiguous


def stub_targets(wrapper: wi.Wrapper, index: Index) -> dict[str, mock_stubs.StubTargets]:
    """resolved path -> the dotted targets each patch of ``wrapper`` there is
    proven to replace, for the test-double pass. A method is patched on its
    class, which nothing here proves."""
    if wrapper.kind != "function":
        return {}
    found: dict[str, mock_stubs.StubTargets] = {}
    for path in sorted({path for path, _, _ in index.doubles}):
        source = _read(path)
        if source is None:
            continue
        spelled = {
            _text(node) for node in cross_file_keys.walk(parse(source))
            if node.type == "string_content" and _mock_callee(node) == "patch"
        }
        proven = frozenset(s for s in spelled if _patch_target(s, path, wrapper, index.repo_dir))
        if proven:
            found[path] = mock_stubs.StubTargets(receivers=proven)
    return found


# --- Call sites -----------------------------------------------------------------


def names_only(node: Node, kind: str = "method") -> bool:
    """A definition's own name, or a keyword argument's label."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("function_definition", "class_definition"):
        return parent.child_by_field_name("name") == node
    return parent.type == "keyword_argument" and parent.child_by_field_name("name") == node


def members(root: Node, name: str) -> list[Node]:
    """The top-level function or class-body method of ``name``, with its
    decorators. A method that is its class's only statement is left out:
    deleting it would leave a class with an empty body."""
    found: list[Node] = []
    for statement in root.named_children:
        candidate = _candidate(statement)
        if candidate is not None:
            if _text(candidate[1].child_by_field_name("name")) == name:
                found.append(statement)
            continue
        cls = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
        if cls is None or cls.type != "class_definition":
            continue
        body = _named(cls.child_by_field_name("body"))
        for member in body:
            candidate = _candidate(member)
            if candidate is not None and _text(candidate[1].child_by_field_name("name")) == name and len(body) > 1:
                found.append(member)
    return found


def member_end(member: Node) -> int:
    """Where a deleted member's span ends: through the blank lines after it
    when a sibling at its own indentation follows, so the sibling keeps the
    separation the member had (two blank lines at the top level, one in a
    class). Before a dedent (the last method of a class) the member's own
    end, which leaves the larger gap the dedented statement had."""
    data = source_bytes.of(member)
    end = data.find(b"\n", member.end_byte)
    if end == -1:
        return member.end_byte
    column = member.start_point[1]
    position = end + 1
    while position < len(data):
        line_end = data.find(b"\n", position)
        line = data[position : len(data) if line_end == -1 else line_end]
        if line.strip():
            indent = len(line) - len(line.lstrip(b" \t"))
            return position - 1 if indent == column else member.end_byte
        if line_end == -1:
            break
        position = line_end + 1
    return member.end_byte


def _argument_does_work(call: Node) -> bool:
    """An argument that calls, awaits, yields, assigns, unpacks or iterates:
    inlining the call would drop it."""
    arguments = call.child_by_field_name("arguments")
    if arguments is None or arguments.type != "argument_list":
        return True
    return any(
        n.type
        in (
            "call", "await", "yield", "named_expression", "list_splat", "dictionary_splat",
            "list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression",
        )
        for n in cross_file_keys.walk(arguments)
    )


def _tokens(scope: Node, name: str) -> list[Node]:
    return [n for n in cross_file_keys.walk(scope) if n.type == "identifier" and _text(n) == name]


def _object_of(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type == "attribute" and parent.child_by_field_name("object") == node


def _label(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type == "keyword_argument" and parent.child_by_field_name("name") == node


def _called(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type == "call" and parent.child_by_field_name("function") == node


def _attribute_name(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node


def _passed(node: Node) -> bool:
    """A plain load passed on or returned: it rebinds nothing."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("argument_list", "return_statement"):
        return True
    return parent.type == "keyword_argument" and parent.child_by_field_name("value") == node


def _top_level(statement: Node) -> bool:
    return statement.parent is not None and statement.parent.type == "module"


@dataclass
class _File:
    path: str
    source: str
    root: Node
    #: ``_bindings`` of the wrapper's module (for a function) or of its
    #: owner class (for a method), top-level and unambiguous only.
    bindings: list
    opaque: bool


def _file(path: str, source: str, wrapper: wi.Wrapper, repo_dir: str) -> _File:
    from flag_cleanup import cross_file_python_proofs as proofs

    root = parse(source)
    decl = _declaration(wrapper)
    same = str(Path(path).resolve()) == wrapper.path
    bindings = [] if same else proofs._bindings(root, path, repo_dir, decl)
    return _File(path, source, root, bindings, _OPAQUE.search(source) is not None)


def _sole_binder(file: _File, name: str, home: bool, allowed: Callable[[Node], bool]) -> Node | None:
    """The one node binding module-level ``name`` in the file -- the
    definition in its home file, else the one top-level import -- when every
    other token spelling it is one ``allowed`` accepts; ``None`` otherwise."""
    star = any(c.type == "wildcard_import" for c in cross_file_keys.walk(file.root))
    if star or file.opaque:
        return None
    binders: list[Node] = []
    for token in _tokens(file.root, name):
        parent = token.parent
        if home and parent is not None and parent.type in ("function_definition", "class_definition"):
            statement = parent.parent if parent.parent is not None and parent.parent.type == "decorated_definition" else parent
            if parent.child_by_field_name("name") == token and _top_level(statement):
                binders.append(token)
                continue
        if not home and _in_import(token):
            binders.append(token)
            continue
        if not allowed(token):
            return None
    return binders[0] if len(binders) == 1 else None


def _in_import(token: Node) -> Node | None:
    current = token.parent
    while current is not None:
        if current.type in ("import_statement", "import_from_statement"):
            return current
        current = current.parent
    return None


def _function_reason(node: Node, call: Node, file: _File, wrapper: wi.Wrapper, home: bool) -> str | None:
    callee = call.child_by_field_name("function")
    if callee == node:
        # Bare: bound once at module level, by the definition or one import.
        if home:
            binder = _sole_binder(file, wrapper.name, True, lambda t: _called(t) or _attribute_name(t) or _label(t))
            return None if binder is not None else wi.RECEIVER_UNPROVEN
        bare = [b for b in file.bindings if b.kind == "bare" and b.local == wrapper.name and _top_level(b.statement)]
        if len(bare) != 1 or bare[0].ambiguous:
            return wi.IMPORT_UNRESOLVED
        binder = _sole_binder(file, wrapper.name, False, lambda t: _called(t) or _attribute_name(t) or _label(t))
        return None if binder is not None else wi.RECEIVER_UNPROVEN
    if home:
        return wi.RECEIVER_UNPROVEN
    receiver = callee.child_by_field_name("object")
    spelled = " ".join(_text(receiver).split())
    qualified = [b for b in file.bindings if b.kind == "qualified" and b.owner == spelled]
    if len(qualified) != 1 or qualified[0].ambiguous or not _top_level(qualified[0].statement):
        return wi.IMPORT_UNRESOLVED
    return _module_head_reason(file, qualified[0])


def _module_head_reason(file: _File, binding) -> str | None:
    """Every token spelling the import's local name is the import itself, a
    top-level ``import`` of the same package head, or the object of an
    attribute."""
    if file.opaque or any(c.type == "wildcard_import" for c in cross_file_keys.walk(file.root)):
        return wi.RECEIVER_UNPROVEN
    for token in _tokens(file.root, binding.local):
        statement = _in_import(token)
        if statement is not None:
            if statement != binding.statement and not _same_head(token, statement, binding):
                return wi.RECEIVER_UNPROVEN
            continue
        if not _object_of(token):
            return wi.RECEIVER_UNPROVEN
    return None


def _same_head(token: Node, statement: Node, binding) -> bool:
    """``import app.other`` beside ``import app.flags``: both bind ``app``
    to the same package, unaliased and at the top level."""
    dotted = token.parent
    return (
        binding.statement.type == "import_statement"
        and binding.name_node.type == "dotted_name"
        and statement.type == "import_statement"
        and _top_level(statement)
        and dotted is not None
        and dotted.type == "dotted_name"
        and dotted.parent == statement
        and dotted.named_children[0] == token
    )


def _enclosing_definition(node: Node) -> Node | None:
    current = node.parent
    while current is not None and current.type != "function_definition":
        current = current.parent
    return current


def _class_of(definition: Node) -> tuple[Node, list[str]] | None:
    """``(class_definition, decorators)`` for a method directly in a class body."""
    statement = definition.parent if definition.parent is not None and definition.parent.type == "decorated_definition" else definition
    block = statement.parent
    cls = block.parent if block is not None and block.type == "block" else None
    if cls is None or cls.type != "class_definition":
        return None
    return cls, _decorators(statement)


def _method_reason(node: Node, file: _File, wrapper: wi.Wrapper, home: bool, receiver: Node) -> str | None:
    if receiver.type != "identifier":
        return wi.RECEIVER_UNPROVEN
    spelled = _text(receiver)
    method = _enclosing_definition(node)
    owned = _class_of(method) if method is not None else None
    if (
        home
        and owned is not None
        and _text(owned[0].child_by_field_name("name")) == wrapper.owner
        and _top_level(owned[0].parent if owned[0].parent.type == "decorated_definition" else owned[0])
        and (first := first_parameter(method)) is not None
        and _text(first) == spelled
        and "staticmethod" not in owned[1]
    ):
        # `self.m()` in a method of the owner, or `cls.m()` in a classmethod.
        if "classmethod" in owned[1] and not wrapper.static:
            return wi.RECEIVER_UNPROVEN
        if file.opaque or not all(t == first or _object_of(t) or _called(t) or _passed(t) for t in _tokens(method, spelled)):
            return wi.RECEIVER_UNPROVEN
        return None
    if spelled != wrapper.owner and not any(b.local == spelled for b in file.bindings):
        return wi.RECEIVER_UNPROVEN
    if not wrapper.static:
        return wi.RECEIVER_UNPROVEN
    # `Owner.m()`: the class itself, or one top-level import of it.
    if not home:
        bare = [b for b in file.bindings if b.kind == "bare" and b.local == spelled and _top_level(b.statement)]
        if len(bare) != 1 or bare[0].ambiguous:
            return wi.IMPORT_UNRESOLVED
    binder = _sole_binder(file, spelled, home, lambda t: _object_of(t) or _called(t) or _passed(t) or _in_type(t))
    return None if binder is not None else wi.RECEIVER_UNPROVEN


def _in_type(node: Node) -> bool:
    current = node.parent
    while current is not None and current.type not in ("type", "block", "module"):
        current = current.parent
    return current is not None and current.type == "type"


def _self_documenting(node: Node) -> bool:
    """Inside an f-string field with ``=`` (``f"{on(u)=}"``), which prints
    its own source text: the mark would change what it prints."""
    current = node.parent
    while current is not None and current.type != "interpolation":
        current = current.parent
    return current is not None and any(c.type == "=" for c in current.children)


def _judge(path: str, node: Node, wrapper: wi.Wrapper, file: _File, home: bool, treatment: str) -> wi.Occurrence:
    parent = node.parent
    line = wi.line_of(node)
    if _self_documenting(node):
        return wi.Occurrence(path, line, wi.text_of(parent or node), None, wi.UNPARSED_MENTION)
    if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node:
        target, receiver = parent, parent.child_by_field_name("object")
    else:
        target, receiver = node, None
    if wrapper.kind == "property":
        if receiver is None or _called(target) or _store(target):
            return wi.Occurrence(path, line, wi.text_of(target), None, wi.RECEIVER_UNPROVEN)
        reason = _method_reason(node, file, wrapper, home, receiver)
        if reason is not None or wrapper.static:
            return wi.Occurrence(path, line, wi.text_of(target), None, reason or wi.RECEIVER_UNPROVEN)
        return wi.Occurrence(path, line, wi.text_of(target), (target.start_byte, target.end_byte), None, suffix=f"({treatment})")
    call = target.parent
    if call is None or call.type != "call" or call.child_by_field_name("function") != target:
        return wi.Occurrence(path, line, wi.text_of(target), None, wi.RECEIVER_UNPROVEN)
    if wrapper.kind == "function":
        reason = _function_reason(node, call, file, wrapper, home)
    else:
        reason = wi.RECEIVER_UNPROVEN if receiver is None else _method_reason(node, file, wrapper, home, receiver)
    if reason is None and _argument_does_work(call):
        reason = wi.ARGUMENT_HAS_CALL
    span = (call.start_byte, call.end_byte) if reason is None else None
    return wi.Occurrence(path, line, wi.text_of(call), span, reason, suffix=f"({treatment})" if span else "")


def occurrences(path: str, source: str, wrapper: wi.Wrapper, index: Index) -> list[wi.Occurrence]:
    file = _file(path, source, wrapper, index.repo_dir)
    home = str(Path(path).resolve()) == wrapper.path
    treatment = "False" if index.treatment is False else "True"
    found: list[wi.Occurrence] = []
    for node in cross_file_keys.walk(file.root):
        if node.type != "identifier" or _text(node) != wrapper.name or names_only(node):
            continue
        statement = _in_import(node)
        if statement is not None:
            # `from <its module> import name` is not a call; it goes once its
            # calls fold, or it is a leftover. Any other import is a mention.
            if any(b.kind == "bare" and b.local == wrapper.name and b.statement == statement for b in file.bindings):
                continue
            found.append(wi.Occurrence(path, wi.line_of(node), wi.text_of(statement), None, wi.RECEIVER_UNPROVEN))
            continue
        found.append(_judge(path, node, wrapper, file, home, treatment))
    return sorted(found, key=lambda o: (o.line, o.span or (0, 0), o.text))


def string_mentions(index: Index, path: str, wrapper: wi.Wrapper) -> list[tuple[int, str]]:
    """String literals spelling the name, docstrings aside, and the key of a
    read of the flag aside: a wrapper named after its key reads that string."""
    source = _read(path)
    if source is None:
        return []
    word = _word(wrapper.name)
    key_literal = wi.key_literal(wrapper, path, source)
    return [
        (wi.line_of(n), wi.text_of(n.parent))
        for n in cross_file_keys.walk(parse(source))
        if n.type == "string_content" and word.search(_text(n)) and not _docstring(n) and not key_literal(n)
    ]


def _declaration(wrapper: wi.Wrapper) -> cross_file_keys.KeyDeclaration:
    """The wrapper as the cross-file key machinery spells a module member:
    a function is bound by its own name, a method by its class's."""
    return cross_file_keys.KeyDeclaration(
        path=wrapper.path,
        name=wrapper.name,
        owner=None if wrapper.kind == "function" else wrapper.owner,
        module=wrapper.package,
        kind=cross_file_keys.CONSTANT if wrapper.kind == "function" else cross_file_keys.ENUM_ENTRY,
    )


def imports(repo_dir: str, path: str, wrapper: wi.Wrapper) -> tuple[str, str] | None:
    """``(before, after)`` with each ``from <its module> import name`` nothing
    uses any more rewritten so the module still loads: the name is dropped
    from the list, or a statement left with no name becomes an import of the
    module itself (``import app.flags as _flags  # noqa: F401``), exactly as
    a deleted key constant's import is."""
    from flag_cleanup import cross_file_python_proofs as proofs
    from flag_cleanup import cross_file_python_rewrite

    source = _read(path)
    if source is None or wrapper.kind != "function":
        return None
    root = parse(source)
    decl = _declaration(wrapper)
    for binding in proofs._bindings(root, path, repo_dir, decl):
        if binding.kind == "bare" and _top_level(binding.statement):
            if proofs._rewrite_refusal(root, binding, path, repo_dir, (decl,)) is not None:
                # The private alias the rewrite would bind is taken, or the
                # line cannot carry its mark: the import stays, and keeps it.
                return None
    after = cross_file_python_rewrite.rewrite_stranded_imports(path, source, (decl,), repo_dir)
    return None if after == source else (source, after)


def leftovers(
    repo_dir: str, wrapper: wi.Wrapper, removable: frozenset[str] = frozenset()
) -> list[tuple[str, int, str]]:
    """Every mention of the name left after the fold: an identifier that does
    not only name something, a string that is not a docstring, or any word
    match in a file this tool does not parse. A file the run rewrote is read
    as :func:`imports` will leave it, so an import it rewrites does not count
    and one it cannot does."""
    found: list[tuple[str, int, str]] = []
    word = _word(wrapper.name)
    for path in cross_file_keys.mention_files(repo_dir, [wrapper.name], exclude=()):
        source = _read(path)
        if source is None:
            found.append((path, 1, ""))
            continue
        if not path.endswith(EXTENSIONS):
            found += [
                (path, n, " ".join(line.split()))
                for n, line in enumerate(source.splitlines(), start=1)
                if word.search(line)
            ]
            continue
        resolved = str(Path(path).resolve())
        if resolved in removable and resolved != wrapper.path:
            rewritten = imports(repo_dir, path, wrapper)
            source = rewritten[1] if rewritten is not None else source
        root = parse(source)
        found += [
            (path, wi.line_of(n), wi.text_of(n.parent))
            for n in cross_file_keys.walk(root)
            if n.type == "string_content" and word.search(_text(n)) and not _docstring(n)
        ]
        for node in cross_file_keys.walk(root):
            if node.type == "identifier" and _text(node) == wrapper.name and not names_only(node):
                found.append((path, wi.line_of(node), wi.text_of(node.parent or node)))
    return found


def _index(repo_dir: str, wrapper: wi.Wrapper) -> Index:
    return Index.build(repo_dir, wrapper)


wi.register(
    wi.Profile(
        language="python",
        extensions=EXTENSIONS,
        parse=parse,
        read_test=read_test,
        discover=discover,
        occurrences=occurrences,
        index=_index,
        qualify=qualify,
        strings=_STRINGS,
        foreign_extensions=(),
        names_only=names_only,
        members=members,
        member_end=member_end,
        inert_annotations=_INERT,
        string_mentions=string_mentions,
        leftovers=leftovers,
        imports=imports,
        stub_targets=stub_targets,
    )
)


# --- the key proof's Python profile (see :mod:`flag_cleanup.key_proof`) ------------

#: Types a read's receiver cannot have: strings, patterns and collections.
_KEY_STRING_TYPES = frozenset(
    {"str", "bytes", "Pattern", "Match", "list", "dict", "set", "frozenset", "tuple", "List", "Dict", "Set",
     "FrozenSet", "Tuple", "Mapping", "MutableMapping", "Sequence", "MutableSequence", "Iterable", "Collection",
     "Container", "defaultdict", "OrderedDict", "Counter", "deque", "ChainMap", "Any", "object", "Text",
     "AbstractSet", "MutableSet", "KeysView", "ValuesView", "ItemsView"}
)
#: Annotations a parameter handed a string literal cannot have.
_KEY_NON_STRING = frozenset({"int", "bool", "float", "complex", "bytes", "list", "dict", "set", "tuple", "List", "Dict", "Set", "Tuple"})
_KEY_LITERALS = frozenset({"true", "false", "none", "integer", "float"})
_KEY_SCOPES = ("lambda", "function_definition", "list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression", "class_definition")
_TEST_FILE = re.compile(r"(?:\A|/)(?:test_[^/]*|[^/]*_test|conftest)\.py\Z")
_TEST_DIR = re.compile(r"(?:\A|/)tests?/")


def _annotation_name(node: Node | None) -> str | None:
    """The class an annotation names: ``Client`` for ``Client``, ``mod.Client``,
    ``Optional[Client]`` or ``Client | None``; None when it is not one class."""
    if node is None:
        return None
    if node.type == "type" and node.named_children:
        node = node.named_children[0]
    if node.type == "string":
        return None
    if node.type == "binary_operator":
        sides = [c for c in node.named_children if not (c.type == "none" or _text(c) == "None")]
        return _annotation_name(sides[0]) if len(sides) == 1 else None
    if node.type in ("subscript", "generic_type"):
        head = node.named_children[0] if node.named_children else None
        if head is not None and _text(head).rsplit(".", 1)[-1] == "Optional":
            inner = [c for c in node.named_children[1:]]
            return _annotation_name(inner[0]) if len(inner) == 1 else None
        return _text(head).rsplit(".", 1)[-1] if head is not None else None
    if node.type in ("identifier", "attribute"):
        return _text(node).rsplit(".", 1)[-1]
    return None


def _constructed(value: Node | None) -> str | None:
    """The class a ``Foo(…)`` / ``mod.Foo(…)`` value constructs: a callee whose last
    name starts with a capital once leading underscores are dropped."""
    if value is None or value.type != "call":
        return None
    function = value.child_by_field_name("function")
    if function is None or function.type not in ("identifier", "attribute"):
        return None
    name = _text(function).rsplit(".", 1)[-1]
    return name if name.lstrip("_")[:1].isupper() else None


class KeyProfile:
    """Python's answers for :func:`flag_cleanup.key_proof.key_refusal`.

    Test code is a file under a ``tests/`` or ``test/`` directory, a
    ``test_*.py``, ``*_test.py`` or ``conftest.py``.
    """

    language = "python"

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self._declared: dict[str, tuple[list, str | None]] = {}
        self._indexers: bool | None = None
        self._values: dict[str, list[tuple[str, int]]] = {}
        self._dynamic: dict[str, bool | None] = {}

    def is_test(self, path: str, repo_dir: str) -> bool:
        from flag_cleanup import source_index

        try:
            relative = Path(path).resolve().relative_to(Path(source_index.checkout_root(repo_dir)).resolve()).as_posix()
        except ValueError:
            relative = path
        return bool(_TEST_FILE.search(relative) or _TEST_DIR.search(relative))

    def visible(self, caller_path: str, declaration) -> bool:
        return True

    def test_only(self, declaration, repo_dir: str) -> bool:
        return self.is_test(declaration.path, repo_dir)

    def declaration_refusal(self, declaration, repo_dir: str) -> str | None:
        """A decorator other than a neutral one may rewrite the key before the body sees it."""
        from flag_cleanup import python_sdk_modules

        for name, decorator in zip(_decorator_names(declaration.node), _decorator_nodes(declaration.node), strict=True):
            if name not in _NEUTRAL_DECORATORS and not python_sdk_modules.registers_unchanged(
                decorator, declaration.path, repo_dir
            ):
                return f"is wrapped by `@{name}`, which may change the key before the function sees it"
        return None

    def base_names(self, declaration, repo_dir: str) -> set[str] | None:
        """The simple names of the bases the method's class lists."""
        from flag_cleanup import key_proof

        owner = _class_body(declaration.node)
        listed = owner.child_by_field_name("superclasses") if owner is not None else None
        if listed is None:
            return set()
        try:
            module = Path(declaration.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        names: set[str] = set()
        for base in listed.named_children:
            if base.type not in ("identifier", "attribute"):
                continue  # a keyword argument (`metaclass=`), a splat
            spelled = _text(base)
            name = key_proof.base_name(spelled)
            head = spelled.split(".", 1)[0]
            bound = re.search(
                rf"^[ \t]*(?:import[ \t]+[^\n]*\b{re.escape(head)}\b|from[ \t]+\S+[ \t]+import[ \t]+(?:\([^)]*|[^\n]*)\b{re.escape(head)}\b"
                rf"|class[ \t]+{re.escape(head)}\b|{re.escape(head)}[ \t]*=)",
                module,
                re.M,
            )
            if bound is None and not self.repository_declares(name, repo_dir):
                return None  # a base this module neither imports nor declares: unresolved
            names.add(name)
        return names

    def repository_declares(self, name: str, repo_dir: str) -> bool:
        """Whether a ``.py`` file declares a class ``name``, binds ``name`` at module level
        (an alias, ``X = Something``, ``X: TypeAlias = …``, ``type X = …``), or imports a
        repository class under it (``from app.base import RepoFlags as name``)."""
        from flag_cleanup import key_proof

        return key_proof.declares_through_aliases(
            repo_dir,
            (".py",),
            r"^[ \t]*class[ \t]+([A-Za-z_]\w*)|^(?:type[ \t]+)?([A-Za-z_]\w*)[ \t]*(?::[^=\n]*)?=(?!=)",
            # Every `X as Y` rename, an import's (`import a.B as Y`, `from a import B as Y, C as Z`)
            # among them; another's (`except E as e`) only ever adds a refusal.
            r"(?<![\w.])([A-Za-z_][\w.]*)[ \t]+as[ \t]+([A-Za-z_]\w*)",
            name,
            target_first=True,
        )

    def key_receivers(self, path: str, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int]) -> frozenset[str] | None:
        """The annotated classes of the receivers of ``path``'s calls of ``accessor`` handed
        the key, or None when one is a bare call or resolves to no annotated class."""
        text = _read(path)
        if text is None:
            return None
        root = parse(text)
        if root.has_error:
            return None
        names = python_locals.Lazy(path, text)
        kinds: set[str] = set()
        for node in _walk(root):
            if node.type != "call":
                continue
            function = node.child_by_field_name("function")
            name = function.child_by_field_name("attribute") if function is not None and function.type == "attribute" else None
            if function is None or (function.type == "identifier" and _text(function) == accessor):
                if function is not None:
                    positional = [c for c in _call_items(node) if c.type != "keyword_argument"]
                    if any(p < len(positional) and _hands_key_py(positional[p], key, constants, names) for p in positions):
                        return None  # a bare call: no receiver
                continue
            if name is None or _text(name) != accessor:
                continue
            positional = [c for c in _call_items(node) if c.type != "keyword_argument"]
            if not any(p < len(positional) and _hands_key_py(positional[p], key, constants, names) for p in positions):
                continue
            kind = self._receiver_kind(path, function)
            if kind is None:
                return None
            kinds.add(kind)
        return frozenset(kinds)

    def _receiver_kind(self, path: str, function: Node) -> str | None:
        """The annotated class of the object ``function`` (``x.accessor``) is read from."""
        from flag_cleanup import key_proof

        receiver = function.child_by_field_name("object")
        definition = function.parent
        while definition is not None and definition.type != "function_definition":
            definition = definition.parent
        if receiver is None or definition is None:
            return None
        at = key_proof.Declaration(path, 0, (), (), definition.child_by_field_name("body"), definition)
        found = self._resolve(receiver, at)
        return found[0] if found is not None else None

    def hand_off_site(
        self, path: str, spans, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int],
        declared: "python_declared_key.Declared | None" = None,
    ) -> tuple[frozenset[int], frozenset[int], frozenset[str] | None]:
        """What :func:`key_proof.key_refusal` is asked of a call that may hand the key on in
        another value (:class:`python_key_reach.HandOff`, ``spans`` its references to the
        accessor): ``(positions, argument counts, receivers)``, as :meth:`key_calls` and
        :meth:`key_receivers` answer them for a call they see handed the key. A position
        they do see it handed at is left out: that call is judged already."""
        text = _read(path)
        if text is None or not spans:
            return positions, frozenset(), None
        root = parse(text)
        names = python_locals.Lazy(path, text)
        arities: frozenset[int] = frozenset()
        kinds: set[str | None] = set()
        for start, end in spans:
            function = root.descendant_for_point_range(start, end)
            if function is None:
                return positions, frozenset(), None
            kinds.add(self._receiver_kind(path, function) if function.type == "attribute" else None)
            call = function.parent
            if len(spans) > 1 or call is None or call.type != "call" or call.child_by_field_name("function") != function:
                continue  # handed on as a value: any argument count
            items = _call_items(call)
            if not any(c.type in ("list_splat", "dictionary_splat") for c in items):
                arities = frozenset({len(items)})
            name = function.child_by_field_name("attribute") if function.type == "attribute" else function
            if name is None or _text(name) != accessor:
                continue
            if _key_keywords(items, positions, key, constants, names, path, declared):
                return frozenset(), arities, None
            positional = [c for c in items if c.type != "keyword_argument"]
            positions = frozenset(
                p for p in positions if not (p < len(positional) and _hands_key_py(positional[p], key, constants, names))
            )
        return positions, arities, None if None in kinds else frozenset(k for k in kinds if k is not None)

    def value_bindings(self, repo_dir: str, name: str) -> list[tuple[str, int]]:
        """Assignments of ``name`` at module or class level, or to ``self.<name>``: a lambda,
        a ``functools.partial`` or any other value a call of the name may run."""
        if name not in self._values:
            found: list[tuple[str, int]] = []
            for path, text in self._files(repo_dir, _word(name)):
                for node in _walk(parse(text)):
                    if node.type not in ("assignment", "augmented_assignment"):
                        continue
                    left = node.child_by_field_name("left")
                    if left is None:
                        continue
                    target = _text(left)
                    if target == name and _class_or_module_level(node):
                        found.append((path, node.start_point[0] + 1))
                    elif left.type == "attribute" and target in (f"self.{name}", f"cls.{name}"):
                        found.append((path, node.start_point[0] + 1))
            self._values[name] = found
        return self._values[name]

    def index_refusal(self, index: Node, declaration) -> str | None:
        """A dictionary built right there (a literal, or a local bound to one) is no flag store."""
        value = index.child_by_field_name("value")
        while value is not None and value.type == "parenthesized_expression" and value.named_children:
            value = value.named_children[0]
        if value is not None and value.type in ("dictionary", "dictionary_comprehension", "set", "list"):
            return "indexes a dictionary literal with the key"
        if value is not None and value.type == "identifier" and declaration.body is not None:
            bound = _assigned(declaration.body, _text(value), index.start_byte)
            if bound is not None and bound[1] is not None and bound[1].type in ("dictionary", "dictionary_comprehension", "call"):
                return "indexes a dictionary the function builds itself with the key"
        return None

    def on_own_receiver(self, call: Node, declaration) -> bool:
        function = call.child_by_field_name("function")
        if function is None or function.type == "identifier":
            return True
        receiver = function.child_by_field_name("object") if function.type == "attribute" else None
        return receiver is not None and receiver.type == "identifier" and _text(receiver) in ("self", "cls")

    def _files(self, repo_dir: str, word: re.Pattern[str]):
        from flag_cleanup import source_index

        for source in source_index.files(repo_dir, (".py",), with_ignored=True):
            text = _read(str(source.path))
            if text is not None and word.search(text):
                yield str(source.path), text

    def declarations(self, repo_dir: str, name: str):
        if name in self._declared:
            return self._declared[name]
        from flag_cleanup import key_proof

        found: list = []
        unparsed: str | None = None
        spelled = re.compile(rf"\bdef\s+{re.escape(name)}\s*\(")
        for path, text in self._files(repo_dir, _word(name)):
            root = parse(text)
            hits = [
                n for n in _walk(root)
                if n.type == "function_definition" and (nm := n.child_by_field_name("name")) is not None and _text(nm) == name
            ]
            if (root.has_error and len(hits) < len(spelled.findall(text))) or any(h.has_error for h in hits):
                unparsed = unparsed or path
                continue
            for definition in hits:
                parameters = definition.child_by_field_name("parameters")
                names: list[str | None] = []
                stringy: list[bool] = []
                required = 0
                varargs = False
                for parameter in [] if parameters is None else parameters.named_children:
                    if parameter.type in ("keyword_separator", "dictionary_splat_pattern"):
                        break
                    if parameter.type == "list_splat_pattern":
                        varargs = True  # `*keys`: every argument from here on lands in it
                        ident = next((c for c in parameter.named_children if c.type == "identifier"), None)
                        names.append(None if ident is None else _text(ident))
                        stringy.append(True)
                        break
                    if parameter.type == "positional_separator":
                        continue
                    if parameter.type == "identifier":
                        ident, annotation, default = parameter, None, False
                    else:
                        ident = parameter.child_by_field_name("name") or next(
                            (c for c in parameter.named_children if c.type == "identifier"), None
                        )
                        annotation = parameter.child_by_field_name("type")
                        default = parameter.type in ("default_parameter", "typed_default_parameter")
                    names.append(None if ident is None else _text(ident))
                    kind = _annotation_name(annotation)
                    stringy.append(kind is None or kind not in _KEY_NON_STRING)
                    required += not default
                if _bound_method(definition) and names:
                    names, stringy = names[1:], stringy[1:]
                    required = max(required - 1, 0)
                found.append(
                    key_proof.Declaration(
                        path,
                        definition.start_point[0] + 1,
                        tuple(names),
                        tuple(stringy),
                        definition.child_by_field_name("body"),
                        definition,
                        (0, None),  # keyword arguments make a positional count no bound
                        path,
                        _class_body(definition) is None,
                        varargs,
                    )
                )
        self._declared[name] = (found, unparsed)
        return found, unparsed

    def uses(self, declaration, parameter: str) -> list[Node]:
        found = []
        for node in _walk(declaration.body):
            if node.type != "identifier" or _text(node) != parameter:
                continue
            parent = node.parent
            if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node:
                continue
            if parent is not None and parent.type == "keyword_argument" and parent.child_by_field_name("name") == node:
                continue
            found.append(node)
        return found

    def redeclares(self, node: Node) -> bool:
        parent = node.parent
        while parent is not None and parent.type in ("pattern_list", "tuple_pattern", "list_pattern", "parenthesized_expression"):
            parent = parent.parent
        if parent is None:
            return False
        if parent.type in ("assignment", "augmented_assignment") and parent.child_by_field_name("left") is not None and (
            parent.child_by_field_name("left").start_byte <= node.start_byte < parent.child_by_field_name("left").end_byte
        ):
            return True
        if parent.type in ("for_statement", "for_in_clause") and parent.child_by_field_name("left") is not None and (
            parent.child_by_field_name("left").start_byte <= node.start_byte < parent.child_by_field_name("left").end_byte
        ):
            return True
        return parent.type in ("global_statement", "nonlocal_statement", "as_pattern_target", "named_expression")

    def in_closure(self, node: Node, declaration) -> bool:
        parent = node.parent
        while parent is not None and parent.id != declaration.node.id:
            if parent.type in _KEY_SCOPES:
                return True
            parent = parent.parent
        return False

    def unwrap(self, node: Node) -> Node:
        while node.parent is not None and node.parent.type == "parenthesized_expression":
            node = node.parent
        return node

    def index_read(self, node: Node) -> Node | None:
        parent = node.parent
        if parent is not None and parent.type == "subscript" and parent.child_by_field_name("subscript") == node:
            return parent
        return None

    def overrides_index(self, repo_dir: str, tests: bool) -> bool:
        if self._indexers is None:
            self._indexers = any(
                (tests or not self.is_test(path, repo_dir))
                for path, _text_ in self._files(repo_dir, re.compile(r"\bdef\s+__(?:getitem|missing)__\b"))
            )
        return self._indexers

    def call_site(self, node: Node):
        arguments = node.parent
        if arguments is None or arguments.type != "argument_list":
            return None
        call = arguments.parent
        if call is None or call.type != "call":
            return None
        positional = []
        for item in arguments.named_children:
            if item.type in ("keyword_argument", "comment"):
                continue
            if item.type in ("list_splat", "dictionary_splat"):
                return None
            positional.append(item)
        function = call.child_by_field_name("function")
        if function is None or function.type not in ("identifier", "attribute"):
            return None
        name = _text(function) if function.type == "identifier" else _text(function.child_by_field_name("attribute"))
        ids = [c.id for c in positional]
        return (name, ids.index(node.id), call) if node.id in ids else None

    def place(self, node: Node, declaration) -> str | None:
        node = self.unwrap(node)
        while node.parent is not None and node.parent.type in ("await", "parenthesized_expression"):
            node = node.parent
        parent = node.parent
        if parent is None:
            return None
        if parent.type == "return_statement":
            return "result"
        if parent.type == "expression_statement" and node.type == "call":
            return "discarded"
        return None

    def arguments(self, call: Node) -> list[Node]:
        arguments = call.child_by_field_name("arguments")
        items = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
        return [c for c in items if c.type != "keyword_argument"] + [
            c.child_by_field_name("value") or c for c in items if c.type == "keyword_argument"
        ]

    def reaches(self, call: Node, candidate, caller) -> bool:
        """A bare call runs functions; one on ``self`` or a value, methods; one on an imported
        module, its functions."""
        function = call.child_by_field_name("function")
        if function is not None and function.type == "attribute":
            receiver = function.child_by_field_name("object")
            on_module = receiver is not None and receiver.type in ("identifier", "attribute") and _text(receiver) != "self" and (
                _imported(caller.node, _text(receiver).split(".")[0]) and self._resolve(receiver, caller) is None
            )
            return candidate.top_level == on_module
        return candidate.top_level

    def only_repository(self, call: Node, declaration, repo_dir: str) -> bool:
        """A bare call of a function the same module defines, or ``self.m(…)`` of a method
        the same class defines."""
        function = call.child_by_field_name("function")
        candidates, _ = self.declarations(repo_dir, _text(function).rsplit(".", 1)[-1]) if function is not None else ([], None)
        if function is not None and function.type == "identifier":
            return any(c.path == declaration.path and c.top_level for c in candidates) and not _imported(declaration.node, _text(function))
        if function is not None and function.type == "attribute":
            receiver = function.child_by_field_name("object")
            owner = _class_body(declaration.node)
            if receiver is not None and receiver.type == "identifier" and _text(receiver) == "self" and owner is not None:
                return any(_class_body(c.node) is not None and _class_body(c.node).id == owner.id for c in candidates) and not _class_bases(owner)
        return False

    def _resolve(self, expression: Node, declaration) -> tuple[str | None, Node | None] | None:
        """``(declared class, value)`` a name or ``self.name`` is bound to, or None."""
        definition = declaration.node
        if expression.type == "attribute":
            obj = expression.child_by_field_name("object")
            attr = expression.child_by_field_name("attribute")
            owner = _class_body(definition)
            if obj is None or attr is None or obj.type != "identifier" or _text(obj) != "self" or owner is None:
                return None
            return _instance_attribute(owner, _text(attr))
        if expression.type != "identifier":
            return None
        name = _text(expression)
        parameters = definition.child_by_field_name("parameters")
        for parameter in [] if parameters is None else parameters.named_children:
            ident = parameter if parameter.type == "identifier" else parameter.child_by_field_name("name") or next(
                (c for c in parameter.named_children if c.type == "identifier"), None
            )
            if ident is not None and _text(ident) == name:
                return _annotation_name(parameter.child_by_field_name("type")), None
        body = declaration.body
        found = _assigned(body, name, expression.start_byte) if body is not None else None
        if found is not None:
            return found
        module = definition
        while module.parent is not None:
            module = module.parent
        if _imported(module, name):
            return None
        return _assigned(module, name, None, top_only=True)

    def receiver_refusal(self, call: Node, declaration, repo_dir: str) -> str | None:
        function = call.child_by_field_name("function")
        if function is None or function.type != "attribute":
            return "on no object this can resolve"
        receiver = function.child_by_field_name("object")
        while receiver is not None and receiver.type == "parenthesized_expression" and receiver.named_children:
            receiver = receiver.named_children[0]
        if receiver is None:
            return "on no object this can resolve"
        label = _text(receiver)
        found = self._resolve(receiver, declaration)
        if found is None:
            return f"on `{label}`, which resolves to no parameter, local or attribute this can read"
        kind, value = found
        kind = kind or _constructed(value)
        if kind is None:
            return f"on `{label}`, whose class is neither annotated nor a constructor call"
        if kind in _KEY_STRING_TYPES:
            return f"on `{label}`, a `{kind}`, which holds or tests strings rather than reading flags"
        method = function.child_by_field_name("attribute")
        if method is not None and self._dynamic_member(repo_dir, kind, _text(method)):
            return f"on `{label}`, whose class may supply `{_text(method)}` dynamically (`__getattr__`, or an attribute holding a callable)"
        return None

    def _dynamic_member(self, repo_dir: str, kind: str, method: str) -> bool:
        """Whether a repository class named ``kind`` defines ``__getattr__`` or
        ``__getattribute__``, or binds ``method`` as a class attribute or ``self.<method>``
        rather than declaring it with ``def``."""
        key = f"{kind}\0{method}"
        if key not in self._dynamic:
            dynamic = False
            for path, text in self._files(repo_dir, _word(kind)):
                for owner in _walk(parse(text)):
                    if owner.type != "class_definition" or (owner.child_by_field_name("name") is None) or _text(owner.child_by_field_name("name")) != kind:
                        continue
                    for node in _walk(owner):
                        if node.type == "function_definition" and _text(node.child_by_field_name("name")) in ("__getattr__", "__getattribute__"):
                            dynamic = True
                        elif node.type == "assignment":
                            left = node.child_by_field_name("left")
                            if left is not None and _text(left) in (method, f"self.{method}", f"cls.{method}"):
                                dynamic = True
            self._dynamic[key] = dynamic
        return bool(self._dynamic[key])

    def declared_return(self, declaration) -> tuple[str, bool] | None:
        return None  # Python checks no types

    def callee_name(self, call: Node) -> str:
        function = call.child_by_field_name("function")
        if function is None:
            return ""
        if function.type == "identifier":
            return _text(function)
        if function.type == "attribute":
            attribute = function.child_by_field_name("attribute")
            return _text(attribute) if attribute is not None else ""
        return ""

    def body_parts(self, declaration):
        body = declaration.body
        if body is None or body.type != "block":
            return None
        return [c for c in body.named_children if c.type != "comment"], None

    def classify(self, statement: Node, declaration) -> tuple:
        kind = statement.type
        if kind == "return_statement":
            exprs = [c for c in statement.named_children if c.type != "comment"]
            return ("return", [_text(e) for e in exprs if e.type == "identifier"], exprs)
        if kind == "pass_statement":
            return ("skip",)
        if kind == "expression_statement" and len(statement.named_children) == 1:
            inner = statement.named_children[0]
            if inner.type == "string":
                return ("skip",)  # a docstring
            if inner.type == "call":
                return ("call", inner)
            if inner.type == "assignment":
                left, right = inner.child_by_field_name("left"), inner.child_by_field_name("right")
                if left is not None and left.type == "identifier" and right is not None and inner.child_by_field_name("type") is None:
                    return ("bind", [_text(left)], right)
                if left is not None and left.type == "identifier" and right is not None:
                    return ("bind", [_text(left)], right)
        return ("other",)

    def inert(self, node: Node, declaration, names: frozenset[str]) -> bool:
        while node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
        if node.type in ("integer", "float", "true", "false", "none"):
            return True
        if node.type == "string":
            return all(
                len(i.named_children) == 1 and i.named_children[0].type == "identifier"
                and self.inert(i.named_children[0], declaration, names)
                for i in node.named_children if i.type == "interpolation"
            ) and not any(c.type == "interpolation" and len(c.named_children) != 1 for c in node.named_children)
        if node.type == "concatenated_string":
            return all(self.inert(c, declaration, names) for c in node.named_children)
        if node.type == "identifier":
            return _text(node) in names or self._plain_parameter(declaration, _text(node))
        if node.type == "binary_operator" and len(node.named_children) == 2 and any(_text(c) in ("+", "%") for c in node.children):
            return all(self.inert(c, declaration, names) for c in node.named_children)
        return False

    def _plain_parameter(self, declaration, name: str) -> bool:
        """A parameter annotated with a builtin scalar type, whose printing runs no ``__str__``
        of the repository's."""
        parameters = declaration.node.child_by_field_name("parameters")
        for item in parameters.named_children if parameters is not None else ():
            if item.type in ("typed_parameter", "typed_default_parameter"):
                ident = next((c for c in item.named_children if c.type == "identifier"), None)
                kind = item.child_by_field_name("type")
                if ident is not None and _text(ident) == name:
                    return kind is not None and _text(kind) in ("str", "int", "bool", "float")
        return False

    def mentions(self, node: Node, name: str) -> bool:
        return any(n.type == "identifier" and _text(n) == name for n in _walk(node))

    def returns(self, declaration, allowed: set[int]) -> int:
        count = 0
        stack = [declaration.body]
        while stack:
            node = stack.pop()
            if node.id in allowed or node.type in ("function_definition", "lambda", "class_definition"):
                continue
            if node.type == "return_statement":
                count += 1
            stack.extend(node.named_children)
        return count

    def lock(self, call: Node, declaration) -> bool:
        return False

    def sink(self, call: Node, declaration, repo_dir: str, inert: frozenset[str] = frozenset()) -> bool:
        """``print(…)``, ``logging.<level>(…)`` through ``import logging``, or ``<name>.<level>(…)``
        on a module-level ``<name> = logging.getLogger(…)`` bound nowhere else, every argument
        inert (:meth:`inert`), in a repository that neither assigns to ``logging``'s names nor
        subclasses its ``Handler`` (either would run its code on every log call)."""
        function = call.child_by_field_name("function")
        arguments = call.child_by_field_name("arguments")
        items = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
        values = [i.child_by_field_name("value") if i.type == "keyword_argument" else i for i in items]
        if any(v is None or not self.inert(v, declaration, inert) for v in values):
            return False
        root = declaration.node
        while root.parent is not None:
            root = root.parent
        if function is not None and function.type == "identifier":
            return _text(function) == "print" and _py_binds(root, "print") == []
        if function is None or function.type != "attribute":
            return False
        receiver = function.child_by_field_name("object")
        attribute = function.child_by_field_name("attribute")
        if receiver is None or attribute is None or receiver.type != "identifier" or _text(attribute) not in _PY_LOG_LEVELS:
            return False
        if _logging_rewired(repo_dir):
            return False
        bindings = _py_binds(root, _text(receiver))
        if len(bindings) != 1:
            return False
        binding = bindings[0]
        if _text(receiver) == "logging" and binding.type == "import_statement" and re.fullmatch(r"import\s+logging", _text(binding).strip()):
            return True
        if binding.type != "assignment":
            return False
        value = binding.child_by_field_name("right")
        callee = value.child_by_field_name("function") if value is not None and value.type == "call" else None
        if callee is None or _text(callee) != "logging.getLogger":
            return False
        imports = _py_binds(root, "logging")
        return len(imports) == 1 and imports[0].type == "import_statement" and re.fullmatch(r"import\s+logging", _text(imports[0]).strip()) is not None

    def sdk_module_read(self, call: Node, position: int, path: str, repo_dir: str) -> bool | str:
        """Whether a call in the file at ``path``, handed the key at ``position``, is a known SDK's own function reading
        it there, through the file's import (:mod:`flag_cleanup.python_sdk_modules`), or why
        such a call still refuses; False for any other call."""
        from flag_cleanup import python_sdk_modules, sdk_signatures

        read = python_sdk_modules.read_of(call, path, repo_dir)
        if read is None or sdk_signatures.PYTHON_MODULE_READS[read].position != position:
            return False
        others = [a for i, a in enumerate(self.arguments(call)) if i != position]
        subscripts = not self.overrides_index(repo_dir, True)
        for argument in others:
            if not python_sdk_modules.plain_argument(argument, subscripts):
                return (
                    f"hands `{self.callee_name(call)}`, beside the key, `{_text(argument)[:60]}`, "
                    "which may run code that folding the read would stop"
                )
        return True

    def typed_sdk_read(self, call: Node, name: str, position: int, declaration, repo_dir: str, extensions: bool = True) -> bool:
        """A known SDK read on a receiver annotated (or constructed) as the SDK's class, which the
        module imports from the SDK, handed besides the key only what :meth:`inert_sibling`
        accepts or a context the SDK's own constructor builds (``Context.builder("k").build()``).
        Python enforces no types, so the siblings are still read; only the constructor is added."""
        from flag_cleanup import key_proof, sdk_signatures

        function = call.child_by_field_name("function")
        receiver = function.child_by_field_name("object") if function is not None and function.type == "attribute" else None
        found = self._resolve(receiver, declaration) if receiver is not None else None
        kind = (found[0] or _constructed(found[1])) if found is not None else None
        if not kind:
            return False
        reads = [r for r in sdk_signatures.python_reads(kind) if r.reads.get(name) == position]
        if extensions and any(r.sdk in sdk_signatures.EXTENSIBLE for r in reads) and key_proof.repository_extends_sdk(repo_dir, "python", (".py",)):
            reads = [r for r in reads if r.sdk not in sdk_signatures.EXTENSIBLE]
        module = _read(declaration.path) or ""
        if not reads or key_proof.repository_declares_type(repo_dir, (".py",), kind, r"^[ \t]*class[ \t]+{name}\b"):
            return False
        root = parse(module)
        if not any(_last_binding_imports(root, kind, r.origins) for r in reads):
            return False
        items = self.arguments(call)
        reads = [
            r for r in reads
            if r.boolean_argument is None or (r.boolean_argument < len(items) and items[r.boolean_argument].type in ("true", "false"))
        ]
        if not reads:
            return False
        others = [a for i, a in enumerate(self.arguments(call)) if i != position]
        return all(self.inert_sibling(a, declaration, repo_dir) or _sdk_context(a, module) for a in others)

    def inert_sibling(self, argument: Node, declaration, repo_dir: str) -> bool:
        while argument.type == "parenthesized_expression" and argument.named_children:
            argument = argument.named_children[0]
        if argument.type in _KEY_LITERALS:
            return True
        if argument.type == "unary_operator" and argument.named_children and argument.named_children[-1].type in _KEY_LITERALS:
            return True
        found = self._resolve(argument, declaration) if argument.type in ("identifier", "attribute") else None
        if found is None:
            return False
        kind, value = found
        if kind is not None:
            return kind not in _KEY_STRING_TYPES and kind != "str"
        if value is not None and value.type in _KEY_LITERALS:
            return True
        built = _constructed(value)
        return built is not None and built not in _KEY_STRING_TYPES

    def describe(self, node: Node) -> str:
        parent = node.parent
        kind = parent.type if parent is not None else ""
        if kind == "binary_operator":
            op = _text(parent.child_by_field_name("operator")) if parent.child_by_field_name("operator") is not None else "?"
            return "builds another string from the key (`+`)" if op == "+" else f"uses the key as an operand of `{op}`"
        if kind in ("comparison_operator", "boolean_operator", "not_operator"):
            return "compares the key"
        if kind == "interpolation":
            return "interpolates the key into a string"
        if kind == "attribute":
            called = parent.parent is not None and parent.parent.type == "call"
            attr = parent.child_by_field_name("attribute")
            return f"calls `{_text(attr)}` on the key" if called and attr is not None else "reads an attribute of the key"
        if kind in ("match_statement", "case_clause", "case_pattern"):
            return "branches on the key (`match`)"
        if kind == "subscript":
            return "indexes into the key"
        if kind in ("assignment", "expression_list", "pattern_list"):
            return "binds the key to another name"
        if kind in ("argument_list", "keyword_argument"):
            return "hands the key to a call this cannot follow (by keyword, or beside a splat)"
        return f"uses the key in a `{kind}`" if kind else "uses the key where this cannot follow"

    def key_calls(self, path: str, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int], opaque: list | None = None,
        declared: "python_declared_key.Declared | None" = None,
    ):
        text = _read(path)
        if text is None:
            return None
        root = parse(text)
        if root.has_error:
            return None
        found: dict[int, set[int]] = {}
        names = python_locals.Lazy(path, text)
        for node in _walk(root):
            if node.type != "call":
                continue
            function = node.child_by_field_name("function")
            if function is None or function.type not in ("identifier", "attribute"):
                continue
            name = _text(function) if function.type == "identifier" else _text(function.child_by_field_name("attribute"))
            if name != accessor:
                continue
            items = _call_items(node)
            positional = [c for c in items if c.type != "keyword_argument"]
            for position in positions:
                if position >= len(positional):
                    continue
                if _hands_key_py(positional[position], key, constants, names, opaque):
                    found.setdefault(position, set()).add(len(items))
            if _key_keywords(items, positions, key, constants, names, path, declared, opaque):
                for position in range(8):  # by keyword: whichever parameter it names
                    found.setdefault(position, set()).add(len(items))
        return found


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _class_body(definition: Node) -> Node | None:
    """The class a function is directly a method of, or None."""
    parent = definition.parent
    if parent is not None and parent.type == "decorated_definition":
        parent = parent.parent
    if parent is not None and parent.type == "block" and parent.parent is not None and parent.parent.type == "class_definition":
        return parent.parent
    return None


def _bound_method(definition: Node) -> bool:
    """Whether a method's first parameter is its receiver (not a ``@staticmethod``)."""
    if _class_body(definition) is None:
        return False
    parent = definition.parent
    return "staticmethod" not in {d.rsplit(".", 1)[-1] for d in _decorator_names(definition)}


#: Decorators that leave what a function does with its arguments alone.
_NEUTRAL_DECORATORS = frozenset(
    {"staticmethod", "classmethod", "property", "cache", "lru_cache", "wraps", "overload",
     "abstractmethod", "functools.cache", "functools.lru_cache", "functools.wraps",
     "typing.overload", "abc.abstractmethod", "builtins.staticmethod", "builtins.classmethod", "builtins.property"}
)


def _decorator_nodes(definition: Node) -> list[Node]:
    parent = definition.parent
    if parent is None or parent.type != "decorated_definition":
        return []
    return [c for c in parent.named_children if c.type == "decorator"]


def _decorator_names(definition: Node) -> list[str]:
    """Each decorator of a function, as written without ``@`` and without its call's arguments."""
    parent = definition.parent
    if parent is None or parent.type != "decorated_definition":
        return []
    names = []
    for decorator in _decorator_nodes(definition):
        expression = decorator.named_children[0] if decorator.named_children else decorator
        if expression.type == "call":
            expression = expression.child_by_field_name("function") or expression
        names.append(_text(expression).strip())
    return names


def _class_or_module_level(node: Node) -> bool:
    """Whether an assignment binds at module level or directly in a class body."""
    statement = node.parent
    holder = statement.parent if statement is not None else None
    if holder is None:
        return False
    if holder.type == "module":
        return True
    return holder.type == "block" and holder.parent is not None and holder.parent.type == "class_definition"


def _class_bases(owner: Node) -> bool:
    supers = owner.child_by_field_name("superclasses")
    return supers is not None and any(_text(c) not in ("object",) for c in supers.named_children)


_PY_LOG_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})


_PY_BINDING_FIELDS = frozenset(
    {("assignment", "left"), ("augmented_assignment", "left"), ("for_statement", "left"), ("for_in_clause", "left"),
     ("named_expression", "name"), ("function_definition", "name"), ("class_definition", "name"), ("as_pattern", "alias")}
)
_PY_BINDING_ANCESTORS = frozenset(
    {"parameters", "lambda_parameters", "global_statement", "nonlocal_statement", "delete_statement", "case_pattern", "except_clause"}
)


def _py_binding_holder(identifier: Node) -> Node | None:
    """The node that binds ``identifier`` when it is (or may be) a binding, else None."""
    ancestor = identifier.parent
    while ancestor is not None:
        if ancestor.type in _PY_BINDING_ANCESTORS:
            return ancestor
        ancestor = ancestor.parent
    node = identifier
    while node.parent is not None:
        parent = node.parent
        index = next(i for i, c in enumerate(parent.children) if c.id == node.id)
        field_name = parent.field_name_for_child(index)
        if (parent.type, field_name) in _PY_BINDING_FIELDS:
            return parent
        if parent.type in ("pattern_list", "tuple_pattern", "list_pattern", "tuple", "list", "parenthesized_expression", "expression_list", "list_splat_pattern"):
            node = parent
            continue
        return None
    return None


def _py_binds(root: Node, name: str) -> list[Node]:
    """Every node of the module that may bind ``name`` anywhere in it: an import naming it,
    a ``*`` import, an assignment, a ``def``/``class``, a parameter list, a loop target."""
    found: list[Node] = []
    word = re.compile(rf"\b{re.escape(name)}\b")
    for node in _walk(root):
        if node.type in ("import_statement", "import_from_statement"):
            if word.search(_text(node)) or any(c.type == "wildcard_import" for c in node.named_children):
                found.append(node)
            continue
        if node.type == "identifier" and _text(node) == name:
            parent = node.parent
            while parent is not None and parent.type not in ("import_statement", "import_from_statement"):
                parent = parent.parent
            if parent is not None:
                continue
            holder = _py_binding_holder(node)
            if holder is not None:
                found.append(holder)
    return found


def _logging_rewired(repo_dir: str) -> bool:
    """Whether a Python file of the repository assigns to one of ``logging``'s names
    (``logging.info = …``) or subclasses its ``Handler``: a log call may then run its code."""
    from flag_cleanup import source_index

    memo = source_index.run_memo("wrapper_python.logging_rewired")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    pattern = re.compile(r"^\s*logging\.[\w.]+\s*=(?!=)|\(\s*(?:logging\.)?(?:Stream|File|Null|Buffering|Memory|Queue)?Handler\s*[,)]", re.M)
    found = False
    for source in source_index.files(repo_dir, (".py",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "logging" in text or "Handler" in text:
            if pattern.search(text):
                found = True
                break
    if memo is not None:
        memo[key] = found
    return found


def _last_binding_imports(root: Node, name: str, origins: tuple[str, ...]) -> bool:
    """Whether the module's LAST top-level binding of ``name`` (an import, an assignment, a
    class or a function) is ``from <origin> import name`` for one of ``origins``."""
    last = None
    for node in root.named_children:
        target = node
        if node.type == "decorated_definition" and node.named_children:
            target = node.named_children[-1]
        if target.type in ("import_from_statement", "import_statement"):
            for child in target.named_children:
                if child.type == "aliased_import":
                    alias = child.child_by_field_name("alias")
                    if alias is not None and _text(alias) == name:
                        last = ("alias", target)
                elif child.type == "dotted_name" and child != target.child_by_field_name("module_name") and _text(child).split(".")[-1] == name:
                    last = ("import", target) if target.type == "import_from_statement" else ("other", target)
        elif target.type in ("class_definition", "function_definition"):
            named = target.child_by_field_name("name")
            if named is not None and _text(named) == name:
                last = ("other", target)
        elif target.type == "expression_statement" and target.named_children and target.named_children[0].type == "assignment":
            left = target.named_children[0].child_by_field_name("left")
            if left is not None and name in {_text(n) for n in _walk(left) if n.type == "identifier"}:
                last = ("other", target)
    if last is None or last[0] != "import":
        return False
    module = last[1].child_by_field_name("module_name")
    return module is not None and _text(module) in origins


def _imports_from(module: str, name: str, origins: tuple[str, ...]) -> bool:
    """Whether a module's text imports ``name`` from one of the ``origins`` modules
    (``from ldclient import LDClient``, ``from ldclient.client import LDClient``)."""
    return any(
        re.search(rf"^[ \t]*from[ \t]+{re.escape(origin)}[ \t]+import[ \t]+(?:\([^)]*|[^\n]*)\b{re.escape(name)}\b(?![ \t]+as\b)", module, re.M)
        for origin in origins
    )


def _sdk_context(argument: Node, module: str) -> bool:
    """Whether ``argument`` is a call of an SDK's context constructor the module imports:
    ``Context.create("k")``, ``Context.builder("k").build()``, ``EvaluationContext(…)``."""
    from flag_cleanup import sdk_signatures

    node = argument
    while node.type == "call":
        function = node.child_by_field_name("function")
        if function is None:
            return False
        if function.type == "identifier":
            head = _text(function)
            break
        if function.type != "attribute":
            return False
        node = function.child_by_field_name("object")
        if node is None:
            return False
        if node.type == "identifier":
            head = _text(node)
            break
    else:
        return False
    origins = sdk_signatures.PYTHON_CONTEXTS.get(head)
    return origins is not None and _imports_from(module, head, origins)


def _imported(scope: Node, name: str) -> bool:
    """Whether the module around ``scope`` imports something bound to ``name``."""
    module = scope
    while module.parent is not None:
        module = module.parent
    for node in module.named_children:
        if node.type in ("import_statement", "import_from_statement", "future_import_statement"):
            for child in _walk(node):
                if child.type in ("dotted_name", "identifier") and _text(child).split(".")[0] == name:
                    return True
    return False


def _assigned(scope: Node, name: str, before: int | None, top_only: bool = False) -> tuple[str | None, Node | None] | None:
    """The one assignment of ``name`` in ``scope`` (before byte ``before``): ``(annotated
    class, value)``; None when there is none or more than one."""
    hits: list[tuple[str | None, Node | None]] = []
    nodes = scope.named_children if top_only else _walk(scope)
    for node in nodes:
        statement = node
        if top_only and node.type == "expression_statement" and node.named_children:
            statement = node.named_children[0]
        if statement.type != "assignment":
            continue
        left = statement.child_by_field_name("left")
        if left is None or left.type != "identifier" or _text(left) != name:
            continue
        if before is not None and statement.start_byte >= before:
            continue
        hits.append((_annotation_name(statement.child_by_field_name("type")), statement.child_by_field_name("right")))
    return hits[0] if len(hits) == 1 else None


def _instance_attribute(owner: Node, name: str) -> tuple[str | None, Node | None] | None:
    """What ``self.<name>`` is bound to in a class: its class-level annotation, or its one
    assignment in ``__init__`` (a constructor call, or an annotated parameter of it)."""
    body = owner.child_by_field_name("body")
    hits: list[tuple[str | None, Node | None]] = []
    for member in [] if body is None else body.named_children:
        if member.type == "expression_statement" and member.named_children and member.named_children[0].type == "assignment":
            assignment = member.named_children[0]
            left = assignment.child_by_field_name("left")
            if left is not None and left.type == "identifier" and _text(left) == name:
                hits.append((_annotation_name(assignment.child_by_field_name("type")), assignment.child_by_field_name("right")))
    for definition in [] if body is None else body.named_children:
        if definition.type == "decorated_definition":
            definition = definition.child_by_field_name("definition") or definition
        if definition.type != "function_definition":
            continue
        for node in _walk(definition):
            if node.type != "assignment":
                continue
            left = node.child_by_field_name("left")
            if not (left is not None and left.type == "attribute" and _text(left) == f"self.{name}"):
                continue
            right = node.child_by_field_name("right")
            kind = _annotation_name(node.child_by_field_name("type"))
            if kind is None and right is not None and right.type == "identifier":
                parameters = definition.child_by_field_name("parameters")
                for parameter in [] if parameters is None else parameters.named_children:
                    ident = parameter.child_by_field_name("name") or next(
                        (c for c in parameter.named_children if c.type == "identifier"), None
                    ) if parameter.type != "identifier" else parameter
                    if ident is not None and _text(ident) == _text(right):
                        kind = _annotation_name(parameter.child_by_field_name("type"))
                        right = None
                        if kind is None:
                            return None  # an unannotated parameter: anything
            hits.append((kind, right))
    if len(hits) != 1:
        return None
    if _class_bases(owner) and hits[0] == (None, None):
        return None
    return hits[0]


def _last_identifier_py(argument: Node) -> list[str]:
    last = argument
    if last.type == "attribute":
        last = last.child_by_field_name("attribute") or last
    return [_text(last)] if last.type == "identifier" else []


def _call_items(call: Node) -> list[Node]:
    """A call's arguments, comments left out."""
    arguments = call.child_by_field_name("arguments")
    return [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]


def _keyword_values(items: list[Node]) -> list[Node]:
    """The values of a call's keyword arguments: each may be handed to a key parameter."""
    return [
        value
        for value in (c.child_by_field_name("value") for c in items if c.type == "keyword_argument")
        if value is not None
    ]


def _key_keywords(
    items: list[Node], positions: frozenset[int], key: str, constants: frozenset[str], names: "python_locals.Lazy", path: str,
    declared: "python_declared_key.Declared | None", opaque: list | None = None,
) -> list[Node]:
    """A call's keyword values that may hand the key: whatever fills the key's position, a keyword
    may name the parameter the method reads as the key, unless the customer ``declared`` where it is
    (:mod:`flag_cleanup.python_declared_key`)."""
    handed = [v for v in _keyword_values(items) if _hands_key_py(v, key, constants, names, opaque)]
    return python_declared_key.keywords(items, handed, positions, key, path, names, declared)


def _hands_key_py(
    argument: Node, key: str, constants: frozenset[str], names: "python_locals.Lazy | python_locals.Locals | None", opaque: list | None = None
) -> bool:
    """Whether an argument may hand the key: it spells it, or is one of ``constants``.

    A bare name that resolves to a function-local binding (``names``,
    :mod:`flag_cleanup.python_locals`) is asked through its bindings instead: it hands the
    key when one spells it, or reads one of ``constants``. ``opaque``, when given, collects
    the names whose holding the key only the flag's constants can tell."""
    if argument.type == "identifier" and names is not None:
        held = names.held(argument.start_point[0] + 1, argument.start_point[1], key, _text(argument))
        if held is not None:
            if opaque is not None:
                opaque.extend(held.names)
            return held.spells or any(n in constants for n in held.names)
    if opaque is not None:
        opaque.extend(_last_identifier_py(argument))
    return _spells_key_py(argument, key, constants)


def _spells_key_py(argument: Node, key: str, constants: frozenset[str]) -> bool:
    if argument.type == "string":
        parts = [c for c in argument.named_children if c.type not in ("string_start", "string_end")]
        return len(parts) == 1 and parts[0].type == "string_content" and _text(parts[0]) == key
    last = argument
    if last.type == "attribute":
        last = last.child_by_field_name("attribute") or last
    return last.type == "identifier" and _text(last) in constants
