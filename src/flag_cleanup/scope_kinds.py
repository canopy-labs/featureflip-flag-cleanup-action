"""What removed code decided about the whole function around it (Python, PHP).

A few statements act on the function they stand in, not on the branch:

* a ``yield`` makes the function a generator. Without its last one, calling it
  runs the body and returns ``None``/``null``, so ``for x in f()`` raises;
* a Python ``global`` or ``nonlocal`` binds the name for the whole function.
  Without it, an assignment that stays writes a new local instead;
* the statement before a bare string keeps that string from being the
  docstring.

A fold that deletes the branch they stand in deletes that decision with it. So
:func:`mark` writes, before the engine runs, a numbered mark into every
function holding one of these, and :func:`restore` takes the marks out again
right after. A mark that is gone went with its function. One that is still
there says which function of the original this one was, however many share its
name or have none, and what that one had and this one lost is written back: a
``yield`` that yields nothing at the end of the body, the declaration at the
top. Where neither can be written (a lambda has no statements) the caller is
given a reason to refuse.

The mark is a comment on the line of the ``def`` or ``class`` (in PHP, between
the parentheses). Several passes judge the marked text while the engine runs:
the first parameter is the object a method's ``self._on`` is read from, a class
with a base may inherit anything, a first statement may be a docstring. A
comment is none of these, and the body stays as it is, so the same comments and
blank lines go with a deleted statement as without a mark.
"""

from __future__ import annotations

import re
import symtable
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import syntax

LANGUAGES = frozenset({"python", "php"})

#: The definitions whose ``body`` is a scope of its own, by grammar.
_SCOPES = {
    "python": {"function_definition": "function", "lambda": "lambda", "class_definition": "class"},
    "php": {
        "function_definition": "function",
        "method_declaration": "function",
        "anonymous_function": "closure",
        "anonymous_function_creation_expression": "closure",
        "arrow_function": "arrow function",
        "property_hook": "property hook",
        "class_declaration": "class",
        "trait_declaration": "class",
        "enum_declaration": "class",
        "interface_declaration": "class",
        "anonymous_class": "class",
    },
}
_YIELDS = frozenset({"yield", "yield_expression"})
_DECLARES = {"global_statement": "global", "nonlocal_statement": "nonlocal"}

#: A file spelling none of these before the fold had nothing of the kind to lose.
_MENTIONS = {
    "python": re.compile(r"\b(?:yield|global|nonlocal)\b|(?:^[ \t]+|[:;][ \t]*)[rRuU]?[\"']", re.MULTILINE),
    "php": re.compile(r"\byield\b", re.IGNORECASE),
}


#: What a mark is called: the number of the scope it belongs to, then whether it
#: was added to a comment that was already there.
_MARK = re.compile(r"__ff_scope_(\d+)(_too)?__")

#: The same with everything written around it: a comment, a return annotation,
#: a lambda's parameter. ``_too`` keeps the customer's own ``#``.
_WRITTEN = re.compile(
    r"  # __ff_scope_\d+__| __ff_scope_\d+_too__|/\*__ff_scope_\d+__\*/"
    r"| -> __ff_scope_\d+__(?!\[)|(?<=lambda) __ff_scope_\d+__(?=:)|__ff_scope_\d+__, "
)
_WRAPPED = re.compile(r"__ff_scope_\d+__\[")


@dataclass(slots=True)
class _Scope:
    kind: str
    name: str
    node: Node
    #: The class whose name a private one (``__x``) is spelled with.
    owner: str = ""
    yields: bool = False
    declares: dict[str, str] = field(default_factory=dict)
    #: The block of each declaration standing inside a branch, by name.
    nested: dict[str, list[Node]] = field(default_factory=dict)
    #: Whether a bare string stands anywhere in it.
    strings: bool = False
    #: Whether a ``yield`` of it stands inside an expression that can fold.
    folds: bool = False
    #: The number of its mark.
    mark: int | None = None

    @property
    def body(self) -> Node:
        body = self.node.child_by_field_name("body")
        assert body is not None
        return body

    @property
    def shown(self) -> str:
        if self.name:
            return f"`{self.name}`"
        return f"an {self.kind}" if self.kind[0] in "aeiou" else f"a {self.kind}"


