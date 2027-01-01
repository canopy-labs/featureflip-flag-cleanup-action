"""The post-transform syntax gate (Gate 1), for every supported language.

This is the single entry point the runner calls. TypeScript keeps its own
implementation in :mod:`flag_cleanup.ts_syntax` — four checks, each added after
a real escape — and everything else is handled here.

Why the other languages need FEWER checks, and why that is a finding rather
than a shortcut
---------------------------------------------------------------------------
M2's checks 2-4 were not general truths about rewriting code; each was a
TypeScript hazard:

* **Check 4, ASI fusion**, is the sharpest example. Deleting the statement
  between ``const run = pick()`` and ``(run)()`` fuses them into one call in
  JavaScript, because ASI only inserts a semicolon when the next line *cannot*
  continue the expression. Every other language here terminates a statement on
  the newline itself (Go, Swift, Kotlin) or on the indentation (Python), so the
  survivors cannot merge. **Measured**, not assumed: parsing exactly that pair
  with each grammar yields two statements everywhere except TypeScript, which
  yields one.
* **Check 3, stranded keywords**, generalises and is kept — it is the differential
  form of "a deletion left a keyword where an expression is now read".
* **Check 2, reserved words in binding positions**, was driven by TypeScript's
  const-propagation rules, which only exist for TypeScript. The generalisation
  that survives is check 3.

So the gate below is: **a differential parse-error count** (the universal one)
plus **a differential stranded-keyword count**. Both compare against the input's
own parse, so a file that was already unusual stays eligible and only a NEW
breakage is refused.

Python needs two checks the others do not
-----------------------------------------
Both exist because Python's block structure is *whitespace*, and the transform
engine cannot re-indent (see the header of ``rules/python.toml``).

* **A native ``compile``**, because tree-sitter is not a sufficient gate for
  this language. Measured: tree-sitter-python reports **no ERROR node** for a
  line that is over-indented, for a line dedented out of its function, or for
  a ``def`` left with no body at all — every one of which CPython rejects
  outright. Those are exactly the three ways a bad Python rewrite fails, so the
  universal check above is blind to the whole failure class. ``compile`` is
  the real CPython front end and costs nothing to reach. It stays *differential*
  like everything else here, which also makes it degrade safely: a file using
  syntax this interpreter does not know fails both parses and is judged on the
  rest.
* **A differential count of boolean-literal conditions**, because for Python a
  rule set can legitimately decline to fold. A multi-statement ``if True:``
  body and an ``elif True:`` are both left standing by ``rules/python.toml``,
  and shipping those as a "flag removal" is the half-finished cleanup that
  looks deliberate — the flag key is gone, so nothing else in this tool would
  ever notice. Turning it into a refusal is what makes "no diff or a complete
  diff" true for a language whose fold is partial.

Go needs one the others do not
------------------------------
* **A differential count of ``if`` initializers.** ``if v := prime(); cond {…}``
  runs ``prime()`` whatever the condition is, so folding that ``if`` away
  destroys a side effect and unbinds ``v``. Two separate rewrites got there —
  one of ours and one of the engine's built-ins — and the built-in's output
  COMPILES when nothing else referenced ``v``, which is the failure class with
  no other net. See :func:`_lost_side_effects`.

Java and Go need one that C# gets from its grammar for free
-----------------------------------------------------------
* **A differential count of boolean literals ALONE in statement position.**
  Replacing a read that was called for its own sake — ``verify(client)
  .boolVariation("KEY", ctx, false);`` in a Mockito test, or a bare warm-up
  call — leaves ``true;`` behind, and that is not a statement in either
  language: javac rejects it under JLS 14.8 and Go rejects it as
  ``true (untyped bool constant) is not used``. Both were measured, and so was
  the reason nothing caught it: **tree-sitter parses ``true;`` as a perfectly
  ordinary ``(expression_statement (true))`` with no ERROR node**, so the
  engine's own self-check passes it and the differential error count does not
  move. C# is immune by accident of ITS grammar — the same shape is an ERROR
  there, so the engine aborts before Gate 1 is reached — which is exactly why
  the hazard was invisible: the one language with a fixture for it is the one
  language that could not exhibit it. See :func:`_literal_statements`.

None of this makes bad output impossible. It asks whether the result still
parses as intended, and a wrong rewrite can pass that. It is a net, not a proof
— exactly as in :mod:`flag_cleanup.ts_syntax`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
import bisect
import difflib
import os
import re
import sys
import warnings

import tree_sitter_c_sharp
import tree_sitter_dart
import tree_sitter_embedded_template
import tree_sitter_go
import tree_sitter_java
import tree_sitter_kotlin
import tree_sitter_php
import tree_sitter_python
import tree_sitter_ruby
import tree_sitter_swift
from tree_sitter import Language, Node, Parser

from flag_cleanup import blade_code, key_const, kotlin_when_arms, ts_dead_code, ts_hoisted_names, ts_switch_arms, ts_syntax
from flag_cleanup.key_const_visibility import VisibleKeyConst, visible_key_consts

#: Languages :mod:`flag_cleanup.ts_syntax` owns outright. `js` is here rather
#: than in `_PROFILES` below because it needs the WHOLE ts_syntax machinery —
#: the ASI-fusion check and the Gate 2 const path are as load-bearing for
#: JavaScript as for TypeScript (semicolon-free JS is if anything more common).
#: A `_PROFILES` row would have given it the generic checks and silently
#: dropped both.
_TS_LANGUAGES = frozenset({"ts", "tsx", "js"})


@dataclass(frozen=True)
class _Profile:
    """Per-language knobs for the checks below.

    ``identifier_nodes`` are the node types a bare name parses as, which is
    where a stranded keyword surfaces. ``keywords`` is deliberately a SMALL,
    conservative set: it costs nothing to omit a word (the check simply catches
    less) and a false entry would refuse valid rewrites, so only words that can
    never name a value are listed. The booleans this tool emits are present for
    every language whose grammar gives them their own node type, since emitting
    one into a binding position is the failure this check exists to see — the
    Kotlin profile is the documented exception, and says why.
    """

    grammar: object
    identifier_nodes: frozenset[str]
    keywords: frozenset[str]
    #: ``(node type, field name)`` pairs whose field holding a boolean literal
    #: means the rewrite left something behind that must not ship. Empty for
    #: Java, which leans on Piranha's built-in cleanup — it folds the
    #: condition AND inlines a local bound to the read, so a count there would
    #: only ever be zero. Populated for Kotlin and Swift, whose built-ins leave
    #: a literal `if` standing when its surviving branch declares a name (see
    #: their profiles). Populated for Python, where declining to fold is a
    #: designed-in outcome rather than a bug (see the module docstring), for
    #: PHP, and for Go — whose two entries are deliberately different kinds and
    #: say so at the profile.
    literal_residues: tuple[tuple[str, str], ...] = ()
    #: Node types whose CONDITION is their first named child, with no field
    #: name to ask for: what ``literal_residues`` would say if the grammar gave
    #: the condition one. Counted the same way, through the same wrappers.
    unfielded_literal_residues: frozenset[str] = frozenset()
    #: Node types this grammar spells a boolean literal as, when they are not
    #: the usual ``true``/``false``. PHP is the one language here that gives
    #: both values a single ``boolean`` node type, which is why the residue
    #: check could not see PHP at all before it was made to ask the profile.
    boolean_nodes: frozenset[str] = frozenset()
    #: Identifier TEXTS that are boolean literals, for the one grammar that
    #: gives a literal no node type of its own: Kotlin's wheel grammar parses
    #: `true` as a plain ``identifier``, so a node-type test cannot tell it from
    #: any name. Safe only because ``true``/``false`` are hard keywords there,
    #: which cannot name anything.
    boolean_texts: frozenset[bytes] = frozenset()
    #: Node types :func:`_literal_residues` descends THROUGH when looking for a
    #: literal in a field. Each wraps an expression without changing what it
    #: evaluates to, so a literal underneath one is still a literal in that
    #: position — PHP parenthesises every condition, and Go wraps a `case`
    #: value in a list. Kept per-language rather than global because
    #: "transparent" is a claim about a specific grammar, and a wrong entry
    #: here would make the check refuse valid rewrites.
    transparent_nodes: frozenset[str] = frozenset()
    #: ``(node type, field name)`` pairs that a rewrite must never make FEWER
    #: of. For a construct whose field carries a side effect, deleting or
    #: folding the construct destroys it, and no rewrite this tool performs can
    #: legitimately do that. Populated for Go's ``if`` initializer — see
    #: :func:`_lost_side_effects`.
    preserved_fields: tuple[tuple[str, str], ...] = ()
    #: Whether a real parser for this language is available in-process, giving
    #: an exact answer where tree-sitter gives a permissive one.
    native_parser: bool = False
    #: Whether a statement this rewrite made UNREACHABLE is a compile error in
    #: this language. Java and Dart — but this flag is not the whole answer, and
    #: reading it as one is how #2807 happened: the TypeScript family is on the
    #: same side of the line and has no profile row to carry it, so it is
    #: admitted by :func:`_unreachable_dialect` directly. That function is the
    #: single decision point; ask it, not this field. See
    #: :func:`_unreachable_statements` for why the languages that merely
    #: tolerate the shape are deliberately excluded.
    unreachable_is_fatal: bool = False
    #: Whether a boolean literal ALONE in statement position is a compile error
    #: in this language. Java and Go only, both measured against the real
    #: toolchain — see :func:`_literal_statements`. Off everywhere else because
    #: the shape is genuinely legal there (PHP and Ruby run it as a no-op,
    #: verified with `php -l`), or because the grammar rejects it outright so
    #: the engine aborts first (C#).
    literal_statement_is_fatal: bool = False
    #: Whether comparing a boolean literal against ``null`` is a compile error
    #: in this language. Java only, measured — see
    #: :func:`_null_literal_comparisons` for the shape that produces one.
    null_comparison_is_fatal: bool = False
    #: Whether a file this grammar cannot fully parse should be SKIPPED rather
    #: than handed to the engine. Dart only — see :func:`source_is_unreadable`
    #: for the defect and the measurement. Off everywhere else, and it must stay
    #: off for the TS family in particular: a pre-existing ERROR node is
    #: ordinary there (that is the whole reason Gate 1 is differential), so
    #: turning this on would refuse to clean a large slice of real repositories.
    unreadable_source_is_skipped: bool = False
    #: For a TEMPLATE language, the profile key whose checks judge the HOST
    #: code inside the tags — applied to a derived code view rather than to the
    #: file's own bytes. See :func:`_code_view`. ``erb`` and ``blade``.
    #:
    #: Naming ANOTHER PROFILE rather than carrying a second grammar field is
    #: the whole point: it makes "ERB is judged as Ruby" true by construction,
    #: inheriting Ruby's tuned keyword set and its ``("when", "pattern")``
    #: residue entry rather than duplicating either. A duplicate of the second
    #: would re-open #2692's permanent-half-cleanup class the first time the
    #: two copies drifted.
    code_view: str | None = None


_PROFILES: dict[str, _Profile] = {
    "java": _Profile(
        tree_sitter_java.language,
        frozenset({"identifier", "type_identifier"}),
        frozenset({"true", "false", "null", "class", "return", "if", "else", "void",
                   "new", "this", "super", "static", "final", "import", "package"}),
        # Java is the language this check was BUILT for — code this tool made
        # unreachable is a compile error here (JLS 14.21), not a warning. It is
        # no longer the only one: Dart's profile carries the flag too, and the
        # TypeScript family is admitted without a profile row. See
        # `_unreachable_dialect` for the set and `_unreachable_statements` for
        # the shape.
        unreachable_is_fatal=True,
        # `true;` is not a statement in Java — JLS 14.8 admits only an
        # assignment, a pre/post increment or decrement, a method invocation
        # and an instance creation. A read called for its own sake reduces to
        # exactly that, and `verify(client).boolVariation("KEY", ctx, false);`
        # is the idiomatic way to write one.
        literal_statement_is_fatal=True,
        # `true != null` is `error: bad operand types` — a primitive against
        # `<null>`. Reached by inlining a BOXED `Boolean` binding that its own
        # null-guard tests, which is the ordinary reason to write the boxed
        # type at all. See `_null_literal_comparisons`.
        null_comparison_is_fatal=True,
        # Consumed ONLY by the null-comparison check above: Java sets no
        # `literal_residues`, which is the other reader of this field. It is
        # here so a parenthesised operand — `(true) != null`, which `javac`
        # rejects identically — cannot slip past by being wrapped.
        transparent_nodes=frozenset({"parenthesized_expression"}),
    ),
    "go": _Profile(
        tree_sitter_go.language,
        frozenset({"identifier", "field_identifier", "type_identifier", "package_identifier"}),
        frozenset({"true", "false", "nil", "func", "return", "if", "else", "range",
                   "package", "import", "var", "const", "type", "struct", "chan"}),
        # Go's `if` may carry an initializer — `if v, err := load(); cond {…}` —
        # which RUNS WHATEVER THE CONDITION IS. Folding or deleting that `if`
        # therefore destroys a side effect and unbinds names the rest of the
        # function uses, and there is no rewrite that keeps it. Both ways of
        # getting there produced broken Go: our own `delete_trailing_else_if_false`
        # rebuilt the statement without it, and Piranha's built-in deletion took
        # the whole thing. The first does not compile (loud); the SECOND does —
        # `if v := prime(); <read> {…}` simply loses the `prime()` call, which is
        # the compiles-and-is-wrong class this gate exists for.
        preserved_fields=(("if_statement", "initializer"),),
        # A tagless `switch { case <read>: … }` is Go's idiomatic multi-way
        # guard, and the built-ins fold the `if` family only: measured, the
        # read becomes `case false:` and nothing else moves, so the dead arm
        # stays with the flag key gone from the file.
        #
        # This used to refuse the shape outright. The engine's Go cascade folds
        # it now, so what survives to be counted here is only what the engine
        # DECLINES — a `fallthrough` or a labeled `break`/`continue`/`goto`
        # anywhere in the switch, a `break` or a declaration in a body about to
        # be spliced out of it, an initializer whose bindings the arms use, or
        # a `default:` above the flag's arm. Each of those is a shape
        # with no correct local edit, so this stays the backstop that turns them
        # into a refusal rather than a permanent residue. Narrowed in scope, not
        # weakened: deleting this entry would ship those four silently.
        #
        # A TAGGED `switch enabled { case true: … }` is ordinary customer code
        # this tool never creates, and the differential comparison is what
        # keeps it eligible: the count has to RISE for the rewrite to be
        # refused.
        #
        # The second entry is a different animal from every other row in this
        # table, and the distinction is worth keeping: the others catch a fold
        # that STOPPED SHORT, while this one catches a fold that finished and
        # produced source `go build` rejects. It shares the mechanism because
        # the shape is identical — a field of a node holding a boolean literal
        # — not because the failure is.
        #
        # `m.EXPECT().BoolVariation("k", ctx, false).Return(true)` is gomock's
        # entire surface, and the read inside it is an ordinary call
        # expression: nothing in the syntax marks the chain as a stub rather
        # than a real read, so the read folds and the receiver becomes a
        # literal. `true.Return undefined (type untyped bool has no field or
        # method Return)`, measured with `go build`.
        #
        # Safe as a residue precisely because Go's `bool` is a builtin with no
        # method set and no way to acquire one, so `true.X` is broken Go BY
        # CONSTRUCTION — there is no legitimate rewrite, and no legitimate
        # customer source, that produces one. That is what makes this a
        # structural tell rather than a guess, and it is also why it stays
        # Go-only: `false.ToString()` is ordinary C#, Kotlin and Dart both give
        # `Boolean` real members, and NSubstitute's `Returns` is an extension
        # method on `T` so C#'s identical-looking `false.Returns(true)` may
        # even compile. See the README's mocking-DSL gap for the languages
        # where the same fold is silent instead.
        #
        # The third entry is a read in the switch's SUBJECT. `switch <read> {`
        # folds to `switch true {` and every arm is left comparing against the
        # literal: correct, but the dead arms stay with the flag key gone.
        literal_residues=(
            ("expression_case", "value"),
            ("selector_expression", "operand"),
            ("expression_switch_statement", "value"),
        ),
        # `case false:` holds its value in an `expression_list`, which is
        # transparent only when it has exactly one child — `case a, b:` is a
        # genuine list and `_through_wrappers` deliberately leaves it alone.
        #
        # `parenthesized_expression` is here for the selector entry above, for
        # the same reason Java carries it: a customer who wrote
        # `(c.BoolVariation(…)).Return(true)` gets `(true).Return(true)`, which
        # `go build` rejects identically, and an operand that slipped past by
        # being wrapped would be the one shape this check could not see.
        transparent_nodes=frozenset({"expression_list", "parenthesized_expression"}),
        # Go rejects an unused constant expression outright: a bare `true`
        # where a call used to be is `true (untyped bool constant) is not
        # used`, measured with `go build`. Same shape and same reasoning as
        # Java's above, from a compiler that is stricter still — Go will not
        # even let the value be discarded.
        literal_statement_is_fatal=True,
    ),
    "swift": _Profile(
        tree_sitter_swift.language,
        frozenset({"simple_identifier", "type_identifier"}),
        frozenset({"true", "false", "nil", "func", "return", "if", "else", "let",
                   "var", "class", "struct", "guard", "import", "self"}),
        # A folded `if` whose surviving branch DECLARES a name is left standing
        # as `if true { … }` by the engine: splicing it would put the name in
        # the enclosing scope, where it can collide with one declared there,
        # and Swift has no bare block to keep it in. Correct and compiling, but
        # the flag key is gone from the file, so nothing could ever revisit it —
        # refused here instead. `while` is absent for the reason Python gives:
        # a `while true` loop is shipped as a documented residue. A `switch`
        # whose subject was the read is left as `switch true`, every arm
        # comparing against the literal.
        #
        # A ternary joined with engine 0.70.0. The grammar reads a trailing
        # closure after the last arm (`<read> ? xs.first : xs.last { … }`) as a
        # call of the whole ternary, where swiftc hangs it on `xs.last`, so the
        # engine withholds that fold and leaves `true ? xs.first : …`.
        literal_residues=(
            ("if_statement", "condition"),
            ("guard_statement", "condition"),
            ("switch_statement", "expr"),
            ("ternary_expression", "condition"),
        ),
        boolean_nodes=frozenset({"boolean_literal"}),
    ),
    "kt": _Profile(
        tree_sitter_kotlin.language,
        # `identifier`. TWO Kotlin grammars are in play in this tool — the
        # engine's bundled one (`rules/kt.toml` queries it) and the wheel one
        # parsed with here (`tree-sitter-kotlin`, a third, independent
        # package — see `kotlin_sentinel`'s module docstring). Before the
        # 0.5.0 engine bump they used DIFFERENT names for this node
        # (`simple_identifier` bundled vs `identifier` wheel); naming the
        # bundled one here made `_stranded_keywords` match nothing at all, so
        # the check was DEAD for Kotlin: it returned 0 for a rewrite that
        # stranded a `val`, where the Java profile returns 1. Since 0.5.0
        # (tree-sitter-kotlin-ng) both grammars happen to agree on
        # `identifier` — coincidence, not a guarantee that holds across a
        # future bump of either grammar independently, so keep verifying this
        # against the WHEEL grammar specifically (`tree_sitter_kotlin`, this
        # profile's own parser) rather than assuming it tracks the engine's.
        frozenset({"identifier"}),
        # `true`/`false` are deliberately ABSENT, and this is the one profile
        # they are absent from. In this grammar a boolean literal parses as a
        # plain `identifier` (`val x = false` -> identifier 'false'), so listing
        # them would count every legitimate literal this tool emits and refuse
        # every Kotlin rewrite. That also makes the check thinner here than
        # elsewhere: it can no longer see a boolean landing in a binding
        # position. The differential ERROR count carries that weight instead —
        # measured, the stranded-`val` case this grammar rejects outright.
        # `null` also parses as an `identifier` here (`x != null` ->
        # identifier 'null'), so it is listed but not counted as an operand of
        # `==` or `!=` (`_kotlin_null_compared`): the receiver test an
        # optional-chained read folds to (`x?.read("k") == true` -> `x != null`).
        # Anywhere else a new `null` identifier is still a stranded keyword.
        frozenset({"fun", "return", "if", "else", "val", "null",
                   "var", "class", "object", "import", "package", "this", "when"}),
        # Swift's residue, for Swift's reason: a folded `if` whose surviving
        # branch declares a name is left standing as `if (true) { … }`, because
        # Kotlin has no bare block to keep the declaration's scope in. Matched by
        # TEXT through `boolean_texts`, since this grammar parses the literal as
        # an `identifier`.
        literal_residues=(("if_expression", "condition"),),
        boolean_texts=frozenset({b"true", b"false"}),
    ),
    "python": _Profile(
        tree_sitter_python.language,
        frozenset({"identifier"}),
        frozenset({"True", "False", "None", "def", "class", "return", "if", "else",
                   "elif", "import", "from", "pass", "lambda", "while", "for"}),
        # Two residues, both of which this tool's Python rules can really
        # leave: a condition it declined to fold, and a name bound to the
        # literal that `python_fold` declined to inline. Neither survives the
        # common case any more — the engine's folds and the inliner finish
        # both — but the gate is what makes DECLINING safe, so it stays exactly
        # as strict.
        # `python_fold.inline_literal_bindings` refuses a binding it cannot
        # prove is a function-local (module-level and class-body ones are
        # public API, a second binder may shadow it), and this is what turns
        # that refusal into a rolled-back transform instead of a half-done file.
        #
        # `while` is deliberately absent from the condition half: `while True:`
        # is an ordinary Python idiom and this tool never creates one — a flag
        # read is not a loop condition it can reach — so counting it would
        # refuse files for something that was always there. Everything here is
        # differential anyway, but a check that can only ever fire on the
        # customer's own code is noise.
        #
        # `pair` (a dict value) is absent for the opposite reason: `{"k": True}`
        # is a COMPLETE fold, not a half-finished one. There is nothing further
        # to clean once the read becomes a constant in that position. An
        # assignment to a SUBSCRIPT (`context["k"] = True`) is the same thing
        # written as a statement, and is skipped by `_literal_residues` for
        # that reason; one to a name or an attribute (`self.k = True`) is a
        # binding whose readers still test it, and still counts.
        #
        # `match <read>:` folds to `match True:`, every `case` left comparing
        # against the literal: the same stopped fold, spelled as a match.
        literal_residues=(
            ("if_statement", "condition"),
            ("elif_clause", "condition"),
            ("assignment", "right"),
            ("augmented_assignment", "right"),
            ("named_expression", "value"),
            ("match_statement", "subject"),
        ),
        native_parser=True,
    ),
    "php": _Profile(
        # The HTML-aware grammar, matching the engine's `LANGUAGE_PHP`. Gate 1
        # must see the same node shapes the engine rewrites against, and
        # `language_php_only` refuses the markup a `.phtml` template is made of.
        tree_sitter_php.language_php,
        # A bare name is `name`; a variable is `variable_name` (which wraps its
        # own `name` child). Both are collected — `variable_name` because a
        # deletion that strands `$false` should be seen, `name` because that is
        # what a stranded function or constant reference parses as.
        frozenset({"name", "variable_name"}),
        # PHP keywords are case-insensitive, so these are matched by the
        # generic check against lowercased text. `true`/`false`/`null` are here
        # even though this grammar gives them their own node types
        # (`boolean`/`null`) rather than parsing them as identifiers — the
        # check costs nothing when they never appear as `name`, and a grammar
        # bump that changed that would be caught rather than missed.
        frozenset({"true", "false", "null", "function", "return", "if", "else",
                   "elseif", "class", "new", "echo", "require", "include",
                   "namespace", "use"}),
        # THE ALTERNATIVE SYNTAX is why PHP needs this after all. The earlier
        # measurement here looked only at braced code, where the built-ins
        # always finish the fold, and concluded the check had nothing to see.
        # A `.phtml` template does not use braces:
        #
        #     <?php if ($c->boolVariation('KEY', $ctx, false)): ?>
        #       <p>legacy</p>
        #     <?php else: ?>
        #       <p>modern</p>
        #     <?php endif; ?>
        #
        # folds the READ and stops — measured — leaving `if (false):` with both
        # arms of markup standing. So the single most common shape in the one
        # extension `.phtml` exists for was producing a permanent half-cleanup:
        # correct output, dead branch kept, and the flag key GONE, so no later
        # run would ever look again.
        #
        # `match_conditional_expression` is the same failure in an expression:
        # `false => 10,` stays as a dead arm.
        #
        # **`flag_cleanup.php_fold` now FINISHES the two `if`-shaped residues
        # (#2693), and this table is unchanged and still strict.** It runs
        # before this gate and only where it can produce a complete rewrite; a
        # shape it declines — a braceless body, a chain mixing body spellings,
        # the `match` arm — still lands here and still refuses. Same
        # relationship the engine's Python folds have with the entries above: the
        # fold is what makes the shapes rare, the gate is what makes declining
        # them safe. Do not relax the table because the fold covers a case; the
        # fold's coverage is measured per shape and the gate's is not.
        literal_residues=(
            ("if_statement", "condition"),
            ("else_if_clause", "condition"),
            ("match_conditional_expression", "conditional_expressions"),
            # `switch (true) { case <read>: … }` is PHP's multi-way guard, the
            # same construct as Go's tagless switch and Ruby's subject-less
            # `case`. This entry was missing, so the read left as `case false:`
            # SHIPPED rather than being refused — with the flag key already gone
            # from the file, nothing could revisit it (#2692). `php_fold` folds
            # the shape now, so what reaches here is only what that module
            # declines: an implicit fall-through into the dead arm, an arm
            # ending in `throw`/`die()` (indistinguishable from an assignment in
            # this grammar), the `switch (…): … endswitch;` alternative syntax,
            # or a `default:` above the flag's arm.
            ("case_statement", "value"),
            # A `match` on the read is folded to the arm the value selects,
            # except when that arm lists another condition before the literal
            # (`audit(), true => …`): choosing it would skip the call. The
            # engine leaves `match (true)` with every arm standing. A
            # `match (true)` the customer wrote is counted on both sides of
            # the rewrite, so it never trips this.
            ("match_expression", "condition"),
        ),
        # This grammar gives BOTH values one `boolean` node type, and wraps
        # every condition in `parenthesized_expression` — a `match` arm's
        # condition in a `match_condition_list` besides.
        boolean_nodes=frozenset({"boolean"}),
        transparent_nodes=frozenset({"parenthesized_expression", "match_condition_list"}),
        # Unreachable code after a folded if/else is not fatal in PHP — there is
        # no compile step to reject it, and no gate in the standard PHP toolchain
        # that fails on it — so `unreachable_is_fatal` stays off, as it does
        # everywhere except Java, Dart and the TypeScript family. See
        # `_unreachable_dialect` for the current set; it is the one place that
        # decides, so an enumeration written out here can only ever go stale.
        #
        # `literal_statement_is_fatal` stays off too, and that is measured
        # rather than assumed: `true;` is a legal no-op statement in PHP
        # (`php -l` accepts it and it runs), unlike Java and Go.
    ),
    "dart": _Profile(
        # PyPI's 0.1.0 — NOT the 0.2.0 the engine bundles and rewrites against.
        # This is the one place in this tool where Gate 1 and the engine parse
        # with genuinely different grammars rather than two builds of one, and
        # the reasoning for why it is nevertheless sound is in CLAUDE.md; the
        # short version is that Gate 1 asks only two questions of a tree (did
        # the error count rise, did a keyword end up in a name position) and
        # both were measured to behave on 0.1.0.
        tree_sitter_dart.language,
        # Both occur: a value name is `identifier`, a type name is
        # `type_identifier`.
        frozenset({"identifier", "type_identifier"}),
        # `true`/`false`/`null` get their own node types inside a function body
        # (`true`, `false`, `null_literal`), so listing them costs nothing and
        # would catch a grammar bump that reclassified them — the same reasoning
        # the `php` and `ruby` profiles record. Measured rather than assumed:
        # every one of these parses as a plain `identifier` after a dot
        # (`x.class`, `x.late`), which is FINE, because the check is
        # differential and fires only on an increase.
        frozenset({"true", "false", "null", "class", "return", "if", "else",
                   "void", "new", "this", "super", "static", "final", "const",
                   "import", "late", "required"}),
        # One `literal_residues` row, and not for a condition: the engine's
        # Dart cascade folds the condition AND inlines a local bound to the
        # read, so a condition row could only ever count zero. What it does not
        # fold is a nullable read's default, `<read> ?? 'x'` -> `true ?? 'x'`,
        # which `dart analyze` reports as `dead_null_aware_expression` and, as
        # below, exits non-zero on.
        literal_residues=(("if_null_expression", "first"),),
        # A collection-`if` the engine declined to fold: it deletes the dead
        # element only where that cannot change what runs or the type the
        # literal infers, so `[for (final i in getterXs) if (false) i]` keeps
        # its literal on purpose. `dart analyze` reports the dead element and
        # exits non-zero. This grammar gives the condition no field name.
        unfielded_literal_residues=frozenset({"if_element"}),
        # So that `if ((false))` is still a literal condition to the row above.
        transparent_nodes=frozenset({"parenthesized_expression"}),
        #
        # `unreachable_is_fatal` IS on, making Dart the second language after
        # Java to carry it — and the decision was made by running the real
        # toolchain rather than by reading the severity word. `dart analyze`
        # calls dead code a WARNING, which would suggest Dart belongs with
        # Go/Kotlin, but it **exits 2** on it and 0 without it:
        #
        #     warning - lib/probe.dart:12:3 - Dead code. … - dead_code
        #     $ dart analyze; echo $?   ->   2
        #
        # `dart analyze` (or `flutter analyze`) is the standard gate in
        # essentially every Flutter CI, so the practical severity is Java's, not
        # Go's `gofmt -l`: the pull request this Action opens would not go green.
        # The test in this module's suite pins the exit code, not the wording.
        #
        # TypeScript turned out to be this same case and was read the other way
        # for as long as the line existed — `no-unreachable` is in
        # `eslint:recommended` and is an ERROR (#2807). It is admitted by
        # `_unreachable_dialect` rather than by a profile row, since the TS
        # family has none. Which is why the enumeration above no longer names
        # it: a language whose severity word disagrees with its gate's exit
        # code belongs here, not in the contrast set.
        #
        # Every node name `_unreachable_statements` and `_completes_abruptly`
        # rely on is present and identical here — `if_statement` with
        # `consequence:`/`alternative:` fields, `block`, `return_statement` —
        # so this needed the flag and no new code. Verified, not assumed.
        unreachable_is_fatal=True,
        # The one language that skips a file it cannot parse. See
        # `source_is_unreadable` — this is where the two Dart grammars being
        # genuinely different stops being merely tolerable and starts being
        # useful, because 0.1.0 sees a hazard 0.2.0 silently mis-parses.
        unreadable_source_is_skipped=True,
    ),
    "ruby": _Profile(
        tree_sitter_ruby.language,
        # A bare name is `identifier`; a method name in a call is the same node
        # type, and `constant` is what a capitalised name parses as. Both are
        # collected — a deletion that strands `Featureflip` should be seen the
        # same way one that strands `client` is.
        frozenset({"identifier", "constant"}),
        # RUBY BREAKS THE DOCSTRING'S RULE FOR CHOOSING THIS SET, and the
        # substitution matters more here than anywhere else.
        #
        # The rule above says to list only words that can never name a value.
        # In Ruby every keyword can: `x.class`, `x.then`, `x.begin` and `x.end`
        # all parse the keyword as an `identifier`. Applied literally the rule
        # yields an EMPTY set, which would leave this language with no keyword
        # check at all.
        #
        # So the set is chosen by what a broken rewrite can STRAND instead —
        # and measured, because for Ruby this check is not a supplement to the
        # error count, it is the only thing that sees most breakage:
        #
        #   broken rewrite      ERROR nodes   caught by
        #   stranded `end`          0         keywords only
        #   orphan `end`            0         keywords only
        #   stranded `rescue`       0         keywords only
        #   stranded `elsif`        1         either
        #   stranded `when`         1         either
        #
        # Three of five shapes produce ZERO error nodes. The false-positive
        # risk from an ordinary `x.class` is nil because the check is
        # differential and fires only on an INCREASE — deleting code lowers the
        # count, never raises it.
        #
        # `true`/`false`/`nil` never parse as `identifier` here (`true = 1` is
        # `(assignment left: (true))`, which is also why the engine turns its
        # own `reserved_identifiers` off for Ruby), so they cost nothing today
        # and would catch a grammar bump that changed it — the same reasoning
        # the `php` profile above records.
        frozenset({"end", "else", "elsif", "when", "rescue", "ensure", "then",
                   "do", "true", "false", "nil"}),
        # The residues CLAUDE.md's Ruby section measured are all in the
        # `if`/`elsif` family, and it was right that none of them leaves a
        # literal to count. It did not cover `case`/`when`, and that shape does
        # (#2692): a SUBJECT-LESS `case` is Ruby's spelling of Go's tagless
        # switch, the built-ins fold the `if` family only, and the read was
        # left as `when false` — shipped, not refused, because there was no
        # entry here to catch it. With the flag key already gone from the file,
        # no later run could revisit it. Ruby was the worst of the three
        # languages carrying this construct for exactly that reason: Go refused
        # loudly, PHP's entry covered `if`/`else_if`/`match` but not `case`,
        # and Ruby said nothing at all.
        #
        # The engine folds the shape now, so what reaches this entry is only
        # what it declines — a `when` listing several patterns, where a literal
        # among alternatives is not the whole condition, the only `when` of a
        # `case` that keeps an `else`, or a body that cannot be spliced into an
        # expression. The pattern
        # node wraps the literal, which `transparent_nodes` below is what walks
        # through.
        #
        # The `if` family joined it with engine 0.25.0. Until then the engine
        # unwrapped every literal `if`, so none could be left behind, but in
        # some positions the unwrap was wrong: `x = if true; a; b end` became
        # `x = a` plus a loose `b`, and `if c then a else b end` became
        # `then a`. The engine now DECLINES where the kept branch cannot stand
        # in the `if`'s place (several statements as a value or behind an
        # inline `then`, a call without parentheses as a value, a dead branch
        # outside an assignment), which leaves a literal condition for these
        # rows to count. A parenthesized condition is walked through like a
        # pattern.
        #
        # `case <read>` with a subject folds to `case true`, every `when` left
        # comparing against the literal (`===`), which no row above can see.
        # A pattern-matching `case <read> in …` is a different node, and the
        # engine leaves it the same way: `case true`, every `in` matching
        # against the literal.
        #
        # The modifier forms, the ternary and a literal LEFT operand joined
        # with engine 0.69.0, which withholds a fold that would delete the only
        # binding a later read of a local needs (`y = 1 if <read>` then `y`),
        # or lower a block's highest implicit parameter (`{ <read> ? _1 : _2 }`).
        # What it leaves is valid Ruby that behaves as before, but with the
        # read already a literal: `y = 1 if false`, `false && (y = 1)`,
        # `true ? _1 : _2`. A literal RIGHT operand is not counted: the fold
        # writes `user && false` itself when it must keep the left operand,
        # and that is a finished fold.
        literal_residues=(
            ("when", "pattern"),
            ("case", "value"),
            ("case_match", "value"),
            ("if", "condition"),
            ("unless", "condition"),
            ("elsif", "condition"),
            ("if_modifier", "condition"),
            ("unless_modifier", "condition"),
            ("conditional", "condition"),
            ("binary", "left"),
        ),
        transparent_nodes=frozenset({"pattern", "parenthesized_statements"}),
        # Unreachable code after a folded `if`/`else` is not fatal in Ruby
        # (there is no compile step to reject it, and no standard gate that
        # fails on it), so `unreachable_is_fatal` stays off as it does
        # everywhere except Java, Dart and the TypeScript family — see
        # `_unreachable_dialect`, which is the one place that decides.
    ),
    # ERB — the first TEMPLATE language here, and the first profile whose
    # grammar is not the language its rules are written for. `.erb` runs
    # `rules/ruby.toml` unmodified (see `piranha_runner._LANGUAGES`), and the
    # engine rewrites it through a synthesized Ruby view; this profile is the
    # only place that split has to be modelled downstream.
    #
    # **The grammar is the TEMPLATE one, and pointing it at `tree_sitter_ruby`
    # instead is the mistake this entry exists to prevent.** Measured over 162
    # shapes and 324 real engine runs, a Ruby-grammar profile produced 22
    # refusals, ALL of them false — correct, behaviour-preserving rewrites
    # abandoned — while catching none of twelve realistic damage forms. It is
    # not a weak gate; on this transform its true-positive rate is zero and its
    # false-positive rate is not, and a Gate 1 refusal is flag-wide and
    # permanent. The cause is structural rather than a corpus artefact: an
    # HTML-heavy template is not Ruby at all, so the Ruby parse is 100% error
    # recovery (min 1, max 15, mean 4.3 ERROR/MISSING nodes, never zero), and
    # error recovery has no stability contract across an edit. A correct
    # rewrite re-partitions those spans and the differential reads the shift as
    # damage — the same mechanism the TypeScript grammar pin exists for,
    # arriving for a reason no pin can fix. Under this grammar all 162 inputs
    # parse with ZERO errors and none of the 324 runs is refused.
    #
    # It also fixes a SECOND, independent defect, and that one writes to disk:
    # registering any `erb` profile arms `strip_introduced_trailing_whitespace`,
    # which is gated on `supported()` and reads the profile's grammar over the
    # REAL file. Under the Ruby
    # grammar `_leaf_spans` shreds markup into identifiers with the whitespace
    # falling BETWEEN leaves, so the pass strips significant trailing spaces
    # out of `<pre>` and `<textarea>` — changing what the page renders. Under
    # this grammar a markup region is ONE `content` leaf, so it is protected
    # exactly the way a Go raw string is.
    #
    # The cost, stated plainly: this grammar is blind to the Ruby INSIDE a tag,
    # because `code` is one opaque token. That is what `code_view` is for.
    "erb": _Profile(
        tree_sitter_embedded_template.language,
        # EMPTY, and deliberately not a copy of Ruby's. On a template tree the
        # stranded-keyword check is VACUOUS — there are no `identifier` nodes
        # for a keyword to surface in — so Ruby's carefully-tuned set would be
        # dead weight that reads as coverage. The check is not lost: it runs
        # against the code view under the `ruby` profile, which is where the
        # identifiers actually are.
        frozenset(),
        frozenset(),
        # `literal_residues` is empty here for the same reason and is likewise
        # not lost: `("when", "pattern")` is inherited from `ruby` through
        # `code_view`. That entry is the one that matters most, and without it
        # `<% when <read> %>` ships as `<% when true %>` with the flag key
        # already gone from the file — #2692's permanent-half-cleanup class,
        # re-opened for `.erb`. A template does not parse as a `case` under any
        # grammar in play, so nothing on THIS side of the split could see it.
        #
        # The engine folds a `case` written inside ONE tag, which is plain
        # Ruby. A `case` whose `when` arms sit in separate tags never reaches
        # its rules -- the engine's template view does not parse it and skips
        # the file -- so for `.erb` that `when` residue is REFUSED rather than
        # folded: loud instead of silent, which is the right side to fail on.
        code_view="ruby",
    ),
    # Laravel Blade, the second TEMPLATE profile, split the way ERB's is. There
    # is no Blade grammar, and the structural half needs none: PHP's HTML-aware
    # grammar reads a view as one inert `text` node (raw `<?php ?>` aside), so
    # it counts no error on either side of a rewrite and the whitespace passes
    # find one leaf they never cut into, which is what protects `<pre>` and
    # `<textarea>` here as the template grammar does for ERB. The host checks
    # judge `blade_code.code_view` -- the PHP the view compiles to, derived
    # here rather than read from the engine's own view (see that module) --
    # under the `php` profile, which brings its `if_statement`/`else_if_clause`
    # residue entries: a fold that leaves `@if(true)` leaves `if (true):` in
    # the code view. Measured over several hundred real views from open-source
    # Laravel projects: every code view parses with zero errors.
    "blade": _Profile(
        tree_sitter_php.language_php,
        frozenset(),
        frozenset(),
        code_view="php",
    ),
    "csharp": _Profile(
        tree_sitter_c_sharp.language,
        # No separate `type_identifier` in this grammar (verified against
        # node-types.json) — every name, value or type, parses as `identifier`.
        frozenset({"identifier"}),
        frozenset({"true", "false", "null", "class", "return", "if", "else", "void",
                   "new", "this", "base", "static", "readonly", "using", "namespace"}),
        # Unlike Java, an unreachable statement after a folded if/else (both
        # arms return) is CS0162 — a WARNING, not a compile error. Verified
        # with `dotnet run` on the exact shape java's `_unreachable_statements`
        # exists for: the program still compiled and ran. So C# joins
        # Go/Swift/Python here rather than Java — this gate does not need to
        # delete anything to keep the output compiling. (TypeScript was in that
        # list until #2807 measured its standard gate and moved it across; the
        # `dotnet run` measurement above is what keeps C# on this side, and it
        # is the measurement, not the CS0162 severity word, that decides.)
        unreachable_is_fatal=False,
    ),
}

#: Boolean-literal node types, by the name the grammar gives them.
_BOOLEAN_LITERALS = frozenset({"true", "false"})


def supported(language: str) -> bool:
    """Whether Gate 1 can judge a rewrite in ``language``."""
    return language in _TS_LANGUAGES or language in _PROFILES


def host_code_view(source: str, language: str) -> tuple[str, str] | None:
    """``(host source, host language token)`` for a TEMPLATE language, else None.

    The public door onto :func:`_code_view` and the ``code_view`` profile
    field, for callers outside this module that need to ask a question about
    the code inside a template's tags rather than about the template. ERB and
    Blade are the languages it answers for.

    Returning the host TOKEN alongside the string is what keeps the caller
    honest: the derived source is Ruby, and reading it under the ``erb``
    profile — or under whatever the caller happened to be iterating on — would
    parse a Ruby program with a template grammar and find nothing, silently.

    The offsets caveat on :func:`_code_view` applies in full: this string is
    not the file, so nothing that EDITS the file may be pointed at it. A caller
    that only wants the text of a construct, to name it in a report, is inside
    that limit; a caller that wants to rewrite one is not.
    """
    profile = _PROFILES.get(language)
    if profile is None or profile.code_view is None:
        return None
    return _code_view(source, language), profile.code_view


@lru_cache(maxsize=None)
def _parser(language: str) -> Parser:
    try:
        profile = _PROFILES[language]
    except KeyError:
        raise ValueError(f"unsupported language {language!r}") from None
    return Parser(Language(profile.grammar()))


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def _parse(source: str, language: str) -> Node:
    return _parser(language).parse(source.encode("utf-8")).root_node


@lru_cache(maxsize=4)
def _code_view(source: str, language: str) -> str:
    """The host-language code inside a template's tags, and nothing else.

    For Blade it is :func:`flag_cleanup.blade_code.code_view`, the PHP the view
    compiles to; the rest of this describes ERB.

    Every ``code`` token of ``source``'s template tree, in SOURCE ORDER, joined
    with newlines. Markup vanishes entirely, so the HTML noise that makes a
    bare Ruby grammar unworkable over a template (see the ``erb`` profile) is
    simply not there: measured over 162 real templates, every one produces a
    code view that is clean Ruby — 0 ERROR/MISSING nodes and 0 stranded
    keywords — against a raw-template baseline of mean 4.3, max 15, never zero.

    It composes because ERB's tags are pieces of one Ruby program:
    ``if``/``else``/``end`` across separate tags reassemble, ``<%= expr %>`` is
    an expression statement, ``do |f|`` … ``end`` pairs up, and so does
    ``case``/``when``. A comment directive carries a ``comment`` child rather
    than a ``code`` one and so contributes nothing, as does ``<%% … %>``.

    **This is a DERIVED string and its byte offsets are its own.** Nothing that
    edits the file may be pointed at it — :func:`_leaf_spans` reasons about
    offsets into the REAL file and is consumed by
    :func:`strip_introduced_trailing_whitespace`, so aiming it here would make
    the whitespace pass index a different document. Only the three checks that ask
    a question ABOUT THE CODE (the error count, the stranded keywords and the
    literal residues) look at it; the structural half keeps parsing real bytes.

    Source order is taken explicitly rather than from :func:`_walk`, which is a
    stack and therefore visits siblings in reverse. Getting that wrong would
    silently reverse the program — ``end`` before ``if`` — turning every code
    view into a pile of errors on both sides of the differential, which cancels
    and reads exactly like a working check.

    Cached on the same reasoning and with the same bound as
    :func:`_root_node`: one pass asks three independent questions of one file's
    ``before`` and ``after``.
    """
    if language == "blade":
        return blade_code.code_view(source)
    root = _parse(source, language)
    data = source.encode("utf-8")
    tags = sorted(
        (node for node in _walk(root) if node.type == "code"),
        key=lambda node: node.start_byte,
    )
    return "\n".join(
        data[node.start_byte : node.end_byte].decode("utf-8", "replace") for node in tags
    )


def _leaf_spans(source: str, language: str) -> list[tuple[int, int]]:
    """Byte ranges of every childless node — the file's actual tokens.

    Ordinary whitespace between tokens belongs to no leaf. Whitespace INSIDE a
    leaf is part of a literal or a comment: a multi-line template string, a Java
    text block, a Go raw string, a block comment. That is the distinction
    :func:`strip_introduced_trailing_whitespace` needs, and asking the parse tree
    for it costs nothing and names no node types — the enumerations this
    codebase has had leak on it three times already.
    """
    return [
        (node.start_byte, node.end_byte)
        for node in _walk(_root_node(source, language))
        if node.child_count == 0
    ]


@lru_cache(maxsize=4)
def _root_node(source: str, language: str) -> Node:
    """The parse tree root, from whichever of the two parsers owns ``language``.

    Cached because a single pass over one file asks several independent
    questions of the same tree. Four entries is deliberately just enough to hold one
    file's ``before`` and ``after`` without the interleaving evicting either;
    holding a node holds its whole tree, so this is a bound, not a store.
    """
    return (
        ts_syntax._parse(source, language)
        if language in _TS_LANGUAGES
        else _parse(source, language)
    )


def _begins_a_sequence(node: Node, beyond: int) -> bool:
    """Whether the line ending at ``beyond`` merely BEGINS ``node``, rather than opens it.

    The descent above is careful to look past a body container that starts at
    the header's own byte. It cannot look past one when the line IS that
    container's first statement rather than a header — the statement ends
    within the line, so nothing deeper qualifies and the container is what
    comes back. ``_folds`` then reads the line as a header and invents a fold
    whose "body" is whatever happens to be indented more deeply below it
    (#3079). Reproduced end to end in Go and Swift; Python misreports too and
    is saved only by a more-indented sibling being a syntax error there.

    THREE conditions, and each one alone refuses a family the other two
    admit. None names a node type or a language, which is the constraint this
    module is held to everywhere.

    * **Exactly ONE child of the construct begins on this line.** A sequence's
      first element is the whole of the container's presence there; a real
      header has several of its own parts on the line — Go's ``if`` keyword,
      its condition and its ``{``; Python's ``if``, its condition and its
      ``:``; Java's modifiers, type, name, parameters and brace.
    * **That child is NAMED.** An anonymous child is a literal token of the
      grammar — a delimiter, not a construct — so a line holding only one is
      opening something rather than being something. This is what keeps the
      Allman ``{`` on its own line a header (#3037's third shape).
    * **No child of the construct carries a FIELD NAME.** A field names a
      child's ROLE, so a construct that gives its children roles is not a
      sequence. Without it ``jsx_element`` reads as a container — its lone
      child on the line is the named ``jsx_opening_element``, field
      ``open_tag`` — and so does a C# ``method_declaration`` whose attribute
      sits alone above the signature.

    Measured by dropping each in turn across the 816-file fixture tree, and
    every one of them is load-bearing: without the count, 12 real headers stop
    opening anything (a C# ``field_declaration`` with a multi-line
    initialiser, a Dart ``named_argument``, a Swift trailing-closure
    ``call_expression``); without the named test, 392 sites, Allman's
    ``block`` 117 of them; without the field test, 36, of which 30 are JSX.
    With all three the answer changes for exactly four node types and nothing
    else — Go's ``statement_list``, Swift's ``statements``, Python's ``block``
    and Ruby's ``body_statement``.

    Ruby is in that list and is NOT in the issue's table, which measured only
    an ``if`` body — where Ruby answers ``None`` because its ``if`` owns its
    arm through a ``then``. A ``def`` body's first statement answered
    ``body_statement`` all along.

    **Ordered so the expensive question is asked last, because a sequence
    container is exactly the node with the most children.** Children are in
    source order, so the count stops at the first one past the line — two
    lookups for a real header. The field scan is O(children) and cannot be
    bounded, but it is only ever reached by a construct whose sole presence on
    the line is one named child, which a header with a delimiter (an Allman
    ``block``, a keyword-led ``if``) is not. Asking it first would walk every
    statement of every block a ``treated=false`` deletion passes through — the
    shape #3037 already had to make ``_folds`` cheap for.
    """
    lead = None
    for index in range(node.child_count):
        child = node.child(index)
        if child is None or child.start_byte >= beyond:
            break
        if lead is not None:
            return False  # more than one part of the construct is on this line
        lead = child
    if lead is None or not lead.is_named:
        return False
    return all(
        node.field_name_for_child(index) is None for index in range(node.child_count)
    )


#: Node kinds whose bytes are data or prose, whitespace and line ends included:
#: the literals, template text and comments of every grammar here. Named
#: because several grammars give part of a literal's interior no token at all
#: (a Dart multi-line string, the blank lines of a PHP heredoc, the space after
#: a hole in a Swift raw string), so asking for the covering token alone read
#: those bytes as layout. Numbers, lists and other non-text "literals" are not
#: here.
_TEXT_KINDS = frozenset(
    {
        "block_comment",
        "comment",
        "comment_directive",
        "content",
        "delimited_symbol",
        "documentation_comment",
        "encapsed_string",
        "format_specifier",
        "heredoc",
        "heredoc_body",
        "html_comment",
        "interpolated_string_expression",
        "interpreted_string_literal",
        "jsx_text",
        "line_comment",
        "line_string_literal",
        "multi_line_string_literal",
        "multiline_comment",
        "multiline_string_literal",
        "nowdoc",
        "raw_string_literal",
        "regex",
        "regex_literal",
        "shell_command_expression",
        "string",
        "string_array",
        "string_literal",
        "subshell",
        "symbol_array",
        "template_literal_type",
        "template_string",
        "text",
        "text_interpolation",
        "uninterpreted",
        "verbatim_string_literal",
    }
)


def _owned_bytes(source: str, language: str) -> Callable[[int], bool]:
    """Whether the whitespace at a byte offset of ``source`` belongs to the
    program rather than to its layout, so that no tidy may change it.

    Judged from the parse tree, and "yes" wherever the tree cannot say:

    * the file does not parse, so which side of a quote a byte is on is a
      guess;
    * a token covers the byte, or a node of :data:`_TEXT_KINDS` does;
    * the innermost node around it holds something other than whitespace
      between two of its children there: text the grammar does not model;
    * PHP after ``__halt_compiler``, which the grammar drops from the tree.
    """
    root = _root_node(source, language)
    if root.has_error:
        return lambda _offset: True
    data = source.encode("utf-8")
    spans = [
        (node.start_byte, node.end_byte)
        for node in _walk(root)
        if node.child_count == 0 or node.type in _TEXT_KINDS
    ]
    if language in ("php", "blade"):
        halted = data.lower().find(b"__halt_compiler")
        if halted >= 0:
            spans.append((halted, len(data)))

    def owned(offset: int) -> bool:
        if any(begin <= offset < end for begin, end in spans):
            return True
        node = root.descendant_for_byte_range(offset, offset + 1) or root
        begin, end = node.start_byte, node.end_byte
        if not begin <= offset < end:  # past what the tree covers
            begin, end = 0, len(data)
        for child in node.children:
            if child.end_byte <= offset:
                begin = max(begin, child.end_byte)
            elif child.start_byte > offset:
                end = min(end, child.start_byte)
                break
        return bool(data[begin:end].strip())

    return owned


def strip_introduced_trailing_whitespace(before: str, after: str, language: str) -> str:
    """Remove trailing whitespace THIS transform stranded, and nothing else.

    Deleting a node that does not begin its own line leaves the whitespace that
    separated it from its predecessor at the end of that line. TypeScript's
    ``delete_else_if_false`` is the rule that produces it — ``} else if (…) { … }``
    becomes ``} `` — and it cannot be fixed in the rule. Piranha will not match a
    query rooted at the outer ``if`` under the edge graph's ``Parent`` scope (it
    does as a *seed* rule, which is what makes this easy to misdiagnose), and
    ``replace_node`` cannot name a capture from a filter's ``enclosing_node``.
    Both were measured against the real pipeline, not inferred. The space lies
    outside every node the rule can target, so it has to be removed here.

    Two conditions, both required, which together mean this can only ever delete
    an artefact:

    * **The line must not appear verbatim in the input.** A line whose trailing
      whitespace the customer wrote is present before and after, so it is left
      exactly as found. This is what keeps the pass from reformatting code the
      removal never touched — the same trap that made whole-file blank-line
      collapsing unacceptable for Python.
    * **The whitespace must be layout.** Trailing spaces inside a multi-line
      string, a heredoc or template text are *data*: stripping them changes what
      the program prints. Decided by :func:`_owned_bytes`.

    Language-general and gated on nothing: a language whose rules stand no node
    mid-line simply never produces a candidate line, so the pass is a no-op.
    """
    if after == before or not supported(language):
        return after
    kept = {line.rstrip("\r\n") for line in before.splitlines(keepends=True)}
    owned: Callable[[int], bool] | None = None
    out: list[str] = []
    offset = 0
    for raw in after.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        ending = raw[len(body) :]
        stripped = body.rstrip()
        if stripped == body or body in kept:
            out.append(raw)
            offset += len(raw.encode("utf-8"))
            continue
        # Parsed once, and only if some line is actually a candidate.
        if owned is None:
            owned = _owned_bytes(after, language)
        out.append(raw if owned(offset + len(stripped.encode("utf-8"))) else stripped + ending)
        offset += len(raw.encode("utf-8"))
    return "".join(out)


def _blank_runs(lines: list[str]) -> list[tuple[int, int]]:
    """``(first, end)`` of each run of blank lines (whitespace only)."""
    runs: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if lines[index].strip():
            index += 1
            continue
        first = index
        while index < len(lines) and not lines[index].strip():
            index += 1
        runs.append((first, index))
    return runs


#: The most line pairs one ``SequenceMatcher`` call of :func:`_line_opcodes`
#: may be given (the product of its two segments' lengths): it is quadratic
#: there (1,200 lines a side of repeated braces took 0.17 s, 24,000 took 23 s),
#: and 1,500 a side is a quarter of a second. Over it
#: the caller is told (:class:`_SegmentTooLarge`) rather than kept waiting.
_SEGMENT_PAIRS_CAP = 2_250_000


class _SegmentTooLarge(Exception):
    """A stretch with no unique line in it is too long to diff in time."""


def _line_opcodes(
    old: list[str], new: list[str], sure: dict[int, int] | None = None
) -> list[tuple[str, int, int, int, int]]:
    """``difflib``-style opcodes of two line lists, cheap on a big file.

    ``sure``, when given, is filled with the lines whose pairing does not
    depend on how ``difflib`` aligns duplicates (``new`` index to ``old``
    index): the common first and last lines, and the anchors. Raises
    :class:`_SegmentTooLarge` when a stretch between two of them is over
    :data:`_SEGMENT_PAIRS_CAP`.

    The common first and last lines are cut off first, and what lies between
    is split at the lines that occur exactly once on each side and keep their
    order (patience anchors: a function's signature, an import), so each
    ``SequenceMatcher`` runs on the few lines between two anchors. Without
    its junk heuristic (blank lines are the popular line it would drop) it
    is quadratic in what it is given: a 16,000-line file took 4 s and a
    24,000-line file of repeated braces 24 s whole."""
    limit = min(len(old), len(new))
    head = 0
    while head < limit and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < limit - head and old[len(old) - 1 - tail] == new[len(new) - 1 - tail]:
        tail += 1
    blocks: list[tuple[str, int, int, int, int]] = []

    def equal(i1: int, i2: int, j1: int, j2: int) -> None:
        if i2 > i1:
            blocks.append(("equal", i1, i2, j1, j2))

    def segment(i1: int, i2: int, j1: int, j2: int) -> None:
        if i1 == i2 and j1 == j2:
            return
        if i1 == i2 or j1 == j2:
            blocks.append(("insert" if i1 == i2 else "delete", i1, i2, j1, j2))
            return
        if (i2 - i1) * (j2 - j1) > _SEGMENT_PAIRS_CAP:
            raise _SegmentTooLarge
        matcher = difflib.SequenceMatcher(None, old[i1:i2], new[j1:j2], autojunk=False)
        blocks.extend((tag, a + i1, b + i1, c + j1, d + j1) for tag, a, b, c, d in matcher.get_opcodes())

    equal(0, head, 0, head)
    i_end, j_end = len(old) - tail, len(new) - tail
    counts: dict[str, list[int]] = {}
    for index in range(head, i_end):
        counts.setdefault(old[index], [0, 0, -1])[0] += 1
        counts[old[index]][2] = index
    positions: dict[str, int] = {}
    for index in range(head, j_end):
        entry = counts.get(new[index])
        if entry is not None:
            entry[1] += 1
            positions[new[index]] = index
    pairs = sorted(
        (entry[2], positions[line]) for line, entry in counts.items() if entry[0] == 1 and entry[1] == 1
    )
    # The longest run of pairs increasing on both sides (patience sorting).
    tops: list[int] = []
    links: list[int] = []
    for number, (_i, j) in enumerate(pairs):
        place = _place(pairs, tops, j)
        links.append(tops[place - 1] if place else -1)
        if place == len(tops):
            tops.append(number)
        else:
            tops[place] = number
    anchors: list[tuple[int, int]] = []
    current = tops[-1] if tops else -1
    while current >= 0:
        anchors.append(pairs[current])
        current = links[current]
    anchors.reverse()
    if sure is not None:
        sure.update((k, k) for k in range(head))
        sure.update((len(new) - 1 - k, len(old) - 1 - k) for k in range(tail))
        sure.update((aj, ai) for ai, aj in anchors)
    i, j = head, head
    for ai, aj in anchors:
        segment(i, ai, j, aj)
        equal(ai, ai + 1, aj, aj + 1)
        i, j = ai + 1, aj + 1
    segment(i, i_end, j, j_end)
    equal(i_end, len(old), j_end, len(new))
    return blocks


def _place(pairs: list[tuple[int, int]], tops: list[int], j: int) -> int:
    """Where ``j`` goes among the pile tops (whose ``j`` values increase)."""
    low, high = 0, len(tops)
    while low < high:
        middle = (low + high) // 2
        if pairs[tops[middle]][1] < j:
            low = middle + 1
        else:
            high = middle
    return low


def collapse_introduced_blank_runs(before: str, after: str, language: str) -> str:
    """Shorten each run of blank lines a deletion made longer than the file
    had at that spot, to the longest run there before: deleting a top-level
    statement that sat between two blank lines leaves both, and Prettier
    (and every formatter of the TypeScript family) keeps one.

    "At that spot" is decided from a line diff of ``before`` and ``after``:
    a run that lies wholly in unchanged lines is the customer's own and is
    left as found, so is any run no longer than the longest blank run the
    original had in or beside the changed lines it touches. Never lengthens,
    never touches a line the run did not change the neighbourhood of, and
    never removes a blank line inside a template literal or a block comment
    (:func:`_owned_bytes`).

    Nor does it shorten a run below any blank run the original had between the
    lines on either side of it whose pairing is sure (the common first and last
    lines, and lines that occur once in each file). Beside duplicate lines
    ``difflib`` can pair the run with blank lines of another run, and the
    customer's own run of two or three used to shrink. The floor is that wide
    because the diff's own idea of what changed is the thing that cannot be
    trusted there, so it can KEEP a doubled blank line a deletion made when the
    original has such a run elsewhere between the same two sure lines (a
    repetitive stretch, or a function holding one): the trade is a cosmetic
    double blank line left in the removal's output, never one taken from the
    customer's. Bounded the same way:
    two such lines far apart with nothing unique between them would take the
    quadratic diff too long, and then the file is left as the removal wrote
    it, which at worst keeps a doubled blank line."""
    if after == before or not supported(language):
        return after
    old = before.splitlines(keepends=True)
    new = after.splitlines(keepends=True)
    runs = [(a, b) for a, b in _blank_runs(new) if b - a >= 2]
    if not runs:
        return after
    old_runs = _blank_runs(old)
    sure: dict[int, int] = {}
    try:
        blocks = _line_opcodes(old, new, sure)
    except _SegmentTooLarge:
        return after
    drop: set[int] = set()
    for first, end in runs:
        touched: set[int] = set()
        unchanged = False
        for tag, i1, i2, j1, j2 in blocks:
            if j2 <= first - 1 or j1 > end:
                continue  # neither in the run nor beside it
            if tag == "equal":
                if j1 <= first and end <= j2:
                    unchanged = True
                    break
                lo, hi = max(j1, first), min(j2, end)
                touched.update(range(i1 + lo - j1, i1 + hi - j1))
            else:
                touched.update(range(max(i1 - 1, 0), i2 + 1))
        if unchanged:
            continue
        longest = max((b - a for a, b in old_runs if any(a <= i < b for i in touched)), default=1)
        low = next((sure[k] for k in range(first - 1, -1, -1) if k in sure), -1)
        high = next((sure[k] for k in range(end, len(new)) if k in sure), len(old))
        longest = max(
            [longest, *(b - a for a, b in old_runs if low < b and a < high)]
        )
        excess = (end - first) - max(longest, 1)
        drop.update(range(end - excess, end))
    if not drop:
        return after
    owned = _owned_bytes(after, language)
    out: list[str] = []
    offset = 0
    for index, line in enumerate(new):
        if index in drop and not owned(offset):
            offset += len(line.encode("utf-8"))
            continue
        out.append(line)
        offset += len(line.encode("utf-8"))
    return "".join(out)


#: The three runs a single-line keyed-entry deletion leaves behind. The engine
#: swallows the entry and its separator but not the space that preceded the
#: entry, so what remains is the separator followed by two spaces, or an
#: opening bracket followed by two spaces (first entry deleted, or the object
#: emptied). Alternation order matters: an emptied pair must be tried before
#: the bare opening-bracket form.
_INTRODUCED_RUN = re.compile(r"([,;])[ \t]{2,}|([\[({])[ \t]{2,}([\])}])|([\[({])[ \t]{2,}")


def _collapse_run(match: re.Match) -> str:
    if match.group(1) is not None:
        return match.group(1) + " "
    if match.group(2) is not None:
        return match.group(2) + match.group(3)
    return match.group(4) + " "


def collapse_introduced_double_spaces(before: str, after: str, language: str) -> str:
    """Collapse the double space a keyed-entry deletion leaves mid-line.

    ``{ 'a': 1, 'k': 2 }`` with the second entry deleted comes back from the
    engine as ``{ 'a': 1,  }``-shaped residue — see :data:`_INTRODUCED_RUN`
    for the three forms. Cosmetic in every language, and fixed so a
    ``no-multi-spaces`` lint in the customer's repository does not flag this
    tool's output.

    Same two conditions as :func:`strip_introduced_trailing_whitespace`, for
    the same reasons: a line present verbatim in ``before`` is the customer's
    and is left alone, and a run the program owns (``'a,  b'``,
    :func:`_owned_bytes`) is data.
    """
    if after == before or not supported(language):
        return after
    kept = {line.rstrip("\r\n") for line in before.splitlines(keepends=True)}
    owned: Callable[[int], bool] | None = None
    out: list[str] = []
    offset = 0
    for raw in after.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        if body in kept or not _INTRODUCED_RUN.search(body):
            out.append(raw)
            offset += len(raw.encode("utf-8"))
            continue
        if owned is None:
            owned = _owned_bytes(after, language)

        def _replace(match: re.Match, base: int = offset, data: Callable[[int], bool] = owned) -> str:
            # Every form is one separator or bracket and then the spaces; it is
            # the spaces that must be layout.
            space = base + len(body[: match.start() + 1].encode("utf-8"))
            return match.group(0) if data(space) else _collapse_run(match)

        out.append(_INTRODUCED_RUN.sub(_replace, body) + raw[len(body) :])
        offset += len(raw.encode("utf-8"))
    return "".join(out)


#: A line body followed by MORE THAN ONE carriage return and a newline — the
#: residue a keyed-entry deletion leaves in a CRLF file. The engine treats
#: `\n` as the line terminator and `\r` as ordinary whitespace, so deleting a
#: whole line takes that line's `\n` (with `delete_consecutive_new_lines`) and
#: leaves its `\r` stranded on the end of the line above.
_INTRODUCED_CR_RUN = re.compile(r"([^\r\n]*)\r\r+\n")


def collapse_introduced_carriage_returns(before: str, after: str, language: str) -> str:
    """Drop the stray carriage return an entry deletion leaves in a CRLF file.

    Any deletion that takes a WHOLE line leaves it -- an entry deletion, or a
    Python fold dropping an ``if`` block -- because the engine's idea of a
    line ends at `\n` and the `\r` in front of it is just whitespace to the
    grammar. A read deleted mid-line keeps its line, and its ending. So `…},\r\n…'old-checkout': …,\r\n` comes back as `…},\r\r\n`,
    a line whose ending git renders as a change and most editors render as a
    stray character (measured on TypeScript and Python).

    Same two conditions as :func:`strip_introduced_trailing_whitespace` and
    :func:`collapse_introduced_double_spaces`, for the same reasons:

    * **The line ending in the run must not appear verbatim in the input.**
      A line the file already had, doubled carriage return and all, keeps it:
      this pass fixes what the transform made, never what it found. A line the
      transform changed is collapsed whatever it held before, which only ever
      removes a ``\r`` outside a token.
    * **The run must be layout.** A lone `\r` inside a multi-line template
      literal or a raw string is *data* (:func:`_owned_bytes`).
    """
    if after == before or not supported(language):
        return after
    owned: Callable[[int], bool] | None = None

    def _replace(match: re.Match) -> str:
        nonlocal owned
        if match.group(0) in before:
            return match.group(0)
        if owned is None:
            owned = _owned_bytes(after, language)
        start = len(after[: match.end(1)].encode("utf-8"))
        return match.group(0) if owned(start) else match.group(1) + "\r\n"

    return _INTRODUCED_CR_RUN.sub(_replace, after)


def count_syntax_errors(source: str, language: str) -> int:
    """Number of ERROR / MISSING nodes in ``source``.

    For a template language this is the sum of BOTH halves, and both earn their
    place: the template tree sees a tag that lost its ``%>``, and the code view
    sees broken Ruby inside a tag. Neither can see the other's — ``code`` is
    one opaque token to the template grammar, and the code view has thrown the
    tags away by the time it is parsed.

    Summing means a FALL in one half could in principle mask a RISE in the
    other, since the caller compares one number. Left as a sum deliberately,
    because the masking needs the template half to fall and it effectively
    cannot: a template that reaches this gate parsed cleanly on the way in
    (measured, 162 of 162 real templates score zero structural errors), so the
    template term is almost always 0 and 0 does not fall. Splitting the
    comparison would be the fix if that ever stops holding — what makes it safe
    today is a property of the input, not of the arithmetic.
    """
    if language in _TS_LANGUAGES:
        return ts_syntax.count_syntax_errors(source, language)
    errors = sum(
        1
        for node in _walk(_parse(source, language))
        if node.type == "ERROR" or node.is_missing
    )
    view = _PROFILES[language].code_view
    if view is not None:
        errors += count_syntax_errors(_code_view(source, language), view)
    return errors


def source_is_unreadable(source: str, language: str) -> bool:
    """Whether this file must be SKIPPED because the gate cannot fully parse it.

    "Do not rewrite a file you cannot read" is the engine's own rule — it is
    what `--on-parse-error abort` says, and the quarantine path in
    `piranha_runner` exists to soften it to one file rather than a whole flag.
    This applies the same rule with the GATE's grammar, for the one language
    where the gate's grammar is the stricter of the two.

    Dart, and Dart only. `final bool await = client.boolVariation(…)` with any
    read of `await` is valid Dart — `dart analyze` reports no issues — but the
    two grammars in play fail on it differently, and the combination corrupts:

    * the engine's 0.2.0 parses `if (await)` as an await-expression with no
      operand, so the local appears to have NO occurrences at all. The built-in
      `delete_variable_declaration` then fires and the read is left behind,
      pointing at a name that no longer exists (`Undefined name 'await'`).
    * the gate's 0.1.0 emits a MISSING `identifier` — BEFORE and after — so the
      differential error count in :func:`transform_broke_syntax` never moves and
      Gate 1 passes the rewrite through.

    Neither half is visible on its own; only the pair is, and only from here.
    `await` is the only affected name: every other Dart built-in identifier and
    contextual keyword (`on`, `show`, `required`, `sync`, `yield`, `when`, …)
    was swept and cleans normally, as does an `await` declaration that is never
    read — which is why this asks about READABILITY rather than carrying a list
    of words. A name list would refuse the seventeen shapes piranha#77 just
    fixed, trading a rare silent corruption for a common silent non-removal.

    Absolute rather than differential, which for a grammar this strict would
    normally be far too blunt — the TS family carries pre-existing ERROR nodes
    routinely, and that is exactly why `unreadable_source_is_skipped` is off
    there. It is affordable here because the Dart grammar is quiet on real
    code: **0 of 4,259 `.dart` files** across the Flutter SDK's `packages/` and
    `dev/` trees produce a single ERROR or MISSING node, alongside the 1,310
    third-party files measured when Dart support landed. So the cost of this
    check on a real repository is expected to be nothing at all, and its
    benefit is that the one shape it does catch is a file that would otherwise
    stop compiling.

    A skipped file is reported, never swallowed: it still holds a live read, so
    it reaches `TransformOutcome.unprocessable` and from there the pull-request
    caveat and the run log, exactly as a file the ENGINE could not parse does.
    """
    profile = _PROFILES.get(language)
    if profile is None or not profile.unreadable_source_is_skipped:
        return False
    return count_syntax_errors(source, language) > 0


def _stranded_keywords(source: str, language: str) -> int:
    """How many keyword-shaped names parse as plain identifiers in ``source``.

    A keyword can only surface as an identifier when the parse has degraded: in
    valid source ``return`` belongs to a return statement and ``false`` is its
    own literal node. So this counts symptoms of a broken parse that the grammar
    was too permissive to call an error — tree-sitter grammars are deliberately
    error-tolerant, and an ERROR count alone misses a surprising amount of
    broken output.
    """
    profile = _PROFILES[language]
    # A template tree has no `identifier` nodes at all, so asking it this
    # question is vacuous. The identifiers are in the tags, so the code view is
    # what gets asked — under the HOST profile, whose keyword set was tuned for
    # the language actually written there.
    if profile.code_view is not None:
        return _stranded_keywords(_code_view(source, language), profile.code_view)
    source_bytes = source.encode("utf-8")
    return sum(
        1
        for node in _walk(_parse(source, language))
        if node.type in profile.identifier_nodes
        and (word := source_bytes[node.start_byte : node.end_byte].decode("utf-8", "replace")) in profile.keywords
        and not (language == "kt" and word == "null" and _kotlin_null_compared(node))
    )


def _kotlin_null_compared(node) -> bool:
    """Whether a Kotlin ``null`` (an ``identifier`` in this grammar) is the
    right operand of ``==`` or ``!=``, where it is the literal it looks like."""
    parent = node.parent
    if parent is None or parent.type != "binary_expression" or parent.named_children[-1:] != [node]:
        return False
    return any(not c.is_named and c.type in ("==", "!=") for c in parent.children)


#: Ruby's statement modifiers: each is a STATEMENT, which an expression
#: position holds only inside parentheses.
_RUBY_MODIFIERS = frozenset(
    {"rescue_modifier", "if_modifier", "unless_modifier", "while_modifier", "until_modifier"}
)

#: The constructs whose ``condition`` field reads everything up to ``then``,
#: ``do`` or the line's end: an ``and``/``or``/``not`` there means the same
#: with or without its pair.
_RUBY_HEADERS = frozenset(
    {"if", "elsif", "unless", "while", "until", "if_modifier", "unless_modifier", "while_modifier", "until_modifier"}
)


def _ruby_operator(node) -> str:
    op = node.child_by_field_name("operator")
    return op.text.decode("utf-8", "replace") if op is not None else ""


def _ruby_loose(node) -> str | None:
    """The kind of a Ruby node that binds looser than an operand (a
    modifier, ``and``/``or``/``not``), or ``None``."""
    if node.type in _RUBY_MODIFIERS:
        return node.type
    if node.type == "binary" and _ruby_operator(node) in ("and", "or"):
        return "binary " + _ruby_operator(node)
    if node.type == "unary" and _ruby_operator(node) == "not":
        return "unary not"
    return None


#: The kinds whose children are statements, one per line or ``;``: the
#: grammar's statement lists, less ``parenthesized_statements`` (the pair
#: itself) and ``interpolation``. A loose node stands as a statement in each
#: of them alike, so a fold that splices a branch (``then``, ``else``) of an
#: ``if`` that is itself a statement into the list around it moves it between
#: two of them, which needs no pair: one class, :data:`_RUBY_STATEMENTS`.
_RUBY_STATEMENT_LISTS = frozenset(
    {"begin", "begin_block", "block_body", "body_statement", "do", "else", "end_block", "ensure", "program", "then"}
)
_RUBY_STATEMENTS = "statements"

#: The statement lists that are a branch of a construct (``if``, ``unless``,
#: ``case``, ``begin``): one counts as :data:`_RUBY_STATEMENTS` only while that
#: construct is a statement too.
_RUBY_BRANCHES = frozenset({"then", "else"})


def _ruby_branch_owner(branch):
    """The construct a ``then``/``else`` branch belongs to, through any
    ``elsif``, ``when``, ``in`` or ``rescue`` clause between them."""
    owner = branch.parent
    while owner is not None and owner.type in ("elsif", "when", "in_clause", "rescue"):
        owner = owner.parent
    return owner


def _ruby_context(node) -> str:
    """Where a loose node stands: the kind of its nearest ancestor that is
    not itself a loose node or a ``&&``/``||``/``!`` around it, or
    :data:`_RUBY_STATEMENTS` for any statement list.

    A branch of a construct that is a VALUE (``x = if <read>\\n  a or b\\nend``)
    keeps its own kind: spliced into the list around the construct, its
    statement joins the assignment (``x = a or b`` reads ``(x = a) or b``)."""
    parent = node.parent
    while parent is not None and (
        _ruby_loose(parent) is not None
        or (parent.type == "binary" and _ruby_operator(parent) in ("&&", "||"))
        or (parent.type == "unary" and _ruby_operator(parent) == "!")
    ):
        parent = parent.parent
    if parent is None:
        return ""
    if parent.type not in _RUBY_STATEMENT_LISTS:
        return parent.type
    if parent.type in _RUBY_BRANCHES:
        owner = _ruby_branch_owner(parent)
        if owner is None or (
            owner.type not in ("body_statement", "program")
            and (owner.parent is None or owner.parent.type not in _RUBY_STATEMENT_LISTS)
        ):
            return parent.type
    return _RUBY_STATEMENTS


def _ruby_whole_condition(node):
    """The header ``node`` is the whole condition of, bare or as the sole
    child of a pair that is; ``None`` if it is neither."""
    parent = node.parent
    if parent is not None and parent.type == "parenthesized_statements" and parent.named_child_count == 1:
        node, parent = parent, parent.parent
    if parent is None or parent.type not in _RUBY_HEADERS:
        return None
    condition = parent.child_by_field_name("condition")
    return parent if condition is not None and condition.id == node.id else None


def reads_flag(text: str, read_markers: tuple[str, ...]) -> bool:
    """Whether ``text`` holds a read of the flag: its key as the code spells
    it, or one of the run's accessors as a whole word."""
    for marker in read_markers:
        if not marker:
            continue
        if marker[0].isalpha() or marker[0] == "_":
            if re.search(r"(?<![A-Za-z0-9_$])" + re.escape(marker) + r"(?![A-Za-z0-9_$?!])", text):
                return True
        elif marker in text:
            return True
    return False


def _ruby_header_conditions(
    source: str, read_markers: tuple[str, ...]
) -> frozenset[tuple[str, str]]:
    """The ``and``/``or``/``not`` nodes of ``source`` a header may hold whole
    without a pair after the rewrite, as ``(kind, text)``: each a pair holds
    alone where that pair is a direct operand of ``&&``/``||``/``and``/``or``
    whose other operand reads the flag. A header unwrap is legitimate only
    there: the fold took the read away beside the pair, and the pair's whole
    content became the condition (``unless <read> && (a or b)`` read
    ``unless a or b``). A regrouping always adds text (``if <read> && x &&
    (a or b)`` read ``if x && a or b``, whose ``or`` is ``x && a or b``), and
    a same-text pair or header anywhere else in the file proves nothing."""
    found = set()
    for node in _walk(_parse(source, "ruby")):
        kind = _ruby_loose(node)
        if kind is None or kind.endswith("modifier"):
            continue
        pair = node.parent
        if pair is None or pair.type != "parenthesized_statements" or pair.named_child_count != 1:
            continue
        operator = pair.parent
        if operator is None or operator.type != "binary" or _ruby_operator(operator) not in ("&&", "||", "and", "or"):
            continue
        others = [c for c in (operator.child_by_field_name("left"), operator.child_by_field_name("right")) if c is not None and c.id != pair.id]
        if any(reads_flag(other.text.decode("utf-8", "replace"), read_markers) for other in others):
            found.add((kind, node.text.decode("utf-8", "replace")))
    return frozenset(found)


def _ruby_exposed(
    source: str, exempt: frozenset[tuple[str, str]] | None = None
) -> list[tuple[str, str, str, tuple[str, ...], int]]:
    """Every loose node of ``source`` that no pair of parentheses holds alone,
    as ``(kind, context, text, operand texts, line)``. A bare ``and``/``or``/
    ``not`` that is a header's whole condition is left out when ``exempt``
    (:func:`_ruby_header_conditions` of the source) holds its kind and whole
    text: there it means the same either way. One whose text the rewrite
    made is not (``if <read> && x && (a or b)`` read ``if x && a or b``).
    ``None`` exempts every header's whole ``and``/``or``/``not``: with no
    pair-held material changed, none can have been regrouped out of a pair."""
    found = []
    for node in _walk(_parse(source, "ruby")):
        kind = _ruby_loose(node)
        if kind is None:
            continue
        parent = node.parent
        if parent is not None and parent.type == "parenthesized_statements" and parent.named_child_count == 1:
            continue
        text = node.text.decode("utf-8", "replace")
        if (
            not kind.endswith("modifier")
            and (exempt is None or (kind, text) in exempt)
            and parent is not None
            and parent.type in _RUBY_HEADERS
            and parent.child_by_field_name("condition") is not None
            and parent.child_by_field_name("condition").id == node.id
        ):
            continue
        operands = tuple(
            child.text.decode("utf-8", "replace") for child in node.named_children if child.type != "comment"
        )
        found.append((kind, _ruby_context(node), text, operands, node.start_point[0] + 1))
    return found


def _ruby_exposed_statement(before: str, after: str, language: str) -> str | None:
    """A Ruby modifier or ``and``/``or``/``not`` the rewrite left standing where
    only parentheses let it, as its text; ``None`` if there is none.

    Such a node is a statement or binds looser than any operand, so a pair is
    what lets it sit inside an expression. Dropped, the pair takes the
    program's meaning with it: ``if (a rescue b) || <read>`` read
    ``if a rescue b`` (which Ruby rejects although tree-sitter does not),
    ``x = (a if b) && <read>`` read ``x = a if b`` (``(x = a) if b``), and
    ``y = (a or b) && <read>`` read ``y = a or b`` (``(y = a) or b``).

    Asked by construction rather than by shape: every such node the rewrite
    leaves outside a pair must be one the source already had outside a pair,
    of the same kind, standing in the same kind of place, and with its text or
    one of its operands unchanged (a fold edits the other one). Each node of
    the source answers for at most one of the rewrite's, so deleting one
    elsewhere in the file cannot pay for another (``call rescue nil if <read>``
    beside the first example). A header's whole condition is the one place an
    ``and``/``or``/``not`` means the same without its pair.
    """
    profile = _PROFILES[language]
    if profile.code_view is not None:
        return _ruby_exposed_statement(
            _code_view(before, language), _code_view(after, language), profile.code_view
        )
    if language != "ruby" or before == after:
        return None
    pool = _ruby_exposed(before)
    for kind, context, text, operands, _ in _ruby_exposed(after):
        same = [i for i, (k, c, _, _, _) in enumerate(pool) if k == kind and c == context]
        # The unedited twin first, so an edited node cannot take the one an
        # unedited node needs.
        match = next((i for i in same if pool[i][2] == text), None)
        if match is None:
            match = next((i for i in same if any(a == b for a, b in zip(pool[i][3], operands))), None)
        if match is None:
            return text
        pool.pop(match)
    return None


#: The nodes a body-level `rescue` clause hangs from (a method's, class's,
#: module's or `do` block's body, or a `begin`).
_RUBY_RESCUE_BODIES = frozenset({"body_statement", "begin"})


def _ruby_rescue_clauses(source: str, language: str) -> list[int]:
    """The lines of the ``rescue`` clauses ``source`` has at the level of a
    body."""
    profile = _PROFILES[language]
    if profile.code_view is not None:
        return _ruby_rescue_clauses(_code_view(source, language), profile.code_view)
    if language != "ruby":
        return []
    return [
        node.start_point[0] + 1
        for node in _walk(_parse(source, language))
        if node.type == "rescue" and node.is_named and node.parent is not None
        and node.parent.type in _RUBY_RESCUE_BODIES
    ]


def _ruby_raw_material(source: str) -> tuple[Counter, Counter, dict[str, frozenset[str]]]:
    """What the two Ruby hazards below can be made of, as text multisets:
    every pair of parentheses with a loose node anywhere inside it, whatever
    the pair holds directly (an assignment, a call, the loose node itself),
    keyed by the pair's full text; and every ``rescue`` modifier whose body is
    a modifier statement, by text. Also, for each pair, the loose kinds
    inside it."""
    paired: Counter = Counter()
    rescued: Counter = Counter()
    nested: dict[str, frozenset[str]] = {}
    for node in _walk(_parse(source, "ruby")):
        if node.type == "parenthesized_statements":
            kinds = frozenset(k for inner in _walk(node) if (k := _ruby_loose(inner)) is not None)
            if kinds:
                key = node.text.decode("utf-8", "replace")
                paired[key] += 1
                nested[key] = nested.get(key, frozenset()) | kinds
        elif node.type == "rescue_modifier":
            body = node.child_by_field_name("body")
            if body is not None and body.type in _RUBY_MODIFIERS - {"rescue_modifier"}:
                rescued[node.text.decode("utf-8", "replace")] += 1
    return paired, rescued, nested


def _ruby_hazard(
    before: str, after: str, language: str, read_markers: tuple[str, ...] = ()
) -> tuple[str, ...] | None:
    """Which hazard a Ruby rewrite may have left, or ``None``: ``("changed",
    <changed kind>, <hazard kind>, <line>)``, ``("rescue", "changed" |
    "added", <line>)`` or ``("exposed", <node text>)``. Asked by where each
    hazard can come from, never by pairing.

    Two hazards. (1) A loose node -- a ``rescue``/``if``/``unless``/``while``/
    ``until`` modifier, or an ``and``/``or``/``not`` -- outside any pair (the
    whole condition of a header aside, where ``and``/``or``/``not`` mean the
    same without one): ``if (a rescue b) || <read>`` read ``if a rescue b``
    (Ruby rejects it), ``x = (a if b) && <read>`` read ``x = a if b``
    (``(x = a) if b``). (2) A ``rescue`` clause at the level of a body:
    deleting the dead modifier of ``x = 1 if <read> rescue nil`` left
    ``rescue nil``, and the statements after it became the body's rescue
    clause. tree-sitter reads every one of them without an error.

    The argument. A rewrite makes hazard (1) of kind K only by taking a pair
    away from around a K node, so a pair whose subtree holds K goes from the
    file as it was (by full text). A rewrite could MASK that: a pair of the
    same full text appearing elsewhere keeps the count (``(v = a rescue
    nil)`` with ``v`` inlined is ``(a rescue nil)``; ``(a rescue nil unless
    <read>)`` served false is ``(a rescue nil)``). But no rule writes a pair:
    neither the engine's Ruby rules nor this tool's Ruby rule files write
    ``(`` or ``)`` in any replacement, and its Ruby passes only delete code or
    write literals. So a pair can only appear by being changed from one the
    file had, and that pair, holding K too, went. Either way a pair holding K
    went or appeared, and the gate refuses whenever the rewritten file holds
    a loose node of such a kind outside a pair. Hazard (2) is made only out
    of a ``rescue`` modifier whose body is a modifier statement, by deleting
    that body; so whenever that material differs at all, any body-level
    ``rescue`` clause refuses. Nothing in the source vouches for a hazard: a
    twin deleted or rebuilt elsewhere can pair with anything. The cost is a
    refusal when a rewrite changes a pair beside the customer's own unrelated
    modifier or ``and``/``or`` of a kind the pair held (``log if b``,
    ``save or raise``), and the refusal says so.

    A header's whole ``and``/``or``/``not`` is no hazard when the source had
    that same node, by kind and whole text, alone in a pair that is a direct
    operand of an operator whose other operand reads the flag
    (:func:`_ruby_header_conditions`). Ruby's modifier and
    statement ``if``/``unless``/``while``/``until`` read their condition up
    to ``then``, ``do`` or the line's end, and bind more loosely than
    ``not``/``and``/``or``, so a whole condition that is exactly a former
    pair's content means what the pair did; a regrouping with a neighbour
    always adds text to the node (``if <read> && x && (a or b)`` read
    ``if x && a or b``, whose ``or`` is ``x && a or b``), so it never
    matches.

    The scope of the argument is what the transform engine's Ruby rules and
    this tool's Ruby rule files write (no ``replace`` of either holds a
    parenthesis) and what this tool's Ruby passes do (delete code, write
    literals); a rule or pass that wrote a pair of its own would fall outside
    it. Beyond it, each hazard must still be
    one the source had at that place (:func:`_ruby_exposed_statement`), and
    the rewrite may add no ``rescue`` clause: refusals only.
    """
    profile = _PROFILES[language]
    if profile.code_view is not None:
        return _ruby_hazard(
            _code_view(before, language), _code_view(after, language), profile.code_view, read_markers
        )
    if language != "ruby" or before == after:
        return None
    paired_before, rescued_before, nested_before = _ruby_raw_material(before)
    paired_after, rescued_after, nested_after = _ruby_raw_material(after)
    # The kinds an exposure can be of: every loose kind inside a pair that
    # went or appeared (by full text and count).
    kinds = {k for key in paired_before - paired_after for k in nested_before[key]} | {
        k for key in paired_after - paired_before for k in nested_after[key]
    }
    for kind, _, _, _, line in _ruby_exposed(after, _ruby_header_conditions(before, read_markers)):
        if kind in kinds:
            return ("changed", _ruby_kind_name(kind), _ruby_kind_name(kind), str(line))
    clauses = _ruby_rescue_clauses(after, "ruby")
    if clauses and rescued_before != rescued_after:
        return ("rescue", "changed", str(clauses[0]))
    if len(clauses) > len(_ruby_rescue_clauses(before, "ruby")):
        return ("rescue", "added", str(clauses[-1]))
    unmatched = _ruby_exposed_statement(before, after, "ruby")
    return ("exposed", unmatched) if unmatched is not None else None


def _ruby_local_flip(before: str, after: str, language: str) -> str | None:
    """The refusal for a rewrite that changed what a surviving Ruby read means: a bare
    identifier Ruby read as a local (an assignment to it came earlier in its scope,
    dead or not) that it now reads as a method call, or the reverse
    (:mod:`flag_cleanup.ruby_locals`)."""
    profile = _PROFILES[language]
    if profile.code_view is not None:
        return _ruby_local_flip(
            _code_view(before, language), _code_view(after, language), profile.code_view
        )
    if language != "ruby" or before == after:
        return None
    from flag_cleanup import ruby_locals

    try:
        found = ruby_locals.flipped_read(before, after, lambda source: _parse(source, "ruby"))
    except RecursionError:
        return "the file is nested too deeply to check that every local is still declared"
    if found is None:
        return None
    name, line, was_local = found
    if was_local:
        return (
            f"`{name}` (line {line}) was a local variable and would now be read as a method "
            "call: Ruby declares a local where its assignment appears, even one that never "
            "runs, and the removal deleted the assignment that declared it"
        )
    return f"`{name}` (line {line}) was a method call and would now be read as a local variable"


def _ruby_kind_name(kind: str) -> str:
    """How a refusal names a loose node's kind."""
    if kind.endswith("_modifier"):
        return f"`{kind.removesuffix('_modifier')}` modifier"
    return f"`{kind.split()[-1]}`"


def _native_parse_fails(source: str, language: str) -> bool:
    """Whether a real compiler for ``language`` rejects ``source``.

    Only Python has one to hand, and it is not a luxury there: the three ways a
    Python rewrite breaks — over-indent, dedent out of the enclosing block, and
    a block emptied of every statement — are all accepted without complaint by
    tree-sitter-python, so :func:`count_syntax_errors` returns 0 for source
    CPython will not run. Measured, in that order, against the outputs the fold
    rules produce when they are wrong.

    ``compile`` rather than ``ast.parse``, and the difference is load-bearing:
    **`ast.parse` accepts a `return` at module level.** "`return` outside
    function" is raised by the compiler, not the parser, so a fold that
    dedented a `return` clean out of its function — one of the three failure
    modes above, and the most likely one — sailed through `ast.parse`. Caught
    by `tests/test_syntax.py`, which is the reason that file exists; the
    original hand-check had used a case whose *next* line was also
    over-indented, so the refusal came from the wrong mechanism.

    ``ValueError`` joins ``SyntaxError`` because source containing a NUL byte
    raises it instead — rare, but it reaches the same conclusion.
    """
    if not _PROFILES[language].native_parser:
        return False
    try:
        # A candidate the gate may yet refuse (`True(view)`) draws a
        # SyntaxWarning; it is the gate's business, not the run log's.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            compile(source, "<gate>", "exec")
    except (SyntaxError, ValueError):
        return True
    return False


def _literal_residues(
    source: str, language: str, settled: frozenset[tuple[int, int]] = frozenset()
) -> int:
    """How many boolean literals in ``source`` sit where a fold stopped short.

    A residue measure, not a syntax check: the source parses perfectly well.
    What it catches is the fold that started and did not finish — the flag read
    replaced by ``True``, and then either the ``if`` around it left standing
    because the branch is too big to move, or the name it was bound to left
    standing because inlining it could not be proved safe. Both are worse than
    no output at all, because the flag key is gone from the file: every other
    check in this tool, and every later run, sees a clean removal, so the
    leftover is permanent.

    This is the residue the metamorphic suite already measures per case, raised
    to a gate for the one language whose rules can produce it.

    ``settled`` holds the ``(line, column)`` of Python assignments that are a
    finished fold (``python_fold.new_settled_bindings``), which are not counted.
    """
    profile = _PROFILES[language]
    # The one dispatch of the three that is load-bearing rather than tidy. A
    # template does not parse as a `case` under any grammar in play, so on this
    # side of the split there is nothing for `("when", "pattern")` to match —
    # and without it `<% when <read> %>` ships as `<% when true %>` with the
    # flag key already gone from the file, so no later run can revisit it. The
    # code view restores Ruby's entry verbatim.
    if profile.code_view is not None:
        return _literal_residues(_code_view(source, language), profile.code_view)
    if not profile.literal_residues and not profile.unfielded_literal_residues:
        return 0
    wanted = dict(profile.literal_residues)
    unfielded = profile.unfielded_literal_residues
    booleans = profile.boolean_nodes or _BOOLEAN_LITERALS

    def is_literal(node: Node) -> bool:
        node = _through_wrappers(node, profile)
        if profile.boolean_texts:
            return node.type == "identifier" and node.text in profile.boolean_texts
        return node.type in booleans

    # EVERY child in the field, not the first: a Swift condition list is one
    # `condition` field per clause, and the engine leaves
    # `if let x = lookup(), false` standing (folding it would drop the call)
    # with the literal in the SECOND clause.
    count = 0
    for node in _walk(_parse(source, language)):
        if node.type in _ENTRY_ASSIGNMENTS and _assigns_an_entry(node):
            continue
        if settled and node.type == "assignment" and (
            node.start_point[0] + 1, node.start_point[1]
        ) in settled:
            continue
        if node.type in wanted:
            count += sum(
                1 for condition in node.children_by_field_name(wanted[node.type])
                if is_literal(condition)
            )
        elif node.type in unfielded and node.named_child_count and is_literal(
            node.named_children[0]
        ):
            count += 1
    return count


def _swift_literal_ternaries(source: str) -> int:
    """How many Swift ternaries test a boolean literal (through parentheses)."""
    count = 0
    for node in _walk(_parse(source, "swift")):
        if node.type != "ternary_expression":
            continue
        condition = node.child_by_field_name("condition")
        while condition is not None and condition.type == "tuple_expression" and condition.named_child_count == 1:
            condition = condition.named_children[0]
        if condition is not None and condition.type == "boolean_literal":
            count += 1
    return count


#: Python's assignment statements, whose target may be an entry of a
#: container rather than a binding.
_ENTRY_ASSIGNMENTS = frozenset({"assignment", "augmented_assignment"})


def _attribute_residues(source: str, language: str, stored: frozenset[tuple[int, int]] = frozenset()) -> int:
    """Python boolean literals assigned to an attribute: ``self.on = True``, but for the
    ``(line, column)`` of ``stored``.

    Counted by :func:`_literal_residues` as well. Asked first only so that the
    refusal names what is left, since nothing here inlines an attribute.
    """
    if language != "python":
        return 0
    count = 0
    for node in _walk(_parse(source, language)):
        if node.type not in _ENTRY_ASSIGNMENTS:
            continue
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if (node.start_point[0] + 1, node.start_point[1]) in stored:
            continue
        if left is not None and left.type == "attribute" and right is not None:
            count += _through_wrappers(right, _PROFILES[language]).type in _BOOLEAN_LITERALS
    return count


def _dangling_names(before: str, after: str) -> bool:
    """Whether the rewrite left more code reading a name nothing binds than the source had
    (:mod:`flag_cleanup.python_dangling`). Imported here: that module reads Python through
    :mod:`flag_cleanup.python_view`, which imports this one."""
    from flag_cleanup import python_dangling

    return python_dangling.count(after) > python_dangling.count(before)


def _assigns_an_entry(assignment: Node) -> bool:
    """Whether ``assignment`` stores into a subscript: ``context["k"] = True``.

    That is a dict entry written as a statement, a complete fold for the same
    reason a ``pair`` value is. Nothing in the file reads it back by name, so
    there is nothing left to inline or to fold.
    """
    left = assignment.child_by_field_name("left")
    return left is not None and left.type == "subscript"


def _go_tagless_alternatives(source: str) -> int:
    """How many literals sit among SEVERAL values of a tagless Go ``case``.

    ``case n == 3, <read>:`` folds to ``case n == 3, true:``, an arm that
    always matches. The ``literal_residues`` row for ``expression_case`` sees a
    lone value only, since ``_through_wrappers`` deliberately does not pick one
    child out of a genuine list. Under a TAGLESS switch every value in the list
    is a condition of its own, so each literal among them is counted; under
    ``switch x`` they are values compared with ``x``, which this leaves alone.
    """
    count = 0
    for node in _walk(_parse(source, "go")):
        if node.type != "expression_switch_statement" or node.child_by_field_name("value"):
            continue
        for arm in node.named_children:
            values = arm.child_by_field_name("value") if arm.type == "expression_case" else None
            if values is None or values.type != "expression_list" or values.named_child_count < 2:
                continue
            count += sum(1 for value in values.named_children if value.type in _BOOLEAN_LITERALS)
    return count


def _swift_false_after_a_clause(source: str) -> int:
    """How many Swift condition-list clauses are a bare ``false`` after another.

    ``if ready(), false`` and ``if let x = lookup(), false`` run the clauses
    ahead of the ``false`` before the list stops, so the engine leaves the
    statement standing rather than drop that code. What it leaves is the flag
    half-removed. ``if`` and ``guard`` are counted by ``literal_residues`` as
    well; this asks first so the refusal says what is left. ``while`` is
    counted only here: a lone ``while true`` is a residue that ships, a
    ``while`` whose list can never pass is not. A ``false`` that is a binding's
    initialiser (``if let v = false``) follows ``=``, not ``,``, and is not
    counted.
    """
    count = 0
    for node in _walk(_parse(source, "swift")):
        if node.type not in ("if_statement", "guard_statement", "while_statement"):
            continue
        for clause in node.children_by_field_name("condition"):
            previous = clause.prev_sibling
            count += (
                clause.type == "boolean_literal"
                and clause.text == b"false"
                and previous is not None
                and previous.type == ","
            )
    return count


#: What may follow a bare Swift ``return`` in its statement list: a local
#: function, type or typealias and a ``guard`` start with a keyword no
#: expression can start with, and a compiler directive ends what the ``return``
#: reads (swiftc 6.0: ``return`` NEWLINE ``#if DEBUG`` NEWLINE ``log()`` runs
#: nothing). A binding qualifies only when it is plain (:func:`_swift_plain_binding`).
_SWIFT_INERT_AFTER_RETURN = frozenset({
    "function_declaration",
    "class_declaration",
    "protocol_declaration",
    "typealias_declaration",
    "guard_statement",
    "directive",
})


def _swift_plain_binding(node) -> bool:
    """A ``let``/``var`` that only stores.

    No ``lazy``, attribute or property wrapper, accessor or observer block, and
    not ``async let``: swiftc 6.0 links a plain local kept after a ``return``
    beside a local function that captures it, but not one of those.
    """
    value = node.child_by_field_name("value")
    for child in node.children:
        if child.is_named:
            if (value is None or child.id != value.id) and child.type not in (
                "value_binding_pattern", "pattern", "type_annotation", "ownership_modifier",
                "comment", "multiline_comment",
            ):
                return False
        elif child.type not in ("=", ",", ":"):
            return False
    return True


def _swift_live_after_bare_return(source: str) -> str | None:
    """A statement after a bare Swift ``return`` that is not inert there, or None.

    Swift reads ``return`` NEWLINE ``work()`` as ``return work()`` (swiftc 6.0
    only warns), so a statement left there is not dead code: it runs, as the
    value returned. Read off the parse tree alone: per ``statements`` list,
    every statement after a ``return`` with no ``result``, comments skipped and
    up to a directive, must be one of :data:`_SWIFT_INERT_AFTER_RETURN` or a
    plain binding. NOT differential, unlike the checks around it: a ``;`` in a
    comment once hid such a pair from a text test, and a pair the author wrote
    in a branch the removal deletes once masked an identical new one. A file
    that already had one is refused when the run changes it; swiftc warns on
    that code anyway.
    """
    for node in _walk(_parse(source, "swift")):
        if node.type != "statements":
            continue
        statements = [
            c for c in node.named_children if c.type not in ("comment", "multiline_comment")
        ]
        for i, jump in enumerate(statements):
            if (
                jump.type != "control_transfer_statement"
                or jump.child(0) is None
                or jump.child(0).type != "return"
                or jump.child_by_field_name("result") is not None
            ):
                continue
            for following in statements[i + 1 :]:
                if following.type == "directive":
                    break
                if following.type in _SWIFT_INERT_AFTER_RETURN or (
                    following.type == "property_declaration" and _swift_plain_binding(following)
                ):
                    continue
                return following.text.decode("utf-8", "replace")
    return None


def _swift_line_start_arguments(source: str) -> str | None:
    """A Swift call's or constructor's ``(``/``[`` arguments that start a line, or None.

    Swift never continues an expression into a ``(`` or ``[`` at the start of a
    line: there it begins a new statement. A parse tree that hangs such a
    bracket on the line above as its arguments is therefore not the program
    swiftc reads. The grammar used to build one after a condition's block,
    read as a trailing closure (``if ready() { return }`` NEWLINE
    ``[1].forEach { … }`` became one ``if`` subscripting the closure), and after
    a dotted name (``let p = a.b`` NEWLINE ``(c ?? d).run()`` became a
    constructor call); it now reads both as new statements, so this stands
    for any other tree that still does. A rewrite of that tree folds the wrong
    statement, so the check is NOT differential: a file holding one on either
    side of the rewrite is refused when the run changes it. Returns the
    bracketed line's text.
    """
    data = source.encode("utf-8")
    for node in _walk(_parse(source, "swift")):
        if node.type not in ("call_suffix", "constructor_suffix") or not node.named_children:
            continue
        arguments = node.named_children[0]
        if arguments.type != "value_arguments":
            continue
        line_start = data.rfind(b"\n", 0, arguments.start_byte) + 1
        if not data[line_start : arguments.start_byte].strip():
            end = data.find(b"\n", arguments.start_byte)
            return data[line_start : end if end != -1 else len(data)].decode(
                "utf-8", "replace"
            ).strip()
    return None


def _swift_awaited_literals(source: str) -> list[int]:
    """1-based lines of each ``await`` whose operand is a boolean literal.

    ``await true`` waits for nothing: swiftc warns, and fails under
    warnings-as-errors. The inliner writes it when it inlines an ``async let``
    bound to a read into the ``await`` that read the binding.
    """
    lines = []
    for node in _walk(_parse(source, "swift")):
        if node.type != "await_expression":
            continue
        operand = next((c for c in node.named_children if c.type not in ("comment", "multiline_comment")), None)
        while operand is not None and operand.type == "tuple_expression" and operand.named_child_count == 1:
            operand = operand.named_children[0]
        if operand is not None and operand.type == "boolean_literal":
            lines.append(node.start_point[0] + 1)
    return lines


def _swift_shared_bindings(source: str) -> dict[str, int]:
    """For each name a ``let``/``var`` binding several names declares, how many
    declarations bind it."""
    counts: Counter = Counter()
    root = _parse(source, "swift")
    shared: dict[str, None] = {}
    for node in _walk(root):
        if node.type == "property_declaration":
            patterns = [c for c in node.named_children if c.type == "pattern"]
            names = [_text_of(p) for p in patterns]
            for name in names:
                counts[name] += 1
            if len(patterns) > 1:
                shared.update(dict.fromkeys(names))
    return {name: counts[name] for name in shared}


def _text_of(node: Node) -> str:
    return node.text.decode("utf-8", "replace").strip()


def _swift_lost_shared_binding(before: str, after: str) -> str | None:
    """A name a multi-name ``let``/``var`` bound in ``before`` that ``after``
    binds fewer times yet still reads.

    The inliner deletes a declaration whose binding it inlined, the other
    names of ``let a = <read>, b = other()`` with it, leaving ``b`` unbound.
    """
    lost = [
        name
        for name, count in _swift_shared_bindings(before).items()
        if _swift_bindings_of(after, name) < count
    ]
    if not lost:
        return None
    reads = {
        _text_of(n)
        for n in _walk(_parse(after, "swift"))
        if n.type == "simple_identifier"
    }
    return next((name for name in lost if name in reads), None)


def _swift_shared_literal_bindings(source: str) -> list[tuple[str, int]]:
    """Each name a multi-name ``let``/``var`` binds to a boolean literal, with
    its line.

    The inliner leaves ``let legacy = <read>, count = other()`` standing as
    ``let legacy = true, count = other()``: deleting the declaration would
    unbind ``count``, so the literal stays bound and every read of ``legacy``
    with it. The flag key is gone from the file, so no later run could revisit
    the leftover.
    """
    found = []
    for node in _walk(_parse(source, "swift")):
        if node.type != "property_declaration":
            continue
        names = node.children_by_field_name("name")
        if len(names) < 2:
            continue
        values = node.children_by_field_name("value")
        if len(values) != len(names):
            continue
        for name, value in zip(names, values):
            if value.type == "boolean_literal":
                found.append((_text_of(name), name.start_point[0] + 1))
    return found


def _swift_bindings_of(source: str, name: str) -> int:
    return sum(
        1
        for node in _walk(_parse(source, "swift"))
        if node.type == "property_declaration"
        for c in node.named_children
        if c.type == "pattern" and _text_of(c) == name
    )


def _go_literal_ifs_with_initializer(source: str) -> int:
    """How many Go ``if`` statements carry an initializer and test a bare
    boolean literal: ``if v := prime(); true {…}``.

    The engine folds a literal ``if`` away, except when it has an initializer:
    that runs whatever the condition is and may bind names the branches use,
    so the engine leaves the statement standing rather than drop it. What is
    left builds and is correct, but the flag is only half removed: the dead
    branch stays, with everything it references.
    """
    count = 0
    for node in _walk(_parse(source, "go")):
        if node.type != "if_statement" or node.child_by_field_name("initializer") is None:
            continue
        condition = node.child_by_field_name("condition")
        while condition is not None and condition.type == "parenthesized_expression" and condition.named_child_count == 1:
            condition = condition.named_children[0]
        if condition is not None and condition.type in ("true", "false"):
            count += 1
    return count


def _go_literal_decided_conditions(source: str) -> int:
    """How many Go ``if`` and ``for`` conditions a literal OPERAND decides:
    ``x && false``, ``x || true``, through parentheses and nested chains of
    the same operator (``ts_dead_code._constant_truth``'s set).

    The engine folds such a condition when ``x`` cannot run code (names,
    literals, operators) and keeps it when ``x`` holds a call, since folding
    would drop the call. What it keeps is the flag half-removed: the branch
    the literal makes dead (the body under ``&& false``, the ``else`` under
    ``|| true``) stays with everything it references, and nothing downstream
    says so, because it builds and ``go vet`` is clean. A bare literal is not
    counted here: beside an initializer, ``_go_literal_ifs_with_initializer``
    counts it.
    """
    count = 0
    for node in _walk(_parse(source, "go")):
        if node.type in ("if_statement", "for_clause"):
            condition = node.child_by_field_name("condition")
        elif node.type == "for_statement":
            # `for cond { … }`: the condition is an unfielded child.
            condition = next(
                (c for c in node.named_children if c.type not in ("for_clause", "range_clause", "block", "comment")),
                None,
            )
        else:
            continue
        inner = condition
        while inner is not None and inner.type == "parenthesized_expression" and inner.named_child_count == 1:
            inner = inner.named_children[0]
        if inner is not None and inner.type == "binary_expression" and ts_dead_code._constant_truth(condition) is not None:
            count += 1
    return count


#: The multi-way guards whose literal arms `literal_residues` cannot express.
#: The engine finishes both; these count what it leaves. Kotlin's subject-less
#: ``when { true -> … }`` and the TypeScript family's ``switch (true) { case
#: true: … }`` are the same construct as Go's tagless switch, Ruby's
#: subject-less ``case`` and PHP's ``switch (true)``, and had the same gap: the
#: built-ins fold the ``if`` family only, so the read was left as a literal arm
#: and SHIPPED with the flag key gone from the file — neither language had a
#: residue entry for it, so nothing could revisit it.
#:
#: Not a ``literal_residues`` row, for two reasons that are both measured. The
#: Kotlin grammar parses a boolean literal as a plain ``identifier``, so a
#: node-TYPE test cannot tell ``true`` from any name; and in both languages the
#: residue is a literal arm under a guard with NO SUBJECT, while the same arm
#: under ``when (x)``/``switch (x)`` is a complete fold comparing a value. A
#: (node type, field) pair can say neither. Each counts EVERY literal arm under
#: a subject-less guard, not only the shapes the engine rewrites, which is what
#: keeps a decline safe: every arm the engine leaves — a fall-through it cannot
#: rule out, a ``default:`` above the flag's arm, an arm listing several
#: conditions — is refused here instead of shipped.
_MULTIWAY_LITERAL_ARMS: dict[str, Callable[[str], int]] = {
    "kt": kotlin_when_arms.literal_arms,
    "go": _go_tagless_alternatives,
    **{
        language: (lambda source, language=language: ts_switch_arms.literal_arms(source, language))
        for language in _TS_LANGUAGES
    },
}


def _multiway_literal_arms(source: str, language: str) -> int:
    count = _MULTIWAY_LITERAL_ARMS.get(language)
    return count(source) if count is not None else 0


def _through_wrappers(node: Node, profile: _Profile) -> Node:
    """``node``, descended through any transparent wrapper this grammar adds.

    Only follows a wrapper holding EXACTLY ONE named child: `(1)` parenthesises
    one expression, but Go's `case 1, 2:` is an `expression_list` of two and is
    not a single value at all, so descending into it would report whichever
    child happened to come first. A multi-child wrapper is therefore returned
    as-is and simply fails the literal test above.
    """
    while node.type in profile.transparent_nodes and node.named_child_count == 1:
        node = node.named_children[0]
    return node


def _null_literal_comparisons(source: str, language: str) -> int:
    """Boolean literals compared against ``null`` — output that does not compile.

    The residue of inlining a BOXED binding that guards itself against null,
    which is the ordinary reason anyone writes `Boolean` rather than `boolean`:

        Boolean on = client.boolVariation("KEY", c, false);
        if (on != null && on) { … }          ->   if (true != null) { … }

    `error: bad operand types for binary operator '!='` — a primitive against
    `<null>`. Like :func:`_literal_statements` this is a syntax check wearing a
    residue check's clothes: it PARSES, so neither the engine's self-check nor
    the differential error count can see it, and it is a type error one layer
    below everything else Gate 1 reaches — the `await true` blind spot again.

    REFUSED rather than repaired, deliberately. `true != null` reduces to
    `true`, but the `if` around it would then want collapsing and the branch
    below that — the whole cascade the engine has already finished and left.
    Re-implementing it here to salvage one shape is a worse trade than one
    uncleaned file, and a refusal is reported rather than silent.

    Either operand order and both operators, because the check is on the PAIR:
    `null == false` is the false treatment's version and a codebase that writes
    Yoda comparisons produces it.
    """
    profile = _PROFILES[language]
    if not profile.null_comparison_is_fatal:
        return 0
    booleans = profile.boolean_nodes or _BOOLEAN_LITERALS
    total = 0
    for node in _walk(_parse(source, language)):
        if node.type != "binary_expression":
            continue
        operator = node.child_by_field_name("operator")
        if operator is None or operator.text not in (b"==", b"!="):
            continue
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            continue
        sides = {
            _through_wrappers(left, profile).type,
            _through_wrappers(right, profile).type,
        }
        if "null_literal" in sides and sides & booleans:
            total += 1
    return total


#: Per grammar: the guard node, and whether a ``false`` guard is itself a
#: compile error. javac rejects `case String s when false` wherever it stands
#: ("a guard that is a constant expression with value 'false'"); C# accepts it.
_GUARDS = {"java": ("guard", True), "csharp": ("when_clause", False)}


def _guard_literal(guard: Node) -> str | None:
    """``"true"``/``"false"`` when ``guard``'s condition is that literal, else None."""
    named = [c for c in guard.named_children if c.type != "comment"]
    condition = named[-1] if named else None
    while condition is not None and condition.type == "parenthesized_expression":
        inner = [c for c in condition.named_children if c.type != "comment"]
        condition = inner[0] if len(inner) == 1 else None
    if condition is None:
        return None
    # Java names the literal by its value; C# has one node type for both.
    if condition.type in ("true", "false"):
        return condition.type
    if condition.type == "boolean_literal" and condition.text in (b"true", b"false"):
        return condition.text.decode()
    return None


def _is_catch_all(case: Node, language: str) -> bool:
    """Whether a later arm or label is the switch's unguarded catch-all.

    C#: a ``_`` arm or a ``default:`` section. Java: a ``default`` label,
    which has no named child.
    """
    if language == "java":
        return case.type == "switch_label" and case.named_child_count == 0
    if case.type == "switch_expression_arm":
        named = [c for c in case.named_children if c.type != "comment"]
        return len(named) == 2 and named[0].type == "discard"
    return case.type == "switch_section" and bool(case.children) and (
        case.children[0].type == "default"
    )


def _later_cases(guard: Node, language: str) -> list[Node]:
    """The arms (C#) or labels (Java) after the one ``guard`` belongs to."""
    arm = guard.parent
    if arm is None:
        return []
    if language == "java":
        rule = arm.parent
        block = rule.parent if rule is not None else None
        if block is None:
            return []
        return [
            label
            for sibling in block.named_children
            if sibling.start_byte >= rule.end_byte
            for label in sibling.named_children
            if label.type == "switch_label"
        ]
    container = arm.parent
    if container is None:
        return []
    return [
        c
        for c in container.named_children
        if c.start_byte >= arm.end_byte and c.type in ("switch_expression_arm", "switch_section")
    ]


def _constant_guards(source: str, language: str) -> int:
    """Pattern guards left holding a literal the compiler acts on.

    ``case X when <read>`` folds to ``case X when true``, and both compilers
    read a constant ``true`` guard as NO guard. ``X`` then subsumes every later
    case it covers, and each of those stops compiling: CS8510/CS8120 in C#,
    "dominated by a preceding case label" from javac. The source compiled only
    because the guard was not constant, so nothing above can see it.

    Which later cases ``X`` covers depends on types, so any later case counts
    except the catch-all (``_``, ``default``): an arm worth guarding leaves
    values out, so the catch-all still has something to match. The engine
    deletes a later case with the SAME pattern, which is the shape a flag
    usually leaves (``X when <read> => new, X => old``); what it leaves is
    counted here. Refused rather than repaired, for the reason it is left.

    Java also rejects a constant ``false`` guard outright. The engine deletes
    an arrow rule holding one; a colon-form label (``case X when false:``),
    which a label above can fall into, is left and counted.
    """
    entry = _GUARDS.get(language)
    if entry is None:
        return 0
    guard_type, false_is_fatal = entry
    total = 0
    for node in _walk(_parse(source, language)):
        if node.type != guard_type:
            continue
        literal = _guard_literal(node)
        if literal == "false" and false_is_fatal:
            total += 1
        elif literal == "true" and any(
            not _is_catch_all(case, language) for case in _later_cases(node, language)
        ):
            total += 1
    return total


def _literal_statements(source: str, language: str) -> int:
    """How many boolean literals in ``source`` stand ALONE as a statement.

    A syntax check wearing a residue check's clothes. ``true;`` parses — that
    is the whole problem — but it does not COMPILE in Java or Go, so unlike
    :func:`_literal_residues` this is not a fold that stopped short; it is
    output the customer's build rejects outright.

    It exists because a flag read is not always read for its value. A warm-up
    call made for the SDK's exposure event, and far more commonly a Mockito
    ``verify(client).boolVariation("KEY", ctx, false);``, are whole statements
    whose only content is the read. Replacing the read with a literal leaves
    the literal holding the statement up by itself.

    Nothing else here can see it. Piranha's own post-transform check and this
    module's :func:`count_syntax_errors` both ask tree-sitter, and tree-sitter
    is content: ``(expression_statement (true))``, no ERROR node, in both
    grammars. C# is the instructive contrast — its grammar DOES reject the
    shape, so the engine aborts and the language never reaches this gate, which
    is why the tool's only fixture for a mock-framework read was written for
    the one language that could not exhibit the bug.

    Go's ``go`` and ``defer`` take the read as their operand the same way
    (``go client.BoolVariation(…)``), and ``go true`` is the same failure:
    tree-sitter reads ``(go_statement (true))`` with no ERROR node, ``go build``
    says ``expression in go must be function call``. Those two kinds exist only
    in the Go grammar.

    Differential like everything else: a file that somehow already contained
    one is judged on the rest, and only a rewrite that ADDS one is refused.
    """
    profile = _PROFILES[language]
    if not profile.literal_statement_is_fatal:
        return 0
    return sum(
        1
        for node in _walk(_parse(source, language))
        if node.type in _LITERAL_HOLDING_STATEMENTS
        and node.named_child_count == 1
        and node.named_children[0].type in _BOOLEAN_LITERALS
        and not _is_arrow_value(node)
    )


#: What a Java ``switch`` expression hangs under. A ``switch`` statement hangs under a
#: block, a colon case, a label or an unbraced body instead.
_SWITCH_VALUE_PLACES = frozenset(
    {
        "argument_list",
        "array_initializer",
        "assignment_expression",
        "binary_expression",
        "cast_expression",
        "lambda_expression",
        "parenthesized_expression",
        "return_statement",
        "ternary_expression",
        "unary_expression",
        "variable_declarator",
        "yield_statement",
    }
)


def _is_arrow_value(statement: Node) -> bool:
    """Whether ``statement`` is the value of an arrow case in a Java ``switch`` expression.

    ``default -> true;`` holds the same node as the statement ``true;``. In a switch
    expression it is the value of the case and compiles; in a ``switch`` statement it
    does not.
    """
    while (rule := statement.parent) is not None and rule.type == "switch_rule":
        switch = rule.parent.parent if rule.parent is not None else None
        place = switch.parent if switch is not None else None
        if place is None or place.type != "expression_statement":
            return place is not None and place.type in _SWITCH_VALUE_PLACES
        # `case 1 -> switch (x) { ... };`: a value if the case around it takes one.
        statement = place
    return False


def _emptied_arrow_cases(source: str, language: str) -> int:
    """Java arrow cases that lost their body to the ``default`` after them.

    ``case 1 -> default -> x;`` has no ERROR node: the grammar reads a lambda whose
    parameter is named ``default``. That is a keyword, so it never compiles. A lost body
    before another ``case``, or before a ``}``, is an ERROR.
    """
    if language != "java":
        return 0
    return sum(
        node.type == "lambda_expression"
        and (name := node.child_by_field_name("parameters")) is not None
        and name.text == b"default"
        for node in _walk(_parse(source, language))
    )


#: The call nodes of the languages :func:`_literal_statements` judges.
_CALL_NODES = frozenset({"call_expression", "method_invocation"})

#: What running code inside a call's receiver or arguments looks like: a call, or a Java `new`.
_RUNS_CODE = _CALL_NODES | {"object_creation_expression"}


def _discarded_read_holding_call(
    source: str, language: str, read_markers: tuple[str, ...]
) -> tuple[int, str] | None:
    """The first statement of ``source`` that is nothing but a call reading the flag,
    whose receiver or arguments hold another call: ``(line, text)``, else ``None``.

    The cause of a literal left standing as a statement when the read's value is
    discarded: the fold itself only deletes such a statement when nothing in it
    runs code, so one that calls something is kept as a literal and refused here.
    Names it, instead of the symptom, in the reason.
    """
    if not _PROFILES[language].literal_statement_is_fatal:
        return None
    for node in sorted(_walk(_parse(source, language)), key=lambda n: n.start_byte):
        if node.type not in _LITERAL_HOLDING_STATEMENTS or node.named_child_count != 1:
            continue
        call = node.named_children[0]
        if call.type not in _CALL_NODES or _is_arrow_value(node):
            continue
        text = call.text.decode("utf-8", "replace")
        if not reads_flag(text, read_markers):
            continue
        if any(inner.type in _RUNS_CODE and inner.id != call.id for inner in _walk(call)):
            flat = " ".join(text.split())
            return node.start_point[0] + 1, flat if len(flat) <= 100 else flat[:97] + "..."
    return None


#: Statements whose whole content may be the read, and so the literal after a
#: fold: :func:`_literal_statements`.
_LITERAL_HOLDING_STATEMENTS = frozenset({"expression_statement", "go_statement", "defer_statement"})


def _lost_side_effects(source: str, language: str) -> int:
    """Count the side-effect-bearing fields in ``source`` that must be preserved.

    Differential like everything else here, and the direction matters: a
    rewrite may not REDUCE this count. Only Go has an entry — its `if`
    initializer, which executes regardless of the condition, so folding the
    `if` away silently drops it.

    Deliberately a count of the FIELD rather than a check on the surrounding
    statement: it is the initializer that must survive, and counting it
    directly makes the check indifferent to which rule removed it. That is what
    lets one gate cover both a rule of ours and a built-in of the engine's.
    """
    profile = _PROFILES[language]
    if not profile.preserved_fields:
        return 0
    wanted = dict(profile.preserved_fields)
    return sum(
        1
        for node in _walk(_parse(source, language))
        if node.type in wanted and node.child_by_field_name(wanted[node.type]) is not None
    )


#: Statements after which control cannot continue in the same block. Small and
#: conservative on purpose: an omission costs a missed repair, while a wrong
#: entry would delete a statement the customer's build considers reachable.
#:
#: ``break`` and ``continue`` belong here, labelled or not: each transfers
#: control out of the list it sits in, so nothing after it in that list can run
#: (JLS 14.22 says the same of both). They were missing, and the fold reaches
#: them as easily as a ``return``: ``if (<read>) { break outer; } a();`` leaves
#: ``break outer; a();`` on the true treatment, which ``javac`` rejects and
#: ESLint's ``no-unreachable`` fails. Whether a ``break`` lets a LOOP complete
#: is a separate question, answered by :func:`_escapes`.
_TERMINAL_STATEMENTS = frozenset(
    {"return_statement", "throw_statement", "break_statement", "continue_statement"}
)


#: Loops whose ``condition`` the fold can turn into a constant. An
#: ``enhanced_for_statement`` (``for (X x : xs)``) has no condition to fold and
#: is deliberately absent, as is any loop form the grammar spells differently.
_CONDITION_LOOPS = frozenset({"while_statement", "for_statement", "do_statement"})

#: Constructs that swallow an unlabelled ``break``, so one inside them does not
#: escape an enclosing loop. Measured: a ``break`` bound by a nested ``switch``
#: leaves the outer ``while (true)`` infinite, and ``javac`` says so.
_BREAKABLE = _CONDITION_LOOPS | frozenset(
    {"enhanced_for_statement", "switch_expression", "switch_statement"}
)


@dataclass(frozen=True)
class _Dialect:
    """The node names the unreachable-statement pass reads out of one grammar.

    A second registry beside :data:`_PROFILES` rather than more fields on it,
    because the two do not partition the languages the same way: `ts`/`tsx`/`js`
    have no profile row ON PURPOSE (see :data:`_TS_LANGUAGES`) and still need
    this pass, while Java and Dart have a row each and share one vocabulary.
    Keying the pass off the profile alone is precisely what left the TypeScript
    family unable to reach it (#2807).

    ``parse`` is the grammar's own parser rather than :func:`_parse`, which can
    only find a grammar through a profile.

    ``blocks`` is what abruptness recurses INTO; ``statement_lists`` is what can
    hold a FOLLOWING sibling. Java spells both with one node type, which is why
    they were one thing until TypeScript arrived — there a module body and a
    ``case:`` arm hold statements without being blocks.
    """

    parse: Callable[[str, str], Node]
    blocks: frozenset[str]
    statement_lists: frozenset[str]
    #: Nodes sitting BETWEEN an ``if``'s ``alternative`` field and the statement
    #: it holds. Empty where the field points straight at the statement.
    else_wrappers: frozenset[str]
    #: What a label parses as, on both ``break`` and ``labeled_statement``.
    label_nodes: frozenset[str]
    #: Constructs that swallow an unlabelled ``break``, so one inside them does
    #: not escape an enclosing loop.
    breakable: frozenset[str]
    #: Whether a loop the fold made DEAD (``while (false)``) is also rejected.
    #: Separate from the rest because it is the one part of this pass the
    #: toolchains disagree about — see :data:`_TS_DIALECT`.
    dead_loop_is_fatal: bool
    #: Whether ``var`` and function declarations are HOISTED: visible from the
    #: whole enclosing function, so one the fold strands after a ``return``,
    #: ``break`` or ``continue`` can still be read from code that runs. Such a
    #: function is never deleted (``no-unreachable`` ignores it too), and a
    #: ``var`` loses only its initialiser. Only the TypeScript family hoists.
    hoists: bool = False
    #: Statements after which nothing in the same list runs. Java adds
    #: ``yield``, which ends a switch-rule block the way ``return`` ends a
    #: method; Dart spells a generator's ``yield`` with the same node type, and
    #: that one hands a value back and carries on.
    terminals: frozenset[str] = _TERMINAL_STATEMENTS


#: Dart's, and Java's below: the Dart profile records that every node name here
#: is present and identical in that grammar, which is why it needed the flag and
#: no new code. The one difference is ``yield`` (see ``terminals``).
_DART_DIALECT = _Dialect(
    parse=_parse,
    blocks=frozenset({"block"}),
    statement_lists=frozenset({"block"}),
    else_wrappers=frozenset(),
    label_nodes=frozenset({"identifier"}),
    breakable=_BREAKABLE,
    dead_loop_is_fatal=True,
)

_JAVA_DIALECT = replace(
    _DART_DIALECT, terminals=_TERMINAL_STATEMENTS | {"yield_statement"}
)

#: The TypeScript family's. Four node names differ from Java's and each was
#: measured against the grammar rather than read off a reference:
#:
#: * a block is ``statement_block``;
#: * ``alternative`` points at an ``else_clause`` that wraps the arm, so
#:   reading the field without unwrapping finds a node type abruptness knows
#:   nothing about and silently strands nothing;
#: * a module body (``program``) and a ``case:`` arm (``switch_case`` /
#:   ``switch_default``) hold statements directly — the same containers
#:   :data:`ts_syntax._STATEMENT_CONTAINERS` had to learn about for ASI fusion,
#:   for the same structural reason;
#: * a label is a ``statement_identifier``, not an ``identifier``, and reading
#:   the wrong one makes a labelled ``break`` look unlabelled — which would
#:   delete a statement the customer's build considers reachable.
#:
#: ``dead_loop_is_fatal`` is OFF, and that is the one place this dialect stops
#: short of Java's. Membership of this pass at all was decided the way Dart's
#: was, by running the real toolchain: ``no-unreachable`` is in
#: ``eslint:recommended`` and is an ERROR, and it fires on every shape the true
#: treatment emits — a stranded statement after a folded ``if``/``else``, after
#: ``while (true)``, after ``do … while (true)``, at a module's top level and
#: inside a ``case:``. It says nothing about ``while (false) { … }`` or
#: ``for (…; false; …) { … }``, which is what the FALSE treatment emits, so
#: this pass neither counts nor deletes them. They are not lint-clean all the
#: same: ``no-constant-condition`` rejects both (and a ``do … while`` on either
#: literal, and ``for (; true; )``), which an earlier version of this comment
#: missed. The engine deletes the dead ``while`` and most dead ``for`` loops,
#: :mod:`flag_cleanup.ts_dead_code` the ``for`` it declines and the ``do``, and
#: whatever is still left is refused by Gate 1
#: (``ts_dead_code.constant_condition_loops``).
_TS_DIALECT = _Dialect(
    parse=ts_syntax._parse,
    blocks=frozenset({"statement_block"}),
    statement_lists=frozenset(
        {"statement_block", "program", "switch_case", "switch_default"}
    ),
    else_wrappers=frozenset({"else_clause"}),
    label_nodes=frozenset({"statement_identifier"}),
    # `for_in_statement` is this grammar's spelling of BOTH `for…of` and
    # `for…in`, and is the analogue of Java's `enhanced_for_statement`. There is
    # no switch EXPRESSION in this language, so Java's third entry has no twin.
    breakable=_CONDITION_LOOPS | frozenset({"for_in_statement", "switch_statement"}),
    dead_loop_is_fatal=False,
    hoists=True,
)


def _unreachable_dialect(language: str) -> _Dialect | None:
    """How to read ``language``'s grammar for this pass, or None if it is off there.

    The single place that decides whether unreachable code is fatal in a
    language. For a profile language the decision stays on the profile, next to
    that language's other measured decisions; for the TypeScript family, which
    has no profile, membership IS the branch below. Both routes end here so the
    count and the repair can never disagree about a language — which is the way
    a check of this shape usually rots.
    """
    profile = _PROFILES.get(language)
    if profile is not None:
        if not profile.unreachable_is_fatal:
            return None
        return _JAVA_DIALECT if language == "java" else _DART_DIALECT
    return _TS_DIALECT if language in _TS_LANGUAGES else None


def unreachable_is_fatal(language: str) -> bool:
    """Whether ``language``'s build rejects a statement that can never run.

    The question :func:`remove_unreachable_statements` is scoped by, for a
    caller that only needs the answer: the pull request names the engine's own
    deletions of such statements in exactly these languages.
    """
    return _unreachable_dialect(language) is not None


def _loop_condition_literal(loop: Node) -> str | None:
    """``"true"``/``"false"`` when ``loop``'s condition is that literal, else None.

    Descends only through PARENTHESES, never through an arbitrary single-child
    wrapper: `while (!false)` means `while (true)`, and a generic descent would
    read the `false` under the negation and call the loop dead. Java spells a
    `while`'s condition as a `parenthesized_expression` and a `for`'s as the
    bare expression, so both need handling.
    """
    condition = loop.child_by_field_name("condition")
    while condition is not None and condition.type == "parenthesized_expression":
        named = [c for c in condition.named_children if c.type != "comment"]
        condition = named[0] if len(named) == 1 else None
    if condition is None or condition.type not in _BOOLEAN_LITERALS:
        return None
    return condition.type


def _escapes(loop: Node, dialect: _Dialect) -> bool:
    """Whether a ``break`` inside ``loop`` exits ``loop`` itself.

    JLS 14.21: a loop whose condition is the constant ``true`` completes
    normally exactly when a reachable ``break`` exits it. Both halves were
    measured with ``javac``, and both directions matter — claiming an escape
    that is not there ships a build the customer cannot compile, while missing
    one deletes a statement their build considers reachable.

    An unlabelled ``break`` binds to the innermost enclosing loop or switch, so
    one swallowed by a nested construct is not an escape. A labelled ``break``
    is an escape only when the label is ``loop``'s OWN — ``break outer;`` aimed
    at an enclosing statement transfers control past this loop rather than out
    of its bottom, and the statement after it stays unreachable.
    """
    own_labels: set[bytes] = set()
    parent = loop.parent
    while parent is not None and parent.type == "labeled_statement":
        label = next(
            (c for c in parent.named_children if c.type in dialect.label_nodes), None
        )
        if label is not None and label.text is not None:
            own_labels.add(label.text)
        parent = parent.parent

    for node in _walk(loop):
        if node.type != "break_statement":
            continue
        label = next(
            (c for c in node.named_children if c.type in dialect.label_nodes), None
        )
        if label is not None:
            if label.text in own_labels:
                return True
            continue
        enclosing = node.parent
        while enclosing is not None and enclosing.type not in dialect.breakable:
            enclosing = enclosing.parent
        if enclosing is not None and enclosing.id == loop.id:
            return True
    return False


def _completes_abruptly(node: Node | None, dialect: _Dialect) -> bool:
    """Whether control can never fall out of the bottom of ``node``.

    Mirrors the shape of JLS 14.21 rather than implementing it: a block is
    abrupt if its last statement is, and an ``if`` is abrupt only when it has an
    ``else`` AND both arms are — which is exactly the rule that makes the
    statement after an ``if``/``else`` unreachable.

    A loop the fold made INFINITE is abrupt for the same reason and was the
    same failure one construct over (#2701): `while (<read>)` on the true
    treatment becomes `while (true)`, and whatever followed it stops compiling.
    """
    if node is None:
        return False
    # An `else_clause` is not a statement, it CONTAINS one. Unwrapping here
    # rather than at the `alternative` lookup keeps the recursion's own
    # `else if` step covered by the same line.
    while node.type in dialect.else_wrappers:
        inner = [c for c in node.named_children if c.type != "comment"]
        if len(inner) != 1:
            return False
        node = inner[0]
    if node.type in dialect.terminals:
        return True
    if node.type in _TRY_STATEMENTS:
        return _try_completes_abruptly(node, dialect)
    if node.type in dialect.blocks:
        statements = [c for c in node.named_children if c.type != "comment"]
        return bool(statements) and _completes_abruptly(statements[-1], dialect)
    if node.type == "if_statement":
        return _completes_abruptly(
            node.child_by_field_name("consequence"), dialect
        ) and _completes_abruptly(node.child_by_field_name("alternative"), dialect)
    if node.type in _CONDITION_LOOPS:
        return _loop_runs_forever(node) and not _escapes(node, dialect)
    return False


#: A try statement, in every grammar this pass reads; Java's resource form too.
_TRY_STATEMENTS = frozenset({"try_statement", "try_with_resources_statement"})


def _try_completes_abruptly(node: Node, dialect: _Dialect) -> bool:
    """Whether control can never fall out of the bottom of a try statement.

    JLS 14.21 again: a ``try`` completes normally when its body or any catch
    block does AND its finally block does. So it is abrupt when its finally
    block is, or when its body and every catch block are. The fold reaches
    this through the body: ``try { if (<read>) { return a; } b(); }`` leaves
    ``try { return a; }``, and the statement after the ``try`` stops compiling.

    The grammars hang a catch block in two places. Java and TypeScript put it
    inside a ``catch_clause``; Dart puts it beside one, as a block directly
    under the ``try`` (an ``on E { … }`` arm has no ``catch_clause`` at all).
    Both are collected, and the body is told apart by its field.
    """
    body = node.child_by_field_name("body")
    handlers: list[Node | None] = []
    for child in node.named_children:
        if child.type == "finally_clause":
            blocks = [c for c in child.named_children if c.type in dialect.blocks]
            if blocks and _completes_abruptly(blocks[-1], dialect):
                return True
        elif child.type == "catch_clause":
            catch_body = child.child_by_field_name("body")
            if catch_body is None:
                # Dart: the block follows the clause as a sibling, below.
                continue
            handlers.append(catch_body)
        elif child.type in dialect.blocks and (
            body is None or child.id != body.id
        ):
            handlers.append(child)
    return _completes_abruptly(body, dialect) and all(
        _completes_abruptly(h, dialect) for h in handlers
    )


def _loop_runs_forever(loop: Node) -> bool:
    """Whether ``loop``'s condition always holds.

    A ``for`` with NO condition counts, and the TypeScript cascade is why: it
    rewrites ``for (init; true; update)`` to ``for (init; ; update)``, since
    ``eslint:recommended`` rejects the constant, so the infinite loop the fold
    made reaches this pass with its condition already gone. The grammars spell
    the gap differently — Java omits the field, TypeScript fills it with an
    ``empty_statement`` — and both mean ``true``.
    """
    if _loop_condition_literal(loop) == "true":
        return True
    # Dart holds its header in a `for_loop_parts` child, so no Dart `for` has
    # a `condition` field at all: reading the missing field as `true` made
    # every Dart loop infinite and deleted the live code after it.
    if loop.type != "for_statement" or any(
        child.type == "for_loop_parts" for child in loop.children
    ):
        return False
    condition = loop.child_by_field_name("condition")
    return condition is None or condition.type == "empty_statement"


def _unreachable_statements(source: str, language: str) -> int:
    """Statements in ``source`` that a preceding statement makes unreachable.

    Folding a flag out of the last arm of a chain turns ``else if (true)`` into
    a plain ``else``. Both arms then return, so anything after the chain becomes
    unreachable — and in Java that is a compile **error** (JLS 14.21), not a
    warning:

        CheckoutRouter.java:30: error: unreachable statement

    Which makes it the failure class this tool exists to avoid: a
    ready-for-review pull request whose branch does not build. It reached a real
    PR against a real repository before this check existed, and no other gate
    could see it — the output parses, strands no keyword and leaves no literal.

    Scoped by :func:`_unreachable_dialect`, which currently admits Java, Dart
    and the TypeScript family. Elsewhere the identical rewrite compiles and
    behaves correctly, and refusing there would trade a working pull request
    for no pull request — the point of this gate is that these languages have
    no working version to trade.

    **TypeScript was on the wrong side of that line for as long as the line
    existed (#2807),** on the strength of a claim recorded here that ESLint
    "says nothing". It does: ``no-unreachable`` is in ``eslint:recommended``
    and is an ERROR, so the pull request this Action opens did not go green.
    The lesson is the one the Dart profile already records — decide membership
    by RUNNING the language's standard gate, not by reading a severity word.

    Counting rather than flagging keeps it differential with everything else in
    this module: source that already had unreachable code (it happens, behind
    ``if (DEBUG)``-style constants) stays eligible, and only a rewrite that adds
    to the count is refused.
    """
    return len(_unreachable_statement_nodes(source, language)) + _unrepairable_loops(
        source, language
    )


def _unrepairable_loops(source: str, language: str) -> int:
    """Dead loops that must be REFUSED rather than deleted (#2701).

    `for (init; false; update) <body>` never runs its body — but its
    INITIALISER does, so deleting the statement would destroy a side effect,
    which is precisely what :func:`_lost_side_effects` exists to prevent
    elsewhere. There is no safe repair (removing only the body leaves
    `for (…; false; …) { }`, which `javac` rejects for the same reason), so it
    is counted here, where Gate 1 refuses on it and the repair never sees it.

    A `while` is deleted rather than counted: its condition is the only thing
    that would have run and the fold has already reduced that to a literal. The
    asymmetry between the two is the whole reason this is a separate function.
    """
    dialect = _unreachable_dialect(language)
    if dialect is None or not dialect.dead_loop_is_fatal:
        return 0
    return sum(
        1
        for node in _walk(dialect.parse(source, language))
        if node.type == "for_statement" and _loop_condition_literal(node) == "false"
    )


def _unreachable_statement_nodes(source: str, language: str) -> list[Node]:
    """The stranded statements themselves — what :func:`_unreachable_statements` counts.

    Split out so the same walk can both judge a rewrite and repair it: counting
    them in one place and re-deriving them somewhere else is how the two answers
    drift apart.

    One rule, asked of every statement LIST: after the first statement that
    completes abruptly, nothing in that list is reachable. Asking it of the list
    rather than of an ``if`` or a loop is what makes a folded early return
    (``return newA(); return oldA();``) visible — it contains neither, and was
    invisible in EVERY language, Java included, until #2807.
    """
    dialect = _unreachable_dialect(language)
    if dialect is None:
        return []
    stranded: list[Node] = []
    for node in _walk(dialect.parse(source, language)):
        # A `while` the fold emptied is dead in its ENTIRETY, so the statement
        # itself is what goes. Deleting only the body leaves `while (false) { }`,
        # which is the same compile error — measured, along with
        # `while (false);`, whose body is merely an empty statement. A label
        # goes with its loop: nothing outside the loop can jump to it. What
        # the statement becomes is :func:`_dead_loop_replacement`'s call.
        if (
            dialect.dead_loop_is_fatal
            and node.type == "while_statement"
            and _loop_condition_literal(node) == "false"
        ):
            while node.parent is not None and node.parent.type == "labeled_statement":
                node = node.parent
            stranded.append(node)
            continue
        # Everything else is ONE rule applied to statement LISTS, because a
        # statement list is the only thing that can hold a following sibling:
        # once a statement completes abruptly, every statement after it in the
        # same list is unreachable. Asking it of the list rather than of each
        # construct is what makes `return newA(); return oldA();` visible —
        # the shape a folded early return leaves, which is a `javac` error and
        # an ESLint `no-unreachable` error alike, and which the previous form
        # could not see because it only ever asked the question of an `if` or a
        # loop (#2807). An `else if`'s inner `if_statement` hangs off the outer
        # one — off the enclosing `if_statement` in Java, off an `else_clause`
        # in TypeScript, neither of which is a statement list — so a chain is
        # still counted once, at the top, rather than once per arm.
        if node.type not in dialect.statement_lists:
            continue
        siblings = [c for c in node.named_children if c.type != "comment"]
        abrupt = next(
            (i for i, c in enumerate(siblings) if _completes_abruptly(c, dialect)),
            None,
        )
        if abrupt is not None:
            stranded.extend(
                c for c in siblings[abrupt + 1 :] if not _hoisted_and_harmless(c, dialect)
            )
    return stranded


_HOISTED_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})


