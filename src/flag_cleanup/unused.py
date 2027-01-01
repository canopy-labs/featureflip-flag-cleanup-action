"""Delete the bindings a flag fold stranded — imports, local variables, and
(C# and Java only) private methods.

A private method is the third kind, and the simplest to argue: once partial
types are refused, its reach IS the file, so the differential below needs no
scope matching — see :func:`_method_candidates`. The transform asks for it in
a separate, later call; see :func:`remove_stranded_bindings`.

Folding a flag out of an ``if`` splices the surviving branch up a level.
Anything whose only remaining use was inside the branch that went away is now
unused. In Go both an unused import and an unused local are **compile
errors**, so the pull request this tool opens does not build. The other three
languages are handled for consistency, not because leaving them standing is
as severe: `javac` has no built-in lint for either and never warns; an
unused local is a real compiler warning in C# (CS0219) but an unused
``using`` is an IDE/analyzer concern (IDE0005), not the base compiler; and
TypeScript's `noUnusedLocals`/`noUnusedParameters` are off by default, so a
default project sees nothing at all. Removing them there is tidiness, not a
build fix.

The safety argument is one sentence: **a binding is only touched if it was
referenced BEFORE the fold and is referenced nowhere AFTER it.** That
differential framing is what makes this sound without a symbol resolver.

That sentence needs one correction to be true for a VARIABLE. `references()`
already excludes a name from inside its own import declaration (structurally,
via ``_inside_import``), so counting references in an import's source is
already "outside the declaration". A variable's declaration carries no such
exclusion — `x := 3` reads as one reference to `x`, its own name — so a naive
before/after count can never reject a variable the customer had already left
unused: its declaration alone always keeps the "before" count above zero.
The correction is to blank, before counting, the NAME TOKEN that each
declaration of the name binds — the token, never the whole declaration, since
everything else a declaration contains is a read like any other, its
initializer included. Blanking the whole span instead hides a nested re-bind's
genuine read of the binding it shadows (`x := x + 1`), which deletes a live
binding; only the bound position is not a read.

Both counters do that blanking, and which one runs depends on the KIND, so the
two names are worth keeping straight: an import is counted file-wide by
``_references_excluding_own_declaration``, and a variable is counted by
``_references_in_scope`` instead — never by the former, despite that being
where this correction is easiest to describe.

The scope restriction is why a variable needs its own counter: a NAME is not a
BINDING. Two functions in the same file can each declare their own local `x`,
and a file-wide blanking of every `x` binder cannot tell them apart — one
function's use of its own `x` would then look like a reference to the OTHER
function's same-named, unrelated `x`. So a variable's differential is scoped
one level tighter than an import's: `_matching_scope` finds the candidate's
enclosing named function in ``current`` and the ONE function in ``before``
that is provably the same one (same node type, same name — never more than
one match, since two overloads or two same-named siblings make the match
ambiguous rather than wrong), and `_references_in_scope` counts references
— and blanks declarations — inside that function's subtree only. A binding
whose nearest enclosing function is anonymous (a lambda, an arrow function, a
Go func literal) can never be matched this way and is always left alone.

One scope has no name and is matched anyway: the FILE. A TS/JS module's
top-level `const` is reachable from nowhere else, and pairing two programs
needs no name because each parse has exactly one — the ambiguity a name
resolves cannot arise. `_module_scopes` is that case, gated on the file
proving it is a module (`_top_level_bindings_are_private`), since a top-level
`const` in a plain script is shared with every other script and this pass can
only see one file.

A third correction is needed for the one case where blanking a variable's own
declaration span blanks a REAL reference along with it:
`_bound_name_occurs_once_in_own_span` refuses a candidate whose own
declaration node contains more than one leaf spelling its name, which happens
when an ASI-hazard fold fuses an adjacent statement into the same declaration
node (``const run = pickRunner()\n(run)()`` becomes, after the ``if`` between
them is deleted, ONE ``lexical_declaration`` whose own initializer already
reads ``run``) or when a binding is genuinely self-recursive
(``const handler = () => handler()``). Both cases would otherwise strip the
declaration and leave a reference to a name that no longer exists, and no
downstream gate catches it — it parses, and the statement count an ASI check
watches does not move when only the ``const run = `` prefix is dropped.

Go's implicit local name for an import is the imported package's *declared*
name, which is not reliably the last path segment (``gopkg.in/yaml.v3`` binds
``yaml``); resolving it truly needs the module graph. But if the last-segment
guess is wrong, that guessed name was never referenced BEFORE either — so the
import is not a candidate and is left alone. A wrong guess costs a missed tidy,
never a broken build, and it does so by construction rather than by care.

Pre-existing unused imports need no special case for the same reason: they were
not referenced before, so they are never candidates.

This module owns its own parsers rather than borrowing ``syntax``'s, following
``php_fold`` / ``python_fold``.
"""

from __future__ import annotations

import bisect
import codecs
import re
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from pathlib import Path
from typing import Iterator

import tree_sitter_c_sharp
import tree_sitter_dart
import tree_sitter_go
import tree_sitter_java
import tree_sitter_kotlin
import tree_sitter_php
import tree_sitter_python
import tree_sitter_ruby
import tree_sitter_swift
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from flag_cleanup import cross_file_csharp, cross_file_ts, dart_namespace, inert_load, source_index, ts_fold, ts_syntax

#: ``js`` maps to the TSX grammar deliberately, for the same reason
#: ``ts_syntax._parser`` does: the engine rewrote with it, and JSX in a ``.js``
#: file is ordinary in React codebases.
#:
#: ``dart`` is the GATE's grammar (tree-sitter-dart 0.1.0), not the engine's
#: 0.2.0 — the only one with Python bindings. Its shapes differ from the other
#: grammars here in two ways every Dart branch below exists for: a postfix
#: chain is FLATTENED into its parent (``LegacyFlow()`` is an ``identifier``
#: followed by a ``selector`` sibling, not one call node), and a function's
#: body is the SIBLING of its signature rather than its child.
#:
#: ``kt`` is the gate's wheel grammar too (``tree-sitter-kotlin``). Its one
#: shape every Kotlin branch below has to know: a ``$name`` template in an
#: ordinary string is NOT a node. ``"x $name y"`` arrives as the
#: ``string_content`` leaves ``'x '``, ``'$'`` and ``'name y'``, so no leaf
#: spells the name it reads (see ``_spelled_in``).
#:
#: ``python`` is the gate's grammar too, and the one whose IMPORTS this pass
#: never deletes: see ``_python_import_candidates``.
#:
#: ``swift`` is the gate's grammar too. Only its LOCALS are cleaned; no Swift
#: import is ever a candidate (see ``_import_candidates``).
#:
#: ``ruby`` is the gate's grammar too, and only its locals are cleaned: a
#: ``require`` runs the file it names, so none is ever a candidate.
#:
#: ``php`` is the PHP grammar with its inline-HTML text, the one every other
#: PHP pass here parses with.
_GRAMMARS = {
    "dart": tree_sitter_dart.language,
    "go": tree_sitter_go.language,
    "java": tree_sitter_java.language,
    "kt": tree_sitter_kotlin.language,
    "php": tree_sitter_php.language_php,
    "python": tree_sitter_python.language,
    "ruby": tree_sitter_ruby.language,
    "swift": tree_sitter_swift.language,
    "csharp": tree_sitter_c_sharp.language,
    "ts": tree_sitter_typescript.language_typescript,
    "tsx": tree_sitter_typescript.language_tsx,
    "js": tree_sitter_typescript.language_tsx,
}

#: The languages this pass acts on at all. Ruby is here because RuboCop's
#: DEFAULT `Lint/UselessAssignment` flags an unused local and exits 1 on it
#: (and `ruby -w` warns). PHP is here for tidiness, like Java: `php -l` reports neither an unused local nor
#: an unused `use`, and the linters that do (PHP-CS-Fixer's
#: `no_unused_imports`, Psalm's unused-variable check) are opt-in rule sets.
#: Swift is here because `swiftc` warns on an unused local
#: ("initialization of immutable value 'x' was never used"), and
#: `-warnings-as-errors` fails the build on it. Python is here because ruff's DEFAULT rule set
#: includes F401 (unused import) and F841 (unused local) and exits non-zero on
#: either, so a project that lints in CI cannot merge a pull request leaving
#: one. Dart is here because `dart analyze` reports both
#: an unused local and an unused import as warnings and exits non-zero on a
#: warning, which is what a Flutter CI runs. Kotlin is here for tidiness, like
#: Java and TypeScript, not for a build fix: measured, neither `kotlinc` 2.4
#: nor ktlint 1.8's standard rules report an unused local or import (the 1.x
#: compiler did warn on the local, which `allWarningsAsErrors` fails). What
#: ktlint DOES reject is what a careless removal adds, so the Kotlin branches
#: below avoid both: a `;` (`no-semi`) and two blank lines in a row
#: (`no-consecutive-blank-lines`).
SUPPORTED = frozenset(_GRAMMARS)

#: The nodes that hold an import declaration, per language. A name occurring
#: INSIDE one of these does not count as a reference to itself. Python has
#: two statements, and a third for ``from __future__``.
_IMPORT_ROOTS = {
    "dart": frozenset({"import_specification"}),
    "go": frozenset({"import_declaration"}),
    "java": frozenset({"import_declaration"}),
    "kt": frozenset({"import"}),
    "php": frozenset({"namespace_use_declaration"}),
    "python": frozenset({
        "import_statement", "import_from_statement", "future_import_statement",
    }),
    # A `require` is a call here, so this root matches nothing; no Ruby import
    # is ever a candidate.
    "ruby": frozenset(),
    "swift": frozenset({"import_declaration"}),
    "csharp": frozenset({"using_directive"}),
    "ts": frozenset({"import_statement"}),
    "tsx": frozenset({"import_statement"}),
    "js": frozenset({"import_statement"}),
}


@lru_cache(maxsize=None)
def _parser(language: str) -> Parser:
    try:
        grammar = _GRAMMARS[language]
    except KeyError:
        raise ValueError(f"unsupported language {language!r}") from None
    return Parser(Language(grammar()))


def _parse(source: str, language: str) -> Node:
    return _parser(language).parse(source.encode("utf-8")).root_node


#: How many sources the per-source caches below hold. A round of
#: :func:`remove_stranded_bindings` reads two (``before`` and the current
#: text), and a run handles one file at a time.
_SOURCE_CACHE = 8


@lru_cache(maxsize=_SOURCE_CACHE)
def _shared_parse(source: str, language: str) -> Node:
    """:func:`_parse`, shared between the callers that only READ a tree.

    The stranded-binding pass asks the same questions of the same two texts
    once per candidate, and every one of them used to reparse and rewalk the
    whole file: the cost was a power of the file's length, not a multiple of
    it. A tree is never edited here, so one parse per text serves them all.
    """
    return _parse(source, language)


@lru_cache(maxsize=_SOURCE_CACHE)
def _nodes_by_span(source: str, language: str) -> dict[tuple[int, int], Node]:
    """The first node :func:`_walk` meets for each byte span of ``source``."""
    index: dict[tuple[int, int], Node] = {}
    for node in _walk(_shared_parse(source, language)):
        index.setdefault((node.start_byte, node.end_byte), node)
    return index


def _covering(root: Node, start: int, end: int) -> Node:
    """A node whose subtree holds every node of ``root`` that lies inside
    ``[start, end)`` and has a width, in the order :func:`_walk` meets them.

    The smallest node spanning the range holds every such node below it; the
    ones above it with the same span are its ancestors, which the climb takes
    in. A zero-width node outside it can sit at the range's edge, and a
    caller filtering by span must not care: it has no text to count.
    """
    node = root.descendant_for_byte_range(start, end)
    if node is None or node.start_byte > start or node.end_byte < end:
        return root
    while (
        node.parent is not None
        and start <= node.parent.start_byte
        and node.parent.end_byte <= end
    ):
        node = node.parent
    return node


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def _inside_import(node: Node, language: str) -> bool:
    roots = _IMPORT_ROOTS[language]
    current = node.parent
    while current is not None:
        if current.type in roots:
            return True
        current = current.parent
    return False


def references(source: str, name: str, language: str) -> int:
    """How many times ``name`` is referenced outside the import declarations.

    A mention inside a comment counts, on purpose. It costs only a missed tidy
    when a name coincidentally appears in prose, and it is what makes a Javadoc
    ``{@link Map}`` safe without a Javadoc-specific carve-out.

    Only childless nodes are considered, because those are the file's actual
    tokens — a name inside a string literal therefore counts too, which is the
    conservative direction.

    PHP compares without case: a class or function name resolves through a
    ``use`` whatever its case (``new flow()`` reads ``use App\\Flow``). A
    constant's does not, and counting it anyway only costs a missed tidy.
    """
    folded = language == "php"
    spellings, prose = _reference_index(source, language)
    total = spellings.get(name.casefold() if folded else name, 0)
    if prose:
        word = re.compile(rf"\b{re.escape(name)}\b", re.IGNORECASE if folded else 0)
        total += sum(len(word.findall(text)) for text in prose)
    return total


@lru_cache(maxsize=_SOURCE_CACHE)
def _reference_index(source: str, language: str) -> tuple[dict[str, int], tuple[str, ...]]:
    """What :func:`references` counts in ``source``, for every name at once:
    how many leaves outside an import spell each name, and the text of every
    node read by its words.

    One walk per text. The pass asks about an import once per name its
    library declares, in both texts, and a Dart library can declare hundreds:
    a walk per question made a key that strands an import of a widely used
    library cost minutes.
    """
    folded = language == "php"
    roots = _IMPORT_ROOTS[language]
    spellings: dict[str, int] = {}
    prose: list[str] = []
    # `_walk` yields a node before its children, so marking the children of
    # an import (or of a node already marked) answers `_inside_import` for
    # every leaf without climbing.
    imported: set[int] = set()
    for node in _walk(_shared_parse(source, language)):
        if node.child_count and (node.id in imported or node.type in roots):
            imported.update(child.id for child in node.children)
        if _read_by_words(node, language):
            prose.append(node.text.decode("utf-8", "replace"))
        elif not node.child_count and node.id not in imported:
            spelled = _spelling(node.text.decode("utf-8", "replace"), language)
            if folded:
                spelled = spelled.casefold()
            spellings[spelled] = spellings.get(spelled, 0) + 1
    return spellings, tuple(prose)


def _spelling(text: str, language: str) -> str:
    """The name a leaf spells. The Kotlin and Swift grammars keep an
    identifier's backticks in its text, and `` `count` `` reads ``count``."""
    if language in {"kt", "swift"} and len(text) > 2 and text[0] == text[-1] == "`":
        return text[1:-1]
    if language == "csharp" and ("@" in text or "\\" in text):
        # `@Old` and `\u004fld` are other spellings of the identifier `Old`.
        if text.startswith("@"):
            text = text[1:]
        if "\\" in text:
            text = _CSHARP_UNICODE_ESCAPE.sub(
                lambda m: _decode_escape(m.group(1) or m.group(2)), text
            )
        return text
    return text


_CSHARP_UNICODE_ESCAPE = re.compile(r"\\u([0-9A-Fa-f]{4})|\\U([0-9A-Fa-f]{8})")


def _decode_escape(digits: str) -> str:
    try:
        return chr(int(digits, 16))
    except (ValueError, OverflowError):
        return "\ufffd"


def _read_by_words(leaf: Node, language: str) -> bool:
    """Whether ``leaf`` is counted by the WORDS in it rather than by being
    the name: a comment, and a Kotlin or Python string's content.

    Kotlin's is a correctness requirement, not caution. A ``$name`` template
    in an ordinary string reads ``name``, and the grammar splits it across
    ``string_content`` leaves (``'$'``, then ``'name y'``) instead of giving
    it a node, so the only place that read is visible is the text. Counting
    every word of a string's content also counts a name that is merely
    prose, which costs a missed tidy and never a deleted binding.

    Python's is the same requirement for a different reason. A string can be
    a forward-reference annotation (``flows: "list[LegacyFlow]"``) that a type
    checker resolves, or an ``__all__`` entry that re-exports an import, and
    neither has a leaf spelling the name alone. A Python ``string_content``
    holding an escape is NOT a leaf (the ``\\n`` is its child), so the
    counters ask this before skipping a node with children; its escape
    children are then visited too, and spell no name.
    """
    return "comment" in leaf.type or (
        language in {"kt", "python"} and leaf.type == "string_content"
    )


#: A trailing `.vN` on a Go module path is a semantic-import-versioning suffix,
#: not a package name — `gopkg.in/yaml.v3` binds `yaml`.
_GO_VERSION_SUFFIX = re.compile(r"\.v\d+$")

#: A trailing `/vN` PATH SEGMENT is the other semantic-import-versioning
#: spelling — `github.com/x/y/v2` binds `y`, not `v2`. Distinct from the dot
#: form above: this one is a whole segment, stripped before the last-segment
#: guess rather than off the end of it.
_GO_VERSION_SEGMENT = re.compile(r"^v\d+$")


@dataclass(frozen=True)
class Candidate:
    """One binding that could be removed, and the bytes that would go with it.

    ``text`` is captured for the pull request body: every removal is named
    there, because the deletion is sound by construction but the code was the
    customer's.
    """

    name: str
    start: int
    end: int
    kind: str
    text: str
    #: Byte span of the initializer expression, for a variable. ``None`` for an
    #: import, and for a declaration with no initializer.
    initializer: tuple[int, int] | None = None
    #: Byte span of the NAME TOKEN this declaration binds — the one position
    #: inside the declaration that is not a read. ``None`` for an import,
    #: which self-excludes structurally via ``_inside_import``.
    binder: tuple[int, int] | None = None
    #: Every name a Dart import binds, ``name`` among them when the directive
    #: spells one (a plain import's ``name`` is only its URI, for the record).
    #: Empty for every other candidate, whose one binding is ``name``. When
    #: set, the differential runs over these instead: referenced before if
    #: any one was, stranded only if none is referenced after.
    names: tuple[str, ...] = ()
    #: What the span becomes instead of nothing — a TS/JS import statement
    #: reduced to the bare ``import "./m";`` that still loads its module (see
    #: ``_ts_import_candidates``), or an ``import x = require("./m")`` kept as
    #: written, for which no bare spelling works everywhere (``_apply`` then
    #: changes nothing). ``None`` means the span is deleted. On a
    #: record :func:`remove_stranded_bindings` returns it is also set for a
    #: ``const { client } = require("./m")`` discarded to ``require("./m");``
    #: (see ``_kept_require``), the same kept load in CommonJS.
    replacement: str | None = None
    #: The specifier a ``replacement`` keeps loading, so the pass can delete
    #: the statement instead when that module's load is provably inert (see
    #: :mod:`flag_cleanup.inert_load`). ``None`` without such a replacement.
    #: The CommonJS ``require`` declaration carries none: it is a variable,
    #: and the pass reads its specifier off the initializer
    #: (``_inert_require``).
    loads: str | None = None
    #: The specifier a kept load would have loaded, when the pass deleted it
    #: only because the customer declared that load does nothing
    #: (:func:`flag_cleanup.inert_load.declared`), so the pull request can say
    #: the deletion rests on their word. ``None`` otherwise.
    declared: str | None = None
    #: The other names of the destructuring pattern a name candidate sits in,
    #: when its value is not a ``require``: the name may only go once every
    #: one of these is unread too, so the pattern is emptied down to the
    #: one-name declaration the pass discards whole (see
    #: ``_require_pattern_candidates``). Empty for every other candidate.
    siblings: tuple[str, ...] = ()


def _candidate(
    name: str,
    node: Node,
    source_bytes: bytes,
    kind: str,
    replacement: str | None = None,
    loads: str | None = None,
) -> Candidate:
    return Candidate(
        name=name,
        start=node.start_byte,
        end=node.end_byte,
        kind=kind,
        text=source_bytes[node.start_byte:node.end_byte].decode("utf-8", "replace"),
        replacement=replacement,
        loads=loads if replacement else None,
    )


def go_import_name(path: str) -> str:
    """The name an unaliased Go import of ``path`` is GUESSED to bind: its
    last segment, with a ``/vN`` segment or a ``.vN`` suffix dropped.

    A guess, not a lookup: the package's own clause may say otherwise. Why a
    wrong guess is still safe here is in ``_go_import_candidates``. The
    keyless-wrapper proof relies on it from the other side, and only proves a
    call through an unaliased import when this guess IS the clause, so the
    import can go once the call folds.
    """
    segments = path.split("/")
    last = segments[-1]
    if len(segments) > 1 and _GO_VERSION_SEGMENT.match(last):
        last = segments[-2]
    return _GO_VERSION_SUFFIX.sub("", last)


def go_import_facts(source: str) -> list[dict[str, str]]:
    """``{"go_import": <path>, "package": <name>}`` for each unaliased import
    in ``source``, the name being :func:`go_import_name`'s guess.

    The engine deletes an import its own fold stranded, and an unaliased one
    binds a name its source never spells, so it acts on one only through this
    fact. The guess is the one this module acts on, and is safe for the same
    reason (see ``_go_import_candidates``): a name the file never spelled was
    never in the code a fold deleted. An aliased import carries its name and
    needs no fact; a ``_`` or ``.`` import is never removed, and a raw-string
    path is one the engine's rules do not match, so none of them gets one.
    Nor does a name two imports are guessed to bind: Go cannot build a file
    where two imports bind one name, so at least one of those guesses is
    wrong, and the import it names may still be read under its real name.
    """
    facts = []
    specs = (node for node in _walk(_parse(source, "go")) if node.type == "import_spec")
    for node in sorted(specs, key=lambda spec: spec.start_byte):
        if node.child_by_field_name("name") is not None:
            continue
        if any(child.type in ("blank_identifier", "dot") for child in node.children):
            continue
        path_node = node.child_by_field_name("path")
        if path_node is None or path_node.type != "interpreted_string_literal":
            continue
        path = path_node.text.decode("utf-8", "replace").strip('"')
        name = go_import_name(path)
        if name.isidentifier():
            facts.append({"go_import": path, "package": name})
    guessed = Counter(fact["package"] for fact in facts)
    return [fact for fact in facts if guessed[fact["package"]] == 1]


def _go_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Every `import_spec` whose binding name can be decided.

    Two spellings are excluded structurally rather than by name:

    * a ``blank_identifier`` child (``_ "github.com/lib/pq"``) — imported for
      its ``init()`` alone, so it is never unused;
    * a ``dot`` child (``. "path"``) — its names arrive unqualified, so nothing
      in the file spells the import, and usage is undecidable.

    An `import_spec` that is the ONLY spec in its `import_declaration` spans
    the whole declaration instead of just itself — the TS-family "solo
    binding" treatment, one grammar over. Two shapes hit this, and the
    parenthesized one is cosmetic while the bare one is not: a lone spec
    inside `import (...)` (`import_spec_list`) leaves an empty
    `import (\\n)` if only the spec goes, which is legal but untidy; a lone
    spec with NO parens at all (`import "fmt"`, `import_spec`'s parent is the
    declaration directly) leaves a bare `import` keyword with no path if only
    the spec goes — not cosmetic, `gofmt` calls it "missing import path" and
    Gate 1 correctly refuses the whole flag over it, which is a missed
    cleanup dressed up as a refusal. Both are fixed by the same rule: decide
    "solo" from a COUNT of `import_spec` children in the immediate parent
    (`import_spec_list` or the bare `import_declaration`), never from which
    of the two shapes it is.
    """
    candidates = []
    for node in _walk(root):
        if node.type != "import_spec":
            continue
        children = {child.type for child in node.children}
        if "blank_identifier" in children or "dot" in children:
            continue
        alias = node.child_by_field_name("name")
        if alias is not None:
            name = alias.text.decode("utf-8", "replace")
        else:
            path_node = node.child_by_field_name("path")
            if path_node is None:
                continue
            name = go_import_name(path_node.text.decode("utf-8", "replace").strip('"`'))
        if not name.isidentifier():
            continue
        parent = node.parent
        declaration = parent if parent is not None and parent.type == "import_declaration" else (
            parent.parent if parent is not None else None
        )
        solo = (
            parent is not None
            and sum(1 for c in parent.children if c.type == "import_spec") == 1
        )
        target = declaration if solo and declaration is not None else node
        candidates.append(_candidate(name, target, source_bytes, "import"))
    return candidates


def _java_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Every `import_declaration` that binds a name the file can spell.

    A wildcard is excluded structurally, by its ``asterisk`` child: it binds
    every type in the package without naming any of them, so no name-based
    analysis can decide whether it is needed.

    A static import binds its LAST segment as a bare name
    (``import static org.junit.Assert.assertEquals`` binds ``assertEquals``),
    which is the same last-segment rule the non-static form uses for the simple
    type name — so one branch serves both.

    Since engine 0.36.0 the engine removes the imports and the literal locals
    its own Java fold stranded first, so this branch and the Java local branch
    are the backstop: they act on what the engine withholds (a non-literal
    value, an annotated or multi-declarator local, a file javac reads
    differently from the grammar) and on strands this side's own edits make.
    """
    candidates = []
    for node in _walk(root):
        if node.type != "import_declaration":
            continue
        if any(child.type == "asterisk" for child in node.children):
            continue
        scoped = next(
            (c for c in node.children if c.type in {"scoped_identifier", "identifier"}),
            None,
        )
        if scoped is None:
            continue
        name = scoped.text.decode("utf-8", "replace").rsplit(".", 1)[-1]
        if not name.isidentifier():
            continue
        candidates.append(_candidate(name, node, source_bytes, "import"))
    return candidates


#: Packages whose exports are never what a JSX element calls: Testing
#: Library's queries, ``render``, ``cleanup``, ``fireEvent``, ``act`` and the
#: rest drive a component, they do not build elements. A named specifier from
#: one of them is not held back by the classic-runtime guard when its group
#: keeps another (``import { cleanup, render } from "@testing-library/react"``
#: once a deleted test took the last ``cleanup()``). A compiler config or a
#: ``@jsx`` pragma that did name one is still honoured, by ``_jsx_factories``.
_NEVER_A_FACTORY_SCOPES = ("@testing-library/",)


def _ts_import_candidates(
    root: Node,
    source_bytes: bytes,
    before: Node | None,
    guarded: bool = True,
    configured: Callable[[], dict[str, frozenset[str | None]]] | None = None,
    automatic: Callable[[], bool] | None = None,
    key_constants: frozenset[str] = frozenset(),
) -> list[Candidate]:
    """Every binding an `import_statement` introduces, at specifier granularity.

    A side-effect import (``import './se'``) is excluded structurally: it has no
    ``import_clause`` child at all. That is a property of the node rather than a
    name on a list, and it is exactly right — such a statement binds nothing, so
    there is no name to have gone unused, and the module's load-time effect is
    the only reason it is written.

    ``import ff = require('./ff')`` has no ``import_clause`` either, and used
    to be passed over by that same test — which read as the side-effect rule
    working and was a different thing wearing its shape (#2825). It carries an
    ``import_require_clause`` instead, and that clause DOES bind a name, so the
    two are told apart by which clause type is present rather than by the
    absence of one. Every other spelling of an unused import is already
    removed here; this one landed a `no-unused-vars` error in the customer's
    repository for no reason but a node type nobody had looked at. Note the
    OTHER import-equals form, ``import ff = A.B.C``, is a wholly separate node
    type (``import_alias``, not ``import_statement``) and does not reach this
    loop at all — it is out of scope here rather than silently included.

    A named specifier spans only itself, so ``import { a, b }`` can lose ``a``
    and keep ``b``. Removing the LAST specifier in a group is different,
    because it empties the group, and the candidate then grows to whatever
    the emptied node makes redundant. That is one cascade with two steps: the
    group's last specifier takes the ``named_imports`` node with it
    (``import React, { useState }`` becomes ``import React``), and a group
    that is also the clause's only binding takes the whole statement
    (``import { client } from './ff'`` goes entirely). An empty
    ``import {  } from './ff'`` parses, so no gate would ever catch it — it
    would simply ship to a reviewer on a tool whose pitch is that the diff
    arrives ready to review — and it changes nothing to remove, since an
    emptied clause still loads the module exactly like the statement it
    stands in for.

    A default or namespace import spans the whole statement ONLY when it is
    the clause's only binding — that is the statement's one reason to exist,
    so removing it removes the whole line. When it shares the clause with a
    sibling (``import React, { useState } from 'react'``;
    ``import d, * as ns from './m'``), the whole statement also binds that
    sibling, so a candidate spanning the statement would delete a name the
    fold never touched. There the candidate spans only the binding's own node
    (the ``identifier`` or the ``namespace_import``), and the comma that
    separated it from its sibling goes with it in ``_apply`` — a clause left
    reading ``import , { useState }`` or ``import d,  from './m'`` does not
    parse, and Gate 1 then refuses the whole flag, so a cleanup meant to make
    the diff reviewable would delete the diff.

    Deciding "solo or shared" is a count over the clause's own children — the
    binding-bearing node types, not the punctuation between them — never an
    assumption from one example shape.

    ``import type`` parses with the same clause shapes as a value import, and
    is found by the same loop.

    A candidate spanning the WHOLE statement is the one that can change what
    runs. A value import statement loads its module, and loading a module can
    do work (initialise a client, register a handler), so deleting the
    statement can stop that work for this file. TypeScript's import elision
    does NOT make the deletion harmless, which is easy to get backwards. It
    makes the deletion invisible next to the FOLDED file, whose binding is
    already unused and so already elided. Next to the customer's original
    file, whose binding was read and so kept, the load is gone either way. The
    one spelling that keeps it under every compiler and every setting is a
    bare ``import "./m";``, which binds nothing and which no compiler elides.
    So the candidate carries that as its ``replacement``. It is also the
    spelling ``const { client } = require("./m")`` already reduces to in
    CommonJS (``require("./m");``, see ``_apply``), so both module systems
    keep the load. ``_module_load`` decides which statements need it. A
    candidate spanning only part of a clause needs no replacement, because
    the statement survives and still loads the module.

    A replacement also records the specifier it ``loads``. When
    :func:`remove_stranded_bindings` is about to write the bare import, it
    first asks :mod:`flag_cleanup.inert_load` whether loading that module
    does anything, and deletes the statement if it provably does not, or if
    everything it does is done anyway by the modules the file's other imports
    load (:func:`~flag_cleanup.inert_load.coverage`). Those questions read
    files, so they are asked only of a statement this pass is acting on,
    never of every import while candidates are being listed.

    Since engine 0.37.0 the engine removes a named specifier its own fold
    stranded when its group keeps another, so this branch is the backstop for
    what the engine withholds and remains the only place a whole statement,
    a default or namespace import or a group's last specifier goes.

    Two guards the engine applies to its own specifier removal hold here too.
    A direct ``eval`` reads any binding by a string, so a file spelling
    ``eval`` offers no import at all. A classic-runtime JSX element calls its
    factory (Preact's ``h``) without naming it, so once a fold removes the
    last spelled ``h(...)``, ``import { h, other }`` still feeds every
    element. In a file holding JSX, found by text (``</`` or ``/>``, since
    the ``typescript`` grammar has no JSX node to look for; a string or
    comment holding either only withholds), a named specifier whose group
    keeps another is therefore not offered. A group's last specifier, a
    default and a namespace import still are: that is how a component drops
    the hook import its fold stranded, and withholding them would leave an
    unused import in every automatic-runtime file. Except where it binds the
    factory itself, which :func:`_jsx_factories` names: ``import React from
    "react"`` or a lone ``import { h } from "preact"`` feeds the elements
    just the same. ``configured`` reads the factory options of the file's
    compiler config (:func:`~flag_cleanup.cross_file_ts.jsx_factories`), and
    is asked only for a file holding JSX.

    Both JSX guards are lifted under the automatic runtime, where an element
    calls a function the compiler imports itself and never one the file
    binds. ``automatic`` answers that from the file's compiler configs
    (:func:`~flag_cleanup.cross_file_ts.jsx_automatic`), and is asked only
    for a file holding JSX and no ``@jsx`` pragma of any kind, since a pragma
    (``@jsxRuntime classic``, ``@jsx h``) can put the file back on the
    classic runtime. The engine lifts its own specifier guard on the same
    answer, handed to it as the file's ``jsx_runtime`` fact, so it removes
    a specifier its fold stranded first, and this branch is the backstop for
    what the engine withholds and for strands this side's own edits make.

    ``key_constants`` names the local bindings of key constants this file
    was proven to read from another file (see :func:`blind_prose`). The
    classic-runtime guard does not hold one of those back in a shared group:
    a string constant is never what an element calls, and keeping its import
    points at a declaration the run may delete, which refuses the whole
    flag. The factory filter still applies to it, so a name that is also
    the file's factory or fragment factory (or a pragma's) stays.
    """
    if guarded and _spells_eval(root):
        return []
    holds_jsx = (
        guarded
        and (b"</" in source_bytes or b"/>" in source_bytes)
        and not _automatic_runtime(root, automatic)
    )
    candidates = []
    for node in _walk(root):
        if node.type != "import_statement":
            continue
        clause = next(
            (
                c
                for c in node.children
                if c.type in {"import_clause", "import_require_clause"}
            ),
            None,
        )
        if clause is None:
            continue
        load = _module_load(node, source_bytes, before)
        loads = _specifier(node)
        if clause.type == "import_require_clause":
            # Its specifier is the CLAUSE's `source`, read here alone.
            # `_specifier` must keep answering `None` for this form: the
            # sibling test in `_module_load` would otherwise count it as
            # loading the module, and an unused one is elided by the default
            # compiler, so an ESM import beside it would lose its bare import.
            source = clause.child_by_field_name("source")
            loads = None if source is None else source.text.decode("utf-8", "replace")[1:-1]
            # `import ff = require("./ff")`. The clause binds exactly one
            # name and the statement has no other reason to exist, so the
            # candidate spans the whole statement — the same "solo" outcome
            # a lone default import gets, reached without a count because
            # this clause shape admits no sibling to share with.
            #
            # No spelling keeps its load in every configuration, so a load
            # that has to be kept leaves the statement alone. `import "./ff"`
            # is an error in a CommonJS file under `verbatimModuleSyntax`,
            # the setting that makes this form necessary, and a bare
            # `require("./ff")` needs a `require` declared for the compiler,
            # which `import ff = require` does not. So its replacement is the
            # statement itself, which `_apply` writes back unchanged, and it
            # still ``loads`` the module: deleting it needs no spelling, so a
            # load proven inert drops the replacement and the statement goes.
            local = next(
                (c for c in clause.children if c.type == "identifier"), None
            )
            if local is not None:
                candidates.append(
                    _candidate(
                        local.text.decode("utf-8", "replace"),
                        node,
                        source_bytes,
                        "import",
                        None if load is None else node.text.decode("utf-8", "replace"),
                        loads,
                    )
                )
            continue
        bindings = [
            c for c in clause.children
            if c.type in {"identifier", "namespace_import", "named_imports"}
        ]
        solo = len(bindings) == 1
        for child in clause.children:
            if child.type == "identifier":
                # Solo (`import d from './d'`) spans the whole statement, its
                # one binding. Shared (`import d, { a } from './m'`) spans
                # only `d`, so the sibling `{ a }` survives.
                candidates.append(
                    _candidate(
                        child.text.decode("utf-8", "replace"),
                        node if solo else child,
                        source_bytes,
                        "import",
                        load if solo else None,
                        loads,
                    )
                )
            elif child.type == "namespace_import":
                local = child.children[-1]
                candidates.append(
                    _candidate(
                        local.text.decode("utf-8", "replace"),
                        node if solo else child,
                        source_bytes,
                        "import",
                        load if solo else None,
                        loads,
                    )
                )
            elif child.type == "named_imports":
                specifiers = [
                    c for c in child.children if c.type == "import_specifier"
                ]
                # The group's LAST specifier takes the emptied group with
                # it, and the group takes the whole statement when it is the
                # clause's only binding — the cascade the docstring
                # describes, decided by a count at each level rather than by
                # which example shape this happens to be. With a sibling
                # left in the group, the specifier spans only itself.
                emptied = (
                    (node if solo else child) if len(specifiers) == 1 else None
                )
                for specifier in specifiers:
                    alias = specifier.child_by_field_name("alias")
                    local = alias if alias is not None else specifier.child_by_field_name("name")
                    if local is None:
                        continue
                    if (
                        holds_jsx
                        and emptied is None
                        and local.text.decode("utf-8", "replace") not in key_constants
                        and not (loads or "").startswith(_NEVER_A_FACTORY_SCOPES)
                    ):
                        continue
                    candidates.append(
                        _candidate(
                            local.text.decode("utf-8", "replace"),
                            specifier if emptied is None else emptied,
                            source_bytes,
                            "import",
                            load if emptied == node else None,
                            loads,
                        )
                    )
    if holds_jsx:
        factories = _jsx_factories(root, configured)
        candidates = [c for c in candidates if c.name not in factories]
    return candidates