@dataclass(slots=True)
class _Loss:
    """What ``scope``, as the fold left it, no longer has."""

    scope: _Scope
    generator: bool
    declares: dict[str, str]
    docstring: bool


_NOT_WRITTEN = (
    "the fold deletes a statement that decides what a whole function is (its only `yield`, "
    "`global` or `nonlocal`), and it could not be written back. Move it out of the flag's "
    "branch, then run again"
)


def mark(source: str, language: str) -> str:
    """``source`` with a mark in each function that has something to lose.

    A ``global`` or ``nonlocal`` inside a branch is also written at the top of
    the body when the name is used outside that branch: the engine deletes an
    assignment nothing reads as a stranded local, and by the time it asks, the
    branch holding the declaration may be gone.
    """
    if language not in LANGUAGES or not _MENTIONS[language].search(source) or _MARK.search(source):
        return source
    data = source.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    for number, scope in enumerate(_scopes(source, language)):
        if scope.kind == "module" or not (scope.yields or scope.nested or (scope.strings and _docstring(scope) is None)):
            continue
        if lines := _held(scope):
            edits.append(_at_top(data, scope, lines))
        edits.extend(_written(data, scope, number, language))
    if not edits:
        return source
    result = _apply(data, edits)
    if language == "python" and _compiles(source) and not _compiles(result):
        return source
    return result


def _written(data: bytes, scope: _Scope, number: int, language: str) -> list[tuple[int, int, bytes]]:
    """The mark of ``scope``, by its ``number``."""
    name = f"__ff_scope_{number}__".encode()
    parameters = scope.node.child_by_field_name("parameters")
    if language == "php":
        at = scope.body.start_byte
        if parameters is not None and parameters.children and parameters.children[0].type == "(":
            at = parameters.children[0].end_byte
        return [(at, at, b"/*" + name + b"*/")]
    if scope.kind != "lambda":
        colon = _colon(scope)
        end = _line_end(data, colon.end_byte)
        rest = data[colon.end_byte : end].strip()
        if not rest:
            return [(end, end, b"  # " + name)]
        if rest.startswith(b"#"):
            return [(end, end, f" __ff_scope_{number}_too__".encode())]
    # The body stands on this line, so no comment has a place, and only an
    # expression can fold here.
    if not scope.folds and not scope.strings:
        return []
    if scope.kind == "function":
        returns = scope.node.child_by_field_name("return_type")
        if returns is None:
            return [(colon.start_byte, colon.start_byte, b" -> " + name)]
        return [
            (returns.start_byte, returns.start_byte, name + b"["),
            (returns.end_byte, returns.end_byte, b"]"),
        ]
    if scope.kind == "lambda":
        if parameters is None:
            at = scope.node.children[0].end_byte
            return [(at, at, b" " + name)]
        return [(parameters.start_byte, parameters.start_byte, name + b", ")]
    return []


def _colon(scope: _Scope) -> Node:
    return next(child for child in reversed(scope.node.children) if child.type == ":")


def _held(scope: _Scope) -> list[str]:
    """The declarations written at the top of ``scope`` while the engine runs."""
    if not scope.nested:
        return []
    spelled: dict[str, list[Node]] = {}
    stack = [scope.body]
    while stack:
        node = stack.pop()
        if node.type == "identifier":
            spelled.setdefault(_text(node), []).append(node)
        stack.extend(node.children)
    words: dict[str, list[str]] = {}
    for name, blocks in sorted(scope.nested.items()):
        if any(not any(b.start_byte <= n.start_byte < b.end_byte for b in blocks) for n in spelled.get(name, ())):
            words.setdefault(scope.declares[name], []).append(name)
    return [f"{word} {', '.join(names)}" for word, names in words.items()]