def _hoisted_and_harmless(node: Node, dialect: _Dialect) -> bool:
    """A stranded declaration that must stay, and that no gate objects to.

    A function declaration and a ``var`` without initialisers are hoisted, so
    code above them can still use them, and ``no-unreachable`` ignores both.
    A ``var`` WITH an initialiser is reported, so it is still stranded; the
    repair keeps its declaration and drops only the initialiser
    (:func:`_hoisted_replacement`).
    """
    if not dialect.hoists:
        return False
    if node.type in _HOISTED_FUNCTIONS:
        return True
    return node.type == "variable_declaration" and all(
        d.child_by_field_name("value") is None
        for d in node.named_children
        if d.type == "variable_declarator"
    )


#: Where a dead Java or Dart loop can simply go: lists of statements, where
#: one fewer is always valid. Java's ``case`` group falls through whether or
#: not it holds a statement, so deleting from it changes nothing.
_LOOP_STATEMENT_LISTS = frozenset(
    {
        "block",
        "constructor_body",
        "switch_block_statement_group",
        "switch_statement_case",
        "switch_statement_default",
    }
)

#: Dart's ``case`` and ``default``. Dart 3 runs an EMPTY case into the next
#: one's body, so a case must not be emptied.
_DART_CASES = frozenset({"switch_statement_case", "switch_statement_default"})