def _automatic_runtime(root: Node, automatic: Callable[[], bool] | None) -> bool:
    """Whether a TS-family file's JSX is proven to compile with the automatic
    runtime: no comment spells a ``@jsx`` pragma of any kind, and its
    compiler configs say so. See :func:`_ts_import_candidates`."""
    if automatic is None:
        return False
    for node in _walk(root):
        if node.type in {"comment", "html_comment"} and b"@jsx" in node.text:
            return False
    return automatic()


#: A ``@jsx`` or ``@jsxFrag`` pragma, with the root identifier of the name it
#: gives (``dom`` of ``dom.create``).
_JSX_PRAGMA = re.compile(r"@(jsx|jsxFrag)\s+([A-Za-z_$][\w$]*)")

#: The pragma that adds to each config option, per
#: :data:`~flag_cleanup.cross_file_ts.JSX_FACTORY_OPTIONS`.
_JSX_PRAGMAS = {"jsxFactory": "jsx", "jsxFragmentFactory": "jsxFrag"}


def _jsx_factories(
    root: Node, configured: Callable[[], dict[str, frozenset[str | None]]] | None
) -> frozenset[str]:
    """The names a classic-runtime JSX element or fragment in this file calls
    without spelling them, by the root identifier of a dotted name.

    For the element and for the fragment alike, what the compiler config
    sets (``jsxFactory`` / ``jsxFragmentFactory``), else the default:
    ``React``, and also ``h`` and ``Fragment`` in a file importing from
    ``preact``, whose build setups often name them outside any tsconfig. The
    name a ``@jsx`` / ``@jsxFrag`` pragma gives is added rather than put in
    their place: Babel takes the pragma from any comment and TypeScript only
    from the file's leading ones, so a mention in prose cannot be told from
    one, and a name kept in error costs only a missed tidy. (A comment's
    mention already counts as a reference, so the pragma is belt and braces.)
    Under the automatic runtime none of these is called, and keeping the
    import costs a missed tidy too.
    """
    pragmas: dict[str, set[str]] = {}
    preact = False
    for node in _walk(root):
        if node.type == "comment":
            for match in _JSX_PRAGMA.finditer(node.text.decode("utf-8", "replace")):
                pragmas.setdefault(match.group(1), set()).add(match.group(2))
        elif node.type == "import_statement":
            specifier = _specifier(node)
            preact |= specifier is not None and (
                specifier == "preact" or specifier.startswith("preact/")
            )
    defaults = {"React", "h", "Fragment"} if preact else {"React"}
    config = configured() if configured is not None else {}
    names: set[str] = set()
    for option, pragma in _JSX_PRAGMAS.items():
        names |= pragmas.get(pragma, set())
        for value in config.get(option, frozenset({None})):
            names |= defaults if value is None else {value.split(".", 1)[0].strip()}
    return frozenset(names)


def _read_without_a_spelling(
    source: str,
    candidate: Candidate,
    language: str,
    configured: Callable[[], dict[str, frozenset[str | None]]] | None,
    automatic: Callable[[], bool] | None,
    facts: dict,
) -> bool:
    """Whether a TS-family local can be read with no mention of its name.

    * A classic-runtime JSX element compiles to a call of the file's factory
      (``h`` for ``jsxFactory: "h"`` or ``@jsx h``), so ``const h = …`` is
      read by every element and by no spelled call. The same names
      :func:`_jsx_factories` gives an import.
    * A file that spells ``eval`` or the ``Function`` constructor can call a
      function-valued local by a string.

    ``facts`` memoises both answers for the text being tidied: they depend on
    the file, not the candidate.
    """
    if source not in facts:
        root = _shared_parse(source, language)
        holds_jsx = b"</" in source.encode("utf-8") or b"/>" in source.encode("utf-8")
        factories = (
            _jsx_factories(root, configured)
            if holds_jsx and not _automatic_runtime(root, automatic)
            else frozenset()
        )
        facts.clear()
        facts[source] = (factories, _spells_dynamic_code(root))
    factories, dynamic = facts[source]
    if candidate.name in factories:
        return True
    if not dynamic:
        return False
    if candidate.initializer is None:
        # `let x;` or a destructured name: nothing says what it holds, and it
        # may hold a function by the time code built from a string calls it.
        return True
    return any(node.type in _TS_FUNCTION_VALUES for node in _initializer_nodes(source, candidate, language))


def _spells_dynamic_code(root: Node) -> bool:
    """Whether a TS-family file names ``eval`` or the ``Function`` constructor."""
    return any(
        node.type == "identifier" and node.text in (b"eval", b"Function") for node in _walk(root)
    )


def _spells_eval(root: Node) -> bool:
    """Whether a TS-family file names ``eval``, which can read any binding by
    a string. See :func:`_ts_import_candidates`."""
    return any(
        node.type == "identifier" and node.text == b"eval" for node in _walk(root)
    )


def _specifier(statement: Node) -> str | None:
    """The module an import statement names, without its quotes."""
    source = statement.child_by_field_name("source")
    if source is None:
        return None
    return source.text.decode("utf-8", "replace")[1:-1]


def _is_type_only(statement: Node) -> bool:
    """``import type …``: the keyword is a direct child of the statement.

    An inline ``import { type A }`` is NOT this. Whether that statement loads
    its module depends on the compiler, and ``_loaded_before`` judges it.
    """
    return any(child.type == "type" for child in statement.children)


#: Nodes whose subtree is a TYPE, erased at compile time. A name read only
#: under one of these never made its import load anything. Measured against
#: the TS grammar: a plain type name is already a ``type_identifier`` leaf,
#: and these are the places a VALUE-shaped ``identifier`` leaf turns up in a
#: type (``ns.T``, ``typeof client``, ``implements ns.I``).
_TYPE_CONTEXTS = frozenset({
    "type_annotation", "type_arguments", "type_parameters", "type_query",
    "nested_type_identifier", "implements_clause", "extends_type_clause",
    "type_alias_declaration", "interface_declaration",
})

#: The leaf types a value read of an imported name takes. A ``type_identifier``
#: is never one, and neither is a ``property_identifier`` (``obj.client`` is
#: not the binding).
_VALUE_LEAVES = frozenset({"identifier", "shorthand_property_identifier"})


def _read_as_value(root: Node, name: str) -> bool:
    """Whether ``root`` reads ``name`` anywhere a compiler would emit it."""
    for node in _walk(root):
        if node.child_count or node.type not in _VALUE_LEAVES:
            continue
        if node.text.decode("utf-8", "replace") != name:
            continue
        if _has_ancestor(node, _TYPE_CONTEXTS | {"import_statement"}):
            continue
        return True
    return False


def _bound_names(statement: Node) -> list[str]:
    """The local names an ``import_clause`` binds, minus inline ``type`` ones."""
    names = []
    for clause in statement.children:
        if clause.type != "import_clause":
            continue
        for child in clause.children:
            if child.type == "identifier":
                names.append(child)
            elif child.type == "namespace_import":
                names.append(child.children[-1])
            elif child.type == "named_imports":
                for specifier in child.children:
                    if specifier.type != "import_specifier" or any(
                        c.type == "type" for c in specifier.children
                    ):
                        continue
                    alias = specifier.child_by_field_name("alias")
                    names.append(
                        alias
                        if alias is not None
                        else specifier.child_by_field_name("name")
                    )
    return [n.text.decode("utf-8", "replace") for n in names if n is not None]


def _loaded_before(before: Node | None, specifier: str) -> bool:
    """Whether the ORIGINAL file loaded ``specifier`` at runtime.

    It did when some import of it that is not ``import type`` either binds
    nothing (``import "./m"``) or binds a name the file read as a value. An
    import whose names were only ever read as types loaded nothing: the
    default compiler elides it, and ``verbatimModuleSyntax`` refuses to
    compile it at all. Reducing that one to a bare import would ADD a load
    the customer never had, which can expose a circular import that type-only
    use had kept dormant.

    ``None`` (no original to ask) answers yes, the direction that keeps a
    load. One shape answers no where one configuration loads:
    ``import { type A } from "./m"`` under ``verbatimModuleSyntax`` emits
    ``import {} from "./m"``. Its names are types by declaration, so it is
    judged like the default compiler judges it.
    """
    if before is None:
        return True
    for statement in _walk(before):
        if (
            statement.type != "import_statement"
            or _is_type_only(statement)
            or _specifier(statement) != specifier
        ):
            continue
        if not any(c.type == "import_clause" for c in statement.children):
            return True
        if any(_read_as_value(before, name) for name in _bound_names(statement)):
            return True
    return False


def _module_load(
    statement: Node, source_bytes: bytes, before: Node | None
) -> str | None:
    """The bare import that keeps ``statement``'s module load, or ``None``.

    ``None`` means deleting the statement drops no load the original file
    had, which holds in three cases:

    * the statement is ``import type``, which never loads anything;
    * the original file never loaded the module (``_loaded_before``): every
      name imported from it was read only as a type;
    * a sibling statement that does load (not type-only) imports the same
      module, so the module still loads without this one. Asked again in every
      round of the fixpoint, so when two stranded statements import one
      module, whichever is offered first is deleted, because the other still
      loads it, and the other then has no sibling left and becomes the bare
      import. Each edit leaves the module loaded.

    The bare import keeps everything after ``from``: the specifier as written
    (its quotes included) and any ``with { type: "json" }`` attribute, which a
    runtime requires on a JSON import whether or not it binds a name.
    """
    if _is_type_only(statement):
        return None
    specifier = _specifier(statement)
    source = statement.child_by_field_name("source")
    if specifier is None or source is None:
        # `import ff = require(...)` has no bare spelling, so the caller keeps
        # that form as written whenever this is not None, unless its module
        # is inert.
        return ""
    if not _loaded_before(before, specifier):
        return None
    parent = statement.parent
    for sibling in parent.children if parent is not None else ():
        if (
            sibling.type == "import_statement"
            and sibling.id != statement.id
            and not _is_type_only(sibling)
            and _specifier(sibling) == specifier
        ):
            return None
    tail = source_bytes[source.start_byte:statement.end_byte].decode("utf-8", "replace")
    return f"import {tail}"


def _csharp_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Only ``using Alias = Foo.Bar;`` — the one decidable form.

    A plain ``using System;`` introduces no name that appears anywhere in the
    source: C# code writes ``Console.WriteLine``, never
    ``System.Console.WriteLine``. Knowing whether the directive is needed means
    resolving ``Console`` to ``System.Console`` across the compilation and every
    referenced assembly, which this tool cannot do and must not guess at.

    ``using static`` has the same problem one level down, and ``global using``
    affects files this pass never sees. All three are excluded structurally —
    the alias form is the one with a ``name`` field.
    """
    candidates = []
    for node in _walk(root):
        if node.type != "using_directive":
            continue
        if any(child.type in {"global", "static"} for child in node.children):
            continue
        alias = node.child_by_field_name("name")
        if alias is None:
            continue
        candidates.append(
            _candidate(
                alias.text.decode("utf-8", "replace"), node, source_bytes, "import"
            )
        )
    return candidates


def _dart_import_candidates(
    root: Node,
    source_bytes: bytes,
    resolve: Callable[[str], dart_namespace.Namespace | None] | None = None,
) -> list[Candidate]:
    """Every Dart import whose bindings this pass can name.

    Every form needs the library itself, which ``resolve`` finds when it is
    in the checkout (see :mod:`flag_cleanup.dart_namespace`), or when it is a
    Featureflip Dart SDK library whose release the package's lock pins to
    one that was audited; one it cannot read — a ``dart:`` library, any other
    package's — is never offered, except ``import 'dart:x' show A;`` of a
    library whose extensions are known (``dart_namespace.SDK_EXTENSIONS``):
    every use of a shown name but an extension spells it. Even
    a prefix needs it: an extension the library declares applies through
    ``as legacy`` too, and a call to its member spells neither the prefix nor
    any shown name, so every candidate's ``names`` carries the library's
    extension members beside what the directive binds.

    A plain ``import 'package:app/legacy.dart';`` binds every public name that
    library declares and spells none of them; its candidate carries that
    whole namespace. ``hide`` is the same import minus the hidden names. The
    other two forms bind names the directive spells:

    * a PREFIX (``as legacy``, ``deferred as legacy``), which binds exactly
      one name and is the import's only reason to exist, so the candidate is
      the whole directive. A ``show`` beside a prefix narrows what ``legacy.``
      reaches and binds nothing of its own;
    * a ``show`` list with no prefix, which binds each shown name. One name
      spans the whole directive; with siblings it spans only itself, and the
      comma goes with it in ``_apply``. More than one combinator is not
      offered: what ``show A hide B`` binds is a set difference, not a list.

    A library with a ``part`` directive offers nothing. Its part files share
    its import namespace, and they are files this pass never sees, so a name
    no longer spelled HERE can still be what a part file uses. A part file
    itself cannot carry imports, so it needs no check of its own.

    An import has no side effect in Dart to lose: a library's top-level
    initialisers run lazily, on first use, never at import time.
    """
    if any(child.type == "part_directive" for child in root.children):
        return []
    candidates = []
    for node in _walk(root):
        if node.type != "import_specification":
            continue
        directive = node.parent.parent if node.parent is not None else None
        if directive is None or directive.type != "import_or_export":
            continue
        uri = dart_namespace.uri_of(node)
        namespace = None if uri is None or resolve is None else resolve(uri)
        extensions = dart_namespace.SDK_EXTENSIONS.get(uri or "") if namespace is None else frozenset()
        if extensions is None:
            continue
        if namespace is None:
            if not any(c.type == "combinator" and c.children[0].type == "show" for c in node.children) or any(
                c.type == "as" for c in node.children
            ):
                continue
            namespace = dart_namespace.Namespace(frozenset(), frozenset())
        members = tuple(sorted(namespace.members))
        children = node.children
        prefix = next(
            (
                children[index + 1]
                for index, child in enumerate(children[:-1])
                if child.type == "as" and children[index + 1].type == "identifier"
            ),
            None,
        )
        if prefix is not None:
            name = prefix.text.decode("utf-8", "replace")
            candidate = _candidate(name, directive, source_bytes, "import")
            candidates.append(replace(candidate, names=(name, *members)))
            continue
        combinators = [c for c in children if c.type == "combinator"]
        if all(c.children[0].type == "hide" for c in combinators):
            names = set(namespace.names)
            for combinator in combinators:
                names -= {
                    c.text.decode("utf-8", "replace")
                    for c in combinator.children
                    if c.type == "identifier"
                }
            names |= namespace.members
            if names:
                candidate = _candidate(uri, directive, source_bytes, "import")
                candidates.append(replace(candidate, names=tuple(sorted(names))))
            continue
        if len(combinators) != 1 or combinators[0].children[0].type != "show":
            continue
        shown = [c for c in combinators[0].children if c.type == "identifier"]
        for name_node in shown:
            name = name_node.text.decode("utf-8", "replace")
            if name in extensions:
                continue
            candidate = _candidate(
                name,
                directive if len(shown) == 1 else name_node,
                source_bytes,
                "import",
            )
            candidates.append(replace(candidate, names=(name, *members)))
    return candidates


#: The functions Kotlin calls by CONVENTION, from an operator or a language
#: construct that spells no name: `a + b` calls `plus`, `var x by remember
#: { … }` calls `getValue`, `val (a, b) = p` calls `component1`, a `for` loop
#: calls `iterator`. Any of them can be an imported extension, and the import
#: then has a use this pass cannot count. `toString` is here too, for the
#: template that calls it.
_KOTLIN_CONVENTION_NAME = re.compile(
    r"component\d+|getValue|setValue|provideDelegate|invoke|iterator|next|"
    r"hasNext|contains|get|set|compareTo|equals|rangeTo|rangeUntil|plus|minus|"
    r"times|div|rem|mod|plusAssign|minusAssign|timesAssign|divAssign|"
    r"remAssign|modAssign|unaryPlus|unaryMinus|not|inc|dec|toString"
)


def _kotlin_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Every Kotlin ``import`` that binds one name this file can spell.

    ``import a.b.C`` binds ``C``, and the candidate is the whole directive.
    An ALIASED import is never offered: ``import java.util.Date as JDate``
    also hides ``java.util.Date`` from the file's star imports, so deleting
    it can change what a bare ``Date`` resolves to, with no ``JDate`` left to
    show it. Since engine 0.36.0 the engine deletes an aliased import its own
    fold stranded, but only when the original name is spelled nowhere in the
    file either, so no bare ``Date`` is left whose resolution could move; this
    side still never offers one. A star import binds names it never spells
    and is excluded structurally, by its ``*`` child. A name in backticks
    fails the identifier test and is left alone.

    Kotlin spells almost every use of an import, an extension call included
    (``"s".shout()`` — the import count, unlike a local's, keeps a member
    position). The exception is a function called by convention, which no
    use spells: see ``_KOTLIN_CONVENTION_NAME``. An import of one of those
    is never offered.

    Loading has no effect to lose: a JVM class initialises on first use,
    never at import.

    Since engine 0.36.0 the engine removes the imports and the literal locals
    its own Kotlin fold stranded first, so this branch and the Kotlin local
    branch are the backstop: they act on what the engine withholds (a
    non-literal value, a lambda's last statement, a name the grammar can lex
    as a keyword) and on strands this side's own edits make.
    """
    candidates = []
    for node in _walk(root):
        if node.type != "import" or not node.is_named:
            continue
        if any(child.type == "*" for child in node.children):
            continue
        path = next(
            (c for c in node.children if c.type == "qualified_identifier"), None
        )
        if path is None or not path.named_children:
            continue
        original = path.named_children[-1].text.decode("utf-8", "replace")
        alias = next(
            (
                node.children[index + 1]
                for index, child in enumerate(node.children[:-1])
                if child.type == "as"
            ),
            None,
        )
        if alias is not None:
            continue
        if not original.isidentifier() or _KOTLIN_CONVENTION_NAME.fullmatch(original):
            continue
        candidates.append(_candidate(original, node, source_bytes, "import"))
    return candidates


#: What a stranded Python import is marked with. F401 is the code ruff and
#: flake8 share for an unused import.
_PYTHON_NOQA = "  # noqa: F401"

#: A noqa directive already on the line, in any spelling a linter reads.
_PYTHON_HAS_NOQA = re.compile(r"#\s*noqa", re.IGNORECASE)


#: What a stranded Python local that is kept running is marked with: F841
#: is the code ruff and flake8 share for a local assigned and never used.
_PYTHON_LOCAL_NOQA = "  # noqa: F841"

#: The nodes a marked local's value may be made of: names, attribute reads,
#: `and`/`or`/`not`, comparisons and parentheses, over plain literals at the
#: leaves (a string without an interpolation is `string` + `string_start`/
#: `string_content`/`string_end`).
_PYTHON_MARKABLE_VALUES = frozenset({
    "identifier", "attribute", "boolean_operator", "not_operator", "comparison_operator",
    "parenthesized_expression", "true", "false", "none", "integer", "float",
    "string", "string_start", "string_content", "string_end", "escape_sequence",
})


def _python_marked_local(source: str, candidate: Candidate) -> Candidate | None:
    """``candidate`` as a mark of its statement with ``# noqa: F841``, or
    ``None`` when it is not one this pass marks.

    A stranded local this pass keeps (its value is not a literal) still fails
    ruff's default rules. Deleting it is not sound when the value reads an
    attribute: that can run a property or ``__getattr__`` (Django's lazy
    ``settings`` configures itself on first read, and raises when it cannot),
    and a name read can raise ``NameError``. So the statement keeps every byte
    and its line says the local is unused on purpose, as a stranded import's
    does.

    Only a value made of names, attribute reads, ``and``/``or``/``not``,
    comparisons and parentheses over plain literals (``settings.DEVELOPMENT
    or settings.TESTING``, ``source is sources.SCOTUS``), reading at least
    one name, on one line it has to
    itself, that can end in a comment and holds no noqa yet. A call, subscript, operator, comparison,
    f-string or conditional is left for the reviewer, as before.
    """
    if candidate.initializer is None:
        return None
    root = _parse(source, "python")
    data = source.encode("utf-8")
    value = root.descendant_for_byte_range(*candidate.initializer)
    while value is not None and (value.start_byte, value.end_byte) != candidate.initializer:
        value = value.parent
    if value is None:
        return None
    nodes = [node for node in _walk(value) if node.is_named and node.type != "comment"]
    if any(node.type not in _PYTHON_MARKABLE_VALUES for node in nodes) or not any(
        node.type == "identifier" for node in nodes
    ):
        # A literal is the deletion's to judge: one it declined (a block's
        # only statement, a would-be docstring) is left as it was.
        return None
    line_start = data.rfind(b"\n", 0, candidate.start) + 1
    line_end = data.find(b"\n", candidate.start)
    line_end = len(data) if line_end == -1 else line_end
    if data[line_end - 1 : line_end] == b"\r":
        line_end -= 1
    line = data[line_start:line_end].decode("utf-8", "replace")
    code = data[line_start:candidate.end].decode("utf-8", "replace")
    rest = data[candidate.end:line_end].decode("utf-8", "replace")
    if (
        candidate.end > line_end
        or "\r" in line
        or code[: candidate.start - line_start].strip()
        or (rest.strip() and not rest.lstrip().startswith("#"))
        or _PYTHON_HAS_NOQA.search(line)
        or not _python_line_can_end_in_a_comment(root, line_end)
    ):
        return None
    return replace(
        candidate,
        start=line_start,
        end=line_end,
        text=line,
        replacement=line + _PYTHON_LOCAL_NOQA,
    )


def _python_line_can_end_in_a_comment(root: Node, line_end: int) -> bool:
    """Whether a comment appended at ``line_end`` is a comment.

    Not inside a token that runs on past the line. A ``\\`` continuation is
    one (tree-sitter's ``line_continuation`` spans the backslash AND the
    newline), and any character after it is a SyntaxError. A triple-quoted
    string opened later on the same line is another, and would take the mark
    into its value; the string is asked as a whole, because its content token
    can START at the newline and so never straddle it.
    """
    return not any(
        node.start_byte < line_end < node.end_byte
        for node in _walk(root)
        # A comment never runs on past its line, but in a CRLF file
        # tree-sitter's comment takes in the `\r`, which `line_end` stops before.
        if (not node.child_count or node.type == "string") and node.type != "comment"
    )