def restore(before: str, folded: str, language: str) -> tuple[str, str | None]:
    """``folded``, the engine's result for :func:`mark` of ``before``, without
    the marks and with what its functions lost written back; and a reason to
    refuse."""
    if not _MARK.search(folded):
        return folded, None
    marked, old = _scopes(folded, language), _scopes(before, language)
    was = {at: old[scope.mark] for at, scope in enumerate(marked) if scope.mark is not None}
    after = _unmarked(folded, marked, was)
    new = _scopes(after, language)
    if _MARK.search(after) or len(marked) != len(new):
        return before, _NOT_WRITTEN
    losses = _losses(was, new, language)
    if not losses:
        return after, None
    data = after.encode("utf-8")
    tables = _tables(after) if any(loss.declares for loss in losses) else {}
    edits: list[tuple[int, int, bytes]] = []
    for loss in losses:
        lost = _still_needed(loss, tables)
        if lost is None:
            return after, (
                f"the fold deletes a `global` or `nonlocal` statement of {loss.scope.shown} while the name "
                "is still used there, and the file does not compile as Python 3, so whether the "
                "statement is still needed cannot be told. Move it to the top of the function, "
                "then run again"
            )
        top = [f"{word} {', '.join(names)}" for word, names in lost.items()]
        if loss.docstring and not top:
            top = ["pass"]
        if top:
            edits.append(_at_top(data, loss.scope, top))
        if loss.generator:
            if language == "python":
                edit = _python_yield(data, loss.scope, modern=_compiles(after))
            else:
                edit = _php_yield(data, loss.scope)
            if edit is None:
                return after, (
                    f"the fold deletes the only `yield` of {loss.scope.shown} (line "
                    f"{loss.scope.node.start_point[0] + 1} of the result), which would stop being a "
                    "generator, and there is no place in it for a `yield` that yields nothing. Write it "
                    "as a function with a body, then run again"
                )
            edits.append(edit)
    if not edits:
        return after, None
    result = _apply(data, edits)
    if not _holds(was, result, after, language):
        return after, _NOT_WRITTEN
    return result, None