def _dead_loop_replacement(node: Node, dialect: _Dialect) -> bytes | None:
    """What a dead Java or Dart loop (or the label holding one) becomes; None deletes it.

    Anywhere but a statement list the loop is the BODY of something, an
    unbraced ``if``, ``else`` or loop, and deleting it would make the next
    statement that body instead: ``if (c) while (false) x(); b();`` would run
    ``b()`` only when ``c``. It becomes ``{}``, which both compilers accept
    without a warning. A Dart case whose only statement it is becomes
    ``break;``, which keeps the case from running the next one's body.
    """
    loop = node
    while loop is not None and loop.type == "labeled_statement":
        loop = loop.named_children[-1] if loop.named_children else None
    if (
        not dialect.dead_loop_is_fatal
        or loop is None
        or loop.type != "while_statement"
        or _loop_condition_literal(loop) != "false"
    ):
        return None
    parent = node.parent
    if parent is None or parent.type not in _LOOP_STATEMENT_LISTS:
        return b"{}"
    if parent.type in _DART_CASES:
        colon = next(i for i, c in enumerate(parent.children) if c.type == ":")
        statements = [
            c for c in parent.children[colon + 1 :] if c.is_named and c.type != "comment"
        ]
        if [(c.start_byte, c.end_byte) for c in statements] == [(node.start_byte, node.end_byte)]:
            return b"break;"
    return None