def _python_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Every name a Python import binds, each offered as a MARK on its
    statement rather than a deletion.

    Python never loses an import here, because no removal keeps what the
    statement loads. Loading a module runs it, and that can register a
    handler or configure a client. The name is no safer to drop than the
    statement: ``from app import legacy`` loads the SUBMODULE ``app.legacy``
    when ``legacy`` is one, and nothing in one file can tell a submodule from
    an attribute. ``import app`` would then lose the load, and
    ``import app.legacy`` raises when ``legacy`` is an attribute. So a
    stranded import keeps every byte and gains ``# noqa: F401``, which is what
    the lint failure this pass exists for asks for. It also keeps the name for
    a module that re-exports it, an ``__init__.py`` above all.

    The mark goes at the end of the statement's FIRST line, after any comment
    already there, and only where a comment can go (see
    ``_python_line_can_end_in_a_comment``). Measured, ruff and flake8 both read an import's noqa from
    that line and accept it after a comment, and neither honours one on a
    parenthesised import's closing line. The candidate spans from the
    statement's start to the end of that line, so the record the pull request
    shows is the whole line as it now reads.

    Not offered:

    * a statement whose first line already carries a noqa, which is the
      customer's call (and the state a statement this pass marked is left
      in, so the fixpoint never marks one twice);
    * a star import, which spells nothing it binds and has no ``name``;
    * ``from __future__``, a compiler directive and a statement type of its
      own.
    """
    candidates = []
    for node in _walk(root):
        if node.type == "import_statement":
            bound = [
                child for child in node.children
                if child.type in {"dotted_name", "aliased_import"}
            ]
        elif node.type == "import_from_statement":
            # A star import has no `name` child, so it offers nothing.
            bound = [
                node.child(index)
                for index in range(node.child_count)
                if node.field_name_for_child(index) == "name"
            ]
        else:
            continue
        line_end = source_bytes.find(b"\n", node.start_byte)
        line_end = len(source_bytes) if line_end == -1 else line_end
        if source_bytes[line_end - 1 : line_end] == b"\r":
            line_end -= 1
        line = source_bytes[node.start_byte:line_end].decode("utf-8", "replace")
        # A bare `\r` ends a line too, and then "up to the next `\n`" is not
        # the first line. Old Mac line endings are rare enough to decline.
        if "\r" in line or _PYTHON_HAS_NOQA.search(line) or not _python_line_can_end_in_a_comment(
            root, line_end
        ):
            continue
        for binding in bound:
            if binding.type == "aliased_import":
                name_node = binding.child_by_field_name("alias")
            elif node.type == "import_statement":
                # `import a.b` binds `a`.
                name_node = binding.named_children[0] if binding.named_children else None
            else:
                name_node = binding
            if name_node is None:
                continue
            name = name_node.text.decode("utf-8", "replace")
            if not name.isidentifier():
                continue
            candidates.append(
                Candidate(
                    name=name,
                    start=node.start_byte,
                    end=line_end,
                    kind="import",
                    text=line,
                    replacement=line + _PYTHON_NOQA,
                )
            )
    return candidates


def _php_import_candidates(root: Node, source_bytes: bytes) -> list[Candidate]:
    """Every PHP ``use`` that binds one name, offered as a deletion.

    ``use App\\Legacy\\Flow;`` binds ``Flow``, and ``use App\\Ledger as
    Book;`` binds ``Book``; ``use function`` and ``use const`` bind the same
    way. A ``use`` runs nothing: it only tells the compiler how to spell a
    name, and no class is loaded until one is used. A use the file still
    makes is still spelled, in code, an attribute or a docblock's
    ``@param Flow``, and every one of those is counted.

    Not offered: a group (``use App\\{A, B};``) or a list (``use A, B;``),
    which would need one clause cut from the middle, and kept for the rest;
    and any use in a file with more than one ``namespace``.
    """
    if sum(1 for node in _walk(root) if node.type == "namespace_definition") > 1:
        # Each `namespace` block has its own uses, and the count here is the
        # file's, so a stranded `Foo` in one would take an unused `Foo` in
        # another with it.
        return []
    candidates = []
    for node in _walk(root):
        if node.type != "namespace_use_declaration":
            continue
        clauses = [c for c in node.named_children if c.type == "namespace_use_clause"]
        # A group's clauses sit inside its `namespace_use_group`, so a group
        # has none here.
        if len(clauses) != 1:
            continue
        clause = clauses[0]
        name_node = clause.child_by_field_name("alias")
        if name_node is None:
            path = next(
                (c for c in clause.named_children if c.type in {"qualified_name", "name"}),
                None,
            )
            if path is not None and path.type == "qualified_name":
                path = next(
                    (c for c in reversed(path.named_children) if c.type == "name"), None
                )
            name_node = path
        if name_node is None:
            continue
        name = name_node.text.decode("utf-8", "replace")
        if not name.isidentifier():
            continue
        candidates.append(_candidate(name, node, source_bytes, "import"))
    return candidates


def _import_candidates(
    source: str,
    language: str,
    before: Node | None = None,
    resolve: Callable[[str], dart_namespace.Namespace | None] | None = None,
    guarded: bool = True,
    configured: Callable[[], dict[str, frozenset[str | None]]] | None = None,
    automatic: Callable[[], bool] | None = None,
    key_constants: frozenset[str] = frozenset(),
) -> list[Candidate]:
    """Every import binding in ``source`` whose usage this pass can decide.

    ``before`` is the parsed original file, which the TS family asks whether a
    stranded statement's module was ever loaded (see ``_loaded_before``).
    ``resolve`` reads the library a Dart import names (see
    ``_dart_import_candidates``). ``guarded=False`` lifts the TS family's
    JSX and ``eval`` file guards, for sizing a budget only: another edit can
    delete the text a guard read, and the bindings it held back then count.
    ``configured`` reads the file's JSX factory options for the JSX guard,
    and ``automatic`` whether its configs set the automatic runtime, which
    lifts it (see ``_ts_import_candidates``). ``key_constants`` names the
    file's cross-file key-constant locals, which the JSX guard does not hold
    back (see there).
    """
    source_bytes = source.encode("utf-8")
    root = _parse(source, language)
    if language == "dart":
        return _dart_import_candidates(root, source_bytes, resolve)
    if language == "go":
        return _go_import_candidates(root, source_bytes)
    if language == "java":
        return _java_import_candidates(root, source_bytes)
    if language == "kt":
        return _kotlin_import_candidates(root, source_bytes)
    if language == "php":
        return _php_import_candidates(root, source_bytes)
    if language == "python":
        return _python_import_candidates(root, source_bytes)
    if language == "swift":
        # Never one. `swiftc` does not report an unused import, so leaving one
        # costs nothing, and spelling cannot decide one: an import also brings
        # in extensions, conformances and operators that no use spells.
        # `import Combine` is what makes `publisher.sink { … }` resolve.
        return []
    if language in {"ts", "tsx", "js"}:
        return _ts_import_candidates(
            root, source_bytes, before, guarded, configured, automatic, key_constants
        )
    if language == "csharp":
        return _csharp_import_candidates(root, source_bytes)
    return []


#: Node types whose evaluation cannot have a side effect. Everything absent is
#: treated as effectful, which is the safe default: a call, an `await`, a
#: channel receive and a pointer dereference can all do work or panic, and
#: deleting the declaration that holds one would silently drop it.
#:
#: Measured directly against the four grammars this pass acts on (go, java,
#: csharp, ts) rather than assumed. Six entries were missing from an earlier
#: draft of this list and are called out here because each was found by
#: parsing real source, not by reasoning about the grammar: `integer_literal`
#: and `boolean_literal` are C#'s spellings (its `true`/`false` are anonymous
#: tokens wrapped in a `boolean_literal`, unlike Go/Java's own directly-named
#: `true`/`false` nodes); `member_expression` is TS's member access (its own
#: node type, distinct from `selector_expression`/`field_access`/
#: `member_access_expression`); `object` and `array` are TS literal
#: containers; `pair` is TS's `object -> pair -> property_identifier + value`
#: nesting, without which `{a: 1}` never reads as inert. TS arrays hold their
#: values directly as children, so `array` alone suffices there.
#:
#: Literal *content* leaves are deliberately NOT listed. `_subtree_is_inert`
#: recurses into every named child regardless of the parent's classification,
#: so each string-literal type here needs its content child to pass too — and
#: three of them used to be named here for that alone. They are answered
#: structurally now (a childless node is one token, and a token runs nothing),
#: which is what stops the next grammar's content leaf from silently making
#: its whole literal effectful.
_INERT_NODES = frozenset({
    "int_literal", "float_literal", "true", "false", "nil", "null",
    "string_literal", "interpreted_string_literal", "raw_string_literal",
    "rune_literal", "char_literal", "decimal_integer_literal",
    "hex_integer_literal", "decimal_floating_point_literal", "number",
    "string", "identifier", "field_identifier", "type_identifier",
    "selector_expression", "field_access", "member_access_expression",
    "index_expression", "array_access", "element_access_expression",
    "subscript_expression", "composite_literal", "literal_value",
    "keyed_element", "array_creation_expression", "property_identifier",
    "this", "predefined_type", "shorthand_property_identifier",
    "integer_literal", "boolean_literal", "member_expression", "object",
    "array", "pair",
})

#: A TS/JS function VALUE as a whole initializer: an arrow function or a
#: function expression. Its body is not run by creating it, so the declaration
#: is inert whatever the body holds.
_TS_FUNCTION_VALUES = frozenset({
    "arrow_function", "function_expression", "function", "generator_function",
})

#: Node types an inert initializer may be WRAPPED in without becoming
#: effectful. Kept separate from `_INERT_NODES` because these carry no value of
#: their own — they are punctuation around one, so they are judged ENTIRELY by
#: what they contain.
#:
#: The array members are why a `new int[3]` is inert while a `new int[f()]` is
#: not: the size sits inside one of these, so recursing through it reaches the
#: call and rejects it, where listing the array node as inert outright would
#: have swallowed the call with it.
_INERT_WRAPPERS = frozenset({
    "parenthesized_expression", "expression_list", "literal_element",
    "array_type", "array_rank_specifier", "integral_type", "dimensions_expr",
})

#: Dart's additions to the two sets above, kept per language because several
#: of these names mean something else, or something effectful, in a grammar
#: that never had them measured. ``arguments`` is the sharpest: here it is
#: reached only through a ``const_object_expression`` (a constant, evaluated
#: at compile time, so it runs nothing), because the call shapes that also
#: hold one — ``argument_part``, ``new_expression`` — are absent and stop the
#: walk first.
#:
#: A member access (``obj.field``, ``obj?.field``) and an index
#: (``items[0]``) are inert, as they already are for C# and TypeScript. A
#: Dart getter can run code, exactly as a C# property can; the pass accepts
#: the same trade here that it accepts there.
#:
#: An interpolated string is NOT inert: ``'$obj'`` calls ``obj.toString()``,
#: which is user code. ``template_substitution`` is absent for that reason,
#: so such a literal is judged effectful — and then left standing, since a
#: string is not a statement this pass will write (see
#: ``_dart_initializer_is_a_statement``).
_DART_INERT_NODES = frozenset({
    "list_literal", "set_or_map_literal", "const_object_expression",
    "null_literal", "symbol_literal",
})
_DART_INERT_WRAPPERS = frozenset({
    "selector", "unconditional_assignable_selector",
    "conditional_assignable_selector", "index_selector", "type_arguments",
    "arguments", "argument", "named_argument", "label",
})

#: Kotlin's additions, kept per language for the reason Dart's are. A boolean
#: and ``null`` are plain ``identifier`` leaves in this grammar, so they are
#: inert already. A member access (``navigation_expression``, which ``?.``
#: and ``::`` share) is inert as it is for C#, Dart and TypeScript, getters
#: and all. An index is NOT: ``items[0]`` calls an ``operator get``, which is
#: as likely to be the customer's as the standard library's.
#:
#: A string is inert only when it interpolates nothing, and the grammar's
#: shapes make that a TEXT test rather than a node test (see
#: ``_kotlin_string_is_inert``).
_KOTLIN_INERT_NODES = frozenset({
    "number_literal", "character_literal", "navigation_expression",
    "this_expression",
})
_KOTLIN_STRINGS = frozenset({"string_literal", "multiline_string_literal"})

#: Node names Kotlin SHARES with a grammar that listed them as inert, for a
#: shape that is not inert here: Go's ``index_expression`` is a slice read,
#: Kotlin's is a call to ``operator get``.
_KOTLIN_EFFECTFUL_NODES = frozenset({"index_expression"})

#: A ``$`` that starts a template: a name (any letter, not only ASCII), a
#: backticked name, or ``${``. The
#: ``$`` of ``"cost: $"`` or ``"$5"`` interpolates nothing.
_KOTLIN_TEMPLATE = re.compile(r"\$(?:[^\W\d]|[`{])")


def _kotlin_string_is_inert(node: Node) -> bool:
    """Whether a Kotlin string literal interpolates nothing.

    Asked of the TEXT, because the grammar gives a template a node in some
    strings and not in others: a raw string's ``$name`` is an
    ``interpolation``, an ordinary string's is two ``string_content`` leaves
    with no node of its own. A template calls ``toString()``, which is user
    code, so a string holding one is effectful.
    """
    return not _KOTLIN_TEMPLATE.search(node.text.decode("utf-8", "replace"))


#: What a Python local may hold and still be deleted: a literal, for Swift's
#: and PHP's reason. CPython counts references, and measured on 3.12 a local
#: holds its object until the function returns, so deleting one that holds
#: an object (a name, an attribute, a call's result) or keeping its call as
#: a bare statement runs the object's ``__del__`` at once instead:
#: ``tempfile.TemporaryDirectory()`` then removes its directory before the
#: code after it runs. Every named node, leaves included, must be one of
#: these, so a bare ``identifier`` fails. An f-string's ``interpolation``
#: calls ``__format__`` and is absent, so such a string fails too.
_PYTHON_INERT_NODES = frozenset({
    "integer", "float", "true", "false", "none", "ellipsis", "string",
    "string_start", "string_content", "string_end", "escape_sequence",
    "concatenated_string", "list", "tuple", "set", "dictionary", "pair",
    "parenthesized_expression",
})
_PYTHON_CONTAINERS = frozenset({
    "list", "tuple", "set", "dictionary", "parenthesized_expression",
})


#: What a Swift local may hold and still be deleted: a VALUE, never a
#: reference. Swift's set is the narrowest here, and not out of caution about
#: side effects alone. A `let` keeps its object alive to the end of its
#: scope, and measured on `swiftc` 6.0, at `-Onone` and `-O` alike, deleting
#: one moves the object's `deinit` earlier. A name, a member and a closure
#: (which captures) can each hold the last strong reference to something
#: whose `deinit` cancels a subscription or releases a lock, so none of them
#: is here. A literal is a standard-library value with no `deinit`.
#:
#: A string literal is judged by its children, so one holding an
#: ``interpolated_expression`` (``"\(x)"`` calls ``description``) is not
#: inert. A dictionary is absent: a duplicate key traps at run time.
_SWIFT_INERT_NODES = frozenset({
    "integer_literal", "real_literal", "boolean_literal", "hex_literal",
    "oct_literal", "bin_literal", "line_string_literal",
    "multi_line_string_literal", "raw_string_literal", "array_literal",
    "tuple_expression", "nil_literal",
})

#: What a PHP local may hold and still be deleted: a literal, for Swift's
#: reason. PHP counts references, and measured on PHP 8.2 an object held by
#: a local is destroyed at the end of the function, but at once when the
#: assignment is gone, so its ``__destruct`` would move. Every named node in
#: the value must be one of these, leaves included: a bare ``name`` is a
#: constant, which throws when undefined, and a ``variable_name`` can hold an
#: object. An interpolated string holds a ``variable_name`` and so fails.
_PHP_INERT_NODES = frozenset({
    "integer", "float", "boolean", "null", "string", "string_content",
    "escape_sequence", "encapsed_string", "heredoc", "heredoc_start",
    "heredoc_body", "heredoc_end", "nowdoc", "nowdoc_body", "nowdoc_string",
    "array_creation_expression", "array_element_initializer",
})
_PHP_NUMBERS = frozenset({"integer", "float"})


#: What a stranded Ruby local may hold and still be deleted: a literal, and
#: every named node in it, leaves included, must be one of these. A bare
#: ``identifier`` is absent because it can be a method call (``c = compute``),
#: and a ``constant`` because a reference to one can autoload a file. A
#: heredoc is absent for a reason of SHAPE: its body is a sibling after the
#: statement, outside the assignment's span, and deleting the line would
#: leave the body behind.
_RUBY_INERT_NODES = frozenset({
    "integer", "float", "rational", "complex", "nil", "true", "false",
    "string", "string_content", "escape_sequence", "simple_symbol",
    "delimited_symbol", "array", "hash", "pair", "hash_key_symbol", "range",
})


#: What each end of a Ruby range literal is, for ``_ruby_range_ends_compare``.
_RUBY_RANGE_ENDS = {
    "integer": "real", "float": "real", "rational": "real", "nil": "nil",
    "string": "string", "simple_symbol": "symbol", "delimited_symbol": "symbol",
}


def _ruby_range_ends_compare(node: Node) -> bool:
    """Whether a Ruby range literal's ends are known to compare.

    ``Range.new`` raises ArgumentError when ``begin <=> end`` is nil, so
    ``1..'a'``, ``true..false`` and ``1i..2i`` raise, and so does ``!1..2``,
    which is ``false..2``. Two real numbers (under a sign or ``~``), two
    strings or two symbols compare, and a missing or ``nil`` end is always
    accepted.
    """
    kinds = set()
    for field in ("begin", "end"):
        end = node.child_by_field_name(field)
        if end is None:
            continue
        if end.type == "unary":
            operator = end.child_by_field_name("operator")
            if operator is None or operator.type not in {"-", "+", "~"}:
                return False
            end = end.child_by_field_name("operand")
        kind = _RUBY_RANGE_ENDS.get(end.type) if end is not None else None
        if kind is None:
            return False
        kinds.add(kind)
    return len(kinds - {"nil"}) <= 1


#: Swift's literals, the only operands its ``-``, ``+`` and ``!`` are known to
#: apply the built-in operator to. Any type can overload a prefix operator,
#: and a CUSTOM one (``√4``) is the customer's function whatever it applies
#: to.
_SWIFT_LITERALS = frozenset({
    "integer_literal", "real_literal", "boolean_literal", "hex_literal",
    "oct_literal", "bin_literal",
})


#: `unary_expression` (go/java/ts) and `prefix_unary_expression` (csharp) are
#: shared by a purely computational negation (`-1`, `!b`, `~c`) AND, in Go
#: only, a channel receive (`<-ch`) and a pointer dereference (`*p`) — both of
#: which can block or panic. The node type alone cannot distinguish them; the
#: OPERATOR CHILD can, structurally, without a per-language name list.
_UNARY_EXPRESSION_NODES = frozenset({"unary_expression", "prefix_unary_expression"})

#: Operators that are purely computational regardless of operand — safe to
#: treat as inert exactly when the operand itself is inert. Every other
#: operator sharing these node types (Go's `<-` and `*`) is effectful.
_COMPUTATIONAL_UNARY_OPERATORS = frozenset({"-", "+", "!", "~", "^"})


def is_inert(candidate: Candidate, source: str, language: str) -> bool:
    """Whether this declaration's initializer can be deleted without loss.

    Inert means no call, no object creation, no ``await``, no channel
    operation, no pointer dereference — nothing that could run code or panic.
    A declaration with no initializer at all is inert by definition.

    The classification is a whitelist and everything unknown is effectful. That
    asymmetry is deliberate: a wrongly-inert node deletes a side effect
    silently, while a wrongly-effectful one only costs the tidier of two
    correct outcomes.
    """
    if candidate.initializer is None:
        return True
    nodes = _initializer_nodes(source, candidate, language)
    return bool(nodes) and all(
        _subtree_is_inert(node, language)
        # Creating a function runs none of its body: a default parameter or a
        # call inside is evaluated only when it is called, and nothing calls a
        # value nothing reads.
        or (language in _TS_MODULE_LANGUAGES and node.type in _TS_FUNCTION_VALUES)
        for node in nodes
    )


def _initializer_nodes(
    source: str, candidate: Candidate, language: str
) -> list[Node]:
    """The node, or the run of SIBLING nodes, that spans the initializer.

    One node everywhere except Dart, whose grammar flattens a postfix chain
    into its parent: ``repo.load(id)`` is an ``identifier`` followed by two
    ``selector`` siblings, each under the declaration's ``value`` field, and
    no single node spans the three. Asked of the span rather than of a field
    name, so it answers for both shapes: the outermost nodes lying wholly
    inside it, in order. Empty when they do not cover the span exactly.
    """
    start, end = candidate.initializer
    found: list[Node] = []
    stack = [_parse(source, language)]
    while stack:
        node = stack.pop()
        if node.end_byte <= start or node.start_byte >= end:
            continue
        if start <= node.start_byte and node.end_byte <= end:
            found.append(node)
            continue
        stack.extend(node.children)
    found.sort(key=lambda node: node.start_byte)
    if not found or found[0].start_byte != start or found[-1].end_byte != end:
        return []
    return found


def _subtree_is_inert(node: Node, language: str = "") -> bool:
    # A CHILDLESS node is one token, and a token cannot run anything — the
    # behaviour in every effectful shape lives in the node that COMBINES
    # tokens (a call, an `await`, a channel receive), and that node is judged
    # on its own type before this is ever reached. So a leaf is only ever
    # asked about from inside a construct already classified inert, where it
    # is that construct's own punctuation or content.
    #
    # Structural, and it replaces three hand-listed content leaves that were
    # here for exactly this reason. A name list could only ever cover the
    # grammars someone had opened: `raw_string_literal_content` was missing,
    # so a Go raw string was judged effectful and ``x := `raw` `` was
    # rewritten to a discard while the identical `x := "plain"` beside it was
    # deleted — two string literals, two different diffs, for no reason a
    # reviewer of the output could defend.
    if language == "python":
        if not node.is_named:
            return True
        if node.type == "unary_operator":
            # `-x` calls `__neg__`; only a number takes the built-in one. And
            # `~` not even then: `~1.5` and `~2j` raise.
            operand = node.child_by_field_name("argument")
            operator = node.child_by_field_name("operator")
            return (
                operand is not None
                and operand.type in {"integer", "float"}
                and (operator is None or operator.type != "~")
            )
        # A set's element and a dict's key are hashed, and a container may
        # not be (`{[1]}` raises), so none is taken.
        hashed = (
            node.named_children if node.type == "set"
            else [node.child_by_field_name("key")] if node.type == "pair"
            else []
        )
        if any(child is None or child.type in _PYTHON_CONTAINERS for child in hashed):
            return False
        return node.type in _PYTHON_INERT_NODES and all(
            _subtree_is_inert(child, language) for child in node.children
        )
    if language == "ruby":
        if not node.is_named:
            return True
        if node.type == "unary":
            # Ruby reads `-3` as a negative literal; the grammar spells it as
            # an operator. Any other operand is a method call. Only an
            # Integer has `~`: `~1.5` raises NoMethodError.
            operand = node.child_by_field_name("operand")
            operator = node.child_by_field_name("operator")
            if operator is not None and operator.type == "~":
                return operand is not None and operand.type == "integer"
            return operand is not None and operand.type in {
                "integer", "float", "rational", "complex",
            }
        if node.type == "range" and not _ruby_range_ends_compare(node):
            return False
        if node.type == "pair" and node.child_by_field_name("value") is None:
            # `{compute:}` reads the local `compute` or calls the method.
            return False
        return node.type in _RUBY_INERT_NODES and all(
            _subtree_is_inert(child, language) for child in node.children
        )
    if language == "php":
        if not node.is_named:
            return True
        if node.type == "unary_op_expression":
            # `~true` throws and `~1.5` warns, so only the operators that do
            # neither: a sign on a number, a `!` on a boolean.
            operand = node.child_by_field_name("argument")
            operator = node.children[0].type
            return operand is not None and (
                (operator in {"-", "+"} and operand.type in _PHP_NUMBERS)
                or (operator == "!" and operand.type == "boolean")
            )
        if node.type == "array_element_initializer" and any(
            child.type == "=>" for child in node.children
        ):
            # A float key warns that it loses precision, and only an integer
            # or a string is a key PHP keeps as written.
            key = node.named_children[0] if node.named_children else None
            if key is None or key.type not in {"integer", "string", "encapsed_string"}:
                return False
        return node.type in _PHP_INERT_NODES and all(
            _subtree_is_inert(child, language) for child in node.children
        )
    if language == "swift" and node.type == "simple_identifier":
        # A name is a token, but in Swift it can hold a reference, and the
        # `let` holding it is what keeps the object alive; see
        # `_SWIFT_INERT_NODES`.
        return False
    if node.child_count == 0:
        return True
    if language == "swift":
        if node.type == "prefix_expression":
            operation = node.child_by_field_name("operation")
            target = node.child_by_field_name("target")
            return (
                operation is not None
                and operation.text in {b"-", b"+", b"!"}
                and target is not None
                and target.type in _SWIFT_LITERALS
            )
        if node.type not in _SWIFT_INERT_NODES:
            return False
        return all(_subtree_is_inert(child, language) for child in node.named_children)
    if language == "kt":
        if node.type in _KOTLIN_STRINGS:
            return _kotlin_string_is_inert(node)
        if node.type in _KOTLIN_INERT_NODES:
            return all(
                _subtree_is_inert(child, language) for child in node.named_children
            )
        if node.type in _KOTLIN_EFFECTFUL_NODES:
            return False
    if language == "csharp" and node.type == "default_expression":
        # `default` or `default(T)`: a zero value, whatever T is spelled as.
        return True
    dart = language == "dart"
    if node.type in _INERT_WRAPPERS or (dart and node.type in _DART_INERT_WRAPPERS):
        return all(
            _subtree_is_inert(child, language) for child in node.named_children
        )
    if node.type in _UNARY_EXPRESSION_NODES:
        if language == "kt" and not _kotlin_unary_operand_is_literal(node):
            return False
        return _unary_is_inert(node, language)
    if node.type not in _INERT_NODES and not (
        dart and node.type in _DART_INERT_NODES
    ):
        return False
    return all(_subtree_is_inert(child, language) for child in node.named_children)


def _kotlin_unary_operand_is_literal(node: Node) -> bool:
    """Whether a Kotlin unary operator applies to a literal.

    ``-x``, ``+x`` and ``!x`` call ``unaryMinus``, ``unaryPlus`` and ``not``,
    which any type can define as an operator (kotlinx.html's ``+"text"``
    appends to the document). Only a number or a boolean literal is known to
    take the built-in one.
    """
    operand = node.child_by_field_name("argument")
    return operand is not None and (
        operand.type == "number_literal"
        or (operand.type == "identifier" and operand.text in {b"true", b"false"})
    )


def _unary_is_inert(node: Node, language: str = "") -> bool:
    """A unary expression is inert only when its operator is purely
    computational and its operand is inert.

    Structural, not a per-language name list: Go's ``<-`` (channel receive)
    and ``*`` (pointer dereference) share `unary_expression` with negation,
    and the only way to tell them apart is to read the operator token itself.
    go/java/ts name it with an ``operator`` field (and the operand with
    ``operand`` or, for ts, ``argument``); csharp's `prefix_unary_expression`
    names neither child, so its operator is the node's first child and its
    operand the second — always exactly two children. Dart's names neither child
    either, and wraps the operator token one level deeper
    (``prefix_operator > minus_operator``); the wrapper's text is the
    operator's, so the same comparison reads it. A Dart ``await`` is a
    ``unary_expression`` with ONE child and is rejected by the count.
    """
    operator_node = node.child_by_field_name("operator")
    if operator_node is not None:
        operand = node.child_by_field_name("operand")
        if operand is None:
            operand = node.child_by_field_name("argument")
    else:
        if node.child_count != 2:
            return False
        operator_node, operand = node.children
    if operand is None:
        return False
    operator = operator_node.text.decode("utf-8", "replace")
    if operator not in _COMPUTATIONAL_UNARY_OPERATORS:
        return False
    return _subtree_is_inert(operand, language)


#: ``(declaration node type, the node type its enclosing statement list uses)``
#: per language, plus the field names holding the bound name and the value.
_VARIABLE_DECLARATIONS = {
    "dart": ("local_variable_declaration", None, None),
    "go": ("short_var_declaration", "left", "right"),
    "java": ("local_variable_declaration", None, None),
    "kt": ("property_declaration", None, None),
    "php": ("expression_statement", None, None),
    "python": ("expression_statement", None, None),
    "ruby": ("assignment", None, None),
    "swift": ("property_declaration", None, None),
    "csharp": ("local_declaration_statement", None, None),
    "ts": ("lexical_declaration", None, None),
    "tsx": ("lexical_declaration", None, None),
    "js": ("lexical_declaration", None, None),
}

#: Node types that make a declaration LOCAL. A declaration not inside one of
#: these is a field, a parameter or a package-level binding, all of which are
#: referenced from files this pass never parses — with the one exception
#: ``_variable_candidates`` describes, a TS/JS module's top level, which is
#: reachable from no other file at all.
_FUNCTION_BODIES = frozenset({
    "block", "function_body", "statement_block", "function_declaration",
    "method_declaration", "function_definition", "method", "singleton_method",
})

#: The languages where a top-level declaration can be FILE-PRIVATE, plus the
#: node that is the file. Deliberately only the TS family: Go's package-level
#: `var` is visible to every other file in the package, and java/csharp have
#: no top-level variable declaration at all, so the widening below has nothing
#: to say about any of them.
#:
#: Today this is the statement of intent rather than the mechanism, and that
#: is worth knowing before relying on it. Two accidents already refuse each
#: non-TS language on their own — none of the three spells its root node
#: `program` except java, and none spells an import `import_statement` — so
#: removing this line would change no current answer. It stays because
#: `_top_level_bindings_are_private` should be right when READ, not right
#: because of two facts about other grammars that a bump could take away.
_TS_MODULE_LANGUAGES = frozenset({"ts", "tsx", "js"})
_TS_PROGRAM = "program"

#: What proves a TS/JS file is a module — i.e. that its top-level bindings are
#: private to it. `import`/`export` is TypeScript's own test and Node's: a file
#: carrying either is an ES module and its top-level `const` is reachable from
#: nowhere else. A `require(...)` call proves the other half, CommonJS, whose
#: module wrapper gives the same guarantee.
_MODULE_EVIDENCE = frozenset({"import_statement", "export_statement"})


#: What a deleted TS/JS import becomes when it was the file's last ``import`` or
#: ``export``. Without one the file is a script, not a module: top-level
#: ``await`` stops compiling (TS1375), and a top-level ``const`` becomes a
#: global that can collide with another script's or with ``lib.dom``'s
#: (TS2451). This keeps the file a module and, unlike a bare import, loads
#: nothing, so it is right whether the deleted import loaded its module, loaded
#: an inert one, or (``import type``) never loaded anything.
MODULE_MARKER = "export {};"


def _deletes_last_module_marker(source: str, candidate: Candidate, language: str) -> bool:
    """Whether deleting ``candidate`` leaves ``source`` with no ``import`` or
    ``export`` statement, having had one.

    Only statements DIRECTLY in the program count: an ``export`` inside a
    ``declare module "x" { … }`` block declares that ambient module and does not
    make this file one. A candidate that is one specifier of a statement covers
    less than the statement, so the statement still counts as remaining.
    """
    if language not in _TS_MODULE_LANGUAGES:
        return False
    covered = False
    for node in _parse(source, language).children:
        if node.type not in _MODULE_EVIDENCE:
            continue
        if candidate.start <= node.start_byte and node.end_byte <= candidate.end:
            covered = True
        else:
            return False
    return covered


def _declared_at_top_level(source: str, candidate: Candidate, language: str) -> bool:
    """Whether ``candidate`` is declared directly in a TS/JS file's program: the
    nearest declaration around its span is the program's child."""
    root = _shared_parse(source, language)
    node: Node | None = _covering(root, candidate.start, candidate.end)
    if node == root:
        return True  # not found: doubt keeps it
    while node is not None and node.type not in ("lexical_declaration", "variable_declaration"):
        node = node.parent
    return node is not None and node.parent is not None and node.parent.type == _TS_PROGRAM


def _top_level_bindings_are_private(root: Node, language: str) -> bool:
    """Whether a declaration sitting directly in ``root`` is file-private.

    This is the one thing that makes a module-level candidate decidable, and
    it is not a formality. A top-level ``const`` in a CLASSIC script is not
    module-scoped at all — it lands in the shared script-scope every other
    ``<script>`` on the page reads, so a differential over this one file
    proves nothing about it and neutralising it breaks a caller this pass
    never saw. A module's top-level ``const`` is unreachable from outside by
    construction, so the same differential is complete.

    Asked of the file rather than of its extension, because this pass is
    handed source and a language, never a path — and it is the same question
    TypeScript and Node each answer from the file's own contents.

    Exporting is NOT tested here, and needs no test: an exported declaration
    is a child of an ``export_statement`` rather than of the program, so it
    never reaches the widened gate, and a separate ``export { client }``
    re-export is a leaf spelling the name, which the reference count already
    sees as the read it is.
    """
    if language not in _TS_MODULE_LANGUAGES:
        return False
    if any(_assigns_commonjs_exports(statement) for statement in root.children):
        return True
    for node in _walk(root):
        if node.type in _MODULE_EVIDENCE:
            return True
        if node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "identifier":
                if callee.text == b"require":
                    return True
    return False


def _assigns_commonjs_exports(statement: Node) -> bool:
    """``module.exports = …``, ``module.exports.x = …`` or ``exports.x = …`` as
    a statement of the program itself: CommonJS, whose module wrapper makes the
    top level private as ``require`` does. Only at the top level: a UMD
    bundle assigns it under a ``typeof module`` guard and also runs as a
    classic script."""
    if statement.type != "expression_statement" or not statement.named_children:
        return False
    assignment = statement.named_children[0]
    if assignment.type != "assignment_expression":
        return False
    target = assignment.child_by_field_name("left")
    while target is not None and target.type == "member_expression":
        obj = target.child_by_field_name("object")
        prop = target.child_by_field_name("property")
        if obj is not None and obj.type == "identifier":
            if obj.text == b"exports":
                return True
            return obj.text == b"module" and prop is not None and prop.text == b"exports"
        target = obj
    return False


def _variable_candidates(source: str, language: str) -> list[Candidate]:
    """Every single-name local declaration, with its initializer span.

    Computed once per text (:func:`_variable_candidates_of`): the pass asks
    for them again for every candidate it counts.

    "Local" means inside a function body — with one widening, and the reason
    it is safe is not the reason the guard was written. ``_FUNCTION_BODIES``
    stands in for "not reachable from another file", and for a field, a
    parameter or a Go package-level binding that is exactly right. It is
    wrong for a TS/JS MODULE's top-level ``const``, which is reachable from
    nowhere else at all, and the cost of getting it wrong there was a
    `no-unused-vars` error shipped to the customer in eight of the ten
    findings #2825 enumerates. So a declaration sitting directly in the
    program of a file whose top-level bindings are private (see
    ``_top_level_bindings_are_private``) is a candidate too.

    Directly in the PROGRAM, not merely outside a function: a declaration in
    a top-level ``if`` block is scoped to that block, and claiming the file
    for it would be describing a wider scope than it has. It stays out.

    Since engine 0.37.0 the engine removes the C# and TS/TSX/JS literal
    locals its own fold stranded in a block first, so those two branches are
    the backstop: they act on what the engine withholds (a non-literal value,
    a named C# type, a TS module's top level, a TS declaration with a comment
    on its line) and on strands this side's own edits make. Since 0.41.0 the
    engine also drops a stranded shorthand name from a TS/JS destructuring
    pattern that keeps another. A pattern the name would empty it keeps
    unless the value is an object literal, as it keeps ``const x = call()``,
    and the single-name pattern below takes it as it takes that local.
    """
    return list(_variable_candidates_of(source, language))