def _apply(data: bytes, edits: list[tuple[int, int, bytes]]) -> str:
    # Stable: of two insertions at one place, the outer function's is applied
    # first and so ends up behind the inner one's.
    for start, end, text in sorted(edits, key=lambda e: e[0], reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8")


def _unmarked(folded: str, scopes: list[_Scope], was: dict[int, _Scope]) -> str:
    """``folded`` without its marks and the declarations :func:`mark` wrote."""
    data = folded.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    for at, then in was.items():
        if lines := _held(then):
            edits.extend(_undeclared(data, scopes[at], lines, then))
        returns = scopes[at].node.child_by_field_name("return_type")
        if returns is not None and (wrapped := _WRAPPED.match(_text(returns))):
            edits.append((returns.start_byte, returns.start_byte + wrapped.end(), b""))
            edits.append((returns.end_byte - 1, returns.end_byte, b""))
    return _WRITTEN.sub("", _apply(data, edits))


def _undeclared(data: bytes, scope: _Scope, lines: list[str], then: _Scope) -> list[tuple[int, int, bytes]]:
    """Takes out the declarations ``lines`` that :func:`mark` wrote into ``then``."""
    statements = _statements(scope)
    first = 1 if _docstring(scope) is not None else 0
    ours = statements[first : first + len(lines)]
    if [_text(statement) for statement in ours] != lines:
        return []
    start, end = ours[0].start_byte, ours[-1].end_byte
    if len(ours) == len(statements):
        # Nothing else is left of the body.
        return [(start, end, b"pass")]
    line, stop = _line_start(data, start), _line_end(data, end)
    if behind := re.match(rb"[ \t]*;[ \t]*(?=[^\s#])", data[end:stop]):
        return [(start, end + behind.end(), b"")]
    if data[line:start].strip():
        return [(line + len(data[line:start].rstrip(b" \t;")), end, b"")]
    stop = data.find(b"\n", end) + 1 or len(data)
    if not _first_stays(then, first, scope, first + len(ours)):
        # A deleted first statement takes the blank lines above it along. The
        # declaration stood between them and the `def`, so they are still here.
        while blank := re.compile(rb"[ \t]*\r?\n").match(data, stop):
            stop = blank.end()
    return [(line, stop, b"")]


def _first_stays(before: _Scope, skipped: int, after: _Scope, passed: int) -> bool:
    """Whether what stands first in a body, behind its docstring, is what is
    left of the statement that stood there."""

    def first(scope: _Scope, count: int) -> Node | None:
        # A comment above the first statement stands beside the block, not in it.
        header = _colon(scope).end_point[0]
        above = [c for c in scope.node.children if c.type == "comment" and c.start_point[0] > header]
        for child in [*above, *scope.body.named_children]:
            if child.type != "comment" and count:
                count -= 1
            elif not count:
                return child
        return None

    old, new = first(before, skipped), first(after, passed)
    if old is None or new is None:
        return False
    if _text(new).split("\n", 1)[0].strip() in map(str.strip, _text(old).split("\n")):
        return True  # its branch took its place
    if old.type != new.type:
        return False
    if old.type != "if_statement":
        return _leaves(old)[:1] == _leaves(new)[:1]
    tests = [set(_leaves(node.child_by_field_name("condition"))) for node in (old, new)]
    return tests[1] <= tests[0]


def _losses(was: dict[int, _Scope], new: list[_Scope], language: str) -> list[_Loss]:
    found = []
    for at, then in was.items():
        now = new[at]
        loss = _Loss(
            now,
            then.yields and not now.yields,
            {name: word for name, word in then.declares.items() if name not in now.declares},
            language == "python" and _docstring(now) is not None and _docstring(then) is None,
        )
        if loss.generator or loss.declares or loss.docstring:
            found.append(loss)
    return found


def _holds(was: dict[int, _Scope], result: str, after: str, language: str) -> bool:
    """Whether ``result`` parses as well as ``after`` did and lost nothing."""
    if syntax._parse(result, language).has_error and not syntax._parse(after, language).has_error:
        return False
    if language == "python" and _compiles(after) and not _compiles(result):
        return False
    left = _losses(was, _scopes(result, language), language)
    tables = _tables(result) if any(loss.declares for loss in left) else {}
    return not any(loss.generator or loss.docstring or _still_needed(loss, tables) for loss in left)


def _compiles(source: str) -> bool:
    try:
        symtable.symtable(source.removeprefix("\ufeff"), "<file>", "exec")
    except (SyntaxError, ValueError):
        return False
    return True


# --- reading ------------------------------------------------------------------


def _scopes(source: str, language: str) -> list[_Scope]:
    """Every scope of ``source`` in the order they open, the module first."""
    root = syntax._parse(source, language)
    kinds = _SCOPES[language]
    found = [_Scope("module", "", root)]
    stack: list[tuple[Node, _Scope]] = [(root, found[0])]
    while stack:
        node, scope = stack.pop()
        body = None
        inner = scope
        kind = kinds.get(node.type) if node.is_named else None
        if kind is not None:
            body = node.child_by_field_name("body")
            if body is not None:
                name = _name(node)
                inner = _Scope(kind, name, node, name if kind == "class" else scope.owner)
                inner.mark = _marked(inner, language)
                found.append(inner)
        elif node.is_named and node.type in _YIELDS:
            scope.yields = True
            scope.folds = scope.folds or _in_folding(node, scope.node)
        elif language == "python" and node.type in _DECLARES:
            direct = scope.kind != "module" and node.parent == scope.body
            for name in node.named_children:
                if name.type == "identifier":
                    scope.declares[_text(name)] = _DECLARES[node.type]
                    if not direct and node.parent is not None:
                        scope.nested.setdefault(_text(name), []).append(node.parent)
        elif language == "python" and _bare_string(node):
            scope.strings = True
        for child in reversed(node.children):
            stack.append((child, inner if body is not None and child == body else scope))
    return found


def _marked(scope: _Scope, language: str) -> int | None:
    """The number of the mark :func:`_written` put on ``scope``."""
    fields = [scope.node.child_by_field_name(name) for name in ("return_type", "parameters")]
    places = [node for node in fields if node is not None]
    if language == "php":
        places = [node.children[0].next_sibling for node in places if node.children]
    places = [node for node in places if node is not None]
    places += [child for child in scope.node.children if child.type == "comment"]
    for place in places:
        text = _text(place)
        if place.type == "comment":
            found = _MARK.search(text)
        elif scope.kind == "function" and place == fields[0]:
            found = _MARK.match(text)
        else:
            found = _MARK.match(text) if scope.kind == "lambda" else None
        if found is not None:
            return int(found[1])
    return None


def _in_folding(node: Node, within: Node) -> bool:
    while (parent := node.parent) is not None and parent != within:
        if parent.type in ("conditional_expression", "boolean_operator"):
            return True
        node = parent
    return False


def _name(node: Node) -> str:
    name = node.child_by_field_name("name")
    return _text(name) if name is not None else ""


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def _leaves(node: Node | None) -> tuple[bytes, ...]:
    """The tokens under ``node``, without comments and layout."""
    if node is None:
        return ()
    out: list[bytes] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "comment":
            continue
        if current.child_count:
            stack.extend(reversed(current.children))
        else:
            out.append(current.text or b"")
    return tuple(out)


def _statements(scope: _Scope) -> list[Node]:
    return [child for child in scope.body.named_children if child.type != "comment"]


def _docstring(scope: _Scope) -> Node | None:
    if scope.kind not in ("function", "class"):
        return None
    first = next(iter(_statements(scope)), None)
    return first if first is not None and _bare_string(first) else None


def _bare_string(statement: Node) -> bool:
    if statement.type != "expression_statement" or statement.named_child_count != 1:
        return False
    value = statement.named_children[0]
    parts = value.named_children if value.type == "concatenated_string" else [value]
    return all(
        part.type == "string" and _text(part)[:1] in "\"'rRuU" and "f" not in _prefix(part) for part in parts
    )


def _prefix(string: Node) -> str:
    return re.split("[\"']", _text(string), maxsplit=1)[0].lower()


def _tables(source: str) -> dict[tuple[str, int], symtable.SymbolTable] | None:
    """Python's own symbol table of each function and class, by name and line."""
    try:
        top = symtable.symtable(source.removeprefix("\ufeff"), "<file>", "exec")
    except (SyntaxError, ValueError):
        return None
    found: dict[tuple[str, int], symtable.SymbolTable] = {}
    stack = [top]
    while stack:
        table = stack.pop()
        found[table.get_name(), table.get_lineno()] = table
        stack.extend(table.get_children())
    return found


def _still_needed(loss: _Loss, tables) -> dict[str, list[str]] | None:
    """The lost declarations whose name now means something else, by keyword.

    ``None`` when the compiler cannot say and the name is still spelled.
    """
    needed: dict[str, list[str]] = {}
    if not loss.declares:
        return needed
    table = None if tables is None else tables.get((loss.scope.name, loss.scope.node.start_point[0] + 1))
    if table is None:
        spelled = {token.decode("utf-8", "replace") for token in _leaves(loss.scope.body)}
        return None if spelled & set(loss.declares) else needed
    for name, word in sorted(loss.declares.items()):
        spelled = name
        if name.startswith("__") and not name.endswith("__") and (owner := loss.scope.owner.lstrip("_")):
            spelled = f"_{owner}{name}"  # as the compiler stores a private name
        try:
            symbol = table.lookup(spelled)
        except KeyError:
            continue
        if symbol.is_local() if word == "nonlocal" else not symbol.is_global():
            needed.setdefault(word, []).append(name)
    return needed


# --- writing ------------------------------------------------------------------


def _newline(data: bytes) -> bytes:
    at = data.find(b"\n")
    return b"\r\n" if at > 0 and data[at - 1 : at] == b"\r" else b"\n"


def _line_start(data: bytes, at: int) -> int:
    return data.rfind(b"\n", 0, at) + 1


def _line_end(data: bytes, at: int) -> int:
    """The end of ``at``'s line, before its terminator."""
    end = data.find(b"\n", at)
    if end < 0:
        return len(data)
    return end - 1 if data[end - 1 : end] == b"\r" and end - 1 >= at else end


def _own_line_indent(data: bytes, node: Node) -> bytes | None:
    """The indentation of ``node``'s line, or ``None`` when it does not start it."""
    lead = data[_line_start(data, node.start_byte) : node.start_byte]
    return None if lead.strip() else lead


def _at_top(data: bytes, scope: _Scope, lines: list[str]) -> tuple[int, int, bytes]:
    """``lines`` as the first statements of a Python body, after its docstring."""
    statements = _statements(scope)
    first = statements[0]
    opened = _docstring(scope) if lines != ["pass"] else None
    if opened is not None:
        first = statements[1] if len(statements) > 1 else first
    indent = _own_line_indent(data, first)
    if indent is None:
        return first.start_byte, first.start_byte, ("; ".join(lines) + "; ").encode()
    if opened is not None:
        anchor = opened.end_byte
    else:
        anchor = next(c for c in reversed(scope.node.children) if c.type == ":").end_byte
    at = _line_end(data, anchor)
    newline = _newline(data)
    return at, at, b"".join(newline + indent + line.encode() for line in lines)


def _python_yield(data: bytes, scope: _Scope, *, modern: bool) -> tuple[int, int, bytes] | None:
    """A ``yield`` that yields nothing, at the end of the body.

    ``yield from ()`` is not allowed in an ``async def``, nor in Python 2 (a
    file that is not ``modern``), where an unreachable ``yield`` does the same.
    """
    if scope.kind != "function":
        return None
    statements = _statements(scope)
    if not statements:
        return None
    last = statements[-1]
    if modern and not any(child.type == "async" for child in scope.node.children):
        lines = [b"yield from ()"]
    elif last.type in ("return_statement", "raise_statement"):
        lines = [b"yield"]
    else:
        lines = [b"return", b"yield"]
    indent = _own_line_indent(data, statements[0])
    joint = b"; " if indent is None else _newline(data) + indent
    # The placeholder the fold left in an emptied body goes: it is a statement now.
    if last.type == "pass_statement":
        return last.start_byte, last.end_byte, joint.join(lines)
    if indent is None:
        return last.end_byte, last.end_byte, b"".join(joint + line for line in lines)
    at = _line_end(data, max(last.end_byte, scope.body.end_byte))
    return at, at, b"".join(joint + line for line in lines)


def _php_yield(data: bytes, scope: _Scope) -> tuple[int, int, bytes] | None:
    """``yield from [];`` before the closing brace.

    PHP refuses ``yield from`` in a generator that returns by reference, so
    that one gets an unreachable ``yield``.
    """
    body = scope.body
    if body.type != "compound_statement" or not body.children or body.children[-1].type != "}":
        return None
    if any(child.type == "reference_modifier" for child in scope.node.children):
        lines = [b"return;", b"yield;"]
    else:
        lines = [b"yield from [];"]
    brace = body.children[-1]
    outer = _own_line_indent(data, brace)
    if outer is None:
        at = len(data[: brace.start_byte].rstrip(b" \t"))
        return at, brace.start_byte, b" " + b" ".join(lines) + b" "
    indents = (_own_line_indent(data, statement) for statement in _statements(scope))
    indent = next((i for i in indents if i is not None and len(i) > len(outer)), None)
    if indent is None:
        indent = outer + (b"\t" if b"\t" in outer or b"\n\t" in data else b"    ")
    at = _line_start(data, brace.start_byte)
    return at, at, b"".join(indent + line + _newline(data) for line in lines)