def _hoisted_replacement(
    node: Node, dialect: _Dialect, stranded: list[Node], kept: set[tuple[int, bytes]]
) -> bytes | None:
    """``var a = 1, b = f();`` -> ``var a, b;``; None to delete ``node`` outright.

    The name stays declared for the code above it that may read it, and the
    initialiser, which could never run, goes. A destructuring pattern has no
    such short form, so it is left in place, and Gate 1 refuses the file.
    """
    if not dialect.hoists:
        return None
    if node.type != "variable_declaration":
        return ts_hoisted_names.replacement(node, stranded, kept)
    names = []
    for declarator in node.named_children:
        if declarator.type == "comment":
            continue
        name = declarator.child_by_field_name("name")
        if declarator.type != "variable_declarator" or name is None or name.type != "identifier":
            return node.text or b""
        names.append(name.text or b"")
    return b"var " + b", ".join(names) + b";"


def _expand_to_whole_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a byte range to swallow its line when nothing else shares it.

    Deleting only the statement's own span leaves the indentation that preceded
    it and the newline that followed, i.e. a blank line where the statement was.
    Widening is conditional: a statement sharing its line with live code (``a();
    return b();``) takes only its own span, so the neighbour survives untouched.
    """
    line_start = data.rfind(b"\n", 0, start) + 1
    line_end = data.find(b"\n", end)
    line_end = len(data) if line_end == -1 else line_end + 1
    before_is_blank = data[line_start:start].strip() == b""
    after_is_blank = data[end : line_end - 1 if line_end > end else line_end].strip() == b""
    if before_is_blank and after_is_blank:
        return line_start, line_end
    return start, end


def remove_unreachable_statements(
    before: str, after: str, language: str
) -> tuple[str, list[str]]:
    """Delete statements the fold stranded; return the new source and their text.

    Folding a flag out of the last arm of a chain turns ``else if (true)`` into a
    plain ``else``; folding ``if (<read>) { return a; }`` leaves a bare
    ``return a;``. Either way whatever followed becomes unreachable — a compile
    **error** in Java (JLS 14.21), which is why this ran as a refusal before: a
    ready-for-review pull request whose branch does not build is the failure
    class this tool exists to avoid. In the TypeScript family the branch builds
    and ``eslint:recommended`` fails it instead, which costs the customer the
    same green check.

    Deleting them is sound in a way that deleting ordinary code is not: javac
    itself proves the statements can never execute, so removing them cannot
    change behaviour. What it does cost is the author's intent — a trailing
    ``return false;`` was somebody's fall-through default — so every statement
    removed is returned here and named in the pull request body. Silent is the
    one thing this must not be.

    Two conservative rules:

    * **Scoped by :func:`_unreachable_dialect`, exactly as the count is** — one
      decision serving both, so a language can never be repaired without being
      counted or counted without being repaired. Every language outside it
      compiles the same output and behaves correctly; deleting their statements
      would be a behaviour-neutral edit nobody asked for.
    * **Nothing is touched if ``before`` already had unreachable statements.**
      Then this cannot tell which are the fold's and which the customer's, and
      guessing would delete code the flag removal had nothing to do with.

    Iterated to a fixpoint, because removal can strand more: a block whose last
    live statement goes becomes abrupt itself, which can strand what follows the
    construct containing it. That is javac's own analysis, and stopping after
    one pass would leave a file that still does not compile.
    """
    if _unreachable_dialect(language) is None:
        return after, []
    if _unreachable_statements(before, language):
        return after, []
    removed: list[str] = []
    data = after.encode("utf-8")
    # Bounded purely as a runaway guard: each round strictly shrinks the file,
    # so it terminates on its own.
    dialect = _unreachable_dialect(language)
    assert dialect is not None
    for _ in range(10):
        nodes = _unreachable_statement_nodes(data.decode("utf-8"), language)
        kept: set[tuple[int, bytes]] = set()
        replacements = {
            (n.start_byte, n.end_byte): _dead_loop_replacement(n, dialect)
            or _hoisted_replacement(n, dialect, nodes, kept)
            for n in nodes
        }
        # A `var` this cannot shorten (a destructuring pattern) comes back as
        # its own text: leave it, and let the count refuse the file.
        spans = [
            span
            for span in _outermost(list(replacements))
            if replacements[span] != data[span[0] : span[1]]
        ]
        if not spans:
            break
        for start, end in sorted(spans, reverse=True):
            removed.append(data[start:end].decode("utf-8"))
            replacement = replacements[(start, end)]
            if replacement is not None:
                data = data[:start] + replacement + data[end:]
                continue
            wide_start, wide_end = _expand_to_whole_lines(data, start, end)
            if language == "dart":
                wide_start, wide_end = _dart_blank_lines(data, wide_start, wide_end)
            data = data[:wide_start] + data[wide_end:]
    return data.decode("utf-8"), removed


_BLANK_LINE = re.compile(rb"[ \t]*\r?\n")


def _dart_blank_lines(data: bytes, start: int, end: int) -> tuple[int, int]:
    """Widen a deleted run of whole Dart lines so ``dart format`` would leave
    what is left as it is.

    The formatter removes a blank line just inside a block's ``{`` or ``}``
    and keeps at most one blank line in a row, and Flutter CI commonly runs
    it with ``--set-exit-if-changed``. Deleting the last statements of a
    block leaves the blank line above them against the ``}``; deleting one
    between two blank lines leaves two in a row. Each is closed by taking
    those blank lines with the deletion. Only ``{``/``}`` count as edges: a
    statement list also ends at a ``case`` label, which the formatter
    leaves alone.
    """
    if not (start == 0 or data[start - 1 : start] == b"\n") or data[end - 1 : end] != b"\n":
        return start, end
    below = end
    while match := _BLANK_LINE.match(data, below):
        below = match.end()
    above = start
    while (
        above > 0
        and (previous := data.rfind(b"\n", 0, above - 1) + 1) < above
        and not data[previous:above].strip()
    ):
        above = previous
    if data[below:].lstrip(b" \t").startswith(b"}"):
        return above, end
    if data[:above].rstrip().endswith(b"{"):
        return start, below
    if above < start:
        # Blank above, so any blank below would make two.
        return start, below
    return start, end


_PARENTHESES = frozenset({"parenthesized_expression", "tuple_expression"})


def _swift_dead_loops(source: str) -> list[Node]:
    """Swift's ``while false`` loops, the condition read through parentheses."""
    data = source.encode("utf-8")
    loops = []
    for node in _walk(_root_node(source, "swift")):
        if node.type != "while_statement":
            continue
        condition = node.child_by_field_name("condition")
        while condition is not None and condition.type in _PARENTHESES:
            inner = [c for c in condition.named_children if c.type != "comment"]
            condition = inner[0] if len(inner) == 1 else None
        if (
            condition is not None
            and condition.type == "boolean_literal"
            and data[condition.start_byte : condition.end_byte] == b"false"
        ):
            loops.append(node)
    return loops