@lru_cache(maxsize=_SOURCE_CACHE)
def _variable_candidates_of(source: str, language: str) -> tuple[Candidate, ...]:
    """:func:`_variable_candidates`, once per text."""
    declaration_type, name_field, value_field = _VARIABLE_DECLARATIONS[language]
    source_bytes = source.encode("utf-8")
    root = _shared_parse(source, language)
    top_level_is_private = _top_level_bindings_are_private(root, language)
    php_memo: dict = {}
    evals = ts_fold.direct_evals(root, source_bytes) if language in _TS_MODULE_LANGUAGES else []
    candidates = []
    for node in _walk(root):
        if node.type != declaration_type:
            if language == "go" and node.type == "var_declaration" and _has_ancestor(node, _FUNCTION_BODIES):
                candidates += _go_var_candidates(node, source_bytes)
            if language == "go" and node.type in _GO_HEADER_NAMES and _has_ancestor(node, _FUNCTION_BODIES):
                candidates += _go_header_candidates(node, source_bytes)
            continue
        if not _has_ancestor(node, _FUNCTION_BODIES) and not (
            top_level_is_private
            and node.parent is not None
            and node.parent.type == _TS_PROGRAM
        ):
            continue
        if language == "go":
            candidates += _go_short_var_name_candidates(node, source_bytes)
        if language == "dart":
            pair = _dart_declared_name_and_value(node)
        elif language == "kt":
            pair = _kotlin_declared_name_and_value(node)
        elif language == "python":
            pair = _python_declared_name_and_value(node)
        elif language == "swift":
            pair = _swift_declared_name_and_value(node)
        elif language == "php":
            pair = _php_declared_name_and_value(node, php_memo)
        elif language == "ruby":
            pair = _ruby_declared_name_and_value(node)
        else:
            if language in _TS_MODULE_LANGUAGES:
                if evals and ts_fold.in_scope(evals, node.parent):
                    continue  # its string may read the name
                candidates += _require_pattern_candidates(node, source_bytes, source, language)
            pair = _declared_name_and_value(node, name_field, value_field)
            if pair is not None:
                name_node, value_node = pair
                pair = name_node, (
                    (value_node.start_byte, value_node.end_byte)
                    if value_node is not None
                    else None
                )
        if pair is None:
            continue
        name_node, initializer = pair
        name = name_node.text.decode("utf-8", "replace")
        # A binding whose declared name is not a NAME is never a candidate.
        # The bound position of a destructuring declarator is a whole pattern
        # (`const { a, b } = load()`, `const [x, y] = load()`), and taking its
        # source text as the binding name runs the differential against a
        # string nothing can reference — `{ a, b }` reaching zero says nothing
        # about `a` or `b`, and the declaration was deleted with both of them
        # still in use below it. Two properties, because they answer two
        # different questions: a pattern is not one token, in any of these
        # four grammars, and a token is not a name unless it spells like one.
        # Two of the four import paths carry the second check already; the
        # TS and C# ones do not, and do not need it — every name they can
        # produce comes from a field the grammar has already committed to
        # being an identifier.
        if name_node.child_count or not name.isidentifier():
            continue
        candidates.append(
            Candidate(
                name=name,
                start=node.start_byte,
                end=node.end_byte,
                kind="variable",
                text=source_bytes[node.start_byte:node.end_byte].decode(
                    "utf-8", "replace"
                ),
                initializer=initializer,
                binder=(name_node.start_byte, name_node.end_byte),
            )
        )
    return tuple(candidates)


def _go_var_candidates(declaration: Node, data: bytes) -> list[Candidate]:
    """The candidates a Go ``var`` declaration inside a function offers.

    ``var x T`` is a local exactly as ``x := v`` is, and Go rejects it unused
    the same way, so leaving it to the ``:=`` path alone shipped
    ``declared and not used`` whenever a fold removed the last read of one.
    Three shapes, each decided by what the deletion or discard leaves:

    * **A spec binding one name.** Its span is the whole declaration when the
      spec is the declaration's only one, and the spec alone inside a
      ``var ( … )`` holding others. ``_apply`` then treats it as it treats
      ``x := v``: deleted when its value is inert or absent, rewritten to
      ``_ = v`` when it is not. That discard is a statement on its own and a
      spec inside a group (``var ( _ = load() )``), so both spans take it.
      A grouped spec sharing a line with other code (``var (a = 1; b = 2)``)
      is not offered: deleting it would leave the ``;`` behind.
    * **A spec binding several names with no value** (``var v, w T``). Each
      name is a candidate on its own, spanning its token: no value belongs to
      it, so dropping it and its comma leaves the spec meaning what it meant
      for the others. The last name left is the first shape again.
    * **Several names with values** (``var v, w = a, b``) are never offered.
      Each name owns a value, possibly one shared call, and removing one is
      two edits this pass does not make. The keyless-wrapper proof refuses a
      receiver declared that way rather than strand it.
    """
    specs = [c for c in declaration.named_children if c.type == "var_spec"]
    for group in (c for c in declaration.named_children if c.type == "var_spec_list"):
        specs += [c for c in group.named_children if c.type == "var_spec"]
    found: list[Candidate] = []
    whole = data[declaration.start_byte : declaration.end_byte].decode("utf-8", "replace")
    for spec in specs:
        names = spec.children_by_field_name("name")
        if not names or any(n.type != "identifier" or n.text in (b"_", b"") for n in names):
            continue
        value = spec.child_by_field_name("value")
        values = [] if value is None else [c for c in value.named_children if c.type != "comment"]
        if len(names) == 1:
            if value is not None and len(values) != 1:
                continue
            node = declaration if len(specs) == 1 else spec
            if node == spec and not _alone_on_its_lines(data, spec):
                # `var (a = 1; b = 2)`: deleting `a = 1` leaves `(; b = 2)`.
                continue
            found.append(
                Candidate(
                    name=names[0].text.decode("utf-8", "replace"),
                    start=node.start_byte,
                    end=node.end_byte,
                    kind="variable",
                    text=data[node.start_byte : node.end_byte].decode("utf-8", "replace"),
                    initializer=None if not values else (values[0].start_byte, values[0].end_byte),
                    binder=(names[0].start_byte, names[0].end_byte),
                )
            )
        elif value is None:
            found += [
                Candidate(
                    name=name.text.decode("utf-8", "replace"),
                    start=name.start_byte,
                    end=name.end_byte,
                    kind="variable",
                    text=whole if len(specs) == 1 else data[spec.start_byte : spec.end_byte].decode("utf-8", "replace"),
                    binder=(name.start_byte, name.end_byte),
                )
                for name in names
            ]
    return found


#: The Go statements whose HEADER declares variables, and the field holding
#: the names: ``for v := range``, ``case v := <-ch:``, ``switch v := x.(type)``.
_GO_HEADER_NAMES = {"range_clause": "left", "receive_statement": "left", "type_switch_statement": "alias"}


def _go_header_candidates(holder: Node, data: bytes) -> list[Candidate]:
    """One candidate per name a Go statement header declares with ``:=``.

    Go rejects each unused exactly as it rejects an unused ``x := v``, but
    none can be deleted or discarded the way that is: the statement stays,
    and only its name goes (see :func:`_go_header_rewrite`). Every name of
    one header spans the same node, the name list, so its own-span check
    sees the other names and nothing else. ``for k, v = range`` assigns
    and declares nothing, so it is not offered."""
    names = holder.child_by_field_name(_GO_HEADER_NAMES[holder.type])
    if names is None or names.type != "expression_list":
        return []
    if not any(child.type == ":=" for child in holder.children):
        return []
    if any(name.type != "identifier" for name in names.named_children):
        return []
    end = holder.end_byte
    if holder.type == "type_switch_statement":
        end = next((c.end_byte for c in holder.children if c.type == ")"), end)
    text = data[names.start_byte : end].decode("utf-8", "replace")
    return [
        Candidate(
            name=name.text.decode("utf-8", "replace"),
            start=names.start_byte,
            end=names.end_byte,
            kind="variable",
            text=text,
            binder=(name.start_byte, name.end_byte),
        )
        for name in names.named_children
        if name.text != b"_"
    ]


def _go_short_var_name_candidates(declaration: Node, data: bytes) -> list[Candidate]:
    """One candidate per name of a several-name Go ``:=`` that can become ``_``.

    ``org, ok := load()`` with ``org`` stranded and ``ok`` still read cannot
    lose its declaration (``ok`` needs it) or its call, and Go rejects the
    unused ``org``. Only the name goes: ``_, ok := load()``, what the engine
    does for a name its own fold strands. A name is offered when it declares a
    variable, neither ``_`` nor a redeclaration
    (:func:`flag_cleanup.go_scope.redeclared`, which a ``:=`` assigns and
    which strands nothing), and only while another name of the list declares
    one too: without one the ``:=`` would declare nothing and not build, so
    the last such name is left and the post-transform check refuses it, as
    the engine leaves it. Every name of one declaration spans the same node,
    its name list, as a header's do, so its own-span check sees the other
    names and nothing else. A single name is the ``x := v`` candidate, not
    this.
    """
    names = declaration.child_by_field_name("left")
    if names is None or names.type != "expression_list" or len(names.named_children) < 2:
        return []
    if any(name.type != "identifier" for name in names.named_children):
        return []
    from flag_cleanup import go_scope

    new = [
        name
        for name in names.named_children
        if name.text != b"_" and not go_scope.redeclared(declaration, name)
    ]
    if len(new) < 2:
        return []
    text = data[declaration.start_byte : declaration.end_byte].decode("utf-8", "replace")
    return [
        Candidate(
            name=name.text.decode("utf-8", "replace"),
            start=names.start_byte,
            end=names.end_byte,
            kind="variable",
            text=text,
            binder=(name.start_byte, name.end_byte),
        )
        for name in new
    ]


def _go_short_var_names(source: str, candidate: Candidate) -> Node | None:
    """The name list of the several-name ``:=`` ``candidate`` was offered
    from (:func:`_go_short_var_name_candidates`), or ``None``."""
    node = _node_at(source, "go", candidate.start, candidate.end)
    if node is None or node.type != "expression_list":
        return None
    holder = node.parent
    if holder is None or holder.type != "short_var_declaration" or holder.child_by_field_name("left") != node:
        return None
    return node if len(node.named_children) > 1 else None


def _go_short_var_blank(source: str, candidate: Candidate) -> str:
    """``source`` with ``candidate``'s name in its ``:=`` written ``_``. Unlike
    a header, no trailing blank drops: the right side still yields as many
    values as the list names."""
    data = source.encode("utf-8")
    start, end = candidate.binder
    return (data[:start] + b"_" + data[end:]).decode("utf-8")


def _go_header_names(source: str, candidate: Candidate) -> Node | None:
    """The name list of the Go header ``candidate`` was offered from, or
    ``None`` when it is some other kind of candidate."""
    node = _node_at(source, "go", candidate.start, candidate.end)
    if node is None or node.type != "expression_list":
        return None
    holder = node.parent
    if holder is None or holder.type not in _GO_HEADER_NAMES:
        return None
    return node if holder.child_by_field_name(_GO_HEADER_NAMES[holder.type]) == node else None


def _go_header_rewrite(source: str, candidate: Candidate, names: Node) -> str:
    """``source`` with ``candidate``'s name gone from its statement header.

    The name becomes ``_``, and trailing blanks are dropped since they mean
    nothing there: ``for i, _ := range`` is ``for i := range``, and
    ``case v, _ := <-ch`` receives just as ``case v := <-ch`` does. When no
    name is left the ``:=`` goes too, because ``for _ := range`` declares no
    new variable and does not build: ``for range us``, ``case <-ch:`` and
    ``switch x.(type)`` are what remains. A blank before a live name stays
    (``for _, v := range``)."""
    data = source.encode("utf-8")
    kept = [
        b"_" if (name.start_byte, name.end_byte) == candidate.binder else name.text
        for name in names.named_children
    ]
    while kept and kept[-1] == b"_":
        kept.pop()
    if kept:
        return (data[: names.start_byte] + b", ".join(kept) + data[names.end_byte :]).decode("utf-8")
    operator = next(c for c in names.parent.children if c.type == ":=")
    rest = operator.next_sibling
    end = rest.start_byte if rest is not None else operator.end_byte
    return (data[: names.start_byte] + data[end:]).decode("utf-8")


def _go_header_scope(node: Node) -> Node | None:
    """What a Go header variable is visible in: its loop, its ``select``
    case or its type switch. ``None`` for any other node."""
    holder = node.parent
    if node.type != "expression_list" or holder is None or holder.type not in _GO_HEADER_NAMES:
        return None
    return holder if holder.type == "type_switch_statement" else holder.parent


def _alone_on_its_lines(data: bytes, node: Node) -> bool:
    """Whether nothing but whitespace shares ``node``'s first and last lines,
    a comment that ends on the last one aside."""
    line_start = data.rfind(b"\n", 0, node.start_byte) + 1
    after = _skip_blanks_and_comments(data, node.end_byte)
    if trailing := _LINE_COMMENT.match(data, after):
        after = trailing.end()
    line_end = data.find(b"\n", after)
    line_end = len(data) if line_end == -1 else line_end
    return not data[line_start : node.start_byte].strip() and not data[after:line_end].strip()


def _dart_declared_name_and_value(
    node: Node,
) -> tuple[Node, tuple[int, int] | None] | None:
    """The single bound name of a Dart ``local_variable_declaration`` and the
    byte span of its initializer, or ``None`` if it binds more than one name.

    The initializer is a SPAN, not a node, because the grammar flattens a
    postfix chain: ``LegacyFlow()`` arrives as an ``identifier`` and a
    ``selector`` that are both children of the declaration under the
    ``value`` field, and nothing spans the pair. From the first ``value``
    child to the last is the expression.

    Two shapes bind more than one name and are declined structurally: a
    second declarator (``final a = 1, b = 2;`` puts ``b`` in an
    ``initialized_identifier`` beside the first) and a pattern
    (``final (a, b) = pair();`` is a ``pattern_variable_declaration``, a
    different node from the ``initialized_variable_definition`` read here).

    Since engine 0.33.0 the engine removes the Dart locals its own fold
    stranded first, so this branch is the backstop: it acts on what the engine
    withholds (a member or getter value, a typed or ``late`` call, a cascade,
    a commented declaration) and on strands this side's own edits make.
    """
    definitions = [
        child for child in node.named_children
        if child.type == "initialized_variable_definition"
    ]
    if len(definitions) != 1 or len(node.named_children) != 1:
        return None
    definition = definitions[0]
    if any(child.type == "late" for child in definition.children):
        # Its initializer runs on first READ, and a stranded one is never
        # read: deleting the declaration is right but this pass's discard
        # would make the call unconditional, and an inert initializer is
        # judged as such anyway. Neither half is worth a third rule here.
        return None
    if any(c.type == "initialized_identifier" for c in definition.named_children):
        return None
    name_node = definition.child_by_field_name("name")
    if name_node is None:
        return None
    values = [
        definition.child(index)
        for index in range(definition.child_count)
        if definition.field_name_for_child(index) == "value"
    ]
    if not values:
        return name_node, None
    typed = any(
        child.end_byte <= name_node.start_byte
        and child.type not in _DART_UNTYPED_MODIFIERS
        for child in definition.named_children
    )
    if typed and any(
        node.type == "identifier" for value in values for node in _walk(value)
    ):
        # `final int id = json['id'];` casts from `dynamic` and throws on bad
        # data; deleting the declaration or keeping only its initializer
        # both lose that. A literal cannot be `dynamic`, so only an
        # initializer that names something is declined.
        return None
    return name_node, (values[0].start_byte, values[-1].end_byte)


def _kotlin_declared_name_and_value(
    node: Node,
) -> tuple[Node, tuple[int, int] | None] | None:
    """The single bound name of a Kotlin local ``val``/``var`` and the byte
    span of its initializer, or ``None`` when it is not one this pass can
    judge.

    ``property_declaration`` is also a class's PROPERTY, and a local class or
    an object expression inside a function puts one inside a function body.
    A member is read as ``local.x``, which the local count deliberately does
    not see, so only a declaration that is a statement of a ``block`` is a
    local here.

    Declined outright:

    * a destructuring declaration (``val (a, b) = p``), which binds more
      than one name and calls ``componentN`` doing it;
    * a delegated one (``val x by lazy { … }``): ``provideDelegate`` can run
      code at the declaration, and the initializer is not an expression;
    * a TYPED local whose initializer names anything. ``val x: Foo =
      javaApi()`` checks a platform type for null and throws on it, and
      deleting the line or keeping only the call both lose the throw. A
      literal has no platform type, so ``val x: Long = 3`` is still judged.
      A boolean and ``null`` are ``identifier`` leaves in this grammar and
      are told apart by their text.
    """
    if node.parent is None or node.parent.type != "block":
        return None
    if any(
        child.type in {"multi_variable_declaration", "property_delegate"}
        for child in node.children
    ):
        return None
    declarations = [c for c in node.named_children if c.type == "variable_declaration"]
    if len(declarations) != 1:
        return None
    declaration = declarations[0]
    name_node = declaration.named_children[0] if declaration.named_children else None
    if name_node is None or name_node.type != "identifier":
        return None
    value = None
    for index, child in enumerate(node.children[:-1]):
        if child.type == "=":
            value = node.children[index + 1]
            break
    if value is None:
        return name_node, None
    typed = len(declaration.named_children) > 1
    if typed and any(
        leaf.type == "identifier" and leaf.text not in _KOTLIN_LITERAL_WORDS
        for leaf in _walk(value)
    ):
        return None
    return name_node, (value.start_byte, value.end_byte)


#: The Kotlin literals this grammar parses as an ``identifier``.
_KOTLIN_LITERAL_WORDS = frozenset({b"true", b"false", b"null"})

#: Names whose call reads a function's locals without spelling any of them:
#: ``render(request, "t.html", locals())`` is a Django idiom. A scope that
#: spells one offers no local at all. ``eval``/``exec`` of a literal string is
#: already counted by its words; this covers the computed one too.
_PYTHON_NAMESPACE_READERS = frozenset({
    b"locals", b"vars", b"dir", b"eval", b"exec", b"_getframe",
    b"currentframe", b"f_locals",
})

#: The Python nodes that start a new binding scope, or (a class body) a
#: namespace whose names are attributes rather than locals.
_PYTHON_SCOPES = frozenset({"function_definition", "class_definition", "lambda"})


def _python_declared_name_and_value(
    node: Node,
) -> tuple[Node, tuple[int, int] | None] | None:
    """The one name a Python assignment statement binds in a function, and
    the span of the value it assigns, or ``None`` when it is not one this pass
    can judge.

    Python has no declaration: an ``expression_statement`` holding an
    ``assignment`` to a bare name is the binding. Only one inside a FUNCTION
    is local. A class body's assignment is an attribute anyone can read, and
    a module's is a global other files import, so the nearest enclosing scope
    must be a ``def``. A ``global``/``nonlocal`` declaration makes the name
    somebody else's, and needs no check of its own: it spells the name, so
    the scope's count never reaches zero.

    Declined: any local of a function that spells one of
    ``_PYTHON_NAMESPACE_READERS`` or any non-ASCII name, a dunder (the
    language reads it), a target that is not a bare name (``a, b = …``, ``self.x =
    …``, ``items[0] = …``), an annotation with no value (``x: int``),
    which binds nothing at run time, and a name assigned more than once in
    its function. Each assignment's own name is blanked, so ``lock = None``
    releasing what ``lock = Lock()`` held reads as stranded, and deleting it
    keeps the lock to the end of the function. A chain (``a = b = make()``)
    is offered and then left: its value is the inner assignment, which is
    not a literal.

    Since engine 0.35.0 the engine removes the Python literal locals its own
    fold stranded first, so this branch is the backstop: it acts on what the
    engine withholds (a local whose function holds a class, an outer
    function's local a nested one stopped reading) and on strands this side's
    own edits make.
    """
    scope = node.parent
    while scope is not None and scope.type not in _PYTHON_SCOPES:
        scope = scope.parent
    if scope is None or scope.type != "function_definition":
        return None
    module = scope
    while module.parent is not None:
        module = module.parent
    # `from builtins import locals as loc` at the top of the file.
    aliases = {
        alias.text
        for statement in module.named_children
        if statement.type == "import_from_statement"
        and (statement.child_by_field_name("module_name") or statement).text == b"builtins"
        for imported in statement.children_by_field_name("name")
        if imported.type == "aliased_import"
        and imported.child_by_field_name("name").text in _PYTHON_NAMESPACE_READERS
        for alias in [imported.child_by_field_name("alias")]
    }
    if any(
        leaf.type == "identifier"
        and (leaf.text in _PYTHON_NAMESPACE_READERS or leaf.text in aliases or not leaf.text.isascii())
        for leaf in _walk(scope)
    ) or b"stack()[0]" in (scope.text or b""):
        # A non-ASCII name may read any of them: Python compares names after
        # NFKC normalization, so the fullwidth `ｒetries` is `retries`.
        # `inspect.stack()[0].frame` is this function's frame.
        return None
    statements = [c for c in node.named_children if c.type != "comment"]
    if len(statements) != 1 or statements[0].type != "assignment":
        return None
    assignment = statements[0]
    name_node = assignment.child_by_field_name("left")
    value = assignment.child_by_field_name("right")
    if name_node is None or name_node.type != "identifier" or value is None:
        return None
    if re.fullmatch(rb"__.*__", name_node.text):
        # A dunder is read by the language: `__class__ = 3` changes what a
        # zero-argument `super()` resolves to.
        return None
    if sum(
        1
        for other in _walk(scope)
        if other.type == "assignment"
        and (target := other.child_by_field_name("left")) is not None
        and target.type == "identifier"
        and target.text == name_node.text
    ) > 1:
        return None
    return name_node, (value.start_byte, value.end_byte)


#: The children a Swift local may have and still be judged here: ``let``/
#: ``var``, its name, a type and a value. Anything else is declined, and each
#: for a reason: an ``attribute`` is a property wrapper, whose ``init`` runs
#: code; ``lazy`` runs the initializer on first read, never at the
#: declaration; ``weak``/``unowned`` arrive as ``modifiers``; and a
#: ``willset_didset_block`` or ``computed_property`` is code of its own.
#: ``async let`` starts a child task, and its ``async`` is an ANONYMOUS
#: child, so it is checked for apart from these.
_SWIFT_LOCAL_PARTS = frozenset({"value_binding_pattern", "pattern", "type_annotation"})


def _swift_declared_name_and_value(
    node: Node,
) -> tuple[Node, tuple[int, int] | None] | None:
    """The one name a Swift local ``let``/``var`` binds and the span of its
    value, or ``None`` when it is not one this pass can judge.

    ``property_declaration`` is a type's stored property as well, and a
    file's top-level ``let`` in a ``main.swift`` is a global, so only a
    declaration that is a statement (its parent is ``statements``) is a local.

    Declined: a second name (``let a = 1, b = 2``) or a pattern (``let (a,
    b) = pair()``), any child outside ``_SWIFT_LOCAL_PARTS``, and a TYPED
    local with a value. A literal is only a standard-library value when
    nothing names its type: ``let x: Money = 3`` runs the customer's
    ``init(integerLiteral:)``.

    Since engine 0.36.0 the engine removes the literal locals its own fold
    stranded in a function first, so this branch is the backstop: it acts on
    what the engine withholds (a local beside a call label of its name, a
    closure's or an accessor's local, a function holding ``#if``) and on
    strands this side's own edits make.
    """
    if node.parent is None or node.parent.type != "statements":
        return None
    if any(
        (child.is_named and child.type not in _SWIFT_LOCAL_PARTS
         and node.field_name_for_child(index) != "value")
        or child.type == "async"
        for index, child in enumerate(node.children)
    ):
        return None
    names = [
        node.child(index)
        for index in range(node.child_count)
        if node.field_name_for_child(index) == "name"
    ]
    if len(names) != 1:
        return None
    # A pattern (`(a, b)`) has no `bound_identifier`; only a plain name does.
    bound = names[0].child_by_field_name("bound_identifier")
    if bound is None:
        return None
    value = node.child_by_field_name("value")
    if value is None:
        return bound, None
    if any(child.type == "type_annotation" for child in node.children):
        return None
    return bound, (value.start_byte, value.end_byte)


#: The PHP nodes that read every local of their scope without spelling one:
#: an included file runs in the including function's scope, and ``$$name`` is
#: any local at all. A scope holding one offers no local.
_PHP_NAMESPACE_READERS = frozenset({
    "include_expression", "include_once_expression", "require_expression",
    "require_once_expression", "dynamic_variable_name",
})

#: The PHP functions that do the same by name: ``compact('total')`` reads
#: ``$total`` by a string. Matched as ANY ``name`` leaf, so a qualified
#: ``\\get_defined_vars()`` counts, and PHP refuses to call the first five
#: dynamically, so a name is the only way to reach one. The last three run a
#: string as code in this scope on PHP 7 (``assert`` given a string, the
#: ``mb_ereg*_replace`` pair under the ``e`` option), where a dynamic call of
#: them is not refused; the name is all that can be checked. Any ``name``
#: leaf counts, so an ``Assert::`` class withholds too, as it does in the
#: engine.
_PHP_NAMESPACE_FUNCTIONS = frozenset({
    b"compact", b"extract", b"get_defined_vars", b"eval", b"parse_str",
    b"assert", b"mb_ereg_replace", b"mb_eregi_replace",
})

#: Variables every scope shares. Writing one is never local.
_PHP_SUPERGLOBALS = frozenset({
    "GLOBALS", "_SERVER", "_GET", "_POST", "_FILES", "_COOKIE", "_SESSION",
    "_REQUEST", "_ENV", "this",
})

#: The PHP nodes that start a new variable scope.
_PHP_SCOPES = frozenset({
    "function_definition", "method_declaration", "anonymous_function",
    "arrow_function",
})


def _php_reader_aliases(node: Node) -> frozenset[bytes]:
    """The local names a ``use function`` gives one of
    ``_PHP_NAMESPACE_FUNCTIONS`` in the file holding ``node``
    (``use function get_defined_vars as vars;``)."""
    root = node
    while root.parent is not None:
        root = root.parent
    aliases = set()
    for clause in _walk(root):
        if clause.type != "namespace_use_clause":
            continue
        alias = clause.child_by_field_name("alias")
        target = next(
            (c for c in clause.named_children if c.type in {"qualified_name", "name"}),
            None,
        )
        if alias is None or target is None:
            continue
        last = target.text.rsplit(b"\\", 1)[-1].lower()
        if last in _PHP_NAMESPACE_FUNCTIONS:
            aliases.add(alias.text.lower())
    return frozenset(aliases)


def _php_assigned_name(node: Node) -> str | None:
    """The variable a plain ``$name = value;`` statement writes, or ``None``."""
    if node.type != "expression_statement":
        return None
    statements = [c for c in node.named_children if "comment" not in c.type]
    if len(statements) != 1 or statements[0].type != "assignment_expression":
        return None
    left = statements[0].child_by_field_name("left")
    if left is None or left.type != "variable_name":
        return None
    name_node = next((c for c in left.named_children if c.type == "name"), None)
    return None if name_node is None else name_node.text.decode("utf-8", "replace")


def _php_declared_name_and_value(
    node: Node, memo: dict | None = None
) -> tuple[Node, tuple[int, int] | None] | None:
    """The one variable a PHP assignment statement writes in a function, and
    the span of the value, or ``None`` when it is not one this pass can judge.

    PHP has no declaration: ``$total = 3;`` is the binding, and it may also
    be a REASSIGNMENT. Every way to bind the name other than a plain
    assignment spells it (a parameter, ``global``, ``static``, ``foreach …
    as``, a reference), and a spelling keeps the count above zero. A second
    plain assignment does not, since each one's own name is blanked, so a
    variable assigned more than once in its scope is declined: the one left
    standing may be what releases an object the other held.

    Only a function's or a method's own scope: a closure or an arrow
    function has no name to pair, and a file's top-level variables are
    globals that an including file shares. Declined: any local of a scope
    holding one of ``_PHP_NAMESPACE_READERS`` or calling one of
    ``_PHP_NAMESPACE_FUNCTIONS``, a superglobal, and anything but a plain
    ``$name = value`` (``$a = &$b``, ``$a += 1`` and ``$a[] = 1`` are other
    nodes or another left side).

    Since engine 0.35.0 the engine removes the PHP literal locals and the
    ``use`` imports its own fold stranded first, so this branch is the
    backstop: it acts on what the engine withholds and on strands this side's
    own edits make.

    ``memo`` carries what the answer shares with every other statement of
    the same tree (the file's reader aliases, and per scope the two facts
    below), so a caller asking for each statement in turn walks the file and
    each scope once rather than once per statement.
    """
    scope = node.parent
    while scope is not None and scope.type not in _PHP_SCOPES:
        scope = scope.parent
    if scope is None:
        return None
    if memo is None:
        memo = {}
    if "readers" not in memo:
        memo["readers"] = _PHP_NAMESPACE_FUNCTIONS | _php_reader_aliases(node)
    readers = memo["readers"]
    key = (scope.type, scope.start_byte, scope.end_byte)
    if key not in memo:
        reads_namespace = False
        assigned: Counter[str] = Counter()
        for leaf in _walk(scope):
            if leaf.type in _PHP_NAMESPACE_READERS or (
                leaf.type == "name" and leaf.text.lower() in readers
            ):
                reads_namespace = True
            written = _php_assigned_name(leaf)
            if written is not None:
                assigned[written] += 1
        memo[key] = reads_namespace, assigned
    reads_namespace, assigned = memo[key]
    if reads_namespace:
        return None
    name = _php_assigned_name(node)
    if name is None or name in _PHP_SUPERGLOBALS:
        return None
    if assigned[name] > 1:
        # `$lock = null;` releasing what `$lock = new Lock();` held: deleting
        # it would move that object's `__destruct` to the end of the function.
        return None
    assignment = next(c for c in node.named_children if "comment" not in c.type)
    left = assignment.child_by_field_name("left")
    value = assignment.child_by_field_name("right")
    if value is None:
        return None
    name_node = next(c for c in left.named_children if c.type == "name")
    return name_node, (value.start_byte, value.end_byte)


#: The Ruby nodes that start a new local scope. A block and a lambda see the
#: locals around them, but bind their own.
_RUBY_SCOPES = frozenset({
    "method", "singleton_method", "block", "do_block", "lambda", "class",
    "module", "singleton_class",
})

#: Names whose use reads a method's locals without spelling them: ERB's
#: ``template.result(binding)`` is the everyday one. A scope that spells one
#: offers no local at all.
_RUBY_NAMESPACE_READERS = frozenset({
    b"binding", b"local_variables", b"eval", b"instance_eval", b"class_eval",
    b"module_eval", b"instance_exec", b"class_exec", b"module_exec",
})


def _ruby_declared_name_and_value(
    node: Node,
) -> tuple[Node, tuple[int, int] | None] | None:
    """The local a Ruby assignment statement writes in a method, and the span
    of its value, or ``None`` when it is not one this pass can judge.

    Ruby has no declaration: the first ``legacy = …`` makes ``legacy`` a
    local, and a later one reassigns it. Every other way the name comes to
    exist spells it (a parameter, a block parameter, ``legacy ||= …``, a
    multiple assignment), and a spelling keeps the count above zero.

    Declined: every local of a scope that spells one of
    ``_RUBY_NAMESPACE_READERS``. A scope that is not a ``def`` is declined
    when it is paired (``_ruby_scope_key``). A left side that is not a plain
    name (``@x``, ``$x``, ``obj.x``, ``a, b``) fails the name test every
    candidate gets, and a constant cannot be assigned in a method.

    An assignment inside an expression (``log(a = 3)``, ``a = 3 if ok``) is
    offered like any other. Its value is its right side, so keeping the call
    keeps the expression's value, and a deletion there always shares its line
    with the rest of the expression, which ``_ruby_deletable_lines`` declines.

    Since engine 0.32.0 the engine removes the Ruby locals its own fold
    stranded first, so this branch is the backstop: it acts on what the engine
    withholds and on strands this side's own edits make.
    """
    scope = node.parent
    while scope is not None and scope.type not in _RUBY_SCOPES:
        scope = scope.parent
    if scope is None:
        return None
    if any(
        leaf.text.lstrip(b":") in _RUBY_NAMESPACE_READERS
        for leaf in _walk(scope)
        if not leaf.child_count
    ):
        # Spelled as a name or as a symbol: `send(:binding)` and
        # `method(:eval)` reach the same thing.
        return None
    left = node.child_by_field_name("left")
    value = node.child_by_field_name("right")
    if left is None or value is None:
        return None
    return left, (value.start_byte, value.end_byte)