def _swift_deletable(loop: Node) -> bool:
    """Whether deleting ``loop`` keeps the file valid and its meaning intact.

    Only from a ``statements`` list, never a labelled loop (the label is a
    SIBLING statement here, possibly with comments between the two), and never
    from a ``case``, which Swift rejects once it is left empty.
    """
    parent = loop.parent
    if parent is None or parent.type != "statements":
        return False
    previous = loop.prev_named_sibling
    while previous is not None and previous.type in ("comment", "multiline_comment"):
        previous = previous.prev_named_sibling
    if previous is not None and previous.type == "statement_label":
        return False
    return parent.parent is None or parent.parent.type != "switch_entry"


def remove_dead_loops(before: str, after: str, language: str) -> tuple[str, list[str]]:
    """Delete the Swift dead loop the engine leaves; return the new source and its text.

    The engine deletes a loop its own fold made dead (``while (false)``, Go's
    ``for false``, Ruby's ``until true``) in every language's cascade, and its
    summary names the rule, which is how the pull request lists it. Its Swift
    rules decline one position this side can still finish: a loop with a
    comment directly above it. A query cannot look past a run of comments for
    a label the loop might carry; :func:`_swift_deletable` can. Every other
    language is the engine's alone, so this is a no-op outside Swift.

    Nothing is touched if ``before`` already had a dead loop: then this cannot
    tell the fold's from the customer's own.
    """
    if language != "swift" or after == before or _swift_dead_loops(before):
        return after, []
    loops = [n for n in _swift_dead_loops(after) if _swift_deletable(n)]
    if not loops:
        return after, []
    data = after.encode("utf-8")
    removed: list[str] = []
    for start, end in sorted(_outermost([(n.start_byte, n.end_byte) for n in loops]), reverse=True):
        removed.append(data[start:end].decode("utf-8"))
        wide_start, wide_end = _expand_to_whole_lines(data, start, end)
        data = data[:wide_start] + data[wide_end:]
    return data.decode("utf-8"), removed