#: The words before a Dart local's name that are NOT a type annotation.
_DART_UNTYPED_MODIFIERS = frozenset({
    "final_builtin", "const_builtin", "inferred_type", "late",
})


def _has_ancestor(node: Node, types: frozenset[str]) -> bool:
    current = node.parent
    while current is not None:
        if current.type in types:
            return True
        current = current.parent
    return False


def _declared_name_and_value(
    node: Node, name_field: str | None, value_field: str | None
) -> tuple[Node, Node | None] | None:
    """The single bound name and its initializer, or ``None`` if not single.

    Go's ``short_var_declaration`` names its sides with fields; Java and TS
    nest a declarator whose own ``name``/``value`` fields carry the answer
    directly. C# nests ONE LEVEL DEEPER than those two
    (``local_declaration_statement -> variable_declaration ->
    variable_declarator``) and its declarator has NO ``value`` field at all —
    both measured, not assumed. Missing either correction leaves C# variables
    unreachable (no candidates ever produced) or, worse, produces a candidate
    whose initializer always reads as absent — which would classify every C#
    variable as inert and delete its declaration, call included.
    """
    if name_field is not None:
        left = node.child_by_field_name(name_field)
        right = node.child_by_field_name(value_field)
        if left is None or len(left.named_children) > 1:
            return None
        name_node = left.named_children[0] if left.named_children else left
        if right is not None and len(right.named_children) > 1:
            return None
        value_node = right.named_children[0] if right and right.named_children else right
        return name_node, value_node
    declarators = [
        child
        for child in node.named_children
        if child.type
        in {"variable_declarator", "variable_declaration"}
    ]
    if len(declarators) != 1:
        return None
    declarator = declarators[0]
    if declarator.type == "variable_declaration":
        # C#'s intermediate wrapper. Descend to the real declarator, and
        # require exactly one — `int x = 1, y = 2;` binds more than one name
        # and must be skipped, the same as Go's `a, b := f()`.
        inner = [
            child for child in declarator.named_children
            if child.type == "variable_declarator"
        ]
        if len(inner) != 1:
            return None
        declarator = inner[0]
    name_node = declarator.child_by_field_name("name")
    if name_node is None:
        return None
    # Two distinct nodes from here on, and conflating them is a live trap.
    # `_sole_bound_name` can descend INTO the bound position — for
    # `const { client } = …` the name is a child of the pattern, not a child
    # of the declarator — so the C# fallback below, which identifies the
    # initializer as "the named child that is not the name", has to keep
    # comparing against the declarator's own child. Reassigning over
    # `name_node` would leave the pattern itself looking like an initializer.
    bound_name = _sole_bound_name(name_node)
    if bound_name is None:
        return None
    value_node = declarator.child_by_field_name("value")
    if value_node is None:
        # C# leaves the initializer with no field name at all. Fall back to
        # whichever named child is not the name — present only when an
        # initializer actually exists (a bare `int x;` declarator has just
        # the one named child, the name itself).
        rest = [child for child in declarator.named_children if child != name_node]
        if rest:
            value_node = rest[-1]
    return bound_name, value_node


#: The TS destructuring patterns whose bound position is a whole pattern
#: rather than a name. Both are containers, and their punctuation is
#: anonymous, so "how many names does this bind" is a count of named children.
_DESTRUCTURING_PATTERNS = frozenset({"object_pattern", "array_pattern"})


def _sole_bound_name(name_node: Node) -> Node | None:
    """``name_node`` itself, or the ONE name a destructuring pattern binds.

    ``const { client } = require('./ff')`` binds exactly one name, and the
    declaration's own span is the whole statement — so the "referenced
    before, referenced nowhere after" differential answers for it exactly as
    it does for ``const client = ...``. That was not true of a pattern in
    general, which is why the caller declines one: taking ``{ a, b }``'s
    source text as the binding name runs the differential against a string
    nothing can reference, and the declaration goes with both names still in
    use below it.

    So the restriction is a COUNT, and it is the same "solo or shared" count
    ``_ts_import_candidates`` makes over an ``import_clause``: a span may
    only be removed for a binding when that binding is the span's only
    reason to exist. More than one name, and there is a sibling to strand.

    Only the count is decided here. The caller's existing "a token, and it
    spells like a name" guard is what rejects the shapes that bind one name
    through a node that is not one — ``{ a: b }``'s ``pair_pattern`` and
    ``{ ...r }``'s ``rest_pattern`` both have children, so both fall out
    there rather than needing a list of their own.
    """
    if name_node.type not in _DESTRUCTURING_PATTERNS:
        return name_node
    bound = name_node.named_children
    return bound[0] if len(bound) == 1 else None


#: The node a shorthand name in an object pattern is (``a`` in ``{ a, b }``).
_PATTERN_NAME = "shorthand_property_identifier_pattern"


def _is_require(node: Node | None) -> bool:
    """``require("./m")``: the callee is the identifier, one string argument."""
    if node is None or node.type != "call_expression":
        return False
    callee = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    specs = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
    return (
        callee is not None
        and callee.type == "identifier"
        and callee.text == b"require"
        and len(specs) == 1
        and specs[0].type == "string"
    )


def _require_pattern_candidates(
    node: Node, source_bytes: bytes, source: str, language: str
) -> list[Candidate]:
    """One candidate per name of ``const { a, b } = value``.

    For ``require("./m")`` that declaration is an import in all but spelling,
    so it loses one name the way ``import { a, b }`` does: the shorthand name
    alone, with its comma (``_sits_in_comma_separated_list``), and the
    declaration stays for the others. The candidate's span is the name, its
    initializer ``None``, so ``_apply`` can only delete it and the ``require``
    still runs. Once one name is left the pattern binds one name, and the
    whole-declaration candidate takes over (``require("./m");``).

    For any other value the names are offered ALL OR NOTHING, and only when
    the whole declaration will then go: each name is tied to its siblings
    (``Candidate.siblings``) and goes only once every one of them is unread,
    and the names are offered at all only when the one-name declaration they
    leave is one the pass removes (an inert value) or discards to a bare
    statement (``_is_statement_expression``). A value that is neither
    (``load() as any``, ``x!``, ``x ?? {}``, ``load() satisfies T``, ``x?.y``,
    a ternary, an object literal) would leave the pattern half-emptied, so no
    name is offered; neither is a pattern with a comment inside it, which is
    not the one-name declaration the later rounds look for.

    Declined unless the pattern holds nothing but shorthand names. A rest
    element would receive the dropped property, a default (``{ a = f() }``)
    is code, and a renamed ``{ a: b }`` is not one token. Dropping a name from
    a non-``require`` object skips a property read, which a getter can make do
    work; that is the trade the one-name pattern already makes when the call
    stays. A module's exports are read the same way an import binding is.
    """
    declarators = [c for c in node.named_children if c.type == "variable_declarator"]
    if len(declarators) != 1:
        return []
    pattern = declarators[0].child_by_field_name("name")
    if pattern is None or pattern.type != "object_pattern":
        return []
    value = declarators[0].child_by_field_name("value")
    if value is None:
        return []
    if any(c.type == "comment" for c in pattern.named_children) and not _is_require(value):
        return []
    names = [c for c in pattern.named_children if c.type != "comment"]
    if len(names) < 2 or any(c.type != _PATTERN_NAME for c in names):
        return []
    texts = [
        source_bytes[name.start_byte:name.end_byte].decode("utf-8", "replace")
        for name in names
    ]
    siblings = not _is_require(value)
    if siblings and not _one_name_form_goes(node, value, names[0], source_bytes, source, language):
        return []
    found = []
    for name, text in zip(names, texts):
        if not text.isidentifier():
            continue
        found.append(
            Candidate(
                name=text,
                start=name.start_byte,
                end=name.end_byte,
                kind="variable",
                text=text,
                binder=(name.start_byte, name.end_byte),
                siblings=tuple(t for t in texts if t != text) if siblings else (),
            )
        )
    return found


def _one_name_form_goes(
    declaration: Node, value: Node, name: Node, source_bytes: bytes, source: str, language: str
) -> bool:
    """Whether ``declaration`` with its pattern cut to one name would be
    removed whole or discarded to a bare statement: the candidate the one-name
    pattern becomes, asked the two questions ``_apply`` asks of it."""
    stand_in = Candidate(
        name=source_bytes[name.start_byte:name.end_byte].decode("utf-8", "replace"),
        start=declaration.start_byte,
        end=declaration.end_byte,
        kind="variable",
        text="",
        initializer=(value.start_byte, value.end_byte),
        binder=(name.start_byte, name.end_byte),
    )
    return is_inert(stand_in, source, language) or _is_statement_expression(
        source, stand_in, language
    )


#: How each language spells "evaluate this and throw the value away".
#: Go's ``_ = expr`` is legal for EVERY expression, which is why Go never
#: reaches the leave-alone branch. The other three have no such universal
#: spelling: a bare expression statement is legal exactly for the invocation /
#: object-creation / ``await`` forms, which is what makes an initializer
#: effectful in the first place — so the overlap is total in practice and the
#: guard below is the honest backstop for the rest.
_DISCARD_PREFIX = {"go": "_ = "}

#: The languages whose discard needs no ``;``. Kotlin, Python and Ruby end a
#: statement at the newline, and ktlint's `no-semi` and RuboCop's
#: `Style/Semicolon` flag one written anyway.
_NO_STATEMENT_TERMINATOR = frozenset({"go", "kt", "python", "ruby"})

#: Node types that ARE a legal expression statement in Java, C# and TS. Java's
#: list is JLS 14.8; C# and TS admit the same shapes plus ``await``.
#:
#: `unary_expression`/`prefix_unary_expression` is deliberately absent: it is
#: how a plain negation (`-1`) reaches an initializer, and `-1;` is not a
#: legal statement in any of these languages under JLS 14.8 — an earlier
#: draft of this set included it, which would have emitted uncompilable Java
#: for exactly that shape. A negation IS caught upstream, by `is_inert`
#: (`_unary_is_inert`), which deletes the whole declaration instead of
#: routing it through this discard path; this set only needs to describe what
#: is safe to keep as a bare statement, and a bare unary expression never is.
_STATEMENT_EXPRESSIONS = frozenset({
    "method_invocation", "object_creation_expression", "invocation_expression",
    "call_expression", "new_expression", "await_expression",
    "assignment_expression", "update_expression",
})

#: The node a Dart initializer may START with and still stand as a statement
#: once its declaration is gone. Dart admits any expression as a statement,
#: so what this guards is not legality but how a statement's FIRST TOKEN is
#: read: one starting with `{` is a block (a map literal's `{'a': f()};`
#: does not parse), one starting with `const` is a declaration, and a
#: function literal at statement start is not an expression statement at
#: all. Starting from a name, `new` or `await` is unambiguous, and those are
#: also the shapes an effectful initializer overwhelmingly takes: a call, a
#: constructor, a cascade, an awaited future.
_DART_STATEMENT_STARTS = frozenset({"identifier", "new_expression", "this"})

#: The languages whose deleted first-line import takes the blank line below it
#: along. None of their grammars gives a leading blank line any meaning, and
#: each formatter (`dotnet format`, `dart format`, Prettier) strips one. Go is
#: absent because its first line is always `package`, never an import.
_LEADING_BLANK_IS_MEANINGLESS = frozenset({"ts", "tsx", "js", "csharp", "dart", "java", "kt"})

#: The languages whose standard linter fails on two blank lines in a row,
#: which a deleted line between two blank lines leaves behind: ktlint's
#: `no-consecutive-blank-lines` and SwiftLint's `vertical_whitespace`, each
#: in its default rule set, PHP-CS-Fixer's `no_extra_blank_lines`, which
#: every PSR-12 and Symfony rule set includes, RuboCop's default
#: `Layout/EmptyLines`, and in Java `google-java-format` and in Dart
#: `dart format`, which rewrite them (`dart format --set-exit-if-changed` is
#: the usual Flutter CI gate).
_BLANK_RUN_IS_AN_ERROR = frozenset({"dart", "java", "kt", "php", "ruby", "swift"})


def _apply(source: str, candidate: Candidate, language: str) -> str | None:
    """Remove or neutralise ``candidate``; ``None`` when neither is possible.

    An import is deleted, unless it carries a ``replacement``. That is a TS/JS
    statement whose module load must survive, and it becomes the bare
    ``import "./m";`` in place (see ``_ts_import_candidates``). No other
    import in these languages is kept for its load: Java and C# imports only
    name things, and Go refuses to compile an unused import, so it has to go.

    A variable is three-way: an inert initializer is deleted with its
    declaration, an effectful one is rewritten to a discard so the call
    survives, and anything that is neither is left exactly as it was.

    Only the DELETE half is refused for a declaration that fills a slot in
    its parent's grammar (``_fills_a_parent_slot``); such a candidate FALLS
    THROUGH to the discard half rather than being abandoned. That is the
    whole point of the distinction: `if _ = 3; cond {` and
    `for (compute(); hasNext(); )` are legal in their headers, so refusing a
    header declaration outright gives up a working outcome — and in Go it
    gives up a REQUIRED one. A stranded Go local that is neither deleted nor
    discarded is `declared and not used`, which is a compile error, and one
    that no gate downstream can see: the file still parses, so Gate 1 passes
    it and the pull request simply does not build. Abandoning an inert header
    declaration is therefore strictly worse than the hole it was meant to
    avoid — a hole is loud, a non-building branch is silent.
    """
    data = source.encode("utf-8")
    if (
        language == "kt"
        and candidate.kind == "variable"
        and _kotlin_ends_a_value_block(source, candidate)
    ):
        return None
    if language == "go" and candidate.kind == "variable":
        names = _go_header_names(source, candidate)
        if names is not None:
            return _go_header_rewrite(source, candidate, names)
        if _go_short_var_names(source, candidate) is not None:
            return _go_short_var_blank(source, candidate)
    if candidate.replacement is not None:
        return (
            data[: candidate.start]
            + candidate.replacement.encode("utf-8")
            + data[candidate.end :]
        ).decode("utf-8")
    deletable = candidate.kind == "import" or is_inert(candidate, source, language)
    lines = None
    if language == "python":
        lines = _python_deletable_lines(source, candidate)
        if lines is None:
            deletable = False
    elif language == "swift" and candidate.kind == "variable":
        lines = _swift_deletable_lines(source, candidate)
        if lines is None:
            deletable = False
    elif language == "php":
        if candidate.kind == "import":
            block = _php_lone_block(source, candidate)
            if block is not None:
                return (data[: block[0]] + data[block[1] :]).decode("utf-8")
        lines = _php_deletable_lines(source, candidate)
        if lines is None and candidate.kind == "variable":
            deletable = False
        if lines is None and candidate.kind == "import":
            # Sharing its line (`<?php use X; $y = 1; ?>`): the space after it
            # goes too, or the tag is left followed by two.
            end = candidate.end
            while data[end : end + 1] in (b" ", b"\t"):
                end += 1
            if data[candidate.end : end] and data[end : end + 1] not in (b"\n", b"\r", b""):
                return (data[: candidate.start] + data[end:]).decode("utf-8")
    elif language == "ruby":
        lines = _ruby_deletable_lines(source, candidate)
        if lines is None:
            deletable = False
    if deletable and not _fills_a_parent_slot(source, candidate, language):
        start, end = candidate.start, candidate.end
        if _sits_in_comma_separated_list(source, candidate, language):
            if language == "dart" and candidate.kind == "import":
                spread = _expand_over_dart_separator(source, start, end)
                if spread is None:
                    return None
                start, end = spread
            else:
                start, end = _expand_over_separator(data, start, end)
        if language == "go" and candidate.kind == "import":
            start, end = _go_import_comments(data, start, end)
        elif language == "go" or (language == "dart" and candidate.kind == "variable"):
            start, end = _local_line_comment(data, start, end)
        start, end = lines or _expand_to_whole_lines(data, start, end)
        if (
            start == _bom_length(data)
            and language in _LEADING_BLANK_IS_MEANINGLESS
            and (candidate.kind == "import" or language in _TS_MODULE_LANGUAGES)
        ):
            # The file's first line went, so the blank line that separated
            # the imports from the code would now open the file. In the TS
            # family a top-level declaration opens a file too, as the
            # CommonJS `const { client } = require("./m")` does.
            while data[end:].startswith((b"\n", b"\r\n")):
                end += 1 if data[end : end + 1] == b"\n" else 2
        elif language == "go":
            start, end = _go_blank_lines(data, start, end)
        elif (
            language in _BLANK_RUN_IS_AN_ERROR
            and (start, end) != (candidate.start, candidate.end)
            and data[:start].endswith((b"\n\n", b"\n\r\n"))
        ):
            # The line above is blank, so a blank line below would make two.
            while data[end:].startswith((b"\n", b"\r\n")):
                end += 1 if data[end : end + 1] == b"\n" else 2
        return (data[:start] + data[end:]).decode("utf-8")
    if candidate.initializer is None:
        return None
    init_start, init_end = candidate.initializer
    initializer = data[init_start:init_end].decode("utf-8")
    prefix = _DISCARD_PREFIX.get(language)
    if language == "dart":
        if not _dart_initializer_is_a_statement(source, candidate):
            return None
    elif language == "kt":
        if not _kotlin_initializer_is_a_statement(source, candidate):
            return None
    elif language == "python":
        # Never, for PHP's reason: CPython would free the call's object at
        # once, where the local held it until the function returned, and its
        # `__del__` would move. Measured on 3.12.
        return None
    elif language == "ruby":
        # Only a call, which a statement can be on its own: RuboCop's
        # `Lint/Void` flags a constant, a literal or a variable kept as one,
        # and a bare name may be a method call or may not.
        value = _node_at(source, "ruby", init_start, init_end)
        if value is None or value.type != "call":
            return None
    elif language == "php":
        # Never, for Swift's reason below: a call's object would be
        # destroyed at once, where the variable held it to the end of the
        # function, and its `__destruct` would move.
        return None
    elif language == "swift":
        # Never. `_ = LegacyFlow(ctx)` is `swiftc`'s own fix-it, and it
        # releases the object at once where the `let` held it to the end of
        # the scope: measured, a `deinit` that cancels a subscription or
        # releases a lock then runs before the code after it. No spelling
        # keeps both the call and the lifetime, so the declaration stays.
        return None
    elif prefix is None and not _is_statement_expression(source, candidate, language):
        return None
    if language in _TS_MODULE_LANGUAGES:
        # `function () {…}.bind(null);` is a declaration in statement position,
        # and a SyntaxError; the parenthesised discard is the expression. Any
        # discard starting with `(`, `[`, a backtick or an operator -- the
        # parenthesised one, an IIFE `(function () {…})()`, `[a, b].map(f)` --
        # is continued by a statement above it that does not end in `;`, so
        # the declaration is kept then rather than discarded.
        if ts_syntax.RESTRICTED_STATEMENT_START.match(initializer):
            initializer = f"({initializer})"
        if _ASI_CONTINUES.match(initializer) and not _parenthesis_starts_a_statement(
            source, candidate, language
        ):
            return None
    replacement = f"{prefix or ''}{initializer}"
    if language not in _NO_STATEMENT_TERMINATOR:
        replacement += _terminator(source, candidate, language)
    return (
        data[: candidate.start] + replacement.encode("utf-8") + data[candidate.end :]
    ).decode("utf-8")


_BLANK_LINE = re.compile(rb"[ \t]*\r?\n")
_LINE_COMMENT = re.compile(rb"[ \t]*//[^\n]*")