def _outermost(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Drop any span contained in another, so deletions cannot overlap.

    A stranded statement can itself contain an ``if`` that strands statements
    inside it. Removing the inner one first and then the outer one would splice
    at offsets the first deletion has already moved.
    """
    return [
        span
        for span in spans
        if not any(
            other != span and other[0] <= span[0] and span[1] <= other[1]
            for other in spans
        )
    ]


#: Stubbing entry points that take the flag read AS AN ARGUMENT, split by the
#: bracket their library uses. Both lists are deliberately short: a name here
#: costs an over-refusal when a customer happens to own a function by that name
#: and a read folds into it, so only names whose whole purpose is to receive a
#: DESCRIPTION of a call are listed. `whenever` precedes `when` for reading
#: order only — each alternative requires its own bracket immediately after, so
#: `whenever(` can never be matched by the `when` entry.
_MOCK_STUBBING_PAREN_NAMES = ("whenever", "when", "given")

#: The brace form is MockK's, where the read is the sole expression of a
#: trailing lambda (`every { <read> } returns true`). mockito-kotlin's
#: `on { <read> }` is counted separately, below. It is a separate list
#: because the two spellings are not interchangeable in any of these libraries,
#: and accepting either bracket for either name would widen the match for no
#: gain.
_MOCK_STUBBING_BRACE_NAMES = ("coEvery", "every", "coVerify", "verify")

#: The arrow form is mocktail's (Dart), where the read is the body of a
#: no-argument lambda (`when(() => <read>)`). Folding the read leaves the lambda
#: standing, so the literal sits behind `() =>` rather than directly in the
#: parentheses. `verify` and `verifyNever` are listed for this form only:
#: neither takes a bare call in any library here. `verifyNever` precedes
#: `verify` for reading order only, as above.
_MOCK_STUBBING_ARROW_NAMES = ("verifyNever", "verify", "when")

#: Languages whose mocking libraries pass a REAL call to the DSL. Go is absent
#: because `literal_residues` catches its gomock shape structurally, and C#
#: because `rules/csharp.toml`'s expression-tree filter stops the fold before
#: it happens. Python was measured not to fold into argument position at all,
#: and Ruby and PHP name the method as a symbol or string
#: (`receive(:bool_variation)`, `shouldReceive('boolVariation')`) so the read
#: never reaches the DSL. Swift has no such library surface in the rules.
_MOCK_STUBBING_DSL_LANGUAGES = frozenset({"java", "kt", "dart", "ts", "tsx", "js"})

#: What may sit between two tokens of a stub: whitespace and comments
#: (`` when(/* flag */ true) ``, a ``// why`` line inside the parentheses).
_STUB_GAP = r"(?:\s|/\*(?:[^*]|\*(?!/))*\*/|//[^\n]*)*"

#: mockito-kotlin's ``on { <read> }`` exists only inside a ``mock { }`` or
#: ``stub { }`` lambda from ``org.mockito.kotlin``, which a file using it must
#: import. ``on { … }`` is also an ordinary name for a DSL callback in
#: production code (``rule("x").on { … }``), where a folded literal is correct
#: output, so this form is counted only in a Kotlin source that names the
#: package.
_KOTLIN_ON_STUBBED_LITERAL = re.compile(
    r"\bon\s*\{" + _STUB_GAP + r"(?:true|false)" + _STUB_GAP + r"\}"
)


def _stubbed_literal_pattern(paren_names: str) -> re.Pattern[str]:
    # Kotlin may give the entry point explicit type arguments
    # (`` `when`<Boolean>(true) ``); Java puts them before the name, which the
    # bare-name match already reads past. A trailing comma is Kotlin's
    # (`whenever(\n    <read>,\n)`, the default ktlint layout).
    gap = _STUB_GAP
    return re.compile(
        paren_names + rf"(?:{gap}<[^<>()]*(?:<[^<>()]*>[^<>()]*)*>)?{gap}\({gap}(?:true|false){gap},?{gap}\)"
        r"|\b(?:" + "|".join(_MOCK_STUBBING_BRACE_NAMES) + rf")\s*\{{{gap}(?:true|false){gap}\}}"
        r"|\b(?:" + "|".join(_MOCK_STUBBING_ARROW_NAMES) + rf")\s*\({gap}\(\s*\)\s*(?:async\s*)?=>"
        rf"{gap}(?:true|false){gap},?{gap}\)"
    )


_MOCK_STUBBED_LITERAL = _stubbed_literal_pattern(
    r"\b(?:" + "|".join(_MOCK_STUBBING_PAREN_NAMES) + r")"
)

#: Kotlin's bare ``when`` is the language's own keyword: ``when (<read>) {
#: true -> …; false -> … }`` folds to ``when (true) { … }``, which stubs
#: nothing. Mockito's ``when`` can only be called with backticks there, so
#: that is the spelling counted, as :func:`mock_stubs.in_test_double` does.
_KOTLIN_MOCK_STUBBED_LITERAL = _stubbed_literal_pattern(
    r"(?:\b(?:"
    + "|".join(name for name in _MOCK_STUBBING_PAREN_NAMES if name != "when")
    + r")|`when`)"
)


def _mock_stubbed_literals(source: str, language: str) -> int:
    """Boolean literals sitting where a mocking DSL wanted a CALL.

    The #2714 shape in the four languages where it COMPILES:

        when(client.boolVariation("KEY", ctx, false)).thenReturn(true)
        ->  when(true).thenReturn(true)

    Mockito, BDDMockito, mockito-kotlin, MockK and mockito-dart all stub by
    passing a real call and capturing the invocation it registers, so the TEXT
    of the read is the payload — exactly the property that makes C#'s
    `Setup(c => …)` untouchable. Folding it away leaves a stub that no longer
    stubs anything: the test then throws at run time or, worse, passes
    vacuously, and the flag key is gone from the file so no later run looks
    again.

    Go has the same bug and is NOT handled here — `literal_residues` catches it
    structurally, because `true.Return(true)` is broken Go by construction. No
    equivalent exists for these four. C#'s discriminator (the read's receiver
    is the lambda's own parameter) does not transfer either, because none of
    these libraries takes a lambda: they take the call itself. What is left is
    the entry point's NAME, so this check is a small keyed list, chosen
    deliberately over a structural query rather than for want of one.

    Text-anchored on purpose. The four grammars disagree underneath — Kotlin
    spells a boolean literal as a plain `identifier`, Dart hangs the argument
    off a `selector`, Java uses `argument_list`, TS `arguments` — so the
    structural form would be four queries and four ways to silently stop
    guarding, which is the failure mode `rules/csharp.toml` documents for an
    uncaptured `not_enclosing_node`. The differential is what makes text safe
    here: a match inside a pre-existing string or comment is counted in BOTH
    treatments and cancels, and this tool only deletes and folds, so it cannot
    introduce one.

    REFUSED rather than repaired, like every other check in this module. The
    read could in principle be left alone instead — that is what C# does, and
    it is the better OUTPUT — but doing it here would mean a name-keyed filter
    per name per language in five rule files, with no `#any-of?` to collapse
    them (the engine accepts and ignores it), and the csharp rules argue
    against name-matching on principle. A loud refusal costs the customer this
    flag's diff; the alternative costs them a test that silently stopped
    asserting.

    Most stubs never reach this check any more. :mod:`flag_cleanup.mock_stubs`
    reads them off the customer's bytes BEFORE the engine and resolves every
    one whose literal decides it — the stub goes, or its whole test does — so
    the engine never sees them. What arrives here is what that pass could not
    decide, and the refusal is still the right answer for it.
    """
    if language not in _MOCK_STUBBING_DSL_LANGUAGES:
        return 0
    if language == "kt":
        count = len(_KOTLIN_MOCK_STUBBED_LITERAL.findall(source))
        if "org.mockito.kotlin" in source:
            count += len(_KOTLIN_ON_STUBBED_LITERAL.findall(source))
        return count
    return len(_MOCK_STUBBED_LITERAL.findall(source))


#: Mockito's stubber form, ``doReturn(true).`when`(mock).read("k")``: the read
#: stands as its own statement, on what the stubber's ``when`` returns. The
#: openers (Mockito's ``do…`` and BDDMockito's ``will…``) and the names of
#: their ``when``.
_KOTLIN_STUBBER_OPENERS = frozenset(
    {"doReturn", "doThrow", "doAnswer", "doNothing", "doCallRealMethod",
     "willReturn", "willThrow", "willAnswer", "willDoNothing", "willCallRealMethod"}
)
_KOTLIN_STUBBER_WHENS = frozenset({"`when`", "whenever", "given"})


def _kotlin_callee_name(call: Node) -> str | None:
    if call.type != "call_expression" or not call.named_children:
        return None
    callee = call.named_children[0]
    if callee.type == "navigation_expression" and callee.named_children:
        callee = callee.named_children[-1]
    return callee.text.decode("utf-8", "replace") if callee.type == "identifier" else None


def _kotlin_stubber_reads(source: str, read_markers: tuple[str, ...] = ()) -> int:
    """How many Mockito stubber-form stubs in Kotlin ``source`` stub a read of the flag.

    One is a call ``<opener>(…).<when>(…).<member>(…)`` (:data:`_KOTLIN_STUBBER_OPENERS`,
    :data:`_KOTLIN_STUBBER_WHENS`, any qualifier or ``lenient()`` before the
    opener) whose member and arguments read the flag (:func:`reads_flag`;
    every one, with no ``read_markers``). The rule that deletes a discarded
    read deletes such a stub with its read, and nothing is left for
    :func:`_mock_stubbed_literals` to count. The test-double pre-pass has
    already resolved every stub its literal decides, so one the rewrite still
    deletes is one it left undecided: a setup method's stub of the removed
    value, or a test that stubs both values. Counted on the tree, so a comment
    or a string spelling one does not count, and nothing else named ``when``
    or ``given`` does (a RestAssured chain, a Kotest container).
    """
    if not any(opener in source for opener in ("doReturn", "doThrow", "doAnswer", "doNothing", "doCallReal", "will")):
        return 0
    root = _parse(source, "kt")
    data = source.encode("utf-8")
    count = 0
    for node in _walk(root):
        if node.type != "call_expression" or not node.named_children:
            continue
        callee = node.named_children[0]
        if callee.type != "navigation_expression" or len(callee.named_children) != 2:
            continue
        stubber, member = callee.named_children
        if member.type != "identifier" or _kotlin_callee_name(stubber) not in _KOTLIN_STUBBER_WHENS:
            continue
        when_callee = stubber.named_children[0]
        if when_callee.type != "navigation_expression" or len(when_callee.named_children) != 2:
            continue
        if _kotlin_callee_name(when_callee.named_children[0]) not in _KOTLIN_STUBBER_OPENERS:
            continue
        if read_markers and not reads_flag(data[member.start_byte : node.end_byte].decode("utf-8", "replace"), read_markers):
            continue
        count += 1
    return count


#: Annotations that make a Java method run around the tests rather than as one.
_JAVA_SETUP_ANNOTATIONS = frozenset(
    {"BeforeEach", "BeforeAll", "Before", "BeforeClass", "BeforeMethod", "BeforeTest", "BeforeSuite"}
)
_STUB_VALUE = re.compile(r"\s*\.\s*(?:thenReturn|willReturn)\(\s*(true|false)?\s*([^)]*)")

#: Why a folded stub could not be decided, in the order they are reported.
_STUB_SHAPE_REASONS = (
    (
        "setup",
        "a setup method stubs the value the flag no longer has, so there is no one test to delete",
    ),
    (
        "both",
        "one test stubs both values of the flag, so the stub of the removed value cannot be told "
        "from the one that stays",
    ),
    (
        "nonliteral",
        "a stub answers with something other than a plain true or false literal, so "
        "which branch it pins is not known",
    ),
)


def _java_stub_shapes(source: str) -> dict[str, int]:
    """How many folded Java stubs (``when(true)``) are of each undecidable shape.

    ``setup``: in a method that runs around the tests (``@BeforeEach``…), or
    outside any method. ``both``: a method holding stubs that answer ``true``
    and ``false``. ``nonliteral``: a stub whose answer is not a literal. The
    shapes are exclusive, in that order.
    """
    root = _parse(source, "java")
    data = source.encode("utf-8")
    found: list[tuple[Node | None, str | None]] = []
    for match in _MOCK_STUBBED_LITERAL.finditer(source):
        start = len(source[: match.start()].encode("utf-8"))
        node = root.descendant_for_byte_range(start, start)
        while node is not None and node.type not in ("method_declaration", "constructor_declaration"):
            node = node.parent
        answer = _STUB_VALUE.match(source, match.end())
        if answer is None:
            value = None
        elif answer.group(1) and not answer.group(2).strip():
            value = answer.group(1)
        else:
            value = "?"
        found.append((node, value))
    answers: dict[int, set[str | None]] = {}
    for node, value in found:
        if node is not None:
            answers.setdefault(node.id, set()).add(value)
    shapes = {"setup": 0, "both": 0, "nonliteral": 0}
    for node, value in found:
        if node is None:
            shapes["setup"] += 1
            continue
        modifiers = next((c for c in node.children if c.type == "modifiers"), None)
        names = set()
        for annotation in modifiers.named_children if modifiers is not None else ():
            name = annotation.child_by_field_name("name")
            if annotation.type in ("annotation", "marker_annotation") and name is not None:
                names.add(data[name.start_byte : name.end_byte].decode("utf-8").rsplit(".", 1)[-1])
        if names & _JAVA_SETUP_ANNOTATIONS:
            shapes["setup"] += 1
        elif {"true", "false"} <= answers[node.id]:
            shapes["both"] += 1
        elif value in (None, "?"):
            shapes["nonliteral"] += 1
    return shapes


def _stub_refusal(before: str, after: str, language: str) -> str:
    """The reason a folded stub is refused, naming its shape where it is known."""
    generic = "a test double now stubs a literal where the flag read was"
    if language != "java":
        return generic
    now, was = _java_stub_shapes(after), _java_stub_shapes(before)
    named = [text for shape, text in _STUB_SHAPE_REASONS if now[shape] > was[shape]]
    return f"{generic}: " + "; ".join(named) if named else generic


#: What follows a value to read a member of it. PHP's `.` joins strings, and
#: its members are `->`.
_MEMBER_ACCESS = re.compile(rb"\s*(?:\?\.|&\.|\.(?![.\d])|\[)")
_PHP_MEMBER_ACCESS = re.compile(rb"\s*(?:\?->|->|::)")
_BOOLEAN_WORDS = frozenset({b"true", b"false", b"True", b"False"})


def _literal_members(source: str, language: str) -> int:
    """Boolean literals with a member read off them: ``true.on``, ``True.x``.

    A read whose result is an object (GrowthBook's ``useFeature('k').on``, an
    NSubstitute ``sub.Read("k").Returns(…)``) folds to one. It parses, and in
    JavaScript it even runs, as ``undefined``, which takes the branch the flag
    turned off. Asked of the tree's leaves, so a string or a comment spelling
    one does not count, and a member named ``true`` (``x.true.y``) neither.
    """
    view = _PROFILES.get(language) and _PROFILES[language].code_view
    if view is not None:
        source, language = _code_view(source, language), view
    root = ts_syntax._parse(source, language) if language in _TS_LANGUAGES else _parse(source, language)
    data = source.encode("utf-8")
    pattern = _PHP_MEMBER_ACCESS if language == "php" else _MEMBER_ACCESS
    return sum(
        1
        for node in _walk(root)
        if node.child_count == 0
        and data[node.start_byte : node.end_byte] in _BOOLEAN_WORDS
        and "string" not in node.type
        and "comment" not in node.type
        and data[max(0, node.start_byte - 1) : node.start_byte] != b"."
        and (found := pattern.match(data, node.end_byte)) is not None
        and not _next_statement(node, found.group(), language)
    )


def _next_statement(node: Node, between: bytes, language: str) -> bool:
    """Whether the ``[`` after a literal opens a statement of its own.

    A line end ends a Ruby, Python, Go or Swift statement, so ``v = True`` above
    ``[a, b]`` indexes nothing unless the grammar reads it as one (Python inside
    brackets). It does not end a JavaScript one.
    """
    return (
        language in ("ruby", "python", "go", "swift")
        and between.endswith(b"[")
        and b"\n" in between
        and (node.parent is None or node.parent.type not in ("element_reference", "subscript"))
    )


#: Wrappers that change a value's type, not its identity: ``(read() as T)``,
#: ``read()!``, ``read() satisfies T``, ``(read())``.
_VALUE_TRANSPARENT = frozenset(
    {"parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression", "type_assertion"}
)
_DESTRUCTURING_PATTERNS = frozenset({"object_pattern", "array_pattern"})


def _structural_literal_uses(source: str, language: str) -> int:
    """TS/JS boolean literals consumed STRUCTURALLY rather than as a boolean.

    A read whose result is an object folds to a literal wherever it stands, and
    only a few positions accept a boolean there. Counted: the initializer or
    default of an object/array destructuring (``const {value} = true``,
    ``[a] = true``, ``({a} = true) =>``), the object of a member, subscript or
    optional access, the callee of a call or tagged template, the target of
    ``new``, a spread, the iterable of ``for..of``/``for..in`` and the right of
    ``in``. Each parses; each fails ``tsc`` or yields ``undefined`` at run time.
    The member forms with a leading ``.``/``?.``/``[`` are also in
    :func:`_literal_members`; this is the closed list of tree positions.
    """
    if language not in _TS_LANGUAGES:
        return 0
    root = ts_syntax._parse(source, language)
    count = 0
    for node in _walk(root):
        if node.type not in ("true", "false"):
            continue
        child, parent = node, node.parent
        while parent is not None and parent.type in _VALUE_TRANSPARENT:
            child, parent = parent, parent.parent
        if parent is None:
            continue
        kind = parent.type

        def is_field(name: str) -> bool:
            held = parent.child_by_field_name(name)
            return held is not None and held.id == child.id

        if kind in ("variable_declarator", "assignment_expression", "assignment_pattern", "required_parameter", "optional_parameter"):
            pattern = parent.child_by_field_name("left" if kind in ("assignment_expression", "assignment_pattern") else "name" if kind == "variable_declarator" else "pattern")
            value_field = "right" if kind in ("assignment_expression", "assignment_pattern") else "value"
            if is_field(value_field) and pattern is not None and pattern.type in _DESTRUCTURING_PATTERNS:
                count += 1
        elif kind in ("member_expression", "subscript_expression"):
            count += is_field("object")
        elif kind == "call_expression":
            count += is_field("function")
        elif kind == "new_expression":
            count += is_field("constructor")
        elif kind == "spread_element":
            count += 1
        elif kind == "for_in_statement":
            count += is_field("right")
        elif kind == "binary_expression":
            operator = parent.child_by_field_name("operator")
            count += is_field("right") and operator is not None and operator.type == "in"
    return count


def _called_literals(source: str, language: str) -> int:
    """Python boolean literals used where a callable must be: ``@True``,
    ``True(view)`` and ``method_decorator(True, …)``.

    A read named in ``accessors`` that is really a decorator factory folds to
    one. It parses, so nothing else here sees it, and the module raises
    ``TypeError`` when it is imported, or the call when it runs.
    """
    if language != "python":
        return 0
    count = 0
    for node in _walk(_parse(source, language)):
        if node.type == "decorator":
            inner = [c for c in node.named_children if c.type != "comment"]
            count += len(inner) == 1 and _bare(inner[0]).type in ("true", "false")
        elif node.type == "call":
            function = node.child_by_field_name("function")
            if function is None:
                continue
            if _bare(function).type in ("true", "false"):
                count += 1
                continue
            name = function.child_by_field_name("attribute") if function.type == "attribute" else function
            arguments = node.child_by_field_name("arguments")
            if (
                name is not None
                and name.text == b"method_decorator"
                and arguments is not None
                and arguments.named_children
                and _bare(arguments.named_children[0]).type in ("true", "false")
            ):
                count += 1
    return count


def _bare(node: Node) -> Node:
    """``node`` without the parentheses around it."""
    while node.type == "parenthesized_expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    return node


def transform_broke_syntax(before: str, after: str, language: str) -> bool:
    """Whether rewriting ``before`` into ``after`` produced invalid source.

    Delegates ts/tsx to :mod:`flag_cleanup.ts_syntax`, which carries four checks
    for hazards specific to that grammar. For every other language this is the
    differential checks documented at the top of this module. Two checks run
    AHEAD of that delegation because they are keyed by language rather than by
    grammar and must reach the TS family as well; see the comments on them.

    Every check is differential — ``after`` is judged against ``before``, never
    against an absolute standard — so a file that was already unusual stays
    eligible and only a NEW breakage is refused. That is also what keeps the
    native parse honest across interpreter versions: source using syntax this
    Python does not know fails both parses and is judged on the other checks.

    An unsupported language is a programming error and raises, rather than
    returning ``False`` — a gate that silently passes everything is worse than
    no gate, because the run still reports the rewrite as checked.
    """
    return refusal_reason(before, after, language) is not None


# Strings the engine writes into a file as a hand-off between its own rules and
# deletes again before it finishes. One that is still in the output means a rule
# did not complete, so the rewrite is refused. Every marker the engine adds joins
# this tuple.
ENGINE_MARKERS: tuple[str, ...] = ("fc-jsx-spread",)


_ERB_TAG_RE = re.compile(r"<%(?!%)(?!-?[=#])(-?)(.*?)(-?)%>", re.DOTALL)
#: Every tag holding Ruby, output tags included (`<%= form_for x do |f| %>` opens a block).
_ERB_CODE_RE = re.compile(r"<%(?!%)(?!-?\#)(-?)(==?|)(.*?)(-?)%>", re.DOTALL)
_ERB_OPENER_RE = re.compile(r"(?:if|unless|case|while|until|for|begin|def|class|module)\b|.*\bdo\s*(?:\|[^|]*\|)?$", re.DOTALL)


def _erb_trees(source: str) -> tuple[dict[int, int], list[tuple[int, int]]] | None:
    """The outermost block each code tag of ``source`` belongs to, by tag offset.

    ``<% if %>`` … ``<% else %>`` … ``<% end %>`` (and the other openers, or a
    tag ending ``do |x|``) form one tree with everything nested in it; every
    other top-level tag is a tree of its own. The second result holds the body
    span (from after the opening tag to the start of its ``end``) of every
    block an output tag opens (`<%= helper do %>`). ``None`` when the tags do
    not nest the way this reads them (an ``end`` with nothing open, a block
    left open, a tag that holds ``end`` beside other code): the caller then
    treats the whole file as one tree.
    """
    trees: dict[int, int] = {}
    spans: list[tuple[int, int]] = []
    open_blocks: list[int | None] = []
    root = None
    for match in _ERB_CODE_RE.finditer(source):
        code = match.group(3).strip()
        if code != "end" and re.search(r"\bend\b", code):
            return None
        if not open_blocks:
            root = match.start()
        trees[match.start()] = root if root is not None else match.start()
        if code == "end":
            if not open_blocks:
                return None
            body = open_blocks.pop()
            if body is not None:
                spans.append((body, match.start()))
        elif _ERB_OPENER_RE.match(code):
            open_blocks.append(match.end() if match.group(2) else None)
    return (trees, spans) if not open_blocks else None


#: The Ruby around one tag's code that lets it parse alone as a whole statement or
#: a block's opener: `<%= link_to a do %>`, `<% items.each { |i| %>`,
#: `<% case x %>`, `<%= raw(capture do %>`. Any tag may be one of these.
_ERB_OPENER_FRAMES = ("{}", "{}\nend", "{}\nwhen 1\nend", "{}\n}}", "{}\nnil\nend)")
#: … and as a middle clause or a closer: `<% else %>`, `<% when 1 %>`,
#: `<% rescue %>`, `<% end %>`, `<% } %>`, `<% end) %>`. Only a statement tag may
#: be one: an output tag holding `end` or `elsif` is not a tag ERB compiles.
_ERB_CLAUSE_FRAMES = (
    "begin\n{}",
    "x {{\n{}",
    "x(y do\n{}",
    "if x\n{}\nend",
    "case x\n{}\nend",
    "begin\n{}\nend",
)
#: The words a middle clause or a closer starts with. The grammar reads `end` or
#: `elsif y` alone without an error, so an output tag holding one is refused by
#: its first word rather than by a frame.
_ERB_CLAUSE_START = re.compile(r"(?:end|elsif|else|when|in|rescue|ensure)\b(?![?!])|\}")
#: A statement tag that is only a value (`<% (b) %>`, `<% + b %>`, `<% [b] %>`):
#: code left over from an expression the rewrite split, never a statement.
_ERB_BARE_VALUES = frozenset({"unary", "parenthesized_statements", "array", "integer", "float"})


_RUBY_HEREDOC_START = re.compile(r"<<([~-]?)([\"'`]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _erb_heredoc_unterminated(raw: str, kind: str) -> bool:
    """Whether a heredoc in a tag's code (``raw``, as written between the
    delimiters) has no terminator line of its own inside the tag.

    ERB appends to the code on its last line (`HTML %>` compiles as
    `HTML ).to_s`), so a terminator there, or one sharing its line with
    anything but the indent `<<~` and `<<-` allow, ends nothing: the template
    does not compile. tree-sitter reads such a heredoc as ending at the end of
    the code, without an error, so this is asked of the lines themselves."""
    code = raw.strip()
    frames = _ERB_OPENER_FRAMES if kind else _ERB_OPENER_FRAMES + _ERB_CLAUSE_FRAMES
    parser = _parser("ruby")
    for frame in frames:
        root = parser.parse(frame.format(code).encode("utf-8")).root_node
        if not root.has_error:
            break
    else:
        return False
    # Row 0 of the framed code is this many rows into the raw code.
    offset = raw[: len(raw) - len(raw.lstrip())].count("\n") - frame[: frame.index("{}")].count("\n")
    starts = sorted(
        (node.start_point[0] + offset, node.start_point[1], node.text.decode("utf-8", "replace"))
        for node in _walk(root)
        if node.type == "heredoc_beginning"
    )
    lines = raw.split("\n")
    cursor = 0
    for row, _, text in starts:
        match = _RUBY_HEREDOC_START.match(text)
        if match is None:
            return True
        indented, name = bool(match.group(1)), match.group(3)
        line = max(row + 1, cursor)
        while line < len(lines) and (lines[line].lstrip() if indented else lines[line]) != name:
            line += 1
        # The last line is the one ERB appends to.
        if line >= len(lines) - 1:
            return True
        cursor = line + 1
    return False


def _erb_split_tag(before: str, after: str) -> str | None:
    """The code of a tag the rewrite wrote that ERB does not compile as written;
    ``None`` when there is none.

    The file's code view joins the tags' code with newlines, and a leading `.`
    continues the line above, so `<%= [1, 2].map(&:to_s %><% .join("-")) %>`
    reads as one clean expression there while ERB compiles each tag on its own:
    one tag's code split across two passed every whole-file check. So each tag
    the rewrite wrote must parse as Ruby on its own (:data:`_ERB_OPENER_FRAMES`,
    and for a statement tag :data:`_ERB_CLAUSE_FRAMES` too), must not start
    with `.` or `&.` (which would continue the tag before it), and a statement
    tag must not be a bare value (:data:`_ERB_BARE_VALUES`), and an output tag
    must hold one statement. Tags the input
    already held (the same code up to whitespace, the same kind) are the
    customer's and are not judged."""
    def tags(source: str) -> Counter[tuple[str, str]]:
        return Counter((m.group(2), " ".join(m.group(3).split())) for m in _ERB_CODE_RE.finditer(source))

    def raw_tags(source: str) -> Counter[tuple[str, str]]:
        return Counter((m.group(2), m.group(3)) for m in _ERB_CODE_RE.finditer(source))

    # Judged byte for byte, not up to whitespace: a heredoc's terminator moved
    # onto the closing line is a whitespace change.
    for kind, raw in sorted(raw_tags(after) - raw_tags(before)):
        if "<<" in raw and _erb_heredoc_unterminated(raw, kind):
            return raw.strip()
    written = tags(after) - tags(before)
    originals = {(m.group(2), " ".join(m.group(3).split())): m.group(3).strip() for m in _ERB_CODE_RE.finditer(after)}
    parser = _parser("ruby")
    for key in sorted(written):
        kind, code = key[0], originals[key]
        if not code:
            continue
        if code.startswith((".", "&.")):
            return code
        if kind and _ERB_CLAUSE_START.match(code):
            return code
        frames = _ERB_OPENER_FRAMES if kind else _ERB_OPENER_FRAMES + _ERB_CLAUSE_FRAMES
        parsed = next(
            (
                root
                for frame in frames
                if not (root := parser.parse(frame.format(code).encode("utf-8")).root_node).has_error
            ),
            None,
        )
        if parsed is None:
            return code
        if kind and sum(1 for child in parsed.named_children if child.type not in ("comment", "heredoc_body")) > 1:
            # Two statements in one output tag (`<%= a\nb %>`, `<%= a; b %>`): ERB
            # renders the last one only, so this is two tags merged, never written.
            # A heredoc's body parses as a sibling of the expression that opens it,
            # not as a statement of its own.
            return code
        if not kind:
            root = parser.parse(code.encode("utf-8")).root_node
            if (
                not root.has_error
                and len(root.named_children) == 1
                and root.named_children[0].type in _ERB_BARE_VALUES
            ):
                return code
    return None


def _erb_block_emptied(before: str, edited_text: Callable[[int, int], str], span: tuple[int, int]) -> bool:
    """Whether the lines of an output block's body that the rewrite kept hold no literal text.

    Every tag counts as empty, output tags and comments included: ActionView's
    ``capture`` falls back to the block's RETURN VALUE when the buffer is blank,
    so a body that renders only whitespace (a comment, ``<%= '' %>``, ``<%= nil %>``)
    reads differently from one the rewrite leaves bare.
    """
    return not re.sub(r"<%.*?%>", "", edited_text(*span), flags=re.DOTALL).strip()


def _erb_trim_hazard(before: str, after: str) -> str | None:
    """Why deleting a statement tag could change the page Rails renders.

    Rails renders with Erubi (``trim: true``), which takes the indent and the
    newline of a statement tag by its own rules (whitespace before it on its
    line, a newline right after it), while the rewrite deletes tags by another
    (what its trim markers say). The two agree only on a narrow shape, so this
    is a whitelist: the rewrite is refused unless EVERY statement tag it
    removed or changed

    * sits on a line of the form ``[ \\t]*<tag>`` followed at once by a
      newline (``\\n`` or ``\\r\\n``), or the end of the file with nothing before it
      on the line: no other
      whitespace (``\\f``, ``\\v``, no-break spaces) before it, no blanks
      or text after it;
    * is the only ``<%`` on its lines (a second tag, an output tag, a comment
      tag or a ``<%%`` escape on the line all refuse); and
    * does not empty a block an output tag opens (`<%= helper do %>`): the
      block's lines that the rewrite keeps must hold literal text (no tag of any
      kind counts, nor a comment); and
    * spells the same marker form as every other such tag of its outermost block
      (the whole file when the tags do not nest): all
      unmarked ``<% … %>``, or all ``<%- … -%>``. A tag with one marker never
      qualifies.

    "Removed or changed" is read from a line diff of the original against the
    rewrite: a tag on a line the diff keeps is untouched, so a customer's own
    inline `<% unless x %>…<% end %>` beside the guard does not refuse it. When
    identical lines make the diff ambiguous about which copy went, the copies
    have the same text and so the same verdict. Measured against ActionView
    over a corpus of guard shapes (``tests/test_erb_trim_markers.py``), each
    shape the whitelist admits rendered identically; the shapes it refuses
    included every one that did not.
    """
    if before == after:
        return None
    lines = re.findall(r"[^\n]*\n|[^\n]+", before)
    starts = [0]
    for text in lines:
        starts.append(starts[-1] + len(text))
    edited: set[int] = set()
    for op, i1, i2, _j1, _j2 in difflib.SequenceMatcher(
        None, lines, re.findall(r"[^\n]*\n|[^\n]+", after), autojunk=False
    ).get_opcodes():
        if op != "equal":
            edited.update(range(i1, i2))

    def touched(match: re.Match[str]) -> bool:
        first = bisect.bisect_right(starts, match.start()) - 1
        last = bisect.bisect_right(starts, max(match.end() - 1, match.start())) - 1
        return any(n in edited for n in range(first, last + 1))

    changed = [m for m in _ERB_TAG_RE.finditer(before) if touched(m)]
    parsed = _erb_trees(before)
    if parsed is not None:
        trees, spans = parsed
    else:
        trees = None
        spans = (
            [(0, len(before))]
            if any(
                m.group(2) and _ERB_OPENER_RE.match(m.group(3).strip())
                for m in _ERB_CODE_RE.finditer(before)
            )
            else []
        )

    def kept_text(low: int, high: int) -> str:
        """What the rewrite left of ``before[low:high]``: its whole lines the diff kept."""
        first = bisect.bisect_right(starts, low) - 1
        return "".join(
            before[max(low, starts[n]) : min(high, starts[n + 1])]
            for n in range(first, len(lines))
            if starts[n] < high and n not in edited
        )

    forms: dict[int, set[bool]] = {}
    for match in changed:
        line = before.count("\n", 0, match.start()) + 1
        tag = match.group(0)
        reason = None
        start = before.rfind("\n", 0, match.start()) + 1
        newline = before.find("\n", match.end())
        end = len(before) if newline < 0 else newline + 1
        if before[start : match.start()].strip(" \t"):
            reason = "it follows text, or a blank other than a space or tab, on its line"
        elif match.end() == len(before) and match.start() != start:
            reason = "it ends the file with no newline after it and is indented"
        elif not (
            match.end() == len(before)
            or before.startswith("\n", match.end())
            or before.startswith("\r\n", match.end())
        ):
            reason = "something follows it on its line"
        elif before.count("<%", start, end) != 1:
            reason = "another tag, comment or `<%%` escape shares its line"
        elif bool(match.group(1)) != bool(match.group(3)):
            reason = "it spells one trim marker, not both or neither"
        if reason is not None:
            return (
                f"a statement tag was removed or changed (line {line}, `{tag[:60]}`) and "
                f"{reason}: Rails trims such a tag differently from how the rewrite deletes it, "
                "so the page would render differently"
            )
        tree = -1 if trees is None else trees[match.start()]
        if any(
            low <= match.start() < high and _erb_block_emptied(before, kept_text, (low, high))
            for low, high in spans
        ):
            return (
                f"a statement tag was removed or changed (line {line}, `{tag[:60]}`) inside a block "
                "helper (`<%= … do %>`) left with nothing in it but whitespace and statement tags: "
                "Rails would render the emptied block differently"
            )
        forms.setdefault(tree, set()).add(bool(match.group(1)))
    if any(len(form) > 1 for form in forms.values()):
        return (
            "the statement tags removed or changed mix `<%- … -%>` and unmarked `<% … %>` "
            "spellings: Rails trims them differently from how the rewrite deletes them, "
            "so the page would render differently"
        )
    return None


def refusal_reason(
    before: str, after: str, language: str, *, excused_initializers: int = 0,
    read_markers: tuple[str, ...] = (), blade_directives: Mapping[str, str | None] | None = None,
    engine_views: Sequence[tuple[str, str]] | None = None, served: bool | None = None,
    stored: frozenset[tuple[int, int]] = frozenset(),
) -> str | None:
    """Which of :func:`transform_broke_syntax`'s checks refused; ``None`` if none.

    The same checks in the same order, each worded for the person reading the
    run's output. Most of them are not about syntax at all — a literal left
    bound to a name parses perfectly well — and a refusal that said only
    "syntax check" sent the reader looking for a parse error that was never
    there.

    ``excused_initializers`` is how many Go ``if`` initializers the engine
    removed along with code that could not run; the lost-initializer count
    allows for exactly that many.

    ``blade_directives`` are the project's own Blade directives and the text
    each compiles to, ``None`` for one registered unreadably
    (:mod:`flag_cleanup.blade_directives`); the Blade checks decide each use of
    one themselves (:func:`blade_code.custom_kind`).

    ``stored`` is where, in ``after``, the fold made a store to a Python attribute a
    literal and the caller answers for the attribute's uses
    (:mod:`flag_cleanup.python_stored_attributes`).

    ``engine_views`` are the ``(input, output)`` of each engine run over this
    file (:func:`engine_views_for`). A C# test the grammar misgroups is judged
    against them, the trees the engine folded along, rather than against
    ``before``: a pass may already have put it in parentheses.
    """
    # Ahead of the ts delegation, which returns wholesale: these checks cover
    # the TS family too, and putting either after the branch would silently
    # exclude the languages it is keyed for. That is not hypothetical — the
    # unreachable-statement count sat below the branch and so never ran for
    # `ts`/`tsx`/`js`, which is half of what #2807 was.
    if language == "blade" and before != after:
        # The grammar cannot see a Blade view's blocks: tree-sitter-php reads a
        # bare `endif;` without an error, so a code view that lost an OPENER still
        # parses. Counted instead, against the closer names of BOTH sides (a
        # rewrite that drops `@endx` must not stop `@unlessx` counting). Both
        # sides must balance, not only match: a view whose blocks this cannot
        # pair (a `Blade::if` closed by `@endif`) has an `@else` it cannot
        # attribute either, so a changed one is refused rather than trusted.
        # A directive that is not a Laravel built-in, inside a span the rewrite
        # deleted or a conditional it folded, may own the `@else` or the closer
        # the fold attributed to the flag's conditional. The table is this
        # module's own (`blade_code.builtin`), not the engine's.
        outside = blade_code.whitelist_violation(before, after, blade_directives)
        if outside is not None:
            if not outside.startswith("@"):
                return f"the rewrite reached {outside}"
            return f"the rewrite reached {outside}, which is not a Laravel built-in directive"
        names = blade_code.closers(before) | blade_code.closers(after)
        if blade_code.balance(before, names, blade_directives) != 0:
            return "the Blade view has a block whose opener and closer cannot be paired"
        if blade_code.balance(after, names, blade_directives) != 0:
            return "the rewrite left a Blade block without its opener or its closer"
    for marker in ENGINE_MARKERS:
        # Differential, so a repository that already contains the string is not refused.
        if after.count(marker) > before.count(marker):
            return "the engine left one of its own markers in the rewritten file"
    if _mock_stubbed_literals(after, language) > _mock_stubbed_literals(before, language):
        return _stub_refusal(before, after, language)
    if language == "kt" and _kotlin_stubber_reads(after, read_markers) < _kotlin_stubber_reads(before, read_markers):
        return (
            "a test double's stub was deleted with the flag read it stubs, and the test-double "
            "pass could not decide it: a setup method stubs the value the flag no longer has, "
            "or one test stubs both values"
        )
    if _literal_members(after, language) > _literal_members(before, language):
        return "the flag read's result is used as an object, so it is not a boolean read"
    if _structural_literal_uses(after, language) > _structural_literal_uses(before, language):
        # Destructured, called, spread, constructed or iterated: the same
        # "result is an object" verdict as the member form, by tree position.
        return (
            "the flag read's result is used as an object (destructured, called, "
            "spread, constructed, iterated or read for a member), so it is not a boolean read"
        )
    # Same placement argument: the multi-way guard residue is keyed for the TS
    # family as well as for Kotlin, so it must run ahead of the delegation.
    if _multiway_literal_arms(after, language) > _multiway_literal_arms(before, language):
        return "a switch/when/case arm was left testing a literal"
    if language == "kt" and kotlin_when_arms.literal_subjects(
        after
    ) > kotlin_when_arms.literal_subjects(before):
        return "a when was left switching on a literal subject"
    # The repair in `remove_unreachable_statements` has already run by the time
    # the runner asks this, so what reaches here is what the repair declined:
    # a file that ALREADY had unreachable code, where the fold's strands cannot
    # be told from the customer's. Differential, so having some is not itself
    # disqualifying — only adding to the count is.
    if _unreachable_statements(after, language) > _unreachable_statements(
        before, language
    ):
        return "the fold left statements unreachable"
    if language in _TS_LANGUAGES:
        # What the engine's loop rules and `ts_dead_code.remove_dead_loops` declined: a
        # loop whose constant condition `eslint:recommended` rejects.
        if ts_dead_code.constant_condition_loops(
            after, language
        ) > ts_dead_code.constant_condition_loops(before, language):
            return "a loop was left testing a constant condition"
        # A dead branch declaring a `var` is one the engine will not delete.
        if ts_dead_code.constant_condition_ifs(
            after, language
        ) > ts_dead_code.constant_condition_ifs(before, language):
            return "an if was left testing a constant condition"
        if ts_dead_code.constant_condition_ternaries(
            after, language
        ) > ts_dead_code.constant_condition_ternaries(before, language):
            return "a conditional expression was left testing a constant condition"
        if ts_dead_code.constant_condition_logicals(
            after, language
        ) > ts_dead_code.constant_condition_logicals(before, language):
            return "a logical expression statement was left starting with true or false"
        if ts_dead_code.literal_statements(after, language) > ts_dead_code.literal_statements(
            before, language
        ):
            return "a flag read was left as a bare true or false statement"
        # The sharper reasons above and in `ts_syntax` win when both apply.
        reason = ts_syntax.refusal_reason(before, after, language, served, read_markers)
        if reason is not None:
            return reason
        # Sound by construction, not by shape: a boolean literal the fold put
        # inside ANY condition (through `!`, a comma, an assignment, whatever
        # wraps it) is a condition its lint may call constant.
        if ts_dead_code.condition_literals_grew(before, after, language):
            return "a boolean literal the fold introduced was left inside a condition"
        return None
    if language not in _PROFILES:
        raise ValueError(f"unsupported language {language!r}")
    misread = _misgrouping_changed(before, after, language, read_markers, engine_views)
    if misread is not None:
        return (
            f"the rewrite changed `{' '.join(misread[0].split())[:80]}` (line {misread[1]}), which the C# "
            "parser groups differently from the compiler (it reads `x is null && y` as "
            "`x is (null && y)` and `a && b?.c` as `(a && b)?.c`), so a fold there "
            "follows a grouping the compiler does not use"
        )
    if count_syntax_errors(after, language) > count_syntax_errors(before, language):
        return "the result has a syntax error the original did not"
    if _stranded_keywords(after, language) > _stranded_keywords(before, language):
        return "a keyword was left stranded where an expression is read"
    flipped = _ruby_local_flip(before, after, language)
    if flipped is not None:
        return flipped
    hazard = _ruby_hazard(before, after, language, read_markers)
    if hazard is not None and hazard[0] == "changed":
        return (
            f"a pair of parentheses holding a {hazard[1]} was changed, and the file holds unparenthesised "
            f"{hazard[2]} code (line {hazard[3]}), so the rewrite cannot be proven to keep "
            "its meaning: had the parentheses gone, Ruby would reject the result or read "
            "it as a different statement"
        )
    if hazard is not None and hazard[0] == "rescue":
        what = (
            "a `rescue` modifier around a modifier statement was changed, and the file holds"
            if hazard[1] == "changed"
            else "the rewrite added"
        )
        return (
            f"{what} a `rescue` clause starting a line (line {hazard[2]}): had it come from "
            "that modifier, the statements after it would be the body's rescue clause and "
            "run only when something raises"
        )
    if hazard is not None:
        return (
            "the rewrite left a `rescue`, `if`, `unless`, `while` or `until` modifier, "
            "or an `and`, `or` or `not`, outside the parentheses that held it "
            f"(`{hazard[1][:60]}`): Ruby rejects the result, or reads it as a different statement"
        )
    if language == "erb":
        trim = _erb_trim_hazard(before, after)
        if trim is not None:
            return trim
        split = _erb_split_tag(before, after)
        if split is not None:
            return (
                f"a rewritten tag's Ruby does not parse on its own (`{split[:60]}`): the "
                "rewrite moved code across tags, and ERB compiles the result into a "
                "different program or rejects it"
            )
    if _native_parse_fails(after, language) and not _native_parse_fails(before, language):
        return "the language's own compiler rejects the result"
    if _attribute_residues(after, language, stored) > _attribute_residues(before, language):
        return (
            "the removal stopped part-way: the flag read became a literal stored in an "
            "attribute (self.x = True), and the reads of that attribute are not folded"
        )
    if language == "python" and _dangling_names(before, after):
        return (
            "the removal stopped part-way: the fold left code after an unconditional `return` or "
            "`raise` that reads a name only the removed code bound, which a linter reports as an "
            "undefined name"
        )
    if _called_literals(after, language) > _called_literals(before, language):
        return (
            "the flag read is used as a decorator or called, so it is not a boolean read: "
            "the result would fail when it runs"
        )
    if language == "swift" and before != after:
        misread = _swift_line_start_arguments(before) or _swift_line_start_arguments(after)
        if misread is not None:
            return (
                f"the parser reads the line `{misread[:60]}` as arguments to the line above "
                "it, but Swift starts a new statement there, so the rewrite would change "
                "the wrong code"
            )
        introduced = _swift_awaited_literals(after)
        if len(introduced) > len(_swift_awaited_literals(before)):
            return (
                f"the removal left `await` in front of a literal (line {introduced[0]}), which "
                "waits for nothing: Swift warns, and a build that treats warnings as errors fails"
            )
        lost = _swift_lost_shared_binding(before, after)
        if lost is not None:
            return (
                f"the removal deleted the declaration of `{lost}`, which shared a `let` or `var` "
                f"with the flag's binding, and `{lost}` is still read"
            )
        shared = _swift_shared_literal_bindings(after)
        if len(shared) > len(_swift_shared_literal_bindings(before)):
            name, line = shared[0]
            return (
                f"the removal stopped part-way: the flag read became a literal bound to "
                f"`{name}` (line {line}) in a `let` or `var` that declares other names too, "
                "so the binding could not be inlined and deleted"
            )
    if (
        language == "swift"
        and before != after
        and _swift_live_after_bare_return(after) is not None
    ):
        return (
            "the removal left a statement right after a bare `return`, which Swift "
            "reads as the value returned, so that statement would run"
        )
    if language == "swift" and _swift_false_after_a_clause(after) > _swift_false_after_a_clause(
        before
    ):
        return (
            "the removal stopped part-way: an if, guard or while was left testing "
            "`false` after an earlier clause of its condition list (`if ready(), false`, "
            "`if let x = lookup(), false`): Swift runs that clause before it reaches "
            "the `false`, so the statement could not be removed without dropping it"
        )
    if language == "swift" and _swift_literal_ternaries(after) > _swift_literal_ternaries(before):
        # The engine leaves `true ? a : b` standing where keeping one branch
        # would change the expression's type (`true ? 1 : 2.5` is a Double,
        # `1` an Int) or leave an untyped `nil`, and where a trailing closure
        # follows the ternary. Said in those words, not as a binding.
        return (
            "the removal stopped part-way: a ternary on the flag was left standing, because "
            "keeping one branch alone would change the expression's type (a literal, `nil`, "
            "tuple or closure takes its type from the other branch) or move a trailing "
            "closure; give the value a declared type, or rewrite the ternary"
        )
    residues = _literal_residues(after, language, stored)
    if language == "python" and residues > _literal_residues(before, language):
        # A literal bound in one arm while another arm binds the name is a
        # finished fold; asked only once the count would refuse, since it
        # parses the file again.
        from flag_cleanup import python_fold

        settled = python_fold.new_settled_bindings(before, after) | stored
        if settled != stored:
            residues = _literal_residues(after, language, settled)
    if residues > _literal_residues(before, language):
        if language == "python":
            # Name the binding the inliner declined, and why: "still bound to
            # a name" alone reads as a defect in the fold when the cause is a
            # shape the reader can change.
            from flag_cleanup import python_fold

            unresolved = python_fold.unresolved_bindings(before, after)
            if unresolved:
                name, line, why = unresolved[0]
                return (
                    f"the removal stopped part-way: the flag read became a literal "
                    f"bound to `{name}` (line {line}), which was not inlined because {why}"
                )
        reason = (
            "the removal stopped part-way: the flag read became a literal that is "
            "still bound to a name or still tested"
        )
        if _native_parse_fails(before, language):
            # The inliner asks this interpreter's own parser, and syntax newer
            # than it anywhere in the file leaves the binding unproven.
            reason += (
                f"; the file uses syntax Python {sys.version_info.major}.{sys.version_info.minor} "
                "cannot parse, so the binding could not be analysed"
            )
        return reason
    if language == "go" and _go_literal_ifs_with_initializer(after) > _go_literal_ifs_with_initializer(before):
        return (
            "the removal stopped part-way: an if with an initializer (`if v := prime(); true`) "
            "was left testing the flag's value, because the initializer runs either way and "
            "may bind names the branches use, so the if could not be removed without moving it"
        )
    if language == "go" and _go_literal_decided_conditions(after) > _go_literal_decided_conditions(before):
        # The TS family refuses the same shape in `constant_condition_ifs`.
        return (
            "an if or for was left testing a condition a literal operand decides "
            "(`x && false`, `x || true`): the other operand runs code, so the "
            "branch the flag made dead could not be removed"
        )
    if _literal_statements(after, language) > _literal_statements(before, language):
        held = _discarded_read_holding_call(before, language, read_markers)
        if held is not None:
            line, text = held
            return (
                f"the flag read on line {line} (`{text}`) is a statement whose value is "
                "discarded, and its receiver or arguments run code (a call or a `new`), so deleting the "
                "statement would drop that call and folding the read to a literal leaves a "
                "statement that does not compile"
            )
        return "a boolean literal was left standing as a statement"
    if _emptied_arrow_cases(after, language) > _emptied_arrow_cases(before, language):
        return "an arrow case of a switch lost its body"
    if _null_literal_comparisons(after, language) > _null_literal_comparisons(
        before, language
    ):
        return "a boolean literal is now compared with null"
    if _constant_guards(after, language) > _constant_guards(before, language):
        return "a case guard became a constant: it hides a later case or does not compile"
    # Initializers the engine removed with code that could not run (a deleted
    # branch, an unreachable tail) are not lost work: see
    # :mod:`flag_cleanup.go_initializers`.
    if _lost_side_effects(after, language) + excused_initializers < _lost_side_effects(
        before, language
    ):
        return "the fold would drop code that runs whatever the flag says"
    if _directive_split_changed(before, after, language):
        return (
            "the fold changed a statement a preprocessor directive splits (an `#if`, "
            "`#region` or `#pragma` between or as its parts, outside braces): which code "
            "runs there depends on the symbols a build defines"
        )
    if _csharp_literal_conditions(after, language) > _csharp_literal_conditions(
        before, language
    ):
        return (
            "the removal stopped part-way: an if or while was left testing a literal, "
            "and the fold that would remove it was declined"
        )
    if _csharp_jump_tails(after, language) > _csharp_jump_tails(before, language):
        return (
            "the removal left statements after a return, throw, break or continue "
            "(one under a `#if` counts, in the builds that define it): "
            "unreachable code (CS0162), which fails a build that treats warnings as errors"
        )
    if _stranded_template_reads(before, after, language):
        return "a string template still reads a variable the rewrite deleted"
    return None


#: ``(input, output)`` of every C# engine run in the transform in progress, by
#: resolved path; ``None`` outside one. A plain module global, not a
#: ``ContextVar``: a run on a worker thread must land here too.
_ENGINE_VIEWS: dict[str, list[tuple[str, str]]] | None = None


def start_engine_views() -> None:
    """Start recording engine runs for the transform about to run."""
    global _ENGINE_VIEWS
    _ENGINE_VIEWS = {}


def stop_engine_views() -> None:
    """Stop recording engine runs."""
    global _ENGINE_VIEWS
    _ENGINE_VIEWS = None


def record_engine_view(path: str, seen: str, folded: str) -> None:
    """Note that an engine run turned ``seen`` into ``folded`` in ``path``.

    Gate 1 judges a test the grammar misgroups (:func:`_misread_patterns`) by
    the tree the engine folded along. A pass that puts such a test in
    parentheses first (``(x is not null) && y``) hands the engine a tree that
    groups it as C# does, and that run is no hazard: the parentheses are
    re-parsed here, never taken on trust.
    """
    views = _ENGINE_VIEWS
    if views is not None and path.endswith(".cs") and seen != folded:
        views.setdefault(os.path.realpath(path), []).append((seen, folded))


def respell_engine_views(respell: Callable[[str], str]) -> None:
    """Give every recorded run the text ``respell`` makes of it: a pass that
    marked code for the engine alone takes its marks out here too."""
    for runs in (_ENGINE_VIEWS or {}).values():
        runs[:] = [(respell(seen), respell(folded)) for seen, folded in runs]


def engine_views_for(path: str) -> list[tuple[str, str]] | None:
    """The engine runs over ``path`` in the transform in progress, or
    ``None`` when none is being recorded."""
    views = _ENGINE_VIEWS
    return None if views is None else list(views.get(os.path.realpath(path), ()))


def _misgrouping_changed(
    before: str,
    after: str,
    language: str,
    read_markers: tuple[str, ...],
    engine_views: Sequence[tuple[str, str]] | None,
) -> tuple[str, int] | None:
    """A misgrouped C# expression some step of the run changed, or ``None``.

    The steps are every engine run over the file (judged against the tree
    it folded along) and every stretch between them, from ``before`` to the
    first run and from the last run to ``after``, which the run's own Python
    passes wrote. With no engine run recorded, ``before`` to ``after`` is one
    such stretch. A stretch may put parentheses around an ``is`` test where
    C# groups it (:func:`_is_regrouping`); an engine run may not, since the
    engine regroups by the tree it was given.
    """
    if language != "csharp":
        return None
    texts = [before]
    for seen, folded in engine_views or ():
        texts += [seen, folded]
    texts.append(after)
    for step, (start, end) in enumerate(zip(texts, texts[1:])):
        if start == end:
            continue
        by_engine = step % 2 == 1
        found = _misread_pattern_touched(start, end, language, read_markers, regroup=not by_engine)
        if found is not None:
            return found
    return None


#: C#'s operator precedence, tighter higher (C# spec, "Operator precedence
#: and associativity"). A node not listed is primary.
_PRIMARY = 20
_BINARY_LEVELS = {
    "*": 13, "/": 13, "%": 13,
    "+": 12, "-": 12,
    "<<": 11, ">>": 11, ">>>": 11,
    "<": 10, ">": 10, "<=": 10, ">=": 10,
    "==": 9, "!=": 9,
    "&": 8, "^": 7, "|": 6, "&&": 5, "||": 4, "??": 3,
}
_NODE_LEVELS = {
    "prefix_unary_expression": 17, "cast_expression": 17, "await_expression": 17,
    "range_expression": 16, "switch_expression": 15, "with_expression": 14,
    "is_pattern_expression": 10, "is_expression": 10, "as_expression": 10,
    "conditional_expression": 2, "assignment_expression": 1, "lambda_expression": 1,
}
#: The ordering operators, and the tests whose `bool` they cannot order.
_ORDERING = frozenset({"<", "<=", ">", ">="})
_IS_TESTS = frozenset({"is_pattern_expression", "is_expression"})

#: The relational level, at which `is` binds: a pattern's constant binds tighter.
_RELATIONAL = 10

#: Where a node holds an operand C# requires at a given level: (field or
#: ``None`` for the first or last named child, the lowest level allowed).
#: A postfix operator, a member access, a call, an element access and
#: ``?.`` take a primary operand; a unary one at least a unary operand.
_OPERAND_RULES = {
    "member_access_expression": (("expression", _PRIMARY),),
    "invocation_expression": (("function", _PRIMARY),),
    "element_access_expression": (("expression", _PRIMARY),),
    "conditional_access_expression": (("condition", _PRIMARY),),
    "postfix_unary_expression": ((0, _PRIMARY),),
    "prefix_unary_expression": ((-1, 17),),
    "cast_expression": (("value", 17),),
    "await_expression": ((-1, 17),),
    "is_pattern_expression": (("expression", _RELATIONAL),),
    "is_expression": (("left", _RELATIONAL),),
    "as_expression": (("left", _RELATIONAL),),
    "conditional_expression": (("condition", 3),),
    # `x switch { … }` and `x with { … }` take a range or tighter, or one
    # another (`x with { … } switch { … }`); an assignment's target is a
    # unary expression.
    "switch_expression": ((0, 14),),
    "with_expression": ((0, 14),),
    "assignment_expression": (("left", 17),),
}

#: The pattern kinds whose operand is an expression that must bind tighter
#: than ``is`` when an ``is`` holds the pattern.
_ABSORBING_PATTERNS = frozenset({"constant_pattern", "relational_pattern"})

#: Beyond this many tokens of difference the diff is not refined: the whole
#: changed stretch counts as one edit, which can only refuse more.
_TOKEN_DIFF_CAP = 4_000_000


def _level(node: Node) -> int:
    if node.type == "binary_expression":
        operator = node.child_by_field_name("operator")
        return _BINARY_LEVELS.get(operator.type if operator is not None else "", _PRIMARY)
    return _NODE_LEVELS.get(node.type, _PRIMARY)


def _operand(node: Node, where: str | int) -> Node | None:
    if isinstance(where, str):
        return node.child_by_field_name(where)
    named = [c for c in node.named_children if c.type != "comment"]
    return named[where] if named else None


def _misgrouped(node: Node) -> bool:
    """Whether the grammar gave ``node`` an operand C# would not group there:
    ``(a && b)?.c`` for ``a && b?.c``, ``x is (null && y)`` for
    ``x is null && y``, a looser operator on the left of a tighter one."""
    kind = node.type
    if kind == "binary_expression":
        operator = node.child_by_field_name("operator")
        level = _level(node)
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        # Left-associative but `??`, which is right-associative.
        right_assoc = operator is not None and operator.type == "??"
        if left is not None and (_level(left) < level or (right_assoc and _level(left) == level)):
            return True
        # C# never orders the `bool` an `is` test gives: an `is` test on the
        # left of `<`, `<=`, `>` or `>=` is a generic type read as comparisons
        # (`x is A<B>(1)` as `((x is A) < B) > (1)`). `as` may be ordered.
        if operator is not None and operator.type in _ORDERING and left is not None and left.type in _IS_TESTS:
            return True
        return right is not None and (_level(right) < level or (not right_assoc and _level(right) == level))
    if kind in _ABSORBING_PATTERNS and node.named_children:
        host = node.parent
        while host is not None and host.type.endswith("_pattern"):
            host = host.parent
        # A switch arm or a `case` label is read at a looser level, where
        # `A | B` IS the constant: only an `is` test binds its constant tightly.
        return host is not None and host.type == "is_pattern_expression" and _level(
            node.named_children[-1]
        ) <= _RELATIONAL
    if kind == "range_expression":
        # Either operand of `..` is a unary expression or tighter.
        return any(_level(c) < 17 for c in node.named_children if c.type != "comment")
    for where, lowest in _OPERAND_RULES.get(kind, ()):
        operand = _operand(node, where)
        # `x switch { … }.ToString()` is a member access C# allows.
        if kind == "member_access_expression" and operand is not None and operand.type == "switch_expression":
            continue
        if operand is not None and _level(operand) < lowest:
            return True
    return False


def _misread_patterns(root: Node) -> list[tuple[int, int, Node, int | None]]:
    """Byte spans of the C# expressions the grammar groups as C# does not.

    Each node is re-checked against C#'s precedence (:func:`_misgrouped`).
    The grammar lets a constant or relational pattern take a looser operator
    and its right operand (``x is not null && y`` as ``x is not (null &&
    y)``), and ``?.`` take a whole ``&&`` as its receiver (``a && b?.c`` as
    ``(a && b)?.c``). Each span is the misgrouped node's text, the ``is``
    test for a pattern; the node is the whole expression around it
    (:data:`_GROUPING_PARENTS`). For a pattern the last item is where C#'s
    own ``is`` test ends, after the leftmost operand of the operators the
    pattern absorbed (``x is not null`` in ``x is not null && y``), and
    ``None`` otherwise.
    """
    spans = []
    for node in _walk(root):
        if not _misgrouped(node):
            continue
        at = node
        close = None
        if node.type in _ABSORBING_PATTERNS:
            while at.parent is not None and at.parent.type.endswith("_pattern"):
                at = at.parent
            at = at.parent
            leftmost = node.named_children[-1]
            while leftmost.type == "binary_expression" and _level(leftmost) <= _RELATIONAL:
                left = leftmost.child_by_field_name("left")
                if left is None:
                    break
                leftmost = left
            close = leftmost.end_byte
        whole = at
        while whole.parent is not None and whole.parent.type in _GROUPING_PARENTS:
            whole = whole.parent
        spans.append((at.start_byte, at.end_byte, whole, close))
    return spans


#: The expressions a misread test can regroup with: climbing through them
#: reaches the whole expression whose reading is in doubt. An argument, a
#: statement, an initializer or a lambda body ends it.
_GROUPING_PARENTS = frozenset(
    {
        "binary_expression",
        "prefix_unary_expression",
        "postfix_unary_expression",
        "is_pattern_expression",
        "is_expression",
        "as_expression",
        "conditional_expression",
        "cast_expression",
        "member_access_expression",
        "conditional_access_expression",
        "invocation_expression",
        "element_access_expression",
        "await_expression",
        "range_expression",
        "assignment_expression",
        "parenthesized_expression",
    }
)

#: What can run code, or stand for a flag read the run does not name: a call
#: (a constant method, a wrapper), a construction.
_CALLING = frozenset(
    {"invocation_expression", "object_creation_expression", "implicit_object_creation_expression"}
)


def _inert(whole: Node, data: bytes, read_markers: tuple[str, ...], bound: frozenset[bytes]) -> bool:
    """Whether no fold can start inside ``whole``: it calls nothing, names no
    read marker and no local bound to a call or a read."""
    if not read_markers or reads_flag(data[whole.start_byte : whole.end_byte].decode("utf-8", "replace"), read_markers):
        return False
    for node in _walk(whole):
        if node.type in _CALLING:
            return False
        if node.type == "identifier" and data[node.start_byte : node.end_byte] in bound:
            return False
    return True


def _bound_to_reads(root: Node, data: bytes, read_markers: tuple[str, ...]) -> frozenset[bytes]:
    """Names declared with an initializer that calls something or reads the
    flag: a fold that inlines one starts where the name is used."""
    names = set()
    for node in _walk(root):
        if node.type != "variable_declarator":
            continue
        name = node.child_by_field_name("name")
        if name is None:
            continue
        if any(child.type in _CALLING for child in _walk(node)) or reads_flag(
            data[node.start_byte : node.end_byte].decode("utf-8", "replace"), read_markers
        ):
            names.add(data[name.start_byte : name.end_byte])
    return frozenset(names)


def _tokens(root: Node, data: bytes) -> tuple[list[int], list[int], list[bytes]]:
    """Every leaf's start and end byte and its text, in source order."""
    leaves = sorted(
        (node.start_byte, node.end_byte) for node in _walk(root) if node.child_count == 0
    )
    return [s for s, _ in leaves], [e for _, e in leaves], [data[s:e] for s, e in leaves]


def _misread_pattern_touched(
    before: str, after: str, language: str, read_markers: tuple[str, ...] = (), *, regroup: bool = False
) -> tuple[str, int] | None:
    """The text and line of a misread C# pattern test (:func:`_misread_patterns`)
    the rewrite changed, or ``None``.

    The engine folds along the tree it is given, so inside such a test it
    folds ``null && false`` and writes ``x is not false``, and around one it
    can drop a whole condition that the compiler reads differently
    (``<read> && x is null || y``). Compared token by token, so re-indenting a
    spliced branch is not a change. An edit counts when it deletes a token of
    the test, or writes anything inside it or against either end of it
    (``!(x is null && y)`` regroups it). Deleting the tokens just in front of
    it does not: what is left is the same text with an operand gone, and the
    compiler reads that text by its own rules.

    The one exemption: a test whose whole expression is deleted outright
    (:func:`_inert`), as when the ``if`` or the call holding it goes. Every
    fold starts at a read, so one that cannot start inside that expression
    takes it whole, and its grouping decided nothing. Being inside a deleted
    block is not enough: a misread fold inside the block can be what emptied it.
    """
    if language != "csharp" or before == after:
        return None
    root = _root_node(before, language)
    spans = _misread_patterns(root)
    if not spans:
        return None
    data = before.encode("utf-8")
    starts, ends, old = _tokens(root, data)
    _, _, new = _tokens(_root_node(after, language), after.encode("utf-8"))
    # The common ends first, so the matcher only sees the changed stretch.
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old_mid, new_mid = old[head : len(old) - tail], new[head : len(new) - tail]
    if len(old_mid) * len(new_mid) > _TOKEN_DIFF_CAP:
        opcodes = [("replace", 0, len(old_mid), 0, len(new_mid))]
    else:
        opcodes = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False).get_opcodes()
    deleted = [False] * len(old)
    for tag, i1, i2, _, _ in opcodes:
        if tag == "delete":
            deleted[i1 + head : i2 + head] = [True] * (i2 - i1)
    bound = None
    for start, end, whole, close in spans:
        first = bisect.bisect_left(starts, start)
        last = bisect.bisect_left(ends, end)
        if regroup and close is not None and _is_regrouping(
            opcodes, head, new_mid, first, last, bisect.bisect_left(ends, close) + 1
        ):
            continue
        whole_first = bisect.bisect_left(starts, whole.start_byte)
        whole_last = bisect.bisect_left(ends, whole.end_byte)
        if all(deleted[whole_first : whole_last + 1]):
            if bound is None:
                bound = _bound_to_reads(root, data, read_markers)
            if _inert(whole, data, read_markers, bound):
                continue
        for tag, i1, i2, _, _ in opcodes:
            if tag == "equal":
                continue
            i1, i2 = i1 + head, i2 + head
            # A deletion must take one of the test's own tokens; anything
            # written counts against either end too.
            if i1 <= last and i2 > first if tag == "delete" else i1 <= last + 1 and i2 >= first:
                line = data[:start].count(b"\n") + 1
                return data[start:end].decode("utf-8", "replace"), line
    return None


def _touching(opcodes, head: int, first: int, last: int) -> list:
    touched = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        a1, a2 = i1 + head, i2 + head
        if a1 <= last and a2 > first if tag == "delete" else a1 <= last + 1 and a2 >= first:
            touched.append((tag, a1, a2, j1, j2))
    return touched


def _is_regrouping(opcodes, head: int, new_mid: list[bytes], first: int, last: int, close_at: int) -> bool:
    """Whether a stretch writes a misread ``is`` test out the way C# groups
    it: a ``(`` before it and a ``)`` where C#'s own test ends (``(x is not
    null) && y``), with comments beside them, and nothing else inside that
    test. Edits after it are to operands C# reads outside the test, which the
    parentheses now put outside it in the tree too. Parentheses anywhere else
    (``x is not (null && y)``) change the reading."""
    opened = closed = False
    for tag, a1, a2, j1, j2 in _touching(opcodes, head, first, last):
        written = [t for t in new_mid[j1:j2] if not t.startswith((b"//", b"/*"))]
        if tag == "insert" and a1 == first and written == [b"("] and not opened:
            opened = True
        elif tag == "insert" and a1 == close_at and written == [b")"] and not closed:
            closed = True
        elif a1 < close_at:
            return False
    return opened and closed


#: The statements whose parts a preprocessor directive can stand between or
#: for: an ``if``'s arms, a loop's or a guard statement's body.
_DIRECTIVE_HOLDERS = frozenset(
    {
        "if_statement",
        "while_statement",
        "for_statement",
        "foreach_statement",
        "do_statement",
        "lock_statement",
        "using_statement",
        "fixed_statement",
        "labeled_statement",
    }
)


def _directive_split_changed(before: str, after: str, language: str) -> bool:
    """Whether the rewrite changed any line of a C# statement that a
    preprocessor directive splits.

    The grammar hangs a directive wherever the text has one, so the tree of
    such a statement is the truth for no single build: ``if (c) { } #if X
    else { } #endif`` holds an ``else`` in no field; a ``#if`` arm with no
    ``#else`` is empty when the symbol is undefined, and the statement after
    ``#endif`` is the arm then; an ``else`` after ``#endif`` can bind to an
    ``if`` inside the block. One rule covers them all, independently of what
    the engine decided: a directive is CONTAINED when a braced block lies
    between it and the statement (:func:`_holds_uncontained_directive`). A
    statement holding one that is not is left alone, line for line.
    """
    if language != "csharp" or "#" not in before:
        return False
    spans = [
        (node.start_point[0], _split_span_end(node))
        for node in _walk(_parse(before, language))
        if node.type in _DIRECTIVE_HOLDERS and _holds_uncontained_directive(node)
    ]
    if not spans:
        return False
    matcher = difflib.SequenceMatcher(
        None, before.splitlines(), after.splitlines(), autojunk=False
    )
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        for first, last in spans:
            # An insertion lands between lines i1 - 1 and i1.
            if (i1 <= last and i2 - 1 >= first) if i2 > i1 else (first < i1 <= last):
                return True
    return False


def _split_span_end(node: Node) -> int:
    """The last line a split statement can reach in some build.

    An arm a build compiles to nothing (``else #if X a(); #endif``) makes the
    statement AFTER the split one that arm, so the span runs on through the
    next statement, past comments and statement-level directives (a ``#if``
    block on the way is covered too: the next statement may be inside it or
    after it), and out of a ``#if`` branch the split statement ends. It keeps
    going while that statement is itself split: one that is not completes the
    arm.
    """
    end = node.end_point[0]
    current = node
    while True:
        following = current.next_named_sibling
        while following is not None and (
            following.type == "comment" or following.type.startswith("preproc_")
        ):
            end = max(end, following.end_point[0])
            following = following.next_named_sibling
        if following is None:
            parent = current.parent
            if parent is not None and parent.type.startswith("preproc_"):
                current = parent
                continue
            return end
        if not following.type.endswith("_statement"):
            return end
        end = following.end_point[0]
        if not (
            following.type in _DIRECTIVE_HOLDERS and _holds_uncontained_directive(following)
        ):
            return end
        current = following


def _csharp_literal_conditions(source: str, language: str) -> int:
    """How many C# ``if``/``while`` statements test a bare boolean literal.

    The engine leaves the literal standing wherever it declines a fold, a
    directive-split statement among them. Shipped, that is a removal stopped
    part-way with the flag key already gone, so a rewrite adding one refuses.
    """
    if language != "csharp":
        return 0
    count = 0
    for node in _walk(_parse(source, language)):
        if node.type in ("if_statement", "while_statement"):
            condition = node.child_by_field_name("condition")
            count += condition is not None and condition.type == "boolean_literal"
    return count


#: Statements after which nothing in the same list runs.
_CSHARP_JUMPS = frozenset(
    {
        "return_statement",
        "throw_statement",
        "break_statement",
        "continue_statement",
        "goto_statement",
    }
)


def _csharp_is_jump(node: Node) -> bool:
    """Whether ``node`` is a statement after which nothing in its list runs
    (``yield break`` among them)."""
    return node.type in _CSHARP_JUMPS or (
        node.type == "yield_statement" and re.match(rb"yield\s+break\b", node.text) is not None
    )


def _csharp_list_jumps(node: Node) -> bool:
    """Whether control cannot leave the statement list ``node`` (a block or a
    ``#if`` branch) by its end in some build: one of its own statements is a
    jump, a ``#if`` block with a branch that jumps in this sense, or a braced
    block that does.

    A jump inside an ``if``, a loop, a ``switch`` or a ``try`` is conditional or
    leaves only that construct, and is not looked at.
    """
    for i, child in enumerate(node.children):
        if not child.is_named or child.type == "comment":
            continue
        if node.field_name_for_child(i) in ("condition", "alternative"):
            continue
        if _csharp_is_jump(child):
            return True
        if child.type == "block" and _csharp_list_jumps(child):
            return True
        if child.type == "preproc_if" and any(_csharp_list_jumps(b) for b in _branches(child)):
            return True
    return False


def _csharp_jump_tails(source: str, language: str) -> int:
    """How many C# statement lists hold a statement directly after an
    unconditional ``return``/``throw``/``break``/``continue``.

    That statement is unreachable (CS0162), a warning that fails any build
    treating warnings as errors. The engine deletes such a tail after a fold,
    but not one it cannot delete exactly (a ``#region`` pair in it), so a
    rewrite adding one refuses. Comments and directive lines in between are
    not statements; a ``#if`` block holding code is, as are its branches'
    statements. A local function or a label after the jump is reachable (one
    is declared, the other can be jumped to) and is not counted.

    A braced block standing as a statement counts as a jump when it ends in
    one in some build (:func:`_csharp_list_jumps`): the engine keeps the braces
    of a kept arm that holds a preprocessor directive, so ``if (read) { …
    #if X return; #endif }`` becomes a bare block, and the code after it is
    unreachable in the builds that define ``X``.
    """
    if language != "csharp":
        return 0
    count = 0
    for node in _walk(_parse(source, language)):
        if node.type not in ("block", "switch_section") and node.type not in (
            "preproc_if",
            "preproc_elif",
            "preproc_else",
        ):
            continue
        jumped = False
        for i, child in enumerate(node.children):
            if not child.is_named or child.type == "comment":
                continue
            if node.field_name_for_child(i) in ("condition", "alternative"):
                continue
            if _csharp_is_jump(child):
                jumped = True
                continue
            # A braced block standing as a statement ends in a jump in the
            # builds that define the symbols of a directive branch inside it.
            # The engine keeps the braces of an arm that holds a directive, so
            # a flag `if` kept this way leaves the code after it unreachable in
            # those builds.
            if child.type == "block" and _csharp_list_jumps(child):
                jumped = True
                continue
            if not jumped:
                continue
            if child.type.startswith("preproc_") and not (
                child.type == "preproc_if" and _directive_holds_code(child)
            ):
                continue
            if child.type in ("local_function_statement", "labeled_statement"):
                continue
            count += 1
            break
    return count


def _directive_holds_code(block: Node) -> bool:
    return any(
        child.is_named
        and child.type != "comment"
        and not child.type.startswith("preproc_")
        and branch.field_name_for_child(i) != "condition"
        for branch in _branches(block)
        for i, child in enumerate(branch.children)
    )


def _branches(block: Node) -> list[Node]:
    """A ``#if`` block's branches: itself, then each ``#elif``/``#else``."""
    branches = []
    branch: Node | None = block
    while branch is not None and branch.type in ("preproc_if", "preproc_elif", "preproc_else"):
        branches.append(branch)
        branch = branch.child_by_field_name("alternative")
    return branches


def _holds_uncontained_directive(node: Node) -> bool:
    """Whether a ``preproc_*`` node lies in ``node``'s subtree with no braced
    ``block`` between it and ``node``. A block whose ``#region`` lines and
    ``#endregion`` lines do not pair up contains neither: the line closing one
    lies outside it."""
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type.startswith("preproc_"):
            return True
        for child in current.children:
            if child.type == "block":
                kinds = [n.type for n in _walk(child)]
                if kinds.count("preproc_region") != kinds.count("preproc_endregion"):
                    return True
            else:
                stack.append(child)
    return False


#: The string nodes a ``$name`` template can sit in, per grammar.
_TEMPLATE_STRINGS = {
    "dart": frozenset({"string_literal"}),
    "kt": frozenset({"string_literal", "multiline_string_literal"}),
}

#: A short-form ``$name`` template. A backslash before the ``$`` escapes it,
#: and ``${…}`` does not match (its name is an ordinary node, which the
#: engine rewrites with every other read).
_SHORT_TEMPLATE = re.compile(r"(?<!\\)\$([^\W\d]\w*)")


def _template_reads(root: Node, language: str) -> list[tuple[str, Node]]:
    """Each short-form ``$name`` template in ``root``: the name it reads and
    the string it sits in.

    Read from the string's TEXT, because neither grammar gives the read an
    ordinary name node: Kotlin splits ``"x $ok y"`` across ``string_content``
    leaves (``'$'``, then ``'ok y'``), and Dart puts the name in an
    ``identifier_dollar_escaped`` leaf. A Dart raw string (``r'$ok'``)
    interpolates nothing.
    """
    reads: list[tuple[str, Node]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in _TEMPLATE_STRINGS[language]:
            text = node.text.decode("utf-8", "replace")
            if not (language == "dart" and text[:1] in "rR"):
                reads.extend((name, node) for name in _SHORT_TEMPLATE.findall(text))
            continue
        stack.extend(node.children)
    return reads


def _template_names(root: Node, language: str) -> list[str]:
    """The name each short-form ``$name`` template in ``root`` reads."""
    return [name for name, _ in _template_reads(root, language)]


#: The nodes a local declared inside them is scoped to, per grammar. A local's
#: scope is the nearest of these around it, or the whole file.
_LOCAL_SCOPES = {
    "dart": frozenset({"block", "for_statement", "function_body", "class_body"}),
    "kt": frozenset(
        {"block", "for_statement", "lambda_literal", "function_body", "class_body", "statements"}
    ),
}


def _declarations(root: Node, language: str) -> list[tuple[str, Node]]:
    """Each variable declaration in ``root``: the name it binds, and the node
    whose text is the declaration (with its initializer)."""
    found: list[tuple[str, Node]] = []
    for node in _walk(root):
        name = None
        statement = node
        if language == "kt" and node.type == "variable_declaration":
            name = next((c for c in node.named_children if c.type == "identifier"), None)
            if node.parent is not None and node.parent.type == "property_declaration":
                statement = node.parent
        elif language == "dart" and node.type == "initialized_variable_definition":
            name = node.child_by_field_name("name")
        elif language == "dart" and node.type == "initialized_identifier":
            name = next((c for c in node.named_children if c.type == "identifier"), None)
        if name is not None:
            found.append((name.text.decode("utf-8", "replace").strip("`"), statement))
    return found


def _declared_names(root: Node, language: str) -> dict[str, int]:
    """How many variable declarations in ``root`` bind each name."""
    counts: dict[str, int] = {}
    for name, _ in _declarations(root, language):
        counts[name] = counts.get(name, 0) + 1
    return counts


def _local_scope(node: Node, language: str) -> Node:
    current = node.parent
    while current is not None and current.parent is not None:
        if current.type in _LOCAL_SCOPES[language]:
            return current
        current = current.parent
    return current if current is not None else node


def _bound_template_reads(root: Node, language: str) -> dict[tuple[str, str | None], int]:
    """How many templates read each name through each declaration.

    A read is bound to the innermost declaration of its name that comes before
    it in a scope holding it, named by the declaration's TEXT so the counts
    from two versions of a file compare; ``None`` when no local declaration
    holds it (a parameter, a property, something from another file).
    """
    declarations = [
        (name, statement, _local_scope(statement, language))
        for name, statement in _declarations(root, language)
    ]
    counts: dict[tuple[str, str | None], int] = {}
    for name, string in _template_reads(root, language):
        at = string.start_byte
        bound = None
        for declared, statement, scope in declarations:
            if (
                declared == name
                and statement.end_byte <= at
                and scope.start_byte <= at < scope.end_byte
                and (bound is None or statement.start_byte > bound.start_byte)
            ):
                bound = statement
        key = (name, None if bound is None else bound.text.decode("utf-8", "replace"))
        counts[key] = counts.get(key, 0) + 1
    return counts


def _stranded_template_reads(before: str, after: str, language: str) -> bool:
    """Whether a ``$name`` template in ``after`` reads a variable whose
    declaration the rewrite deleted, or now reads ``$true``/``$false``.

    Inlining a local bound to the read deletes its declaration and rewrites
    every read that is a name node. A short-form template is not one (see
    :func:`_template_reads`), so it is left naming a variable that no longer
    exists: ``Undefined name`` to Dart, ``Unresolved reference`` to Kotlin.
    If an outer variable of the same name is still in scope, the template
    compiles and reads THAT one instead, which is worse.
    A Kotlin raw string's ``$ok`` IS a name node, and rewriting it gives a raw
    string holding ``$false``, which Kotlin rejects (a keyword is not a
    reference).
    All of these parse, so nothing above sees them. Refused rather than
    repaired: keeping the binding means leaving the customer's file as it was.

    Differential on the declarations, in two steps. A name is a suspect only
    when ``after`` declares it fewer times than ``before``. A suspect is
    refused only when some template in ``after`` reads it through a
    declaration (or through no local declaration at all) more often than any
    template in ``before`` did: that is a read whose declaration went while
    the read stayed. A declaration deleted along with a dead branch takes
    the templates it bound with it, so a kept branch reading a parameter or
    an outer variable of the same name is not refused for it.
    """
    if language not in _TEMPLATE_STRINGS:
        return False
    before_root = _parse(before, language)
    after_root = _parse(after, language)
    reads = _template_names(after_root, language)
    if not reads:
        return False
    literals = ("true", "false")
    if sum(name in literals for name in reads) > sum(
        name in literals for name in _template_names(before_root, language)
    ):
        return True
    declared_before = _declared_names(before_root, language)
    declared_after = _declared_names(after_root, language)
    suspects = {
        name for name in set(reads) if declared_after.get(name, 0) < declared_before.get(name, 0)
    }
    if not suspects:
        return False
    bound_before = _bound_template_reads(before_root, language)
    bound_after = _bound_template_reads(after_root, language)
    return any(
        count > bound_before.get(key, 0)
        for key, count in bound_after.items()
        if key[0] in suspects
    )


def const_path_is_safe(
    source: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] = (),
    treatment: bool | None = None,
    kept_branches: bool = False,
    fold_only: bool = False,
) -> bool:
    """Whether the const-propagation rules may run over ``source`` (Gate 2).

    TWO independent questions live behind this one call, because two different
    const mechanisms exist and they propagate different things:

    * the READ-const question -- a name bound to the flag read itself
      (``const on = boolVariation('k')``), which only ``ts_const.toml`` does.
      Answered by :func:`ts_syntax.const_path_is_safe`.
    * the KEY-const question -- a name bound to the flag KEY
      (``const K = 'k'; boolVariation(K, ...)``), which every language's
      ``<base>_const.toml`` does. Answered by :mod:`flag_cleanup.key_const`.

    TypeScript is the one language that has both, and it must satisfy BOTH:
    the runner partitions on a single boolean and prepends one file, so a
    refusal from either question withholds the whole file. That costs nothing
    it could otherwise have cleaned -- in a file whose key is hoisted, the
    literal-anchored seed rules cannot match that flag's reads at all, so a
    file newly withheld by the key question was already a no-op.

    A language with neither mechanism returns ``True`` rather than raising: the
    runner calls this unconditionally to partition its file list, and a
    language with no const rules simply gets one group.

    ``accessors`` reaches the KEY-const question only. The run clones the
    key-const rules for each wrapper name (#2730), so a wrapper's read of a
    hoisted key is a read those rules remove and must stop being a reason to
    withhold the file. The READ-const question does not take it: a name bound
    to a wrapper's call is already handled by the ``(#not-eq? @callee ...)``
    guard `rule_synthesis.with_accessor_guards` extends, one layer up.

    ``treatment`` reaches the KEY-const question too: a reference inside the
    block a removable read's fold deletes goes with the block (see
    :func:`key_const.dead_references`), and the runner checks the rewritten
    file for it afterwards.
    """
    if language in _TS_LANGUAGES:
        if not ts_syntax.const_path_is_safe(source, language, flag_key):
            return False
        root = ts_syntax._parse(source, language)
    elif language in key_const.supported_languages():
        # A TEMPLATE language asks this question of the CODE VIEW, for the same
        # reason `_literal_residues` does — and here the consequence of getting
        # it wrong is worse than a missed refusal. `.erb` takes `ruby_const.toml`
        # through `rule_base`, so those rules really do run over a template; a
        # Ruby key-const profile handed a TEMPLATE tree would find no constant
        # in any file and report every one of them trivially safe, which is the
        # vacuous gate `key_const`'s own docstring warns about — rules running
        # on a guarantee nobody made.
        #
        # Safe to point at the derived string precisely because this question
        # produces a BOOLEAN and no edit: `path_is_safe` reads text out of the
        # tree it is given and never hands an offset back to a caller. That is
        # what separates it from `_leaf_spans`, which must keep indexing the
        # real file.
        #
        # Markup is dropped, and dropping it is correct rather than merely
        # convenient: a constant's name occurring in the page's TEXT is not a
        # reference to it, and counting one would withhold a file for a word.
        profile = _PROFILES[language]
        if profile.code_view is not None:
            source, language = _code_view(source, language), profile.code_view
        root = _parse(source, language)
    else:
        return True
    return key_const.path_is_safe(
        root, source.encode("utf-8"), language, flag_key, accessors, treatment, kept_branches,
        fold_only,
    )


def externally_visible_key_consts(
    source: str, language: str, flag_key: str
) -> tuple[VisibleKeyConst, ...]:
    """The hoisted key constants in ``source`` that another file could read.

    Gate 2's own reading of the file -- the same parse and the same profile
    `const_path_is_safe` uses, including the template code view -- so these are
    exactly the declarations the const rules would delete, narrowed to those
    visible outside the file (see :mod:`flag_cleanup.key_const_visibility`).
    Empty for a language with no key-const profile.
    """
    if language in _TS_LANGUAGES:
        root = ts_syntax._parse(source, language)
    elif language in key_const.supported_languages():
        profile = _PROFILES[language]
        if profile.code_view is not None:
            source, language = _code_view(source, language), profile.code_view
        root = _parse(source, language)
    else:
        return ()
    consts = key_const.key_consts(root, source.encode("utf-8"), language, flag_key)
    return visible_key_consts(consts, language)


def _key_const_tree(source: str, language: str):
    """``(root, source bytes, profile language)`` as Gate 2's key-const question
    reads ``source`` (the code view of a template), or ``None`` for a language
    with no key-const profile."""
    if language in _TS_LANGUAGES:
        return ts_syntax._parse(source, language), source.encode("utf-8"), language
    if language not in key_const.supported_languages():
        return None
    profile = _PROFILES[language]
    if profile.code_view is not None:
        source, language = _code_view(source, language), profile.code_view
    return _parse(source, language), source.encode("utf-8"), language


def key_const_names(source: str, language: str, flag_key: str) -> tuple[str, ...]:
    """The names of the hoisted key constants in ``source`` (for messages)."""
    tree = _key_const_tree(source, language)
    if tree is None:
        return ()
    root, data, language = tree
    return tuple(dict.fromkeys(c.name for c in key_const.key_consts(root, data, language, flag_key)))


def key_const_withheld(
    source: str, language: str, flag_key: str, accessors: tuple[str, ...] = (), fold_only: bool = False
) -> tuple[list[tuple[str, int, bool]], str | None]:
    """What a file Gate 2 withheld leaves unfolded, and why: the
    ``(constant, line, ambiguous)`` of each read of a hoisted key the const rules would
    have folded, and :func:`key_const.withheld_reason` for the file (``None``
    when the key-const question itself would let it through, so something
    beyond the file kept it). No reads means nothing to say."""
    tree = _key_const_tree(source, language)
    if tree is None:
        return [], None
    root, data, language = tree
    reads = key_const.removable_reads(root, data, language, flag_key, accessors)
    if not reads:
        return [], None
    return reads, key_const.withheld_reason(root, data, language, flag_key, accessors, fold_only=fold_only)