def _go_import_comments(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a deleted Go import spec over the comments that belong to it.

    A ``// comment`` after the spec on its own line goes with it: left, it is
    a line of its own that gofmt re-indents. So do the whole-line comments
    directly above the spec when the spec is the only import in its section
    (a blank line or the group's ``(`` above them, a blank line or ``)``
    below it): they head that section, and left alone they become the last
    line of the group, which gofmt rewrites too. A comment heading a section
    that keeps other imports stays.
    """
    if trailing := _LINE_COMMENT.match(data, end):
        end = trailing.end()
    line_start = data.rfind(b"\n", 0, start) + 1
    if data[line_start:start].strip() or data.startswith(b"import", start):
        # Not alone on its line, or a whole declaration, whose comment above
        # is the file's to keep (a cgo preamble, a section of declarations).
        return start, end
    newline = data.find(b"\n", end)
    below = data[newline + 1 :] if newline != -1 else b""
    if not (below.lstrip(b" \t").startswith((b"\n", b"\r\n", b")")) or not below):
        return start, end
    top = line_start
    while top > 0:
        previous = data.rfind(b"\n", 0, top - 1) + 1
        if not data[previous:top].lstrip(b" \t").startswith(b"//"):
            break
        top = previous
    if top == line_start:
        return start, end
    above = data[: top].rstrip(b" \t")
    if above.endswith((b"\n\n", b"\n\r\n", b"(\n", b"(\r\n")):
        return top, end
    return start, end


def _local_line_comment(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a deleted Go or Dart local over the comment after it on its line.

    Left, ``x := 3 // c`` becomes a line of its own, `` // c`` one space past
    the block's indentation, which gofmt and ``dart format`` both rewrite. The
    two share the comment syntax this reads. The comment goes only when
    the local starts its line: one written after other code may be about that
    code. A ``/* … */`` that runs on past the line is not cut. The blanks
    before it go instead, so it keeps the line's indentation. A whole-line
    comment above the local stays, since it may describe the code below.
    """
    line_start = data.rfind(b"\n", 0, start) + 1
    if data[line_start:start].strip():
        return start, end
    after = _skip_blanks_and_comments(data, end)
    if trailing := _LINE_COMMENT.match(data, after):
        after = trailing.end()
    line_end = data.find(b"\n", after)
    if not data[after : len(data) if line_end == -1 else line_end].strip() or data.startswith(b"/*", after):
        return start, after
    return start, end


def _go_blank_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a deleted run of whole Go lines so what is left is gofmt-clean.

    A customer's CI that runs ``gofmt -l`` fails on three things a deletion
    leaves, none of which stops the build: two blank lines in a row (one
    above the deleted lines and one below), a blank line just inside a
    group's ``(`` or ``)`` (the first or last spec of ``import ( … )`` went),
    and blank lines at the end of the file (the last declaration went). Each
    is closed by taking the blank lines with the deletion. A blank line
    inside a function's braces is left: gofmt keeps those.
    """
    if not (start == 0 or data[start - 1 : start] == b"\n") or data[end - 1 : end] != b"\n":
        return start, end
    below = end
    while match := _BLANK_LINE.match(data, below):
        below = match.end()
    above = start
    while above > 0 and (previous := data.rfind(b"\n", 0, above - 1) + 1) < above and not data[previous:above].strip():
        above = previous
    if below == len(data):
        # Nothing but blank lines after it: the file ends at the last line kept.
        return above, below
    if data[:above].rstrip().endswith(b"("):
        return above, below
    if data[below:].lstrip(b" \t").startswith(b")"):
        return above, below
    if above < start:
        # Blank above, so any blank below would make two.
        return start, below
    return start, end


def _python_deletable_lines(source: str, candidate: Candidate) -> tuple[int, int] | None:
    """The whole lines a Python statement can be deleted as, or ``None``.

    Two shapes cannot lose the statement, and both would otherwise ship
    source CPython rejects (Gate 1 would then refuse the whole flag, losing
    the fold along with the tidy):

    * a statement sharing its line with another (``n = 3; go()`` would
      leave ``; go()``). A trailing COMMENT is not another statement: it
      annotates the binding, and goes with it;
    * the only statement of its block. ``if c:`` with nothing under it is an
      ``IndentationError`` that tree-sitter does not report;
    * a statement the line above continues into with ``\\``;
    * a body's first statement when a bare string follows it, which would
      become the ``__doc__``. A parenthesised one (``("doc")``) is one too,
      so any parenthesised expression there stops it.

    A call kept as a statement (the discard) fills either just as well, so
    ``None`` here only stops the deletion.
    """
    data = source.encode("utf-8")
    line_start = max(data.rfind(b"\n", 0, candidate.start) + 1, _bom_length(data))
    line_end = data.find(b"\n", candidate.end)
    line_end = len(data) if line_end == -1 else line_end + 1
    tail = data[candidate.end:line_end].strip()
    if data[line_start:candidate.start].strip() or (tail and not tail.startswith(b"#")):
        return None
    if data[:line_start].endswith((b"\\\n", b"\\\r\n")):
        # The line above is continued into this one.
        return None
    # The statement itself, by type: a block holding only this statement
    # spans exactly the same bytes, and ``_node_at`` would answer with it.
    node = next(
        (
            n for n in _walk(_parse(source, "python"))
            if n.type == "expression_statement"
            and (n.start_byte, n.end_byte) == (candidate.start, candidate.end)
        ),
        None,
    )
    if node is None or node.parent is None:
        return None
    if node.parent.type == "block" and not any(
        sibling.id != node.id and sibling.type != "comment"
        for sibling in node.parent.named_children
    ):
        return None
    statements = [c for c in node.parent.named_children if c.type != "comment"]
    if statements[0].id == node.id and len(statements) > 1:
        following = statements[1]
        if following.type == "expression_statement" and following.named_child_count == 1 and (
            following.named_children[0].type
            in {"string", "concatenated_string", "parenthesized_expression"}
        ):
            # It would become the body's docstring.
            return None
    return line_start, line_end


def _ruby_deletable_lines(source: str, candidate: Candidate) -> tuple[int, int] | None:
    """The whole lines a Ruby assignment can be deleted as, or ``None``.

    Two shapes cannot lose the statement:

    * the LAST statement of its body, whose value is the method's, the
      block's or the branch's: deleting ``limit = 3`` at the end of a method
      changes what it returns. The kept call (the discard) returns the same
      value, so it is still offered;
    * one sharing its line with another (``n = 3; go``). A trailing ``#``
      comment goes with it.

    A line the one above continues into with ``\\`` needs no check: the
    assignment is then an argument, and was never a statement here. A range
    left open at the end of a line does: Ruby runs it on into the next line,
    comments skipped, though the grammar ends the statement at the line
    break. So ``legacy = 1..`` before ``settle`` is ``legacy = 1..settle``,
    and ``log 1..`` before ``legacy = 3`` is ``log(1..(legacy = 3))``, and
    deleting either assignment would hand the range a different end.
    """
    data = source.encode("utf-8")
    line_start = max(data.rfind(b"\n", 0, candidate.start) + 1, _bom_length(data))
    line_end = data.find(b"\n", candidate.end)
    line_end = len(data) if line_end == -1 else line_end + 1
    tail = data[candidate.end:line_end].strip()
    if data[line_start:candidate.start].strip() or (tail and not tail.startswith(b"#")):
        return None
    node = next(
        (
            n for n in _walk(_parse(source, "ruby"))
            if n.type == "assignment"
            and (n.start_byte, n.end_byte) == (candidate.start, candidate.end)
        ),
        None,
    )
    if node is None:
        return None
    value = node.child_by_field_name("right")
    if value is not None and value.text.rstrip().endswith(b".."):
        return None
    preceding = node.prev_named_sibling
    while preceding is not None and preceding.type == "comment":
        preceding = preceding.prev_named_sibling
    if preceding is not None and preceding.text.rstrip().endswith(b".."):
        return None
    following = node.next_named_sibling
    while following is not None and following.type == "comment":
        following = following.next_named_sibling
    if following is None or following.type in {"rescue", "else", "ensure"}:
        # A `rescue`, `else` or `ensure` clause is a sibling in the body, not
        # a statement after this one: the value is still the body's.
        return None
    return line_start, line_end


def _php_lone_block(source: str, candidate: Candidate) -> tuple[int, int] | None:
    """The bytes of a ``<?php ... ?>`` block whose only statement is the
    ``use`` ``candidate``, with the one newline straight after ``?>``; None
    for any other ``use``.

    A template's ``<?php use App\\Flags; ?>`` would otherwise be left as an
    empty ``<?php  ?>``. PHP never outputs the newline that follows ``?>``,
    and the block outputs nothing, so the page renders the same without it.
    """
    data = source.encode("utf-8")
    node = next(
        (
            n
            for n in _walk(_parse(source, "php"))
            if n.type == "namespace_use_declaration" and n.start_byte == candidate.start
        ),
        None,
    )
    if node is None:
        return None
    before, after = node.prev_sibling, node.next_sibling
    if before is not None and before.type == "text_interpolation" and before.child_count:
        before = before.children[-1]
    if before is None or before.type != "php_tag" or before.text.lower() != b"<?php":
        return None
    if after is None or after.type != "text_interpolation" or not after.child_count:
        return None
    close = after.children[0]
    if close.type != "php_end_tag":
        return None
    end = close.end_byte
    if data[end : end + 2] == b"\r\n":
        end += 2
    elif data[end : end + 1] == b"\n":
        end += 1
    return before.start_byte, end


def _php_deletable_lines(source: str, candidate: Candidate) -> tuple[int, int] | None:
    """The whole lines a PHP assignment or ``use`` can be deleted as, or
    ``None`` when it shares its line with something that is not a comment,
    or is the unbraced body of a ``declare``.

    Deleting the statement alone would be legal PHP, but a statement left
    behind on the line would keep the deleted one's indentation and the
    space after its ``;``, so an assignment is then left. A ``use`` is
    deleted alone, since nothing indents one. A trailing ``//`` or ``#`` comment goes with the
    binding, unless it holds a ``?>``, which ends PHP mode even inside a line
    comment and so takes markup with it.
    """
    data = source.encode("utf-8")
    line_start = max(data.rfind(b"\n", 0, candidate.start) + 1, _bom_length(data))
    line_end = data.find(b"\n", candidate.end)
    line_end = len(data) if line_end == -1 else line_end + 1
    tail = data[candidate.end:line_end].strip()
    if data[line_start:candidate.start].strip():
        return None
    node = _node_at(source, "php", candidate.start, candidate.end)
    if node is not None and node.parent is not None and node.parent.type == "declare_statement":
        # `declare(ticks=1) $v = 2;` holds its body in no field, so
        # `_fills_a_parent_slot` cannot see it; the next statement would
        # become the body.
        return None
    if tail and (
        not tail.startswith((b"//", b"#")) or tail.startswith(b"#[") or b"?>" in tail
    ):
        return None
    return line_start, line_end


def _swift_deletable_lines(source: str, candidate: Candidate) -> tuple[int, int] | None:
    """The whole lines a Swift local can be deleted as, or ``None``.

    Two shapes cannot lose the declaration, and each would ship source
    ``swiftc`` rejects although tree-sitter parses it:

    * one sharing its line with another statement. ``let n = 3; go()``
      would leave ``; go()``, and "';' statements are not allowed". A
      trailing ``//`` comment is not another statement: it annotates the
      binding, and goes with it. A ``/*`` one is declined, because the line
      can go on after it closes, or the comment can close on a later line;
    * the only statement of a ``case``, which "must have at least one
      executable statement".
    """
    data = source.encode("utf-8")
    line_start = max(data.rfind(b"\n", 0, candidate.start) + 1, _bom_length(data))
    line_end = data.find(b"\n", candidate.end)
    line_end = len(data) if line_end == -1 else line_end + 1
    tail = data[candidate.end:line_end].strip()
    if data[line_start:candidate.start].strip() or (
        tail and not tail.startswith(b"//")
    ):
        return None
    # By type: a block holding only this declaration spans the same bytes,
    # and ``_node_at`` would answer with it.
    node = next(
        (
            n for n in _walk(_parse(source, "swift"))
            if n.type == "property_declaration"
            and (n.start_byte, n.end_byte) == (candidate.start, candidate.end)
        ),
        None,
    )
    if node is None or node.parent is None:
        return None
    statements = node.parent
    if (
        statements.parent is not None
        and statements.parent.type == "switch_entry"
        and not any(
            sibling.id != node.id and "comment" not in sibling.type
            for sibling in statements.named_children
        )
    ):
        return None
    return line_start, line_end


def _kept_require(source: str, candidate: Candidate, language: str) -> str | None:
    """The ``require("./m");`` a CommonJS binding was discarded to, or ``None``.

    ``const { client } = require("./m")`` is a variable, so ``_apply`` never
    deletes it: a call is not inert, and the declaration becomes the discard
    ``require("./m");``. That line is the CommonJS spelling of a bare
    ``import "./m";`` — the binding is gone and only the module load is left —
    so the pull request names it alongside the bare imports rather than
    counting it as removed.

    Only a call whose callee IS the identifier ``require``. Any other discard
    (``compute();``, ``require("./m")();``) keeps a call the customer wrote for
    what it does, not a load, and stays reported as the binding it removed.
    """
    if language not in _TS_MODULE_LANGUAGES or candidate.initializer is None:
        return None
    start, end = candidate.initializer
    node = _node_at(source, language, start, end)
    if node is None or node.type != "call_expression":
        return None
    callee = node.child_by_field_name("function")
    if callee is None or callee.type != "identifier" or callee.text != b"require":
        return None
    # `_apply`'s discard for these languages: the initializer, then `;` (none
    # in a file written without them).
    return source.encode("utf-8")[start:end].decode("utf-8") + _terminator(
        source, candidate, language
    )


#: Statements whose closing `;` a semicolon-free style leaves off.
_TERMINATED_STATEMENTS = frozenset(
    {
        "expression_statement",
        "lexical_declaration",
        "variable_declaration",
        "return_statement",
        "throw_statement",
        "break_statement",
        "continue_statement",
        "import_statement",
    }
)


@lru_cache(maxsize=_SOURCE_CACHE)
def _terminated_statements(
    source: str, language: str
) -> tuple[list[tuple[int, int, bool]], list[int]]:
    """Every statement a semicolon-free style may leave unterminated, as
    ``(start, end, ends with ;)`` sorted by start, and the starts alone: the
    file's semicolon vote, taken in ONE walk however many candidates ask."""
    found = sorted(
        (
            node.start_byte,
            node.end_byte,
            bool(node.children and node.children[-1].type == ";"),
        )
        for node in _walk(_shared_parse(source, language))
        if node.type in _TERMINATED_STATEMENTS
    )
    return found, [entry[0] for entry in found]


def _terminator(source: str, candidate: Candidate, language: str) -> str:
    """The `;` that ends a statement written in place of ``candidate``.

    TypeScript and JavaScript only: a file whose other statements mostly end
    without one (Prettier ``semi: false``, StandardJS) gets none, since a
    `;` there is a lint error and a style break. The `;` stays when the next
    statement starts with a token a missing one would let the line continue
    (``(``, ``[``, a backtick, ``/``, ``+``, ``-``): the file's own style
    writes a leading `;` on that line, and this does not edit a line it did
    not replace."""
    if language not in _TS_MODULE_LANGUAGES:
        return ";"
    node = _node_at(source, language, candidate.start, candidate.end)
    if node is None:
        return ";"
    statements = _terminated_statements(source, language)
    ended = bare = 0
    for _start, _end, was_ended in statements[0]:
        ended += was_ended
        bare += not was_ended
    # Take back the statements this call must not vote on: the candidate's own
    # span, and the node itself. A statement starting inside the span is found
    # by bisecting the start-sorted list, so the cost is the span, not the file.
    starts = statements[1]
    skip: list[tuple[int, int, bool]] = []
    for index in range(bisect.bisect_left(starts, candidate.start), len(starts)):
        entry = statements[0][index]
        if entry[0] >= candidate.end:
            break
        if entry[1] <= candidate.end:
            skip.append(entry)
    for entry in statements[0][bisect.bisect_left(starts, node.start_byte):]:
        if entry[0] != node.start_byte:
            break
        if entry[1] == node.end_byte and entry not in skip:
            skip.append(entry)
    for _start, _end, was_ended in skip:
        ended -= was_ended
        bare -= not was_ended
    if bare <= ended:
        return ";"
    following = node.next_named_sibling
    while following is not None and following.type == "comment":
        following = following.next_named_sibling
    if following is not None and _ASI_CONTINUES.match(
        source.encode("utf-8")[following.start_byte : following.end_byte].decode("utf-8")
    ):
        return ";"
    return ""


#: Every node type a name can be spelled as when it binds or reads ``require``.
_REQUIRE_NAMES = frozenset(
    {
        "identifier",
        "type_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
    }
)


def _required_again(source: str, candidate: Candidate, language: str, specifier: str) -> bool:
    """Whether a top-level declaration other than ``candidate`` makes the same
    ``require``, unconditionally, so this one loads nothing of its own."""
    kept = _node_at(source, language, *candidate.initializer)
    root = kept
    while root.parent is not None:
        root = root.parent
    for statement in root.named_children:
        if statement.type not in ("lexical_declaration", "variable_declaration"):
            continue
        for declarator in statement.named_children:
            value = declarator.child_by_field_name("value") if declarator.type == "variable_declarator" else None
            if (
                _is_require(value)
                and value.id != kept.id
                and value.child_by_field_name("arguments").named_children[0].text.decode("utf-8", "replace")[1:-1]
                == specifier
            ):
                return True
    return False


def _inert_require(source: str, candidate: Candidate, language: str) -> str | None:
    """The module a CommonJS declaration loads, when deleting it can lose nothing
    but that load; ``None`` otherwise.

    ``const { client } = require("./m")`` is discarded to ``require("./m");``
    because the call is not inert (``_kept_require``). Deleting the whole
    declaration instead skips three things, and this answers only when each is
    provably nothing beyond the load, which the caller then asks
    :mod:`flag_cleanup.inert_load` about:

    * **The call.** ``_is_require``'s shape, and ``require`` must mean the
      module loader: every spelling of the name in the file is the callee of a
      call. A file that binds its own ``require`` (a function, a parameter,
      ``createRequire``'s result) or passes it around is declined whole,
      rather than asking which binding a call reaches.
    * **The destructuring.** Reading one property of the exports object, which
      is the same read an import binding makes. A pattern binding one name
      that is not a token never becomes a candidate (``_sole_bound_name``), so
      no default or computed key reaches here. An ARRAY pattern does: it runs
      the exports object's iterator, so it is declined.
    * **The binding**, which the differential already proved unread.
    """
    if language not in _TS_MODULE_LANGUAGES or candidate.kind != "variable":
        return None
    if candidate.initializer is None:
        return None
    call = _node_at(source, language, *candidate.initializer)
    if not _is_require(call):
        return None
    declarator = call.parent
    target = (
        declarator.child_by_field_name("name")
        if declarator is not None and declarator.type == "variable_declarator"
        else None
    )
    if target is None or target.type not in {"identifier", "object_pattern"}:
        return None
    for node in _walk(_parse(source, language)):
        if node.type in _REQUIRE_NAMES and node.text == b"require":
            parent = node.parent
            if (
                parent is None
                or parent.type != "call_expression"
                or parent.child_by_field_name("function") != node
            ):
                return None
    argument = next(c for c in call.child_by_field_name("arguments").named_children if c.type == "string")
    return argument.text.decode("utf-8", "replace")[1:-1]


def _fills_a_parent_slot(
    source: str, candidate: Candidate, language: str
) -> bool:
    """Whether the candidate's node is its parent's ONLY child under some
    named field — a slot the grammar requires something in, rather than one
    entry in a list.

    A free-standing statement is an unnamed child of a block: deleting it
    leaves a shorter block, which is exactly what this pass wants. A
    declaration in a header is bound to a field — Go's `if`/`for`
    ``initializer``, Java's for ``init``, TS's for ``initializer`` — and
    deleting it leaves the hole the field described: `for ( hasNext(); ) {`,
    `if ; cond {`. Both parse as errors, so Gate 1 refuses the whole flag and
    the customer loses the fold along with the cleanup.

    Having a field name is NOT enough on its own, and assuming it was cost a
    real capability: tree-sitter's TS grammar binds every statement in an
    unbraced `case:`/`default:` body to a REPEATED ``body`` field, so an
    ordinary declaration there claimed to fill a slot and stopped being
    cleaned, while the identical declaration one brace deeper was cleaned
    normally. A repeated field is a list wearing a name — deleting one entry
    leaves the others and no hole — so what actually distinguishes a slot is
    that the parent has exactly ONE child under that name.

    Asked of the grammar rather than of a list of header node types, which
    is what makes it answer for shapes nobody enumerated: C#'s for-initializer
    is a `variable_declaration` and never reaches this pass at all, and a
    grammar that starts naming a field this pass has never seen is handled on
    the first run rather than after someone remembers to add it.
    """
    node = _node_at(source, language, candidate.start, candidate.end)
    if node is None or node.parent is None:
        return False
    parent = node.parent
    field = None
    for index in range(parent.child_count):
        if parent.child(index).id == node.id:
            field = parent.field_name_for_child(index)
            break
    if field is None:
        return False
    siblings = sum(
        1
        for index in range(parent.child_count)
        if parent.field_name_for_child(index) == field
    )
    return siblings == 1


#: Statements that end where their closing `}` does: a `(` on the next line
#: starts a new statement after them rather than calling them.
_CLOSED_DECLARATIONS = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration",
    "abstract_class_declaration", "interface_declaration", "enum_declaration",
    "statement_block",
})


#: What a statement may start with and still be read as the continuation of the
#: statement before it when that one has no `;` (automatic semicolon insertion
#: does not fire): the class Gate 1's ASI probe and the engine's ASI guards use.
_ASI_CONTINUES = re.compile(r"[\[(`/+<-]")


def _last_real_token(node: Node) -> Node | None:
    """The last leaf of ``node`` that is not inside a comment."""
    last = None
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "comment":
            continue
        if current.child_count == 0:
            if last is None or current.end_byte > last.end_byte:
                last = current
            continue
        stack.extend(current.children)
    return last


def _parenthesis_starts_a_statement(
    source: str, candidate: Candidate, language: str
) -> bool:
    """Whether a statement starting with ``(`` in place of ``candidate`` starts a
    statement of its own: nothing before it in its block, or a statement before
    it whose last token that is not a comment is ``;``, or a declaration closed
    by its ``}``. Anything else may be continued by the ``(`` (`run()` then `(f)`
    is `run()(f)`); a ``;`` inside a comment (`f() // done;`) is no ``;``."""
    declaration = _node_at(source, language, candidate.start, candidate.end)
    if declaration is None:
        return False
    previous = declaration.prev_named_sibling
    while previous is not None and previous.type == "comment":
        previous = previous.prev_named_sibling
    if previous is None:
        return True
    last = _last_real_token(previous)
    if last is not None and last.type == ";":
        return True
    if previous.type == "export_statement":
        inner = previous.child_by_field_name("declaration")
        return inner is not None and inner.type in _CLOSED_DECLARATIONS
    return previous.type in _CLOSED_DECLARATIONS


def _is_statement_expression(
    source: str, candidate: Candidate, language: str
) -> bool:
    start, end = candidate.initializer
    for node in _walk(_parse(source, language)):
        if node.start_byte == start and node.end_byte == end:
            return node.type in _STATEMENT_EXPRESSIONS
    return False


def _dart_initializer_is_a_statement(source: str, candidate: Candidate) -> bool:
    """Whether this Dart initializer still parses as the statement it would
    become; see ``_DART_STATEMENT_STARTS``. An ``await`` arrives wrapped in a
    one-child ``unary_expression`` and is admitted through it."""
    nodes = _initializer_nodes(source, candidate, "dart")
    if not nodes:
        return False
    first = nodes[0]
    if first.type == "unary_expression" and first.child_count == 1:
        first = first.children[0]
        return first.type == "await_expression"
    return first.type in _DART_STATEMENT_STARTS


#: The first token a Kotlin discard may START with. A name, ``this`` or
#: ``super`` can never be read as the tail of the statement above, which a
#: line starting with ``(`` or ``{`` can.
_KOTLIN_STATEMENT_STARTS = frozenset({"identifier", "this", "super"})

#: The parents of a block whose last statement is NOT a value: a function's
#: or a constructor's body, a loop's body and a `finally`. An `if`, `when`,
#: `try` or `catch` block, and a lambda, have a value.
_KOTLIN_STATEMENT_BLOCKS = frozenset({
    "function_body", "secondary_constructor", "anonymous_initializer",
    "for_statement", "while_statement", "do_while_statement", "finally_block",
})


def _kotlin_ends_a_value_block(source: str, candidate: Candidate) -> bool:
    """Whether this Kotlin declaration is the last statement of a block whose
    last statement is the block's VALUE.

    A declaration there makes the value ``Unit``. Deleting it hands the value
    to the statement before it, and discarding it hands the value to the
    call; either can change the type of the ``if``/``when``/``try`` around it
    (``val r: Unit = if (c) { track(); val n = 3 } else { Unit }`` stops
    compiling) or silently what it returns. So such a declaration is neither
    deleted nor discarded.
    """
    node = _node_at(source, "kt", candidate.start, candidate.end)
    if node is None or node.parent is None:
        return True
    following = node.next_named_sibling
    while following is not None and "comment" in following.type:
        following = following.next_named_sibling
    block = node.parent
    return following is None and (
        block.parent is None or block.parent.type not in _KOTLIN_STATEMENT_BLOCKS
    )


def _kotlin_initializer_is_a_statement(source: str, candidate: Candidate) -> bool:
    """Whether this Kotlin initializer can stand as the statement it would
    become.

    Only a CALL. Kotlin admits any expression as a statement, but anything
    else that can run code (``items[0]``'s ``operator get``, ``x!!``, a
    template's ``toString``, a cast, an elvis) would stand as an expression
    whose value nobody reads. ``kotlinc`` warns on some of those (a template
    is "expression is unused"), and a reviewer reads a bare ``items[0]`` as a
    mistake. Leaving the declaration standing is the smaller cost.

    A declaration that ends a block with a value never reaches this; see
    ``_kotlin_ends_a_value_block``.
    """
    start, end = candidate.initializer
    value = _node_at(source, "kt", start, end)
    if value is None or value.type != "call_expression":
        return False
    first = value
    while first.child_count:
        first = first.children[0]
    return first.type in _KOTLIN_STATEMENT_STARTS


def _sits_in_comma_separated_list(
    source: str, candidate: Candidate, language: str
) -> bool:
    """Whether the candidate's own node is one element of a comma-separated
    list, so that deleting it would leave a dangling separator behind.

    Asked of the PARENT NODE — does it hold a comma of its own? — and never
    of a list of parent type names. The three TS shapes that need this
    (a specifier inside ``{ a, b }``, a default or namespace binding sharing
    an ``import_clause`` with a sibling, and the emptied group that replaces
    that sibling) have three different parent types and one property in
    common, and a name list had already been written with only the first of
    them on it. Go's ``import_spec_list`` separates with newlines rather
    than commas and simply answers no.

    It is safe to over-answer here: ``_expand_over_separator`` consumes a
    comma only when one is actually adjacent to the span, so a parent that
    holds a comma somewhere else leaves the span exactly as it was.
    """
    for node in _walk(_parse(source, language)):
        if node.start_byte == candidate.start and node.end_byte == candidate.end:
            parent = node.parent
            return parent is not None and any(
                child.type == "," for child in parent.children
            )
    return False


def _expand_to_whole_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a byte range to swallow its line when nothing else shares it.

    Deleting only the node's own span leaves the indentation that preceded it
    and the newline that followed — a blank line where the binding was. Widening
    is conditional: a binding sharing its line with live code takes only its own
    span, so the neighbour survives. Mirrors
    :func:`flag_cleanup.syntax._expand_to_whole_lines`, deliberately, since the
    two solve the same problem for different node kinds.
    """
    line_start = max(data.rfind(b"\n", 0, start) + 1, _bom_length(data))
    line_end = data.find(b"\n", end)
    line_end = len(data) if line_end == -1 else line_end + 1
    before_blank = data[line_start:start].strip() == b""
    after_blank = data[end : line_end - 1 if line_end > end else line_end].strip() == b""
    if before_blank and after_blank:
        return line_start, line_end
    return start, end


def _bom_length(data: bytes) -> int:
    """How many bytes a UTF-8 byte-order mark takes at the start of ``data``.

    The first line starts after it. Visual Studio writes one by default, and
    a mark is not text on that line: counting it as such leaves a first-line
    deletion with its newline behind, and deleting it would change an
    encoding marker the customer chose.
    """
    return len(codecs.BOM_UTF8) if data.startswith(codecs.BOM_UTF8) else 0


def _expand_over_separator(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Swallow the comma that would otherwise be left dangling.

    A ``/* … */`` comment between the name and its comma is stepped over, and
    goes with the name: ``import { client /* c */, Client }`` used to stop at
    the comment and leave ``{  /* c */, Client }``, which does not parse.
    Gate 1 refused that, so nothing broken shipped, but the whole flag was lost
    over a comment. A comment on the far side of the comma stays, since it may
    describe the neighbour.
    """
    after = _skip_blanks_and_comments(data, end)
    if data[after : after + 1] == b",":
        after += 1
        while after < len(data) and data[after : after + 1] in (b" ", b"\t"):
            after += 1
        return start, after
    before = _skip_blanks_and_comments_back(data, start)
    if data[before - 1 : before] == b",":
        return before - 1, end
    return start, end


def _expand_over_dart_separator(source: str, start: int, end: int) -> tuple[int, int] | None:
    """:func:`_expand_over_separator` for a name of a Dart ``show`` list,
    which `dart format` writes one name to a line once it is long and whose
    last name takes no comma: the comma before it may be on a line above.
    ``None``, which keeps the name, when a ``//`` comment is between the name
    and the comma: it cannot go with either."""
    node = _node_at(source, "dart", start, end)
    data = source.encode("utf-8")
    if node is None or data[end:].lstrip().startswith(b"//"):
        return None
    after, before = node.next_sibling, node.prev_sibling
    while after is not None and after.text.startswith(b"/*"):
        after = after.next_sibling
    if after is not None and after.type == ",":
        return _expand_over_separator(data, start, after.start_byte)
    while before is not None and before.text.startswith(b"/*"):
        before = before.prev_sibling
    if before is None or before.type != "," or (after is not None and after.text.startswith(b"//")):
        return None
    return before.start_byte, end


def _skip_blanks_and_comments(data: bytes, position: int) -> int:
    """``position`` moved past spaces, tabs and ``/* … */`` comments on its line."""
    while True:
        while position < len(data) and data[position : position + 1] in (b" ", b"\t"):
            position += 1
        if not data.startswith(b"/*", position):
            return position
        close = data.find(b"*/", position + 2)
        if close == -1 or b"\n" in data[position:close]:
            return position
        position = close + 2


def _skip_blanks_and_comments_back(data: bytes, position: int) -> int:
    """:func:`_skip_blanks_and_comments`, walking left from ``position``."""
    while True:
        while position > 0 and data[position - 1 : position] in (b" ", b"\t"):
            position -= 1
        if not data[:position].endswith(b"*/"):
            return position
        opening = data.rfind(b"/*", 0, position - 2)
        if opening == -1 or b"\n" in data[opening:position]:
            return position
        position = opening


def _own_binder_spans(source: str, name: str, language: str) -> list[tuple[int, int]]:
    """Byte spans, in ``source``, of every NAME TOKEN a local variable
    declaration of ``name`` binds.

    The token, never the declaration. A declaration's own name is the one
    position inside it that is not a read — everything else it contains,
    initializer included, is a reference like any other. Hiding the whole
    declaration span instead hides a nested re-bind's initializer along with
    it, and ``x := x + 1`` reads the OUTER ``x`` there: blanking that span
    made the outer binding look unreferenced and deleted it out from under a
    live read (`undefined: x`, or a TDZ `ReferenceError` in TS).

    Only the variable form is collected here. An import needs no such
    treatment: ``references()`` already excludes a name from inside its own
    import declaration structurally, via ``_inside_import``. A variable's
    declaration has no equivalent exclusion, which is the gap this function
    exists to close — see ``_references_excluding_own_declaration``.

    Re-derived from ``source`` on every call rather than taken from some
    already-computed candidate: a candidate's byte offsets belong to
    whichever source it was parsed from, and the whole point of this
    function is to answer the same question about a DIFFERENT source (most
    often ``before``, while iterating candidates parsed from ``current``).
    """
    return [
        candidate.binder
        for candidate in _variable_candidates(source, language)
        if candidate.name == name and candidate.binder is not None
    ]


def _references_excluding_own_declaration(source: str, name: str, language: str) -> int:
    """``references(source, name, language)``, blind to the NAME TOKEN
    ``name``'s own variable declaration(s) in ``source`` bind.

    This is the correction the module docstring describes: gating on
    ``references(before, name) == 0`` alone can never reject a variable,
    because a variable's declaration always counts as one reference to
    itself. Blanking the bound TOKEN of every declaration of ``name`` in
    THIS source before counting makes "referenced before/after the fold"
    mean the same thing for a variable that it already means for an import —
    a binding the customer had already left unused must never look
    referenced merely because it was declared, on either side of the
    comparison. The token and not the declaration, for the reason
    ``_own_binder_spans`` gives: a nested re-bind's initializer is a real
    read of the binding it shadows, and hiding it deletes live code.
    """
    return references(_without_own_declaration(source, name, language), name, language)


def _without_own_declaration(source: str, name: str, language: str) -> str:
    """``source`` with the bound TOKEN of every declaration of ``name``
    blanked (see :func:`_references_excluding_own_declaration`)."""
    spans = _own_binder_spans(source, name, language)
    if not spans:
        # Nothing to blank, and the text is the one already indexed: an
        # import is asked this once per name its library declares.
        return source
    data = source.encode("utf-8")
    for start, end in spans:
        data = data[:start] + b" " * (end - start) + data[end:]
    return data.decode("utf-8", "replace")


#: The node types, per language, whose subtree bounds ONE local-variable
#: scope. This is a different, FINER set than ``_FUNCTION_BODIES``:
#: ``_FUNCTION_BODIES`` only asks whether a declaration is local at all, and
#: is satisfied by any nested ``block`` — it cannot tell two sibling
#: functions apart, which is exactly the defect this set exists to fix (a
#: file-wide same-name blanking conflated two unrelated functions' `x`).
#: Every entry here is the node kind that OWNS a function/method/lambda body,
#: named or not — an anonymous member (a Go ``func_literal``, a Java
#: ``lambda_expression``, a bare TS ``arrow_function``) is exactly what makes
#: a scope AMBIGUOUS, via ``_scope_name`` below.
_SCOPE_ROOTS = {
    "go": frozenset({"function_declaration", "method_declaration", "func_literal"}),
    "java": frozenset({
        "method_declaration", "constructor_declaration", "lambda_expression",
    }),
    "csharp": frozenset({
        "method_declaration", "constructor_declaration", "local_function_statement",
        "lambda_expression", "anonymous_method_expression",
    }),
    "ts": frozenset({
        "function_declaration", "method_definition", "function_expression",
        "arrow_function", "generator_function_declaration",
    }),
}
_SCOPE_ROOTS["tsx"] = _SCOPE_ROOTS["ts"]
_SCOPE_ROOTS["js"] = _SCOPE_ROOTS["ts"]
#: Dart's body is the SIBLING of its signature (``method_signature`` then
#: ``function_body`` under a class body), so the scope root is the body and
#: its name is read off the signature beside it — see ``_dart_scope_key``.
#: ``function_expression`` is the anonymous closure, whose own body is a
#: ``function_expression_body`` and so never reaches the first entry.
_SCOPE_ROOTS["dart"] = frozenset({"function_body", "function_expression"})
#: Kotlin's named roots are the function and the secondary constructor. The
#: rest are here so that a local inside one stops at it rather than at the
#: function around it, and is then declined by ``_kotlin_scope_key``: a lambda,
#: an anonymous function and an object expression have no name, a class can
#: hold several ``init`` blocks, and every getter is spelled ``get()``.
_SCOPE_ROOTS["kt"] = frozenset({
    "function_declaration", "secondary_constructor", "anonymous_initializer",
    "getter", "setter", "lambda_literal", "anonymous_function",
})

#: Python's one named local scope is a ``def``. A class stops the walk so a
#: method is qualified by it, and a lambda so it is declined: it has no name,
#: and cannot hold an assignment anyway.
_SCOPE_ROOTS["python"] = _PYTHON_SCOPES

#: Swift's named scopes are a ``func``, an ``init`` and a ``deinit``. The
#: rest stop the walk so that a local inside one is declined by
#: ``_swift_scope_key`` rather than paired by the function around it: a
#: closure has no name, a getter and a setter are each spelled ``get``/``set``
#: in every property, and a subscript's accessors are the same.
_SWIFT_ANONYMOUS_SCOPES = frozenset({
    "lambda_literal", "computed_property", "computed_getter", "computed_setter",
    "computed_modify", "willset_clause", "didset_clause", "subscript_declaration",
})
_SWIFT_NAMED_SCOPES = frozenset({
    "function_declaration", "init_declaration", "deinit_declaration",
})
_SCOPE_ROOTS["swift"] = _SWIFT_NAMED_SCOPES | _SWIFT_ANONYMOUS_SCOPES

#: Ruby's named scopes are a ``def`` and a ``def self.``. The rest stop the
#: walk and are declined by ``_ruby_scope_key``: a block and a lambda have no
#: name, and a class body's locals are not a method's.
_SCOPE_ROOTS["ruby"] = _RUBY_SCOPES

#: PHP's named scopes are a function and a method; a closure and an arrow
#: function stop the walk and are declined by ``_php_scope_key``.
_SCOPE_ROOTS["php"] = _PHP_SCOPES

#: The PHP declarations whose header qualifies a method inside them.
_PHP_TYPE_DECLARATIONS = frozenset({
    "class_declaration", "trait_declaration", "interface_declaration",
    "enum_declaration",
})

#: The Swift declarations whose header qualifies a scope inside them.
#: ``class_declaration`` is also every ``struct``, ``enum``, ``actor`` and
#: ``extension``.
_SWIFT_TYPE_DECLARATIONS = frozenset({"class_declaration", "protocol_declaration"})

#: The Kotlin scopes ``_kotlin_scope_key`` cannot name.
_KOTLIN_ANONYMOUS_SCOPES = frozenset({
    "anonymous_initializer", "getter", "setter", "lambda_literal",
    "anonymous_function", "object_literal",
})

#: The Kotlin declarations whose header qualifies a scope inside them.
_KOTLIN_TYPE_DECLARATIONS = frozenset({
    "class_declaration", "object_declaration", "companion_object",
})

#: The Dart declarations a function body can sit inside whose NAME qualifies
#: it. Every Flutter widget has a `build`, so a scope named by its method
#: alone is ambiguous in almost every Flutter file, and an ambiguous scope is
#: one this pass declines to act in.
_DART_TYPE_DECLARATIONS = frozenset({
    "class_definition", "mixin_declaration", "extension_declaration",
    "enum_declaration", "extension_type_declaration",
})


def _enclosing_scope(node: Node, language: str) -> Node | None:
    """The nearest ancestor whose type bounds a local-variable scope.

    ``None`` when ``node`` is not inside one of ``_SCOPE_ROOTS`` at all — a
    conditional at module scope in TS/JS, outside any function, is the
    measured case; there is no function to match against ``before``, so the
    candidate is left alone rather than matched against nothing.
    """
    roots = _SCOPE_ROOTS[language]
    current = node.parent
    while current is not None:
        if current.type in roots:
            return current
        current = current.parent
    return None


def _scope_name(scope: Node) -> str | None:
    """The scope's own identifier, or ``None`` if it has none.

    Measured (not assumed) across go/java/csharp/ts/tsx/js: every NAMED
    function/method/constructor node type in ``_SCOPE_ROOTS`` spells its own
    name with a ``name`` field, and every ANONYMOUS one — a Go
    ``func_literal``, a Java ``lambda_expression``, a C#
    ``anonymous_method_expression``, a bare TS ``arrow_function`` or an
    unnamed ``function_expression`` — has no such field at all. So this one
    field lookup IS the anonymity test; no separate per-language "which node
    types are anonymous" table is needed.
    """
    name_node = scope.child_by_field_name("name")
    return name_node.text.decode("utf-8", "replace") if name_node is not None else None


def _scope_key(scope: Node, language: str) -> str | None:
    """What identifies ``scope`` across the fold; ``None`` when nothing does."""
    if language == "dart":
        return _dart_scope_key(scope)
    if language == "kt":
        return _kotlin_scope_key(scope)
    if language == "python":
        return _python_scope_key(scope)
    if language == "swift":
        return _swift_scope_key(scope)
    if language == "php":
        return _php_scope_key(scope)
    if language == "ruby":
        return _ruby_scope_key(scope)
    return _scope_name(scope)


def _normalised(node: Node) -> str:
    return " ".join(node.text.decode("utf-8", "replace").split())


def _dart_signature(body: Node) -> Node | None:
    """The signature a Dart ``function_body`` belongs to.

    A method's or top-level function's signature is the body's previous
    sibling (comments between the two skipped); a named local function puts
    both under a ``lambda_expression``, the signature in its ``parameters``
    field. Anything else (an anonymous closure's body is never a
    ``function_body``) has no signature to name it by.
    """
    parent = body.parent
    if parent is not None and parent.type == "lambda_expression":
        return parent.child_by_field_name("parameters")
    previous = body.prev_named_sibling
    while previous is not None and "comment" in previous.type:
        previous = previous.prev_named_sibling
    if previous is None or not previous.type.endswith("signature"):
        return None
    return previous


def _dart_scope_key(scope: Node) -> str | None:
    """The scope's signature, qualified by every named scope and type it sits
    in, or ``None`` when any of them is anonymous.

    The signature TEXT rather than its name field: Dart spells a name four
    ways across signature kinds (a ``name`` field, several ``name`` fields
    for ``A.named``, none at all for a factory), and a getter and a setter
    share one name while their signatures differ. A fold never touches a
    signature, so the text is stable across it; and if it ever were not, the
    pairing fails, which is a missed tidy. A type contributes its header
    (everything before its body), which names it whether or not it has a
    ``name`` field — an unnamed ``extension on String`` included.
    """
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type == "function_expression":
            return None
        if node.type == "function_body":
            signature = _dart_signature(node)
            if signature is None:
                return None
            parts.append(_normalised(signature))
        elif node.type in _DART_TYPE_DECLARATIONS:
            body = next(
                (c for c in node.children if c.type.endswith("_body")), None
            )
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _kotlin_scope_key(scope: Node) -> str | None:
    """The scope's header, qualified by every function and type it sits in,
    or ``None`` when any of them is anonymous.

    The header is the declaration's text up to its body, whitespace
    normalised: the name alone is not enough, because overloads share one
    and an ``override`` has the same name in every subclass. A fold never
    touches a header unless a flag is read in a default argument, and then
    the pairing fails, which is a missed tidy.
    """
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type in _KOTLIN_ANONYMOUS_SCOPES:
            return None
        if node.type in {"function_declaration", "secondary_constructor"} | (
            _KOTLIN_TYPE_DECLARATIONS
        ):
            body = next(
                (
                    c for c in node.children
                    if c.type in {"function_body", "block", "class_body", "enum_class_body"}
                ),
                None,
            )
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _python_scope_key(scope: Node) -> str | None:
    """The ``def`` line, qualified by every ``def`` and ``class`` it sits in,
    or ``None`` inside a lambda.

    The header rather than the name, for the reason Kotlin's is: every class
    in a file can have a ``run``, and a ``@property`` and its setter share
    one name while their headers differ. Two identical headers in one class
    (an ``@overload`` stub beside its implementation) pair with nothing, which
    is a missed tidy.
    """
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type == "lambda":
            return None
        if node.type in {"function_definition", "class_definition"}:
            body = node.child_by_field_name("body")
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _swift_scope_key(scope: Node) -> str | None:
    """The scope's header, qualified by every function and type it sits in,
    or ``None`` when any of them is anonymous.

    The header rather than the name, for the reason Kotlin's is: overloads
    share a name (``func run(_ id: Int)`` beside ``func run(_ name:
    String)``), and every type in a file can have its own ``init``.
    """
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type in _SWIFT_ANONYMOUS_SCOPES:
            return None
        if node.type in _SWIFT_NAMED_SCOPES | _SWIFT_TYPE_DECLARATIONS:
            body = node.child_by_field_name("body")
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _ruby_scope_key(scope: Node) -> str | None:
    """The ``def`` line, qualified by every class and module it sits in, or
    ``None`` when the scope is not a method: a block's, a lambda's and a
    class body's locals have no name to pair. The header rather than the
    name: every class in a file can have a ``call``."""
    if scope.type not in {"method", "singleton_method"}:
        return None
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type in {"method", "singleton_method", "class", "module", "singleton_class"}:
            body = node.child_by_field_name("body")
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _php_scope_key(scope: Node) -> str | None:
    """The function's header, qualified by every type and function it sits
    in, or ``None`` inside a closure or an arrow function. The header rather
    than the name: every class in a file can have a ``run``."""
    parts: list[str] = []
    node: Node | None = scope
    while node is not None:
        if node.type in {"anonymous_function", "arrow_function"}:
            return None
        if node.type in {"function_definition", "method_declaration"} | (
            _PHP_TYPE_DECLARATIONS
        ):
            body = node.child_by_field_name("body")
            end = body.start_byte if body is not None else node.end_byte
            header = node.text[: end - node.start_byte].decode("utf-8", "replace")
            parts.append(" ".join(header.split()))
        node = node.parent
    return " / ".join(reversed(parts))


def _node_at(source: str, language: str, start: int, end: int) -> Node | None:
    return _nodes_by_span(source, language).get((start, end))


@lru_cache(maxsize=_SOURCE_CACHE * 4)
def _scopes_named(
    source: str, language: str, scope_type: str
) -> dict[str | None, list[Node]]:
    """Every ``scope_type`` node of ``source``, grouped by its scope key."""
    named: dict[str | None, list[Node]] = {}
    for node in _walk(_shared_parse(source, language)):
        if node.type == scope_type:
            named.setdefault(_scope_key(node, language), []).append(node)
    return named


def _matching_scope(
    before: str, current: str, candidate: Candidate, language: str
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """The candidate's enclosing scope in ``current``, paired with the ONE
    scope in ``before`` that is provably the same function — as byte spans,
    since a ``Node`` is only valid against the parse it came from and the two
    scopes come from two different parses. ``None`` when that pairing cannot
    be decided safely.

    Two same-named locals in different functions must never be conflated —
    that is the entire reason to scope this at all. A scope is usable only
    when it has a NAME (an anonymous function can never be matched between
    two sources) and when exactly one scope of the SAME NODE TYPE and NAME
    exists in ``before``: more than one (two overloads, a duplicate name in a
    sibling function) is exactly as unsafe to guess between as zero, so both
    refuse rather than pick one.
    """
    candidate_node = _node_at(current, language, candidate.start, candidate.end)
    if candidate_node is None:
        return None
    if candidate_node.type == _PATTERN_NAME:
        # One name of a `require` pattern: its scope is its declaration's.
        while candidate_node is not None and candidate_node.type != _VARIABLE_DECLARATIONS[language][0]:
            candidate_node = candidate_node.parent
        if candidate_node is None:
            return None
    current_scope = _enclosing_scope(candidate_node, language)
    if current_scope is None:
        return _module_scopes(before, current, candidate_node, language)
    name = _scope_key(current_scope, language)
    if name is None:
        if language in _TS_MODULE_LANGUAGES:
            return _declared_once_scopes(before, current, candidate, current_scope, language)
        return None
    matches = _scopes_named(before, language, current_scope.type).get(name, [])
    if len(matches) != 1:
        return None
    # A Go header variable is visible only in its own statement, so that is
    # all the count after the fold needs to read. Counting the whole function
    # let a second loop's own `v` keep the first loop's stranded `v` standing.
    # Every read of it is inside, so a narrower span hides none of them.
    header_scope = _go_header_scope(candidate_node) if language == "go" else None
    if header_scope is not None:
        current_scope = header_scope
    return (matches[0].start_byte, matches[0].end_byte), (
        current_scope.start_byte,
        current_scope.end_byte,
    )


def _declared_once_scopes(
    before: str, current: str, candidate: Candidate, current_scope: Node, language: str
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """The scope pairing for a local of an ANONYMOUS TS/JS function: a
    ``describe`` or ``it`` callback, a hook's body, an IIFE.

    An anonymous function has no name to pair by, but the local does. When
    the file declares that name exactly once before the fold and exactly once
    after, the two declarations are the same one (a fold only removes code),
    and the functions around them are the same function. No other scope can
    hold a binding of the name, so none can be conflated with it, which is
    what pairing by name protects. Only a local with an inert initializer is
    paired: a call-valued one is left as it always was in a callback. The count is of declarations
    :func:`_variable_candidates` offers, so a same-named parameter or import
    elsewhere is not counted; its leaves are, in whichever span holds them, as
    references. That reads as a use and keeps the binding: a missed tidy, never
    a deletion. The one thing it can misjudge is a customer's own unused
    binding that shares its name with a parameter the fold's removal did not
    touch, which is deleted like any other dead local of the same shape.
    """

    def declarations(source: str) -> list[Candidate]:
        return [
            c
            for c in _variable_candidates(source, language)
            if c.name == candidate.name and c.binder is not None
        ]

    if not is_inert(candidate, current, language):
        # Only a local that can be deleted whole is paired this way. One whose
        # initializer may do work (`const m = make()`) would be rewritten to a
        # bare call, and what that does to a test body is not this pairing's to
        # decide: it stays, as it always did in a callback.
        return None
    kept = declarations(current)
    old = declarations(before)
    if len(kept) != 1 or len(old) != 1 or kept[0].start != candidate.start:
        return None
    old_node = _node_at(before, language, old[0].start, old[0].end)
    if old_node is None:
        return None
    old_scope = _enclosing_scope(old_node, language)
    if old_scope is None or old_scope.type != current_scope.type:
        return None
    return (old_scope.start_byte, old_scope.end_byte), (
        current_scope.start_byte,
        current_scope.end_byte,
    )


def _module_scopes(
    before: str, current: str, candidate_node: Node, language: str
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """The whole-file spans, when the candidate's scope IS the file.

    ``_matching_scope`` pairs two scopes by NAME, and a module has none — the
    reason the module-level bindings in #2825 were unreachable even once
    ``_variable_candidates`` was willing to produce them. But a name is only
    needed to tell two candidate scopes apart, and there are never two: each
    parse has exactly one program, so the pairing that is ambiguous for two
    same-named functions is forced here. The span is the file.

    Counting file-wide cannot delete a live binding, which is the property
    that matters, and it holds for the same reason the function-scoped count
    does. ``_references_in_scope`` hides only BINDER TOKENS, so widening the
    span can only hide more binders and count more leaves; reaching zero
    still means no leaf anywhere in the file spells the name outside a
    binding position. A nested function's own same-named local therefore
    makes the module binding read as REFERENCED — a missed tidy, never a
    wrong deletion, which is the direction this pass errs in everywhere else.

    Both sides are re-tested for module-ness rather than assumed from one.
    They cannot in practice disagree — a fold only removes code, so it cannot
    turn a module into a script — but the invariant that makes a module-level
    ``before`` count honest is that ``_variable_candidates(before, …)``
    blanked the same binder, and that is a property of ``before``, not of
    this fold.
    """
    if language not in _TS_MODULE_LANGUAGES:
        return None
    program = candidate_node.parent
    if program is None or program.type != _TS_PROGRAM:
        return None
    if not _top_level_bindings_are_private(program, language):
        return None
    if not _top_level_bindings_are_private(_parse(before, language), language):
        return None
    return (0, len(before.encode("utf-8"))), (0, len(current.encode("utf-8")))


def _references_in_scope(
    source: str, name: str, language: str, start: int, end: int
) -> int:
    """``references()``, restricted to leaf nodes inside the half-open byte
    span ``[start, end)`` of ``source``, and blind to the NAME TOKEN each of
    ``name``'s own variable declarations inside that SAME span binds.

    Scoping both the count and the exclusion to one function's subtree is
    what stops two same-named locals in different functions from
    cross-contaminating: a file-wide version of the binder-blanking made
    one function's own use of `x` look like a reference to a completely
    unrelated function's same-named, untouched `x` — deleting the second
    function's binding as a side effect of folding the first.

    Excluding the bound TOKEN and not the whole declaration span is the
    other half. A declaration of `x` nested inside a scope that already has
    one is a SHADOWING re-bind, and its initializer (`x := x + 1`) reads the
    outer `x`: hiding the whole span hid that read too, so the outer binding
    read as unreferenced after the fold and was deleted while the inner one
    still asked for it. Only the binding position is not a read; every other
    leaf inside a declaration is counted like any other leaf in the scope.
    """
    return sum(count for _, count in _counted_leaves(source, name, language, start, end))


def _counted_leaves(
    source: str, name: str, language: str, start: int, end: int
) -> list[tuple[Node, int]]:
    """Each leaf :func:`_references_in_scope` counts, with its count."""
    own_binders = [
        candidate.binder
        for candidate in _variable_candidates(source, language)
        if candidate.name == name
        and candidate.binder is not None
        and start <= candidate.binder[0]
        and candidate.binder[1] <= end
    ]
    spellings, prose = _scope_index(source, language, start, end)
    word = re.compile(rf"\b{re.escape(name)}\b")
    found: list[tuple[int, Node, int]] = [
        (order, node, 1)
        for order, node in spellings.get(name, ())
        if not any(
            d_start <= node.start_byte and node.end_byte <= d_end
            for d_start, d_end in own_binders
        )
    ]
    for order, node, text in prose:
        if any(
            d_start <= node.start_byte and node.end_byte <= d_end
            for d_start, d_end in own_binders
        ):
            continue
        if count := len(word.findall(text)):
            found.append((order, node, count))
    found.sort(key=lambda each: each[0])
    return [(node, count) for _, node, count in found]


@lru_cache(maxsize=_SOURCE_CACHE * 4)
def _scope_index(
    source: str, language: str, start: int, end: int
) -> tuple[dict[str, list[tuple[int, Node]]], list[tuple[int, Node, str]]]:
    """The leaves :func:`_counted_leaves` could count inside ``[start, end)``
    of ``source``, for every name at once: each leaf by the name it spells,
    and each node read by its words with its text, numbered in walk order.

    One walk per scope. The pass counts every candidate in its scope, in both
    texts, and the variables of one function share that scope: walking it
    once per candidate made a large function cost the square of its size.
    """
    spellings: dict[str, list[tuple[int, Node]]] = {}
    prose: list[tuple[int, Node, str]] = []
    roots = _IMPORT_ROOTS[language]
    top = _covering(_shared_parse(source, language), start, end)
    # As in `_reference_index`: an import's descendants are marked on the
    # way down rather than found by climbing from every leaf.
    imported = {top.id} if _inside_import(top, language) else set()
    for order, node in enumerate(_walk(top)):
        if node.child_count and (node.id in imported or node.type in roots):
            imported.update(child.id for child in node.children)
        if node.child_count and not _read_by_words(node, language):
            continue
        if node.start_byte < start or node.end_byte > end:
            continue
        # `obj.x`'s `x` is a member of `obj`, never a read of a binding
        # spelled `x` — the same distinction `_bound_name_occurs_once_in_own_span`
        # already draws, and needed here for the same reason. Blanking a
        # declaration's whole span used to hide `const x = obj.x`'s property
        # read as a side effect; now that only the bound token is hidden, the
        # exclusion has to be made where it is actually true. It keys on the
        # grammar FIELD (see `_is_member_access_property`), because java and
        # csharp spell a property with the same node type a real reference uses.
        if _is_member_access_property(node, language):
            continue
        text = node.text.decode("utf-8", "replace")
        if _read_by_words(node, language):
            prose.append((order, node, text))
        elif node.id not in imported:
            spellings.setdefault(_spelling(text, language), []).append((order, node))
    return spellings, prose


def go_local_reads(source: str, binder: tuple[int, int]) -> list[tuple[int, int]] | None:
    """What this pass would count as references to the Go local whose name
    token spans ``binder``, as byte spans; ``None`` when it never removes or
    neutralises that local, however unused it ends up.

    The keyless-wrapper proof asks this before folding a call that reads the
    local. Go does not build with an unused local, so a call whose fold would
    leave one standing has to be refused rather than folded. ``None`` covers
    every shape this pass declines: several names with values in one
    declaration, a scope it cannot pair across the fold (a closure, two
    functions of one name), a declaration naming the local twice. The spans
    let the caller check the rest: each one must be a read Go counts as a use,
    or the count here stays above zero after Go has stopped seeing a use.
    """
    for candidate in _variable_candidates(source, "go"):
        if candidate.binder != binder:
            continue
        if _go_short_var_names(source, candidate) is not None:
            # One name of several in a `:=`: the pass blanks it only while
            # another stays new, which this proof does not model.
            return None
        if not _bound_name_occurs_once_in_own_span(candidate, source, "go"):
            return None
        scopes = _matching_scope(source, source, candidate, "go")
        if scopes is None:
            return None
        start, end = scopes[1]
        return [
            (node.start_byte, node.end_byte)
            for node, _ in _counted_leaves(source, candidate.name, "go", start, end)
        ]
    return None


#: ``(member-access node type, property/field NAME)`` per language — the
#: grammar shape of ``obj.x``. Measured directly against all four grammars
#: this pass acts on rather than assumed: java and csharp both spell the
#: property as a plain ``identifier``, the SAME node type a genuine
#: reference uses, so node type alone cannot tell ``obj.x``'s ``x`` from a
#: real read of a binding named ``x`` — only the FIELD the parent binds it
#: under can. ts/go happen to give the property its own node type
#: (``property_identifier`` / ``field_identifier``), which is why a
#: type-based rule would look like it worked: it would pass for two
#: languages and silently miss the other two.
_MEMBER_ACCESS_PROPERTY = {
    "go": ("selector_expression", "field"),
    "java": ("field_access", "field"),
    "php": ("member_access_expression", "name"),
    "python": ("attribute", "attribute"),
    "swift": ("navigation_suffix", "suffix"),
    "csharp": ("member_access_expression", "name"),
    "ts": ("member_expression", "property"),
    "tsx": ("member_expression", "property"),
    "js": ("member_expression", "property"),
}


#: Dart's member access is a ``selector`` chain rather than one node, so the
#: PARENT of the property token tells it apart: ``.x``, ``?.x`` and ``..x``
#: each wrap the name in one of these, and nothing else does. An index
#: (``items[x]``) wraps its ``x`` in an ``index_selector`` first, so its read
#: is still counted.
_DART_PROPERTY_PARENTS = frozenset({
    "unconditional_assignable_selector", "conditional_assignable_selector",
    "cascade_selector",
})


#: The tokens that make the name after them a MEMBER in a Kotlin
#: ``navigation_expression``, whose children carry no field names.
_KOTLIN_MEMBER_OPERATORS = frozenset({".", "?.", "::"})


def _is_member_access_property(leaf: Node, language: str) -> bool:
    """Whether ``leaf`` sits in the PROPERTY/FIELD position of a member
    access — ``obj.x``'s ``x``, never ``x`` read as a name in its own right.

    Keyed on the grammar FIELD, not the leaf's node type, because ``obj.x``
    and a genuine reference to ``x`` can share the exact same leaf type
    (java's and csharp's property is a bare ``identifier``, indistinguishable
    from an ordinary name by type alone). ``child_by_field_name`` returns a
    FRESH ``Node`` per call, so the comparison is by ``.id``, never ``is`` —
    the same lesson ``key_const``'s C# declarator lookup already paid for.

    The TypeScript family is the exception: there a ``property_identifier``
    is never a read, wherever it sits. It names a key, of a member access, an
    object literal (``{ orgId: 1 }``) or an object type
    (``useParams<{ orgId: string }>()``'s type argument), and the grammar
    gives every read of a name another node type, a shorthand ``{ orgId }``
    included.
    """
    if language in _TS_MODULE_LANGUAGES and leaf.type == "property_identifier":
        return True
    if language == "dart":
        return (
            leaf.type == "identifier"
            and leaf.parent is not None
            and leaf.parent.type in _DART_PROPERTY_PARENTS
        )
    if language == "kt":
        # A CALLED member is not excluded: `"s".t()` is how a local of
        # extension-function type (`val t: String.() -> String`) is invoked,
        # and that is a read of the local. Counting every `obj.start()` too
        # costs only a missed tidy when a local shares a method's name.
        previous = leaf.prev_sibling
        access = leaf.parent
        return (
            leaf.type == "identifier"
            and access is not None
            and access.type == "navigation_expression"
            and previous is not None
            and previous.type in _KOTLIN_MEMBER_OPERATORS
            and not (
                access.parent is not None
                and access.parent.type == "call_expression"
                and access.parent.children[0].id == access.id
            )
        )
    if language == "ruby":
        if leaf.type == "hash_key_symbol":
            # `retries: 3` names a key; `retries:` alone (Ruby 3.1) reads the
            # local `retries`, so only a key with a value is excluded.
            pair = leaf.parent
            return (
                pair is not None
                and pair.type == "pair"
                and pair.child_by_field_name("value") is not None
            )
        # `obj.legacy`, `legacy(1)` and `legacy { }` call a method even
        # beside a local of that name. Arguments WITHOUT parentheses do not:
        # the grammar cannot know `legacy` is a local, so `legacy [1]` and
        # `legacy -1` arrive as calls, and Ruby, which can, indexes and
        # subtracts. A bare `legacy` is an `identifier`, never this.
        call = leaf.parent
        if call is None or call.type != "call":
            return False
        method = call.child_by_field_name("method")
        if method is None or method.id != leaf.id:
            return False
        arguments = call.child_by_field_name("arguments")
        return (
            call.child_by_field_name("receiver") is not None
            or call.child_by_field_name("block") is not None
            or (arguments is not None and arguments.text.startswith(b"("))
        )
    if (
        language == "swift"
        and leaf.parent is not None
        and leaf.parent.type == "value_argument_label"
    ):
        # `modern(retries: config.retries)` reads neither `retries` the
        # label nor `retries` the member; a label is never a read.
        return True
    member_type, field = _MEMBER_ACCESS_PROPERTY.get(language, (None, None))
    if member_type is None:
        return False
    parent = leaf.parent
    if parent is None or parent.type != member_type:
        return False
    field_node = parent.child_by_field_name(field)
    return field_node is not None and field_node.id == leaf.id


def _bound_name_occurs_once_in_own_span(
    candidate: Candidate, current: str, language: str
) -> bool:
    """Whether ``candidate.name`` names exactly one leaf inside the
    CANDIDATE'S OWN declaration span — the binding itself, and nothing else.

    A variable's own declaration is the one span this pass otherwise treats
    as blind to the name it binds: ``_references_in_scope`` blanks it before
    counting, for the reason the module docstring gives (a declaration always
    "references" its own name once, so counting it would make an already-dead
    binding look referenced). That blanking silently swallows a REAL
    reference too when a fold fuses two adjacent statements into one
    declaration node via ASI — written without a semicolon,
    ``const run = pickRunner()\\n(run)()`` parses, once whatever separated
    them is deleted, as a SINGLE ``lexical_declaration`` whose own
    initializer already contains a genuine use of ``run``. Blanking that
    whole span before counting then hides that reference along with the
    declaration, so the binding reads as unreferenced after the fold and gets
    "removed" — stripping ``const run = `` and shipping
    ``pickRunner()\\n(run)();``, a `ReferenceError` at a name that no longer
    exists anywhere in the file. No gate downstream catches it: it parses,
    strands no keyword, and the statement count the ASI check watches is
    unchanged by dropping four characters from the front of one declaration.

    Counting LEAVES inside the declaration's own span instead — never
    blanking anything, since here the binding's own occurrence is exactly
    what should count as the first one — catches both the ASI-fusion case
    above and the deliberate variant, a self-recursive closure genuinely
    reading its own binding (``const handler = () => handler()``): either
    way, more than one occurrence means something besides the declaration
    itself lives in this span, and this candidate must be left alone rather
    than acted on. An ordinary declaration (``const x = 3``, ``const items =
    load()``) names itself exactly once and is unaffected.

    A leaf sitting in the PROPERTY/FIELD position of a member access is
    excluded from the count — ``obj.x``'s ``x`` is not a reference to a
    binding named ``x``, it is a property with the same spelling, and
    ``const x = obj.x`` is one of the most common initializer idioms there
    is. Without the exclusion this guard refuses that shape forever (a
    coverage regression, not a broken build, but a real one): see
    ``_is_member_access_property`` for why the exclusion has to key on the
    grammar FIELD rather than the leaf's node type.
    """
    node = _node_at(current, language, candidate.start, candidate.end)
    if node is None:
        return True
    count = 0
    for leaf in _walk(node):
        if leaf.child_count and not _read_by_words(leaf, language):
            continue
        if _is_member_access_property(leaf, language):
            continue
        text = leaf.text.decode("utf-8", "replace")
        if _read_by_words(leaf, language) and "comment" not in leaf.type:
            count += len(re.findall(rf"\b{re.escape(candidate.name)}\b", text))
        elif _spelling(text, language) == candidate.name:
            count += 1
        if count > 1:
            return False
    return True


#: The languages where a method can be private to ONE FILE's worth of source.
#: Go and the TypeScript family are absent on purpose: an unexported Go func is
#: package-scoped and a package spans files, and a TS `private` member is a
#: type-check fiction — the method is reachable at run time, by string, from
#: anywhere. A one-file differential can decide neither.
_METHOD_LANGUAGES = frozenset({"csharp", "java"})

#: C# modifiers that disqualify a method even beside `private`. `partial` is
#: the one that matters most: its other half lives in another file. `extern`
#: is a body supplied from outside. `protected` turns `private protected` into
#: a member derived types can call.
_CSHARP_DISQUALIFYING_MODIFIERS = frozenset({"partial", "extern", "protected"})

#: C# type declarations whose `partial` modifier spreads a type across files.
_CSHARP_TYPE_DECLARATIONS = frozenset({
    "class_declaration", "struct_declaration", "record_declaration",
    "interface_declaration",
})

#: The comment node types, per language, that can document a method.
_METHOD_COMMENTS = {
    "csharp": frozenset({"comment"}),
    "java": frozenset({"line_comment", "block_comment"}),
}


def _csharp_modifiers(node: Node) -> set[str]:
    return {
        child.text.decode("utf-8")
        for child in node.children
        if child.type == "modifier"
    }


def _is_class_private_method(node: Node, language: str) -> bool:
    """Whether ``node`` is a method nothing outside this file can call.

    Explicit `private` only. C# makes an unmodified member private too, but
    an interface member with no modifier is PUBLIC, and telling the two apart
    is one more question this pass would have to get right for no gain.

    An annotated or attributed method is refused outright: an attribute is how
    a method becomes an entry point that no source calls — a test, a
    serialization hook, a native callback, a JSON-RPC handler — and the list of
    such attributes is open-ended.
    """
    if language == "csharp":
        if any(child.type == "attribute_list" for child in node.children):
            return False
        modifiers = _csharp_modifiers(node)
        if "private" not in modifiers or modifiers & _CSHARP_DISQUALIFYING_MODIFIERS:
            return False
        ancestor = node.parent
        while ancestor is not None:
            if (
                ancestor.type in _CSHARP_TYPE_DECLARATIONS
                and "partial" in _csharp_modifiers(ancestor)
            ):
                return False
            ancestor = ancestor.parent
        return True
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return False
    words = set()
    for child in modifiers.children:
        if "annotation" in child.type:
            return False
        words.add(child.type)
    return "private" in words and "native" not in words


def _is_plain_local_function(node: Node) -> bool:
    """Whether a C# local function can be deleted on the name count alone.

    Its reach is the block (or the top-level statements) it is declared in, so
    no `partial` question arises. Refused: an attribute (`[Conditional]` and
    the open-ended rest), `extern` (no body to reason about), and any
    declaration inside or beside a preprocessor directive, where the other
    build's text is not in the tree.
    """
    if any(child.type == "attribute_list" for child in node.children):
        return False
    if "extern" in _csharp_modifiers(node):
        return False
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.type.startswith("preproc_"):
            return False
        ancestor = ancestor.parent
    for sibling in (node.prev_sibling, node.next_sibling):
        if sibling is not None and sibling.type.startswith("preproc_"):
            return False
    return True


def _method_candidates(source: str, language: str) -> list[Candidate]:
    """Every class-private method in ``source`` whose name no other method
    declaration in the file shares.

    The uniqueness requirement is what lets a NAME stand in for the method:
    with two declarations of `Context` (overloads, or one in a nested type),
    a surviving call names one of them and this pass cannot tell which.

    ``start`` reaches back over a comment that touches the declaration — a
    doc comment left above the next member would describe the wrong method.
    """
    if language not in _METHOD_LANGUAGES:
        return []
    root = _parse(source, language)
    source_bytes = source.encode("utf-8")
    # A C# local function shares the namespace of the file's methods for this
    # pass: its name must be unique among BOTH, because a same-named member
    # method is a different binding the name count cannot tell it from.
    kinds = {"method_declaration"}
    if language == "csharp":
        kinds.add("local_function_statement")
    methods = [n for n in _walk(root) if n.type in kinds]
    names: dict[str, int] = {}
    for method in methods:
        name_node = method.child_by_field_name("name")
        if name_node is not None:
            key = _spelling(name_node.text.decode("utf-8"), language)
            names[key] = names.get(key, 0) + 1
    candidates = []
    for method in methods:
        name_node = method.child_by_field_name("name")
        if name_node is None:
            continue
        name = _spelling(name_node.text.decode("utf-8"), language)
        local = method.type == "local_function_statement"
        if names[name] != 1:
            continue
        if local:
            if not _is_plain_local_function(method):
                continue
        elif not _is_class_private_method(method, language):
            continue
        start = method.start_byte
        previous = method.prev_sibling
        while (
            previous is not None
            and previous.type in _METHOD_COMMENTS[language]
            and source_bytes[previous.end_byte:start].count(b"\n") == 1
            and not source_bytes[previous.end_byte:start].strip()
        ):
            start = previous.start_byte
            previous = previous.prev_sibling
        candidates.append(
            Candidate(
                name=name,
                start=start,
                end=method.end_byte,
                kind="local function" if local else "private method",
                text=source_bytes[method.start_byte:method.end_byte].decode(
                    "utf-8", "replace"
                ),
            )
        )
    return candidates


def _method_references(source: str, name: str, language: str) -> int | None:
    """``references()`` outside the declaration of ``name`` itself; ``None``
    when ``source`` holds no single class-private method of that name.

    The WHOLE declaration is blanked, attached doc comment included, not just
    its name token. A doc comment naming the method it documents is not a use
    of it, and neither is a recursive call: a method whose only caller is
    itself is as dead as one with no caller.

    File-wide, which is exactly a private method's reach once partial types
    are refused. A mention in a string or another comment counts, as it does
    for every other kind here — reflection names a method by string, and a
    missed tidy is the cheap direction.
    """
    own = [c for c in _method_candidates(source, language) if c.name == name]
    if len(own) != 1:
        return None
    data = source.encode("utf-8")
    start, end = own[0].start, own[0].end
    data = data[:start] + re.sub(rb"[^\n]", b" ", data[start:end]) + data[end:]
    return references(data.decode("utf-8", "replace"), name, language)


def _csharp_field_access(node: Node) -> Node:
    """The expression a field's name stands for: ``this._x`` for its ``_x``,
    and ``other?._x`` likewise, which C# 14 can write as well as read."""
    parent = node.parent
    if (
        parent is not None
        and parent.type == "member_access_expression"
        and (name := parent.child_by_field_name("name")) is not None
        and name.id == node.id
    ):
        return parent
    return cross_file_csharp.null_conditional_access(node) or node


def _csharp_reads_and_writes(access: Node) -> tuple[bool, bool]:
    """Whether ``access`` reads its field, and whether it writes it. A plain
    ``=`` and an ``out`` argument only write; ``+=``, ``++``/``--`` and a
    ``ref`` argument do both; anything else only reads."""
    parent = access.parent
    if parent is None:
        return True, False
    if parent.type == "assignment_expression":
        left = parent.child_by_field_name("left")
        if left is None or left.id != access.id:
            return True, False
        operator = parent.child_by_field_name("operator")
        return operator is None or operator.type != "=", True
    if parent.type in ("prefix_unary_expression", "postfix_unary_expression"):
        return True, any(c.type in ("++", "--") for c in parent.children)
    if parent.type == "argument":
        if any(c.type == "out" for c in parent.children):
            return False, True
        return True, any(c.type == "ref" for c in parent.children)
    return True, False


def _csharp_method_strands_a_field(source: str, candidate: Candidate) -> bool:
    """Whether deleting the method ``candidate`` leaves a field of this file
    that the compiler warns about, which is an error under
    ``TreatWarningsAsErrors``: one the method wrote and nothing else writes
    (CS0649, never assigned), or one the method read and nothing else reads
    (CS0169 never used, CS0414 assigned but never used). An initializer counts
    as a write.

    The method is kept rather than the field deleted too: a field's other
    writes can sit in constructors and initializers whose own deletion is a
    question this pass does not ask. A field name that is also bound as a
    local or a parameter anywhere in the file, or declared twice, cannot be
    told apart by name and keeps the method as well.
    """
    root = _parse(source, "csharp")
    method = next(
        (
            n for n in _walk(root)
            if n.type in ("method_declaration", "local_function_statement")
            and n.end_byte == candidate.end
        ),
        None,
    )
    if method is None:
        return True
    fields: dict[str, list[Node]] = {}
    for node in _walk(root):
        if node.type != "field_declaration":
            continue
        if "const" in _csharp_modifiers(node):
            continue
        for declaration in node.named_children:
            if declaration.type != "variable_declaration":
                continue
            for declarator in declaration.named_children:
                name = declarator.child_by_field_name("name")
                if declarator.type == "variable_declarator" and name is not None:
                    fields.setdefault(
                        _spelling(name.text.decode("utf-8"), "csharp"), []
                    ).append(declarator)
    if not fields:
        return False
    # name -> [read inside, written inside, read outside, written outside]
    uses: dict[str, list[bool]] = {name: [False] * 4 for name in fields}
    ambiguous = {name for name, declarators in fields.items() if len(declarators) != 1}
    for node in _walk(root):
        if node.type != "identifier":
            continue
        name = _spelling(node.text.decode("utf-8"), "csharp")
        if name not in uses:
            continue
        parent = node.parent
        bound = parent.child_by_field_name("name") if parent is not None else None
        if bound is not None and bound.id == node.id:
            if parent.type == "variable_declarator":
                if not any(parent.id == d.id for d in fields[name]):
                    ambiguous.add(name)  # a local of the same name
                elif parent.named_child_count > 1:
                    uses[name][3] = True  # the initializer
                continue
            if parent.type == "parameter":
                ambiguous.add(name)
                continue
        offset = 0 if method.start_byte <= node.start_byte < method.end_byte else 2
        reads, writes = _csharp_reads_and_writes(_csharp_field_access(node))
        uses[name][offset] |= reads
        uses[name][offset + 1] |= writes
    for name, (read_in, written_in, read_out, written_out) in uses.items():
        if not (read_in or written_in):
            continue
        if name in ambiguous:
            return True
        if (written_in and not written_out) or (read_in and not read_out):
            return True
    return False


#: A line a Ruby body starts after, which has no brace to tell by: a block's
#: ``do``, or a ``class`` or ``module`` header.
_RUBY_BODY_OPENS = re.compile(rb"\bdo(?:\s*\|[^|]*\|)?\s*$|^\s*(?:class|module)\b[^:{]*(?:<[^{]*|::[^{]*)?$")


def _delete_method(source: str, candidate: Candidate) -> str:
    """Delete a method's whole lines and the blank line that would be left
    standing beside it.

    Members are conventionally separated by one blank line. Deleting a member
    between two others must leave exactly one; deleting the LAST member must
    not leave a blank line before the closing brace, nor the first one a blank
    line after the opening brace.
    """
    data = source.encode("utf-8")
    start, end = _expand_to_whole_lines(data, candidate.start, candidate.end)
    if start == candidate.start and end == candidate.end:
        # A statement that was the only one of a block written on one line
        # (`func f() { Set(…) }`): `{}` is gofmt's form, `{  }` is not.
        before = data[:start].rstrip(b" \t")
        line_end = data.find(b"\n", end)
        after = data[end : len(data) if line_end == -1 else line_end].lstrip(b" \t")
        if before.endswith(b"{") and after.startswith(b"}") and b"\n" not in data[len(before) : start]:
            start = len(before)
            end += len(data[end : len(data) if line_end == -1 else line_end]) - len(after)
        return (data[:start] + data[end:]).decode("utf-8")

    def line_before(position: int) -> tuple[int, bytes]:
        line_start = data.rfind(b"\n", 0, max(position - 1, 0)) + 1
        return line_start, data[line_start:position]

    def line_at(position: int) -> tuple[int, bytes]:
        line_end = data.find(b"\n", position)
        line_end = len(data) if line_end == -1 else line_end + 1
        return line_end, data[position:line_end]

    previous_start, previous = line_before(start)
    following_end, following = line_at(end)
    if start > 0 and not previous.strip() and (
        not following.strip() or following.strip().startswith(b"}") or following.strip() == b"end"
    ):
        start = previous_start
    elif not following.strip() and following and (
        previous.rstrip().endswith(b"{") or _RUBY_BODY_OPENS.search(previous)
    ):
        end = following_end
    return (data[:start] + data[end:]).decode("utf-8")


#: Per resolved file path, the local names that bind a key constant declared
#: in another file and proven read there (see :func:`blind_prose`). A comment
#: spelling one of them does not keep its import. None outside a
#: :func:`prose_blind_scope`.
_PROSE_BLIND: ContextVar[dict[str, frozenset[str]] | None] = ContextVar(
    "prose_blind_imports", default=None
)

#: The languages :func:`blind_prose` applies to.
_PROSE_BLIND_LANGUAGES = frozenset({"ts", "tsx", "js"})

#: A comment whose body opens like this is code to some checker: a Flow
#: annotation (``/*: T */``), Flow code (``/*:: ... */``,
#: ``/*flow-include ... */``).
_CODE_COMMENT = re.compile(r"(?://+|/\*+)\s*(?::|flow-include\b)")

#: Any JSDoc-style tag. Only the ones in :data:`_PROSE_TAGS` are prose.
_COMMENT_TAG = re.compile(r"(?<![\w@])@([A-Za-z][\w-]*)")

#: Tags whose text is prose to every checker: whatever follows them is
#: never resolved as a type or a reference.
_PROSE_TAGS = frozenset({"deprecated", "todo", "description", "remarks", "since", "author"})

#: Tags with an optional braced type and a description. The braced type is
#: code; the description after it is prose. For the ones that name something
#: (``@param {T} name``) the name is code too.
_DESCRIBED_TAGS = frozenset(
    {"returns", "return", "throws", "throw", "yields", "yield", "param", "arg", "argument", "property", "prop"}
)
_NAMING_TAGS = frozenset({"param", "arg", "argument", "property", "prop"})

@contextmanager
def prose_blind_scope() -> Iterator[None]:
    """One transform's scope for :func:`blind_prose`: nothing set inside it
    outlives it, so one flag's names never reach the next flag's run."""
    token = _PROSE_BLIND.set({})
    try:
        yield
    finally:
        _PROSE_BLIND.reset(token)


def blind_prose(names: Mapping[str, frozenset[str]]) -> None:
    """Make prose blind for these imports, for the rest of the enclosing
    :func:`prose_blind_scope` (replacing what an earlier call set in it).

    ``names`` maps a resolved path to the local names of the key constants
    that file was proven to read from another file. Counting a comment as a
    use costs a missed tidy everywhere else; for these imports it costs the
    flag: the fold removes every read, the run may delete the declaration,
    and the reader left importing it is refused whole. The comment itself is
    the stale-comment passes' business.

    A mention that may be a type still counts (see :func:`_prose_only`). In
    a checked JavaScript file a JSDoc type is a real reference to the import,
    and keeping that import refuses the flag, which is what happened before.
    """
    current = _PROSE_BLIND.get()
    if current is None:
        raise RuntimeError("blind_prose outside a prose_blind_scope")
    current.clear()
    current.update(names)


#: What may appear inside a braced span. Nothing here can hide a brace (no
#: quote, backtick, ``/`` or ``\\``), so counting braces is exact.
_BRACE_SAFE = re.compile(r"[\w\s*.,:;|&<>\[\]()?!=\-@#$]")


def _mask_braces(text: str) -> str | None:
    """``text`` with everything inside braces (the braces too) blanked, in one
    pass, or None when the braces do not balance or a braced span holds a
    character outside :data:`_BRACE_SAFE`. Tags are found only in the masked
    text, so an ``@`` inside a braced type never starts one."""
    depth = 0
    out = []
    for char in text:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return None
            out.append(" ")
            continue
        elif depth and not _BRACE_SAFE.match(char):
            return None
        out.append(("\n" if char == "\n" else " ") if depth else char)
        if char == "{":
            out[-1] = " "
    return "".join(out) if depth == 0 else None


def _prose_only(comment: str) -> str:
    """The part of ``comment`` whose mentions are only prose.

    Judged per part, as a WHITELIST. Braced spans are always code
    (``{typeof K}``, ``{@link K}``) and are blanked in one pass; unbalanced
    braces, or a character in a braced span that could hide a brace (a quote,
    a backtick, ``/``, ``\\``), make the whole comment code. Text before the first tag and the
    text of :data:`_PROSE_TAGS` are prose. A :data:`_DESCRIBED_TAGS` tag is
    code only in its braced type and (for the naming ones) its name; its
    description is prose. ``@see`` is a reference whose name may sit on a
    later line, so all of it counts, and ``@example`` is code. Every other
    tag (``@type``, ``@typedef``, ``@extends``, ``@this``, ``@enum`` ...)
    counts in full, and so does a comment that opens as a comment type
    (:data:`_CODE_COMMENT`)."""
    if _CODE_COMMENT.match(comment):
        return ""
    masked = _mask_braces(comment)
    if masked is None:
        return ""
    tags = list(_COMMENT_TAG.finditer(masked))
    parts = [masked[: tags[0].start()] if tags else masked]
    for index, tag in enumerate(tags):
        end = tags[index + 1].start() if index + 1 < len(tags) else len(masked)
        name, text = tag.group(1), masked[tag.end() : end]
        if name in _PROSE_TAGS:
            parts.append(text)
        elif name in _DESCRIBED_TAGS:
            if name in _NAMING_TAGS:
                text = re.sub(r"^[\s*]*\S+", "", text, count=1)
            parts.append(text)
    return " ".join(parts)


def _prose_mentions(source: str, name: str, language: str) -> int:
    """How often the comments of ``source`` spell ``name`` as prose only."""
    _, prose = _reference_index(source, language)
    word = re.compile(rf"\b{re.escape(name)}\b")
    return sum(len(word.findall(_prose_only(text))) for text in prose)


def _python_import_scopes(
    before: str, current: str, candidate: Candidate, language: str
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """The spans of the one ``def`` holding a Python import, before and after
    the fold, or ``None`` when the import is not in a ``def`` or the function
    cannot be paired.

    An import inside a function binds a LOCAL of that function: no other
    function can read it, so the file-wide count let another function's own
    import and use of the same name keep a stranded one unmarked. Counted over
    the function's whole span, a nested function that closes over the name
    and a ``global`` statement spelling it still keep it. A class body's
    import binds an attribute any code can read through the class, so only a
    ``def`` qualifies; anything unpaired keeps the file-wide count, which can
    only see more uses.
    """
    if language != "python":
        return None
    statement = _shared_parse(current, language).descendant_for_byte_range(
        candidate.start, candidate.start
    )
    while statement is not None and statement.type not in {
        "import_statement", "import_from_statement"
    }:
        statement = statement.parent
    if statement is None or statement.start_byte != candidate.start:
        return None
    scope = _enclosing_scope(statement, language)
    if scope is None or scope.type != "function_definition":
        return None
    key = _python_scope_key(scope)
    if key is None:
        return None
    matches = _scopes_named(before, language, "function_definition").get(key, [])
    if len(matches) != 1:
        return None
    return (matches[0].start_byte, matches[0].end_byte), (scope.start_byte, scope.end_byte)


def _go_code_spellings(source: str, name: str) -> int:
    """How many times code outside the import declarations uses the import named ``name``.

    An import is only ever used as a qualifier: the package of a qualified type
    (a ``package_identifier``), or the operand of a selector that no local binding of
    the same name shadows. A field, a local or a parameter named like the import is
    never a use of it."""
    from flag_cleanup import go_scope

    count = 0
    imported: set[int] = set()
    for node in _walk(_shared_parse(source, "go")):
        if node.child_count and (node.id in imported or node.type == "import_declaration"):
            imported.update(child.id for child in node.children)
            continue
        if node.child_count or node.id in imported or node.text.decode("utf-8", "replace") != name:
            continue
        if node.type == "package_identifier":
            count += 1
        elif node.type == "identifier" and node.parent is not None and node.parent.type == "selector_expression" \
                and node.parent.child_by_field_name("operand") is not None \
                and node.parent.child_by_field_name("operand").id == node.id \
                and go_scope.local_binding(node, name) is None:
            count += 1
    return count


def _import_references(
    source: str,
    candidate: Candidate,
    language: str,
    blind: frozenset[str] = frozenset(),
    prose_blind: bool = False,
) -> int:
    """How often ``source`` spells any binding of the import ``candidate``,
    not counting prose that spells a name in ``blind`` (or any name, with
    ``prose_blind``). Both counts read the same text, the one with the name's
    own declarations blanked."""
    if language == "go" and candidate.name != "C":
        # Exact, not conservative: the Go compiler reports an unused import whatever a
        # comment or a string says, so only a name the code spells is a use, and an
        # import a deletion stranded beside a string spelling its name must still go.
        # (``C`` is cgo's, and its preamble comment is code.)
        return _go_code_spellings(source, candidate.name)
    total = 0
    for name in candidate.names or (candidate.name,):
        text = _without_own_declaration(source, name, language)
        total += references(text, name, language)
        if language == "php":
            total -= _php_member_spellings(source, name)
        if prose_blind or name in blind:
            total -= _prose_mentions(text, name, language)
    return total


#: PHP nodes whose ``name`` field is a member of an object or class.
_PHP_MEMBER_ACCESSES = frozenset(
    {
        "member_access_expression",
        "nullsafe_member_access_expression",
        "member_call_expression",
        "nullsafe_member_call_expression",
        "scoped_call_expression",
    }
)


def _php_member_spellings(source: str, name: str) -> int:
    """How many of the leaves :func:`references` counts for ``name`` are a
    member's name: ``X::NAME``, ``$x->NAME``, ``$x?->NAME``, ``$x->NAME()`` or
    ``X::NAME()``, or a variable's: ``$name``. No ``use`` binds a member or a
    variable, so none of them reads one, and a fold that removes one strands
    nothing."""
    wanted = name.casefold()
    total = 0
    for node in _walk(_shared_parse(source, "php")):
        if node.type != "name" or node.text.decode("utf-8", "replace").casefold() != wanted:
            continue
        parent = node.parent
        if parent is None:
            continue
        if parent.type == "variable_name":
            total += 1
        elif parent.type == "class_constant_access_expression":
            total += parent.named_children[0].id != node.id
        elif parent.type in _PHP_MEMBER_ACCESSES:
            member = parent.child_by_field_name("name")
            total += member is not None and member.id == node.id
    return total


def unread_locals(before: str, after: str, language: str) -> list[Candidate]:
    """The locals the fold left declared and never read, which the pass kept.

    A local qualifies on the same evidence as :func:`remove_stranded_bindings`
    (read in ``before``, nowhere in ``after``, scope matched unambiguously)
    and is run AFTER it, so what is returned is what it declined: a local whose
    initializer may do work (``val ctx = a?.let { Ctx.builder().build() } ?: …``).
    Nothing is written. Kotlin only: its compiler no longer warns, so the
    local would otherwise go unmentioned.
    """
    if language != "kt":
        return []
    found: list[Candidate] = []
    for candidate in _variable_candidates(after, language):
        if not _bound_name_occurs_once_in_own_span(candidate, after, language):
            continue
        scopes = _matching_scope(before, after, candidate, language)
        if scopes is None:
            continue
        before_span, current_span = scopes
        if _references_in_scope(before, candidate.name, language, *before_span) and not _references_in_scope(
            after, candidate.name, language, *current_span
        ):
            found.append(candidate)
    return sorted(found, key=lambda c: c.start)


def _closure_tokens(function: Node) -> dict[str, list[tuple[str, Node]]]:
    """Per closure HEADER (``func(f T) bool``), in source order, each local
    closure declaration (``name := func…``, ``var name = func…``) as
    ``("decl", node)`` and each ``_ = func…`` discard as ``("discard", node)``."""
    found: dict[str, list[tuple[str, Node]]] = {}

    def header(literal: Node) -> str | None:
        body = literal.child_by_field_name("body")
        if body is None:
            return None
        return " ".join(literal.text[: body.start_byte - literal.start_byte].decode("utf-8").split())

    for node in _walk_nodes_of(function, ("short_var_declaration", "var_spec", "assignment_statement")):
        if node.type == "short_var_declaration":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            kind = "decl"
        elif node.type == "var_spec":
            left, right = node.child_by_field_name("name"), node.child_by_field_name("value")
            names = node.children_by_field_name("name")
            left = None if len(names) != 1 else names[0]
            kind = "decl"
        else:
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            operator = node.child_by_field_name("operator")
            if operator is None or operator.text != b"=":
                continue
            kind = "discard"
        if left is None or right is None:
            continue
        names = [left] if left.type == "identifier" else list(left.named_children)
        values = list(right.named_children) if right.type == "expression_list" else [right]
        if len(names) != 1 or len(values) != 1 or values[0].type != "func_literal" or names[0].type != "identifier":
            continue
        blank = names[0].text == b"_"
        if (kind == "discard") != blank:
            continue
        head = header(values[0])
        if head is not None:
            found.setdefault(head, []).append((kind, node))
    return found


def _drop_closure_discards(before: str, after: str) -> tuple[str, list[Candidate]]:
    """Go: delete each ``_ = func(...) {...}`` the ENGINE made of a local closure.

    The engine turns a local closure whose last call the fold removed into a
    discard of its value. A closure nobody can call is dead (making it runs
    nothing), so the statement goes. Only a discard standing where the
    pre-engine text declared a closure (``name := func…``, same function, same
    header, same place among the closures and discards of that header) is the
    engine's; a customer's own ``_ = func…`` is never touched, whatever the
    fold did to its body, and whatever its text equals. Anything not matched
    exactly (a different number of functions, or of closures under a header)
    keeps the stub. The locals its body read are then offered to the
    stranded-binding rounds like any other."""
    if "_ = func" not in after:
        return after, []
    old_root, new_root = _parse(before, "go"), _parse(after, "go")
    kinds = ("function_declaration", "method_declaration")
    olds = [n for n in old_root.named_children if n.type in kinds]
    news = [n for n in new_root.named_children if n.type in kinds]
    if len(olds) != len(news):
        return after, []
    marked: list[Node] = []
    for old, new in zip(olds, news):
        was, now = _closure_tokens(old), _closure_tokens(new)
        for head, tokens in now.items():
            earlier = was.get(head, [])
            if len(earlier) != len(tokens):
                continue
            marked.extend(
                node for (was_kind, _), (kind, node) in zip(earlier, tokens)
                if was_kind == "decl" and kind == "discard"
            )
    marked = [
        m for m in marked
        if not any(o.id != m.id and o.start_byte <= m.start_byte and m.end_byte <= o.end_byte for o in marked)
    ]
    data = after.encode("utf-8")
    found: list[tuple[int, int, Node]] = []
    for node in marked:
        parent = node.parent
        if (
            parent is None or parent.type not in ("statement_list", "block")
            or any(c.type == "comment" for c in _walk_nodes(node, "comment"))
        ):
            continue
        start = data.rfind(b"\n", 0, node.start_byte) + 1
        if data[start:node.start_byte].strip():
            continue
        end = data.find(b"\n", node.end_byte)
        end = len(data) if end == -1 else end + 1
        if data[node.end_byte:end].strip():
            continue
        found.append((start, end, node))
    removed: list[Candidate] = []
    for start, end, node in sorted(found, key=lambda f: -f[0]):
        before_text = data[:start]
        if (before_text.rstrip(b" \t").endswith(b"{\n") or before_text.endswith(b"\n\n")) and data[end:end + 1] == b"\n":
            end += 1
        removed.append(Candidate(name="_", start=node.start_byte, end=node.end_byte, kind="variable", text=node.text.decode("utf-8")))
        data = data[:start] + data[end:]
    return data.decode("utf-8"), removed[::-1]


def _walk_nodes_of(root: Node, kinds: tuple[str, ...]):
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in kinds:
            yield node
        stack.extend(reversed(node.children))


def _walk_nodes(root: Node, kind: str):
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == kind:
            yield node
        stack.extend(reversed(node.children))


def _csharp_locals(source: str, span: tuple[int, int], name: str) -> list[Node]:
    """The value of each C# local ``name`` declared in ``span``, in order."""
    found = []
    for node in _walk(_parse(source, "csharp")):
        if node.type == "variable_declarator" and span[0] <= node.start_byte and node.end_byte <= span[1] and len(node.named_children) > 1:
            named = node.child_by_field_name("name")
            if named is not None and named.text.decode("utf-8", "replace") == name:
                found.append(node.named_children[-1])
    return sorted(found, key=lambda value: value.start_byte)


def _without_written_casts(
    before: str, before_span: tuple[int, int], current: str, current_span: tuple[int, int], candidate: Candidate, path: str
) -> tuple[str, Candidate]:
    """``current`` and the C# local ``candidate`` without the casts this run
    wrote in its value; one the customer wrote there is theirs."""
    from flag_cleanup import cs_typeless_arms  # it imports this module

    data = current.encode("utf-8")
    start, end = candidate.initializer
    written = data[start:end]
    bare = cs_typeless_arms.without_casts(path, written.decode("utf-8"))
    if bare is None:
        return current, candidate
    # The customer's local of the name at the same place in the member; every
    # one of them where the run took one away and places no longer pair.
    theirs = _csharp_locals(before, before_span, candidate.name)
    ours = _csharp_locals(current, current_span, candidate.name)
    place = next((i for i, value in enumerate(ours) if value.start_byte == start), None)
    if len(theirs) == len(ours) and place is not None:
        theirs = [theirs[place]]
    if any(value.text == written for value in theirs):
        return current, candidate
    data = data[:start] + bare.encode("utf-8") + data[end:]
    shift = len(bare.encode("utf-8")) - len(written)
    return data.decode("utf-8"), replace(
        candidate, end=candidate.end + shift, initializer=(start, end + shift),
        text=data[candidate.start:candidate.end + shift].decode("utf-8", "replace"),
    )


def remove_stranded_bindings(
    before: str,
    after: str,
    language: str,
    *,
    include_methods: bool = False,
    path: str | None = None,
    root: str | None = None,
) -> tuple[str, list[Candidate]]:
    """Delete or neutralise the bindings this fold stranded.

    Returns the new source and a record per binding acted on, so the pull
    request can name each one — the changes are sound by construction, but the
    code was the customer's.

    A binding qualifies only if it was referenced in ``before`` and is
    referenced nowhere in ``after``. For an IMPORT that count is file-wide
    (``_references_excluding_own_declaration`` — imports self-exclude from
    their own declaration structurally, via ``_inside_import``). For a
    VARIABLE the count is scoped to its one matched enclosing function
    (``_matching_scope`` + ``_references_in_scope``): a name is not a
    binding, so two functions' own same-named locals must never be
    conflated, and a candidate whose scope cannot be matched unambiguously
    between ``before`` and ``current`` — anonymous, ambiguous, or simply
    absent — is left alone rather than guessed at. That is the entire safety
    argument: it excludes the customer's pre-existing unused bindings, and it
    makes a wrong guess (of a name OR of a scope) a missed tidy rather than a
    broken build.

    Iterated to a fixpoint because the two analyses feed each other — deleting
    a stranded variable can strand the import of its type, which no single pass
    over either would catch. Each round re-derives candidates from ``current``
    and stops at the first successful edit, because byte offsets in the
    remaining candidates go stale the moment the source changes. A round IS an
    edit, therefore, and the budget is one round per binding this file could
    possibly lose plus one to observe the fixpoint — measured from the file,
    never a constant. A constant is what this had (ten), and a file with
    eleven stranded imports kept the eleventh: in Go that is a compile error,
    so the pull request did not build, and the pass returned as though it had
    finished.

    ``path`` and ``root`` — the file's own path and the checkout it lives in
    — let a plain Dart import be judged by the library it names (see
    :func:`_dart_import_candidates`). Without them such an import is never a
    candidate, which is the conservative reading. In the TS family they let a
    stranded statement of a module whose load is provably inert be deleted
    rather than kept as a bare import, a ``require("./m");`` or an
    ``import x = require("./m")`` (see :mod:`flag_cleanup.inert_load` and
    ``_inert_require``); without them it is always kept.

    PRIVATE METHODS are offered only with ``include_methods``, and the
    transform asks for them in a SECOND call, after the keyless-wrapper
    close-out rather than beside the first, because deleting a wrapper can
    strand a private helper only it called. Offered after variables and before
    imports: deleting a method can strand the import of a type only it used.

    VARIABLES ARE OFFERED BEFORE IMPORTS, and that order is load-bearing in
    one direction only. It is the cheaper order anyway — the feeding runs
    one way, since deleting a variable can strand the import it read while
    deleting an import can strand no variable (``_references_in_scope``
    already ignores every leaf inside an import). What makes it necessary is
    that a TS/JS file's top-level bindings are private BECAUSE it is a
    module, and the thing that proves it is a module can be an import THIS
    PASS DELETES. Imports-first, a file whose only `import` and whose only
    top-level `const` were both stranded lost the import in the first round
    and then read as a plain script — so the `const` stopped being a
    candidate at all and shipped as the `no-unused-vars` error this pass
    exists to prevent. Variables-first cannot reach that state: no import is
    touched in a round where any variable is still actionable, and an
    import-only round changes no variable's reference count, so by the time
    the last import goes there is nothing left for it to strand.

    The bound cannot be reached. One edit deletes or neutralises exactly one
    binding and creates none, so the candidate set strictly shrinks and the
    pass converges in at most as many rounds as it had candidates to begin
    with. Exhausting it means this module is not converging — a bug here, not
    a property of the customer's file — so it raises rather than handing back
    a half-cleaned file, which every layer above cannot tell from a finished
    one.
    """
    if language not in SUPPORTED:
        return after, []
    dropped: list[Candidate] = []
    if language == "go":
        after, dropped = _drop_closure_discards(before, after)
    methods = _method_candidates if include_methods else (lambda _s, _l: [])
    resolve = (
        # The whole checkout, not the directory a run was scoped to: a
        # `package:` import resolves through the nearest `pubspec.yaml`, which
        # can sit above that directory.
        dart_namespace.resolver(path, source_index.checkout_root(root))
        if language == "dart" and path is not None and root is not None
        else None
    )
    inert = (
        lru_cache(maxsize=None)(partial(inert_load.is_inert, path, repo_dir=root))
        if language in {"ts", "tsx", "js"} and path is not None and root is not None
        else None
    )
    covered = (
        inert_load.coverage(path, root)
        if language in {"ts", "tsx", "js"} and path is not None and root is not None
        else None
    )
    configured = (
        lru_cache(maxsize=None)(partial(cross_file_ts.jsx_factories, path, root))
        if language in {"ts", "tsx", "js"} and path is not None and root is not None
        else None
    )
    automatic = (
        lru_cache(maxsize=None)(partial(cross_file_ts.jsx_automatic, path, root))
        if language in {"ts", "tsx", "js"} and path is not None and root is not None
        else None
    )
    # A comment is not a use to `no-unused-vars` or `noUnusedLocals`, in any
    # TypeScript-family file: only what `_prose_only` proves is prose stops
    # counting, so a JSDoc type or a Flow comment still keeps its import.
    prose_blind = language in _PROSE_BLIND_LANGUAGES
    blind = (
        (_PROSE_BLIND.get() or {}).get(str(Path(path).resolve()), frozenset())
        if language in _PROSE_BLIND_LANGUAGES and path is not None
        else frozenset()
    )
    # The rewire API reads a module's top-level binding by name from another
    # file, so this file's count no longer proves one unused.
    reflected = (
        language in _TS_MODULE_LANGUAGES
        and root is not None
        and cross_file_ts.module_scope_reflection(root)
    )
    removed: list[Candidate] = []
    facts: dict = {}
    current = after
    original = _parse(before, language)
    budget = (
        len(_import_candidates(after, language, original, resolve, guarded=False))
        + len(_variable_candidates(after, language))
        + len(methods(after, language))
        + 1
    )
    for _ in range(budget):
        acted = False
        deferred: Candidate | None = None
        for candidate in (
            _variable_candidates(current, language)
            + methods(current, language)
            + _import_candidates(
                current,
                language,
                original,
                resolve,
                configured=configured,
                automatic=automatic,
                key_constants=blind,
            )
        ):
            if candidate.kind in ("private method", "local function"):
                before_count = _method_references(before, candidate.name, language)
                current_count = _method_references(current, candidate.name, language)
                if not before_count or current_count != 0:
                    continue
                if language == "csharp" and _csharp_method_strands_a_field(current, candidate):
                    continue
                current = _delete_method(current, candidate)
                removed.append(candidate)
                acted = True
                break
            if (
                reflected
                and candidate.kind == "variable"
                and _declared_at_top_level(current, candidate, language)
            ):
                continue
            if (
                candidate.kind == "variable"
                and language in _TS_MODULE_LANGUAGES
                and _read_without_a_spelling(current, candidate, language, configured, automatic, facts)
            ):
                continue
            if candidate.kind == "import" and (
                spans := _python_import_scopes(before, current, candidate, language)
            ) is not None:
                before_span, current_span = spans
                before_count = sum(
                    _references_in_scope(before, name, language, *before_span)
                    for name in candidate.names or (candidate.name,)
                )
                current_count = sum(
                    _references_in_scope(current, name, language, *current_span)
                    for name in candidate.names or (candidate.name,)
                )
            elif candidate.kind == "import":
                before_count = _import_references(
                    before, candidate, language, blind, prose_blind
                )
                current_count = _import_references(
                    current, candidate, language, blind, prose_blind
                )
            else:
                if not _bound_name_occurs_once_in_own_span(
                    candidate, current, language
                ):
                    continue
                scopes = _matching_scope(before, current, candidate, language)
                if scopes is None:
                    continue
                before_span, current_span = scopes
                before_count = _references_in_scope(
                    before, candidate.name, language, *before_span
                )
                current_count = _references_in_scope(
                    current, candidate.name, language, *current_span
                )
            if before_count == 0:
                continue
            if current_count != 0:
                continue
            if candidate.siblings and any(
                _references_in_scope(current, sibling, language, *current_span)
                for sibling in candidate.siblings
            ):
                continue
            if candidate.loads is not None and inert is not None:
                if inert(candidate.loads) or covered(
                    current, (candidate.start, candidate.end), candidate.loads
                ):
                    # The bare import would keep a load that does nothing, or
                    # one another import of this file already makes.
                    candidate = replace(candidate, replacement=None, loads=None)
                elif inert_load.released(path, candidate.loads):
                    # A read-only hook of this package was its last use, and
                    # the hook only runs where the package is loaded anyway.
                    candidate = replace(candidate, replacement=None, loads=None)
                elif inert_load.declared(candidate.loads):
                    # The customer says this load does nothing.
                    candidate = replace(
                        candidate, replacement=None, loads=None, declared=candidate.loads
                    )
            if inert is not None:
                specifier = _inert_require(current, candidate, language)
                if specifier is not None and not inert(specifier) and inert_load.declared(specifier):
                    candidate = replace(candidate, declared=specifier)
                if specifier is not None and (
                    inert(specifier)
                    or candidate.declared is not None
                    or _required_again(current, candidate, language, specifier)
                ):
                    # So would the `require("./m");` discard. Without an
                    # initializer the declaration reads as inert, and `_apply`
                    # deletes it. Not yet, though: a `require` call is what
                    # makes a script's top-level bindings private
                    # (`_top_level_bindings_are_private`), so deleting it while
                    # a sibling is still stranded would strand that sibling for
                    # good. It waits until nothing else acts this round.
                    deferred = deferred or candidate
                    continue
            if (
                candidate.kind == "import"
                and candidate.replacement is None
                and _deletes_last_module_marker(current, candidate, language)
            ):
                candidate = replace(candidate, replacement=MODULE_MARKER)
            source = current
            if language == "csharp" and candidate.kind == "variable" and candidate.initializer is not None and path is not None:
                source, candidate = _without_written_casts(before, before_span, current, current_span, candidate, path)
            updated = _apply(source, candidate, language)
            if updated is None and language == "python" and candidate.kind == "variable":
                marked = _python_marked_local(current, candidate)
                if marked is not None:
                    candidate = marked
                    updated = _apply(current, candidate, language)
            if updated is None or updated == source:
                continue
            kept = _kept_require(current, candidate, language)
            current = updated
            removed.append(
                candidate if kept is None else replace(candidate, replacement=kept)
            )
            acted = True
            break
        if not acted and deferred is not None:
            # The discard is the fallback should the deletion be refused.
            for attempt in (replace(deferred, initializer=None), deferred):
                updated = _apply(current, attempt, language)
                if updated is not None and updated != current:
                    kept = _kept_require(current, attempt, language)
                    current = updated
                    removed.append(
                        attempt if kept is None else replace(attempt, replacement=kept)
                    )
                    acted = True
                    break
        if not acted:
            break
    else:
        raise RuntimeError(
            "the stranded-binding pass did not reach a fixpoint in "
            f"{budget} rounds over one {language} file, which is one round "
            "per binding it could lose plus one. Each round removes a "
            "binding and adds none, so this cannot happen unless this pass "
            "is looping; refusing rather than returning a file that is only "
            "part-cleaned"
        )
    return current, [*dropped, *removed]
