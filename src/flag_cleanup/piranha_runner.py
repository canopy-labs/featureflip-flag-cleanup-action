"""Invoke ``polyglot-piranha`` to remove a single Featureflip flag from a repo.

The public entry point is :func:`run_piranha`. It writes the transformed files
in place and returns a unified diff of everything Piranha changed (empty string
when nothing matched — the safety default: no diff -> no risky PR).

Piranha configuration layout
----------------------------
``polyglot_piranha.execute_piranha(PiranhaArguments(...))`` reads its rule graph
from a *directory* (``path_to_configurations``) containing canonically-named
files: ``rules.toml`` (the ``[[rules]]``) and ``edges.toml`` (the ``[[edges]]``
that wire the seed rule to the cleanup cascade). Piranha will NOT read
``[[edges]]`` out of ``rules.toml`` — they must be a separate file.

The engine ships built-in feature-flag *cleanup* rules for every language this
tool supports (C#, Dart, Go, Java, Kotlin, PHP, Python, Ruby, Swift and
TypeScript/TSX, which share one rule base). So a language's ``<base>.toml``
carries mainly SEED rules that replace the read with a boolean literal, and the
engine's cascade does the rest (fold ``if``, simplify boolean expressions, drop
dead statements). A rule here with the same name as a
built-in REPLACES it, so never copy a built-in in order to adjust it: the copy
shadows the engine's rule, and a fix made on either side stops reaching the
other. What a language carries beyond its seeds (const, entries, JSX) is either
flag policy or a gap the engine does not cover yet.

Rule files live as per-language flat files under ``rules/``:

* ``<base>.toml``            -> ``rules.toml``   (generic read + cleanup rules)
* ``<base>_const.toml``      -> prepended to ``rules.toml`` for files that pass
  the Gate 2 shadow check (see below)
* ``<base>_edges.toml``      -> copied to ``edges.toml``   (seed -> cleanup wiring)
* ``<base>_arguments.toml``  -> extra ``PiranhaArguments`` keyword flags

Two safety gates wrap the engine, both reached through
:mod:`flag_cleanup.syntax` because Piranha 0.4.8's filter language cannot
express either one:

* **Gate 1 (post-transform)** — every rewritten file is re-parsed; if the
  transform introduced a syntax error or put a reserved word in a binding
  position, the WHOLE transform is rolled back and :class:`UnsafeRewriteError`
  raised naming the file(s) refused. It is raised rather than returned as an
  empty diff because a refusal and a genuine no-match are opposite facts: one
  needs the customer to act, the other needs nothing at all.
* **Gate 2 (pre-flight)** — the const-propagation rules are withheld from any
  file that binds the flag-read's name more than once, which is the only sound
  way to avoid folding a shadowed reference to the wrong branch. Only
  TypeScript HAS const-propagation rules of ours; elsewhere the equivalent
  inlining is Piranha's own, so there is nothing to withhold.

Gate 2 splits the candidates into two groups, so Piranha may run twice. If the
second run panics, the first run's writes are already on disk — one more reason
the caller must reset the tree after any refusal raised from here rather than
trusting the engine's all-or-nothing buffering.

Neither gate says anything about the *key*: that is checked first, by
:func:`ensure_supported_key`, because a key outside the safe alphabet is a
hazard to the rule TOMLs themselves rather than to their output.

``ts`` and ``tsx`` share the ``ts`` rule base; only the Piranha language id
differs. Every other language has a rule base of its own name.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
import contextlib
import contextvars
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - project requires >=3.11
    import tomli as tomllib

from polyglot_piranha import PiranhaArguments, execute_piranha

from flag_cleanup import (
    argument_effects,
    callback_reads,
    blade_directives,
    inferred_null_types,
    py_key_survivors,
    swift_removed_members,
    cs_typeless_arms,
    java_null_arms,
    swift_empty_ternary,
    swift_ternary,
    contradicting,
    cs_kept_tests,
    cs_last_yield,
    cs_loose_defaults,
    cs_surviving_reads,
    php_key_survivors,
    php_pennant_tests,
    php_route_gates,
    php_surviving_reads,
    cs_orphan_usings,
    cs_unread_fields,
    csharp_residue,
    constant_args_csharp,
    constant_method_csharp,
    passthrough_csharp,
    ctor_param_removal,
    dart_field_removal,
    cross_file_dart,
    dart_override_pins,
    dart_provider_overrides,
    cross_file_keys,
    unused,
    csharp_gates,
    cross_file_kotlin,
    cross_file_php,
    cross_file_python,
    discarded_calls,
    fused_words,
    failing_assertions,
    indirect_assertions,
    go_comment_columns,
    go_defaults,
    go_emptied,
    go_handles,
    go_predeclared,
    go_setters,
    go_store_defaults,
    inert_calls,
    jvm_matchers,
    inert_load,
    file_deletion,
    git_ops,
    go_dead_code,
    go_initializers,
    go_arity,
    go_handle_reads,
    go_reach,
    go_read_effects,
    go_two_value,
    go_inline,
    go_stranded,
    jvm_constant_fields,
    jvm_emptied_tests,
    ts_emptied_tests,
    jvm_test_titles,
    jvm_class_eligibility,
    jvm_unread_members,
    kt_unread_entries,
    key_const,
    key_const_kept,
    line_width,
    kotlin_sentinel,
    forwarder_csharp,
    method_param_csharp,
    mock_stubs,
    own_file_keys,
    private_constant_params,
    python_accessor_patches,
    python_assigned_pins,
    python_flag_overrides,
    python_deleted_tests,
    python_overrides,
    python_pin_keys,
    python_gates,
    report_paths,
    residue,
    ruby_deleted_tests,
    ruby_guard_methods,
    python_attribute_fold,
    python_stored_attributes,
    ruby_held_locals,
    ruby_ivar_fold,
    ruby_owner_reach,
    source_index,
    call_site_comments,
    comment_clauses,
    comment_conjuncts,
    comment_phrases,
    comment_sentences,
    stale_comments,
    ts_barrels,
    ts_defaults_tables,
    ts_flag_maps,
    ts_forced_off,
    ts_test_pins,
    ts_saga_calls,
    ts_member_reads,
    ts_wrapper_tests,
    ts_key_names,
    ts_bound_overrides,
    ts_constant_params,
    ts_constant_props,
    ts_dead_code,
    ts_default_arguments,
    ts_exported_props,
    ts_hook_deps,
    ts_joined,
    ts_list_join,
    ts_unread_props,
    ts_fold,
    ts_saga_yield,
    ts_gates,
    ts_object_reads,
    ts_table_reads,
    ts_expectations,
    ts_key_survivors,
    ts_param_pins,
    ts_readiness_gates,
    ts_unused_options,
    ts_argument_effects,
    ts_branch_tests,
    ts_callback_reads,
    ts_refers,
    ts_shared_pins,
    ts_tests,
    ts_test_providers,
    wrapper_inline,
    py_removed_state_tests,
    removed_state_tests,
    ruby_reports,
    scope_kinds,
)
from flag_cleanup.kotlin_sentinel import Rewrite
from flag_cleanup import go_load_effects
from flag_cleanup.php_fold import fold_literal_conditions as fold_php_literal_conditions
from flag_cleanup import python_constant_function
from flag_cleanup import syntax
from flag_cleanup.python_fold import inline_literal_bindings, marker_for
from flag_cleanup.key_const_visibility import VisibleKeyConst
from flag_cleanup.syntax import (
    collapse_introduced_blank_runs,
    collapse_introduced_carriage_returns,
    collapse_introduced_double_spaces,
    const_path_is_safe,
    externally_visible_key_consts,
    remove_dead_loops,
    remove_unreachable_statements,
    unreachable_is_fatal,
    source_is_unreadable,
    strip_introduced_trailing_whitespace,
    refusal_reason,
)
from flag_cleanup.primary_constructor import unread_parameters
from flag_cleanup.ts_unread_members import (
    UNREAD_FACTORY_PARAMETER,
    unread_constructor_parameters,
    unread_factory_parameters,
    unread_members,
)
from flag_cleanup import ts_new, ts_syntax, ts_title_state
from flag_cleanup.ts_syntax import count_syntax_errors, strip_dangling_type_separators
from flag_cleanup.inert_load import DECLARED_LOAD
from flag_cleanup.unused import MODULE_MARKER, go_import_facts, remove_stranded_bindings, unread_locals

logger = logging.getLogger(__name__)

from flag_cleanup import rule_synthesis
from flag_cleanup import py_adapters, py_async_reads, ts_async_reads

RULES_DIR = Path(__file__).parent / "rules"


class PiranhaTransformError(RuntimeError):
    """Piranha aborted instead of producing a transform.

    Raised when the Rust engine panics — most importantly on its own
    "Produced syntactically incorrect source code" self-check, which fires when
    a rule rewrote something it should not have. Piranha validates before it
    writes, so the codebase on disk is untouched when this is raised.

    Callers should treat it exactly like an empty diff: skip the flag, open no
    PR. It is a distinct type (rather than a silent ``""``) so the orchestrator
    can log it — a rule that trips the self-check is a rule bug, not a
    "nothing matched".
    """


#: How the engine words its refusal to rewrite a file it cannot parse in the
#: first place ("Failed to parse … will not rewrite a file it cannot read").
#: That is the ONE abort that is a property of the customer's source. Every
#: other abort — the post-rewrite "Produced syntactically incorrect source
#: code" self-check, a refusal to write a reserved word into a name position,
#: anything a later engine adds — fires after the engine read the file fine,
#: so it is a defect in the rewrite. :func:`_quarantine_and_retry` quarantines
#: only an abort carrying this phrase. Matched positively, rather than by
#: listing the others, so an abort nobody has seen yet stops the flag instead
#: of shipping a partial removal.
_UNREADABLE_INPUT = "will not rewrite a file it cannot read"

#: Template grammars whose views the engine may WITHHOLD (a file it read, would
#: not rewrite, and returns unchanged with a ``skipped_reason``).
_TEMPLATE_VIEW_GRAMMARS = frozenset({"erb"})

#: How a withheld view's reason starts when the engine withheld it at the END of
#: the run: its rewritten view could not be aligned with the template, or the
#: rewrite would delete or change a statement tag Rails trims differently. The
#: rewrite of a flag this view reads would have been wrong, so the flag is
#: refused. Every other reason is a READ-TIME withhold (a byte-order mark, the
#: reserved `_erb_r` prefix, a template that does not parse, a region gap, a
#: synthesized view that did not parse): the file is left alone and named in the
#: pull request's caveat with the engine's reason, as an unparseable file of any
#: other language is. The engine exposes no structured field for the difference,
#: so these prefixes are pinned by ``test_erb_trim_markers``.
_END_OF_RUN_WITHHOLD_PREFIXES = (
    "rewritten view could not be aligned",
    "the fold would delete or change",
)

#: The reason a quarantined file is listed with. The pull request body keys on
#: the leading word to give these files a block of their own.
UNPARSEABLE_REASON = (
    "unparseable: the engine could not parse this file, so it was left exactly "
    "as it was and still reads this flag"
)

#: How a flag-keyed table kept by :mod:`flag_cleanup.ts_table_reads` is listed.
TABLE_HOLD_PREFIX = "flag-keyed table entry kept:"


class UnsafeRewriteError(RuntimeError):
    """Gate 1 refused the rewrite; everything it wrote has been rolled back.

    Carries the paths so the refusal can be *named*. This is the whole point of
    the type: before it existed a Gate 1 rejection returned ``""``, which the
    run reported as ``[no-changes]`` and exit 0 — indistinguishable from
    "nothing in this repo reads the flag". A single file whose rewrite cannot
    be made safe (``} else if (<read>) { … }`` with no trailing ``else`` is a
    perfectly ordinary shape) therefore produced a permanent, silent
    ``[no-changes]`` on every scheduled run, for that flag, forever — the exact
    outcome the whole gate design was meant to avoid.

    ``refused`` are the files whose own rewrite did not survive the gate, and
    ``reasons`` says which check stopped each one;
    ``discarded`` are the files that rewrote cleanly but were rolled back with
    them, because the rollback is deliberately all-or-nothing (see
    :func:`run_piranha`).
    """

    def __init__(
        self,
        message: str,
        refused: Iterable[str] = (),
        discarded: Iterable[str] = (),
        reasons: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.refused = tuple(refused)
        self.discarded = tuple(discarded)
        # Which check refused each file, worded for the reader. Most are not
        # about syntax at all, so without this a refusal sent people looking for
        # a parse error in a file that parsed fine.
        self.reasons = dict(reasons or {})


class UnsupportedFlagKeyError(ValueError):
    """The flag key cannot be substituted into a Piranha rule safely.

    See :func:`ensure_supported_key`. Raised — never worked around — because
    every alternative is worse: the key reaches the rules as *regex* source, so
    the engine either panics (``)``, ``[``, ``{``), silently matches nothing
    (``$``, ``+``), or, for a ``"``, closes the query's string literal and lets
    the key's remainder be read as rule syntax.
    """


# Characters a flag key may hold and still be substituted into the rules
# verbatim. An ALLOW-list, not a list of dangerous characters, because the
# unsafe set is not knowable from here: Piranha compiles the `#eq?` predicate's
# operand to a REGEX (verified — a key of `a)b` fails with "regex parse error:
# unopened group"), so every regex metacharacter is a hazard whose exact
# behaviour is an engine implementation detail. `a$b` and `a+b` match nothing
# at all and report a clean "no changes"; `a"b`, `a)b`, `a[b`, `a{b` panic the
# engine; and a `"` is a query-injection surface into rules that run over the
# customer's own source.
#
# This is exactly the alphabet `branches._SAFE_BRANCH_CHARS` keeps verbatim,
# and a strict superset of the Featureflip canonical key format (lowercase
# alphanumeric segments joined by single `-`/`_`), so no key a customer can
# create today is refused. It is deliberately NOT the branch-name rule itself:
# `removal_branch` *escapes* anything outside the set (two keys must never
# collide onto one branch), which is possible for a ref name and is not
# possible for a tree-sitter query operand.
_SAFE_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)


def ensure_supported_key(flag_key: str) -> None:
    """Raise :class:`UnsupportedFlagKeyError` unless the key is safe to substitute.

    Called before the engine is constructed, so an unrepresentable key costs a
    clear per-flag refusal instead of a Rust panic (or, worse, a rewrite driven
    by a regex the key smuggled into the rules).
    """
    if not flag_key:
        raise UnsupportedFlagKeyError("flag key is empty")
    unsupported = sorted({char for char in flag_key if char not in _SAFE_KEY_CHARS})
    if unsupported:
        raise UnsupportedFlagKeyError(
            f"flag key {flag_key!r} contains character(s) this tool cannot search "
            f"for safely: {', '.join(repr(char) for char in unsupported)}. Keys are "
            "substituted into the rewrite rules, where anything outside "
            "[A-Za-z0-9_-] is either rejected by the engine or matched as a "
            "regular expression rather than as text. Rename the flag, or add the "
            "key to the `ignore` input to stop reporting it"
        )


#: A key's spelling in the CODE, mapped from a Featureflip key by the
#: `key-aliases` input: the safe alphabet above plus `.` and `:`, which other
#: vendors' keys use (`experimental.agents`, `following_v2:enable`), starting
#: and ending in a letter, digit or `_`. Only these two are added, and only for
#: an aliased key, because only these two were measured safe at every layer
#: the key reaches (see :func:`rule_operand`): neither is special in a query
#: string, `#eq?`/`#not-eq?`/`#any-of?` compare text, and every Python pattern
#: built from a key escapes it.
CODE_KEY_RE = re.compile(r"\A[A-Za-z0-9_](?:[A-Za-z0-9_.:-]*[A-Za-z0-9_])?\Z")


def ensure_supported_code_key(code_key: str) -> None:
    """Raise :class:`UnsupportedFlagKeyError` unless ``code_key`` is a spelling
    an alias may map a flag to (:data:`CODE_KEY_RE`)."""
    if not CODE_KEY_RE.match(code_key):
        raise UnsupportedFlagKeyError(
            f"code key {code_key!r} is not a spelling this tool can search for "
            "safely: it must be letters, digits, '_', '-', '.' and ':', starting "
            "and ending with a letter, digit or '_'"
        )


def rule_operand(key: str) -> str:
    """``key`` as the value of a hole the rules compare it through.

    The value reaches two layers. In the query it sits inside a predicate
    string, where tree-sitter drops a backslash before any character but
    ``n``/``r``/``t``/``0``, so ``\\.`` compares as ``.``. The engine also joins
    every hole value into a REGEX that picks which files to parse at all, and
    there an unescaped ``.`` matches any character: harmless (more files are
    parsed, none matches a rule they do not hold), but escaping it makes the
    pre-filter exact too. A key without a ``.`` is returned unchanged.
    """
    return key.replace(".", "\\.")


# Maps the tool's language token -> (Piranha language id, rule-file basename,
# source extensions). See PiranhaLanguage in polyglot_piranha/__init__.pyi for
# the valid ids.
#
# The extensions mirror what Piranha itself accepts and are NOT a free choice:
# each PiranhaLanguage carries its own extension list and silently ignores any
# file outside it — no error, so a flag read in such a file is left behind
# while we report the flag "removed". Still true and still measured against the
# pinned wheel: handing `.js`, `.tsx`, `.txt` or `.es6` to the typescript
# language leaves the file completely untouched.
#
# What is no longer true is the CARDINALITY, and that is the half that decides
# whether widening this tuple is worth doing. A language used to carry exactly
# one extension, which made a wider tuple here pure decoration; piranha#25
# turned the engine's per-language `extension: String` into a `Vec<String>` and
# piranha#85 used it to claim `.mts`/`.cts` for typescript. So widening the
# tuple to an extension the ENGINE claims is now the whole change — all eight
# below transform, verified one file per extension. Widening it past what the
# engine claims still does nothing, silently, which is the trap this paragraph
# exists to keep marked.
#
# Whatever stays unclaimed is surfaced rather than closed. The
# `unprocessed_extensions` set below is derived from this table rather than
# hardcoded, and feeds the warning that reaches the run output and the
# pull-request body.
@dataclass(frozen=True)
class _Language:
    """How one language token maps onto the engine and the rule files.

    ``true_literal``/``false_literal`` exist because the ``@treated``
    substitution is pasted into the rules as TEXT, so it must be spelled the way
    the target language spells it. Everything Piranha supports except Python
    uses lowercase; Python needs ``True``/``False``. Getting this wrong is
    silent and severe — the engine happily emitted ``if true:``, which is a
    ``NameError`` at run time rather than a syntax error, so it survives a parse
    check.

    They spell ``@untreated`` too, which is the same two values swapped. That
    one is compared against a SOURCE literal rather than emitted into one, so a
    wrong spelling there fails the other way round: the comparison never
    matches, every entry prong keeps deleting, and #3050 comes back silently.
    ``contradicting.py`` reads the same two fields for its detector, so the two
    halves cannot disagree about how a language spells ``false``.
    """

    piranha_id: str
    rule_base: str
    extensions: tuple[str, ...]
    true_literal: str = "true"
    false_literal: str = "false"
    #: How the customer-facing surfaces spell this language — README's
    #: "Supported languages" sentence and `action.yml`'s own description.
    #: Keyword-only and DEFAULTLESS on purpose: it is the forcing function that
    #: makes adding a language to this dict fail until the published docs name
    #: it too. `tests/test_packaging.py` compares both surfaces against this
    #: registry, which is what stops a language shipping fully working and
    #: fully undocumented, green (see the roster tests there for why prose was
    #: the one part of adding a language that nothing checked).
    display_name: str = field(kw_only=True)
    #: Suffixes inside ``extensions`` that another language claims ahead of this
    #: one: ``.blade.php`` ends in ``.php``, and it is the ``blade`` language's.
    #: A file ending in one is never this language's (:meth:`owns`).
    excludes: tuple[str, ...] = field(default=(), kw_only=True)
    #: A template syntax hosted by another language (ERB is Ruby's, Blade is
    #: PHP's) rather than a programming language of its own. Nothing here
    #: behaves differently for it; it is how a "supported languages" count is
    #: told apart from the roster of everything this tool rewrites.
    template: bool = field(default=False, kw_only=True)

    def owns(self, path: str) -> bool:
        """Whether ``path`` is one of this language's files."""
        return path.endswith(self.extensions) and not (
            self.excludes and path.endswith(self.excludes)
        )


_LANGUAGES: dict[str, _Language] = {
    # `.mts` and `.cts` are the ESM/CommonJS suffixes TypeScript mirrors from
    # Node's `.mjs`/`.cjs`, and both are ordinary TypeScript to this grammar:
    # `.mts`'s top-level `await` is an expression statement, and `.cts`'s
    # `import x = require(...)` / `export =` are TypeScript's own import-equals
    # forms. Claimed by the engine as of piranha 0.10.0 (piranha#85); before
    # that the `typescript` language took `.ts` alone, so an `.mts` file was
    # never discovered and this tool listed it as unprocessed.
    "ts": _Language(
        "typescript", "ts", (".ts", ".mts", ".cts"), display_name="TypeScript"
    ),
    "tsx": _Language("tsx", "ts", (".tsx",), display_name="TSX"),
    # JavaScript reuses the TS cascade WHOLESALE — no rules of its own. The
    # engine's `javascript` arm parses with the TSX grammar (piranha#25), which
    # is the same grammar `tsx` above uses, so every node shape `rules/ts.toml`
    # matches is present. Verified against 0.6.0 rather than assumed: all four
    # extensions really are processed, `.ts` is correctly NOT (so `ts` and `js`
    # cannot double-process a file), and the unmodified ts cascade produces the
    # same rewrite it does for `.tsx`.
    #
    # This is also the first language to claim more than one extension, which
    # only became possible when piranha#25 turned the engine's per-language
    # `extension: String` into a `Vec<String>`.
    "js": _Language(
        "javascript",
        "ts",
        (".js", ".jsx", ".mjs", ".cjs"),
        display_name="JavaScript",
    ),
    "java": _Language("java", "java", (".java",), display_name="Java"),
    "go": _Language("go", "go", (".go",), display_name="Go"),
    # `True`/`False`, not `true`/`false` — see the docstring above. Python is
    # also the only language here whose fold is PARTIAL by design: the engine
    # cannot re-indent, so a branch of more than one statement is left standing
    # and `syntax.py`'s residual-condition check turns that into a refusal
    # rather than a half-removal. See the header of rules/python.toml.
    "python": _Language("python", "python", (".py",), "True", "False", display_name="Python"),
    # Kotlin only works because of a PRE-PASS: the engine's bundled grammar
    # cannot see inside a string literal, so a rule can match `boolVariation(…)`
    # but not check which flag it reads. `flag_cleanup.kotlin_sentinel` marks
    # the matching calls first. See rules/kt.toml.
    #
    # `.kts` is a Kotlin script — a Gradle build file is the common one. It
    # differs from `.kt` only in allowing statements at the top level, which
    # `source_file` already accepts, so the same grammar, the same cascade and
    # the same pre-pass apply. Claimed by the engine as of piranha 0.10.0
    # (piranha#85). BOTH grammars in the path were checked, not just the
    # engine's: the pre-pass parses with the separately-versioned
    # `tree-sitter-kotlin` wheel and sees the file FIRST, so a script it could
    # not read would be sentinel-ified wrong before the engine ever ran. It is
    # content-driven and never looks at the suffix, so nothing there needed a
    # change. Claiming build files is safe because coverage is decided by the
    # SEED RULE, not the suffix: a script with no flag read matches nothing.
    #
    # The obvious worry — a script is ALL top level, and a top-level binding is
    # the shape the engine does not inline — was measured rather than reasoned
    # about, and `.kt` and `.kts` come back byte-identical for it: a top-level
    # `val on = <read>` folds to `val on = true` in BOTH, references intact and
    # correct. So the residue is a pre-existing Kotlin property that scripts
    # merely meet more often, not something claiming `.kts` introduces.
    "kt": _Language("kotlin", "kt", (".kt", ".kts"), display_name="Kotlin"),
    # The shortest language here — see rules/csharp.toml's header. Piranha's
    # C# built-ins (added by the same fork program that unlocked this grammar)
    # already carry the trailing-else-if-false fix java.toml has to hand-roll,
    # so the seed rule is the whole file. `piranha_id="csharp"` and `"cs"` are
    # both accepted by the engine (verified against the installed wheel); the
    # spelled-out form is used for readability, matching "kotlin"/"typescript"
    # above rather than the two-letter `rule_base`/extension.
    "csharp": _Language("csharp", "csharp", (".cs",), display_name="C#"),
    # PHP rides the engine's built-in cascade (piranha#21) the way C# does, so
    # `rules/php.toml` is a seed rule plus two trailing-`elseif` rules — see its
    # header. The engine registers `LANGUAGE_PHP`, the HTML-aware variant, NOT
    # `LANGUAGE_PHP_ONLY`: a `.phtml` template is ordinary PHP with markup
    # around it, and the HTML-aware grammar is a strict superset for every
    # shape these rules match.
    #
    # `.inc` and `.module` are claimed because Drupal and a lot of older PHP
    # use them for real code. `.inc` is the loose one — it means "include", and
    # other ecosystems use it too — but non-PHP content is inert (it parses as
    # one `text` node and matches no rule). The one shape that is NOT inert is
    # an `.inc` holding an XML declaration: `<?xml` scans as a PHP short open
    # tag, the file fails the engine's parse check, and the run aborts. That
    # only happens when the file also MENTIONS the flag key (nothing else is
    # handed to the engine), and `_quarantine_and_retry` turns it into a
    # reported skip — at the cost of one engine invocation per candidate file.
    #
    # `.blade.php` is excluded: a Laravel Blade view is the `blade` language's
    # below, and a file is handed to one run only.
    "php": _Language(
        "php",
        "php",
        (".php", ".phtml", ".inc", ".module"),
        display_name="PHP",
        excludes=(".blade.php",),
    ),
    # Ruby rides the engine's built-in cascade the way C# and PHP do, so
    # `rules/ruby.toml` is a seed rule and nothing else — the engine carries
    # 1,158 lines of Ruby cleanup rules, reached through the
    # `replace_expression_with_boolean_literal` group.
    #
    # `.rake` is ordinary Ruby — a Rakefile task body is method calls with
    # blocks and nothing else — so it takes the same grammar and the same
    # cascade. Claimed by the engine as of piranha 0.10.0 (piranha#85), and
    # worth claiming because task bodies are exactly where an operational flag
    # read tends to live.
    #
    "ruby": _Language("ruby", "ruby", (".rb", ".rake"), display_name="Ruby"),
    # ERB, and the FIRST TEMPLATE LANGUAGE here. `rule_base="ruby"` is the
    # load-bearing part: `.erb` runs `rules/ruby.toml`, `ruby_edges.toml` and
    # `ruby_arguments.toml` with no copy, so "ERB gets the Ruby cascade
    # unmodified" is true BY CONSTRUCTION rather than by discipline. There is
    # deliberately no `rules/erb.toml` — a copy is a second file to keep in
    # step, and a drift between the two would be silent. Precedent is the
    # `tsx` entry above, which rides `rules/ts.toml` the same way.
    #
    # The engine reads a template through a synthesized Ruby VIEW: markup
    # collapses to `_erb_rN` placeholder statements, the ordinary Ruby cascade
    # runs on the synthesized Ruby, and the template is reconstructed after the
    # last pass (piranha#88, 0.11.0). Before that view the engine could see no
    # Ruby statements between `<% if x %>` and `<% else %>`, so both arms were
    # invisible and the cascade folded the read and stopped, leaving
    # `<% if false %>` standing over both — a silent residue, not a removal.
    # (The reason recorded here before 0.11.0 was that the engine had no
    # HTML-aware Ruby variant the way it has `LANGUAGE_PHP` for `.phtml`. That
    # was never the blocker: `tree-sitter-embedded-template` plus
    # `included_ranges` already yields a correct Ruby tree over a template.)
    #
    # 0.12.0 (piranha#90) is what made claiming it worth doing. A read in an
    # `elsif` rung with a LIVE rung after it made the engine refuse the
    # promotion, so the file came back byte-identical on the treatment that
    # should have cleaned it — a green run that does nothing for half a
    # repository's flags. Re-measured against a 0.11.0 wheel while writing
    # `tests/fixtures/erb/dead_elsif`, so that fixture fails against one; the
    # oracle is `.rb`, since the same shape in plain Ruby and in a template
    # must reach the same decision.
    #
    # The other half of the claim is GATE 1, and it needed new machinery rather
    # than a profile row — see `syntax.py`'s `erb` profile and `code_view`. The
    # short version: the gate parses the file with the TEMPLATE grammar (a
    # bare Ruby grammar reads a template's markup as damage — 22 false refusals
    # over 324 real engine runs, zero true positives) and judges the host code
    # through a derived code view under Ruby's own profile.
    "erb": _Language("erb", "ruby", (".erb",), display_name="ERB", template=True),
    # Laravel Blade, the SECOND template language, and PHP's the way ERB is
    # Ruby's: `rule_base="php"` runs `rules/php.toml` and its siblings with no
    # copy. The engine reads a view through a synthesized PHP view (its
    # `blade_view`): `@if`/`@elseif`/`@else`/`@endif`, `@unless` and Pennant's
    # `@feature` family become a braced `if`, `{{ }}`/`{!! !!}` echoes become
    # calls, and everything else is an opaque placeholder; the template is
    # rebuilt from the original bytes outside the rewritten spans. Pennant's
    # `@feature('k')` reads through `__blade_feature('k')` in that view, which
    # `rule_synthesis.accessors_for` clones a rule for when `active` (Pennant's
    # `Feature::active`) is a declared accessor.
    #
    # `.blade.php` is a COMPOUND suffix, so `source_files` matches it on the
    # whole name, and `php` excludes it (`_Language.owns`). Gate 1 is split
    # like ERB's: the profile's grammar is PHP's, to which a view is one inert
    # `text` node, and the host checks judge a code view under the `php`
    # profile (see `syntax.py`'s `blade` profile).
    "blade": _Language("blade", "php", (".blade.php",), display_name="Blade", template=True),
    # Dart rides the engine's built-in cascade (piranha#70/#71) like C#, PHP and
    # Ruby, so `rules/dart.toml` is a seed rule and nothing else.
    #
    # The grammar the RULES query (the engine's bundled tree-sitter-dart, 0.2.0
    # plus one arrow-body fix) and the grammar GATE 1 parses with (PyPI's
    # 0.1.0) are different grammars,
    # not two versions of one — see rules/dart.toml and CLAUDE.md.
    "dart": _Language("dart", "dart", (".dart",), display_name="Dart"),
    # Swift was parked for three reasons and all three are now resolved
    # (#2610), measured on fork 0.10.0 rather than inferred:
    #
    # 1. SPEED. The engine's Swift cascade took 67s to remove one flag from a
    #    nine-line file. It is now ~1.9s. Still the slowest language here by a
    #    wide margin — Java is 0.04s and Go 0.017s on the same shape — but that
    #    is ~46x, not the ~2000x that made two fixtures 93% of the suite. A
    #    file the seed rule does not match costs nothing (0.000s); the 1.9s is
    #    entirely the rewrite cascade, so the bill scales with removals, not
    #    with repository size.
    # 2. THE ABORT. The engine intermittently corrupted the heap and SIGABRTed,
    #    which is unrecoverable — an abort is not a panic, so
    #    `PiranhaTransformError` never fires and the rollback never runs. Not
    #    reproduced: 144 invocations in one process across six shapes and both
    #    treatments, zero aborts, RSS flat at ~44.9 MB. The tree-sitter 0.25
    #    Swift redesign (piranha#5) is the likely fix.
    # 3. THE INVERSION, which was the disqualifying one and was recorded as
    #    unexplained. It is explained: the Swift grammar then gave prefix `!`
    #    the wrong precedence, so the bang parsed INSIDE the call expression
    #    the seed rule replaces and was silently deleted. It had nothing to do
    #    with the edge wiring it was attributed to. The grammar now puts the
    #    `!` around the call; rules/swift.toml explains the rule pair that
    #    handled both shapes.
    "swift": _Language("swift", "swift", (".swift",), display_name="Swift"),
}

#: The languages whose files the engine reads through a synthesized view, and
#: whose comments are markup or template syntax rather than host-language
#: comments, so the comment passes leave them alone.
_TEMPLATE_LANGUAGES = frozenset({"erb", "blade"})

# Every extension a flag read can plausibly live in, across every language
# family this tool knows about. The complement of whatever the configured
# languages cover is what this tool CANNOT process — see
# :func:`unprocessed_extensions`.
#
# Deliberately a strict superset of the extensions in ``_LANGUAGES``: adding a
# language must SHRINK the unprocessed set, and that only works if the whole
# universe is enumerated in one place. The entries with no language behind them
# are the honest part — each is a file a customer can really put a flag read in
# and this tool will really not touch. **That roster is EMPTY, for the first
# time**: every extension below is claimed by a language above, so
# `unprocessed_extensions(supported_languages())` returns nothing at all.
#
# An empty roster does NOT retire this set — it makes it more load-bearing, not
# less, and reading it as "nothing left to enumerate" is the way it would rot.
# Two derivations still run off it every time, and both stay live:
#
#   * a run configured with a SUBSET of the languages (`languages: ts` in a
#     repository whose Ruby also reads the flag) subtracts only what it
#     covers, so the caveat still fires and still names `.rb`/`.erb`. That is
#     the case the warning exists for, and it is unaffected by full coverage.
#   * a NEW extension a customer can hold a read in still has to be added here
#     the moment we ship an SDK for it — the bar for entry is "we ship an SDK
#     a customer can read a flag with", NOT "this tool can process it". A
#     suffix absent from this set is not reported as unprocessed, it is
#     INVISIBLE, because the derivation subtracts covered extensions FROM this
#     universe. So the next language ships two entries, not one, exactly as
#     every language before it did.
#
# That roster used to be five lines long. `.mts`/`.cts`, `.kts` and `.rake` all
# left it in #2675 — the engine claims them as of piranha 0.10.0 (piranha#85)
# and the `_LANGUAGES` tuples above claim them in turn, which is the pairing
# that matters: an extension listed in only one of the two places is either a
# caveat that never clears or a tuple entry that quietly does nothing.
# (`.js/.jsx/.mjs/.cjs` left the same way in #2607, `.swift` in #2610, and
# `.erb` — the last one — with the `erb` language above.)
#
# `.pyi` left it for the OPPOSITE reason and is deliberately GONE rather than
# unresolved (#2675). It fails the bar above from the far side: a stub declares
# an interface, so there is no live read in one to survive.
#
# This reverses an earlier call, and the argument it reverses deserves stating.
# `.pyi` was kept because a stub CAN carry a default argument, so a read was
# held to be possible rather than assumed away. The half that reasoning misses
# is that a stub is never EXECUTED — it is consumed by a type checker, and a
# default there is documentation (PEP 484 spells it `...` precisely because the
# value is inert). So even the one shape that argument identifies is not a live
# read: fold the flag out of the runtime module and a stale annotation beside
# it changes no behaviour. The warning's claim is that a read SURVIVES, and a
# file that cannot host one can only ever make that claim falsely.
#
# Dropping it narrows the universe, so re-read the paragraph above before
# copying this: doing that to a suffix that CAN hold a read is precisely the
# silent overclaim this set exists to prevent. `.pyi` qualifies only because no
# upstream work would ever make it processable — there is nothing to process.
#
# It spans FAMILIES on purpose. Configuring `languages: ts` in a repository
# whose Go code also reads the flag leaves a live read behind, and that is
# exactly the case the warning exists for — a pull request claiming the flag is
# removed while it demonstrably is not.
#
# The bar for entry is "we ship an SDK a customer can read a flag with", NOT
# "this tool can process it" — those are different questions and conflating
# them is what left PHP, Ruby and Dart out. An extension absent from this set
# is not reported as unprocessed, it is invisible: the derivation below
# subtracts covered extensions FROM this universe, so a suffix that was never
# in it cannot come out. Being unsupported is a caveat; being unenumerated is
# a pull request that claims a flag is gone while every read survives.
#
# `.inc` is the loose one — it means "include", and NASM, Pascal, C and
# Makefiles use it too. Claimed anyway, on the same reasoning the engine uses
# for it: the cost of a false entry here is one extra line in a caveat, while
# the cost of a missing one is the silent overclaim above. The scan only ever
# reaches files that already mention the flag key, so an unrelated `.inc` has
# to name the key to be listed at all.
KNOWN_EXTENSIONS = frozenset(
    {
        ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
        ".java",
        ".go",
        ".swift",  # claimed by the swift language since #2610
        ".kt", ".kts",
        ".py",  # NOT `.pyi` — see the note above
        ".cs",
        ".php", ".phtml", ".inc", ".module",  # claimed by the php language
        ".rb", ".rake",  # claimed by the ruby language
        ".erb",  # claimed by the erb language — the last unclaimed one
        ".blade.php",  # claimed by the blade language, ahead of php's `.php`
        ".dart",  # claimed by the dart language
    }
)

# Never customer source; skipped so a vendored copy of an SDK can't be rewritten
# and so the candidate scan doesn't read a whole dependency tree.
_SKIP_DIRS = frozenset({".git", "node_modules"})


#: The languages whose rules can read a key that is not the first argument.
KEY_POSITION_LANGUAGES = frozenset({"python", "go", "ts", "tsx", "js"})

#: The languages whose rules read a flag map (`flags[KEY]`, the `flag-maps` input).
_FLAG_MAP_LANGUAGES = frozenset({"ts", "tsx", "js"})


def supported_languages() -> tuple[str, ...]:
    """Return the language tokens ``run_piranha`` accepts."""
    return tuple(_LANGUAGES)


def unprocessed_extensions(languages: Iterable[str]) -> tuple[str, ...]:
    """Extensions that can hold a flag read but ``languages`` will not process.

    DERIVED from the configured languages, never hardcoded: with
    ``languages=("ts",)`` a ``.tsx`` file holding a live read is just as
    unprocessed as a ``.js`` one, and a hardcoded "everything except .ts/.tsx"
    list would stay silent about it — the exact way this tool could mislead a
    customer into thinking a flag was fully removed.

    Unknown language tokens contribute nothing (they are rejected by
    ``Config.from_env`` long before this runs), which errs toward warning about
    MORE files rather than fewer.
    """
    processed = {
        extension
        for language in languages
        if language in _LANGUAGES
        for extension in _LANGUAGES[language].extensions
    }
    return tuple(sorted(KNOWN_EXTENSIONS - processed))


def candidate_files(
    repo_dir: str,
    language: str,
    flag_key: str,
    languages: Iterable[str] = (),
    accessors: tuple[str, ...] = (),
    inline_wrappers: bool = True,
) -> list[str]:
    """:func:`_candidate_files_for` under the same reading of the key as the
    transform that follows (see :func:`_holder_named_like_key`)."""
    with _holder_named_like_key(repo_dir, language, flag_key):
        return _candidate_files_for(repo_dir, language, flag_key, languages, accessors, inline_wrappers)


def _candidate_files_for(
    repo_dir: str,
    language: str,
    flag_key: str,
    languages: Iterable[str] = (),
    accessors: tuple[str, ...] = (),
    inline_wrappers: bool = True,
) -> list[str]:
    """Every file :func:`run_piranha` could rewrite for this dir/language/key.

    Public because the orchestrator needs the exact same set to snapshot before
    the transform: ``run_piranha`` hands Piranha this explicit file list as
    ``paths_to_codebase``, so it is a sound *superset* of what the engine can
    possibly write. A snapshot of it is therefore a complete undo, which
    ``git checkout`` alone is not (it restores tracked files only — see
    ``git_ops.WorktreeSnapshot``).

    Files that only mention a hoisted key constant declared in another
    candidate are included too, so the undo snapshot covers the readers the
    cross-file pass may rewrite.

    ``languages`` is every language of the run. A mention in a file of
    another of them that shares this one's key-constant family (a ``.tsx``
    reader of a ``.ts`` constant) is included as well, when no other run of
    the family can rewrite it: it must not name the key itself, nor a constant
    declared in a file of another configured member of the family, in code.
    Either would make that run rewrite its reads too, and a file whose reads
    two runs rewrite comes out depending on which ran first. A comment is
    prose (see :func:`_sibling_hold`): its own run only tidies the comment,
    which gives the same file in either order. Left out, its read stays, so
    the transform refuses the flag (:func:`_refuse_unrewritten_readers`).

    With ``inline_wrappers``, a file of this language that calls a member
    which may be a keyless wrapper of this flag (one whose whole body is a
    read, judged loosely from the files above; see
    :func:`wrapper_inline.candidate_names`) is included as well, so the undo
    snapshot covers the call sites the wrapper pass may rewrite -- and, for
    C#, a file naming a type that declares a member of such a name, where a
    test may set a fake the test-double pass resolves. A caller in a
    configured sibling of the family (a ``.tsx`` caller of a ``.ts`` wrapper) is
    included too, under the exclusions above: it must not hold the key, nor
    mention a constant or a candidate wrapper another configured member
    declares. ``accessors`` is needed for that judgement and nothing else. A
    JavaScript file's own declaration file (``flags.d.ts`` beside
    ``flags.js``) naming a candidate is admitted under the same exclusions,
    whether or not a TypeScript run is configured: the close-out deletes the
    declarations there that describe a wrapper it deletes.

    Raises ``ValueError`` for an unsupported ``language``, exactly like
    :func:`run_piranha`.
    """
    accessors = rule_synthesis.accessors_for(language, accessors)
    wrappers_on = inline_wrappers and wrapper_inline.profile(language) is not None
    # What the other configured family members' runs take, computed at most
    # once per call and only when a sibling mention turns up.
    claims: dict[tuple[str, ...], re.Pattern[str]] = {}
    found = _candidate_files_without_wrappers(
        repo_dir, language, flag_key, languages, accessors, wrappers_on, claims
    )
    if not wrappers_on:
        return found
    names = wrapper_inline.candidate_names(found, language, flag_key, accessors)
    if not names:
        return found
    if language == "csharp":
        # A test sets a C# fake (an inert sibling) through its knob, spelling
        # the fake but no wrapper; every type declaring a member of a
        # candidate's name is a superset of the fakes.
        from flag_cleanup import wrapper_csharp

        names = names | wrapper_csharp.candidate_fake_owners(repo_dir, names)
    spec = _language_spec(language)
    root = Path(repo_dir)
    resolved_root = root.resolve()
    siblings = sorted(set(wrapper_inline.profile(language).siblings) & set(languages))
    sibling_extensions = tuple(ext for sibling in siblings for ext in _LANGUAGES[sibling].extensions)
    described = _declaration_files(found)
    extra: list[str] = []
    for mention in cross_file_keys.mention_files(repo_dir, names, exclude=found):
        # A JavaScript wrapper's own `.d.ts`, whose declarations of it go with
        # it, whether or not a TypeScript run is configured. Admitted like a
        # sibling caller, under the same exclusions.
        sibling = (bool(sibling_extensions) and mention.endswith(sibling_extensions)) or (
            str(Path(mention).resolve()) in described
        )
        if not (sibling or spec.owns(mention)):
            continue
        if not cross_file_keys.within(Path(mention), resolved_root):
            continue  # outside this run; the wrapper pass reports the call instead
        if sibling:
            try:
                text = Path(mention).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue  # never admitted; the wrapper pass reports it
            # Whole text, comments included: a declaration file that names the
            # key in a comment is its own run's, and one file edited by two runs
            # comes out depending on which ran first (see :func:`_sibling_hold`
            # for why a key constant's reader is judged on its code instead).
            if _names_key(text, flag_key, mention):
                continue  # its own run rewrites it
            if _claimed(claims, root, siblings, flag_key, accessors, True).search(text):
                continue  # a candidate of another run of the family as well
        if root.is_dir():
            mention = str(root / os.path.relpath(mention, resolved_root))
        extra.append(mention)
    return found + sorted(set(extra) - set(found))


def _declaration_files(paths: Iterable[str]) -> frozenset[str]:
    """The hand-written declaration files (``flags.d.ts`` beside ``flags.js``)
    of ``paths`` that exist, resolved."""
    from flag_cleanup import cross_file_ts

    found = (cross_file_ts.declaration_file(path) for path in paths)
    return frozenset(str(Path(d).resolve()) for d in found if d is not None and Path(d).is_file())


def _claimed(
    claims: dict[tuple[str, ...], re.Pattern[str]],
    root: Path,
    siblings: Iterable[str],
    flag_key: str,
    accessors: tuple[str, ...],
    wrappers: bool,
) -> re.Pattern[str]:
    """:func:`_claimed_by_siblings` as a pattern, computed once per ``claims``."""
    key = (*siblings, str(wrappers))
    if key not in claims:
        claims[key] = cross_file_keys.mention_pattern(
            _claimed_by_siblings(root, siblings, flag_key, accessors, wrappers)
        )
    return claims[key]


def _own_candidates(root: Path, language: str, flag_key: str) -> list[str]:
    """The files of ``language``'s own extensions its run takes: those holding
    the key, and those reading a key constant they declare.

    Sibling-type readers are left out on purpose. They are what the caller is
    deciding about, and asking for them here would call back into the sibling.
    """
    spec = _LANGUAGES[language]
    holders = _candidate_files(root, spec.extensions, flag_key, spec.excludes)
    if not cross_file_keys.supported(language):
        return holders
    names = cross_file_keys.with_aliases(
        str(root), language, _key_const_names(holders, language, flag_key)
    )
    resolved_root = root.resolve()
    readers = [
        mention
        for mention in cross_file_keys.mention_files(str(root), names, exclude=holders)
        if spec.owns(mention) and cross_file_keys.within(Path(mention), resolved_root)
    ]
    return holders + sorted(set(readers))


def _claimed_by_siblings(
    root: Path,
    siblings: Iterable[str],
    flag_key: str,
    accessors: tuple[str, ...],
    wrappers: bool,
) -> set[str]:
    """The key constants, and with ``wrappers`` the candidate wrapper names, the
    other configured members of the family take. A file mentioning one would be
    rewritten by that member's run as well, so this run must not take it.

    A wrapper may be declared in a file that only reads a key constant, so the
    names come from the member's own readers too (:func:`_own_candidates`).
    """
    constants, wrapper_names = _sibling_claims(root, siblings, flag_key, accessors, wrappers)
    return constants | wrapper_names


def _sibling_claims(
    root: Path,
    siblings: Iterable[str],
    flag_key: str,
    accessors: tuple[str, ...],
    wrappers: bool,
) -> tuple[set[str], set[str]]:
    """:func:`_claimed_by_siblings` as its two halves: the key constants the
    other members declare, and (with ``wrappers``) their candidate wrappers."""
    constants: set[str] = set()
    wrapper_names: set[str] = set()
    for other in siblings:
        constants |= _key_const_names(
            _candidate_files(
                root, _LANGUAGES[other].extensions, flag_key, _LANGUAGES[other].excludes
            ),
            other,
            flag_key,
        )
        if wrappers:
            wrapper_names |= wrapper_inline.candidate_names(
                _own_candidates(root, other, flag_key), other, flag_key, accessors
            )
    return constants, wrapper_names


def _candidate_files_without_wrappers(
    repo_dir: str,
    language: str,
    flag_key: str,
    languages: Iterable[str],
    accessors: tuple[str, ...],
    wrappers: bool,
    claims: dict[tuple[str, ...], re.Pattern[str]],
) -> list[str]:
    spec = _language_spec(language)
    root = Path(repo_dir)
    found = _candidate_files(root, spec.extensions, flag_key, spec.excludes)
    if not cross_file_keys.supported(language):
        return found
    names = cross_file_keys.with_aliases(
        repo_dir, language, _key_const_names(found, language, flag_key)
    )
    siblings = [
        sibling
        for sibling in sorted(cross_file_keys.family(language) & set(languages))
        if sibling != language
    ]
    sibling_extensions = tuple(
        ext for sibling in siblings for ext in _LANGUAGES[sibling].extensions
    )
    resolved_root = root.resolve()
    extra: list[str] = []
    # A constant only some classes can read is another one everywhere else.
    enclosed = cross_file_php.enclosed_in(repo_dir, found, flag_key) if language == "php" and names else None
    mentions = (
        cross_file_keys.mention_files(repo_dir, names, exclude=found)
        if enclosed is None
        else sorted(enclosed - {str(Path(p).resolve()) for p in found})
    )
    # A default import binds the module's export under a name of its own, so
    # its importers spell none of `names`.
    mentions += [
        m
        for m in cross_file_keys.default_importer_files(repo_dir, language, found, flag_key)
        if m not in mentions
    ]
    for mention in mentions:
        sibling = mention.endswith(sibling_extensions)
        if not (sibling or spec.owns(mention)):
            continue
        if not cross_file_keys.within(Path(mention), resolved_root):
            continue  # outside this run; the resolution refuses it instead
        try:
            text = Path(mention).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # never a reader; the resolution refuses it on its own
        if enclosed is not None and cross_file_keys.mention_pattern(names).search(text) is None:
            continue
        if sibling:
            held = _sibling_hold(text, mention, flag_key, *_split_claims(claims, root, siblings, flag_key, accessors, wrappers))
            _SIBLING_HOLDS[(language, flag_key, os.path.realpath(mention))] = held
            if held:
                continue  # its own run, or another of the family, takes it as well
        # Spelled under `repo_dir` like every other candidate, so a summary's
        # path and the snapshot's agree however `repo_dir` was written.
        if root.is_dir():
            mention = str(root / os.path.relpath(mention, resolved_root))
        extra.append(mention)
    return found + sorted(set(extra))


#: Why a sibling reader was left out of a run, judged on its text when the
#: run's candidates were chosen: ``(language, flag key, real path) -> reason``
#: (``None`` when admitted). Another run of the family may rewrite the file
#: before this run refuses it, so :func:`_refuse_unrewritten_readers` reports
#: the reason recorded here rather than one read again from disk.
_SIBLING_HOLDS: dict[tuple[str, str, str], str | None] = {}


def _split_claims(
    claims: dict[tuple[str, ...], re.Pattern[str]],
    root: Path,
    siblings: Iterable[str],
    flag_key: str,
    accessors: tuple[str, ...],
    wrappers: bool,
) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """:func:`_sibling_claims` as two patterns, computed once per ``claims``."""
    key = ("split", *siblings, str(wrappers))
    if key not in claims:
        constants, wrapper_names = _sibling_claims(root, siblings, flag_key, accessors, wrappers)
        claims[key] = cross_file_keys.mention_pattern(constants)
        claims[(*key, "wrappers")] = cross_file_keys.mention_pattern(wrapper_names)
    return claims[key], claims[(*key, "wrappers")]


def _sibling_hold(
    text: str,
    path: str,
    flag_key: str,
    constants: re.Pattern[str],
    wrapper_names: re.Pattern[str],
) -> str | None:
    """Why another run of the family takes ``path``, a sibling reader of this
    run's key constant, so this run must leave it; ``None`` when none does.

    Judged on the file's code. A comment spelling the key or a sibling's
    constant is prose, which no run rewrites for the read: the file's own run
    only tidies the comment, and the read of a constant another file type
    declares is this run's alone. Counted, it kept such a reader out of every
    run that can fold it, and the read stayed while the rest of the flag went.
    A file that does not parse is judged on its whole text, any spelling
    counting, as before.

    Each reason is one :func:`_refuse_unrewritten_readers` reports, so it says
    what was found: the key itself (:func:`_holds_key`), a constant another
    file type declares, or a call of a wrapper another file type's run inlines
    (:func:`_calls_wrapper`).
    """
    if not path.endswith(_TS_FAMILY_SUFFIXES):
        # Another family (Ruby's views): judged on the whole text, as before.
        if _names_key(text, flag_key, path):
            return f"holds the key `{flag_key}`"
        hit = constants.search(text) or wrapper_names.search(text)
        return None if hit is None else f"names `{hit.group(0)}`, which another file type's run takes"
    code = _without_comments(text, _ts_grammar(path))
    if code is None:
        # Nothing of it can be told apart, so any spelling counts.
        hit = constants.search(text) or wrapper_names.search(text)
        if _names_key(text, flag_key, path):
            return f"could not be parsed, and spells the key `{flag_key}`"
        return None if hit is None else f"could not be parsed, and spells `{hit.group(0)}`, which another file type's run takes"
    if _holds_key(code, flag_key, path):
        return f"holds the key `{flag_key}` in code"
    if hit := constants.search(code):
        return f"names `{hit.group(0)}`, a key constant another file type declares"
    if name := _calls_wrapper(code, wrapper_names):
        return f"calls `{name}`, a wrapper another file type's run inlines"
    return None


def _ts_grammar(path: str) -> str:
    return "tsx" if path.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts"


def _holds_key(code: str, flag_key: str, path: str) -> bool:
    """Whether ``code`` holds ``flag_key`` the way a run that rewrites it
    needs: in the TypeScript family, a string literal whose whole value is the
    key, or for a key spelled like a name, that name as a whole token.

    :func:`_names_key` asks the coarser question every candidate scan asks
    (could the file change at all?) and matches any substring, so a reader
    holding ``'k-flag-v2'`` counted as holding ``k-flag``. Nothing of its own
    run rewrites such a file for the key, and leaving it out of the run that
    can fold its read kept that read while the rest of the flag went.
    """
    if not _names_key(code, flag_key, path):
        return False
    code = ts_barrels.without_specifiers(code, path)
    if re.search(r"""(['"`])%s\1""" % re.escape(flag_key), code):
        return True
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", flag_key):
        return False
    if ts_key_names.aliased(flag_key):
        code = ts_key_names.without_names(code, path)
    return re.search(r"(?<![\w$])%s(?![\w$])" % re.escape(flag_key), code) is not None


#: ``import * as X``, ``import X from``/``import X, {...} from``, and
#: ``X = require(...)``: a binding whose member can be a module's export.
_MODULE_BINDING = re.compile(
    r"\bimport\s+(?:type\s+)?(?:\*\s*as\s+([A-Za-z_$][\w$]*)|([A-Za-z_$][\w$]*)\s*(?:,|\bfrom\b))"
    r"|\b([A-Za-z_$][\w$]*)\s*=\s*require\s*\("
)
#: A statement binding names from another module: an import, a re-export, or
#: a ``require`` destructured.
_MODULE_STATEMENT = re.compile(
    r"\b(?:import|export)\b[^;]*?\bfrom\s*['\"`][^'\"`]*['\"`]"
    r"|\bimport\s*\{[^}]*\}\s*=|\{[^{}]*\}\s*=\s*require\s*\("
)
_MEMBER_OBJECT = re.compile(r"([A-Za-z_$][\w$]*)\s*\??\.\s*\Z")
_CALL_AFTER = re.compile(r"\s*(?:<[^<>()]*>\s*)?\(")


def _calls_wrapper(code: str, wrapper_names: re.Pattern[str]) -> str | None:
    """The first wrapper of ``wrapper_names`` that ``code`` calls or binds.

    What counts: a bare call (``useIsOn(``), the name bound from another
    module (an import or re-export of it), and a call of it as a member of a
    module binding (``hooks.useIsOn(`` after ``import * as hooks``). A
    member access off anything else (``props.useIsOn``) reads a property
    that only shares the wrapper's name, and so does a property or type
    member named like it: the wrapper's run rewrites none of them.
    """
    # The bindings only: a module specifier (`'./useIsOn'`) is a path.
    bound = {
        name
        for statement in _MODULE_STATEMENT.finditer(code)
        for name in wrapper_names.findall(re.sub(r"(['\"`])[^'\"`]*\1", "", statement.group(0)))
    }
    modules: set[str] | None = None
    for hit in wrapper_names.finditer(code):
        name = hit.group(0)
        if name in bound:
            return name
        if not _CALL_AFTER.match(code, hit.end()):
            continue
        before = code[max(0, hit.start() - 200):hit.start()]
        if re.search(r"\??\.\s*\Z", before) is None:
            return name
        if modules is None:
            modules = {n for m in _MODULE_BINDING.finditer(code) for n in m.groups() if n}
        owner = _MEMBER_OBJECT.search(before)
        if owner is not None and owner.group(1) in modules:
            return name
    return None


def _key_const_names(paths: Iterable[str], language: str, flag_key: str) -> set[str]:
    """The key constants and enum entries ``paths`` declare that another file can read."""
    names: set[str] = set()
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        names.update(
            c.name for c in externally_visible_key_consts(source, language, flag_key)
        )
        names.update(cross_file_keys.entry_names(path, source, language, flag_key))
    return names


def _seed_read_methods(rules_file: Path, language: str) -> tuple[str, ...]:
    """The SDK read methods the language's seed rules match: every name a
    seed rule's ``#eq?`` or ``#any-of?`` compares a capture with. A file that
    cannot be read raises: an empty answer would leave the checks blind."""
    return _seed_read_methods_in(rules_file.read_text(encoding="utf-8"), language)


# Keyed by the TEXT: a run with accessors writes its rules to a new file for
# every flag, and parsing the TOML is most of what this costs.
@lru_cache(maxsize=16)
def _seed_read_methods_in(text: str, language: str) -> tuple[str, ...]:
    names: set[str] = {kotlin_sentinel.SDK_FUNCTION_NAME} if language == "kt" else set()
    rules = tomllib.loads(text).get("rules", [])
    for rule in rules:
        if rule.get("is_seed_rule") is False:
            continue
        for match in re.finditer(r'#(?:eq|any-of)\?\s+@\w+((?:\s+"[^"]*")+)', rule.get("query", "")):
            names.update(
                value for value in re.findall(r'"([^"]*)"', match.group(1))
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*[?!]?", value)
            )
    return tuple(sorted(names))


def _key_constant_names(
    resolution: cross_file_keys.Resolution, summaries, keys: tuple[str, ...]
) -> frozenset[str]:
    """The names that hold the flag's key: the declarations the cross-file
    pass resolved, and every ``NAME = "<key>"`` (any quote, a type between)
    in a file of the run."""
    found = {d.name for d in resolution.declarations}
    for key in keys:
        assignment = re.compile(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*[^=\n]{1,60})?=\s*[\"']" + re.escape(key) + r"[\"']"
        )
        for summary in summaries:
            found.update(assignment.findall(summary.original_content or ""))
    return frozenset(found)


class _RunTokens:
    """The tokens of every file of a run before it was rewritten
    (:func:`fused_words.tokens`), read on first use: most runs write no new
    name and never pay for it."""

    def __init__(self, summaries, language: str) -> None:
        self._summaries = summaries
        self._language = language
        self._tokens: frozenset[str] | None = None

    def __iter__(self):
        if self._tokens is None:
            found: set[str] = set()
            for summary in self._summaries:
                found |= fused_words.tokens(
                    summary.original_content or "", _grammar_of(summary.path, self._language)
                )
            self._tokens = frozenset(found)
        return iter(self._tokens)


def _grammar_of(path: str, language: str) -> str:
    """The language whose grammar parses ``path`` in a run for ``language``.

    ``language`` itself, except for a cross-file reader of a sibling file type
    in its key-constant family: a ``.tsx`` reader handed to the ``ts`` run is
    parsed, rewritten and checked as TSX -- and for a caller of a keyless
    wrapper in a sibling file type its profile names: an ``.erb`` template
    calling a Ruby helper is parsed, rewritten and checked as ERB. Every pass
    that parses a file asks this rather than trusting the run's language.
    """
    if _language_spec(language).owns(path):
        return language
    wrappers = wrapper_inline.profile(language)
    callers = frozenset(wrappers.siblings) if wrappers is not None else frozenset()
    for sibling in sorted(cross_file_keys.family(language) | callers):
        if _LANGUAGES[sibling].owns(path):
            return sibling
    return language


def _language_spec(language: str) -> _Language:
    try:
        return _LANGUAGES[language]
    except KeyError:
        raise ValueError(
            f"unsupported language {language!r}; expected one of {sorted(_LANGUAGES)}"
        ) from None


def _is_go_vendor_tree(directory: Path) -> bool:
    """Whether ``directory`` is a ``go mod vendor`` output tree.

    `vendor/` is to Go what `node_modules/` is to JS — third-party source the
    toolchain writes and rewrites — so cleaning a flag out of it is wrong twice
    over: the edit lands in the customer's pull request (unlike `node_modules`,
    a vendor tree is *committed*), and the next `go mod vendor` reverts it while
    `go build -mod=vendor` complains in between. A real run against a real
    repository committed exactly that.

    Detected by the `modules.txt` manifest the Go toolchain always writes there,
    NOT by the name alone. `vendor` is a perfectly ordinary directory name for
    hand-written code in other ecosystems, and this walk is shared by every
    language — pruning it unconditionally would silently stop cleaning a
    customer's own source.
    """
    return (directory / "modules.txt").is_file()


def source_files(
    root: Path,
    extensions: Iterable[str],
    skip_dirs: Iterable[str] = (),
    exclude: tuple[str, ...] = (),
) -> list[Path]:
    """Files under ``root`` with one of ``extensions``, skipped dirs pruned.

    ``os.walk`` rather than ``rglob("*")`` so a skipped directory is never
    DESCENDED INTO. The predicate form enumerated every path in
    ``node_modules`` — tens of thousands of entries in a normal checkout, plus
    a ``stat`` each — and then discarded them, so the skip list bought nothing
    on the axis it existed for. Here ``dirnames`` is edited in place, which is
    the documented way to tell ``os.walk`` not to recurse.

    Sorted, because the walk order varies between runs and machines and that
    ordering reaches the customer twice: as the order of the hunks in the
    reported diff, and as the order of the files named in the PR body.

    Shared by the transform's candidate scan and the orchestrator's
    unprocessed-reference scan. Those two ask *different* questions about the
    files (see ``orchestrate._mentions_flag_key``) but enumerate them
    identically, and duplicating the enumeration is how the two skip lists
    drifted apart in the first place.
    """
    suffixes = frozenset(extensions)
    # A suffix of two dots (`.blade.php`) is matched on the whole name, since
    # `Path.suffix` only ever holds the last one. `exclude` drops names another
    # language claims ahead of these suffixes (`_Language.excludes`).
    compound = tuple(s for s in suffixes if s.count(".") > 1)

    def wanted(name: str) -> bool:
        if exclude and name.endswith(exclude):
            return False
        return Path(name).suffix in suffixes or bool(compound) and name.endswith(compound)

    if root.is_file():
        return [root] if wanted(root.name) else []
    skip = frozenset(skip_dirs)
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        directory = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in skip and not _is_go_vendor_tree(directory / d)
        ]
        found.extend(directory / name for name in filenames if wanted(name))
    return sorted(found)


def _candidate_files(
    root: Path, extensions: tuple[str, ...], flag_key: str, exclude: tuple[str, ...] = ()
) -> list[str]:
    """Source files that could possibly be rewritten for ``flag_key``.

    Every seed rule requires the flag key to appear as a string literal in the
    file it edits, so a file whose text doesn't contain the key can never
    change. Narrowing the codebase up front is not just an optimisation: the
    const-inlining rules are seeded on ``(identifier)``, i.e. Piranha evaluates
    their filters against every identifier in every file it is handed, which is
    quadratic-ish and takes tens of seconds over a large tree.
    """
    candidates = []
    for path in source_files(root, extensions, _SKIP_DIRS, exclude):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _names_key(text, flag_key, str(path)):
            candidates.append(str(path))
    return candidates


_TS_FAMILY_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
#: The runs of the TypeScript family (:func:`cross_file_keys.family`).
_TS_FAMILY_RUNS = frozenset({"ts", "tsx", "js"})


def _names_key(text: str, flag_key: str, path: str) -> bool:
    """Whether ``text`` of ``path`` spells ``flag_key`` anywhere a run would
    treat as a mention of it.

    In the TypeScript family a key inside a module specifier is a path, not a
    mention: counting it made a ``.tsx`` file importing ``./old-checkout`` a
    holder of the key for the ``tsx`` run (which has no declaration for it) and
    kept the ``ts`` run from admitting it as a sibling reader. A
    ``key-aliases`` spelling found only as a NAME (``Keys.IS_X`` off an
    imported ``Keys``, where the code key is ``IS_X``, held as
    ``IS_X = 'IS_X'``) is not a mention either, for the same reason: such a
    file reads the key through the declaration (see
    :mod:`flag_cleanup.ts_key_names`).
    """
    if flag_key not in text:
        return False
    if not path.endswith(_TS_FAMILY_SUFFIXES):
        return True
    text = ts_barrels.without_specifiers(text, path)
    if flag_key not in text:
        return False
    return not ts_key_names.aliased(flag_key) or flag_key in ts_key_names.without_names(text, path)


def _load_argument_flags(base: str) -> dict[str, object]:
    """Read ``<base>_arguments.toml`` into PiranhaArguments keyword flags.

    Returns an empty dict when the file is absent. The ``[piranha_arguments]``
    table holds keyword flags (e.g. ``delete_consecutive_new_lines``) passed
    straight through to the ``PiranhaArguments`` constructor.
    """
    args_path = RULES_DIR / f"{base}_arguments.toml"
    if not args_path.exists():
        return {}
    with args_path.open("rb") as fh:
        data = tomllib.load(fh)
    return dict(data.get("piranha_arguments", {}))


def render_known_flag_keys(
    keys: Iterable[str], target: str, language: str, *, code_keys: frozenset[str] = frozenset()
) -> str:
    """Render the project's OTHER flag keys for the ``@known_flag_keys`` hole.

    The value is spliced textually into a tree-sitter query as the argument
    list of ``(#any-of? @sibling …)``, so three rules apply, in this order:

    * the target is excluded — it must never count as its own sibling;
    * every remaining key must pass :func:`ensure_supported_key`, the same
      grammar the target itself is held to; one that does not is dropped
      with a warning rather than spliced (it is a query-injection surface,
      and no rule could match it as a literal anyway);
    * keys are emitted as space-separated double-quoted literals, sorted so
      the rendering is stable across runs.

    Dart is the one language rendered differently: its ``string_literal`` has
    no content child, so ``dart_entries.toml`` compares the whole literal,
    quotes included, and a registry may spell its keys with either quote.
    Both spellings are emitted; the double-quoted one is escaped for the
    query string.

    An empty result is the empty string on purpose. ``(#any-of? @s )`` was
    measured to match nothing without error, which is exactly the behaviour
    wanted when the flag list could not be fetched: the registry prong
    switches itself off and the stub prong is unaffected.
    """
    rendered: list[str] = []
    for key in sorted(set(keys) - {target}):
        try:
            # An aliased sibling is spelled as its code spells it, and held to
            # that alphabet, as the target is (see `transform_flag`).
            (ensure_supported_code_key if key in code_keys else ensure_supported_key)(key)
        except UnsupportedFlagKeyError:
            logger.warning(
                "dropping flag key %r from the sibling list: it cannot be "
                "spliced into a rewrite rule safely, so no registry entry "
                "will be recognised by it this run",
                key,
            )
            continue
        key = rule_operand(key)
        if language == "dart":
            rendered.append(f"\"'{key}'\"")
            rendered.append(f'"\\"{key}\\""')
        else:
            rendered.append(f'"{key}"')
    return " ".join(rendered)


#: Every rule in a ``rules/<base>_entries.toml`` is named with this prefix, and
#: ``test_every_entry_rule_carries_the_reporting_prefix`` fails the build if one
#: is not: the pull-request body's "flag-keyed entries were removed" paragraph
#: is built by matching it against ``Edit.matched_rule``.
_ENTRY_RULE_PREFIX = "delete_flag_keyed_"


def _flag_keyed_entries(
    summaries, repo_dir: str
) -> tuple[tuple[tuple[str, str], ...], set[str]]:
    """``((relative_path, entry_text), …)`` and the absolute paths they came from.

    Read off the ENGINE's summaries — only those carry ``rewrites`` with the
    matched rule's name — and therefore before any text pass replaces a
    changed summary with a plain :class:`Rewrite`, which has none. The
    engine's match range for a deleted entry already includes the entry's
    trailing separator (measured: ``'k': 2,``), so it is stripped here; the
    body is for a reviewer, not a diff.

    The entry is what the edit REMOVED: the matched text less whatever the
    rule wrote back at its end. Almost every entry rule writes back nothing.
    The exception is a first pair in a list whose entries are two sibling
    nodes (Java's ``Map.of("k", true, "a", 1)``, Swift's ``["k": true, "a":
    1]``): it rewrites the span from the doomed key to the NEXT key as that
    next key, which is the one way to take the whitespace after the separator
    with it, and its matched text therefore ends with a key that survives.
    """
    entries: list[tuple[str, str]] = []
    paths: set[str] = set()
    for summary in summaries:
        for edit in getattr(summary, "rewrites", ()):
            if not edit.matched_rule.startswith(_ENTRY_RULE_PREFIX):
                continue
            matched = edit.p_match.matched_string
            kept = edit.replacement_string
            if kept and matched.startswith(kept):
                matched = matched[len(kept) :]
            elif kept and matched.endswith(kept):
                matched = matched[: -len(kept)]
            text = matched.strip().strip(",;").strip()
            entries.append((os.path.relpath(summary.path, repo_dir), text))
            paths.add(summary.path)
    return tuple(entries), paths


#: The engine's built-in rules that delete a loop its own fold made dead
#: (``while (false)``, Go's ``for false``, Ruby's ``until true``, the TS
#: family's ``for (…; false; …)``) across every language's cascade, or unwrap
#: one whose body runs once (the TS family's ``do … while (false)``). A Ruby
#: loop that was a body's last statement becomes ``nil`` instead, keeping the
#: body's value, and is listed all the same. Each
#: firing is listed with the stranded statements, as the deletion was when this
#: side made it: behaviour-neutral, but the loop was the customer's code.
_ENGINE_DEAD_LOOP_RULES = frozenset(
    {
        "delete_while_false",
        "delete_while_false_before_statement",
        "delete_while_false_at_end_to_nil",
        "delete_for_false",
        "delete_first_while_false",
        "delete_while_false_after_statement",
        "replace_sole_while_false_with_pass",
        "delete_for_false_without_initializer",
        "delete_for_false_with_inert_lexical_initializer",
        "replace_for_false_with_var_initializer",
        "replace_for_false_with_expression_initializer",
        "unwrap_do_false_splice",
        "unwrap_do_false_keep_block",
        "delete_range_loop_exiting_first",
    }
)


#: The engine's built-in rules that delete a statement its own fold left
#: unreachable: Java's and Dart's code after a folded ``return``, and the TS
#: family's after a ``return``/``throw``/``break``/``continue`` (a ``var x = v``
#: there keeps ``var x;``, and is listed as it was). Listed only in a file whose
#: language rejects unreachable code (:func:`~flag_cleanup.syntax.unreachable_is_fatal`),
#: the languages the pull request's sentence names, exactly as
#: :func:`~flag_cleanup.syntax.remove_unreachable_statements` was scoped when
#: this side made every such deletion itself. Elsewhere the engine deletes the
#: same tail (C#, Kotlin, PHP, …) and the code would have compiled either way.
_ENGINE_UNREACHABLE_RULES = frozenset(
    {
        "delete_all_statements_after_return",
        "delete_all_statements_after_returning_block",
        "delete_unreachable_statement",
        "strip_unreachable_typed_var_initializer",
        "strip_unreachable_var_initializer",
    }
)


#: The rules of ours that delete an assertion the fold made trivially true
#: (``Assert.True(true)``, ``expect(true).toBe(true)``, ``assert True``), or
#: write ``pass`` for one that was the only statement of a Python block. Each
#: is reached only by an edge from the fold's own literal, and the pull request
#: lists what it deleted under a heading of its own (:func:`_engine_assertions`).
_TRIVIAL_ASSERTION_RULES = frozenset(
    {
        "delete_trivially_true_assertion",
        "delete_trivially_false_assertion",
        "delete_trivially_equal_assertion",
        "delete_trivially_true_assert_call",
        "delete_trivially_true_assert_method",
        "delete_trivially_equal_assert_method",
        "delete_trivially_equal_expect",
        "delete_trivially_truthy_expect",
        "delete_trivially_falsy_expect",
        "delete_trivially_true_expect",
        "delete_trivially_false_expect",
        "delete_trivially_not_false_expect",
        "delete_trivially_not_true_expect",
        "delete_trivially_unequal_true_expect",
        "delete_trivially_unequal_false_expect",
        "delete_trivially_true_assert_statement",
        "replace_sole_trivially_true_assert_statement_with_pass",
        "replace_sole_trivially_true_assertion_with_pass",
        "replace_sole_trivially_false_assertion_with_pass",
        "replace_sole_trivially_equal_assertion_with_pass",
        "delete_sole_trivially_true_assertion",
        "delete_sole_trivially_false_assertion",
        "delete_sole_trivially_equal_assertion",
        "delete_sole_trivially_equal_expect",
        "delete_sole_trivially_truthy_expect",
        "delete_sole_trivially_falsy_expect",
    }
)

#: The ``bindings`` kind of a Laravel guard helper (``abort_unless``, ``abort_if``,
#: ``throw_unless``, ``throw_if``) the fold made constant: deleted when it passes,
#: rewritten to the call it was when it always stops. Not a test double, so it
#: is split off the ``test_doubles`` it is read with.
CONSTANT_GUARD = "constant guard"

#: The rules that decide a Laravel guard helper (``php_assertions.toml``).
_GUARD_RULE_PREFIXES = ("delete_passing_", "rewrite_stopping_")

#: The ``test_doubles`` kind of a deleted assertion.
TRIVIAL_ASSERTION = "assertion"

#: The rules of ours that delete an assertion whose whole subject was the flag
#: read (``expect(<read>, AppConfig.enableX)``): a test of the flag's own value,
#: which the fold leaves neither trivially true nor provably failing. Reached
#: only by an edge from the fold's own literal, like the rules above, and
#: listed in the pull request under their own heading, with the ``test(…)``
#: such a deletion left empty, which goes too.
_FLAG_VALUE_ASSERTION_RULES = frozenset(
    {"delete_flag_value_assertion", "delete_test_emptied_by_flag_value_assertion"}
)

FLAG_VALUE_ASSERTION = failing_assertions.FLAG_VALUE_ASSERTION


def _failing_assertions(summaries, language: str, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
    """``(relative_path, "failing assertion", text)`` for each assertion this
    run's output holds more of than the customer's file did, among those that
    can only fail (:func:`flag_cleanup.failing_assertions.failing`)."""
    rows = []
    for summary in summaries:
        found = failing_assertions.failing(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        rows.extend(
            (os.path.relpath(summary.path, repo_dir), FAILING_ASSERTION, text) for text in found
        )
    if rows:
        logger.warning(
            "%d assertion(s) can only fail now that the flag read is a literal; "
            "each tested the removed branch: %s",
            len(rows),
            "; ".join(f"{path}: {text}" for path, _, text in rows),
        )
    return tuple(rows)


#: The ``bindings`` kind of an assertion the fold made one that can only fail.
FAILING_ASSERTION = "failing assertion"


def _discarded_calls(
    summaries, language: str, repo_dir: str, doubles=None
) -> tuple[tuple[str, str, str], ...]:
    """``(relative_path, "discarded call", text)`` for each `_ = <call>` this
    run's Go output holds more of than the customer's file did
    (:func:`flag_cleanup.discarded_calls.introduced`). One that
    :mod:`flag_cleanup.go_read_effects` wrote ahead of a folded read is a
    ``hoisted call`` instead: it was an argument or receiver of the read, not
    a variable the read was the last user of."""
    rows = []
    for summary in summaries:
        if _grammar_of(summary.path, language) != "go":
            continue
        found = discarded_calls.introduced(summary.original_content, summary.content)
        hoisted: Counter[str] = Counter()
        for p in doubles or ():
            if isinstance(p, go_read_effects.Prepass):
                hoisted.update(p.kept_lines.get(os.path.abspath(summary.path), ()))
        for text in found:
            kind = discarded_calls.DISCARDED_CALL
            if hoisted[text] > 0:
                hoisted[text] -= 1
                kind = discarded_calls.HOISTED_CALL
            rows.append((os.path.relpath(summary.path, repo_dir), kind, text))
    if rows:
        logger.warning(
            "%d call(s) kept running only to be discarded, because each could "
            "have a side effect; delete any that only fed the removed read: %s",
            len(rows),
            "; ".join(f"{path}: {text}" for path, _, text in rows),
        )
    return tuple(rows)


def _unset_default_rows(
    summaries, repo_dir: str, flag_key: str, code_keys, resolution, read_methods: tuple[str, ...]
) -> tuple[tuple[str, str, str], ...]:
    """``(package, UNSET_DEFAULT, package)`` for each test package that may read a
    registered in-memory store's unset answer for the flag
    (:mod:`flag_cleanup.go_store_defaults`)."""
    stores = go_setters.stores()
    if not stores:
        return ()
    # An accessor may carry its key's position (`IsEnabled[1]`).
    names = sorted({m.split("[", 1)[0] for m in read_methods if m.split("[", 1)[0]})
    calls = re.compile(r"\.\s*(?:" + "|".join(map(re.escape, names)) + r")\s*\(") if names else None
    readers = [
        s.path
        for s in summaries
        if s.path.endswith(".go") and not s.path.endswith("_test.go") and s.original_content != s.content
        and calls is not None and calls.search(s.original_content)
    ]
    if not readers:
        return ()
    keys = (flag_key, *sorted(code_keys))
    spellings = (*keys, *sorted(_key_constant_names(resolution, summaries, keys)))
    packages = go_store_defaults.exposed(
        repo_dir, stores, go_setters.store_methods(), readers, spellings,
        {s.path: s.original_content for s in summaries if s.original_content != s.content},
    )
    return tuple((p, go_store_defaults.UNSET_DEFAULT, p) for p in packages)


def _engine_assertions(summaries, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
    """``(relative_path, kind, text)`` for each assertion our rules deleted,
    read off the engine's summaries by rule name under the same constraint as
    :func:`_engine_stranded`: one the fold made trivially true
    (:data:`TRIVIAL_ASSERTION`), one of the flag's own value
    (:data:`FLAG_VALUE_ASSERTION`), or a guard the fold decided
    (:data:`CONSTANT_GUARD`)."""
    return tuple(
        (
            os.path.relpath(summary.path, repo_dir),
            (
                CONSTANT_GUARD
                if edit.matched_rule.startswith(_GUARD_RULE_PREFIXES)
                else TRIVIAL_ASSERTION
                if edit.matched_rule in _TRIVIAL_ASSERTION_RULES
                else FLAG_VALUE_ASSERTION
            ),
            (
                ("rewritten: " if edit.matched_rule.startswith("rewrite_stopping_") else "deleted: ")
                if edit.matched_rule.startswith(_GUARD_RULE_PREFIXES)
                else ""
            )
            + " ".join(edit.p_match.matched_string.split()),
        )
        for summary in summaries
        for edit in getattr(summary, "rewrites", ())
        if edit.matched_rule in _TRIVIAL_ASSERTION_RULES
        or edit.matched_rule in _FLAG_VALUE_ASSERTION_RULES
        or edit.matched_rule.startswith(_GUARD_RULE_PREFIXES)
    )


#: The engine's Go rules that delete a local bound to the folded read and
#: write its value for the local's name (``replace_identifier_with_value``,
#: ``replace_identifier_with_nil``): the capture names whose identifiers go.
#: The ``split_*`` pair drops the folded name from a two-name declaration
#: (``on, n := true, load()`` becomes ``n := load()``) and inlines it the same way.
_GO_INLINE_RULES = {
    "delete_variable_declaration": ("variable_name",),
    "delete_variable_declaration_with_nil": ("variable_name", "err"),
    "split_short_var_declaration_literal_first": ("variable_name",),
    "split_short_var_declaration_literal_last": ("variable_name",),
    "delete_if_initializer_declaration": ("variable_name",),
}


def _engine_dead_initializers(summaries, language: str) -> dict[str, int]:
    """``{path: count}`` of the Go ``if`` initializers the engine removed with
    code that could not run, which Gate 1's initializer count excuses. Read
    off the engine's summaries under the same constraint as
    :func:`_engine_stranded`. See :mod:`flag_cleanup.go_initializers`.
    """
    counts: dict[str, int] = {}
    for summary in summaries:
        if _grammar_of(summary.path, language) != "go":
            continue
        count = go_initializers.dead_code_initializers(
            (edit.matched_rule, edit.p_match.matched_string, edit.replacement_string)
            for edit in getattr(summary, "rewrites", ())
        )
        if count:
            counts[summary.path] = count
    return counts


def _engine_inlined(summaries) -> dict[str, frozenset[str]]:
    """``{path: names}`` for each Go local the engine inlined, by rule name.

    Read off the engine's summaries under the same constraint as
    :func:`_engine_stranded`. See :mod:`flag_cleanup.go_inline`.
    """
    inlined: dict[str, frozenset[str]] = {}
    for summary in summaries:
        names = {
            edit.p_match.matches[capture]
            for edit in getattr(summary, "rewrites", ())
            for capture in _GO_INLINE_RULES.get(edit.matched_rule, ())
            if capture in edit.p_match.matches
        }
        if names:
            inlined[summary.path] = frozenset(names)
    return inlined


def _engine_folded_calls(summaries) -> dict[str, frozenset[str]]:
    """``{path: texts}`` for each call the engine replaced with a boolean literal.

    By the edit's shape, like :func:`_engine_bound_reads`: what was written for
    it is ``true`` or ``false`` and what it replaced is a call, not a bare name.
    Whatever such a call spelled in its arguments is gone with it. See
    :mod:`flag_cleanup.go_inline`.
    """
    found: dict[str, frozenset[str]] = {}
    for summary in summaries:
        texts = {
            edit.p_match.matched_string.strip()
            for edit in getattr(summary, "rewrites", ())
            if (edit.replacement_string or "").strip().lower() in ("true", "false")
            and edit.p_match.matched_string.strip().endswith(")")
        }
        if texts:
            found[summary.path] = frozenset(texts)
    return found


#: An identifier, as the engine's match of a local's use spells it (``$on``
#: in PHP).
_BOUND_NAME = re.compile(r"\$?[A-Za-z_]\w*")


def _engine_bound_reads(summaries) -> dict[str, frozenset[str]]:
    """``{path: names}`` for each local whose uses the engine replaced with a
    boolean literal: a binding of the folded read, inlined.

    By the edit's shape rather than its rule name, which differs per
    language (``inline_flag_const_usage``, ``replace_variable_use_with_literal``,
    ``replace_identifier_with_value``): the matched text is one identifier and
    what was written for it is ``true`` or ``false``. Read off the engine's
    summaries under the same constraint as :func:`_engine_stranded`. See
    :func:`flag_cleanup.stale_comments.leading_comments`, which deletes the
    comment such a binding leaves behind.
    """
    found: dict[str, frozenset[str]] = {}
    for summary in summaries:
        names = {
            edit.p_match.matched_string.strip()
            for edit in getattr(summary, "rewrites", ())
            if _BOUND_NAME.fullmatch(edit.p_match.matched_string.strip())
            and (edit.replacement_string or "").strip().lower() in ("true", "false")
        }
        if names:
            found[summary.path] = frozenset(names)
    return found


def _engine_stranded(summaries, language: str, repo_dir: str) -> tuple[tuple[str, str], ...]:
    """``((relative_path, text), …)`` for each dead loop or unreachable statement the engine deleted.

    Read off the engine's summaries by rule name, so under the same constraint
    as :func:`_flag_keyed_entries`: before any text pass replaces a changed
    summary with a plain :class:`Rewrite`. The engine's match range is the
    deleted node plus the whitespace in front of it, which is stripped.
    """
    return tuple(
        (os.path.relpath(summary.path, repo_dir), edit.p_match.matched_string.strip())
        for summary in summaries
        for edit in getattr(summary, "rewrites", ())
        if edit.matched_rule in _ENGINE_DEAD_LOOP_RULES
        or (
            edit.matched_rule in _ENGINE_UNREACHABLE_RULES
            and unreachable_is_fatal(_grammar_of(summary.path, language))
        )
    )


#: The engine's built-in rules that delete an import its own fold stranded,
#: each mapped to the capture the pull request names it by. Never the match: a
#: spec's match also holds the comments and blank lines it took (``spec``), and
#: the ``*_solo`` pair's starts at the declaration before it (``decl``). The
#: PHP rule deletes a one-clause ``use`` declaration and is named by the whole
#: of it (``decl``), since a deleted line's match also holds the comment after it.
#: The Java and Kotlin rules delete one import declaration and are named by the
#: whole of it (``decl``) for the same reason. The two TypeScript/JavaScript
#: rules remove one named specifier of an ``import { … }`` group and are named
#: by it (``spec``): each rewrites a span that also covers a neighbouring
#: specifier and writes that neighbour back, so the match holds two.
_ENGINE_STRANDED_IMPORT_RULES = {
    "delete_stranded_import_aliased": "spec",
    "delete_stranded_import_unaliased": "spec",
    "delete_stranded_import_aliased_solo": "decl",
    "delete_stranded_import_unaliased_solo": "decl",
    "delete_stranded_php_import": "decl",
    "delete_stranded_java_import": "decl",
    "delete_stranded_kotlin_import": "decl",
    "delete_stranded_ts_import_specifier": "spec",
    "delete_stranded_ts_import_specifier_last": "spec",
}


#: The engine's built-in rules that delete a local its own fold stranded,
#: discard it to ``_ = v``, or drop its name from a ``range``, receive or
#: type-switch header. The ``*_pair`` rules do the same for a two-name
#: declaration and report the whole of it (``x, y := 3, load()``). Each is
#: mapped to the capture the pull request names it by. Never the match: a
#: deleted declaration's match also takes the comment after it on its line,
#: and a name dropped from a ``var`` list spans the name kept beside it. The
#: two Ruby rules delete an ``x = v`` assignment, or keep ``v`` alone when it
#: is a call, and are named by the assignment (``a``), since a deleted line's
#: match also holds the comment after it. The two Dart rules delete an inert
#: local, or keep a call's value as a bare statement (``final x = call();``
#: becomes ``call();``), and are named by the whole declaration (``decl``).
#: The one Python rule deletes an ``x = <literal>`` statement, and the one PHP
#: rule a ``$x = <literal>;`` statement; each is named by the statement
#: (``decl``), since a deleted line's match also holds the comment after it.
#: The one Swift, Java, Kotlin and C# rules and the two TypeScript/JavaScript
#: rules (``const``/``let`` and ``var``) each delete a literal local's whole
#: declaration and are named by it (``decl``), for the same reason. The two
#: TypeScript/JavaScript pattern rules drop one shorthand name from a
#: destructuring pattern that keeps another (``const { a, b } = load()``
#: becomes ``const { b } = load()``), and are named by that name (``n``),
#: since the declaration itself stays.
_ENGINE_STRANDED_LOCAL_RULES = {
    "delete_stranded_short_var": "decl",
    "blank_stranded_short_var": "decl",
    "delete_stranded_var_declaration": "decl",
    "blank_stranded_var_declaration": "decl",
    "blank_stranded_typed_var_declaration": "decl",
    "delete_stranded_short_var_pair": "decl",
    "blank_stranded_short_var_pair": "decl",
    "blank_stranded_short_var_pair_first": "decl",
    "blank_stranded_short_var_pair_last": "decl",
    "delete_stranded_short_var_triple": "decl",
    "blank_stranded_short_var_triple": "decl",
    "blank_stranded_short_var_name_before_witness": "n",
    "blank_stranded_short_var_name_after_witness": "n",
    "delete_stranded_var_pair": "decl",
    "blank_stranded_var_pair": "decl",
    "blank_stranded_var_pair_first": "decl",
    "blank_stranded_var_pair_last": "decl",
    "blank_stranded_typed_var_pair": "decl",
    "blank_stranded_typed_var_pair_first": "decl",
    "blank_stranded_typed_var_pair_last": "decl",
    "delete_stranded_var_block": "decl",
    "delete_stranded_var_spec_in_block": "spec",
    "delete_stranded_var_name_first": "n",
    "delete_stranded_var_name_later": "n",
    "stranded_range_last": "left",
    "stranded_range_blank_first": "whole",
    "stranded_range_first": "n",
    "stranded_range_only": "whole",
    "stranded_receive_last": "left",
    "stranded_receive_blank_first": "whole",
    "stranded_receive_first": "n",
    "stranded_receive_only": "whole",
    "stranded_type_switch_alias": "alias",
    "stranded_if_init": "init",
    "stranded_switch_init": "init",
    "delete_stranded_assignment_func_literal_body": "stmt",
    "delete_stranded_assignment_before_sibling": "stmt",
    "delete_stranded_assignment_after_sibling": "stmt",
    "delete_stranded_assignment": "stmt",
    "blank_stranded_assignment": "stmt",
    "blank_stranded_assignment_target": "stmt",
    "blank_stranded_header_name_before_witness": "n",
    "blank_stranded_header_name_after_witness": "n",
    "delete_stranded_ruby_local": "a",
    "discard_stranded_ruby_local": "a",
    "delete_stranded_dart_local": "decl",
    "discard_stranded_dart_local": "decl",
    "delete_stranded_python_local": "decl",
    "delete_stranded_php_local": "decl",
    "delete_stranded_swift_local": "decl",
    "delete_stranded_java_local": "decl",
    "delete_stranded_kotlin_local": "decl",
    "delete_stranded_csharp_local": "decl",
    "delete_stranded_ts_local": "decl",
    "delete_stranded_ts_declarator": "declarator",
    "delete_stranded_ts_declarator_last": "declarator",
    "delete_stranded_ts_var": "decl",
    "delete_stranded_ts_pattern_name": "n",
    "delete_stranded_ts_pattern_name_last": "n",
    "delete_stranded_ts_array_pattern_last": "n",
    "delete_stranded_ts_hook_tuple_last": "n",
}


#: The engine rules that delete a Dart library-private method or top-level
#: function its own fold left with no caller, named by the whole declaration
#: (``m``), as this side names a C# or Java private method it deletes.
_ENGINE_STRANDED_METHOD_RULES = {
    "delete_stranded_dart_member_documented": "m",
    "delete_stranded_dart_member_with_doc_line": "m",
    "delete_stranded_dart_member": "m",
    "delete_stranded_dart_function_documented": "m",
    "delete_stranded_dart_function_with_doc_line": "m",
    "delete_stranded_dart_function": "m",
}


#: The engine rules that delete a TypeScript/JavaScript function its own fold
#: left with no use: a ``function``/``function*`` declaration or a
#: function-valued ``const``/``let``/``var`` declared directly in an ES module's
#: program and not exported, in a file carrying the ``module_scope_reflection``
#: fact (:func:`_module_scope_facts`). Named by the whole declaration
#: (``decl``), never the match: the ``_documented`` rule's match also holds the
#: ``/** */`` comment it deletes above it.
_ENGINE_STRANDED_FUNCTION_RULES = {
    "delete_stranded_ts_function_documented": "decl",
    "delete_stranded_ts_function": "decl",
}


#: The engine rules that delete a C# local function whose last call its own
#: fold removed (CS8321): one in a block or switch section (group
#: ``stranded_local_function_csharp``), and one of a file's top-level
#: statements. Named by the whole declaration (``decl``), as this side names
#: a local function it deletes.
_ENGINE_STRANDED_LOCAL_FUNCTION_RULES = {
    "delete_stranded_csharp_local_function": "decl",
    "delete_stranded_csharp_top_local_function": "decl",
}


def _engine_bindings(summaries, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
    """``((relative_path, kind, text), …)`` for each import, local, private
    method or local function the engine removed because its own fold
    stranded it.

    The same record :func:`_remove_stranded_bindings` makes for one this side
    removes, so the pull request names it either way. Read off the engine's
    summaries by rule name, under the same constraint as
    :func:`_engine_stranded`.
    """
    found = []
    for summary in summaries:
        relative = os.path.relpath(summary.path, repo_dir)
        for edit in getattr(summary, "rewrites", ()):
            for kind, rules in (
                ("import", _ENGINE_STRANDED_IMPORT_RULES),
                ("variable", _ENGINE_STRANDED_LOCAL_RULES),
                ("private method", _ENGINE_STRANDED_METHOD_RULES),
                ("private function", _ENGINE_STRANDED_FUNCTION_RULES),
                ("local function", _ENGINE_STRANDED_LOCAL_FUNCTION_RULES),
            ):
                capture = rules.get(edit.matched_rule)
                if capture is not None:
                    match = edit.p_match
                    text = match.matches.get(capture) or match.matched_string
                    found.append((relative, kind, text.strip()))
    return tuple(found)


@dataclass(frozen=True, slots=True)
class TransformOutcome:
    """What one ``(repo_dir, language, flag)`` transform produced.

    ``unprocessable`` names files the ENGINE could not process — its bundled
    grammar is older than the source, so it aborted rather than rewriting them.
    They are carried out rather than swallowed because they still hold a live
    read of the flag: the pull request must say so, exactly as it does for a
    file whose extension no configured language covers. See
    :func:`_quarantine_and_retry`.

    Empty ``unprocessable`` is the overwhelmingly common case, and it is what a
    caller that only wants the diff can ignore — :func:`run_piranha` does.
    """

    diff: str
    unprocessable: tuple[str, ...] = ()
    #: ``(path, statement)`` for every statement the fold made unreachable and
    #: this transform therefore deleted. Scoped to the languages where leaving
    #: it standing breaks the build — Java, Dart and the TypeScript family as of
    #: #2807 — but ask :func:`~flag_cleanup.syntax._unreachable_dialect` rather
    #: than trusting a list written out here. See
    #: :func:`~flag_cleanup.syntax.remove_unreachable_statements`. Carried out so
    #: the pull request can name each one: the deletion is behaviour-neutral by
    #: construction, but it removes code the customer wrote, and a reviewer who
    #: cannot see that in the body has to find it in the diff.
    stranded: tuple[tuple[str, str], ...] = ()
    #: ``(path, kind, text)`` for every import or local variable the fold
    #: stranded and this transform therefore deleted or rewrote. Reported
    #: separately from ``stranded`` because that field's PR-body sentence is
    #: specifically about unreachable STATEMENTS — reusing it would put a false
    #: sentence in front of the customer. See
    #: :func:`~flag_cleanup.unused.remove_stranded_bindings`. An import cut down
    #: to a bare one rather than deleted has kind ``"bare import"`` and the
    #: line it became as its text, because that line is still in the diff and
    #: the body asks the reviewer to judge it. So does a CommonJS
    #: ``const { client } = require("./m")`` discarded to ``require("./m");``.
    #: A Python import is never cut down: it is kept whole and marked
    #: ``# noqa: F401``, with kind ``"marked import"`` and that line as text.
    #: A Python local of names and attribute reads is kept and marked
    #: ``# noqa: F841``, with kind ``"marked local"`` and that line as text.
    #: A TS/JS import that was the file's last ``import`` or ``export`` is
    #: replaced by ``export {};`` so the file stays a module, with kind
    #: ``"module marker"`` and that line as text.
    #: A C# primary-constructor parameter the fold left unread is NOT deleted
    #: (that would change the constructor's signature) but is listed here with
    #: kind ``"unread parameter"`` and ``Type(<parameter>)`` as text, because
    #: CS9113 fails a ``TreatWarningsAsErrors`` build. See
    #: :mod:`~flag_cleanup.primary_constructor`. The TypeScript family's
    #: counterpart is kind ``"unread member"`` with ``Class.member`` as text: a
    #: ``private`` or ``#`` member the fold left unread, TS6133/TS6138 under
    #: ``noUnusedLocals``. See :mod:`~flag_cleanup.ts_unread_members`, which
    #: also finds a plain constructor parameter left unused, kind ``"unread
    #: constructor parameter"`` with ``Class(parameter)`` as text. A Dart
    #: private field the fold left unread (``unused_field``) is kind
    #: ``"unread member"`` too; see :mod:`~flag_cleanup.dart_field_removal`. The
    #: family adds two more kinds that name something KEPT, both reported and
    #: never edited:
    #: ``"unread binding"`` (the parameter or local an override deleted by
    #: :mod:`~flag_cleanup.ts_bound_overrides` was the last reader of) and
    #: ``"emptied override"`` (the line of an object literal the entry
    #: deletions left as ``{}``). Kind ``"dropped default argument"`` is a
    #: literal this run wrote, an emptied override or a folded value, left
    #: out instead, with the call or element it was left out of as text,
    #: because the callee's declaration defaults to the same value. Kind
    #: ``"renamed test"`` is a test title that named the flag's KEPT branch,
    #: with the flag's condition dropped; its text is the old title and the
    #: new one, separated by a newline. See
    #: :func:`~flag_cleanup.ts_tests.rename_kept_titles`.
    bindings: tuple[tuple[str, str, str], ...] = ()
    #: ``(path, text)`` for every flag-keyed ENTRY the ``*_entries.toml``
    #: rules deleted — a registry line, an override property, an object-type
    #: member. Reported so the reviewer sees the registry line went and under
    #: which evidence rule, rather than finding it in the diff. Read off the
    #: engine's own summaries by rule-name prefix; see :func:`_flag_keyed_entries`.
    entries: tuple[tuple[str, str], ...] = ()
    #: ``(path, text)`` for every flag-keyed entry whose value is the boolean
    #: literal this run is REMOVING, which both `*_entries.toml` prongs decline
    #: to delete (#3050). The mirror image of ``entries``, and reported for the
    #: opposite reason: a rule that does not fire leaves no summary behind, so
    #: without this the file lands in the generic "still references this flag"
    #: caveat with none of what the tool actually knows about it. Found by
    #: :func:`~flag_cleanup.contradicting.find_contradicting_entries`, not by
    #: the engine.
    declined: tuple[tuple[str, str], ...] = ()
    #: ``(path, kind, text)`` for every test-double line and test this run
    #: deleted because it stubbed or verified the read being removed: ``kind``
    #: is ``stub`` or ``verification`` (``text`` is the line) or ``test``
    #: (``text`` is the test's name). Only when the run folded a real read; see
    #: :mod:`flag_cleanup.mock_stubs`. Reported because these were the
    #: customer's tests, and a reviewer should not find a deleted assertion
    #: only in the diff.
    test_doubles: tuple[tuple[str, str, str], ...] = ()
    #: ``(path, title)`` for every test deleted because its title says it
    #: exercises the branch the fold removed, and a flag-keyed entry inside it
    #: pinned the flag to that branch. TypeScript family only — the language
    #: whose tests carry titles — and the reason ``declined`` is always empty
    #: there: those rules strip every pin, and this names the tests that would
    #: otherwise have gone red asserting code that no longer exists. See
    #: :mod:`flag_cleanup.ts_tests`.
    deleted_tests: tuple[tuple[str, str], ...] = ()
    #: ``(path, reason)`` for every file this transform deliberately put back
    #: exactly as it was, although the rules had rewritten it: a test that
    #: still names the key as DATA once its rewrite is on disk (a gate's key
    #: prop, a string handed to the code under test), whose overrides are
    #: therefore still live. See :func:`~flag_cleanup.ts_tests.data_mention`.
    #: TypeScript family only. ``orchestrate`` adds the registry entries it
    #: keeps to the same list.
    kept: tuple[tuple[str, str], ...] = ()
    #: References to a cross-file key constant this run could not prove are
    #: reads of this flag: ``(path, line, reason, text)``, paths relative to the
    #: repository. Each one is why a declaration was kept, so each one is a
    #: line in the pull request.
    unresolved: tuple[tuple[str, int, str, str], ...] = ()
    #: What the run found about enum entries holding the key:
    #: ``(path, line, reason, text)``, paths relative to the repository.
    #: ``reason`` is ``kept`` for an entry whose every read was folded and
    #: which was left in place, ``enum-dynamic`` for a use of the whole enum
    #: that can reach the entry unseen, and otherwise a refusal reason for a
    #: mention that is not a proven read. Kept apart from ``unresolved``,
    #: whose wording is about a constant's declaration.
    enum_findings: tuple[tuple[str, int, str, str], ...] = ()
    #: What became of each keyless wrapper of this flag, and why any caller of
    #: one was left: ``(path, line, reason, text, wrapper)``, paths relative
    #: to the repository. Each qualified wrapper has one row at its
    #: declaration whose reason is ``complete`` (every caller folded, the
    #: wrapper deleted) or ``partial`` (kept, and every remaining caller has a
    #: row of its own). A wrapper that did not qualify has one row at its
    #: declaration giving the reason. See :mod:`flag_cleanup.wrapper_inline`.
    wrapper_findings: tuple[tuple[str, int, str, str, str], ...] = ()
    #: Whether this pass folds a read of a `flag-maps` map, the key in the
    #: read's own file or in a constant of another: the run then accounts for
    #: the key over the whole checkout. See :mod:`flag_cleanup.ts_flag_maps`.
    map_read: bool = False
    #: The proofs this pass left for after the run's last pass, under
    #: :func:`deferring_late_checks`.
    late_checks: tuple = ()


def run_piranha(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    paths: list[str] | None = None,
    accessors: tuple[str, ...] = (),
    known_flag_keys: frozenset[str] = frozenset(),
    gates: tuple[ts_gates.Gate, ...] = (),
    inline_wrappers: bool = True,
    flag_default: ts_tests.FlagDefault | None = None,
    key_positions: tuple[tuple[str, int | str], ...] = (),
    code_keys: frozenset[str] = frozenset(),
    flag_maps: tuple[str, ...] = (),
    member_accessors: tuple[tuple[str, str], ...] = (),
    ready_members: tuple[tuple[str, str], ...] = (),
) -> str:
    """:func:`transform_flag`, keeping only the diff.

    The original entry point, and still the right one wherever the caveat is
    not actionable — a test asserting what a rewrite produced, or the corpus
    check, which only asks whether the tree came back byte-identical.
    ``orchestrate`` uses :func:`transform_flag` instead, because it is the one
    caller that can put ``unprocessable`` in front of a human.

    ``accessors`` is forwarded so a fixture case can exercise the accessor
    path: those clones are generated per run rather than checked in, so a
    fixture that could not name a wrapper could only ever cover the SDK's own
    call shapes.

    ``known_flag_keys`` is the project's flag list, which the entry rules'
    registry prong uses as sibling evidence ("another key beside this one is
    also a flag of this project"); a fixture case supplies it through
    ``Case.known_flag_keys``.
    """
    return transform_flag(
        repo_dir, language, flag_key, treatment, paths, accessors,
        known_flag_keys=known_flag_keys, gates=gates, inline_wrappers=inline_wrappers,
        flag_default=flag_default, key_positions=key_positions, code_keys=code_keys,
        flag_maps=flag_maps, member_accessors=member_accessors, ready_members=ready_members,
    ).diff


def transform_flag(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    paths: list[str] | None = None,
    accessors: tuple[str, ...] = (),
    known_flag_keys: frozenset[str] = frozenset(),
    gates: tuple[ts_gates.Gate, ...] = (),
    inline_wrappers: bool = True,
    flag_default: ts_tests.FlagDefault | None = None,
    read_elsewhere: bool = False,
    *,
    entries: bool = True,
    key_positions: tuple[tuple[str, int | str], ...] = (),
    code_keys: frozenset[str] = frozenset(),
    flag_maps: tuple[str, ...] = (),
    negated_accessors: tuple[str, ...] = (),
    member_accessors: tuple[tuple[str, str], ...] = (),
    ready_members: tuple[tuple[str, str], ...] = (),
    languages: tuple[str, ...] = (),
) -> TransformOutcome:
    """Remove ``flag_key`` from the code under ``repo_dir`` and return a diff.

    ``languages`` is every language of the run, as :func:`candidate_files` was
    told: a proven reader of a key constant in one of them that this pass was
    not handed is one no pass can rewrite (see :func:`_refuse_unrewritten_readers`).

    ``member_accessors`` names the accessors that return an object whose
    member holds the flag's value (``useBooleanFlag.value``), TypeScript and
    JavaScript only: see :mod:`flag_cleanup.ts_member_reads`. ``ready_members``
    names, for some of them, the member read as ``true`` once the flag is a
    constant (``useBooleanFlag.isReady``).

    ``negated_accessors`` names the reads that return the flag's OPPOSITE
    (``!isDisabled`` in the ``accessors`` input). They reach the generated
    rules alone, complemented (:func:`rule_synthesis.negating`); every other
    pass is told ``accessors`` only, so none of them can take such a read for
    the served value. A Kotlin run, whose reads are not cloned rules, refuses a
    flag one of them reads.

    ``flag_key`` is the key as the CODE spells it. ``code_keys`` holds every
    spelling the ``key-aliases`` input maps a flag to; one of them, as
    ``flag_key`` or among ``known_flag_keys``, is checked against
    :data:`CODE_KEY_RE` rather than the strict alphabet.

    ``key_positions`` names the accessors whose key is not their first
    argument, with its index (``("flag_is_active", 1)``). Python, Go and the
    TypeScript family read them; every other language's run drops those
    accessors, since its rules could only match them with the key first.

    ``read_elsewhere`` says another language's pass over this directory has a
    read of the flag to fold, so this pass's stubs of it are dead too.

    ``entries=False`` runs without ``rules/<base>_entries.toml`` at all, both
    prongs: ``orchestrate`` asks for it when a removal deleted a flag-keyed
    entry while something still names the key (see
    ``orchestrate.piranha_transform``).

    The work is in :func:`_transform_flag`. This wrapper exists for the
    test-double pre-pass (:mod:`flag_cleanup.mock_stubs`), the one edit made
    to the customer's files before the engine runs, and it does two things:

    * Every way out of the transform that raises puts those files back, and
      there are a dozen. Restoring after a Gate 1 refusal repeats what the
      refusal already wrote, which is harmless — the bytes are the customer's
      either way.
    * When the engine folded no real read, the pass's edits have no
      justification, and the engine has already run over them. The whole
      transform is undone and run again WITHOUT the pass, so the outcome is
      exactly what it was before the pass existed: a stub the fold breaks is
      refused, a Moq stub is left alone. Withdrawing the edits and keeping the
      engine's output instead would hand the stubs back un-refused — and
      with ``tests/`` configured as its own directory, that is a pull request
      leaving stubs of a read the ``src/`` pass removed.
    """
    # A configured directory is relative to the checkout, and the proofs below
    # compare a file's path with resolved directories, so a relative path
    # would match none of them and read as "no project". Absolute from here
    # on; rows name a path relative to `repo_dir` either way.
    repo_dir = os.path.abspath(repo_dir)
    paths = None if paths is None else [os.path.abspath(path) for path in paths]
    # The one place a run's accessors are narrowed to its language: everything
    # below, rules and passes alike, sees only names its language can spell.
    accessors = rule_synthesis.accessors_for(language, accessors)
    negated_accessors = rule_synthesis.accessors_for(language, negated_accessors)
    positions = dict(key_positions)
    if language not in KEY_POSITION_LANGUAGES:
        accessors = tuple(name for name in accessors if name not in positions)
        positions = {}
    elif language in ("python", "go"):
        # `getFlag{key}` (a property of an object argument) is a TypeScript/JavaScript shape.
        properties = {name for name, at in positions.items() if isinstance(at, str)}
        accessors = tuple(name for name in accessors if name not in properties)
        positions = {name: at for name, at in positions.items() if name not in properties}
    doubles: list[mock_stubs.Prepass] = []
    # One listing of the checkout for every scan this transform makes, and for
    # the retry: nothing here adds or removes a file. Inside a run's scope,
    # the run's listing.
    with source_index.run_scope(), source_index.forgetting(), unused.prose_blind_scope(), ts_key_names.declaring(
        code_keys
    ), go_setters.treating(treatment), _holder_named_like_key(repo_dir, language, flag_key), ts_flag_maps.declaring(
        flag_maps if language in _FLAG_MAP_LANGUAGES else ()
    ), ts_member_reads.declaring(
        member_accessors if language in ("ts", "tsx", "js") else (), ready_members
    ), _running_languages(languages), ts_new.joining(repo_dir, language, paths), php_pennant_tests.checkout(repo_dir):
        try:
            pin_kept, own_reads = "", False
            while True:
                try:
                    with php_pennant_tests.own_reads(own_reads):
                        return _transform_flag(
                            repo_dir, language, flag_key, treatment, paths, accessors,
                            known_flag_keys, doubles, gates, inline_wrappers, flag_default, read_elsewhere,
                            entries=entries, key_positions=positions, code_keys=code_keys,
                            negated_accessors=negated_accessors, pin_kept=pin_kept,
                        )
                except _OnlyTestReads:
                    own_reads = True
                except _PinKeptStubs as pin:
                    if pin_kept:
                        raise  # once is enough: pinned already
                    # Run again keeping every stub of the read, answering the
                    # kept value (`mock_stubs.PINNED_STUB`).
                    pin_kept = pin.survivor
                    logger.warning(
                        "%s still names flag %r once it is removed, so every test-double stub of the read "
                        "is kept, answering the value the flag keeps",
                        pin.survivor,
                        flag_key,
                    )
                # Undone like a refusal.
                for prepass in reversed(doubles):
                    prepass.restore_all()
                doubles.clear()
        except _NoReadFolded:
            return _transform_flag(
                repo_dir, language, flag_key, treatment, paths, accessors,
                known_flag_keys, None, gates, inline_wrappers, flag_default,
                entries=entries, key_positions=positions, code_keys=code_keys,
                negated_accessors=negated_accessors,
            )
        except BaseException:
            # Newest first: a later pass's "original" is an earlier pass's
            # output, and the customer's bytes must be the last ones written.
            for prepass in reversed(doubles):
                prepass.restore_all()
            raise


def _refuse_negated_kotlin_reads(
    paths: list[str], repo_dir: str, flag_key: str, names: tuple[str, ...]
) -> None:
    """Refuse the flag when a Kotlin file of it calls a negated accessor.

    Kotlin's reads are folded by the sentinel pre-pass, not by cloned rules, so
    the complement :func:`rule_synthesis.negating` makes has nowhere to happen
    there. Left to the pre-pass the call would be no read at all, and the rest
    of the removal would go ahead around a read of the flag it never folded.
    Any call of the name in a file that holds the key refuses: which key the
    call reads is the pre-pass's question, and it is not asked here.
    """
    call = re.compile(r"(?<![\w$])(?:" + "|".join(map(re.escape, names)) + r")\s*[({]")
    reasons: dict[str, str] = {}
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found = call.search(text)
        if found is not None:
            name = found.group(0).rstrip("({ \t\n")
            reasons[path] = (
                f"calls `{name}`, which `accessors` declares negated (`!{name}`); a "
                "negated accessor is not folded in Kotlin yet, so the flag is left "
                "for that read to be rewritten by hand"
            )
    if reasons:
        raise UnsafeRewriteError(
            f"the Kotlin transform refused flag {flag_key!r}: "
            + "; ".join(f"{os.path.relpath(path, repo_dir)} {why}" for path, why in sorted(reasons.items())),
            refused=sorted(reasons),
            discarded=[],
            reasons=reasons,
        )


def _folded_name(name: str) -> str:
    """``name`` as :func:`accessor_mentions` compares it: lower case, without
    ``_`` and a Ruby ``?``/``!``, so ``isDisabled``, ``is_disabled``,
    ``IsDisabled`` and ``:is_disabled?`` all fold to ``isdisabled``."""
    return name.rstrip("?!").replace("_", "").lower()


def _checkout_sources(roots: Iterable[str]) -> list[tuple[str, str]]:
    """``(path, text)`` of every source file under ``roots``, once each."""
    files: list[tuple[str, str]] = []
    seen: set[str] = set()
    for root in roots:
        for path in source_files(Path(root), KNOWN_EXTENSIONS, _SKIP_DIRS):
            resolved = str(path.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                files.append((str(path), path.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    return files


#: What follows `as` in a cast, never in a rename: `as const` and the type
#: keywords of the languages that cast with `as` (TypeScript, Kotlin, Swift,
#: C#, Dart).
_CAST_TARGETS = frozenset(
    {
        "const", "string", "number", "boolean", "bigint", "symbol", "object", "any", "unknown", "never", "void",
        "undefined", "null", "String", "Int", "Long", "Short", "Byte", "Double", "Float", "Boolean", "Bool",
        "Char", "Any", "Object", "Number", "int", "long", "short", "byte", "double", "float", "bool", "char",
        "dynamic", "decimal", "uint", "ulong", "num",
    }
)


def key_constant_names(roots: Iterable[str], flag_key: str) -> frozenset[str]:
    """The names any source file under ``roots`` binds to ``flag_key`` as a
    string literal (``KEY = 'k'``, ``const KEY = "k"``, ``case key = "k"``,
    ``static final String KEY = "k"``). Read BEFORE a removal: the run may
    delete a declaration whose name a read it did not fold still spells.

    Every holder shape a reader can name the key through counts, provable or
    not: a typed constant (Go's ``const Voting Flag = "k"``), an object or
    hash property (``voting: 'k'``, ``'voting' => 'k'``), an enum constant's
    constructor argument (``VOTING("k")``), a constructed holder
    (``x = new Feature("k")``), and a Ruby symbol or ``%q(k)``; plus whatever
    each language's own key-constant recogniser declares in a file holding
    the key. Over-reporting is safe: a name here only makes a file that also
    names a negated accessor refuse the flag.

    A property's name is returned with a leading ``.`` (``.voting``): a plain
    name such as ``key`` or ``flag`` is the property of countless objects
    that hold no key, so :func:`accessor_mentions` counts it only where it is
    spelled as a member (``Flags.voting``, ``Keys::VOTING``,
    ``flags['voting']``) or destructured (``const { voting } = Flags``)."""
    return _key_constant_closure(_checkout_sources(roots), flag_key)


def _key_constant_closure(sources: list[tuple[str, str]], flag_key: str) -> frozenset[str]:
    """:func:`key_constant_names` over ``sources``."""
    found = _direct_key_holders(sources, flag_key)
    # A name bound to one of these, or importing one under another name
    # (`const V = Keys.VOTING`, `import { VOTING as V }`), holds the key too.
    # Every such binding and rename is read once per file, whatever name it
    # ends in (:func:`_file_bindings`); each round keeps those ending in a known
    # one. (A regex alternating the known names per round scanned every file
    # three times, and on a large checkout the names run to hundreds.)
    tables: list | None = None
    for _round in range(3):
        known = {n.lstrip(".") for n in found}
        if not known:
            break
        if tables is None:
            tables = [_file_bindings(path, text) for path, text in sources]
        more = {target for bindings, _r in tables for target, last in bindings if last in known}
        more |= {target for _b, renames in tables for source, target in renames if source in known}
        if more <= found:
            break
        found |= more
    return frozenset(found)


#: A binding whose right side is a name or a chain ending in one (`V = Keys.VOTING`),
#: and a rename (`VOTING as V`). Possessive (`*+`, `++`): the same matches as the
#: plain quantifiers, since each run stops at a character it cannot take, without
#: the backtracking. The terminator and the rename's target are lookaheads, so no
#: binding hides another that starts inside it.
_BOUND = re.compile(
    r"(?<![\w$])([A-Za-z_$][\w$]*+)\s*+(?::[^=\n]*+)?=\s*+(?:[\w$]++(?:\.|::|\?\.))*+([\w$]++)(?=\s*(?:[;,\n)]|$))",
    re.M,
)
_RENAMED = re.compile(r"(?<![\w$])([\w$]++)(?=\s+as\s+([A-Za-z_$][\w$]*))")


def _file_bindings(path: str, text: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """``(bindings, renames)`` of one file: ``(target, last name of the right side)`` and
    ``(source, target)``. The same for every flag, so kept for the run and checked
    against the file's text before it is reused.

    `K as V` renames in an import or export, wherever it sits (`import { K as V }`,
    `from keys import (\n K as V,\n)`). A cast spells the same text (`K as const`,
    `K as string`, Kotlin/Swift/C# `K as String`): its target is a type keyword no
    import names a binding, and as a holder it would name every file spelling it."""
    memo = source_index.run_memo("piranha_runner.key_constant_bindings")
    cached = memo.get(path) if memo is not None else None
    if cached is None or cached[0] != text:
        cached = (
            text,
            [(m.group(1), m.group(2)) for m in _BOUND.finditer(text)],
            [(m.group(1), m.group(2)) for m in _RENAMED.finditer(text) if m.group(2) not in _CAST_TARGETS],
        )
        if memo is not None:
            memo[path] = cached
    return cached[1], cached[2]


#: How many names :func:`key_holders_among` looks up backwards (each a scan of every
#: file) before it computes the forward closure instead.
_BACKWARD_SCANS = 24


class _TooManyScans(Exception):
    pass


def key_holders_among(
    sources: list[tuple[str, str]], flag_key: str, names: Iterable[str], cache: dict | None = None
) -> set[str]:
    """Those of ``names`` that :func:`key_constant_names` over ``sources`` would return
    (a leading ``.`` dropped), found backwards from each name instead of forwards from
    the key: a name holds the key when a file binds it to the key, or binds or renames
    it to a name that does, three bindings deep as the forward rounds go. A file
    spelling none of the names asked about is never scanned for bindings, so a few
    names cost a few files, where the forward closure on a large checkout runs to
    hundreds of names. ``cache``, when given, keeps the answers for the next ask over
    the same ``sources`` and key; the caller drops it when either changes."""
    cache = {} if cache is None else cache
    if "closure" in cache:
        return {n for n in names if n.lstrip(".") in cache["closure"]}
    if "direct" not in cache:
        cache["direct"] = {n.lstrip(".") for n in _direct_key_holders(sources, flag_key)}
    holders = cache["direct"]
    answers: dict[tuple[str, int], bool] = cache.setdefault("answers", {})

    def holds(name: str, depth: int) -> bool:
        if name in holders:
            return True
        if depth == 0:
            return False
        if (name, depth) not in answers:
            answers[(name, depth)] = False  # (a cycle of bindings adds nothing)
            answers[(name, depth)] = bound(name, depth)
        return answers[(name, depth)]

    def bound(name: str, depth: int) -> bool:
        cache["scans"] = cache.get("scans", 0) + 1
        if cache["scans"] > _BACKWARD_SCANS:
            raise _TooManyScans
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        for path, text in sources:
            if name not in text or not word.search(text):
                continue
            bindings, renames = _file_bindings(path, text)
            for target, last in bindings:
                if target == name and last != name and holds(last, depth - 1):
                    return True
            for source, target in renames:
                if target == name and source != name and holds(source, depth - 1):
                    return True
        return False

    try:
        return {n for n in set(names) if holds(n.lstrip("."), 3)}
    except _TooManyScans:
        # Each backward step scans every file for one name; past the budget the forward
        # closure, one scan of every file, is the cheaper way to the same answer.
        cache["closure"] = {n.lstrip(".") for n in _key_constant_closure(sources, flag_key)}
        return {n for n in names if n.lstrip(".") in cache["closure"]}


def _direct_key_holders(sources: list[tuple[str, str]], flag_key: str) -> set[str]:
    """The names files bind ``flag_key`` to directly: :func:`key_constant_names` before
    its rounds."""
    key = re.escape(flag_key)
    value = (
        r"(?:(?:[@rbuf]|:)?[\"'`]" + key + r"[\"'`]|%[qQ]?(?:\(" + key + r"\)|\[" + key + r"\]|\{" + key
        + r"\}|<" + key + r">|([|!/])" + key + r"\1)|:" + key + r"(?![\w?!]))"
    )
    name = r"(?<![\w$])([A-Za-z_$][\w$]*)"
    bindings = [
        # `KEY = 'k'`, `KEY: string = 'k'`, `KEY = new Feature('k')`, `KEY = Flag('k')`
        name + r"\s*(?::[^=\n]*)?=\s*(?:(?:new\s+)?[A-Z][\w$.]*\s*(?:<[^>\n]*>)?\s*\(\s*)?" + value,
        # an enum constant's constructor argument: `VOTING("k")`
        r"(?<![\w$.])([A-Z][A-Z0-9_]*)\s*\(\s*" + value,
    ]
    # Go's typed constant: `Voting Flag = 'k'`. Go only: in every other
    # language the same text is `keyword name =` or `Type name =` (`const K =`,
    # `String K =`), whose first word is no holder, and the first pattern
    # already names `K`. Not `const`/`var` in Go either (`var K = 'k'`).
    go_typed = r"(?<![\w$])(?!(?:const|var)\b)([A-Za-z_][\w]*)\s+[\w$.*\[\]]+\s*=\s*" + value
    # an object, struct or hash property: `voting: 'k'`, `:voting => 'k'`, `'voting' => 'k'`
    member = r"(?<![\w$:])[\"':]?([A-Za-z_$][\w$]*)[\"']?\s*(?::|=>)\s*" + value
    found: set[str] = set()
    for path, text in sources:
        if flag_key not in text:
            continue
        for binding in bindings + ([go_typed] if path.endswith(".go") else []):
            found.update(m.group(1) for m in re.finditer(binding, text))
        found.update("." + m.group(1) for m in re.finditer(member, text))
        found |= _declared_key_holders(path, text, flag_key)
    return found


def _declared_key_holders(path: str, text: str, flag_key: str) -> set[str]:
    """The names the key-constant recogniser of ``path``'s language declares
    holding ``flag_key`` there: enum entries, static fields, ``as const``
    members and the like, in shapes no binding pattern above spells."""
    profile = cross_file_keys._profile_for(path)
    if profile is None:
        return set()
    try:
        return {d.name for d in profile.declarations(str(Path(path).resolve()), text, flag_key)}
    except cross_file_keys.DeclarationsUnreadable:
        return set()


def accessor_mentions(
    roots: Iterable[str],
    flag_key: str,
    names: Iterable[str],
    constants: Iterable[str] = (),
) -> dict[str, str]:
    """``{path: name}`` for every source file under ``roots`` that holds both
    one of ``names`` and the key.

    Sound by construction, not by shape: a "mention" of a name is its folded
    spelling (:func:`_folded_name`) anywhere in the file's folded text, so a
    call, a stub's string (`spyOn(f, 'isDisabled')`, `receive(:disabled?)`,
    `On("IsDisabled", …)`), a `.return_value` attribute and a comment all
    count; a mention of the key is the key itself, or one of ``constants``
    (:func:`key_constant_names`, read before the removal) or a name the
    checkout binds to the key now. It over-reports by design: a file holding
    both is one where a read through the name may stand, and the callers
    refuse a flag rather than guess.
    """
    folded = {_folded_name(name): name for name in names if _folded_name(name)}
    if not folded:
        return {}
    files = _checkout_sources(roots)
    key_text = re.compile(r"(?<![A-Za-z0-9_.\-])" + re.escape(flag_key) + r"(?![A-Za-z0-9_\-])")
    every = set(constants) | key_constant_names(roots, flag_key)
    plain = sorted(n for n in every if not n.startswith("."))
    members = sorted({n[1:] for n in every if n.startswith(".")} - set(plain))
    alternatives = []
    if plain:
        alternatives.append(r"(?<![\w$])(?:" + "|".join(map(re.escape, plain)) + r")(?![\w$])")
    if members:
        either = "|".join(map(re.escape, members))
        alternatives.append(r"(?:\.|::|\[\s*:?[\"'`]?)(?:" + either + r")(?![\w$])")
        alternatives.append(r"\{[^{}=;]*(?<![\w$])(?:" + either + r")(?![\w$])[^{}=;]*\}\s*=")
    constant = re.compile("|".join(alternatives)) if alternatives else None
    found: dict[str, str] = {}
    for path, text in files:
        squashed = text.replace("_", "").lower()
        hit = next((name for spelling, name in folded.items() if spelling in squashed), None)
        if hit is None:
            continue
        if key_text.search(text) or (constant is not None and constant.search(text)):
            found[path] = hit
    return found


@contextlib.contextmanager
def _holder_named_like_key(repo_dir: str, language: str, flag_key: str) -> Iterator[None]:
    """A TS-family key that a member or constant is named like (``PublicMaps =
    "PublicMaps"``) is read as a ``key-aliases`` spelling of the holder's name
    is: a reader's ``Feature.PublicMaps`` is a name, not a mention of the key.
    Held for the candidate listing and the transform alike, so both agree on
    which file holds the key."""
    named = language in ("ts", "tsx", "js") and ts_key_names.named_like_holder(repo_dir, flag_key)
    with ts_key_names.declaring((flag_key,) if named else ()):
        yield


#: Every language of the run (:func:`transform_flag`'s ``languages``); empty
#: when the caller did not say, and then no reader is refused for want of one.
_RUN_LANGUAGES: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "flag_cleanup_run_languages", default=frozenset()
)


@contextlib.contextmanager
def _running_languages(languages: Iterable[str]) -> Iterator[None]:
    token = _RUN_LANGUAGES.set(frozenset(languages))
    try:
        yield
    finally:
        _RUN_LANGUAGES.reset(token)


class _NoReadFolded(Exception):
    """The test-double pre-pass was undone because no real read was folded."""


class _OnlyTestReads(Exception):
    """The run was undone because the only PHP reads it folded are tests' own,
    and it had deleted a test for the branch it sets: it runs again."""


class _PinKeptStubs(Exception):
    """The run was undone because a C# or PHP stub of the kept value went while a
    read of the key survives it: it runs again pinning those stubs."""

    def __init__(self, survivor: str) -> None:
        super().__init__(survivor)
        #: ``path:line `text```, the read that survives.
        self.survivor = survivor


class _KeepKeyConstants(Exception):
    """The run was undone because a Swift key constant it deleted is still
    named somewhere: it runs again keeping those files' declarations."""

    def __init__(self, paths: frozenset[str]) -> None:
        super().__init__(", ".join(sorted(paths)))
        self.paths = paths


class _HoldMoot(Exception):
    """The fold left these files no reader for what was held in them."""

    def __init__(self, paths: frozenset[str]) -> None:
        super().__init__(sorted(paths))
        self.paths = paths


def _transform_flag(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    paths: list[str] | None,
    accessors: tuple[str, ...],
    known_flag_keys: frozenset[str],
    doubles: list[mock_stubs.Prepass] | None,
    *args,
    **kwargs,
) -> TransformOutcome:
    """One attempt at a flag: :func:`_transform_flag_attempt`, with Gate 1's
    record of engine runs (`syntax.start_engine_views`) started for it and
    cleared after it, so no later reader sees a finished run's views. The C#
    marks (:mod:`flag_cleanup.cs_typeless_arms`) last as long."""
    keep_constants: frozenset[str] = frozenset()
    unheld: frozenset[str] = frozenset()
    while True:
        passes = len(doubles) if doubles is not None else 0
        syntax.start_engine_views()
        try:
            with cs_typeless_arms.scope(repo_dir), java_null_arms.scope(repo_dir):
                return ts_new.unmarked(_transform_flag_attempt(
                    repo_dir, language, flag_key, treatment, paths, accessors, known_flag_keys, doubles, *args,
                    keep_constants=keep_constants, unheld=unheld, **kwargs,
                ))
        except (_KeepKeyConstants, _HoldMoot) as again:
            # The attempt put its own files back; so do its earlier passes.
            if doubles is not None:
                for prepass in reversed(doubles[passes:]):
                    prepass.restore_all()
                del doubles[passes:]
            if isinstance(again, _HoldMoot):
                unheld |= again.paths
            else:
                keep_constants |= again.paths
        finally:
            syntax.stop_engine_views()


def _transform_flag_attempt(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    paths: list[str] | None,
    accessors: tuple[str, ...],
    known_flag_keys: frozenset[str],
    doubles: list[mock_stubs.Prepass] | None,
    gates: tuple[ts_gates.Gate, ...] = (),
    inline_wrappers: bool = True,
    flag_default: ts_tests.FlagDefault | None = None,
    read_elsewhere: bool = False,
    *,
    entries: bool = True,
    key_positions: dict[str, int | str] | None = None,
    code_keys: frozenset[str] = frozenset(),
    negated_accessors: tuple[str, ...] = (),
    pin_kept: str = "",
    keep_constants: frozenset[str] = frozenset(),
    unheld: frozenset[str] = frozenset(),
) -> TransformOutcome:
    """Remove ``flag_key`` from the code under ``repo_dir`` and return a diff.

    Parameters
    ----------
    repo_dir:
        Directory (or file) of source to transform, in place.
    language:
        One of :func:`supported_languages` — selects the Piranha language id,
        the rule-file base, and the source extensions to scan.
    flag_key:
        The flag key, matched against the first (string-literal) argument of the
        SDK read call. A non-literal key never matches -> no change (safety).
    treatment:
        ``True`` keeps the on-branch (Piranha ``treated=true``); ``False`` keeps
        the off-branch. Mirrors the endpoint's ``treatment`` field.
    paths:
        The files to hand the engine. Default ``None`` scans ``repo_dir``.
        Pass the result of :func:`candidate_files` for the SAME
        ``(repo_dir, language, flag_key)`` and nothing else: the orchestrator
        already computes exactly that list to build its undo snapshot, and
        re-deriving it here walked and byte-read the whole tree a second time
        for every candidate. Anything wider than that list is outside the
        snapshot, i.e. outside the undo.
    known_flag_keys:
        Every flag key of the project (live and archived), for the
        ``rules/<base>_entries.toml`` registry prong. Rendered by
        :func:`render_known_flag_keys`; the empty set disables that prong and
        nothing else.
    gates:
        JSX components that render their children only while a flag is on,
        each with its key prop (``FlagGate[flag]`` in the ``accessors``
        input). Unwrapped on ``true``, refused on ``false``; see
        :mod:`flag_cleanup.ts_gates`.
    inline_wrappers:
        Inline keyless wrappers of this flag at their proven call sites and
        delete them once nothing calls them; see
        :mod:`flag_cleanup.wrapper_inline`. ``False`` folds the read inside a
        wrapper and stops there, as before that existed.
    flag_default:
        What the flag's registry entries say its default is, read across every
        language of the run before any of it rewrote a file (see
        :func:`plan_registry_default`). ``None`` means nobody read them, and
        they are read off ``paths`` alone; a value whose ``literal`` is
        ``None`` means they were read and agree on nothing, which this pass
        must not second-guess from its own files. A TypeScript-family test
        that leaves the flag unset gets the default, so when it is the removed
        branch such a test can be about that branch; see
        :func:`flag_cleanup.ts_tests.find_pinned_tests`.

    Returns
    -------
    str
        Unified diff of every file Piranha rewrote (paths relative to
        ``repo_dir``). Empty string when nothing changed.

    Raises
    ------
    PiranhaTransformError
        The engine aborted (e.g. its own syntax self-check rejected the
        rewrite). Nothing was written — Piranha itself buffers until every
        file is processed, and anything an EARLIER invocation of it wrote in
        this call is rolled back below (Gate 2 splits the files into two
        groups and runs the engine once per group, so "an earlier
        invocation" is a real case). Treat it as "skip this flag".
    UnsafeRewriteError
        Gate 1 refused the rewrite of at least one file. Everything this call
        wrote has been rolled back; treat it as "skip this flag", and say so —
        it is NOT a no-match.
    UnsupportedFlagKeyError
        The key cannot be substituted into the rules safely (see
        :func:`ensure_supported_key`). Nothing ran.
    ValueError
        ``language`` is not one of :func:`supported_languages`.
    """
    jvm_matchers.forget()
    jvm_matchers.use_repo(repo_dir)
    # A spelling the `key-aliases` input mapped a flag to is held to the code-key
    # alphabet, every other key to the strict one.
    (ensure_supported_code_key if flag_key in code_keys else ensure_supported_key)(flag_key)
    # An accessor with its key in another slot travels as `name[index]` through
    # every pass but the generated rules and the attribute gates (which get the
    # plain names). A pass that takes the key to be the FIRST argument (wrappers,
    # test doubles) then cannot match it: `get(KEY, state)` is not a read of KEY.
    # The key-constant passes read the index back (`rule_synthesis.positions_of`).
    all_accessors = accessors
    configured_accessors = accessors
    accessors = rule_synthesis.encode_positions(accessors, key_positions)
    # The negated accessors the cross-file key-constant pass is told: its
    # reads are proven by position, and its reader rules are cloned through
    # `rule_synthesis.negating` like the seeds. Every language but Kotlin,
    # whose reads are the sentinel pre-pass's (a negated one is refused).
    xconst_negated = (
        rule_synthesis.encode_positions(negated_accessors, key_positions) if language != "kt" else ()
    )
    spec = _language_spec(language)
    piranha_language, base = spec.piranha_id, spec.rule_base

    # Defined before the first return so every later reader of it can rely on
    # it; replaced once Gate 2 has partitioned the files.
    resolution = cross_file_keys.Resolution({}, (), frozenset())

    if paths is None:
        paths = candidate_files(
            repo_dir, language, flag_key, accessors=accessors, inline_wrappers=inline_wrappers
        )
    if not paths:
        return TransformOutcome("")

    # A file of a sibling file type (see `candidate_files`) is there only as a
    # possible cross-file reader, and reaches nothing but the resolution and
    # the reader invocation. Every pass before the engine asks about the KEY,
    # which such a file does not hold, and parses with this run's grammar,
    # which is not the file's own.
    sibling_readers = [p for p in paths if _grammar_of(p, language) != language]
    paths = [p for p in paths if p not in sibling_readers]

    if language == "kt" and negated_accessors:
        _refuse_negated_kotlin_reads(paths, repo_dir, flag_key, negated_accessors)

    # PRE-FLIGHT — drop any file the GATE cannot fully parse, before the engine
    # is handed it. Dart only; see `syntax.source_is_unreadable` for the defect
    # this closes and the corpus measurement that makes an absolute parse check
    # affordable there. Deliberately BEFORE Gate 2 and the engine: the whole
    # point is that neither of them can see the hazard, so a check that ran
    # afterwards would be reading a file the engine had already corrupted.
    paths, skipped = _partition_by_readability(paths, language)
    # redux-saga's `yield call(accessor, KEY)` folds by a rule that cannot see a
    # shadowing `call`: a file holding the shape without the proof refuses.
    if language in _FLAG_MAP_LANGUAGES:
        _refuse_unproven_saga_calls(spec, paths, accessors, flag_key)
    # A generated DATA file the run exempts is never edited; generated code is processed as on master.
    if ts_flag_maps.names() and language in _FLAG_MAP_LANGUAGES:
        paths = [p for p in paths if not ts_flag_maps.generated_data(p)]

    # `flag-maps`: folding a read of a map is sound only if nothing else writes
    # the flag into it. A run with such a read accounts for the key over the
    # WHOLE checkout. This pass only gives the better messages (a spelling that
    # writes it); the check that decides is made once, after every pass, by
    # `orchestrate`. See :mod:`flag_cleanup.ts_flag_maps`.
    map_accounting = bool(
        ts_flag_maps.names()
        and language in _FLAG_MAP_LANGUAGES
        and ts_flag_maps.has_read(paths, flag_key)
    )
    if map_accounting:
        _refuse_map_writes(spec, repo_dir, flag_key, treatment)

    # An accessor with an un-awaited read that must not become a bare literal
    # (it returns a Promise, or could) is "managed": its un-awaited reads are
    # decided and marked one by one below, and it leaves `accessors`, which is
    # what every sync-read pass (wrappers, doubles, const guards, cross-file
    # readers) is told. See :mod:`flag_cleanup.ts_async_reads`.
    # `useBooleanFlag.value` in `accessors`: its reads of the declared member
    # become the run's literal marker before anything below judges a read,
    # and any other read of the flag through it refuses the flag. Undone with
    # the run (see :mod:`flag_cleanup.ts_member_reads`).
    # Module mocks of a module the flag's key lives in that the driven-client
    # check names instead of refusing; listed with `key_mock_rows` below.
    driven_key_mocks: list[tuple[str, str, str]] = []
    member_pass: ts_member_reads.Prepass | None = None
    if doubles is not None and ts_member_reads.declared():
        member_pass = ts_member_reads.Prepass(
            language, flag_key, treatment, members=ts_member_reads.declared(),
            ready=ts_member_reads.declared_ready(),
            marker=ts_fold.marker_for(flag_key), repo_dir=repo_dir,
        )
        # A test that drives the accessor's module (a module mock, a spy)
        # asserts what the read used to return, as for any accessor; judged
        # on the customer's bytes, before the reads are rewritten.
        _refuse_driven_clients(
            repo_dir, spec, flag_key, tuple(name for name, _member in ts_member_reads.declared()),
            [*paths, *sibling_readers], resolution, frozenset(), treatment, listed=driven_key_mocks,
        )
        doubles.append(member_pass)
        member_pass.apply(paths)
        if member_pass.refused:
            refused = sorted(member_pass.refused)
            named = "; ".join(f"{os.path.relpath(p, repo_dir)}: {member_pass.refused[p]}" for p in refused)
            raise UnsafeRewriteError(
                f"the {spec.display_name} transform refused flag {flag_key!r}: a read through an accessor "
                f"declared with its member is not a read of that member alone ({named})",
                refused=refused,
                discarded=[],
                reasons=dict(member_pass.refused),
            )

    planned_accessors = accessors
    first_sites = ts_async_reads.plan(repo_dir, paths + sibling_readers, flag_key, accessors, language)
    # Spans and texts read now, off the customer's bytes: Gate 2 counts them as removable reads.
    const_marked = ts_async_reads.const_marks(first_sites)
    # A read that cannot be folded safely cannot stay while the others go: the
    # flag is refused, before anything is written.
    refused_reads = ts_async_reads.refusal(first_sites)
    if language == "python" and refused_reads is None:
        refused_reads = py_async_reads.refusal(
            py_async_reads.plan(
                repo_dir, paths + sibling_readers, flag_key,
                tuple(rule_synthesis.plain_name(a) for a in (*all_accessors, *negated_accessors)),
                dict(key_positions or {}),
            )
        )
    async_names = ts_async_reads.managed_accessors(first_sites)
    accessors = tuple(a for a in accessors if rule_synthesis.plain_name(a) not in async_names)

    # Resolve the test doubles that stub or verify this read, on the customer's
    # bytes and BEFORE everything below reads them: Mockito, MockK, Dart
    # mockito, ts-mockito and gomock take a real call, which the engine would
    # fold with every other read, leaving nothing to recognise. Kept or undone
    # after the engine, once it is known whether a real read was folded; see
    # :mod:`flag_cleanup.mock_stubs`. Before the entry and pinned-test reads
    # below, so neither describes a test this has already deleted.
    # Go: a catalog whose default is the branch about to go, read off the
    # customer's bytes before a pass edits a test beside it
    # (:mod:`flag_cleanup.go_defaults`).
    go_removed_default = None
    if language == "go":
        go_default = flag_default or registry_default(_registry_defaults(paths, language, flag_key, repo_dir))
        if go_default.literal == (spec.false_literal if treatment else spec.true_literal):
            go_removed_default = replace(go_default, siblings=go_default.siblings | known_flag_keys)
    deferred_doubles: dict[str, list[str]] = {}
    pins_left: dict[str, list[python_overrides.Left]] = {}
    # PHP's Pennant writes wait for the resolution: one test may spell the key
    # as a string and as a class, and is judged once, on both.
    if doubles is not None and mock_stubs.covers(language) and language != "php":
        stub_pass = mock_stubs.Prepass(
            language, flag_key, treatment, accessors, repo_dir=repo_dir if language in ("go", "python", "java", "kt") else None,
            pin_kept=bool(pin_kept) and language == "csharp",
        )
        stub_pass.removed_default = go_removed_default
        doubles.append(stub_pass)
        if language == "python":
            # A pin may name the key through a constant, so its file need not spell it.
            stub_pass.pin_keys = python_pin_keys.PinKeys(flag_key, repo_dir)
            known = {os.path.realpath(p) for p in paths}
            pinning = [p for p, _ in stub_pass.pin_keys.pin_files() if os.path.realpath(p) not in known]
            stub_pass.apply([*paths, *pinning])
            pins_left = python_overrides.left_in(repo_dir, treatment, stub_pass.originals, stub_pass.pin_keys)
        else:
            stub_pass.apply(paths)
        if language == "csharp":
            # Judged once the second pass, which knows the key's spellings
            # through other files' constants, has had its turn at these files.
            deferred_doubles = dict(stub_pass.unresolved)
        else:
            _refuse_unresolved_doubles(stub_pass.unresolved, spec.display_name, flag_key)

    # A `(bool, error)` read and its `if err != nil` check, rewritten to the
    # single-valued read the engine folds (see :mod:`flag_cleanup.go_two_value`).
    # Joins `doubles` before it writes, so a raise anywhere undoes it.
    if doubles is not None and language == "go":
        two_value = go_two_value.Prepass(language, flag_key, treatment, accessors, repo_dir=repo_dir)
        doubles.append(two_value)
        two_value.apply(paths)

    # A handle handed to a local closure that only forwards it to an accessor
    # is written as the accessor call it stands for, so the resolution below
    # reads it (see :mod:`flag_cleanup.go_handle_reads`). Same undo as above.
    if doubles is not None and language == "go":
        forwarded = go_handle_reads.Prepass(
            language, flag_key, treatment, accessors, repo_dir=repo_dir,
            names=go_handle_reads.declared_names(paths, flag_key),
        )
        doubles.append(forwarded)
        forwarded.apply(paths)

    # Computed here, off the CUSTOMER's bytes, before anything rewrites them.
    # It is the only reading of the tree that has to happen first: every prong
    # in `<base>_entries.toml` declines this shape, so it is still on disk
    # afterwards — but the fold has rewritten the code around it by then, and a
    # file the engine quarantines never reaches the post state at all. Cheap,
    # and bounded by the same candidate list the engine gets.
    untreated = spec.false_literal if treatment else spec.true_literal
    declined = contradicting.find_contradicting_entries(
        paths, language, flag_key, untreated, repo_dir
    )
    # The TypeScript family's answer to the same shape, read off the same
    # customer bytes for the same reason: the rules strip the pin, so after the
    # engine there is nothing left to find. See :mod:`flag_cleanup.ts_tests`.
    defaults = _registry_defaults(paths, language, flag_key, repo_dir)
    if flag_default is None:
        flag_default = registry_default(defaults)
    flag_default = replace(flag_default, siblings=flag_default.siblings | known_flag_keys)
    # A test's pin keyed by a constant (`ts_test_pins`), proven before the test
    # rules read the pins: they judge it as the literal pin it stands for, in
    # the test files holding one, which need not spell the key.
    test_pins: list = []
    if entries and language in _FLAG_MAP_LANGUAGES and ts_flag_maps.names():
        test_pins = ts_test_pins.entries(checkout_root(repo_dir), flag_key)
    ts_test_pins.proving(test_pins, flag_key)
    pin_paths = sorted({e.path for e in test_pins} - set(paths))
    shared_pins, fixtures = _shared_pin_imports([*paths, *pin_paths], language, flag_key, untreated, repo_dir)
    pinned_tests = _find_pinned_tests([*paths, *pin_paths], language, flag_key, untreated, flag_default, shared_pins)
    # The overrides a helper's parameter feeds, proven on the same bytes for
    # the same reason: no rule touches them, but the engine may still delete
    # one beside another flag's key. See :mod:`flag_cleanup.ts_param_pins`.
    parameter_pins = _find_parameter_pins(paths, language, flag_key)

    # A gate component is decided on the customer's bytes too, and its refusal
    # raised here, before the engine writes anything — the `false` treatment
    # cannot be unwrapped, and there is nothing to roll back yet. The test-
    # double pass above is undone by `transform_flag`, which catches this.
    gate_paths = _check_gates(paths, language, flag_key, gates, treatment)
    _check_object_reads(paths, language, flag_key, all_accessors, repo_dir, treatment)
    # After the object-read check, whose reason is more precise when both apply.
    if refused_reads is not None:
        reason, culprits = refused_reads
        raise UnsafeRewriteError(
            f"the {spec.display_name} transform refused flag {flag_key!r}: {reason}",
            refused=culprits,
            discarded=[],
        )
    # A table whose readers this run cannot all see keeps its entries: the pass
    # runs without the entry rules, and the files are reported as kept.
    # Defaults tables beside a flag map (`ts_defaults_tables`): proven before
    # the table holds are asked, which let a proven table's entry go.
    proven_defaults: list = []
    forced_entries: list = []
    if entries and language in _FLAG_MAP_LANGUAGES and ts_flag_maps.names():
        proven_defaults = ts_defaults_tables.proven(checkout_root(repo_dir), flag_key)
        if not treatment:
            # An entry forcing the flag off goes with a flag removed as off;
            # removed as on, `_refuse_map_writes` has refused it already.
            forced_entries = ts_forced_off.entries(checkout_root(repo_dir), flag_key)
        # A test's pin of the flag keyed by a constant goes like a literal one,
        # whichever value it pins (`ts_test_pins`); the test rules see it too.
        forced_entries += test_pins
        proven_defaults += forced_entries
    ts_defaults_tables.proving(proven_defaults, flag_key)
    table_holds = _table_holds(
        language, flag_key, repo_dir, entries,
        ts_table_keys_folding(all_accessors, gates, key_positions, negated_accessors),
    )
    if table_holds:
        entries = False
        # The entry rules do not run, so no proven entry goes either: its key
        # constant is still referenced, and must not be counted as removed.
        proven_defaults = []
        ts_defaults_tables.proving([], flag_key)
        ts_test_pins.proving([], flag_key)

    if not paths:
        # Every candidate was unreadable, so there is nothing to transform —
        # but this is emphatically NOT a no-match, and returning a bare empty
        # diff would report it as one. The files ride out on `unprocessable`,
        # which is what puts them in front of a human.
        return TransformOutcome(
            "", unprocessable=tuple(skipped), declined=declined
        )

    rules_file = RULES_DIR / f"{base}.toml"
    const_rules_file = RULES_DIR / f"{base}_const.toml"
    edges_file = RULES_DIR / f"{base}_edges.toml"
    if not rules_file.exists():
        raise FileNotFoundError(f"missing Piranha rules file: {rules_file}")

    # Flag-keyed ENTRY rules (registry lines, override properties, object-type
    # members) — the residue a read-anchored rule cannot see. Appended to the
    # base file; every rule in it is a seed, so order relative to the base file
    # is irrelevant. Absent for a language that has none.
    entries_rules_file = RULES_DIR / f"{base}_entries.toml" if entries else None
    # A defaults table's flag entry keyed by a constant (`[SWAP]: false`) is
    # deleted only where `ts_defaults_tables.proven` lets it through, by a
    # clone of `ts_defaults_template.toml` per proven table, appended to the
    # entry rules. Under `flag-maps` only: that accounting is what refuses
    # every other flag-keyed object.
    defaults_rules: tempfile.TemporaryDirectory | None = None
    if entries_rules_file is not None and proven_defaults:
        clones = ts_defaults_tables.rule_text(
            (RULES_DIR / "ts_defaults_template.toml").read_text(encoding="utf-8"),
            proven_defaults,
        )
        if clones:
            defaults_rules = tempfile.TemporaryDirectory(prefix="flag-cleanup-defaults-")
            combined = Path(defaults_rules.name) / entries_rules_file.name
            combined.write_text(entries_rules_file.read_text(encoding="utf-8") + "\n" + clones, encoding="utf-8")
            entries_rules_file = combined

    # A project's own accessors become extra rules, generated per run rather
    # than checked in: they depend on an input. Kotlin is excluded on purpose —
    # its rules match a sentinel, not a name, so its accessor support is in the
    # pre-pass below, which is the only part of this that can read a key.
    generated_rules: tempfile.TemporaryDirectory | None = None
    flag_maps = tuple(sorted(ts_flag_maps.names()))
    if (all_accessors or flag_maps or negated_accessors) and language != "kt":
        generated_rules = tempfile.TemporaryDirectory(prefix="flag-cleanup-rules-")
        # A negated accessor reaches the rules here and nowhere else: its
        # clones write the untreated literal (`rule_synthesis.negating`).
        with rule_synthesis.negating(negated_accessors):
            rules_file, const_rules_file = _write_generated_rules(
                Path(generated_rules.name), rules_file, const_rules_file,
                (*(a for a in all_accessors if a not in async_names), *negated_accessors),
                key_positions=key_positions, async_accessors=async_names, flag_maps=flag_maps,
            )
    # Read now: the generated file is deleted after the last engine call, and
    # the checks after it ask for these names too.
    read_methods = _seed_read_methods(rules_file, language)

    # `untreated` is `treated`'s complement — the literal spelling of the branch
    # this run is DELETING — and it exists for the `*_entries.toml` rules alone.
    # A flag-keyed entry whose value is that literal is the customer saying
    # "exercise the branch we are about to remove", which is evidence the
    # enclosing code is about to become dead rather than evidence the entry is
    # safe to strip; both entry prongs decline it and
    # `contradicting.find_contradicting_entries` reports it. See #3050 and the
    # header of any `rules/*_entries.toml`.
    substitutions = {
        # Through `rule_operand`, which leaves a key without a `.` unchanged.
        "stale_flag_name": rule_operand(flag_key),
        "treated": spec.true_literal if treatment else spec.false_literal,
        # `recv&.read` in a condition folds by treatment: see `ruby_accessors.toml`.
        "safe_nav_false_flag_name": "" if treatment else rule_operand(flag_key),
        "safe_nav_true_flag_name": rule_operand(flag_key) if treatment else "",
        "untreated": spec.false_literal if treatment else spec.true_literal,
        "known_flag_keys": render_known_flag_keys(
            known_flag_keys, flag_key, language, code_keys=code_keys
        ),
        # The marker rules of Python, the TS family, Java, Kotlin and Go; supplied
        # unconditionally, because a substitution no rule names costs nothing
        # and a rule whose hole is absent aborts the engine. See
        # `_inline_bound_reads`.
        "marker": (ts_fold.marker_for if language in ("ts", "tsx", "js") else marker_for)(flag_key),
    }
    # The sentinel rules of Java, C#, Go, Dart, PHP (Blade shares its rules), Ruby (ERB shares its rules),
    # Swift and the TS family name the hole
    # whether or not this run marks a wrapper call, and a hole no substitution
    # supplies aborts the engine. Kotlin's is supplied by its pre-pass, which
    # always exists.
    if language in _SPAN_ONLY_PREPASS:
        substitutions["sentinel"] = kotlin_sentinel.sentinel_for(flag_key)
    argument_flags = _load_argument_flags(base)

    # GATE 2 — computed BEFORE the pre-pass, for two reasons that both matter
    # only since Kotlin gained a key-const profile (#2671). It has to read the
    # CUSTOMER's bytes: after the pre-pass a Kotlin file holds sentinel-ified
    # callees, and judging that text would ask the gate about source the
    # customer never wrote. And its verdict has to reach the pre-pass, because
    # for Kotlin the FOLD is the pre-pass's doing — sentinel-ifying a call is
    # what makes `kt.toml` match it — so a gate consulted afterwards could not
    # withhold anything. Every other language has no pre-pass, so the file bytes
    # here are identical either way and moving this changes nothing for them.
    # Gate 2 asks of the same accessors the const rules are cloned for, the
    # negated ones included: a negated read of `K` is a read its complemented
    # clone removes, not a mention that keeps `K` declared. Under
    # `rule_synthesis.negating`, so the dead-branch reasoning
    # (`key_const._dead_blocks`) sets aside the block a negated read's fold
    # deletes, which is the one the OTHER treatment would. Kotlin refused a
    # negated read above.
    gate_accessors = (*accessors, *rule_synthesis.encode_positions(negated_accessors, key_positions))
    with rule_synthesis.negating(negated_accessors):
        with_const, without_const = _partition_by_const_safety(
            paths, language, flag_key, gate_accessors, repo_dir=repo_dir, treatment=treatment, marked=const_marked
        )

    # CROSS-FILE KEY CONSTANTS -- also before the pre-pass, which has to see
    # the declaring files this re-admits. Gate 2 above withholds every
    # declaring file another file could read; the resolution can only WIDEN
    # that, by proving every mention in the repository is a read the reader
    # rules remove. See :mod:`flag_cleanup.cross_file_keys`.
    (
        resolution,
        reader_paths,
        reader_const,
        regained,
        with_const,
        without_const,
    ) = _resolve_cross_file(
        repo_dir,
        language,
        flag_key,
        accessors,
        paths + sibling_readers,
        with_const,
        without_const,
        treatment=treatment,
        negated=xconst_negated,
    )

    # A shared helper pinning the removed value goes with the tests that can reach the read,
    # decided by a closed proof (:mod:`flag_cleanup.go_reach`). Before the constants are
    # judged: the pin was a mention that kept a declaration, and a pass that removes it
    # changes which files may lose theirs.
    if doubles is not None and language == "go" and go_setters.declared():
        early_texts = _reader_key_texts(resolution, paths)
        if early_texts:
            reach_pass = go_reach.Prepass(
                language, flag_key, treatment, accessors, key_texts=early_texts, repo_dir=repo_dir
            )
            doubles.append(reach_pass)
            reach_pass.apply(sorted(early_texts))
            if reach_pass.removals:
                with rule_synthesis.negating(negated_accessors):
                    with_const, without_const = _partition_by_const_safety(
                        paths, language, flag_key, gate_accessors, repo_dir=repo_dir,
                        treatment=treatment, marked=const_marked,
                    )
                (resolution, reader_paths, reader_const, regained, with_const, without_const) = _resolve_cross_file(
                    repo_dir, language, flag_key, accessors, paths + sibling_readers,
                    with_const, without_const, treatment=treatment, negated=xconst_negated,
                )

    # A Pennant test that sets the flag, by the key or through a feature class or
    # a constant of another file (`Feature::deactivate(Voucher::class);`), which
    # the resolution has just named. The resolution is then made again: each
    # such line was a mention keeping the declaration.
    pennant_texts: dict[str, frozenset[str]] = {}
    # First Pennant's route middleware naming the flag, which goes when the flag
    # is served true and is listed when it stays.
    gate_texts = _resolved_keys(_reader_key_texts(resolution, paths + sibling_readers)) if language == "php" else {}
    if treatment and doubles is not None and language == "php" and "active" in accessors:
        gated = list(dict.fromkeys(paths + sibling_readers))
        gate_pass = php_route_gates.Prepass(
            language, flag_key, treatment, accessors, key_texts=_reader_key_texts(resolution, gated)
        )
        doubles.append(gate_pass)
        gate_pass.apply(gated)
        if gate_pass.originals:
            with rule_synthesis.negating(negated_accessors):
                with_const, without_const = _partition_by_const_safety(
                    paths, language, flag_key, gate_accessors, repo_dir=repo_dir,
                    treatment=treatment, marked=const_marked,
                )
            (resolution, reader_paths, reader_const, regained, with_const, without_const) = _resolve_cross_file(
                repo_dir, language, flag_key, accessors, paths + sibling_readers,
                with_const, without_const, treatment=treatment, negated=xconst_negated,
            )
    if doubles is not None and language == "php":
        pennant_texts = _reader_key_texts(resolution, paths)
        resolved_without = False  # the resolution saw lines gone that are back
        gates_left = php_route_gates.staying(
            repo_dir, flag_key, gate_texts, {}, php_route_gates.feature_classes(resolution)
        )
        while True:
            write_pass = mock_stubs.Prepass(
                language, flag_key, treatment, accessors, key_texts=pennant_texts, pin_kept=bool(pin_kept)
            )
            doubles.append(write_pass)
            with php_pennant_tests.gated(bool(gates_left.gates or gates_left.unread)):
                write_pass.apply(paths)
            if not write_pass.removals and not resolved_without:
                break
            # None of these describes a test this has just deleted.
            declined = contradicting.find_contradicting_entries(paths, language, flag_key, untreated, repo_dir)
            with rule_synthesis.negating(negated_accessors):
                with_const, without_const = _partition_by_const_safety(
                    paths, language, flag_key, gate_accessors, repo_dir=repo_dir,
                    treatment=treatment, marked=const_marked,
                )
            (resolution, reader_paths, reader_const, regained, with_const, without_const) = _resolve_cross_file(
                repo_dir, language, flag_key, accessors, paths + sibling_readers,
                with_const, without_const, treatment=treatment, negated=xconst_negated,
            )
            if pin_kept or not mock_stubs.pennant_lines(_kept_value_stubs_taken([write_pass], (mock_stubs.STUB,), "php")):
                break
            # A mention no fold can reach already says how the question asked
            # after the engine (:mod:`flag_cleanup.php_surviving_reads`) ends.
            pin_kept = php_surviving_reads.certain(repo_dir, flag_key, resolution) or ""
            if not pin_kept:
                break
            write_pass.restore_all()
            doubles.pop()
            resolved_without = True
    judged_gates = (
        php_route_gates.staying(repo_dir, flag_key, gate_texts, {}, php_route_gates.feature_classes(resolution))
        if language == "php" else php_route_gates.Staying()
    )
    if language == "php":
        # A mock taking the real call that is still there would be folded into
        # `true->willReturn(true)`.
        reader_texts = _reader_key_texts(resolution, paths)
        left_mocks = {
            path: mock_stubs.php_mocks_left(
                Path(path).read_text(encoding="utf-8", errors="replace"), flag_key,
                (*accessors, *negated_accessors), reader_texts.get(path, frozenset()),
            )
            for path in paths
        }
        _refuse_unresolved_doubles({p: texts for p, texts in left_mocks.items() if texts}, spec.display_name, flag_key)

    # A test that replaces the module declaring a key constant (`vi.mock` with
    # a factory) reads another key under it: folding the read as this flag's
    # may change what that test exercises. The flag is removed anyway and each
    # such test is listed for review, its mock left as it is. Read on the
    # customer's bytes, before the engine writes.
    key_mock_rows: tuple[tuple[str, str, str], ...] = ()
    if language in ("ts", "tsx", "js") and resolution.declarations:
        from flag_cleanup import ts_key_mocks

        key_mock_rows = tuple(
            ts_key_mocks.listed(
                repo_dir, {d.module for d in resolution.declarations}, resolution=resolution, accessors=accessors
            )
        )

    # The lines of a barrel that re-export a key constant by name
    # (`export { X } from "./x"`), which `cross_file_ts` lets the run remove
    # with the constant. Planned on the customer's bytes, removed after the
    # engine has deleted (or kept) the declaration.
    barrel_hops: list[ts_barrels.Hop] = []
    barrel_declared: set[tuple[str, str]] = set()
    if language in ("ts", "tsx", "js"):
        from flag_cleanup import cross_file_ts

        barrel_declared = {
            (d.module, d.name)
            for d in resolution.declarations
            if d.kind == cross_file_keys.CONSTANT
        }
        if barrel_declared:
            barrel_hops = ts_barrels.plan(
                paths + sibling_readers,
                barrel_declared,
                _barrel_resolver(repo_dir),
                lambda f, spec: cross_file_ts.package_outside(f, spec, repo_dir),
            )

    # A declaration a mention elsewhere keeps says nothing about the reads
    # beside it, which are reads of the flag like any other, unless the
    # constant may hold something else by then.
    # Only for a file no other file's mention keeps: one that does keeps its
    # reads too, and the run reports that mention as the reason.
    any_kept = (
        {
            p: key_const_kept.KEPT_ELSEWHERE
            if (resolution is not None and _is_blocked(resolution, p)) or _refused_at(resolution, p)
            else key_const_kept.fold_refusal(p, language, flag_key, accessors, repo_dir)
            for p in without_const
        }
        if language in _FOLDS_ANY_KEPT_CONSTANT
        else {}
    )
    kept_declarations = [
        p for p in without_const
        if (
            language in _FOLDS_KEPT_CONSTANTS
            and _const_safe_at(p, Path(p).read_text(encoding="utf-8"), language, flag_key, accessors)
        )
        # A trait's constant, kept because the classes using the trait are
        # named or read elsewhere: PHP cannot assign a constant, so the
        # trait's own reads are reads of the flag whatever keeps it.
        or (
            language == "php"
            and cross_file_php.only_in_traits(Path(p).read_text(encoding="utf-8"), flag_key)
            and _const_safe_at(p, Path(p).read_text(encoding="utf-8"), language, flag_key, accessors)
        )
        # A mention in a branch the fold keeps (Go, TypeScript, JavaScript, C#,
        # whose key constants are all `const`): the declaration stays with it,
        # and the reads beside it are reads like any other. Asked of Gate 2's
        # accessors, the negated ones included, as Gate 2 asks. A C# file the
        # cross-file resolution keeps (another file's mention, the owner taken
        # whole) keeps its reads too, as `any_kept` says of the other languages.
        or (
            language in ("go", "ts", "tsx", "js", "csharp")
            and not (language == "csharp" and (_is_blocked(resolution, p) or _refused_at(resolution, p)))
            and _kept_branch_safe(p, language, flag_key, gate_accessors, treatment, negated_accessors)
        )
        or (p in any_kept and any_kept[p] is None)
    ]
    if kept_declarations and language == "python":
        # Only a declaration the resolution kept for mentions that spell its
        # name, of a constant no file writes (`Profile.constant_writes`).
        folding = resolution.kept_reads_fold if resolution is not None else frozenset()
        kept_declarations = [
            p for p in kept_declarations
            if str(Path(p).resolve()) in folding or (p in any_kept and any_kept[p] is None)
        ]
    elif kept_declarations and _rewrites_constants(repo_dir, language):
        kept_declarations = []
    with rule_synthesis.negating(xconst_negated), cross_file_keys.steady_indexes(language):
        with_const, kept_declarations, reader_const = own_file_keys.placed(
            with_const, kept_declarations, reader_const, language, flag_key,
            (*accessors, *xconst_negated), keep_constants,
        )
    without_const = [p for p in without_const if p not in kept_declarations]
    # Said once the rewrite stands: what folded, and what a later pass removed.
    kept_before = (
        {p: Path(p).read_text(encoding="utf-8") for p in kept_declarations}
        if language in _FOLDS_ANY_KEPT_CONSTANT or language in ("swift", "php", "csharp")
        else {}
    )
    # Withheld whole with a flag read left in it: said by name, and a run that
    # then rewrites nothing is refused with it (`_refuse_held_reads`).
    withheld_reads: dict[str, str] = {}
    for p in without_const:
        message = key_const_kept.withheld_message(p, language, flag_key, accessors, any_kept.get(p))
        if message is not None:
            logger.warning("%s", message)
            withheld_reads[p] = message

    # An attribute gate is decided here, after the resolution, because a
    # constant may name its key. Its refusal comes before the engine writes
    # anything, as a gate component's does.
    gate_deleted: list = []
    attribute_gates = _check_attribute_gates(
        sorted({*paths, *reader_paths}), language, flag_key, all_accessors, resolution, treatment,
        key_positions=key_positions, delete_when_off=language == "csharp" and not treatment and doubles is not None,
    )
    if attribute_gates and language == "csharp" and not treatment:
        # The flag stays off: the code under the gate can never run. Deleted
        # on a closed proof, or the flag is refused by name
        # (:mod:`flag_cleanup.cs_gate_delete`).
        from flag_cleanup import cs_gate_delete, cs_gate_tests

        try:
            gate_plan = cs_gate_delete.prove(repo_dir, attribute_gates, flag_key, frozenset(all_accessors))
        except cs_gate_delete.Refused as refused:
            logger.warning("refusing to transform for flag %r: %s (%s)", flag_key, refused.path, refused.reason)
            raise UnsafeRewriteError(
                f"a gated declaration on flag {flag_key!r} cannot be deleted: {refused.path} ({refused.reason})",
                refused=[refused.path],
                discarded=[],
                reasons={refused.path: refused.reason},
            ) from refused

        def _reflections() -> None:
            reflected = cs_gate_tests.reflections_left(repo_dir, attribute_gates, all_accessors, flag_key)
            if reflected:
                reasons = {
                    site.rsplit(":", 1)[0]: "reflects on an attribute gate the removal deletes, which it may assert is there"
                    for site in reflected
                }
                raise UnsafeRewriteError(
                    f"an attribute gate on flag {flag_key!r} is reflected on: " + "; ".join(reflected),
                    refused=sorted(reasons),
                    discarded=[],
                    reasons=reasons,
                )

        gate_pass, gate_deleted = cs_gate_delete.apply(
            gate_plan, repo_dir, flag_key, tuple(accessors), attribute_gates, between=_reflections
        )
        doubles.append(gate_pass)
        gone = {str(Path(p).resolve()) for p in gate_plan.files}
        # Every list a later pass or the engine opens files from. A gate that
        # spells the key as a literal puts its file in one of the engine's
        # own, and the engine aborts over a file that is gone.
        paths, reader_paths, with_const, without_const, kept_declarations = (
            [p for p in listed if str(Path(p).resolve()) not in gone]
            for listed in (paths, reader_paths, with_const, without_const, kept_declarations)
        )
        attribute_gates = {}
    if attribute_gates and language == "csharp":
        # Code that reflects on a gate it deletes may assert it is there: the
        # test-double pass has already taken a test whose only subject it is
        # (:mod:`flag_cleanup.cs_gate_tests`); any other refuses the flag.
        from flag_cleanup import cs_gate_tests

        reflected = cs_gate_tests.reflections_left(repo_dir, attribute_gates, all_accessors, flag_key)
        if reflected:
            reasons = {
                site.rsplit(":", 1)[0]: "reflects on an attribute gate the removal deletes, which it may assert is there"
                for site in reflected
            }
            logger.warning(
                "refusing to transform for flag %r: %s", flag_key,
                "; ".join(f"{site} (reflects on an attribute gate the removal deletes)" for site in reflected),
            )
            raise UnsafeRewriteError(
                f"an attribute gate on flag {flag_key!r} is reflected on: " + "; ".join(reflected),
                refused=sorted(reasons),
                discarded=[],
                reasons=reasons,
            )

    # A stub may name the key through a constant of another file, and only
    # the resolution can say that one does. Without this the fold reaches it.
    key_texts = _reader_key_texts(resolution, paths)
    if doubles is not None and key_texts and mock_stubs.covers(language) and language != "php":
        stub_pass = mock_stubs.Prepass(
            language, flag_key, treatment, accessors, key_texts=key_texts,
            repo_dir=repo_dir if language in ("go", "python", "java", "kt") else None,
            pin_kept=bool(pin_kept) and language == "csharp",
        )
        stub_pass.removed_default = go_removed_default
        doubles.append(stub_pass)
        stub_pass.apply(sorted(key_texts))
        deferred_doubles = {p: v for p, v in deferred_doubles.items() if p not in key_texts}
        deferred_doubles.update(stub_pass.unresolved)
    if doubles is not None and language == "python":
        # A patch of the accessor whose reach is one module reading only this
        # flag is a pin of it: decided like one, before the engine
        # (:mod:`flag_cleanup.python_accessor_patches`).
        accessor_pass = python_accessor_patches.Prepass(
            language, flag_key, treatment, accessors, key_texts=key_texts or {}, repo_dir=repo_dir
        )
        doubles.append(accessor_pass)
        accessor_pass.apply([])
    _refuse_unresolved_doubles(deferred_doubles, spec.display_name, flag_key)
    if doubles is not None and language == "csharp" and treatment:
        # A test whose loose double answers the read by default ran the
        # removed `false` branch: it goes, like one stubbing `false`
        # (:mod:`flag_cleanup.cs_loose_defaults`). Kept or undone with the
        # other test-double passes, once it is known a read was folded.
        loose_pass = mock_stubs.Prepass(language, flag_key, treatment, accessors)
        earlier = list(doubles)
        doubles.append(loose_pass)
        cs_loose_defaults.apply(loose_pass, repo_dir, paths, flag_key, tuple(accessors), key_texts or {}, earlier)
    #: C#: the Moq setups a `VerifyAll()` may check, for the pull request to list.
    verified_setups: list[tuple[str, str, int, str, str]] = []
    if doubles is not None and language == "csharp" and accessors:
        # A verification of a call of the accessor with ANY key counts the read
        # the fold deletes: deleted when no other call of it is left anywhere,
        # refused when one is (:mod:`flag_cleanup.cs_matcher_verifications`).
        # Kept or undone with the other test-double passes.
        from flag_cleanup import cs_matcher_verifications

        matcher_pass = mock_stubs.Prepass(language, flag_key, treatment, accessors)
        doubles.append(matcher_pass)
        undecided = cs_matcher_verifications.apply(
            matcher_pass, repo_dir, flag_key, tuple(accessors), key_texts or {}, verified_setups
        )
        if undecided:
            raise UnsafeRewriteError(
                f"the {spec.display_name} transform refused flag {flag_key!r}: a test verifies a call of the flag "
                "accessor with any key, which may count the read this removal deletes; resolve it by hand ("
                + "; ".join(f"{path}: {'; '.join(texts)}" for path, texts in sorted(undecided.items()))
                + ")",
                refused=sorted(undecided),
                discarded=[],
            )

    if doubles is not None and key_texts and language == "go":
        two_value = go_two_value.Prepass(language, flag_key, treatment, accessors, key_texts=key_texts, repo_dir=repo_dir)
        doubles.append(two_value)
        two_value.apply(sorted(key_texts))

    # A read's receiver and arguments that do work, kept as `_ = <expr>` on the
    # lines before its statement, since the fold drops them (see
    # :mod:`flag_cleanup.go_read_effects`). Last of the pre-passes, so it sees
    # the reads the engine will, the two-value pass's included.
    if doubles is not None and language == "go":
        effects = go_read_effects.Prepass(
            language, flag_key, treatment, accessors, key_texts=key_texts or {}, repo_dir=repo_dir,
            names=go_handle_reads.declared_names(paths, flag_key),
        )
        doubles.append(effects)
        effects.apply(sorted({*paths, *(key_texts or {})}))

    # Each TypeScript-family file's line width, for the engine's joins (see
    # :func:`_print_width_facts`), off the customer's bytes: nothing below has
    # marked a file yet. And, beside it, whether the file's JSX compiles to
    # the automatic runtime (:func:`_jsx_runtime_facts`).
    # A Python or Dart file's width goes the same way (see
    # :mod:`flag_cleanup.line_width`).
    ts_facts = (
        _ts_file_facts(sorted({*paths, *reader_paths}), repo_dir)
        if language in ("ts", "tsx", "js")
        else _formatter_width_facts(sorted({*paths, *reader_paths}), language, repo_dir)
    )
    # A Python file's async adapters that provably are the library's
    # (:mod:`flag_cleanup.py_adapters`): only there does an awaited
    # `sync_to_async(f)(...)` or `to_thread(f, ...)` fold as a read of `f`.
    if language == "python":
        for path, found in py_adapters.file_facts(sorted({*paths, *reader_paths})).items():
            ts_facts = {**ts_facts, path: [*ts_facts.get(path, []), *found]}
    # A Blade view: what the project's own `Blade::directive`s compile to, read
    # from their registrations (:mod:`flag_cleanup.blade_directives`), so the
    # engine and the gate can each decide a use of one inside a folded
    # conditional instead of leaving the view untouched.
    blade_registrations = blade_directives.registrations(repo_dir) if language == "blade" else {}
    if blade_registrations:
        ts_facts = {
            **ts_facts,
            **blade_directives.facts(sorted({*paths, *reader_paths}), blade_registrations),
        }

    # THE KOTLIN PRE-PASS — besides the test-double pass, the only thing in
    # this tool that edits the customer's files before the engine does. It
    # marks the calls the rules are allowed to rewrite, because Kotlin rules
    # cannot read a string literal and so cannot tell one flag's guard from
    # another's. Everything it writes is undone below on every path: it owns
    # the whole responsibility, which is why the restore is
    # driven from `prepass.originals` rather than from the engine's summaries
    # (those carry the pre-pass's text as their "before", and writing THAT
    # back would leave a sentinel on disk).
    # A Kotlin reader of a constant declared in another file is folded by the
    # pre-pass like any other read: it marks each call whose first argument is
    # one of the texts the resolution proved names this flag's key there.
    proven = _proven_readers(resolution, paths + sibling_readers)
    # The stranded-binding pass counts a comment as a use of an import. For a
    # key constant these readers import, that would keep an import naming a
    # declaration the run may delete, and refuse the flag over prose.
    unused.blind_prose(_key_constant_locals(resolution, language))

    # KEYLESS WRAPPERS -- a member whose whole body is a read this run folds,
    # inlined at every call site the file itself proves is bound to it. On
    # the customer's bytes (less the test-double pass's deletions), and before
    # the pre-pass, which is what marks the proven calls. See
    # :mod:`flag_cleanup.wrapper_inline`.
    wrappers = wrapper_inline.WrapperPlan()
    if inline_wrappers and wrapper_inline.profile(language) is not None:
        wrappers = _plan_wrappers(
            repo_dir, language, flag_key, treatment, accessors, paths + sibling_readers, resolution,
            [*with_const, *kept_declarations], without_const, reader_paths, reader_const, doubles,
            promise_reads=_promise_reads(
                repo_dir, paths, flag_key, planned_accessors, language, async_names, first_sites, doubles
            ),
            managed=async_names if language in ("ts", "tsx", "js") else frozenset(),
        )
        # A call-site file that neither holds the key nor reads its constant
        # is in no engine group yet; the marks are its only reads.
        grouped = set(with_const) | set(without_const) | set(kept_declarations) | set(reader_paths)
        without_const = without_const + [p for p in wrappers.spans if p not in grouped]

    # The managed accessors' un-awaited reads, judged on the bytes the engine
    # will get (the double pass above may have edited them). A read decided to
    # stay is not marked, so no rule reaches it.
    # Kept apart from `wrappers.spans`, which feeds the wrapper counts and
    # reports: these marks are not wrappers, and exist only to be consumed.
    read_marks: dict[str, list] = {}
    # A NEGATED read is folded by its complemented clone and nothing else, so
    # it is decided like any accessor's read, by every polarity-blind rule
    # of `ts_async_reads` (a Promise in a condition is always truthy, a
    # returned read keeps its type), and only one decided to become the bare
    # literal may fold: anything else refuses the flag.
    if language in ("ts", "tsx", "js") and negated_accessors:
        negated_sites = ts_async_reads.plan(
            repo_dir,
            [*paths, *sibling_readers, *reader_paths],
            flag_key,
            rule_synthesis.encode_positions(negated_accessors, key_positions),
            language,
            optional_builtins=False,
        )
        unfoldable = [site for site in negated_sites if site.decision != ts_async_reads.LITERAL]
        if unfoldable:
            first = unfoldable[0]
            raise UnsafeRewriteError(
                f"the {spec.display_name} transform refused flag {flag_key!r}: an un-awaited read of the "
                f"negated accessor {first.accessor} that may not become a literal: "
                f"{first.why or 'its result may be a Promise'} ({len(unfoldable)} such read"
                f"{'s' if len(unfoldable) != 1 else ''})",
                refused=sorted({site.path for site in unfoldable}),
                discarded=[],
            )
    if language in ("ts", "tsx", "js") and (
        async_names or reader_paths or any(isinstance(v, str) for v in (key_positions or {}).values())
    ):
        read_sites = ts_async_reads.plan(
            repo_dir, [*paths, *sibling_readers, *reader_paths], flag_key, planned_accessors, language
        )
        # A reader file the cross-file path rewrites was not known when the
        # managed set was fixed. A read there that must not fold, of an
        # accessor not already managed, would be folded with no decision made.
        # A reader file was not known when the managed set was fixed.
        later = ts_async_reads.refusal(read_sites)
        late = ts_async_reads.managed_accessors(read_sites) - async_names
        if later is not None or late:
            reason, culprits = later or (
                f"an un-awaited read of {', '.join(sorted(late))} whose result may be a Promise, "
                "in a file that reads the key through a constant declared elsewhere",
                sorted({site.path for site in read_sites if site.accessor in late}),
            )
            raise UnsafeRewriteError(
                f"the {spec.display_name} transform refused flag {flag_key!r}: {reason}",
                refused=culprits,
                discarded=[],
            )
        read_sites = _gated_const_reads(
            read_sites, const_marked, with_const, flag_key, spec.display_name, kept_declarations
        )
        for site_path in dict.fromkeys(site.path for site in read_sites):
            found = ts_async_reads.marks(read_sites, async_names, site_path)
            if found:
                read_marks[site_path] = found
        grouped = set(with_const) | set(without_const) | set(kept_declarations) | set(reader_paths)
        without_const = without_const + [p for p in read_marks if p not in grouped and p not in wrappers.spans]

    # A file whose only reads were declared member reads holds no key any
    # more, only the marker: it is in no engine group yet.
    if member_pass is not None:
        grouped = set(with_const) | set(without_const) | set(kept_declarations) | set(reader_paths)
        without_const = without_const + [
            p for p in paths if os.path.abspath(p) in member_pass.edited and p not in grouped
        ]

    # A test, support or setup file that drives the client a read goes through
    # (a spy, a write, a module mock, any non-read use of the client's module)
    # asserts what the read used to return: refused before the engine writes,
    # after every other pre-engine refusal of a read, whose reasons are more precise.
    # See :mod:`flag_cleanup.ts_driven_clients`.
    if language in ("ts", "tsx", "js"):
        _refuse_driven_clients(
            repo_dir, spec, flag_key, planned_accessors, [*paths, *sibling_readers, *reader_paths], resolution,
            frozenset(w.name for w in wrappers.wrappers), treatment, listed=driven_key_mocks,
        )

    # C# only, last of the passes that edit before the engine: an arm of a
    # conditional on the flag that has no type of its own is marked, and gets
    # the conditional's type below if the fold keeps it. See
    # :mod:`flag_cleanup.cs_typeless_arms`.
    typeless_arms = cs_typeless_arms.current()
    if language == "csharp":
        typeless_arms.mark(
            [*with_const, *without_const, *reader_paths],
            (flag_key, *accessors, *read_methods), wrappers.spans, doubles or (),
        )

    # Java's ``null`` arms, at the same point: :mod:`flag_cleanup.java_null_arms`.
    null_arms = java_null_arms.current()
    if language == "java":
        null_arms.mark(
            [*with_const, *without_const, *reader_paths],
            (
                flag_key, *sorted(code_keys), *accessors, *_seed_read_methods(rules_file, language),
                *sorted({w.name for w in wrappers.wrappers}),
            ),
            wrappers.spans, read_marks,
        )

    # A COMPOSER DEPENDENCY (a `vendor/` beside a `composer.json`) is never
    # rewritten: `composer install` puts it back, and a team that commits
    # `vendor/` would get a dependency edited in its pull request. It stays a
    # candidate up to here because the resolution needs it: a key constant or
    # enum case declared in a dependency is still read by the application, and
    # those reads fold while the declaration stays where it is.
    with_const = [p for p in with_const if not cross_file_php.vendored(Path(p).resolve())]
    without_const = [p for p in without_const if not cross_file_php.vendored(Path(p).resolve())]
    reader_paths = [p for p in reader_paths if not cross_file_php.vendored(Path(p).resolve())]

    prepass = _sentinel_prepass(
        language,
        flag_key,
        accessors,
        const_key_paths=frozenset(with_const),
        external_keys=own_file_keys.marked_texts(
            with_const, language, flag_key, accessors, _external_keys(language, resolution, proven)
        ),
        wrapper_spans={
            p: (*wrappers.spans.get(p, ()), *read_marks.get(p, ()))
            for p in dict.fromkeys([*wrappers.spans, *read_marks])
        },
    )
    if prepass is not None:
        substitutions["sentinel"] = prepass.sentinel
        try:
            # A sibling caller of a keyless wrapper (a `.tsx` caller of a `.ts`
            # wrapper; see `candidate_files`) is marked like any other. Every
            # other pre-engine pass still skips it: it holds no key.
            prepass.apply(paths + [p for p in sibling_readers if p in wrappers.spans or p in read_marks])
        except ValueError as exc:
            # Two marks cover the same bytes: a read's whole call holds a call
            # the wrapper pass also marked. Nothing can be folded safely there.
            prepass.restore_all()
            raise UnsafeRewriteError(
                f"a flag read and a keyless-wrapper call overlap in "
                f"{prepass.failed_path or 'a file'}, so the {spec.display_name} "
                f"pre-pass refused flag {flag_key!r}: {exc}",
                refused=[prepass.failed_path] if prepass.failed_path else [],
                discarded=sorted(set(prepass.originals) - {prepass.failed_path}),
            ) from exc
        except kotlin_sentinel.SentinelCollisionError as exc:
            # "This file must not be transformed", and it can fire after earlier
            # files were already marked — so the undo runs before the refusal
            # propagates. Reported as a refusal rather than as an empty diff: it
            # is a shape the customer has to act on, and a silent `no-changes`
            # would repeat forever.
            prepass.restore_all()
            logger.warning("refusing to transform for flag %r: %s", flag_key, exc)
            raise UnsafeRewriteError(
                f"the {spec.display_name} pre-pass refused this transform for flag "
                f"{flag_key!r}: {exc}",
                # The one file the customer has to act on — NOT every candidate.
                # Falling back to the whole path list named files with no read
                # of the flag in them whenever the FIRST file was the one that
                # raised, which is the common case.
                refused=[prepass.failed_path] if prepass.failed_path else [],
                discarded=sorted(set(prepass.originals) - {prepass.failed_path}),
            ) from exc

    # `flag-maps` through a constant of another file: the same accounting as
    # above, which the key's text alone could not show (a reader never holds it).
    # A defaults-table entry is deleted on a proof that leans on this check
    # (`ts_defaults_tables`): a run deleting one makes it whatever its reads.
    if (
        not map_accounting
        and ts_flag_maps.names()
        and language in _FLAG_MAP_LANGUAGES
        and (ts_flag_maps.has_cross_file_read(resolution.readers) or (entries_rules_file is not None and proven_defaults))
    ):
        map_accounting = True
        _refuse_map_writes(spec, repo_dir, flag_key, treatment)

    with rule_synthesis.negating(xconst_negated):
        reader_rules = _reader_rules(
            spec, flag_key, rules_file, (*accessors, *xconst_negated), resolution, reader_paths, reader_const,
            reader_entries=forced_entries if entries_rules_file is not None and proven_defaults else [],
        )

    # `Owner.NAME` read in the file that declares NAME (:mod:`own_file_keys`).
    if language == "python":
        own_file_keys.warn_python_attributes(
            [*with_const, *without_const, *kept_declarations], flag_key, accessors
        )
    with rule_synthesis.negating(xconst_negated), cross_file_keys.steady_indexes(language):
        own_rules = own_file_keys.rules_by_path(
            [*with_const, *kept_declarations, *reader_const], language, flag_key,
            (*accessors, *xconst_negated), RULES_DIR,
        )

    run_groups = partial(
        _execute_groups,
        own_rules=own_rules,
        kept_declarations=kept_declarations,
        reader_rules=reader_rules,
        language=language,
        piranha_language=piranha_language,
        rules_file=rules_file,
        const_rules_file=const_rules_file,
        edges_file=edges_file,
        entries_rules_file=entries_rules_file,
        substitutions=substitutions,
        argument_flags=argument_flags,
        flag_key=flag_key,
        repo_dir=repo_dir,
        file_facts=ts_facts,
    )

    unprocessable: list[str] = list(skipped)
    withheld_views: dict[str, str] = {}
    withheld_reasons: dict[str, str] = {}
    #: The files the engine could not parse, left untouched; reported with the
    #: reason ``unparseable`` (see ``_UNPARSEABLE_REASON``).
    unparseable: list[str] = []
    summaries: list = []
    # What the engine is actually handed. `paths` can be wider: the snapshot
    # also covers files that only mention a key constant, and a file that is
    # neither a proven reader nor holds the key gives every rule nothing to do.
    engine_paths = with_const + without_const + kept_declarations + list(reader_paths)
    # Python and PHP: each function a removed branch may decide something about
    # (its only `yield`, a `global`) is marked while the engine runs, so what is
    # left of it can be told from every other. See :mod:`flag_cleanup.scope_kinds`.
    scoped = _mark_scopes(engine_paths, language)
    # Ruby: a local of the flag that a method hands out by name (`binding`,
    # `eval`) is one the engine must not delete. See
    # :mod:`flag_cleanup.ruby_held_locals`.
    held_locals: dict[str, tuple[str, ruby_held_locals.Held]] = {}
    held_reasons: dict[str, str] = {}
    folded = False
    try:
        if language == "ruby":
            _hold_ruby_locals(
                [path for path in engine_paths if path not in unheld],
                resolution,
                (flag_key, *sorted(code_keys)),
                substitutions["sentinel"],
                held_locals,
            )
        try:
            run_groups(
                with_const=with_const,
                without_const=without_const,
                reader_paths=reader_paths,
                collected=summaries,
            )
        except PiranhaTransformError as abort:
            # Gate 2 made this run the engine TWICE, which quietly falsified the
            # "nothing was written" contract this function and PiranhaTransformError
            # both advertise: the first group's rewrites are already on disk when the
            # second group panics, and the Gate 1 rollback below is never reached.
            # `orchestrate` happens to survive that (its snapshot undo is
            # unconditional), but a caller that believes the documented contract — the
            # M4 archive-on-merge mode, a direct CLI use — would carry one flag's
            # half-applied deletions into the next flag's pull request.
            #
            # Restoring the ENGINE's writes only, deliberately: that puts the files
            # back into the state the retry below needs (sentinel-ified, if this
            # language has a pre-pass), and the pre-pass owns its own undo either way.
            _restore(summaries)
            try:
                # Gate 2's accessors and reading of them, for the same decision.
                with rule_synthesis.negating(negated_accessors):
                    summaries, quarantined = _quarantine_and_retry(
                        engine_paths, language, flag_key, run_groups, gate_accessors,
                        repo_dir=repo_dir,
                        reader_paths=reader_paths,
                        regained=regained,
                        proven=proven,
                        blocked=resolution.blocked,
                        treatment=treatment,
                        kept_declarations=kept_declarations,
                    )
                # Extend, never rebind: the pre-flight skips above are already in
                # here, and `_quarantine_and_retry` only ever knows about the files
                # it was given.
                unprocessable.extend(quarantined)
                unparseable.extend(quarantined)
            except BaseException:
                if prepass is not None:
                    prepass.restore_all()
                raise
            if len(quarantined) == len(engine_paths) - len(kept_declarations):
                # Nothing survived, so there is no partial removal to offer and no
                # reason to soften the failure: report it exactly as before.
                if prepass is not None:
                    prepass.restore_all()
                raise abort
            logger.warning(
                "the transform engine could not process %d file(s) while removing "
                "%r, and they were left untouched: %s. The remaining file(s) were "
                "still cleaned, and the pull request says so — this is usually a "
                "source file newer than the engine's bundled grammar",
                len(unprocessable),
                flag_key,
                ", ".join(unprocessable),
            )

        # A template the engine read and declined -- its view met an `@else` it
        # cannot attribute, or would not reconstruct -- comes back unchanged with
        # a `skipped_reason`. It still reads the flag, so it is listed with the
        # files the engine could not process rather than passing as a no-match.
        # Only a file that names the key as a whole word: the candidate scan is a
        # substring match, and a view that only says `signupEnabled` is not one
        # the flag's removal left behind. A view that reads the flag through a
        # keyless wrapper holds the pre-pass's marker instead of the key.
        whole_key = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(flag_key)}(?![A-Za-z0-9_-])")
        for summary in summaries:
            reason = getattr(summary, "skipped_reason", None)
            if (
                reason
                and summary.path not in unprocessable
                and (
                    whole_key.search(summary.original_content or "")
                    or (prepass is not None and prepass.survived(summary.path, summary.original_content or ""))
                )
            ):
                logger.warning(
                    "the transform engine left %s untouched while removing %r: %s",
                    summary.path,
                    flag_key,
                    reason,
                )
                if _grammar_of(summary.path, language) in _TEMPLATE_VIEW_GRAMMARS:
                    if reason.startswith(_END_OF_RUN_WITHHOLD_PREFIXES):
                        # The engine read this view, rewrote it, and could not
                        # give back a template that renders the same: a refusal
                        # with its reason, never `no-changes`.
                        withheld_views[summary.path] = (
                            f"the transform engine withheld this template: {reason}"
                        )
                        continue
                    # Withheld at read time: the caveat path, with the reason.
                    withheld_reasons[summary.path] = reason
                    unparseable.append(summary.path)
                unprocessable.append(summary.path)

        # Read BEFORE any text pass or the pre-pass rebase: both replace a
        # changed summary with a `Rewrite`, and only the engine's summary
        # carries the rule name each edit came from. Inside this statement
        # rather than after it because the Python pass below replaces
        # summaries with `Rewrite`s of its own, and the entries its rounds
        # report have to be accumulated as they are produced. The dead loops
        # and unreachable statements the engine deleted are read the same way,
        # for the same reason.
        entries, entry_paths = _flag_keyed_entries(summaries, repo_dir)
        engine_stranded = list(_engine_stranded(summaries, language, repo_dir))
        engine_assertions = list(_engine_assertions(summaries, repo_dir))
        engine_inlined = _engine_inlined(summaries)
        engine_folded_calls = _engine_folded_calls(summaries)
        engine_bound_reads: dict[str, set[str]] = {
            path: set(names) for path, names in _engine_bound_reads(summaries).items()
        }
        engine_dead_inits = _engine_dead_initializers(summaries, language)
        engine_bindings = _engine_bindings(summaries, repo_dir)

        # Python and the TypeScript family. Resolve a local the fold left bound
        # to a literal and hand the result back to the engine, so the literal
        # is created inside the cascade where the edges apply. See
        # `_inline_bound_reads` (#3029) and :mod:`flag_cleanup.ts_fold`.
        inline = _BOUND_LITERAL_INLINERS.get(language)
        if inline is not None:
            summaries, entries, entry_paths = _inline_bound_reads(
                summaries,
                inline=inline,
                language=language,
                run_groups=run_groups,
                with_const=with_const,
                marker=substitutions["marker"],
                repo_dir=repo_dir,
                entries=entries,
                entry_paths=entry_paths,
                dead_loops=engine_stranded,
                assertions=engine_assertions,
                bound_reads=engine_bound_reads,
                inline_across=_BOUND_ACROSS_FILES.get(language)
                and partial(
                    _BOUND_ACROSS_FILES[language],
                    language=language,
                    marker=substitutions["marker"],
                    in_run=lambda p: _grammar_of(p, language) == language,
                ),
            )

        # A member the fold reduced to one value, inlined at its proven
        # callers through a second engine pass and deleted at close-out with
        # the keyless wrappers. See :mod:`flag_cleanup.constant_inline`.
        if inline_wrappers:
            summaries = _inline_constant_members(
                summaries,
                language=language,
                plan=wrappers,
                paths=paths + sibling_readers,
                run_groups=run_groups,
                rules_file=RULES_DIR / f"{base}.toml",
                flag_key=flag_key,
                repo_dir=repo_dir,
                assertions=engine_assertions,
            )
        # Inside this statement: whatever goes wrong, the calls leave the disk.
        summaries, held_reasons = _release_ruby_locals(summaries, held_locals)
        folded = True
    finally:
        if not folded:
            # Newest first: each pass read its file as the one before left it.
            _restore(summaries)
            for path, (source, _held) in held_locals.items():
                Path(path).write_text(source, encoding="utf-8", newline="")
            for path, (source, _marked) in scoped.items():
                Path(path).write_text(source, encoding="utf-8", newline="")
            if prepass is not None:
                prepass.restore_all()
        # Every engine invocation — the first pass, the quarantine retry, and
        # each round of the Python marker pass — happens inside this
        # statement, and nothing after it reads a rule file. `raise abort`
        # above runs this on its way out.
        if generated_rules is not None:
            generated_rules.cleanup()

    summaries, scope_reasons = _restore_scopes(summaries, scoped, language)

    # Swap the engine's sentinel-ified "before" for what the customer actually
    # had, and pull in any file the pre-pass marked that the engine returned no
    # summary for — that file is still sitting on disk with a sentinel in it,
    # and it has to reach the refusal path below rather than be left there.
    if prepass is not None:
        summaries = prepass.rebase(summaries)

    # The C# arms marked before the engine: each kept one is given the type
    # its conditional had, and nothing after this sees a mark.
    if language == "csharp":
        summaries = typeless_arms.settle(summaries, Rewrite)
        entries, engine_stranded, engine_assertions, engine_folded_calls, engine_bindings = typeless_arms.unmarked(
            (entries, engine_stranded, engine_assertions, engine_folded_calls, engine_bindings)
        )

    if language == "java":
        summaries = null_arms.settle(summaries, Rewrite)
        entries, engine_stranded, engine_assertions, engine_folded_calls, engine_bindings = null_arms.unmarked(
            (entries, engine_stranded, engine_assertions, engine_folded_calls, engine_bindings)
        )

    # Keep the test-double edits only if the engine folded a real read, then
    # give the summaries the customer's bytes as their "before". Asked BEFORE
    # that rebase: the engine's own "before" already holds the edits, so a
    # deleted stub is not mistaken for a fold.
    # Every accessor the run folds counts, a managed one's too: its reads
    # become ``Promise.resolve(<literal>)``, which is a fold as much as a
    # literal is.
    # A gate attribute or decorator this run deletes below is a read it folds
    # too, though no engine summary shows it yet.
    summaries, test_doubles = _settle_test_doubles(
        summaries, doubles, language, planned_accessors, repo_dir, unprocessable,
        read_elsewhere or bool(attribute_gates),
    )
    # Go table rows decided by a registry default that is the removed branch:
    # the deleted ones are reported like the TypeScript family's deleted tests,
    # the unset ones that stayed with the registry entry they relied on.
    default_rows = tuple((p, t) for p, k, t in test_doubles if k == mock_stubs.DEFAULT_ROW)
    relied_rows = tuple((p, ts_tests.REMOVED_DEFAULT, t) for p, k, t in test_doubles if k == mock_stubs.RELIED_ON_DEFAULT)
    test_doubles = tuple(
        row for row in test_doubles if row[1] not in (mock_stubs.DEFAULT_ROW, mock_stubs.RELIED_ON_DEFAULT)
    )
    # Listed under their own heading: each checked a flag read this removal folded.
    engine_guards = tuple(row for row in engine_assertions if row[1] == CONSTANT_GUARD)
    test_doubles = test_doubles + tuple(row for row in engine_assertions if row[1] != CONSTANT_GUARD)

    # PHP only, and BEFORE the whitespace tidy rather than beside the Python
    # fold below — that ordering is the point. Promoting a mid-chain `elseif`
    # leaves `} ` at end of line, the same artefact TypeScript's
    # `delete_else_if_false` produces, and the tidy is what removes it. Running
    # after would ship the space.
    if language == "php":
        summaries = _fold_php_literals(summaries)

    # The import a proven Kotlin reader bound the constant's name with names a
    # declaration this run deletes once its last read is folded. BEFORE the
    # whitespace tidy and Gate 1, like every other text pass.
    if language == "kt":
        summaries = _drop_stranded_key_imports(summaries, resolution)

    # A Swift `let x = false ? f(...).filter { … } : []` the engine left
    # standing: `[]` is given the type `f` declares. See
    # :mod:`flag_cleanup.swift_empty_ternary`.
    typed_ternaries: dict[str, frozenset[tuple[str, str]]] = {}
    if language == "swift":
        summaries, typed_ternaries = swift_empty_ternary.rewrite(summaries, repo_dir)

    # A Kotlin flag no read names: its enum entry and the `when` arms that
    # name it go, when every mention is provably one of those. See
    # :mod:`flag_cleanup.kt_unread_entries`.
    never_read_rows: tuple[tuple[str, str, str], ...] = ()
    if language == "kt":
        summaries, resolution, never_read_rows = _remove_never_read_entries(summaries, resolution, repo_dir)

    # The from-import a proven Python reader bound a key constant with, once
    # its folds leave nothing reading it. Deleting it would also stop its module
    # loading, so it is rewritten to keep the load -- see
    # :func:`cross_file_python.rewrite_stranded_imports`. Whether or not the
    # declaration goes: the post-transform check below refuses a reader still
    # importing the constant. Before the stranded-binding pass, which would
    # otherwise only mark the old statement.
    if language == "python":
        summaries = _rewrite_python_key_imports(summaries, resolution, repo_dir)

    # The import a proven Dart reader read a key constant through, once its
    # folds strand it: `dart analyze` fails on an unused import and on a
    # `show` naming a declaration this run deleted. See
    # :func:`cross_file_dart.rewrite_stranded_imports`.
    if language == "dart":
        summaries = _rewrite_dart_key_imports(summaries, resolution, repo_dir)

    # Replace each configured gate on this flag with the children it rendered.
    # Before the whitespace tidy and the stranded-binding pass: the gate's own
    # import is stranded by this edit, and that pass is what removes it.
    summaries = _unwrap_gates(summaries, gate_paths, language, flag_key, gates, repo_dir)
    summaries = [*summaries, *gate_deleted]
    summaries = _delete_attribute_gates(
        summaries, attribute_gates, flag_key, all_accessors, language, key_positions=key_positions
    )
    # The gates that take a boolean, which only the fold above can settle.
    summaries = _unwrap_boolean_gates(summaries, language, gates, repo_dir)

    # Tidy whitespace this transform stranded mid-line, BEFORE Gate 1 judges the
    # result and before the diff is built — the customer must be shown, and the
    # gate must validate, the exact bytes that stay on disk. Writing back is not
    # optional for the same reason: the PR path commits from the working tree.
    summaries = _tidy_trailing_whitespace(summaries, language)

    # The mid-line double space a single-line ENTRY deletion leaves (the
    # engine swallows the comma, not the space before the entry). Scoped to
    # the files the entry rules touched; see `_collapse_entry_double_spaces`.
    summaries = _collapse_entry_double_spaces(summaries, language, entry_paths)

    # `;`-separated object types: deleting the FIRST member leaves `{ ;`, which
    # parses clean — TS1131 to tsc, invisible to Gate 1. (A middle or last
    # member would leave `;;`, but the engine's own syntax check refuses that
    # edit before it reaches here.) See `strip_dangling_type_separators`.
    summaries = _strip_type_separators(summaries, language, entry_paths)

    # The stray `\r` a whole-line deletion leaves in a CRLF file. LAST of the
    # entry tidies on purpose — the `;`-separated object type only reaches the
    # `\r\r\n` shape once the pass above has cut its dangling `;`. See
    # `_collapse_carriage_returns`.
    summaries = _collapse_carriage_returns(summaries, language, entry_paths)

    # Strip each override a helper's parameter feeds, with the parameter and
    # its arguments. Before the restore below, which must judge the file
    # without them, and before the test deletion, which only runs on a file
    # this transform changed.
    summaries, parameter_entries = _strip_parameter_pins(
        summaries, parameter_pins, language, flag_key, repo_dir
    )

    # The override entries no rule can prove are about flags: `{ 'k': flag }`,
    # with `flag` a parameter or local provably bound to a boolean. After the
    # parameter pins, which prove more of the same shape (they rewrite the
    # calls too), so this sees only what they left; before the restore below,
    # so a test file still naming the key as data is put back with these
    # deletions undone too. See :mod:`flag_cleanup.ts_bound_overrides`.
    summaries, bound_entries, unread_bindings, unread_parameters, bound_constructors = _delete_bound_entries(
        summaries,
        [p for p in paths if p not in unprocessable],
        language,
        flag_key,
        repo_dir,
    )

    # Put back a test file the rewrite left still naming the key as data: its
    # overrides drive code that still reads the flag, so stripping them (and
    # deleting its tests) breaks it. Before the test deletion below, which
    # must not run on such a file, and before the stranded passes.
    summaries, kept = _restore_tests_using_key_as_data(
        summaries, language, flag_key, repo_dir
    )
    restored = {path for path, _reason in kept}
    # A file written back whole did not lose its deleted tests or stubs, so
    # the report must not say it did.
    test_doubles = tuple(row for row in test_doubles if row[0] not in restored)
    entries = tuple(entries) + tuple(
        entry
        for entry in parameter_entries + bound_entries
        if entry[0] not in restored
    )
    unread_bindings = tuple(b for b in unread_bindings if b[0] not in restored)
    pinned_tests = {
        path: tests
        for path, tests in pinned_tests.items()
        if os.path.relpath(path, repo_dir) not in restored
    }

    # Delete the tests whose subject is the branch the fold removed. Before the
    # stranded-statement and stranded-binding passes, because a deleted test
    # can be the last user of an import, and that pass is what removes it.
    off_branch_rows: list[tuple[str, str, str]] = []
    identical_found: list[tuple[str, str, str]] = []
    read_folded = read_elsewhere or _folded_a_ts_read(summaries, language, flag_key)
    holders = _key_constant_names(resolution, summaries, (flag_key,)) if ts_tests.covers(language) else frozenset()
    # A fixture that only hands tests their pin reads nothing.
    reading = [p for p in paths if p not in fixtures]
    read_left = read_folded and _ts_read_left(reading, summaries, language, flag_key, holders)
    before_deletion = summaries
    summaries, deleted_tests, branch_test_reasons = _delete_pinned_tests(
        summaries, language, pinned_tests, repo_dir, flag_key, reported=off_branch_rows,
        folded=read_folded and not read_left,
        # Only a comment still names the flag: its unchanged test files are
        # not edited, but the tests chosen in them are named.
        named_only=read_left and not _ts_read_left(paths, summaries, language, flag_key, holders, code_only=True),
        identical=identical_found,
    )
    deleted_tests = tuple(deleted_tests) + default_rows
    # Two tests the run left identical once it took the flag's value out of
    # one, and not deleted for it (neither, or both, gave it the removed
    # branch's value, or a stored snapshot keeps the twin): named, not
    # edited. See `ts_branch_tests.StrippedTest`.
    identical_rows = tuple(identical_found) + tuple(off_branch_rows)
    # Ruby, PHP and Swift: a test whose only assertions the fold made ones
    # that can only fail tested the removed state, and goes whole. Before the
    # stranded passes for the same reason as above.
    summaries, removed_state_rows = _delete_removed_state_tests(summaries, language, repo_dir, flag_key)
    # What still uses the name of a test that went, whichever pass took it.
    # Before the stranded passes, which take what only that used.
    deleted_name_reasons: dict[str, str] = {}
    if language in ("python", "ruby"):
        summaries, renamed_rows, deleted_name_reasons = _settle_deleted_test_names(summaries, language, repo_dir)
        test_doubles = test_doubles + renamed_rows
    # Drop the flag's condition from the titles of the tests that survive
    # because they test the KEPT branch: "renders X when the k flag is on"
    # describes a condition that no longer exists. After the deletion, which
    # identifies its tests by title. See `ts_tests.rename_kept_titles`.
    summaries, renamed_tests = _rename_kept_titles(
        summaries, language, flag_key, spec.true_literal if treatment else spec.false_literal, repo_dir,
        premises={
            path: titles for path, tests in pinned_tests.items()
            if (titles := ts_branch_tests.premise_titles(tests))
        },
        # As the deletion: a test file the run left alone is judged once the
        # run has folded a read of the flag and none is left.
        folded=read_folded and not read_left,
        trimmed={
            path: titles for path, tests in pinned_tests.items()
            if (titles := ts_branch_tests.trimmed_titles(tests))
        },
        flag_default=flag_default,
    )

    # The parameters the bound-entry deletions left unread, where no call can
    # still pass one. After the test deletion, because the test about the
    # removed branch is usually the one caller that did; before the stranded
    # passes, because a dropped parameter's type can be an import's last use.
    summaries, unread_bindings, dropped_parameters = _drop_unread_parameters(
        summaries, language, unread_bindings, unread_parameters, repo_dir
    )
    # A helper parameter every call now passes `{}` to, where the test the
    # deletion took was the last other use (`setFlags(FLAGS_ON)` beside
    # `createWrapper(url, FLAGS_ON)`). Inside the engine loop the deleted
    # test still held it. Before the stranded passes, which take the `const`.
    summaries = _drop_emptied_helpers_after_deletion(before_deletion, summaries, language, repo_dir)

    # Delete what the fold stranded, for the same reason and in the same window:
    # Gate 1 must judge, and the customer must see, the bytes that stay on disk.
    # Before Gate 1 specifically — in Java these statements are the difference
    # between a branch that compiles and one that does not, which is what this
    # used to refuse over.
    # Python only, before the stranded passes so the imports and constants the
    # collapsed statements read are offered to them: a function the fold left
    # returning one literal on every path is reduced to that return, when every
    # statement it drops is provably inert.
    collapsed_functions: tuple[tuple[str, str, str], ...] = ()
    if language == "python":
        summaries, collapsed_functions = _collapse_python_constant_functions(summaries, repo_dir)

    # The Riverpod overrides of the flag the fold left answering nobody. Before
    # the stranded passes, which take the imports this frees.
    dropped_overrides: tuple[tuple[str, int, int, str], ...] = ()
    if language == "dart":
        summaries, dropped_overrides = _settle_dart_overrides(
            summaries, [p for p in paths if p not in unprocessable], accessors, negated_accessors,
            resolution, repo_dir, treatment,
        )

    summaries, stranded = _remove_stranded_statements(summaries, language, repo_dir)
    stranded = tuple(engine_stranded) + stranded

    # Delete the imports and locals the fold stranded, in the same window and
    # for the same reason: Gate 1 must judge, and the customer must see, the
    # bytes that stay on disk. In Go both shapes are compile errors, so this is
    # the difference between a branch that builds and one that does not.
    summaries, bindings = _remove_stranded_bindings(summaries, language, repo_dir)
    bindings = engine_bindings + bindings + collapsed_functions

    # A discarded call the customer declared side-effect free is deleted,
    # and what it alone read is offered to the stranded-binding pass again.
    # After that pass, because its own discards are among the candidates.
    # So is a discarded call to one of the read-only framework hooks the
    # Action knows (`useParams<…>();`), on its own audit rather than theirs;
    # its package's load goes with it once nothing else in the file uses it.
    summaries, declared_calls, released = _delete_declared_calls(summaries, language, repo_dir)
    if declared_calls:
        with inert_load.releasing(released):
            summaries, called_bindings = _remove_stranded_bindings(summaries, language, repo_dir)
        bindings = bindings + declared_calls + called_bindings

    # Python only, and the same window again: the fallback for a file whose
    # marker the engine did not consume. The binding is inlined with the bare
    # literal, which no engine pass will fold, so a condition it exposes stays
    # standing and the residue gate refuses the file rather than shipping it
    # half-done.
    if language == "python":
        summaries = _inline_python_literals(summaries)

    # Delete each keyless wrapper nothing calls any more, and its interface
    # member. Before the stranded-method pass below, which removes the imports
    # and private helpers the deletion strands.
    summaries, wrapper_rows = wrapper_inline.close_out(
        wrappers, repo_dir, summaries, unprocessable, Rewrite, treatment=treatment
    )
    # A wrapper's test doubles were resolved on the strength of proof
    # alone. If close-out kept a wrapper proof called complete, those edits
    # describe a member that stays: refuse the flag rather than ship them.
    _refuse_wrappers_kept_at_close_out(wrappers, wrapper_rows, doubles, summaries, language, flag_key)

    # What a complete C# family left behind: the empty interface, the
    # member-less classes, their registrations and the constructor parameters
    # that still take the interface. One transaction per family; a proof that
    # fails keeps all of it and is reported, never refused. Before the
    # stranded-method pass, which removes what these deletions strand, and
    # before Gate 1, which judges every file this rewrites.
    family_names: frozenset[str] = frozenset()
    if language == "csharp":
        # A helper's parameter of a completed gate interface the fold left
        # unread goes first, with every caller's argument, so what passed the
        # argument (a field, a constructor parameter) is judged unread below.
        summaries, method_rows = _remove_unread_method_parameters(summaries, wrappers, wrapper_rows, repo_dir)
        bindings = bindings + method_rows
        # A static helper the fold and that removal left doing nothing but
        # forwarding one call on a parameter: each call makes that call
        # directly and the helper goes, or it is reported. Before the
        # residue, which then judges the callers as they are.
        summaries, forwarder_rows = forwarder_csharp.inline(
            summaries,
            repo_dir,
            Rewrite,
            engine=lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir),
        )
        bindings = bindings + forwarder_rows
        summaries, residue_rows, family_names = csharp_residue.remove(
            wrappers,
            wrapper_rows,
            summaries,
            repo_dir,
            Rewrite,
            engine=lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir),
            flag_key=flag_key,
        )
        wrapper_rows = wrapper_rows + residue_rows
        _refuse_memo_classes_kept(wrappers, wrapper_rows, doubles, summaries, flag_key)
        # What the kept tests still say about a gate this run removed: a
        # `[Theory]` the row cut left with one row becomes a `[Fact]`, a name
        # holding the kept state loses it, and the rest is reported. After
        # the residue pass, whose deletions it must not judge, and before
        # Gate 1, which judges what it writes.
        summaries, kept_test_rows = cs_kept_tests.review(
            wrappers,
            wrapper_rows,
            summaries,
            test_doubles,
            treatment,
            repo_dir,
            Rewrite,
            engine=typeless_arms.around(
                lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir), summaries
            ),
        )
        test_doubles = test_doubles + kept_test_rows
        # A parameter or positional record property the fold left passed one
        # literal at every call: the literal goes to its reads, it goes from
        # every declaration and call, and a test passing or reading the
        # removed value goes. After the kept-test review, whose `[Theory]`
        # rewrite leaves the literal its rows passed, and before Gate 1.
        summaries, constant_rows, constant_tests = constant_args_csharp.remove(
            summaries,
            repo_dir,
            Rewrite,
            engine=typeless_arms.around(
                lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir), summaries
            ),
        )
        bindings = bindings + constant_rows
        test_doubles = test_doubles + constant_tests
        # A method that literal, or the fold, left returning one `bool`
        # literal: every call becomes the literal, and it goes. After the
        # parameter removal above, which is what usually reduces it.
        summaries, constant_method_rows, constant_method_tests = constant_method_csharp.inline(
            summaries,
            repo_dir,
            Rewrite,
            engine=typeless_arms.around(
                lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir), summaries
            ),
        )
        bindings = bindings + constant_method_rows
        test_doubles = test_doubles + constant_method_tests
        # A filter, middleware or pipeline behaviour these passes left only
        # calling the next step goes, with its registrations and attributes.
        # After every pass that can reduce one, and before Gate 1.
        summaries, passthrough_rows = passthrough_csharp.remove(
            summaries,
            repo_dir,
            Rewrite,
            engine=lambda paths, rules: _execute_ctor_param_rules(paths, language, rules, repo_dir),
        )
        bindings = bindings + passthrough_rows
    # A Laravel Pennant feature class named by the key, every read of which
    # was proven and folded: its file goes. Before the split below, which
    # keeps a deleted file away from the passes that rewrite what is on disk.
    if language == "php":
        route_gates = php_route_gates.staying(
            repo_dir, flag_key, gate_texts, {str(Path(s.path).resolve()): s.content for s in summaries},
            php_route_gates.feature_classes(resolution),
        )
        resolution = php_route_gates.keep_classes(resolution, route_gates)
        summaries, feature_rows, feature_kept = _delete_feature_classes(
            summaries, resolution, reader_paths, unprocessable, repo_dir
        )
        bindings = bindings + feature_rows
        if feature_kept:
            resolution = replace(resolution, refusals=resolution.refusals + feature_kept)
        resolution = php_route_gates.name_gates(resolution, judged_gates, route_gates)
    # A JVM test class whose last test went. Before the stranded-method pass,
    # which owns the imports this strands.
    summaries, emptied_tests = jvm_emptied_tests.remove(summaries, language, repo_dir, Rewrite)
    test_doubles = test_doubles + emptied_tests
    # A `describe` whose last test went, and a test file with no test left.
    summaries, emptied_suites = ts_emptied_tests.remove(summaries, language, repo_dir, Rewrite)
    test_doubles = test_doubles + emptied_suites
    # A wait for the flags to load in a function this run took the last flag
    # read out of: the guard goes, and a gate component it leaves rendering
    # only its children goes with its files, unwrapped wherever it is used.
    # After the stranded passes, which take the folded read's binding and a
    # discard the customer declared inert, and before the split below, since
    # it deletes files; the stranded-method pass after it takes the imports
    # its deletions strand. See :mod:`flag_cleanup.ts_readiness_gates`.
    deleted_before = {s.path for s in summaries if file_deletion.deleted(s)}
    summaries, readiness_rows = ts_readiness_gates.remove(
        summaries,
        language,
        flag_key,
        repo_dir,
        Rewrite,
        engine=_marked_element_engine(
            language,
            repo_dir,
            {os.path.abspath(s.path): s.original_content for s in summaries},
        ),
        in_run=lambda p: _grammar_of(p, language) == language,
        resolve_wrappers=inline_wrappers,
    )
    bindings = bindings + readiness_rows
    # Its files' paths: what another pass says about one of them (an import
    # kept bare, a test renamed) describes a file no longer in the change.
    readiness_gone = {
        os.path.relpath(s.path, repo_dir)
        for s in summaries
        if file_deletion.deleted(s) and s.path not in deleted_before
    }
    # The passes below parse and rewrite what is on disk: a file this run
    # deleted is not handed to them (one that wrote back the empty text it
    # was given would re-create the file), and rejoins the rest for Gate 1
    # and the diff. See :mod:`flag_cleanup.file_deletion`.
    summaries, deleted_files = file_deletion.split(summaries)

    # Private methods the fold stranded, still before Gate 1. A second call
    # into the same pass rather than a new one: deleting a method can strand an
    # import, and that pass owns imports.
    summaries, method_bindings = _remove_stranded_bindings(
        summaries, language, repo_dir, include_methods=True
    )
    bindings = bindings + method_bindings

    # A Go function the fold emptied goes with its calls, when every one of
    # them is proven (:mod:`flag_cleanup.go_emptied`). What the calls alone
    # read is stranded in turn, so the binding pass runs once more.
    # A dot import the load pass cannot settle refuses at Gate 1 below.
    load_doubts: dict[str, str] = {}
    if language == "go":
        # A handle deleted although its constructor does more than build it
        # is named (:mod:`flag_cleanup.go_handles`).
        bindings = bindings + tuple(go_handles.deleted_with_effects(summaries, flag_key, repo_dir))
        summaries, emptied = go_emptied.remove(summaries, repo_dir, Rewrite)
        if emptied:
            summaries, more_bindings = _remove_stranded_bindings(
                summaries, language, repo_dir, include_methods=True
            )
            bindings = bindings + emptied + more_bindings
        # An import of a checkout package the passes above deleted comes back
        # blank when loading that package may do work (`init`, a `var` set by
        # a call): the program must still load it (:mod:`flag_cleanup.go_load_effects`).
        summaries, loads, load_doubts = go_load_effects.restore(summaries, repo_dir, Rewrite)
        # Not deleted after all: the row naming the import as removed goes.
        restored = {(path, text.split('"')[1]) for path, _kind, text in loads}
        bindings = tuple(
            b for b in bindings
            if not (b[1] == "import" and b[2].count('"') == 2 and (b[0], b[2].split('"')[1]) in restored)
        ) + loads

    # The labels the fold and the passes above left with nothing to jump to
    # them, which the customer's lint rejects (and Go's compiler).
    if language in _TS_GRAMMARS or language == "go":
        summaries = _remove_orphans(summaries, language)

    # C# primary-constructor parameters the fold left unread: CS9113, an error
    # under TreatWarningsAsErrors — see `primary_constructor`. After the method
    # pass, because a deleted private helper can be what last read the
    # parameter. The TypeScript family's counterpart: a `private` or `#` member
    # the fold left unread is TS6133/TS6138 under `noUnusedLocals` — see
    # `ts_unread_members`. After the method pass for the same reason.
    unread_constructor = _unread_constructor_rows(summaries, language, repo_dir)
    # Remove the constructor parameters among them whose every caller can be
    # proven, with each caller's argument; the rest stay reported. Still before
    # Gate 1, which must judge the callers this rewrites too.
    summaries, unread_constructor, removed_constructor = (
        _remove_unread_constructor_parameters(summaries, language, unread_constructor, repo_dir)
    )
    # An argument deleted at the end of a line strands the space before it,
    # and these passes all run after the first tidy.
    summaries = _tidy_trailing_whitespace(summaries, language)
    # A statement deleted from between two blank lines leaves both.
    summaries = _collapse_blank_runs(summaries, language)
    # Go: a statement deleted from (or a line without a comment put into) a
    # run of trailing comments leaves the rest in the old column, which
    # `gofmt -l` lists (:mod:`flag_cleanup.go_comment_columns`).
    if language == "go":
        summaries = _realign_go_comment_columns(summaries)
    # A `const` left unread is deleted by the stranded-binding pass above like
    # any other local; only what is still on disk is reported as unread.
    on_disk = {os.path.relpath(s.path, repo_dir): s.content for s in summaries}
    unread_bindings = tuple(
        b for b in unread_bindings if b[2] in on_disk.get(b[0], b[2])
    )
    # A constructor parameter whose last read was a deleted override is named
    # once: as an unread binding, with its cause, while it stays; not at all
    # once the pass above removed it. Matched by class and parameter, since
    # the binding's text alone can belong to another function in the file.
    removed = {(path, label) for path, kind, label in removed_constructor if kind == "removed parameter"}
    gone = {(path, text) for path, text, owner in bound_constructors if (path, owner) in removed}
    unread_bindings = tuple(b for b in unread_bindings if (b[0], b[2]) not in gone)
    bound = {(path, owner) for path, _, owner in bound_constructors}
    unread_constructor = tuple(
        row
        for row in unread_constructor
        if row[1] != "unread constructor parameter" or (row[0], row[2]) not in bound
    )
    bindings = bindings + unread_constructor + removed_constructor
    bindings = bindings + dropped_parameters + unread_bindings
    bindings = bindings + renamed_tests + relied_rows + identical_rows
    # One row per mock, whichever check found it: the same file and module,
    # or the same file and line (a computed specifier each spells its way).
    seen_mocks: set[tuple[str, str]] = set()
    for row in (*key_mock_rows, *driven_key_mocks):
        if row[1] == mock_stubs.OTHER_FLAGS_TEST:
            keys = {(row[0], row[1])}  # one per test, whatever else it is listed for
        else:
            keys = {(row[0], "module " + row[2].module), (row[0], f"line {row[2].line}")}
        if keys.isdisjoint(seen_mocks):
            bindings = bindings + (row,)
        seen_mocks |= keys
    # A Go setter of the removed value that stays steers a read this run
    # folded: it no longer has an effect (:func:`flag_cleanup.go_setters.inert`).
    bindings = bindings + tuple(
        (os.path.relpath(path, repo_dir), mock_stubs.INERT_OVERRIDE, text) for path, text in go_setters.inert()
    )
    # A registry entry whose default was the branch the fold removed: every
    # test that left the flag unset ran that branch, and now runs the kept
    # one. The deletion above takes those whose titles say so; the pull
    # request warns about the rest. See `ts_tests.REMOVED_DEFAULT`.
    bindings = bindings + tuple(
        (path, ts_tests.REMOVED_DEFAULT, row.entry)
        for path, row in defaults
        if flag_default.literal == untreated and row.literal == untreated
    )

    # The literals this run left equal to what the callee would use anyway:
    # override literals the entry deletions emptied (`flags={{}}`) and values
    # the fold wrote (`{ enabled: true }`). One the callee's declaration proves
    # a no-op is left out; an emptied one that stays is reported. Last, so
    # they read the bytes that stay on disk.
    # What the checkout's mocks allow, per callee, for both passes below.
    mocks: dict = {}
    summaries = _drop_literal_hook_dependencies(summaries, language, repo_dir)
    # An effect the fold left with nothing to run goes, and the hook's import
    # with it when that was its last use.
    before_effects = summaries
    summaries, effect_rows = _remove_emptied_effects(summaries, language, repo_dir)
    if effect_rows:
        summaries, effect_bindings = _remove_stranded_bindings(summaries, language, repo_dir)
        summaries, kept = _keep_effects_whose_import_stays(before_effects, summaries, language, repo_dir)
        effect_rows = tuple(r for r in effect_rows if r[0] not in kept)
        effect_bindings = tuple(b for b in effect_bindings if b[0] not in kept)
        summaries = _collapse_blank_runs(summaries, language)
        bindings = bindings + effect_rows + effect_bindings
    summaries, emptied_rows, dropped_options = _drop_default_arguments(
        summaries, language, flag_key, repo_dir, mocks
    )
    bindings = bindings + emptied_rows
    # An option a value the fold wrote was just left out of, when no call
    # sets it any more: gone from the declaration, its default written at
    # each read. See :mod:`flag_cleanup.ts_unused_options`.
    summaries, option_rows = _remove_unused_options(
        summaries,
        flag_key,
        repo_dir,
        dropped_options,
        taken=_taken_by_family(language, flag_key, repo_dir, accessors, inline_wrappers),
        language=language,
        mocks=mocks,
    )
    bindings = bindings + option_rows

    # A Featureflip test provider the entry deletions left serving nothing,
    # around a tree that provably never reaches a Featureflip module, is
    # replaced by what it wrapped; its import is then stranded like any
    # other. Its emptied `flags={{}}` is no longer there to report.
    summaries, provider_rows = _unwrap_test_providers(summaries, language, flag_key, repo_dir)
    if provider_rows:
        # Its emptied `flags={{}}`, reported or dropped, went with it.
        tags = {
            (path, match.group(0))
            for path, _kind, text in provider_rows
            if (match := re.match(r"<[\w$.]+", text)) is not None
        }
        bindings = tuple(
            b
            for b in bindings
            if not (
                b[1] in ("emptied override", "dropped default argument")
                and (match := re.match(r"<[\w$.]+(?=[\s>/])", b[2])) is not None
                and (b[0], match.group(0)) in tags
            )
        )
        summaries, provider_bindings = _remove_stranded_bindings(summaries, language, repo_dir)
        summaries = _collapse_blank_runs(summaries, language)
        bindings = bindings + provider_rows + provider_bindings

    # What a kept test still says about the removed branch: a negative
    # assertion only that branch could contradict, and a title describing it.
    # Report only, read off the bytes that stay.
    bindings = bindings + _test_scaffolding(summaries, language, flag_key, deleted_tests, renamed_tests, repo_dir)

    # The comments left describing nothing but what this run removed: the
    # flag, or a C# family type it deleted. Last of the edits, so it judges
    # the bytes that stay on disk; before Gate 1, which judges its output too.
    cut_rows: dict[str, set[str]] = {}
    # A TypeScript key constant the run deleted is a removed name too: a
    # comment that says nothing but it described a declaration that is gone.
    # Only in the files that could reach that declaration: the name is not
    # unique, and another module's `FLAG_KEY` is still there.
    deleted_constants = (
        ts_key_survivors.deleted_names(
            [s for s in summaries if s.original_content != s.content],
            repo_dir,
            flag_key,
            lambda p: _grammar_of(p, language),
            file_deletion.deleted,
        )
        if language in ("ts", "tsx", "js")
        else {}
    )
    # TypeScript family: position decides, so a comment directly above code
    # this run deleted goes whole BEFORE any pass rewords comments. A cut there
    # would leave the comment no longer standing as it was, and the rule below
    # could then neither take it nor report it.
    if language in ("ts", "tsx", "js"):
        summaries, attached_rows, stuck = _leading_comments(
            summaries,
            paths,
            unprocessable,
            {s.path for s in deleted_files},
            language,
            flag_key,
            repo_dir,
            bound=engine_bound_reads,
            entries=entries,
            remove_only=True,
        )
        bindings = bindings + attached_rows
    else:
        stuck = {}
    summaries, comment_rows, wrapper_rows = _remove_stale_comments(
        summaries,
        paths,
        unprocessable,
        {s.path for s in deleted_files},
        language,
        flag_key,
        family_names,
        wrapper_rows,
        repo_dir,
        treatment=treatment,
        cut_rows=cut_rows,
        constant_names=deleted_constants,
        known_flag_keys=known_flag_keys,
    )
    bindings = bindings + comment_rows

    # A clause of a C# comment that only the removed gate made true ("once
    # the gate is on"): cut, comments only. Independent of the stale-comment
    # gate above: it edits prose and never decides whether the flag is read.
    summaries, clause_rows, wrapper_rows = _cut_comment_clauses(
        summaries, paths, {s.path for s in deleted_files}, language, flag_key, family_names, treatment,
        wrapper_rows, repo_dir, frozenset(known_flag_keys),
    )
    bindings = bindings + clause_rows

    # The comment directly above a statement or entry this run deleted
    # outright: gone with it when it describes the flag's state, or when what
    # went was the flag's own read, a binding of it or its entry; reported
    # otherwise.
    summaries, leading_rows, leading_reported = _leading_comments(
        summaries,
        paths,
        unprocessable,
        {s.path for s in deleted_files},
        language,
        flag_key,
        repo_dir,
        bound=engine_bound_reads,
        entries=entries,
        reported_already=stuck,
    )
    bindings = bindings + leading_rows

    # A comment on code this run changed whose every sentence describes the
    # branch it removed ("Hidden while the flag is off."): it described code
    # that is gone, so it goes whole. Never rewritten; one that also says
    # something else stays, and is reported below.
    summaries, removed_branch_rows, leading_reported, wrapper_rows = _remove_removed_branch_comments(
        summaries,
        paths,
        unprocessable,
        {s.path for s in deleted_files},
        language,
        flag_key,
        treatment,
        repo_dir,
        known_flag_keys,
        leading_reported,
        wrapper_rows,
    )
    bindings = bindings + removed_branch_rows

    # A C# `using` whose namespace held a type this run deleted, when the
    # file spells none of the namespace's other types and none of them can
    # hold an extension member: nothing in the file binds through it any
    # more. After the comment passes, whose deletions can take the last
    # spelling, and before Gate 1, which judges the result.
    if language == "csharp":
        summaries, using_rows = cs_orphan_usings.remove(summaries, deleted_files, repo_dir, Rewrite)
        bindings = bindings + using_rows

    # A Rails guard method the fold emptied, with the `before_action` naming
    # it: after the comment passes, before Gate 1.
    if language == "ruby":
        summaries, guard_rows = ruby_guard_methods.remove(summaries, repo_dir, Rewrite)
        bindings = bindings + guard_rows
        # An instance variable the fold made a literal is kept (a view or
        # another method may read it): named, so a reviewer can follow it.
        bindings = bindings + tuple(
            (os.path.relpath(s.path, repo_dir), ruby_ivar_fold.KEPT_KIND, text)
            for s in summaries
            if s.path.endswith(".rb") and s.original_content != s.content
            for text in ruby_ivar_fold.kept_assignments(s.original_content, s.content)
        )

    # A private Python attribute the run folded at its reads and deleted
    # (:mod:`flag_cleanup.python_attribute_fold`): named, with the reads it folded.
    if language == "python":
        bindings = bindings + tuple(
            (os.path.relpath(s.path, repo_dir), python_attribute_fold.REMOVED_KIND, text)
            for s in summaries
            if s.path.endswith(".py") and s.original_content != s.content
            for text in python_attribute_fold.removed_attributes(s.original_content, s.content, s.path)
        )

    # Comments beside the changes that describe a flag's state without naming
    # it ("while the flag is off"): reported, never edited. After every edit,
    # so the lines named are the ones that stay on disk.
    # A comment this run cut a conjunct or list item from is settled, and is
    # not read again as a comment beside a changed line.
    settled = dict(leading_reported)
    for summary in summaries:
        texts = cut_rows.get(summary.path)
        if texts:
            rows = {
                number
                for number, line in enumerate(summary.content.split("\n"), 1)
                if comment_conjuncts.is_cut_line(line, texts)
            }
            settled[summary.path] = frozenset(settled.get(summary.path, frozenset()) | rows)
    # A comment the readiness pass edited is that file's only change, and is
    # reported as edited: it is not a comment beside a change either.
    bindings = bindings + _flag_state_comments(
        summaries, language, flag_key, treatment, repo_dir,
        ts_readiness_gates.with_edited_comments(settled, readiness_rows, summaries, repo_dir),
    )

    # The comment at a call of a function whose body lost a read of the flag
    # ("release flag + Pro plan"): reported, never edited.
    summaries, call_site_rows = _call_site_comments(
        summaries, language, flag_key, repo_dir, treatment, cut_rows
    )
    bindings = bindings + call_site_rows

    # An assertion the fold made one that can only fail (`Assert.True(false)`)
    # tested the branch this removal deletes: reported, never edited.
    bindings = bindings + _failing_assertions(summaries, language, repo_dir)
    bindings = bindings + _setups_to_run(summaries, verified_setups, repo_dir)
    # One that may now fail, where the file does not settle it: listed to be run.
    for summary in summaries:
        if not file_deletion.deleted(summary):
            bindings = bindings + tuple(indirect_assertions.rows(
                os.path.relpath(summary.path, repo_dir), summary.original_content, summary.content,
                _grammar_of(summary.path, language),
            ))
    if doubles is not None and language == "php":
        bindings = bindings + _pennant_pins_left(
            summaries, paths, flag_key, treatment, accessors, pennant_texts, repo_dir, bool(route_gates.gates)
        ) + _php_predictions_left(summaries, doubles, flag_key, accessors, pennant_texts, repo_dir) + _php_mocks_lost(
            summaries, doubles, flag_key, treatment, accessors, pennant_texts, resolution, repo_dir
        )
    # A Ruby, PHP or Swift test deleted because those were all it asserted.
    bindings = bindings + removed_state_rows

    bindings = bindings + never_read_rows

    # A Laravel guard helper the fold made constant was deleted or rewritten:
    # the customer's own code, named so the reviewer reads each.
    bindings = bindings + engine_guards

    # A Go local whose initializer calls something was kept running as
    # `_ = <call>`: reported, so the reviewer can delete a getter that only
    # fed the removed read.
    bindings = bindings + _discarded_calls(summaries, language, repo_dir, doubles)
    # A test that never set the flag read an in-memory store's `false`, the removed
    # value when `true` stays: the packages that may hold one are named, not refused.
    if language == "go" and treatment:
        test_doubles = test_doubles + _unset_default_rows(
            summaries, repo_dir, flag_key, code_keys, resolution, (*accessors, *read_methods)
        )

    # A Ruby or ERB condition the engine kept beside the literal, and the specs
    # that relied on Flipper answering `false`: reported, never edited.
    if language in ("ruby", "erb"):
        bindings = bindings + tuple(
            (os.path.relpath(s.path, repo_dir), ruby_reports.CONSTANT_CONDITION, text)
            for s in summaries
            if s.original_content != s.content and not file_deletion.deleted(s)
            and _grammar_of(s.path, language) in ("ruby", "erb")
            for text in ruby_reports.constant_conditions(
                s.original_content, s.content, _grammar_of(s.path, language)
            )
        )
        keys = (flag_key, *sorted(code_keys))
        spellings = tuple(sorted(_key_constant_names(resolution, summaries, keys)))
        originals = {s.path: s.original_content for s in summaries if s.original_content != s.content}
        current = {s.path: s.content for s in summaries if s.original_content != s.content}
        # A test-double pass edited its files before the engine saw them.
        for stubs in doubles or ():
            originals.update(stubs.originals)
            for path, text in stubs.edited.items():
                current.setdefault(path, text)
        if language == "ruby":
            bindings = bindings + tuple(
                ruby_reports.left_pin_rows(
                    originals, current, repo_dir, flag_key, treatment, accessors, spellings, deleted_name_reasons
                )
            )
        if treatment:
            bindings = bindings + tuple(
                ruby_reports.unset_default_rows(originals, current, repo_dir, flag_key, spellings)
            )

    # Every report row is in by now: drop those about a file the readiness
    # pass deleted (see where it runs).
    bindings = tuple(
        b for b in bindings if b[0] not in readiness_gone or b in readiness_rows
    )
    # And a note that code was KEPT must still be true of the bytes that stay:
    # a later pass may have deleted that code after all.
    bindings = _without_stale_kept_rows(bindings, summaries, repo_dir)

    # GATE 1 — if the transform broke any file, discard ALL of it. A partial
    # rewrite is not an option: the flag would look half-removed, and a diff
    # that removes the flag from three files while a fourth still reads it is
    # not reviewable — the reviewer cannot see the file that was left out.
    #
    # The suppression that buys is real (one unrewritable file costs the whole
    # group) and is therefore REPORTED rather than absorbed: the raise below
    # names both sets, the orchestrator abandons the flag with its own action,
    # and the run exits non-zero. Loud-and-nothing beats quiet-and-partial;
    # quiet-and-nothing — what this used to do — is the one unacceptable
    # combination.
    # A file the test-double pre-pass edited is judged from that pass's output:
    # its deletions are deliberate and self-checked (see
    # `mock_stubs.resolve`), and the differential checks below would read a
    # deleted test as a fold that lost something.
    summaries = summaries + deleted_files
    barrel_reasons: dict[str, str] = {}
    if barrel_declared:
        resolver = _barrel_resolver(repo_dir)
        summaries, barrel_reasons = ts_barrels.apply(
            summaries,
            barrel_hops,
            barrel_declared,
            resolver,
            Rewrite,
            MODULE_MARKER,
            ts_barrels.star_reach(repo_dir, resolver),
            ts_barrels.judged.get(),
        )
    # A C# iterator whose last `yield` went, by whichever pass, stays one. Last
    # of the edits, so the checks below judge the text with it.
    yield_reasons: dict[str, str] = {}
    if language == "csharp":
        summaries, yield_reasons = cs_last_yield.settle(summaries, Rewrite)
    changed = [s for s in summaries if s.original_content != s.content]
    # Last of all, off the bytes that stay on disk: every pass above has run, so a
    # local one of them removed is not named.
    bindings = bindings + _unread_locals(summaries, language, repo_dir)
    reasons: dict[str, str] = {
        **withheld_views, **barrel_reasons, **branch_test_reasons, **deleted_name_reasons, **scope_reasons, **yield_reasons,
        **held_reasons,
    }
    run_tokens = _RunTokens(summaries, language)
    # Python attributes the fold now stores a literal in, and what the checkout does with them.
    stored_attributes: dict[str, tuple[python_stored_attributes.Store, ...]] = {}
    # What a read of the flag spells: its key, as the code spells it and as
    # each alias does, the key constants that hold it, its keyless wrappers,
    # the run's accessors and the SDK read methods the seed rules match.
    read_markers = (
        flag_key,
        *sorted(code_keys),
        *accessors,
        *read_methods,
        *sorted(_key_constant_names(resolution, summaries, (flag_key, *code_keys))),
        *sorted({w.name for w in wrappers.wrappers}),
    )
    for s in changed:
        # A deleted file has no text left to judge: the pass that deleted it
        # proved every use of what it held was removed with it, and its own
        # postcondition re-read every file it touched.
        if file_deletion.deleted(s):
            continue
        if language == "python" and (
            stores := python_stored_attributes.stored(_gate_baseline(doubles, s.path, s.original_content), s.content)
        ):
            stored_attributes[s.path] = stores
        reason = refusal_reason(
            _gate_baseline(doubles, s.path, s.original_content),
            s.content,
            _grammar_of(s.path, language),
            excused_initializers=engine_dead_inits.get(s.path, 0),
            read_markers=read_markers,
            blade_directives=blade_registrations,
            engine_views=syntax.engine_views_for(s.path),
            served=treatment,
            stored=python_stored_attributes.positions(stored_attributes.get(s.path, ())),
        )
        # A surviving sentinel means the engine did not consume a read the
        # pre-pass marked. It parses, so Gate 1's checks are blind to it, and
        # it would ship an identifier that does not compile and that no
        # customer can interpret. Refuse — never diff.
        # The engine inlines a Go local bound to the read without asking which
        # declaration each same-named identifier belongs to. Asked of the
        # customer's source, where the names are still there to resolve.
        if reason is None and _grammar_of(s.path, language) == "go":
            reason = go_inline.refusal_reason(
                s.original_content,
                engine_inlined.get(s.path, ()),
                engine_folded_calls.get(s.path, ()),
                s.content,
            )
        # A local the fold stranded that neither the engine nor the stranded-
        # binding pass could remove: Go rejects it as `declared and not used`.
        # Asked of the bytes that stay on disk, against the customer's source,
        # so whatever edit stranded it (the fold, a wrapper, a test double).
        if reason is None and _grammar_of(s.path, language) == "go":
            reason = go_stranded.refusal_reason(s.original_content, s.content)
        # A read returning several values (`on, err := <read>`), folded to
        # one literal: it parses, and Go rejects the count.
        if reason is None and _grammar_of(s.path, language) == "go":
            reason = go_arity.refusal_reason(s.original_content, s.content)
            if reason is not None:
                reason = go_two_value.declined_reason(
                    [p for p in doubles or () if isinstance(p, go_two_value.Prepass)], s.path
                ) or reason
        if reason is None and _grammar_of(s.path, language) == "go":
            reason = go_two_value.survivors(
                [p for p in doubles or () if isinstance(p, go_two_value.Prepass)], s.path, s.content
            )
        # A read whose receiver or arguments do work, folded without that
        # work kept, or kept and then not folded.
        if reason is None and _grammar_of(s.path, language) == "go":
            reason = go_read_effects.refusal_reason(
                doubles or (), s.path, _gate_baseline(doubles, s.path, s.original_content),
                s.content, flag_key, accessors, repo_dir,
            )
        # Gate 2 let a reference in a block the fold deletes go with the
        # block, which only predicted the fold. If the declaration went and
        # such a name is still referenced, the build fails on it.
        if reason is None and _dead_reference_survived(
            s.original_content, s.content, _grammar_of(s.path, language), flag_key,
            gate_accessors, treatment, negated_accessors,
        ):
            reason = (
                "a mention of a key constant in a branch the fold was to delete "
                "survived the rewrite, and its declaration did not"
            )
        if reason is None and prepass is not None and prepass.survived(s.path, s.content):
            reason = "the engine left an internal marker in place of a flag read"
        # The same hazard from the other end of the run: a marker
        # `_inline_bound_reads` wrote and the engine did not consume. That pass
        # already unwinds such a file to its previous content, so this is the
        # belt to its braces — and it is the one outcome where a quiet
        # pass-through would ship a NameError.
        if (
            reason is None
            and language in _BOUND_LITERAL_INLINERS
            and substitutions["marker"] in s.content
        ):
            reason = "the engine left an internal marker in place of a flag read"
        # A word the rewrite joined to its neighbour (`return(<read>) ? 1 : 2`
        # folded to `return1`): it parses as a name, so nothing above sees it.
        # Every language. The run's other files give the pieces an inlined
        # helper's body brings.
        if reason is None:
            fused = fused_words.fused_names(
                s.original_content, s.content, _grammar_of(s.path, language), run_tokens, read_markers,
                cs_typeless_arms.written(s.path),
            )
            if fused:
                reason = (
                    "the rewrite wrote a name the code never had, a word joined to its neighbour: "
                    + ", ".join(f"`{name}`" for name in fused[:3])
                )
        if reason is None and language in ("ts", "tsx", "js") and ts_saga_yield.delegates_to_literal(
            s.original_content, s.content, _grammar_of(s.path, language)
        ):
            reason = (
                "a delegating `yield*` read would become `yield* <boolean>`, which throws "
                "because a boolean is not iterable"
            )
        # A view the engine withheld keeps the engine's reason: the marker a
        # keyless wrapper's pre-pass wrote is still in it only because the
        # engine handed the file back as it was.
        if reason is not None and s.path not in withheld_views:
            reasons[s.path] = reason
    # A proven cross-file reader must come out naming none of the constants it
    # was proven against: anything left would point at a declaration this run
    # may delete, and that breaks the build in another file, where no parse of
    # the reader alone can see it.
    for path in _proven_readers(resolution, paths + sibling_readers):
        if path in unprocessable or path in reasons:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        with go_setters.suspended():
            survived = cross_file_keys.still_mentions(
                path, text, language, resolution, (*accessors, *xconst_negated), repo_dir
            )
        if survived:
            reasons[path] = (
                "a read of a key constant declared in another file was not rewritten"
            )
    # A Go handle deleted although its constructor does more than build it:
    # anything still spelling the key may read what the constructor did for it.
    if language == "go":
        for path, reason in go_handles.residue_refusals(
            [b for b in bindings if b[1] == go_handles.SIDE_EFFECTS], flag_key, repo_dir
        ).items():
            reasons.setdefault(path, reason)
    # The belt to the predicates' braces, for a key constant whose declaration
    # this run deleted: any identifier still naming it (in its own file, or
    # through an import) means the fold and the Gate 2 proof disagreed.
    if language in ("ts", "tsx", "js") and changed:
        for path, reason in ts_key_survivors.refusals(
            changed, repo_dir, flag_key, lambda p: _grammar_of(p, language), file_deletion.deleted
        ).items():
            reasons.setdefault(path, reason)
    if language == "php" and changed:
        for path, reason in php_key_survivors.refusals(changed, repo_dir, file_deletion.deleted).items():
            reasons.setdefault(path, reason)
    # An `expect(<read>)` assertion the fold made one that can only fail
    # (`expect(true).toBeUndefined()`) tests the state this removal deletes.
    # Deleting a test of the removed value is a bigger decision than the run
    # should make, so the flag is refused naming the assertion.
    if language in ("ts", "tsx", "js") and changed:
        for summary in changed:
            if summary.path in reasons:
                continue
            found = ts_expectations.failing(
                summary.original_content, summary.content, _grammar_of(summary.path, language)
            )
            if found:
                reasons[summary.path] = (
                    f"the fold made {found[0]!r} an assertion that can only fail: the test asserts "
                    "the state this removal deletes, so delete or rewrite it first"
                    + (f" ({len(found)} such assertions)" if len(found) > 1 else "")
                )
    # A test asserting that something was called WITH the key
    # (`expect(sdk.isEnabled).toHaveBeenCalledWith('k', …)`) asserts the read
    # this removal folds away, changed by the run or not.
    if language in ("ts", "tsx", "js") and changed:
        for path, reason in _called_with_key_refusals(
            repo_dir, language, flag_key, resolution, changed, [*sibling_readers, *paths], accessors
        ).items():
            if path not in reasons and path not in unprocessable:
                reasons[path] = reason
    # A stored property the engine deleted that something still names: a read
    # through another value, a key path, a projected value, a capture. Asked of
    # the bytes the run produced, not of the engine's own guard.
    for path, reason in load_doubts.items():
        reasons.setdefault(path, reason)
    if language == "swift" and changed:
        named_still = swift_removed_members.refusals(changed, repo_dir, file_deletion.deleted)
        # A key constant read through its owner in its own file: folding those
        # reads never costs the flag, so its declaration stays instead.
        own_kept = frozenset(p for p in own_rules if p in named_still and p not in keep_constants)
        if own_kept:
            _restore(changed)
            raise _KeepKeyConstants(own_kept)
        for path, reason in named_still.items():
            reasons.setdefault(path, reason)
    # A Swift ternary on the flag folded to an arm whose type came from the
    # other arm (`<read> ? 1 : 2.5` became the Int `1`, `(<read> ? nil : s)?.x`
    # became `(nil)?.x`), asked of the bytes the run produced.
    if language == "swift" and changed:
        for path, reason in swift_ternary.refusals(changed, read_markers, file_deletion.deleted, typed_ternaries).items():
            reasons.setdefault(path, reason)
    # The same in C#: an arm whose type cannot be written, and any value the
    # run left where nothing gives it a type.
    if language == "csharp" and changed:
        for path, reason in {
            **cs_typeless_arms.refusals(changed, file_deletion.deleted),
            **typeless_arms.refused,
        }.items():
            reasons.setdefault(path, reason)
    if language == "java":
        for path, reason in null_arms.refused.items():
            reasons.setdefault(path, reason)
    # Whatever the run changed, or if it changed nothing: no mark stays.
    if language == "csharp":
        for path, reason in cs_typeless_arms.left_marked(repo_dir, changed).items():
            reasons.setdefault(path, reason)
    if language == "python" and changed:
        for path, reason in py_key_survivors.refusals(
            changed, repo_dir, flag_key, file_deletion.deleted
        ).items():
            reasons.setdefault(path, reason)
    # An assertion the fold made one that can only fail (`Assert.True(false)`,
    # `assertNull(true)`) tests the branch this removal deletes. Deleting a test
    # of the removed value is a bigger decision than the run should make, so the
    # flag is refused naming the assertion; only a literal the run wrote counts
    # (`failing_assertions.failing` compares with the customer's file).
    if changed:
        for summary in changed:
            if summary.path in reasons:
                continue
            found = failing_assertions.failing(
                summary.original_content, summary.content, _grammar_of(summary.path, language)
            )
            if found:
                reasons[summary.path] = (
                    f"the fold made {found[0]!r} an assertion that can only fail: the test asserts "
                    "the state this removal deletes, so delete or rewrite it first"
                    + (f" ({len(found)} such assertions)" if len(found) > 1 else "")
                )
    # An attribute the read is stored in keeps its name and its uses: refused where a test
    # may expect the removed value, and listed everywhere else.
    settled_stores = None
    if stored_attributes:
        settled_stores = python_stored_attributes.settle(
            repo_dir, stored_attributes, changed, frozenset({flag_key, *code_keys}),
            frozenset(rule_synthesis.plain_name(a) for a in (*accessors, *read_methods)),
        )
        for path, why in settled_stores.reasons.items():
            reasons.setdefault(path, why)
    # A django-waffle pin the test-double pass could not settle keeps a test
    # on the branch this removal deletes: on a class, in a fixture, or with a
    # value it cannot read. Asked only of a run that folded a read, as the
    # pass itself is; a kept-value pin left over is only a mention.
    if language == "python" and changed:
        folded = read_elsewhere or any(
            mock_stubs.folded_a_read(
                _gate_baseline(doubles, s.path, s.original_content), s.content, "python", accessors
            )
            for s in changed
        )
        # Read before the engine could delete the constant a pin's key is.
        for path, pins in pins_left.items() if folded else ():
            if path in unprocessable or path in reasons:
                continue
            reason = python_overrides.still_left(path, pins)
            if reason is not None:
                reasons[path] = reason
        for path in paths if folded else ():
            if path in unprocessable or path in reasons:
                continue
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            reason = python_overrides.refusal_reason(
                text, flag_key, treatment, key_texts.get(path, frozenset())
            )
            if reason is not None:
                reasons[path] = reason
        # A patch of the accessor itself (`mock.patch("app.views.has",
        # return_value=False)`) answers every key, this one included: one left
        # pinning the removed value, or an answer this cannot read, keeps a test
        # on the branch that is gone (:mod:`flag_cleanup.python_accessor_patches`).
        if folded:
            patched, overridden = _accessor_patch_refusals(
                repo_dir, flag_key, treatment, accessors, key_texts, changed, doubles, unprocessable
            )
            bindings = bindings + tuple(overridden)
            for path, reason in patched.items():
                reasons.setdefault(path, reason)
    # A test the helper listing names is not listed again for the attribute.
    if settled_stores is not None:
        bindings = bindings + settled_stores.listing(python_flag_overrides.lines(repo_dir, bindings))
    # A Java or Kotlin test double of the read the test-double pass left: keyed
    # by `eq("k")`, another file's constant or an enum entry, the engine does
    # not fold it, so no literal shows it to the stub checks, and the tests it
    # sets up now run the other branch. Asked only of a run that folded a read.
    if language in ("java", "kt"):
        folded = read_elsewhere or any(
            mock_stubs.folded_a_read(
                _gate_baseline(doubles, s.path, s.original_content), s.content, _grammar_of(s.path, language), accessors
            )
            for s in changed
        )
        names = mock_stubs.jvm_key_names(repo_dir, flag_key) if folded else frozenset()
        # The read callees whose calls this run removed: a wildcard stub of
        # one of them answered the read that is gone.
        callees = {rule_synthesis.plain_name(a) for a in accessors} | set(read_methods)
        folded_callees = frozenset(
            name
            for name in callees
            if any(
                len(re.findall(rf"\b{re.escape(name)}\s*\(", s.content))
                < len(re.findall(rf"\b{re.escape(name)}\s*\(", _gate_baseline(doubles, s.path, s.original_content)))
                for s in changed
            )
        )
        # Not only the run's files: a stub through `anyString()` or an answer
        # naming the key may sit in a file that spells no key the listing knows,
        # in either JVM language.
        extra: list[str] = []
        if folded:
            listed = {str(Path(p).resolve()) for p in paths}
            # The other JVM language's files too (a Kotlin test of a Java read),
            # except those its own run takes, whose doubles that run's pass
            # decides first and judges itself.
            other = "kt" if language == "java" else "java"
            listed |= {
                str(Path(p).resolve())
                for p in candidate_files(repo_dir, other, flag_key, accessors=accessors)
            }
            extra = [
                str(f.path) for f in source_index.files(repo_dir, (".java", ".kt", ".kts"))
                if str(Path(f.path).resolve()) not in listed
            ]
        originals = {os.path.abspath(s.path): s.original_content for s in changed}
        for path in [*paths, *extra] if folded else ():
            if path in unprocessable or path in reasons:
                continue
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            left = mock_stubs.undecided(
                text, "java" if path.endswith(".java") else "kt", flag_key, accessors,
                key_texts.get(path, frozenset()), names, treatment, folded_callees,
                repo_dir=repo_dir, originals=originals,
            )
            if left is not None:
                reasons[path] = (
                    f"a test double of the flag read is left that this run could not decide (`{left}`): "
                    "a setup method stubs the value the flag no longer has, one test stubs both values, "
                    "or the stub is spelled in a way this run does not read"
                )
    # A C# double's answer of the kept value the test-double pass took out of
    # a test it kept holds only while nothing asks the double for the key: a
    # read the run left (an attribute it does not know, a member forwarding
    # the key, a call the engine did not fold, a view) would get the double's
    # default (:mod:`flag_cleanup.cs_surviving_reads`). So when one survives,
    # the run starts again keeping every such stub, answering the kept value
    # (`mock_stubs.PINNED_STUB`): whatever reaches the double then gets what
    # the fold gives every read it took. A stub that cannot be kept so (one
    # spelling no single answer, or the key in a way it cannot respell)
    # refuses.
    if language == "php" and changed and not reasons and not pin_kept:
        # The same question of a Pennant line setting the kept value
        # (:mod:`flag_cleanup.php_surviving_reads`): run again, each stays.
        if mock_stubs.pennant_lines(_kept_value_stubs_taken(doubles, (mock_stubs.STUB,), "php")):
            survivor = php_surviving_reads.first(repo_dir, flag_key, resolution)
            if survivor is not None:
                _restore(changed)
                raise _PinKeptStubs(survivor)
    if language == "php" and changed and not reasons:
        # A mock's stub cannot stay: the engine folds the call it takes. It
        # answered this accessor only, so only a call of it left is asked for.
        taken = _kept_value_stubs_taken(doubles, (mock_stubs.STUB,), "php")
        mocks = [row for row in taken if row not in mock_stubs.pennant_lines(taken)]
        survivor = php_surviving_reads.call_left(
            repo_dir, flag_key, resolution, (*accessors, *negated_accessors)
        ) if mocks else None
        if survivor is not None:
            path, line = mocks[0]
            reasons[path] = (
                f"the run would delete `{line}`, a mock's answer of the value the flag keeps, but {survivor} "
                "still reads the flag through that call: a test reaching it would get no answer. Remove that "
                "read by hand, then run again"
            )
    if language == "csharp" and changed and not reasons:
        taken = _kept_value_stubs_taken(doubles, (mock_stubs.STUB,) if pin_kept else _KEPT_VALUE_KINDS)
        if taken:
            # Pinned, the stubs kept spell the key themselves: the read the
            # first attempt found is the one named.
            survivor = pin_kept or cs_surviving_reads.first(repo_dir, flag_key, [s.original_content for s in changed])
            if survivor is not None and not pin_kept:
                _restore(changed)
                raise _PinKeptStubs(survivor)
            if survivor is not None:
                path, line = taken[0]
                reasons[path] = (
                    f"the run would delete `{line}`, a test double's answer of the value the flag keeps, "
                    f"but {survivor} still reads the key: a test reaching that read would get the double's "
                    "default instead, and this stub cannot be kept answering the kept value. Remove that "
                    "read by hand (or name what makes it in `accessors`), then run again"
                )
    # A generated C# file git ignores is never handed to the run, yet the
    # compiler may take it as it stands: a read of the key left there keeps
    # the declaration it reads (the resolution's refusal says so). With
    # nothing else changed, that is not "no changes" but a read this run
    # cannot remove: refused, naming it.
    if not changed and resolution is not None:
        for path, line, text in cross_file_keys.ignored_reads(resolution, repo_dir):
            reasons.setdefault(
                path,
                f"line {line} (`{text}`) reads the flag's key in a file git ignores, which this run "
                "does not rewrite and the compiler may still build: remove that read (or the "
                "generator writing it) by hand, then run again",
            )
    # A read handed a callback answers through it: folded, the call is gone and
    # the callback never runs (:mod:`flag_cleanup.ts_callback_reads`). What its
    # other arguments did stops too (:mod:`flag_cleanup.ts_argument_effects`).
    # Asked of the finished files, whichever rule or pass removed the read.
    dropped_calls: list[tuple[str, str, str]] = []
    if language in ("ts", "tsx", "js"):
        customers = {path: text for d in reversed(doubles or ()) for path, text in d.originals.items()}
        spelled = (*gate_accessors, *configured_accessors)
        read_names: dict[str, int | str] = {
            # The shipped file: a generated copy is gone by now.
            **dict.fromkeys(_seed_read_methods(RULES_DIR / f"{base}.toml", language), 0),
            **{name: 0 for name, _member in ts_member_reads.declared()},
            **{rule_synthesis.plain_name(a): 0 for a in spelled},
            **rule_synthesis.positions_of(spelled),
        }
        checkout = ts_refers.Checkout(
            repo_dir,
            {os.path.realpath(s.path): customers.get(os.path.abspath(s.path), s.original_content) for s in changed},
        )
        opposite = frozenset(rule_synthesis.plain_name(a) for a in negated_accessors)
        for s in changed:
            before = customers.get(os.path.abspath(s.path), s.original_content)
            found = ts_callback_reads.gone(s.path, before, s.content, flag_key, read_names, treatment, checkout, opposite)
            if found is None:
                continue
            # The certain reason first: a dropped read's unknown argument only MAY be a callback.
            why = ts_argument_effects.reason(found) or ts_callback_reads.reason(found)
            if why is not None:
                reasons.setdefault(s.path, why)
            dropped_calls.extend(
                (os.path.relpath(s.path, repo_dir), ts_argument_effects.DROPPED_CALL, row)
                for row in ts_argument_effects.dropped(found)
            )
            dropped_calls.extend(
                (os.path.relpath(s.path, repo_dir), ts_argument_effects.ASSUMED_CONTEXT, row)
                for row in ts_argument_effects.contexts(found)
            )
        dropped_calls.sort(key=lambda row: (row[0], int(row[2].partition(":")[0])))
    # The other languages' reads that are handed a function, the same way
    # (:mod:`flag_cleanup.callback_reads`), and what their other arguments did
    # (:mod:`flag_cleanup.argument_effects`).
    if language in callback_reads.LANGUAGES:
        customers = {path: text for d in reversed(doubles or ()) for path, text in d.originals.items()}
        texts = {s.path: (customers.get(os.path.abspath(s.path), s.original_content), s.content) for s in changed}
        typed = _seed_read_methods(RULES_DIR / f"{base}.toml", language)
        read_names = {*(rule_synthesis.plain_name(a) for a in (*gate_accessors, *configured_accessors)), *typed}
        # The certain reason first: an argument of a dropped read only MAY be a callback.
        if language in argument_effects.LANGUAGES:
            refusing, rows = argument_effects.check(texts, language, flag_key, treatment, read_names)
            for path, why in refusing.items():
                reasons.setdefault(path, why)
            dropped_calls.extend((os.path.relpath(path, repo_dir), kind, text) for path, kind, text in rows)
        for path, why in callback_reads.reasons(texts, language, flag_key, treatment, read_names, typed).items():
            reasons.setdefault(path, why)
    # Everything above read each `new` that ends a line as one expression.
    reasons = ts_new.unmarked({**reasons, **ts_new.refusals(changed)})
    refused = sorted(reasons)
    if refused:
        _restore(changed)
        discarded = sorted({s.path for s in changed} - set(refused))
        named = "; ".join(f"{path} ({reasons[path]})" for path in refused)
        logger.warning(
            "refusing the rewrite of %s for flag %r: the result did not survive "
            "the post-transform checks. %d other file(s) rewrote cleanly "
            "and were rolled back with it (%s), so this flag produces no diff at "
            "all until the refused file(s) are changed by hand or the key is "
            "added to the `ignore` input",
            named,
            flag_key,
            len(discarded),
            ", ".join(discarded) or "none",
        )
        raise UnsafeRewriteError(
            f"the rewrite of {named} for flag {flag_key!r} did not survive the "
            "post-transform checks, so it was rolled back along with "
            f"{len(discarded)} file(s) that rewrote cleanly",
            refused=refused,
            discarded=discarded,
            reasons=reasons,
        )

    summaries = ts_new.settle(summaries, Rewrite)
    # After the checks: a type written here is never a reason to refuse.
    if language in ("kt", "dart"):
        summaries, untyped_nulls = inferred_null_types.settle(summaries, Rewrite, repo_dir)
        bindings += untyped_nulls
    diff = _summaries_to_diff(summaries, repo_dir)
    if not diff and language in _REFUSES_HELD_READS:
        standing = _standing_key_reads(repo_dir, flag_key, (*gate_accessors, *configured_accessors))
        if resolution.held_reads or withheld_reads or standing:
            _refuse_held_reads(resolution, withheld_reads, repo_dir, spec.display_name, flag_key, standing)

    for p, before in kept_before.items():
        message = key_const_kept.kept_message(p, before, language, flag_key)
        if message is not None:
            logger.warning("%s", message)
    # What an attribute gate's proof could not ask until the reads were folded
    # (:class:`flag_cleanup.cs_gate_delete.LateKeyCheck`): of this pass's final
    # files, unless the run has more passes to make and asks after the last.
    late = tuple(check for check in (getattr(d, "late", None) for d in doubles or ()) if check is not None)
    if late and not _DEFER_LATE_CHECKS.get():
        try:
            refuse_late_checks(late, flag_key)
        except UnsafeRewriteError:
            _restore(changed)
            raise
    return TransformOutcome(
        diff,
        tuple(unprocessable),
        stranded,
        bindings + tuple(dropped_calls),
        entries,
        declined,
        test_doubles,
        deleted_tests,
        tuple(kept)
        + (
            member_pass.left_rows(
                repo_dir,
                {row[0] for row in kept} | {os.path.relpath(path, repo_dir) for path in table_holds},
            )
            if member_pass is not None
            else ()
        )
        + tuple(
            (os.path.relpath(path, repo_dir), f"{TABLE_HOLD_PREFIX} {reason}")
            for path, reason in sorted(table_holds.items())
        )
        + tuple(
            (
                path,
                f"unparseable: the engine withheld this template: {withheld_reasons[path]}"
                if path in withheld_reasons
                else UNPARSEABLE_REASON,
            )
            for path in unparseable
        ),
        tuple(
            (os.path.relpath(r.path, repo_dir), r.line, r.reason, r.text)
            for r in cross_file_keys.listed(resolution)
            if not r.entry
        ),
        tuple(
            (os.path.relpath(r.path, repo_dir), r.line, r.reason, r.text)
            for r in cross_file_keys.enum_findings(_without_dropped(resolution, dropped_overrides))
        )
        + tuple(
            (os.path.relpath(path, repo_dir), line, cross_file_keys.TEST_OVERRIDE_DROPPED, text)
            for path, line, _named, text in dropped_overrides
        )
        + (
            dart_provider_overrides.findings(repo_dir, tuple(accessors), flag_key, resolution)
            if language == "dart" and changed
            else ()
        ),
        tuple(
            (os.path.relpath(f.path, repo_dir), f.line, f.reason, f.text, f.wrapper)
            for f in wrapper_rows
        ),
        map_read=map_accounting,
        late_checks=late if _DEFER_LATE_CHECKS.get() else (),
    )


def _refuse_wrappers_kept_at_close_out(
    plan: wrapper_inline.WrapperPlan,
    rows: list,
    doubles: list[mock_stubs.Prepass] | None,
    summaries: list,
    language: str,
    flag_key: str,
) -> None:
    """Roll the whole flag back when a wrapper proof called complete did
    not end complete, and its test-double pass removed anything.

    The pass deleted stubs, sibling tests, pins and knob writes because the
    wrapper was going. Close-out can still keep it (its read was not folded,
    a mention is left, a sibling's member cannot be deleted), and then each
    of those edits is about a member that stays: a deleted test of surviving
    code, a loose mock now answering ``false`` to a live read. Nothing is
    re-resolved here, since the engine has edited the same test files since.
    Refused the way Gate 1 refuses, with every file put back.
    """
    if language not in _STUBS_GATED_PER_WRAPPER or not plan.wrappers:
        return
    if not any(p.wrapper is not None and p.removals for p in doubles or ()):
        return
    complete = {f.wrapper for f in rows if f.reason == wrapper_inline.COMPLETE}
    kept = [w for w in plan.wrappers if w.label in plan.complete and w.label not in complete]
    if not kept:
        return
    changed = [s for s in summaries if s.original_content != s.content]
    _restore(changed)
    for stub_pass in reversed(doubles or ()):
        stub_pass.restore_all()
    spelled = {str(Path(s.path).resolve()): s.path for s in summaries}
    reasons = {
        spelled.get(w.path, w.path): (
            f"the keyless wrapper {w.label} was kept after its test doubles were "
            "resolved for its removal"
        )
        for w in kept
    }
    refused = sorted(reasons)
    discarded = sorted({s.path for s in changed} - set(refused))
    labels = ", ".join(w.label for w in kept)
    logger.warning(
        "refusing every edit for flag %r: the keyless wrapper(s) %s were proven complete, "
        "but close-out kept them, and the test-double edits made for their removal "
        "would describe code that stays. %d file(s) were rolled back",
        flag_key,
        labels,
        len(changed),
    )
    raise UnsafeRewriteError(
        f"the keyless wrapper(s) {labels} for flag {flag_key!r} were kept after their "
        "test doubles were resolved for removal, so the rewrite was rolled back along "
        f"with {len(discarded)} other file(s)",
        refused=refused,
        discarded=discarded,
        reasons=reasons,
    )


def _refuse_memo_classes_kept(
    plan: wrapper_inline.WrapperPlan,
    rows: list,
    doubles: list[mock_stubs.Prepass] | None,
    summaries: list,
    flag_key: str,
) -> None:
    """Roll the whole flag back when a C# memo wrapper went but its class
    stays after the residue pass.

    Close-out takes the member, its memo field and record
    (:func:`flag_cleanup.csharp_memo.strip_state`); what else kept the memo
    (the clock, the generation counter, the interval, the change handler)
    goes only with the class. A class that stays keeps them with nothing
    reading them, which an analyser run as an error (IDE0052, or CS0414 for
    a constant) fails, so the flag is refused rather than opened."""
    memos = [w for w in plan.wrappers if w.memo]
    if not memos:
        return
    complete = {f.wrapper for f in rows if f.reason == wrapper_inline.COMPLETE}
    from flag_cleanup import wrapper_csharp as wc

    by_path = {str(Path(s.path).resolve()): s for s in summaries}
    kept = []
    for w in memos:
        if w.label not in complete:
            continue
        summary = by_path.get(str(Path(w.path).resolve()))
        if summary is None or file_deletion.deleted(summary):
            continue
        root = wc.parse(summary.content)
        if any(
            n.type == "class_declaration" and wc._name_of(n) == w.owner and wc._top_level(n)
            for n in cross_file_keys.walk(root)
        ):
            kept.append(w)
    if not kept:
        return
    changed = [s for s in summaries if s.original_content != s.content]
    _restore(changed)
    for stub_pass in reversed(doubles or ()):
        stub_pass.restore_all()
    spelled = {str(Path(s.path).resolve()): s.path for s in summaries}
    reasons = {
        spelled.get(str(Path(w.path).resolve()), w.path): (
            f"the class of the memoizing wrapper {w.label} stays after its member went, keeping "
            "the fields and handler that held the value with nothing left reading them"
        )
        for w in kept
    }
    refused = sorted(reasons)
    discarded = sorted({s.path for s in changed} - set(refused))
    labels = ", ".join(w.label for w in kept)
    logger.warning(
        "refusing every edit for flag %r: the memoizing wrapper(s) %s went but their class "
        "stays. %d file(s) were rolled back",
        flag_key,
        labels,
        len(changed),
    )
    raise UnsafeRewriteError(
        f"the memoizing wrapper(s) {labels} for flag {flag_key!r} went but their class stays "
        "with the state that held the value, so the rewrite was rolled back along "
        f"with {len(discarded)} other file(s)",
        refused=refused,
        discarded=discarded,
        reasons=reasons,
    )


#: The languages whose wrapper test-double edits are gated per wrapper: a
#: stub, test or pin goes only with a wrapper that ends complete. Each one's
#: stubs are resolved BEFORE proof, so a wrapper that stays has them put back.
_STUBS_GATED_PER_WRAPPER = frozenset({"csharp", "java", "kt", "python", "ruby"})


def _promise_reads(
    repo_dir: str,
    paths: list[str],
    flag_key: str,
    accessors: tuple[str, ...],
    language: str,
    managed: frozenset[str],
    planned: list[ts_async_reads.Site],
    doubles: list[mock_stubs.Prepass] | None,
) -> frozenset[tuple[str, int, int]]:
    """``(resolved path, start, end)`` of each keyed read of a managed accessor
    that the run folds to ``Promise.resolve(<literal>)``, on the bytes the
    wrapper pass reads. ``planned`` is the plan made on the customer's bytes;
    only a file a double pass has edited since is planned again, since its
    offsets may have moved."""
    if not managed or language not in ("ts", "tsx", "js"):
        return frozenset()

    def resolved(path: str) -> str:
        return str(Path(path).resolve())

    edited = {resolved(p) for d in doubles or () for p in d.originals}
    wanted = {resolved(p) for p in paths}
    again = [p for p in paths if resolved(p) in edited]
    sites = [s for s in planned if resolved(s.path) in wanted and resolved(s.path) not in edited]
    if again:
        sites += ts_async_reads.plan(repo_dir, again, flag_key, accessors, language)
    return frozenset(
        (resolved(site.path), *site.call)
        for site in sites
        if site.decision == ts_async_reads.PROMISE and site.keyed and site.accessor in managed
    )


def _plan_wrappers(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    accessors: tuple[str, ...],
    paths: list[str],
    resolution: cross_file_keys.Resolution,
    with_const: list[str],
    without_const: list[str],
    reader_paths: list[str],
    reader_const: frozenset[str],
    doubles: list[mock_stubs.Prepass] | None,
    promise_reads: frozenset[tuple[str, int, int]] = frozenset(),
    managed: frozenset[str] = frozenset(),
) -> wrapper_inline.WrapperPlan:
    """Discover, qualify and prove this flag's keyless wrappers.

    Spans and receivers come back keyed by the spelling ``paths`` uses, which
    is what the pre-pass and the engine are handed.

    A wrapper is looked for only in a file whose reads this run folds, judged
    the way the fold will judge them: same-file constants only where Gate 2
    let the const rules run (for Kotlin, where it let the pre-pass resolve
    them), and constants of another file only by the texts the cross-file
    resolution proved there.
    """
    def external(path: str) -> frozenset[str]:
        return frozenset(
            ".".join(part for part in (ref.owner, ref.member, ref.accessor) if part)
            for ref in resolution.readers.get(str(Path(path).resolve()), ())
        )

    const_ok = set(with_const) | (set() if language == "kt" else set(reader_const))
    folded = {
        p: (p in const_ok, external(p))
        for p in [*with_const, *without_const, *reader_paths]
    }
    found = wrapper_inline.discover_all(language, flag_key, accessors, folded, promise_reads, managed)
    qualified, refusals = wrapper_inline.qualify_all(repo_dir, found, treatment)
    by_resolved = {str(Path(p).resolve()): p for p in paths}
    stub_pass: mock_stubs.Prepass | None = None
    def fakes(kept: frozenset[str]) -> dict:
        """C#: the knobs and fake owners the pass may resolve: those of the
        wrappers that complete, and of no fake that also serves one that stays
        (its knob may be what a test is about)."""
        staying = {
            (s.namespace, s.owner) for w, _ in qualified if w.name in kept for s in w.siblings
        }
        going = [
            s
            for w, _ in qualified
            if w.name not in kept
            for s in w.siblings
            if s.test and s.knob and (s.namespace, s.owner) not in staying
        ]
        staying_knobs = {s.knob for w, _ in qualified if w.name in kept for s in w.siblings if s.knob}
        staying_owners = {owner for _, owner in staying}
        return {
            "knobs": frozenset(s.knob for s in going if not s.knob_primary) - staying_knobs,
            "sibling_owners": frozenset(
                (s.owner, *s.construction) for s in going if s.owner not in staying_owners
            ),
            "owner_defaults": frozenset(
                (s.owner, (s.knob_default or "false") == "true")
                for s in going
                if s.owner not in staying_owners and not s.construction[1]
            ),
            "settable_owners": frozenset(
                s.owner for s in going if s.owner not in staying_owners and s.knob_parameter is not None
            ),
        }

    if doubles is not None:
        qualified, refusals = _resolve_wrapper_doubles(
            repo_dir, language, flag_key, treatment, accessors, found, qualified, refusals, by_resolved, doubles
        )
    if qualified and doubles is not None:
        receivers = wrapper_inline.stub_receivers(language, qualified)
        sibling_reads = wrapper_inline.sibling_receivers(language, qualified)
        knob_reads, built, test_code, flippable, test_types = wrapper_inline.fake_settings(language, qualified)

        def spell(found: dict) -> dict:
            return {by_resolved[r]: names for r, names in found.items() if r in by_resolved}

        spelled, sibling_spelled = spell(receivers), spell(sibling_reads)
        knob_spelled, built_spelled = spell(knob_reads), spell(built)
        if spelled or sibling_spelled or knob_spelled or built_spelled:
            stub_pass = mock_stubs.Prepass(
                language, flag_key, treatment, accessors,
                wrapper=mock_stubs.WrapperStub(
                    tuple(sorted({w.name for w, _ in qualified})), **fakes(frozenset()),
                    flippable_owners=flippable, test_types=test_types,
                ),
                receivers=spelled,
                siblings=sibling_spelled,
                knob_receivers=knob_spelled,
                owners=built_spelled,
                test_code=frozenset(by_resolved[r] for r in test_code if r in by_resolved),
                repo_dir=repo_dir if language == "csharp" else None,
            )
            doubles.append(stub_pass)
            stub_pass.apply(sorted({*spelled, *sibling_spelled, *knob_spelled, *built_spelled}))
    def prove():
        return wrapper_inline.prove_all(language, qualified, refusals, lambda path: path in by_resolved)

    plan = prove()
    # A stub, a verification and a stub's test -- and for C# a sibling test,
    # a helper's pin, a fake's knob write and a test decided by a fake's
    # construction -- go only with a wrapper that completes. One that stays
    # keeps its reads (and C#'s, its sibling member), and what describes
    # them: a call the proof refused still runs against the mock in a test,
    # and without its stub a Mockito or MockK mock answers its default.
    # Keeping a test or a stub can leave another wrapper with a read in a
    # test, so this runs until no more wrappers stay.
    kept: frozenset[str] = frozenset()
    while stub_pass is not None and language in _STUBS_GATED_PER_WRAPPER and stub_pass.removals:
        staying = frozenset(w.name for w, _ in qualified if w.label not in plan.complete)
        if staying <= kept:
            break
        kept |= staying
        stub_pass.reapply(replace(stub_pass.wrapper, kept=kept, **fakes(kept)))
        plan = prove()
    if doubles is not None and language in ("ts", "tsx", "js"):
        _cut_wrapper_rows(repo_dir, language, flag_key, treatment, found, qualified, doubles)
        _delete_wrapper_own_tests(repo_dir, language, flag_key, treatment, found, doubles)
        _refuse_driven_wrappers(repo_dir, flag_key, found, qualified)
    plan.spans = {by_resolved[r]: spans for r, spans in plan.spans.items()}
    plan.receivers = {by_resolved[r]: names for r, names in plan.receivers.items() if r in by_resolved}
    return plan


def _refuse_driven_clients(
    repo_dir: str,
    spec: _Language,
    flag_key: str,
    accessors: tuple[str, ...],
    paths: list[str],
    resolution: cross_file_keys.Resolution,
    wrappers: frozenset[str],
    treatment: bool,
    listed: list[tuple[str, str, str]] | None = None,
) -> None:
    """Refuse the flag when a TS/JS test, support or setup file drives a
    client one of its reads goes through (:func:`ts_driven_clients.refusals`).
    A module mock of a module the flag's key lives in is appended to
    ``listed`` instead (see there)."""
    from flag_cleanup import ts_driven_clients

    driven = ts_driven_clients.refusals(
        repo_dir, paths, flag_key, accessors, resolution, wrappers, treatment, listed=listed
    )
    if not driven:
        return
    refused = sorted(driven)
    named = "; ".join(f"{os.path.relpath(p, repo_dir)}: {driven[p]}" for p in refused)
    logger.warning("refusing to transform for flag %r: %s", flag_key, named)
    raise UnsafeRewriteError(
        f"the {spec.display_name} transform refused flag {flag_key!r}: a test drives a client or key its read "
        f"goes through, so folding the read would change what that test exercises ({named})",
        refused=refused,
        discarded=[],
        reasons=driven,
    )


def _cut_wrapper_rows(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    found: list[wrapper_inline.Wrapper],
    qualified: list,
    doubles: list[mock_stubs.Prepass],
) -> None:
    """Cut, before the engine, the ``describe.each`` rows naming one of the
    flag's keyless wrappers that the test-double pass does not handle
    (:class:`flag_cleanup.ts_wrapper_tests.RowPrepass`): the wrapper's read is
    folded whether it stays or goes, so its row would assert the read."""
    from flag_cleanup import source_index, ts_scope

    handled = {w.label for w, _ in qualified}
    rest = tuple(w for w in found if w.label not in handled and w.kind == "method")
    if not rest:
        return
    names = {w.name for w in rest}
    suffixes = {"." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS}
    paths = []
    for listed in source_index.files(repo_dir, suffixes):
        try:
            text = listed.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(n in text for n in names):
            paths.append(str(listed.path))
    if not paths:
        return
    row_pass = ts_wrapper_tests.RowPrepass(language, flag_key, treatment, repo_dir=repo_dir, found=rest)
    row_pass.apply(paths)
    if row_pass.originals:
        doubles.append(row_pass)


def _delete_wrapper_own_tests(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    found: list[wrapper_inline.Wrapper],
    doubles: list[mock_stubs.Prepass],
) -> None:
    """Delete, before the engine, the tests whose whole subject is one of the
    flag's keyless wrappers (:mod:`flag_cleanup.ts_wrapper_tests`)."""
    from flag_cleanup import source_index, ts_scope

    names = frozenset(w.name for w in found)
    if not names:
        return
    suffixes = {"." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS}
    paths = []
    for listed in source_index.files(repo_dir, suffixes):
        try:
            text = listed.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if flag_key in text and any(n in text for n in names):
            paths.append(str(listed.path))
    if not paths:
        return
    homes: dict[str, set[str]] = {}
    for w in found:
        homes.setdefault(w.name, set()).add(w.path)
    stub_pass = ts_wrapper_tests.Prepass(
        language, flag_key, treatment, wrappers=names, root=repo_dir,
        homes={n: frozenset(h) for n, h in homes.items()},
    )
    stub_pass.apply(paths)
    if stub_pass.originals:
        doubles.append(stub_pass)


def _refuse_driven_wrappers(
    repo_dir: str, flag_key: str, found: list[wrapper_inline.Wrapper], qualified: list
) -> None:
    """Refuse the flag when a TS/JS test drives one of its wrappers with a
    value it chose and stays: every wrapper's read is folded, kept or not,
    so the test would assert what the read used to return (see
    ``wrapper_ts.driven``). Raised before the engine writes; the caller
    undoes the test-double pass."""
    from flag_cleanup import wrapper_ts

    indexes = {w.label: index for w, index in qualified}
    culprits: dict[str, str] = {}
    tested = False
    for wrapper in found:
        index = indexes.get(wrapper.label) or wrapper_ts.Index.build(repo_dir, wrapper)
        for path, line, text, kind in wrapper_ts.driven(wrapper, index):
            if kind == wrapper_ts.HANDED_ON:
                reason = (
                    f"line {line}: the keyless wrapper {wrapper.label} is handed on as a value "
                    f"(`{text}`), so its callers can't be seen, and one may hand it a client of its own"
                )
            else:
                tested = True
                reason = (
                    f"line {line}: a test drives the keyless wrapper {wrapper.label} through a value it "
                    f"chose (`{text}`) and cannot be deleted with it, so folding the read would fail it"
                )
            culprits.setdefault(path, reason)
    if not culprits:
        return
    refused = sorted(culprits)
    named = "; ".join(f"{path} ({culprits[path]})" for path in refused)
    logger.warning("refusing to transform for flag %r: %s", flag_key, named)
    raise UnsafeRewriteError(
        (
            f"a test of a keyless wrapper of flag {flag_key!r} would fail once its read is folded: {named}"
            if tested
            else f"a keyless wrapper of flag {flag_key!r} is handed on where its callers can't be seen: {named}"
        ),
        refused=refused,
        discarded=[],
        reasons=culprits,
    )


def _resolve_wrapper_doubles(
    repo_dir: str,
    language: str,
    flag_key: str,
    treatment: bool,
    accessors: tuple[str, ...],
    found: list[wrapper_inline.Wrapper],
    qualified: list,
    refusals: list[wrapper_inline.Finding],
    by_resolved: dict[str, str],
    doubles: list[mock_stubs.Prepass],
) -> tuple[list, list[wrapper_inline.Finding]]:
    """Resolve the stubs of every wrapper refused only as ``test-double``, in a
    profile that can say where they are (TypeScript, JavaScript, Ruby and Python).

    All of them are resolved in one round, so a test stubbing two wrappers of
    the flag to opposite values is seen as stubbing both values. Afterwards
    each is indexed and judged again, and the call sites of those that
    qualify are proven. If every one now qualifies and every call it has
    folds, the round stands. If any does not, every edit of the round is
    withdrawn and the round runs again without those that failed, until it
    stands or none is left. So a refused wrapper's stubs are never edited,
    and no caller is folded while a test can still force the removed branch.

    A wrapper judged again and refused for another reason is reported with
    that reason: its doubles hid it, since that check runs first. A wrapper
    that qualifies but would stay partial (a call the proof refuses, such as
    ``f(u.trim())``) stays ``test-double``: that call is not folded and
    still reaches the double, so removing the double would turn the test
    red. So does a wrapper the proof finds no call of at all: a call it
    cannot see (a name spelled only in data) can still reach the double.

    Each pass joins ``doubles`` before it writes, so a raise anywhere in a
    round is rolled back with the rest of the transform, and leaves it again
    once withdrawn.
    """
    def is_double_of(f: wrapper_inline.Finding, wrapper: wrapper_inline.Wrapper) -> bool:
        # Ruby and Python report a double where it is, not at the wrapper.
        return (
            f.reason == wrapper_inline.TEST_DOUBLE and f.wrapper == wrapper.label
            and (wrapper.language in ("ruby", "python") or (f.path == wrapper.path and f.line == wrapper.line))
        )

    def refused_as_double(wrapper: wrapper_inline.Wrapper) -> bool:
        return any(is_double_of(f, wrapper) for f in refusals)

    def forget(gone: list[mock_stubs.Prepass]) -> None:
        doubles[:] = [d for d in doubles if not any(d is g for g in gone)]  # identity: prepasses of one list

    pending = [
        w for w in found
        if refused_as_double(w)
        and (lang := wrapper_inline.profile(w.language)) is not None
        and lang.stub_targets is not None
    ]
    while pending:
        targets: dict[str, dict[str, mock_stubs.StubTargets]] = {}
        # A class mock whose only stub of the wrapper the pass deletes would
        # still read as a double afterwards, so it is recorded first.
        settled: dict[str, object] = {}
        for wrapper in pending:
            lang = wrapper_inline.profile(wrapper.language)
            before = lang.index(repo_dir, wrapper)
            for path, where in lang.stub_targets(wrapper, before).items():
                if path in by_resolved:
                    targets.setdefault(by_resolved[path], {})[wrapper.name] = where
            if lang.settled_mocks is not None:
                settled[wrapper.label] = lang.settled_mocks(wrapper, before, treatment)
        by_language: dict[str, list[str]] = {}
        for path in sorted(targets):
            grammar = wrapper_inline.language_for(path)
            if grammar is not None and mock_stubs.covers(grammar):
                by_language.setdefault(grammar, []).append(path)
        names = tuple(sorted({w.name for w in pending}))
        passes: list[mock_stubs.Prepass] = []
        for grammar, paths in sorted(by_language.items()):
            stub_pass = mock_stubs.Prepass(
                grammar, flag_key, treatment, accessors,
                wrapper=mock_stubs.WrapperStub(names),
                targets={p: targets[p] for p in paths},
            )
            doubles.append(stub_pass)
            passes.append(stub_pass)
            stub_pass.apply(paths)
        judged = []
        failed = False
        for wrapper in pending:
            lang = wrapper_inline.profile(wrapper.language)
            if wrapper.label in settled:
                index = lang.index(repo_dir, wrapper, settled[wrapper.label])
            else:
                index = lang.index(repo_dir, wrapper)
            member, reason = lang.qualify(wrapper, index)
            if member is None:
                failed = True
                if isinstance(reason, wrapper_inline.Refused):
                    why = wrapper_inline.Finding(reason.path, reason.line, reason.reason, reason.text, wrapper.label)
                else:
                    why = wrapper_inline.Finding(wrapper.path, wrapper.line, reason, wrapper.label, wrapper.label)
                if why.reason not in (None, wrapper_inline.TEST_DOUBLE):
                    refusals = [why if is_double_of(f, wrapper) else f for f in refusals]
            else:
                judged.append((wrapper, member, index))
        if not failed:
            proof = wrapper_inline.prove_all(
                language, [(member, index) for _, member, index in judged], [], lambda path: path in by_resolved
            )
            partial = {member.label for _, member, _ in judged} - proof.complete
            if partial:
                failed = True
                judged = [j for j in judged if j[1].label not in partial]
        if not failed:
            forget([p for p in passes if not p.originals])
            done = {w.label for w, _, _ in judged}
            qualified = [*qualified, *((member, index) for _, member, index in judged)]
            refusals = [
                f for f in refusals
                if not (f.reason == wrapper_inline.TEST_DOUBLE and f.wrapper in done)
            ]
            break
        for stub_pass in reversed(passes):
            stub_pass.withdraw(list(stub_pass.originals))
        forget(passes)
        pending = [w for w, _, _ in judged]
    return qualified, refusals


def _check_object_reads(
    paths: list[str],
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    repo_dir: str,
    treatment: bool = True,
) -> None:
    """Refuse a TS/JS read of an accessor that returns an object.

    See :mod:`flag_cleanup.ts_object_reads`. Raised before the engine writes
    anything, so there is nothing to roll back.
    """
    if language not in ("ts", "tsx", "js") or not accessors:
        return
    reasons = ts_object_reads.refusals(paths, flag_key, accessors, repo_dir, treatment)
    if not reasons:
        return
    refused = sorted(reasons)
    named = "; ".join(f"{path} ({reasons[path]})" for path in refused)
    logger.warning("refusing to transform for flag %r: %s", flag_key, named)
    raise UnsafeRewriteError(
        f"a read of flag {flag_key!r} returns an object, not a boolean: {named}",
        refused=refused,
        discarded=[],
        reasons=reasons,
    )


def ts_table_keys_folding(accessors, gates, key_positions, negated_accessors):
    """The calls the run's rules fold, for :mod:`flag_cleanup.ts_table_keys`."""
    from flag_cleanup import ts_table_keys

    return ts_table_keys.Folding.of(accessors, gates, key_positions, negated_accessors)


def _table_holds(language: str, flag_key: str, repo_dir: str, entries: bool, folding=None) -> dict[str, str]:
    """The files whose flag-keyed table entry must stay, and why.

    See :mod:`flag_cleanup.ts_table_reads`: keeping an entry is always safe,
    so the pass runs without the entry rules instead of refusing the flag.
    """
    if language not in ("ts", "tsx", "js") or not entries:
        return {}
    holds = ts_table_reads.holds(repo_dir, flag_key, folding)
    # A reason names the files it read, anywhere in the checkout, by their
    # absolute paths; the pull request spells every path from the repository
    # root (not from ``repo_dir``, which may be one configured directory).
    top = source_index.checkout_root(repo_dir)
    roots = sorted({os.path.realpath(top), os.path.abspath(top)}, key=len, reverse=True)
    for path, reason in holds.items():
        for root in roots:
            reason = reason.replace(root.rstrip(os.sep) + os.sep, "")
        holds[path] = reason
    return holds


def _check_gates(
    paths: list[str],
    language: str,
    flag_key: str,
    gates: tuple[ts_gates.Gate, ...],
    treatment: bool,
) -> list[str]:
    """The files holding a gate on ``flag_key`` to unwrap; raise if one cannot be.

    A test file is skipped, gate and all: see :mod:`flag_cleanup.ts_gates`.
    An unreadable file yields nothing, as in :func:`_find_pinned_tests`.
    """
    if not gates or not ts_gates.covers(language):
        return []
    found: list[str] = []
    reasons: dict[str, str] = {}
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not ts_gates.find_gates(source, language, flag_key, gates):
            continue
        if ts_tests.is_test_file(source, language):
            continue
        reason = ts_gates.refusal_reason(source, language, flag_key, gates, treatment)
        if reason is not None:
            reasons[path] = reason
        else:
            found.append(path)
    if reasons:
        refused = sorted(reasons)
        named = "; ".join(f"{path} ({reasons[path]})" for path in refused)
        logger.warning("refusing to transform for flag %r: %s", flag_key, named)
        raise UnsafeRewriteError(
            f"a gate component on flag {flag_key!r} cannot be removed: {named}",
            refused=refused,
            discarded=[],
            reasons=reasons,
        )
    return found


def _check_attribute_gates(
    paths: list[str],
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
    treatment: bool,
    *,
    key_positions: dict[str, int | str] | None = None,
    delete_when_off: bool = False,
) -> dict[str, frozenset[str]]:
    """The files holding a C# attribute gate or a Python decorator gate on this
    flag, with how each spells its key. Raises if ``treatment`` cannot remove
    one. ``key_positions``: the Python accessors whose key is not their first
    argument, with its index.
    """
    if language not in ("csharp", "python") or not accessors:
        return {}
    names = frozenset(accessors)
    key_texts = _reader_key_texts(resolution, paths)
    found: dict[str, frozenset[str]] = {}
    reasons: dict[str, str] = {}
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        texts = key_texts.get(path, frozenset())
        if language == "python":
            reason = python_gates.refusal_reason(source, flag_key, names, treatment, texts, key_positions)
            if reason is not None:
                reasons[path] = reason
            elif spelled := python_gates.gate_texts(source, flag_key, names, texts, key_positions):
                found[path] = spelled
            continue
        if treatment:
            spelled = csharp_gates.gate_texts(source, flag_key, names, texts)
            if spelled:
                found[path] = spelled
            continue
        if delete_when_off:
            spelled = csharp_gates.gate_texts(source, flag_key, names, texts)
            if spelled:
                found[path] = spelled
            continue
        reason = csharp_gates.refusal_reason(source, flag_key, names, texts)
        if reason is not None:
            reasons[path] = reason
    if reasons:
        refused = sorted(reasons)
        named = "; ".join(f"{path} ({reasons[path]})" for path in refused)
        logger.warning("refusing to transform for flag %r: %s", flag_key, named)
        raise UnsafeRewriteError(
            f"{'a decorator' if language == 'python' else 'an attribute'} gate on flag "
            f"{flag_key!r} cannot be removed: {named}",
            refused=refused,
            discarded=[],
            reasons=reasons,
        )
    return found


def _delete_attribute_gates(
    summaries,
    attribute_gates: dict[str, frozenset[str]],
    flag_key: str,
    accessors: tuple[str, ...],
    language: str = "csharp",
    *,
    key_positions: dict[str, int | str] | None = None,
) -> list:
    """Delete the gates :func:`_check_attribute_gates` found, adding a summary
    for any file the engine did not touch."""
    by_path = {summary.path: summary for summary in summaries}
    result = list(summaries)
    for path, texts in attribute_gates.items():
        summary = by_path.get(path)
        before = summary.content if summary is not None else Path(path).read_text(encoding="utf-8")
        if language == "python":
            after = python_gates.delete_gates(before, flag_key, frozenset(accessors), texts, key_positions)
        else:
            after = csharp_gates.delete_gates(before, flag_key, frozenset(accessors), texts)
        Path(path).write_text(after, encoding="utf-8")
        rewrite = Rewrite(path, summary.original_content if summary else before, after)
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
    return result


def _unwrap_gates(
    summaries,
    gate_paths: list[str],
    language: str,
    flag_key: str,
    gates: tuple[ts_gates.Gate, ...],
    repo_dir: str,
) -> list:
    """Unwrap the gates in ``gate_paths``, adding a summary for any file the
    engine did not touch — a file whose only mention of the flag is a gate."""
    if not gate_paths:
        return summaries
    by_path = {summary.path: summary for summary in summaries}
    result = list(summaries)
    for path in gate_paths:
        summary = by_path.get(path)
        before = (
            summary.content
            if summary is not None
            else Path(path).read_bytes().decode("utf-8")
        )
        original = summary.original_content if summary is not None else before
        after, count = ts_gates.unwrap_gates(
            before,
            language,
            flag_key,
            gates,
            path,
            _marked_element_engine(language, repo_dir, {os.path.abspath(path): original}),
        )
        if not count:
            continue
        Path(path).write_bytes(after.encode("utf-8"))
        rewrite = Rewrite(path, summary.original_content if summary else before, after)
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
    return result


def _marked_element_engine(
    language: str, repo_dir: str, originals: Mapping[str, str] | None = None
):
    """The engine call :mod:`flag_cleanup.jsx_unwrap` makes its edits with:
    the rendered marked-span rules over the given paths, nothing beside them.

    ``originals`` holds the customer's text of a file, by absolute path, which
    gives the file its ``print_width`` (:func:`_marked_file_widths`), so the
    engine can join a layout its edits made unnecessary."""
    return lambda paths, rules: _execute_ctor_param_rules(
        paths,
        language,
        rules,
        repo_dir,
        widths=_marked_file_widths(paths, originals or {}, repo_dir),
    )


def _marked_file_widths(
    paths: list[str], originals: Mapping[str, str], repo_dir: str
) -> dict[str, int]:
    """Each of ``paths``' widths for an engine pass over marked files, as
    :func:`_print_width_facts` reads it, but off the customer's text in
    ``originals`` (by absolute path), never the file on disk: a mark is a long
    identifier, and a width that falls back to the longest line would measure
    it. A file not in ``originals`` gets only the width its Prettier or
    EditorConfig configuration names, and a file with neither joins nothing."""
    widths = {}
    for path in paths:
        original = originals.get(os.path.abspath(path), "")
        width = ts_list_join.line_limit(path, original, repo_dir)
        if width:
            widths[path] = width
    return widths


def _unwrap_boolean_gates(
    summaries, language: str, gates: tuple[ts_gates.Gate, ...], repo_dir: str
) -> list:
    """Replace each boolean gate the fold settled with the branch it renders."""
    result = []
    for summary in summaries:
        after = ts_gates.unwrap_boolean_gates(
            summary.original_content,
            summary.content,
            language,
            gates,
            summary.path,
            _marked_element_engine(
                language, repo_dir, {os.path.abspath(summary.path): summary.original_content}
            ),
        )
        if after == summary.content:
            result.append(summary)
            continue
        Path(summary.path).write_text(after, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, after))
    return result


def _delete_bound_entries(
    summaries, paths: list[str], language: str, flag_key: str, repo_dir: str
) -> tuple[
    list,
    tuple[tuple[str, str], ...],
    tuple[tuple[str, str, str], ...],
    dict[str, frozenset[tuple[str, str]]],
    frozenset[tuple[str, str, str]],
]:
    """Delete each override entry valued at a name bound to a boolean.

    Returns the summaries, the deleted entries as ``(path, text)`` for
    ``TransformOutcome.entries``, ``(path, "unread binding", text)`` for
    each binding those deletions left unread, per path the
    ``(function name, parameter)`` identity of each unread whole parameter,
    and ``(path, text, "Class(parameter)")`` for each one that is a
    constructor's. Asked of every candidate file,
    adding a summary for one the engine did not touch, as
    :func:`_unwrap_gates` does. TypeScript family only.
    """
    if not ts_tests.covers(language):
        return summaries, (), (), {}, frozenset()
    by_path = {summary.path: summary for summary in summaries}
    result = list(summaries)
    entries: list[tuple[str, str]] = []
    unread: list[tuple[str, str, str]] = []
    parameters: dict[str, frozenset[tuple[str, str]]] = {}
    constructors: set[tuple[str, str, str]] = set()
    for path in paths:
        summary = by_path.get(path)
        try:
            before = (
                summary.content
                if summary is not None
                else Path(path).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError):
            continue
        outcome = ts_bound_overrides.delete_bound_entries(
            before, _grammar_of(path, language), flag_key
        )
        if not outcome.entries:
            continue
        Path(path).write_text(outcome.content, encoding="utf-8")
        rewrite = Rewrite(
            path, summary.original_content if summary else before, outcome.content
        )
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
        relative = os.path.relpath(path, repo_dir)
        entries.extend((relative, text) for text in outcome.entries)
        unread.extend((relative, "unread binding", text) for text in outcome.unread)
        if outcome.parameters:
            parameters[relative] = frozenset(outcome.parameters)
        constructors.update((relative, text, owner) for text, owner in outcome.constructor_parameters)
    return result, tuple(entries), tuple(unread), parameters, frozenset(constructors)


def _drop_emptied_helpers_after_deletion(before, summaries, language: str, repo_dir: str) -> list:
    """Offer each TypeScript-family file the test deletion changed to
    :func:`flag_cleanup.ts_constant_params.drop_empty_object_params` again,
    judged against the customer's original text, as the engine loop judged it."""
    if not ts_tests.covers(language):
        return summaries
    changed = {s.path: s.content for s in before}
    result = []
    for summary in summaries:
        if changed.get(summary.path, summary.content) == summary.content:
            result.append(summary)
            continue
        content = ts_constant_params.drop_empty_object_params(
            summary.original_content, summary.content, _grammar_of(summary.path, language), summary.path, repo_dir
        )
        if content == summary.content:
            result.append(summary)
            continue
        Path(summary.path).write_text(content, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, content))
    return result


def _drop_unread_parameters(
    summaries,
    language: str,
    unread: tuple[tuple[str, str, str], ...],
    parameters: dict[str, frozenset[tuple[str, str]]],
    repo_dir: str,
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[tuple[str, str, str], ...]]:
    """Remove each unread parameter no call can still pass; see
    :func:`~flag_cleanup.ts_bound_overrides.drop_unread_parameters`.

    Returns the summaries, the ``unread`` rows still unread, and an
    ``(path, "unused parameter", text)`` row for each parameter removed.
    """
    if not parameters:
        return summaries, unread, ()
    result = []
    dropped: list[tuple[str, str, str]] = []
    for summary in summaries:
        relative = os.path.relpath(summary.path, repo_dir)
        if relative not in parameters:
            result.append(summary)
            continue
        content, removed = ts_bound_overrides.drop_unread_parameters(
            summary.content,
            _grammar_of(summary.path, language),
            parameters[relative],
            width=ts_list_join.line_limit(summary.path, summary.original_content, repo_dir),
        )
        if not removed:
            result.append(summary)
            continue
        Path(summary.path).write_text(content, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, content))
        dropped.extend((relative, "unused parameter", text) for text in removed)
    # One unread row per dropped parameter: two helpers can share a text, and
    # dropping one says nothing about the other.
    gone = [(path, text) for path, _kind, text in dropped]
    remaining = []
    for row in unread:
        if (row[0], row[2]) in gone:
            gone.remove((row[0], row[2]))
        else:
            remaining.append(row)
    return result, tuple(remaining), tuple(dropped)


def _flag_still_named(summaries, paths, unprocessable, deleted, flag_key: str) -> bool:
    """Whether this pass still names ``flag_key`` outside a comment (or could
    not tell): a file the engine could not process, or one that still names
    the key in code. While it does, the flag is in use here and a comment
    describing it may still be true, so no comment about it is deleted."""
    if unprocessable:
        return True
    by_path = {s.path: s for s in summaries}
    for path in paths:
        if path in deleted:
            continue
        if path in by_path:
            text = by_path[path].content
        else:
            try:
                with open(path, encoding="utf-8", newline="") as handle:
                    text = handle.read()
            except (OSError, UnicodeDecodeError):
                return True
        if residue.live_mention(path, text, flag_key):
            return True
    return False


def _leading_comments(
    summaries,
    paths: list[str],
    unprocessable: Iterable[str],
    deleted: set[str],
    language: str,
    flag_key: str,
    repo_dir: str,
    *,
    bound: Mapping[str, frozenset[str]] | None = None,
    entries: Iterable[tuple[str, str]] = (),
    remove_only: bool = False,
    reported_already: Mapping[str, frozenset[int]] | None = None,
) -> tuple[list, tuple[tuple[str, str, str], ...], dict[str, frozenset[int]]]:
    """Deal with the comment directly above each statement or entry this run
    deleted outright (see :func:`flag_cleanup.stale_comments.leading_comments`).

    One describing a flag's state explained only that statement, and one
    above the flag's own read, a binding of it (``bound``: per path, the
    locals the engine inlined as the flag's value) or its entry (``entries``:
    ``(relative path, text)`` of each flag-keyed entry the run deleted) has
    lost its subject; both are deleted with it (a ``removed comment`` row),
    under the same condition as :func:`_remove_stale_comments`. Any other is
    reported as describing behaviour this run removed (a ``removed-branch
    comment`` row). Also returns, per path, the lines of the comments
    reported, so the flag-state report does not name them twice.

    With ``remove_only``, only the comments that go are dealt with (deleted,
    with their rows); the rest are left for a later call to report. A comment
    that goes but cannot be cut cleanly is reported as kept, and the third
    value is then, per path, the rows of ``original_content`` those comments
    start on (:attr:`stale_comments.LeadingComment.origin`), which the later
    call takes as ``reported_already`` and does not report again.
    """
    reported_already = reported_already or {}
    bound = bound or {}
    entries_of: dict[str, list[str]] = {}
    for relative, text in entries:
        entries_of.setdefault(relative, []).append(text)
    may_delete = not _flag_still_named(summaries, paths, unprocessable, deleted, flag_key)
    result = list(summaries)
    rows: list[tuple[str, str, str]] = []
    reported: dict[str, frozenset[int]] = {}
    for index, summary in enumerate(result):
        if summary.original_content == summary.content or not summary.content:
            continue
        grammar = _grammar_of(summary.path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(summary.path):
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        facts = {"bound": bound.get(summary.path, frozenset()), "entries": entries_of.get(relative, ())}
        found = stale_comments.leading_comments(
            summary.original_content, summary.content, grammar, flag_key, **facts
        )
        already = reported_already.get(summary.path, frozenset())
        # One the first call could not cut out, and so reported as kept, stays
        # kept: removed now, it would be listed both ways.
        going = [c for c in found if c.goes and (c.origin < 0 or c.origin not in already)] if may_delete else []
        stuck = False
        if going:
            after = stale_comments.remove_leading(summary.content, grammar, going)
            stuck = after is None
            if not stuck:
                git_ops.before_writing([summary.path])
                with open(summary.path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(after)
                summary = Rewrite(summary.path, summary.original_content, after)
                result[index] = summary
                rows.extend((relative, "removed comment", c.removal.text) for c in going)
                found = stale_comments.leading_comments(summary.original_content, after, grammar, flag_key, **facts)
        if remove_only:
            # One that should have gone but could not be cut cleanly is
            # reported now, as it stands, before a pass rewords it out of
            # reach of the later call.
            if stuck:
                rows.extend(
                    (relative, stale_comments.REMOVED_BRANCH_KIND, f"{c.removal.line}: {c.text}") for c in going
                )
                reported[summary.path] = frozenset(c.origin for c in going)
            continue
        # One that should have gone but could not be cut cleanly stays, so
        # it is reported like any other kept comment, never dropped silently.
        kept = [c for c in found if stuck or not (may_delete and c.goes) or (c.origin >= 0 and c.origin in already)]
        rows.extend(
            (relative, stale_comments.REMOVED_BRANCH_KIND, f"{c.removal.line}: {c.text}")
            for c in kept
            if c.origin < 0 or c.origin not in already
        )
        if kept:
            reported[summary.path] = frozenset(row for c in kept for row in c.rows)
        # A directive for the line below it (`//nolint`), above code this run
        # deleted: it suppresses nothing now, so it goes; one above code the
        # run only rewrote is reported. Whether the flag is still named
        # elsewhere does not matter: the directive was about that line alone.
        directives = stale_comments.leading_directives(summary.original_content, summary.content, grammar)
        going_directives = [d for d in directives if d.goes]
        if going_directives:
            after = stale_comments.remove_directives(summary.content, grammar, going_directives)
            if after is None:
                going_directives = []
            else:
                git_ops.before_writing([summary.path])
                with open(summary.path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(after)
                result[index] = Rewrite(summary.path, summary.original_content, after)
                # A type checker's directive is a warning: the deleted code
                # may have narrowed a type the code after it relies on.
                rows.extend(
                    (relative, stale_comments.DELETED_TYPE_CHECKER_DIRECTIVE_KIND, f"{d.before_line}: {d.text}")
                    if stale_comments.type_checker_directive(d.text, grammar)
                    else (relative, "removed comment", d.text)
                    for d in going_directives
                )
                directives = stale_comments.leading_directives(summary.original_content, after, grammar)
        kept_directives = [d for d in directives if not (going_directives and d.goes)]
        rows.extend(
            (
                relative,
                (
                    stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_EMPTY_BLOCK_KIND
                    if d.why == stale_comments.FILLS_BLOCK
                    else stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_KIND
                )
                if stale_comments.type_checker_directive(d.text, grammar)
                else stale_comments.KEPT_DIRECTIVE_EMPTY_BLOCK_KIND
                if d.why == stale_comments.FILLS_BLOCK
                else stale_comments.KEPT_DIRECTIVE_KIND,
                f"{d.removal.line}: {d.text}",
            )
            for d in kept_directives
        )
        if kept_directives:
            reported[summary.path] = reported.get(summary.path, frozenset()) | {d.removal.line for d in kept_directives}
        # A type-checker directive trailing the line it covers (Python's
        # `# type: ignore`), on a line the run rewrote: reported beside them.
        typed = stale_comments.trailing_type_ignores(summary.original_content, result[index].content, grammar)
        rows.extend((relative, stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_KIND, f"{line}: {text}") for line, text in typed)
        if typed:
            reported[summary.path] = reported.get(summary.path, frozenset()) | {line for line, _ in typed}
        # One the engine removed with a declaration it inlined into the uses.
        removed = stale_comments.removed_type_ignores(
            summary.original_content, result[index].content, grammar, facts["bound"]
        )
        # And one the engine cut from a statement it kept (a line its boolean
        # simplification deleted): the error may still be in what is left.
        removed += [
            cut
            for cut in stale_comments.cut_type_ignores(summary.original_content, result[index].content, grammar)
            if cut not in removed
        ]
        rows.extend(
            (relative, stale_comments.REMOVED_TYPE_CHECKER_DIRECTIVE_KIND, f"{line}: {text}") for line, text in removed
        )
        # A directive this pass deleted and that row names is listed there
        # only: "removed, it suppressed nothing" is not what happened to it.
        for line, text in removed:
            for plain in (
                (relative, "removed comment", text),
                (relative, stale_comments.DELETED_TYPE_CHECKER_DIRECTIVE_KIND, f"{line}: {text}"),
            ):
                if plain in rows:
                    rows.remove(plain)
    return result, tuple(rows), reported


def _remove_removed_branch_comments(
    summaries,
    paths: list[str],
    unprocessable: Iterable[str],
    deleted: set[str],
    language: str,
    flag_key: str,
    treatment: bool,
    repo_dir: str,
    known_flag_keys: Iterable[str] = (),
    reported: dict[str, frozenset[int]] | None = None,
    wrapper_rows: list | None = None,
) -> tuple[list, tuple[tuple[str, str, str], ...], dict[str, frozenset[int]], list]:
    """Delete each comment on code this run changed whose every sentence
    describes the branch it removed (see
    :func:`flag_cleanup.stale_comments.removed_branch_comments`), under the
    same condition as :func:`_remove_stale_comments`: nothing in this pass
    still names the flag. Each is a ``(path, DELETED_REMOVED_BRANCH_KIND,
    "<line>: <comment>")`` row, the line being the comment's in the original
    file. Also returns ``reported`` (the lines of comments reported already,
    per path) moved up past the deleted lines, and ``wrapper_rows`` with each
    C# prose row re-pointed the same way."""
    reported = dict(reported or {})
    wrapper_rows = list(wrapper_rows or [])
    if _flag_still_named(summaries, paths, unprocessable, deleted, flag_key):
        return summaries, (), reported, wrapper_rows
    shifts: dict[str, tuple[str, list]] = {}
    others = frozenset(known_flag_keys)
    result = list(summaries)
    rows: list[tuple[str, str, str]] = []
    for index, summary in enumerate(result):
        if summary.original_content == summary.content or not summary.content:
            continue
        grammar = _grammar_of(summary.path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(summary.path):
            continue
        skip = reported.get(summary.path, frozenset())
        bom = summary.content.startswith("\ufeff")
        content = summary.content[1:] if bom else summary.content
        original = summary.original_content[1:] if summary.original_content.startswith("\ufeff") else summary.original_content
        found = stale_comments.removed_branch_comments(
            original, content, grammar, flag_key, treatment, skip, others
        )
        if not found:
            continue
        after = stale_comments.remove_removed_branch(content, grammar, [r for r, _ in found])
        if after is None:
            continue
        if bom:
            after = "\ufeff" + after
        git_ops.before_writing([summary.path])
        with open(summary.path, "w", encoding="utf-8", newline="") as handle:
            handle.write(after)
        result[index] = Rewrite(summary.path, summary.original_content, after)
        relative = os.path.relpath(summary.path, repo_dir)
        rows.extend(
            (relative, stale_comments.DELETED_REMOVED_BRANCH_KIND, f"{line or r.line}: {r.text}")
            for r, line in found
        )
        if skip:
            reported[summary.path] = _moved_rows(skip, content, after)
        shifts[str(Path(summary.path).resolve())] = (after, [r for r, _ in found])
    if shifts:
        moved = []
        for row in wrapper_rows:
            edited = shifts.get(row.path) if row.reason == wrapper_inline.RESIDUE_PROSE else None
            if edited is None:
                moved.append(row)
                continue
            line = stale_comments.follow(row.text, *edited)
            if line is not None:
                moved.append(replace(row, line=line) if line else row)
        wrapper_rows = moved
    return result, tuple(rows), reported, wrapper_rows


def _moved_rows(rows: frozenset[int], before: str, after: str) -> frozenset[int]:
    """1-based ``rows`` of ``before``, at their lines in ``after``; a row
    that is gone is dropped."""
    matcher = difflib.SequenceMatcher(None, before.split("\n"), after.split("\n"), autojunk=False)
    moved: set[int] = set()
    for tag, i1, i2, j1, _j2 in matcher.get_opcodes():
        if tag == "equal":
            moved.update(row - i1 + j1 for row in rows if i1 < row <= i2)
    return frozenset(moved)


def _remove_stale_comments(
    summaries,
    paths: list[str],
    unprocessable: Iterable[str],
    deleted: set[str],
    language: str,
    flag_key: str,
    family_names: frozenset[str],
    wrapper_rows: list,
    repo_dir: str,
    *,
    treatment: bool = True,
    cut_rows: dict[str, set[str]] | None = None,
    constant_names: Mapping[str, frozenset[str]] | None = None,
    known_flag_keys: frozenset[str] = frozenset(),
) -> tuple[list, tuple[tuple[str, str, str], ...], list]:
    """Delete each comment that only described the flag, a deleted family
    type or a deleted key constant, with a ``(path, "removed comment", text)``
    row for each. ``constant_names`` maps a resolved path to the deleted
    constants a comment THERE can name (the name is not unique). See
    :mod:`flag_cleanup.stale_comments`.

    Only once nothing in this pass still reads the flag: while a file names
    the key outside a comment (a read the rules could not rewrite, a test
    still handing it over as data, a file the engine could not parse), the
    flag is still in use here and a comment describing it may still be true.
    The family names come only from a family the run deleted whole, so those
    are gone by construction. A file the residue named as prose is examined
    too, and its rows are renumbered or dropped to match.
    """
    if _flag_still_named(summaries, paths, unprocessable, deleted, flag_key):
        return summaries, (), wrapper_rows
    by_path = {s.path: s for s in summaries}

    def text_of(path: str) -> str | None:
        if path in by_path:
            return by_path[path].content
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                return handle.read()
        except (OSError, UnicodeDecodeError):
            return None

    files = [p for p in paths if p not in deleted]
    if family_names:
        known = {str(Path(p).resolve()) for p in files} | {str(Path(p).resolve()) for p in deleted}
        root = Path(repo_dir).resolve()
        for row in wrapper_rows:
            if (
                row.reason == wrapper_inline.RESIDUE_PROSE
                and row.path.endswith(".cs")
                and row.path not in known
                # Only inside the directory this pass was configured for.
                and Path(row.path).resolve().is_relative_to(root)
            ):
                known.add(row.path)
                text = text_of(row.path)
                if text is not None and not residue.live_mention(row.path, text, flag_key):
                    files.append(row.path)
    patterns: dict[frozenset[str], re.Pattern[bytes]] = {}

    def names_for(path: str) -> re.Pattern[bytes]:
        constants = (constant_names or {}).get(str(Path(path).resolve()), frozenset())
        if constants not in patterns:
            patterns[constants] = stale_comments.names_pattern(flag_key, family_names, constants)
        return patterns[constants]

    result = list(summaries)
    rows: list[tuple[str, str, str]] = []
    shifts: dict[str, object] = {}
    for path in files:
        grammar = _grammar_of(path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(path):
            continue
        before = text_of(path)
        if before is None:
            continue
        names = names_for(path)
        after, removals = stale_comments.rewrite(before, grammar, names)
        # What is left of a comment that says more than the removed name:
        # its other sentences, once the ones naming it are cut.
        after, rewords = comment_sentences.reword(after, grammar, names)
        # A comment that names the key inside a sentence that stays true:
        # the flag's half of a conjunction, or its item of a list.
        if language == "csharp":
            # Only a count of two flags is cut outside the TS family.
            after, cut = comment_conjuncts.cut(
                after, grammar, flag_key, treatment=treatment, counts_only=True, known_flag_keys=known_flag_keys
            )
            rewords = [*rewords, *cut]
            if cut and cut_rows is not None:
                cut_rows.setdefault(path, set()).update(r.after for r in cut)
        elif ts_tests.covers(language):
            after, cut = comment_conjuncts.cut(after, grammar, flag_key, treatment=treatment, known_flag_keys=known_flag_keys)
            rewords = [*rewords, *cut]
            if cut and cut_rows is not None:
                cut_rows.setdefault(path, set()).update(r.after for r in cut)
            # A phrase that only points at the flag (`(the `k` flag)`, `Does
            # not check the `k` flag;`) or at a name the run deleted (`Like
            # enabled:`), cut out of a sentence that stays.
            summary = by_path.get(path)
            gone = (
                comment_phrases.deleted_names(summary.original_content, after, grammar)
                if summary is not None and summary.original_content != summary.content
                else frozenset()
            )
            after, phrased, lines = comment_phrases.cut(after, grammar, names, gone)
            rewords = [*rewords, *phrased]
            if lines and cut_rows is not None:
                cut_rows.setdefault(path, set()).update(lines)
        if not removals and not rewords:
            continue
        git_ops.before_writing([path])
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(after)
        summary = by_path.get(path)
        rewrite = Rewrite(path, summary.original_content if summary else before, after)
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
        relative = os.path.relpath(path, repo_dir)
        rows.extend((relative, "removed comment", r.text) for r in removals)
        rows.extend(
            (relative, comment_sentences.REWORDED_KIND, comment_sentences.encode(r.line, r.before, r.after))
            for r in rewords
        )
        shifts[str(Path(path).resolve())] = (after, [*removals, *rewords])
    if shifts:
        # The residue's prose rows are found again by their text: a row
        # whose comment went is dropped, and the rest are pointed at the line
        # their text is on now.
        moved = []
        for row in wrapper_rows:
            edited = shifts.get(row.path) if row.reason == wrapper_inline.RESIDUE_PROSE else None
            if edited is None:
                moved.append(row)
                continue
            line = stale_comments.follow(row.text, *edited)
            if line is not None:
                moved.append(replace(row, line=line) if line else row)
        wrapper_rows = moved
    return result, tuple(rows), wrapper_rows


def _called_with_key_refusals(
    repo_dir: str,
    language: str,
    flag_key: str,
    resolution: cross_file_keys.Resolution,
    changed,
    paths: list[str],
    accessors: tuple[str, ...] = (),
) -> dict[str, str]:
    """``{path: reason}`` for each TS-family file of the checkout (any of its
    extensions, not only this run's: a ``.tsx`` test of a ``.ts`` hook) that
    still asserts a call with the flag key once the run is done (see
    :func:`ts_expectations.called_with_key`). The key may be spelled as the
    literal or as a constant the cross-file resolution proved holds it."""
    from flag_cleanup import ts_key_calls, ts_scope

    names = frozenset(
        text for d in resolution.declarations for text in (d.name, f"{d.owner}.{d.name}" if d.owner else "") if text
    )
    from flag_cleanup import source_index

    gone = {str(Path(s.path).resolve()) for s in changed if file_deletion.deleted(s)}
    terms = [t.encode("utf-8") for t in {flag_key, *(n.rsplit(".", 1)[-1] for n in names)}]
    suffixes = {"." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS}
    candidates = {str(Path(p).resolve()): p for p in paths if p.endswith(ts_scope.FAMILY_EXTENSIONS)}
    for source in source_index.files(repo_dir, suffixes):
        if source.resolved in candidates or not str(source.path).endswith(ts_scope.FAMILY_EXTENSIONS):
            continue
        try:
            data = source.path.read_bytes()
        except OSError:
            continue
        if any(t in data for t in terms):
            candidates[source.resolved] = str(source.path)
    reasons: dict[str, str] = {}
    judge = ts_key_calls.Judge(repo_dir, {str(Path(s.path).resolve()): s.original_content or "" for s in changed}, accessors)
    for resolved, path in sorted(candidates.items()):
        if resolved in gone:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found = ts_expectations.called_with_key(
            text, ts_scope.grammar(path), flag_key, names, lambda node, path=path: judge.unrelated(path, node)
        )
        if found:
            reasons[path] = (
                f"{found[0]!r} asserts a call with the flag key, which the removal folds away, "
                "so delete or rewrite that test first"
                + (f" ({len(found)} such assertions)" if len(found) > 1 else "")
            )
    ts_key_calls.report(flag_key, judge.kept)
    return reasons


def _cut_comment_clauses(
    summaries,
    paths: list[str],
    deleted: set[str],
    language: str,
    flag_key: str,
    family_names: frozenset[str],
    treatment: bool,
    wrapper_rows: list,
    repo_dir: str,
    known_keys: frozenset[str] = frozenset(),
) -> tuple[list, tuple[tuple[str, str, str], ...], list]:
    """Cut the whitelisted flag clauses out of C# comments (see
    :mod:`flag_cleanup.comment_clauses`); a ``reworded comment`` row for each.
    Files are read byte for byte, so a CRLF file stays CRLF."""
    if language != "csharp" or not treatment:
        return summaries, (), wrapper_rows
    by_path = {s.path: s for s in summaries}
    result = list(summaries)
    rows: list[tuple[str, str, str]] = []
    shifts: dict[str, object] = {}
    for path in (p for p in paths if p not in deleted):
        grammar = _grammar_of(path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(path):
            continue
        summary = by_path.get(path)
        try:
            if summary is not None:
                before = summary.content
            else:
                with open(path, encoding="utf-8", newline="") as handle:
                    before = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        after, cuts = comment_clauses.cut(
            before, grammar, flag_key, family_names, treatment=treatment, known_keys=known_keys
        )
        if not cuts:
            continue
        git_ops.before_writing([path])
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(after)
        rewrite = Rewrite(path, summary.original_content if summary else before, after)
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
        relative = os.path.relpath(path, repo_dir)
        rows.extend(
            (relative, comment_sentences.REWORDED_KIND, comment_sentences.encode(r.line, r.before, r.after))
            for r in cuts
        )
        shifts[str(Path(path).resolve())] = (after, cuts)
    if shifts:
        moved = []
        for row in wrapper_rows:
            edited = shifts.get(row.path) if row.reason == wrapper_inline.RESIDUE_PROSE else None
            if edited is None:
                moved.append(row)
                continue
            line = stale_comments.follow(row.text, *edited)
            if line is not None:
                moved.append(replace(row, line=line) if line else row)
        wrapper_rows = moved
    return result, tuple(rows), wrapper_rows


def _call_site_comments(
    summaries,
    language: str,
    flag_key: str,
    repo_dir: str,
    treatment: bool = False,
    cut_rows: dict[str, set[str]] | None = None,
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """A ``(path, "call-site comment", "<line>: <comment>")`` row for each
    comment at a call of a function that lost a read of the flag, TypeScript
    family only. Reported, and when the flag served ``true`` the flag's half of
    a plain ``<flag> + <words>`` comment is cut (a reworded-comment row
    instead). See :mod:`flag_cleanup.call_site_comments` and
    :mod:`flag_cleanup.comment_conjuncts`."""
    if not ts_tests.covers(language):
        return summaries, ()
    names = stale_comments.names_pattern(flag_key)
    by_path = {str(Path(s.path).resolve()): s for s in summaries}
    changed = []
    for s in summaries:
        if s.original_content == s.content or not s.content:
            continue
        grammar = _grammar_of(s.path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(s.path):
            continue
        changed.append((s.path, s.original_content, s.content, grammar))
    if not changed:
        return summaries, ()

    scope = Path(repo_dir).resolve()

    def files():
        # Streamed, one file at a time, and only inside the directory this
        # pass was configured for.
        grammars = [g for g in ("ts", "tsx", "js") if g in _LANGUAGES]
        suffixes = {suffix for g in grammars for suffix in _LANGUAGES[g].extensions}
        for listed in source_index.files(repo_dir, suffixes):
            if not Path(listed.resolved).is_relative_to(scope):
                continue
            path = str(listed.path)
            grammar = next((g for g in grammars if _LANGUAGES[g].owns(path)), None)
            if grammar is None:
                continue
            summary = by_path.get(listed.resolved)
            if summary is not None:
                text = summary.content
            else:
                try:
                    text = Path(path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
            yield path, text, grammar

    found = call_site_comments.report(changed, files, names, repo_dir)
    result = list(summaries)
    edited: set[tuple[str, int]] = set()
    rows: list[tuple[str, str, str]] = []
    if treatment:
        by_file: dict[str, dict[int, str]] = {}
        for c in found:
            if c.clean and c.args_ok:
                by_file.setdefault(c.path, {})[c.line] = c.text
        for path, lines in by_file.items():
            summary = by_path.get(str(Path(path).resolve()))
            try:
                if summary is not None:
                    current = summary.content
                else:
                    # Byte for byte: a CRLF file must stay CRLF.
                    with open(path, encoding="utf-8", newline="") as handle:
                        current = handle.read()
            except (OSError, UnicodeDecodeError):
                continue
            grammar = _grammar_of(path, language)
            after, cuts = comment_conjuncts.cut(current, grammar, flag_key, treatment=True, linked=lines)
            if not cuts:
                continue
            git_ops.before_writing([path])
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(after)
            original = summary.original_content if summary is not None else current
            rewrite = Rewrite(path, original, after)
            if summary is None:
                result.append(rewrite)
            else:
                result[result.index(summary)] = rewrite
            relative = os.path.relpath(path, repo_dir)
            for r in cuts:
                edited.add((path, r.line))
                if cut_rows is not None:
                    cut_rows.setdefault(path, set()).add(r.after)
                rows.append(
                    (relative, comment_sentences.REWORDED_KIND, comment_sentences.encode(r.line, r.before, r.after))
                )
    rows.extend(
        (os.path.relpath(c.path, repo_dir), call_site_comments.CALL_SITE_KIND, f"{c.line}: {c.text}")
        for c in found
        if (c.path, c.line) not in edited
    )
    return result, tuple(rows)


def _flag_state_comments(
    summaries,
    language: str,
    flag_key: str,
    treatment: bool,
    repo_dir: str,
    reported: dict[str, frozenset[int]] | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """A ``(path, kind, "<line>: <text>")`` row for each comment on or
    directly above a changed line that describes a flag's state without
    naming the key; ``kind`` says whether it describes the branch this run
    deleted, the one it kept, or neither. Report only. See :func:`flag_cleanup.stale_comments.flag_state_comments`.
    """
    rows: list[tuple[str, str, str]] = []
    for s in summaries:
        if s.original_content == s.content or not s.content:
            continue
        grammar = _grammar_of(s.path, language)
        if grammar in _TEMPLATE_LANGUAGES or not _LANGUAGES[grammar].owns(s.path):
            continue
        relative = os.path.relpath(s.path, repo_dir)
        for found in stale_comments.flag_state_comments(
            s.original_content,
            s.content,
            grammar,
            flag_key,
            treatment,
            (reported or {}).get(s.path, frozenset()),
        ):
            kind = (
                stale_comments.REMOVED_BRANCH_KIND
                if found.removed
                else stale_comments.KEPT_BRANCH_KIND
                if found.kept
                else stale_comments.FLAG_STATE_KIND
            )
            rows.append((relative, kind, f"{found.line}: {found.text}"))
    return tuple(rows)


def _drop_literal_hook_dependencies(summaries, language: str, repo_dir: str) -> list:
    """Take a literal the fold wrote out of a React hook's dependency array;
    TypeScript family only. See :mod:`~flag_cleanup.ts_hook_deps`."""
    if not ts_tests.covers(language):
        return summaries
    result = []
    for summary in summaries:
        if summary.original_content == summary.content or file_deletion.deleted(summary):
            result.append(summary)
            continue
        text = ts_hook_deps.drop_literal_dependencies(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if text == summary.content:
            result.append(summary)
            continue
        git_ops.before_writing([summary.path])
        with open(summary.path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        result.append(Rewrite(summary.path, summary.original_content, text))
    return result


def _remove_emptied_effects(summaries, language: str, repo_dir: str) -> tuple[list, tuple]:
    """Delete each React effect the fold emptied; TypeScript family only. See
    :func:`~flag_cleanup.ts_hook_deps.remove_emptied_effects`."""
    if not ts_tests.covers(language):
        return summaries, ()
    result = []
    rows: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content or file_deletion.deleted(summary):
            result.append(summary)
            continue
        text, removed = ts_hook_deps.remove_emptied_effects(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if not removed:
            result.append(summary)
            continue
        git_ops.before_writing([summary.path])
        with open(summary.path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        result.append(Rewrite(summary.path, summary.original_content, text))
        path = os.path.relpath(summary.path, repo_dir)
        rows.extend((path, ts_hook_deps.EMPTIED_EFFECT, statement) for statement in removed)
    return result, tuple(rows)


def _keep_effects_whose_import_stays(before, summaries, language: str, repo_dir: str) -> tuple[list, set[str]]:
    """Put back, as ``before`` had it, each file where deleting an emptied
    effect left its hook's import unused (the stranded-import pass withholds
    one in a classic-runtime JSX file); return the files put back, relative
    to ``repo_dir``. See :func:`~flag_cleanup.ts_hook_deps.unused_effect_imports`."""
    earlier = {s.path: s for s in before}
    result = []
    kept: set[str] = set()
    for summary in summaries:
        prior = earlier.get(summary.path)
        if prior is None or prior.content == summary.content or file_deletion.deleted(summary):
            result.append(summary)
            continue
        grammar = _grammar_of(summary.path, language)
        if not ts_hook_deps.unused_effect_imports(summary.content, grammar) - ts_hook_deps.unused_effect_imports(
            prior.content, grammar
        ):
            result.append(summary)
            continue
        git_ops.before_writing([summary.path])
        with open(summary.path, "w", encoding="utf-8", newline="") as handle:
            handle.write(prior.content)
        result.append(prior)
        kept.add(os.path.relpath(summary.path, repo_dir))
    return result, kept


def _drop_default_arguments(
    summaries, language: str, flag_key: str, repo_dir: str, mocks: dict | None = None
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[ts_default_arguments.DroppedOption, ...]]:
    """Leave out each literal this run left equal to the callee's default,
    and report each emptied override that stays; TypeScript family only. See
    :mod:`~flag_cleanup.ts_default_arguments` and
    :func:`~flag_cleanup.ts_bound_overrides.emptied_overrides`.

    Returns the summaries, a ``(path, "dropped default argument", site)``
    row for each literal left out and a ``(path, "emptied override", line)``
    row for each emptied literal left, and the options a value the fold wrote
    was left out of, for :func:`_remove_unused_options`. The report is read off the text BEFORE
    the drop, less the lines dropped: read after, the hunks still count the
    objects the drop took, and hand those slots to empty literals the
    customer wrote.
    """
    if not ts_tests.covers(language):
        return summaries, (), ()
    result = []
    rows: list[tuple[str, str, str]] = []
    options: list[ts_default_arguments.DroppedOption] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            result.append(summary)
            continue
        grammar = _grammar_of(summary.path, language)
        relative = os.path.relpath(summary.path, repo_dir)
        emptied = list(
            ts_bound_overrides.emptied_overrides(
                summary.original_content, summary.content, grammar, flag_key
            )
        )
        dropped = ts_default_arguments.drop_default_arguments(
            summary.original_content,
            summary.content,
            grammar,
            flag_key,
            summary.path,
            repo_dir,
            width=ts_list_join.line_limit(summary.path, summary.original_content, repo_dir),
            mocks=mocks,
        )
        for line in dropped.lines:
            emptied.remove(line)
        rows.extend((relative, "dropped default argument", site) for site in dropped.sites)
        rows.extend((relative, "emptied override", line) for line in emptied)
        options.extend(dropped.options)
        if not dropped.sites:
            result.append(summary)
            continue
        Path(summary.path).write_text(dropped.content, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, dropped.content))
    return result, tuple(rows), tuple(options)


def _taken_by_family(
    language: str, flag_key: str, repo_dir: str, accessors: tuple[str, ...], wrappers: bool
):
    """Whether another run of this removal in ``language``'s key-constant
    family takes a file with a given text: it spells the key, or a key
    constant or candidate wrapper another member declares (what
    :func:`candidate_files` keeps a sibling reader out of this run for).
    Every member counts, configured or not; the names are computed on first
    use."""
    siblings = sorted(cross_file_keys.family(language) - {language})
    claims: dict[tuple[str, ...], re.Pattern[str]] = {}
    accessors = rule_synthesis.accessors_for(language, accessors)

    def taken(text: str) -> bool:
        if flag_key in text:
            return True
        if not siblings:
            return False
        pattern = _claimed(claims, Path(repo_dir), siblings, flag_key, accessors, wrappers)
        return pattern.search(text) is not None

    return taken


#: How many rounds the option removal runs before it stops and says so.
#: Each round must remove an option to be followed by another, so the real
#: bound is the number of options in the checkout; this only caps a bug.
_OPTION_ROUNDS = 8


def _remove_unused_options(
    summaries,
    flag_key: str,
    repo_dir: str,
    options: tuple[ts_default_arguments.DroppedOption, ...],
    taken=None,
    language: str = "",
    mocks: dict | None = None,
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Remove each of ``options`` no call sets any more from its declaration;
    see :mod:`flag_cleanup.ts_unused_options`. A declaring or calling file the
    run had not changed joins the summaries, as a constructor caller does.

    The default the removal writes where the function read the option can
    itself equal what the next callee defaults to (``{ enabled }`` becoming
    ``{ enabled: true }`` into a callee declaring ``enabled = true``), a
    literal made after :func:`_drop_default_arguments` ran. So each file this
    removal wrote is offered back to
    :func:`~flag_cleanup.ts_default_arguments.drop_default_arguments`, as the
    text before and after the removal, which makes the written literals and
    the properties holding them its candidates and nothing the customer wrote.
    An option that drop leaves out of one more call joins the candidates.

    A removal can also make an option removable that was refused before: it
    took the last call that set it. So every option not yet removed is offered
    again after any round that removed something, and the loop ends when a
    round removes nothing. A round only follows one that removed an option, so
    the loop is bounded by the options there are; :data:`_OPTION_ROUNDS` caps
    a defect and logs when it does.

    Returns the summaries, a ``(path, "unused option", label)`` row for each
    option removed, and a ``(path, "dropped default argument", site)`` row for
    each literal left out of the written-in defaults.
    """
    rows: list[tuple[str, str, str]] = []
    candidates = list(dict.fromkeys(options))
    result = list(summaries)
    for _round in range(_OPTION_ROUNDS):
        if not candidates:
            break
        removed = ts_unused_options.remove_unused_options(
            tuple(candidates),
            {s.path: (s.original_content, s.content) for s in result},
            flag_key,
            repo_dir,
            taken,
        )
        if not removed.files:
            break
        candidates = [o for o in candidates if o not in removed.options]
        # The candidate scan never listed a declaring file or a caller the run
        # did not change: bring every file this pass writes under the running
        # transform's undo first, as the constructor-parameter removal does.
        git_ops.before_writing(list(removed.files))
        index = {s.path: n for n, s in enumerate(result)}
        for path, (previous, content) in removed.files.items():
            Path(path).write_text(content, encoding="utf-8")
            if path in index:
                result[index[path]] = Rewrite(path, result[index[path]].original_content, content)
            else:
                index[path] = len(result)
                result.append(Rewrite(path, previous, content))
        rows.extend(
            (os.path.relpath(path, repo_dir), "unused option", label)
            for path, label in removed.labels
        )
        if not ts_tests.covers(language):
            continue
        for path, (previous, content) in removed.files.items():
            n = index[path]
            dropped = ts_default_arguments.drop_default_arguments(
                previous,
                content,
                _grammar_of(path, language),
                flag_key,
                path,
                repo_dir,
                # As the main pass: the width the customer's own file asks for.
                width=ts_list_join.line_limit(path, result[n].original_content, repo_dir),
                mocks=mocks,
            )
            if not dropped.sites:
                continue
            Path(path).write_text(dropped.content, encoding="utf-8")
            result[n] = Rewrite(path, result[n].original_content, dropped.content)
            relative = os.path.relpath(path, repo_dir)
            rows.extend((relative, "dropped default argument", site) for site in dropped.sites)
            candidates.extend(o for o in dropped.options if o not in candidates)
    else:
        if candidates:
            logger.warning(
                "the unused-option removal stopped after %d rounds with %d option(s) still offered",
                _OPTION_ROUNDS,
                len(candidates),
            )
    return result, tuple(rows)


def _restore_tests_using_key_as_data(
    summaries, language: str, flag_key: str, repo_dir: str
) -> tuple[list, tuple[tuple[str, str], ...]]:
    """Write back, whole, each rewritten test file still naming the key as data."""
    if not ts_tests.covers(language):
        return summaries, ()
    result = []
    kept: list[tuple[str, str]] = []
    for summary in summaries:
        grammar = _grammar_of(summary.path, language)
        if summary.original_content == summary.content or not ts_tests.is_test_file(
            summary.content, grammar
        ):
            result.append(summary)
            continue
        line = ts_tests.data_mention(summary.content, grammar, flag_key)
        if line is None:
            result.append(summary)
            continue
        Path(summary.path).write_text(summary.original_content, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, summary.original_content))
        kept.append(
            (
                os.path.relpath(summary.path, repo_dir),
                f"this test still hands the key to the code under test ({line}), "
                "so its overrides still drive a read of the flag; it was left "
                "exactly as it was",
            )
        )
    return result, tuple(kept)


def _find_pinned_tests(
    paths: list[str],
    language: str,
    flag_key: str,
    untreated: str,
    default: ts_tests.FlagDefault = ts_tests.FlagDefault(),
    shared: dict[str, ts_shared_pins.Imported] | None = None,
) -> dict[str, list[ts_tests.PinnedTest]]:
    """The tests to delete per path; empty outside the TypeScript family.

    ``shared`` names, per test file, the imports that give the flag the
    removed value (:func:`_shared_pin_imports`); such a file is judged too,
    whether or not it names the flag itself.

    An unreadable file yields nothing rather than raising, as in
    :func:`~flag_cleanup.contradicting.find_contradicting_entries`: what is
    lost is a deletion, and the pin it would have explained is still stripped.
    """
    if not ts_tests.covers(language):
        return {}
    found: dict[str, list[ts_tests.PinnedTest]] = {}
    shared = shared or {}
    for path in [*paths, *sorted(shared.keys() - set(paths))]:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if path not in paths:
            decided = ts_branch_tests.decide_importer(
                source, _grammar_of(path, language), flag_key, untreated, shared[path]
            )
            if decided:
                found[path] = decided
            continue
        tests = ts_branch_tests.decide(source, language, flag_key, untreated, default, shared.get(path))
        tests = tests + ts_branch_tests.stripped_tests(source, language, flag_key, untreated, tests)
        if tests:
            found[path] = tests
    return found


#: Directories whose files are a test's helpers, not the app's code.
_TEST_DIRS = frozenset(
    {"test", "tests", "__tests__", "__mocks__", "fixtures", "__fixtures__", "spec", "specs", "e2e", "testing"}
)


def _loaded_by_app(modules: set[str], repo_dir: str) -> set[str]:
    """Those of ``modules`` that code outside the tests loads, whatever it
    takes from them, also through a file in a test directory."""
    if not modules:
        return set()
    code: list[tuple[str, str, bool]] = []
    for path in ts_flag_maps.listing(repo_dir):
        parsed = path.endswith(ts_flag_maps.CODE_SUFFIXES)
        text = ts_flag_maps._read(path) if parsed or path.endswith((".vue", ".svelte", ".astro", ".mdx")) else None
        if text is None or not re.search(r"\b(?:import|require|from)\b", text):
            continue
        if ts_table_reads.is_test_path(path, text, repo_dir):
            continue
        if parsed and ts_tests.is_test_file(text, ts_flag_maps._language(path)):
            continue
        beside = _TEST_DIRS & set(Path(os.path.relpath(path, repo_dir)).parts[:-1])
        code.append((os.path.realpath(path), text, not beside))
    loaded = set()
    for module in modules:
        reached, queue = {module}, [module]
        while queue and module not in loaded:
            target = queue.pop()
            for path, text, app in code:
                if path in reached or not ts_shared_pins.reads_module(text, path, target):
                    continue
                if app:
                    loaded.add(module)
                    break
                reached.add(path)
                queue.append(path)
    return loaded


def _shared_pin_imports(
    paths: list[str], language: str, flag_key: str, untreated: str, repo_dir: str
) -> tuple[dict[str, ts_shared_pins.Imported], frozenset[str]]:
    """``(names, fixtures)``: the local names, per test file, imported from one of ``paths`` that
    give the flag the removed value there, and where (:mod:`flag_cleanup.ts_shared_pins`):
    ``import { FLAGS_ON } from './fixtures'``. A file app code imports the
    name from holds the app's own table, not a test's pin, and is left out.
    Only a relative import is followed. ``fixtures`` are the files of
    ``paths`` they come from whose only mention of the flag is the pin's own
    key, and which no app code loads: nothing in one reads the flag, or hands
    on a table something else reads it by."""
    if not ts_tests.covers(language):
        return {}, frozenset()
    exports: dict[str, ts_shared_pins.Imported] = {}
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "export" in source and (names := ts_shared_pins.exported(source, _grammar_of(path, language), flag_key, untreated)):
            exports[os.path.realpath(path)] = names
    if not exports:
        return {}, frozenset()
    words = re.compile("|".join(rf"\b{re.escape(n)}\b" for n in sorted(set().union(*exports.values()))))
    found: dict[str, set[tuple[str, str, str]]] = {}
    app: set[tuple[str, str]] = set()
    for path in ts_flag_maps.listing(repo_dir):
        if not path.endswith(ts_flag_maps.CODE_SUFFIXES):
            continue
        text = ts_flag_maps._read(path)
        if text is None or "import" not in text or not words.search(text):
            continue
        grammar = ts_flag_maps._language(path)
        is_test = ts_table_reads.is_test_path(path, text, repo_dir) or ts_tests.is_test_file(text, grammar)
        beside = _TEST_DIRS & set(Path(os.path.relpath(path, repo_dir)).parts[:-1])
        for specifier, name, local in ts_shared_pins.imports(text, grammar):
            base = os.path.realpath(os.path.join(os.path.dirname(path), specifier))
            stem = re.sub(r"\.[cm]?jsx?$", "", base)
            for target in exports:
                bare = re.sub(r"\.[cm]?[jt]sx?$", "", target)
                if name not in exports[target] or bare not in (stem, base, os.path.join(base, "index")):
                    continue
                if is_test:
                    found.setdefault(path, set()).add((target, name, local))
                elif not beside:
                    app.add((target, name))
    kept = {p: {l: exports[t][n] for t, n, l in rows if (t, n) not in app} for p, rows in found.items()}
    pinning = {t for rows in found.values() for t, n, _l in rows if (t, n) not in app}
    pinning -= _loaded_by_app(pinning, repo_dir)
    fixtures = set()
    for path in paths:
        if os.path.realpath(path) in pinning:
            text = Path(path).read_text(encoding="utf-8")
            # A test helper often holds both overrides, `ON` and `OFF`. Elsewhere
            # the kept value beside the pin can be the app's own table.
            helper = _TEST_DIRS & set(Path(os.path.relpath(path, repo_dir)).parts[:-1])
            values = ("true", "false") if helper else (untreated,)
            if ts_shared_pins.only_pins(text, _grammar_of(path, language), flag_key, values):
                fixtures.add(path)
    return {p: names for p, names in kept.items() if names}, frozenset(fixtures)


def _registry_defaults(
    paths: list[str], language: str, flag_key: str, repo_dir: str
) -> list[tuple[str, ts_tests.RegistryEntry]]:
    """``(path, entry)`` for every registry entry in ``paths`` declaring
    ``flag_key``'s boolean default; empty outside the TypeScript family.
    ``path`` is relative to ``repo_dir``. An unreadable file yields nothing,
    as in :func:`_find_pinned_tests`."""
    if language == "go":
        found = []
        for path in paths:
            if path.endswith("_test.go"):
                continue
            try:
                source = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            found.extend((os.path.relpath(path, repo_dir), entry) for entry in go_defaults.registry_defaults(source, flag_key))
        return found
    if not ts_tests.covers(language):
        return []
    found = []
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative = os.path.relpath(path, repo_dir)
        found.extend(
            (relative, entry)
            for entry in ts_tests.registry_defaults(
                source, _grammar_of(path, language), flag_key
            )
        )
    return found


def registry_default(
    defaults: Iterable[tuple[str, ts_tests.RegistryEntry]],
) -> ts_tests.FlagDefault:
    """The one literal every entry in ``defaults`` declares, or ``None`` when
    there is none or they disagree: two registries with two defaults leave no
    single value a test that never sets the flag can be said to get. The
    siblings are every registry's, whatever the literal."""
    rows = [entry for _path, entry in defaults]
    literals = {row.literal for row in rows}
    return ts_tests.FlagDefault(
        literals.pop() if len(literals) == 1 else None,
        frozenset(key for row in rows for key in row.siblings),
    )


def plan_reads(
    plan: list[tuple[str, str, list[str]]], flag_key: str, accessors: tuple[str, ...]
) -> frozenset[tuple[str, str]]:
    """``(directory, language)`` of each pass whose files read ``flag_key``.

    Taken before the first pass writes: a test in one language can stub a read
    in another (Kotlin tests of Java code), and each pass sees only its own
    files, so the second of the two would find the read already gone.
    """
    found = set()
    for directory, language, files in plan:
        for path in files:
            try:
                source = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if mock_stubs.performs_a_read(source, language, flag_key, accessors):
                found.add((directory, language))
                break
    return frozenset(found)


def plan_registry_default(
    passes: Iterable[tuple[str, str, list[str]]], flag_key: str
) -> ts_tests.FlagDefault:
    """:func:`registry_default` across every ``(directory, language, paths)``
    pass of a run, read before any pass writes. The registry is often a
    ``.ts`` file while the tests that rely on it are ``.tsx``, and the two are
    different passes; by the second, the first has deleted the entry."""
    return registry_default(
        row
        for directory, language, paths in passes
        for row in _registry_defaults(paths, language, flag_key, directory)
    )


def _find_parameter_pins(
    paths: list[str], language: str, flag_key: str
) -> dict[str, list[ts_param_pins.ParameterPin]]:
    """The parameter pins per path; empty outside the TypeScript family.

    An unreadable file yields nothing, as in :func:`_find_pinned_tests`: its
    override stays, and the residual scan reports it as before.
    """
    if not ts_tests.covers(language):
        return {}
    found: dict[str, list[ts_param_pins.ParameterPin]] = {}
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        pins = ts_param_pins.find_parameter_pins(
            source, _grammar_of(path, language), flag_key
        )
        if pins:
            found[path] = pins
    return found


def _strip_parameter_pins(
    summaries,
    pins: dict[str, list[ts_param_pins.ParameterPin]],
    language: str,
    flag_key: str,
    repo_dir: str,
) -> tuple[list, tuple[tuple[str, str], ...]]:
    """Strip each path's parameter pins, adding a summary for a file the
    engine did not touch — the usual case, since no rule matches the shape."""
    if not pins:
        return summaries, ()
    by_path = {summary.path: summary for summary in summaries}
    result = list(summaries)
    entries: list[tuple[str, str]] = []
    for path, path_pins in pins.items():
        summary = by_path.get(path)
        before = (
            summary.content
            if summary is not None
            else Path(path).read_text(encoding="utf-8")
        )
        original = summary.original_content if summary else before
        after, stripped = ts_param_pins.strip_parameter_pins(
            before,
            _grammar_of(path, language),
            flag_key,
            path_pins,
            width=ts_list_join.line_limit(path, original, repo_dir),
        )
        if after == before:
            continue
        Path(path).write_text(after, encoding="utf-8")
        rewrite = Rewrite(path, original, after)
        if summary is None:
            result.append(rewrite)
        else:
            result[result.index(summary)] = rewrite
        relative = os.path.relpath(path, repo_dir)
        entries.extend((relative, entry) for entry in stripped)
    return result, tuple(entries)


def _delete_pinned_tests(
    summaries, language: str, pinned: dict[str, list], repo_dir: str, flag_key: str = "", *,
    folded: bool = False, reported: list | None = None, named_only: bool = False,
    identical: list | None = None,
) -> tuple[list, tuple[tuple[str, str], ...], dict[str, str]]:
    """Delete or trim the chosen tests; report each by title, and each test
    that could be neither as a refusal reason by path. Each test of a judged
    file that is only to be named (:class:`ts_branch_tests.ReportedTest`) is
    appended to ``reported`` as a ``bindings`` row. With ``named_only`` (the
    run folded a read, and only a comment elsewhere still names the flag), a
    test file the run left alone is not edited, but each test chosen in it is
    named there too.

    A file the run changed is always judged. One it left alone (the flag's
    overrides kept, say, with its registry entry) is judged too once the run
    has folded a read of the flag (``folded``): its tests of the removed
    branch fail as surely. Not while it still hands the key to the code under
    test, where its overrides still drive a read. See
    :mod:`flag_cleanup.ts_branch_tests`.

    Two tests the run left identical that are not deleted for it are
    appended to ``identical`` as ``bindings`` rows (see
    :class:`ts_branch_tests.StrippedTest`).
    """
    if not pinned:
        return summaries, (), {}
    result = []
    deleted: list[tuple[str, str]] = []
    reasons: dict[str, str] = {}
    seen: set[str] = set()
    # The repository's stored snapshot files, listed once and only when a
    # twin is otherwise to be deleted: one stored for the file keeps it.
    snapshots: frozenset[str] | None = None

    def judge(path: str, before: str, text: str):
        def stored(name: str = os.path.basename(path)) -> bool:
            nonlocal snapshots
            if snapshots is None:
                snapshots = ts_tests.stored_snapshot_names(repo_dir)
            return name in snapshots

        pairs: list[tuple[str, str]] = []
        content, titles, refused = ts_branch_tests.apply(
            text, _grammar_of(path, language), pinned[path], has_stored_snapshot=stored, identical=pairs
        )
        if identical is not None:
            identical.extend(
                (os.path.relpath(path, repo_dir), ts_tests.IDENTICAL_TEST, f"{title}\n{sibling}")
                for title, sibling in pairs
            )
        if reported is not None:
            reported.extend(
                (os.path.relpath(path, repo_dir), ts_tests.OFF_BRANCH_TEST, title)
                for title in ts_branch_tests.reported_tests(pinned[path])
            )
        if refused:
            reasons[path] = (
                "a test of the branch this removal deletes cannot be removed on its own, "
                "so delete or rewrite it first: " + "; ".join(refused)
            )
        if not titles:
            return None
        Path(path).write_text(content, encoding="utf-8")
        relative = os.path.relpath(path, repo_dir)
        deleted.extend((relative, title) for title in titles)
        return Rewrite(path, before, content)

    for summary in summaries:
        seen.add(os.path.abspath(summary.path))
        changed = summary.original_content != summary.content
        if not pinned.get(summary.path) or not (changed or _judged_unchanged(summary.content, summary.path, language, flag_key, folded)):
            result.append(summary)
            continue
        rewrite = judge(summary.path, summary.original_content, summary.content)
        result.append(rewrite if rewrite is not None else summary)
    for path, decisions in pinned.items():
        if os.path.abspath(path) in seen or not decisions or not (folded or named_only):
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not folded:
            if reported is not None and _judged_unchanged(text, path, language, flag_key, True):
                reported.extend(
                    (os.path.relpath(path, repo_dir), ts_tests.OFF_BRANCH_TEST, title)
                    for title in ts_branch_tests.chosen_titles(decisions)
                )
            continue
        if not _judged_unchanged(text, path, language, flag_key, folded):
            continue
        rewrite = judge(path, text, text)
        if rewrite is not None:
            result.append(rewrite)
    return result, tuple(deleted), reasons


def _delete_removed_state_tests(
    summaries, language: str, repo_dir: str, flag_key: str | None = None
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Delete each Ruby, PHP or Swift test left asserting only the removed
    value, and each Ruby or Swift test that asserts more but asserted the
    flag's own read against the literal the fold now rejects, which shows it
    ran in the removed state (:mod:`flag_cleanup.removed_state_tests`): a
    ``bindings`` row naming each test by title, the second kind with the
    assertion that decided it. A file it cannot resolve is left as it is, for
    the failing-assertion refusal."""
    result = []
    deleted: list[tuple[str, str, str]] = []
    words: dict[str, dict[bytes, None]] | None = None
    for summary in summaries:
        grammar = _grammar_of(summary.path, language)
        if (
            grammar not in removed_state_tests.LANGUAGES and grammar != "python"
        ) or summary.original_content == summary.content:
            result.append(summary)
            continue
        if grammar == "python":
            outcome = py_removed_state_tests.resolve(summary.original_content, summary.content, flag_key or "")
        else:
            outcome = removed_state_tests.resolve(summary.original_content, summary.content, grammar, flag_key)
        # The second pass deletes a test of an assertion the first does not
        # read; one it cannot delete is listed, and never refuses the flag.
        for further in (False, True):
            if further:
                outcome = indirect_assertions.remove(summary.original_content, summary.content, grammar, flag_key)
            if outcome is not None and outcome.names and words is None:
                words = _checkout_words(repo_dir, python=True) if grammar == "python" else _checkout_words(repo_dir)
            if outcome is None or (outcome.names and _named_in_checkout(words or {}, summary.path, outcome.names)):
                continue
            Path(summary.path).write_text(outcome.content, encoding="utf-8")
            relative = os.path.relpath(summary.path, repo_dir)
            deleted.extend((relative, removed_state_tests.REMOVED_STATE_TEST, title) for title in outcome.titles)
            deleted.extend(
                (relative, removed_state_tests.REMOVED_STATE_MIXED_TEST, f"{title}\n{'; '.join(quoted)}")
                for title, quoted in outcome.mixed
            )
            summary = Rewrite(summary.path, summary.original_content, outcome.content)
        result.append(summary)
    tests = [(path, text) for path, kind, text in deleted if kind == removed_state_tests.REMOVED_STATE_TEST]
    mixed = [(path, text) for path, kind, text in deleted if kind == removed_state_tests.REMOVED_STATE_MIXED_TEST]
    if tests:
        logger.warning(
            "%d test(s) deleted because every assertion in each could only fail now that the "
            "flag read is a literal, so each tested only the removed branch — check them: %s",
            len(tests),
            "; ".join(f"{path}: {title}" for path, title in tests),
        )
    if mixed:
        logger.warning(
            "%d test(s) deleted that asserted other things too: each asserted the flag's read "
            "against the value the removal now rules out, so it ran only in the removed branch, "
            "and what else it asserts describes that branch — check them: %s",
            len(mixed),
            "; ".join(f"{path}: {text.replace(chr(10), ' (asserted ', 1)})" for path, text in mixed),
        )
    return result, tuple(deleted)


def _settle_deleted_test_names(
    summaries, language: str, repo_dir: str
) -> tuple[list, tuple[tuple[str, str, str], ...], dict[str, str]]:
    """Each file without the statements that only gave a test the run deleted another name,
    a ``test_doubles`` row for each, and why a file that uses such a name in any other way
    refuses the flag (:mod:`flag_cleanup.python_deleted_tests` and its Ruby counterpart)."""
    deleted = {"python": python_deleted_tests, "ruby": ruby_deleted_tests}[language]
    result = []
    rows: list[tuple[str, str, str]] = []
    reasons: dict[str, str] = {}
    files = deleted.checkout(repo_dir)
    for summary in summaries:
        settled = (
            deleted.settle(summary.original_content, summary.content, summary.path, files)
            if _grammar_of(summary.path, language) == language
            else None
        )
        if settled is not None and settled.reason is not None:
            reasons[summary.path] = settled.reason
        elif settled is not None:
            Path(summary.path).write_text(settled.content, encoding="utf-8")
            files.wrote(summary.path)
            relative = os.path.relpath(summary.path, repo_dir)
            rows.extend((relative, mock_stubs.TEST, text) for text in settled.aliases)
            summary = Rewrite(summary.path, summary.original_content, settled.content)
        result.append(summary)
    return result, tuple(rows), reasons


#: What the checkout-wide name check reads: the source of the languages whose
#: tests are deleted, and the files a test runner or CI job names a test in.
_NAMING_SUFFIXES = (
    ".rb", ".rake", ".erb", ".php", ".swift",
    ".yml", ".yaml", ".json", ".xml", ".xml.dist", ".cfg", ".toml",
    ".sh", ".bash", ".xctestplan", ".xcscheme",
)
#: Extension-less files a build or CI tool reads: anything named ``*file`` the
#: Ruby and Apple tooling uses (``Rakefile``, ``Fastfile``, ``Dangerfile``,
#: ``Brewfile``, ``Podfile``, ``Makefile``, …), and these.
_NAMING_FILES = frozenset({"Jenkinsfile", "Justfile", "justfile", "Taskfile", "Earthfile", "Procfile"})
_NAMING_FILE_RE = re.compile(r"[A-Z][a-z]*file")
#: Top-level directories whose extension-less files are scripts (`bin/ci`,
#: `scripts/test`): read when they are text.
_NAMING_SCRIPT_DIRS = frozenset({"bin", "ci", ".ci", "script", "scripts", "tools"})
#: Directories it never reads: dependencies and build output.
_NAMING_SKIP_DIRS = frozenset({".git", "node_modules", "vendor", ".build", "Pods"})
#: Bigger files are generated, not where a test is named.
_NAMING_MAX_BYTES = 1 << 20


def _checkout_words(repo_dir: str, python: bool = False) -> dict[str, dict[bytes, None]]:
    """Each file the name check reads (:data:`_NAMING_SUFFIXES`), by real path,
    with the words it spells, plus an extension-less file under a top-level
    script directory (:data:`_NAMING_SCRIPT_DIRS`) and any file whose first line
    is a shebang. Built once per run of the removed-state pass."""
    index: dict[str, dict[bytes, None]] = {}
    for current, dirs, files in os.walk(repo_dir):
        dirs[:] = sorted(d for d in dirs if d not in _NAMING_SKIP_DIRS)
        top = os.path.relpath(current, repo_dir).split(os.sep)[0]
        for name in sorted(files):
            named = (
                name.endswith(_NAMING_SUFFIXES)
                or (python and name.endswith(".py"))
                or name in _NAMING_FILES
                or _NAMING_FILE_RE.fullmatch(name)
                or os.path.basename(current) == "workflows"
                or (top in _NAMING_SCRIPT_DIRS and "." not in name)
            )
            candidate = os.path.join(current, name)
            try:
                if os.path.getsize(candidate) > _NAMING_MAX_BYTES:
                    continue
                if not named:
                    with open(candidate, "rb") as handle:
                        if handle.read(2) != b"#!":
                            continue
                with open(candidate, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            if b"\0" in data[:8192]:
                continue
            index[os.path.realpath(candidate)] = dict.fromkeys(re.findall(rb"[$\w]+", data))
    return index


def _named_in_checkout(words: dict[str, dict[bytes, None]], path: str, names: tuple[str, ...]) -> bool:
    """Whether any of ``names`` (tests about to be deleted from ``path``) is a
    word of another file the name check reads (:func:`_checkout_words`): a
    ``#[Depends]``, an XCTest manifest, a test calling it, a CI job's
    ``--filter``. Read as text, so a string or a comment there counts."""
    own = os.path.realpath(path)
    wanted = [n.encode("utf-8") for n in names]
    return any(
        name in spelled for file, spelled in words.items() if file != own for name in wanted
    )


def _judged_unchanged(text: str, path: str, language: str, flag_key: str, folded: bool) -> bool:
    """Whether a test file the run did not change has its tests judged: the
    run folded a read, and the file hands the key to nothing that reads it."""
    return folded and bool(flag_key) and ts_tests.data_mention(
        text, _grammar_of(path, language), flag_key, computed_titles=True
    ) is None


def _read_spelling(flag_key: str) -> re.Pattern[str]:
    """The key handed to a call (``useFlag('k'``), a prop (``flag="k"``,
    ``flag={'k'}``) or bound to a constant (``= 'k'``); never an object's key
    (``{ 'k': … }``, ``= { 'k': …``), which a registry or a story spells."""
    return re.compile(rf"""(?:\(\s*|=\s*\{{?\s*)['"`]{re.escape(flag_key)}['"`](?!\s*:)""")


def _folded_a_ts_read(summaries, language: str, flag_key: str) -> bool:
    """Whether this TypeScript-family pass removed a read of ``flag_key`` from
    code that is not a test: :func:`_read_spelling` appears fewer times than
    it did."""
    if not ts_tests.covers(language):
        return False
    spelled = _read_spelling(flag_key)
    for summary in summaries:
        if summary.original_content == summary.content:
            continue
        if ts_tests.is_test_file(summary.original_content, _grammar_of(summary.path, language)):
            continue
        if len(spelled.findall(summary.content)) < len(spelled.findall(summary.original_content)):
            return True
    return False


def _ts_read_left(
    paths: list[str], summaries, language: str, flag_key: str, names: frozenset[str] = frozenset(),
    *, code_only: bool = False,
) -> bool:
    """Whether a file of this pass that is not a test still mentions
    ``flag_key`` or one of the ``names`` holding it after the run, anywhere
    but a registry entry's own key (``'k': { default: … }``): a component the
    removal may not have folded (``flags['k']``, ``variation(user, 'k', …)``,
    ``{ name: 'k' }``), whose tests still run both branches. Deliberately
    blunt: a comment counts too, unless ``code_only``. Unreadable counts as a
    mention, and so does a file that does not parse with ``code_only``."""
    if not ts_tests.covers(language):
        return False
    registry_key = re.compile(rf"""['"`]{re.escape(flag_key)}['"`]\s*:\s*\{{\s*default\s*:""")
    mention = re.compile(
        "|".join(rf"(?<![A-Za-z0-9_$-]){re.escape(word)}(?![A-Za-z0-9_$-])" for word in (flag_key, *sorted(names)))
    )
    after = {os.path.abspath(s.path): s.content for s in summaries}
    for path in paths:
        text = after.get(os.path.abspath(path))
        if text is None:
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return True
        if ts_tests.is_test_file(text, _grammar_of(path, language)):
            continue
        if code_only:
            text = _without_comments(text, _grammar_of(path, language))
            if text is None:
                return True
        if mention.search(registry_key.sub("", text)):
            return True
    return False


def _without_comments(text: str, grammar: str) -> str | None:
    """``text`` with every comment blanked (lines kept), or ``None`` when it
    does not parse."""
    data = text.encode("utf-8")
    try:
        root = ts_syntax._parse(text, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file counts as a mention
        return None
    if root.has_error:
        return None
    out = bytearray(data)
    for start, end in ts_table_reads.comment_ranges(root):
        for i in range(start, end):
            if out[i] not in b"\r\n":
                out[i] = 0x20
    return out.decode("utf-8", "replace")


def _unwrap_test_providers(
    summaries, language: str, flag_key: str, repo_dir: str
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Unwrap each Featureflip test provider this run emptied in a changed
    test file, where nothing the file loads reaches a Featureflip module; a
    ``(path, "unwrapped test provider", line)`` row for each. See
    :mod:`flag_cleanup.ts_test_providers`."""
    if not ts_tests.covers(language):
        return summaries, ()
    result = []
    rows: list[tuple[str, str, str]] = []
    for summary in summaries:
        grammar = _grammar_of(summary.path, language)
        if (
            summary.original_content == summary.content
            or not summary.content
            or not ts_test_providers.covers(grammar)
            or not ts_tests.is_test_file(summary.original_content, grammar)
        ):
            result.append(summary)
            continue
        after, lines = ts_test_providers.unwrap(
            summary.original_content,
            summary.content,
            summary.path,
            repo_dir,
            flag_key,
            _marked_element_engine(
                language, repo_dir, {os.path.abspath(summary.path): summary.original_content}
            ),
        )
        if not lines or count_syntax_errors(after, grammar) > count_syntax_errors(
            summary.content, grammar
        ):
            result.append(summary)
            continue
        Path(summary.path).write_text(after, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, after))
        relative = os.path.relpath(summary.path, repo_dir)
        rows.extend((relative, ts_test_providers.UNWRAPPED_PROVIDER, line) for line in lines)
    return result, tuple(rows)


def _test_scaffolding(
    summaries, language: str, flag_key: str, deleted_tests, renamed_tests, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """A ``(path, kind, text)`` row for each vacuous negative assertion and
    stale title :func:`flag_cleanup.ts_tests.stale_scaffolding` finds in a
    test file this run changed, and each helper named for flags the run took
    a parameter from (:func:`flag_cleanup.ts_tests.stale_helpers`);
    TypeScript family only."""
    if not ts_tests.covers(language):
        return ()
    changed = [s for s in summaries if s.original_content != s.content and s.content]
    tests, code = [], []
    for summary in changed:
        grammar = _grammar_of(summary.path, language)
        (tests if ts_tests.is_test_file(summary.original_content, grammar) else code).append((summary, grammar))
    if not tests:
        return ()
    gone = frozenset(
        text
        for summary, grammar in code
        for text in ts_tests.removed_texts(summary.original_content, summary.content, grammar)
        if not any(text in other.content for other in changed)
    )
    deleted: dict[str, set[str]] = {}
    for relative, title in deleted_tests:
        deleted.setdefault(relative, set()).add(ts_title_state.title_of(title))
    renamed: dict[str, set[str]] = {}
    for relative, _kind, text in renamed_tests:
        renamed.setdefault(relative, set()).add(text.split("\n", 1)[-1])
    rows: list[tuple[str, str, str]] = []
    for summary, grammar in tests:
        relative = os.path.relpath(summary.path, repo_dir)
        vacuous, titles = ts_tests.stale_scaffolding(
            summary.original_content,
            summary.content,
            grammar,
            flag_key,
            deleted=frozenset(deleted.get(relative, ())),
            renamed=frozenset(renamed.get(relative, ())),
            gone=gone,
        )
        rows.extend((relative, ts_tests.VACUOUS_ASSERTION, text) for text in vacuous)
        rows.extend((relative, ts_tests.STALE_TITLE, title) for title in titles)
        rows.extend(
            (relative, ts_tests.STALE_HELPER, helper)
            for helper in ts_tests.stale_helpers(summary.original_content, summary.content, grammar)
        )
    return tuple(rows)


def _rename_kept_titles(
    summaries, language: str, flag_key: str, kept: str, repo_dir: str,
    premises: dict[str, frozenset[str]] | None = None, folded: bool = False,
    trimmed: dict[str, frozenset[str]] | None = None, flag_default: ts_tests.FlagDefault | None = None,
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Rewrite each changed file's titles that name the kept branch; a
    ``(path, "renamed test", "<old>\\n<new>")`` row for each.

    Only a file the transform changed, as with the deletion: an untouched file
    is not part of this removal, and a file put back whole has no summary
    change left to add to. ``premises`` holds, by path, the titles of kept
    tests whose premise that the flag is off goes
    (:func:`ts_branch_tests.premise_titles`); a file holding one is renamed
    though the run left it alone once the run ``folded`` a read, as the
    deletion judges it. ``trimmed`` holds, by path, the titles of trimmed
    tests whose "the flag is off" alternative goes
    (:func:`ts_branch_tests.trimmed_titles`); ``flag_default`` the keys the
    run knows of, against which a bare "flag" in a kept title is told to be
    this one (:func:`ts_branch_tests.kept_subject_titles`).
    """
    premises = premises or {}
    trimmed = trimmed or {}
    if ts_tests.covers(language):
        rename = ts_tests.rename_kept_titles
    elif jvm_test_titles.covers(language):
        rename = jvm_test_titles.rename_kept_titles
    else:
        return summaries, ()
    result = []
    rows: list[tuple[str, str, str]] = []
    # The repository's stored snapshot files, listed once and only when a file
    # is actually a candidate. A test with one is not renamed.
    snapshots: frozenset[str] | None = None
    for summary in summaries:
        own = premises.get(summary.path, frozenset())
        if summary.original_content == summary.content and not (own and folded):
            result.append(summary)
            continue
        def stored(name: str = os.path.basename(summary.path)) -> bool:
            nonlocal snapshots
            if snapshots is None:
                snapshots = ts_tests.stored_snapshot_names(repo_dir)
            return name in snapshots

        typescript = rename is ts_tests.rename_kept_titles  # identity: a function
        extra = {}
        if typescript:
            grammar = _grammar_of(summary.path, language)
            extra = {
                "before": summary.original_content,
                "premises": own,
                "trimmed": trimmed.get(summary.path, frozenset()),
                "subjects": ts_branch_tests.kept_subject_titles(
                    summary.original_content, grammar, flag_key, kept, flag_default or ts_tests.FlagDefault()
                ),
            }
        content, renamed = rename(
            summary.content, _grammar_of(summary.path, language), flag_key, kept, stored, **extra
        )
        relative = os.path.relpath(summary.path, repo_dir)
        rows.extend(_stale_premises(relative, own, renamed))
        if not renamed:
            result.append(summary)
            continue
        Path(summary.path).write_text(content, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, content))
        rows.extend(
            (relative, ts_tests.RENAMED_TEST, f"{old}\n{new}") for old, new in renamed
        )
    # A file holding a premise that nothing else in the run edited is in no
    # summary: renamed on the same terms as the deletion judges it.
    seen = {os.path.abspath(summary.path) for summary in result}
    for path, titles in premises.items():
        if not folded or os.path.abspath(path) in seen or rename is not ts_tests.rename_kept_titles:  # identity: a function
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not _judged_unchanged(text, path, language, flag_key, folded):
            continue

        def stored_here(name: str = os.path.basename(path)) -> bool:
            nonlocal snapshots
            if snapshots is None:
                snapshots = ts_tests.stored_snapshot_names(repo_dir)
            return name in snapshots

        content, renamed = rename(
            text, _grammar_of(path, language), flag_key, kept, stored_here, premises=titles
        )
        rows.extend(_stale_premises(os.path.relpath(path, repo_dir), titles, renamed))
        if not renamed:
            continue
        Path(path).write_text(content, encoding="utf-8")
        result.append(Rewrite(path, text, content))
        rows.extend(
            (os.path.relpath(path, repo_dir), ts_tests.RENAMED_TEST, f"{old}\n{new}") for old, new in renamed
        )
    return result, tuple(rows)


def _stale_premises(
    relative: str, premises: frozenset[str], renamed: list[tuple[str, str]]
) -> list[tuple[str, str, str]]:
    """A ``stale premise title`` row for each premise title the rename left as
    it was: named, so no title saying the flag is off is left unmentioned."""
    done = {old for old, _new in renamed}
    return [(relative, ts_tests.STALE_PREMISE, title) for title in sorted(premises - done)]


def _refuse_unresolved_doubles(unresolved: dict[str, list[str]], display_name: str, flag_key: str) -> None:
    """Refuse when a test double answers the accessor by key in a shape the
    pass could not resolve: the fold would leave it and its tests running the
    removed branch, or rewrite its specification into one that fails."""
    if not unresolved:
        return
    raise UnsafeRewriteError(
        f"the {display_name} transform refused flag {flag_key!r}: a test double "
        "answers the flag accessor by flag key, which the removal cannot resolve; "
        "remove the flag from the tests first ("
        + "; ".join(f"{path}: {'; '.join(texts)}" for path, texts in sorted(unresolved.items()))
        + ")",
        refused=sorted(unresolved),
        discarded=[],
    )


def _resolved_keys(texts: dict[str, frozenset[str]]) -> dict[str, frozenset[str]]:
    return {str(Path(path).resolve()): each for path, each in texts.items()}


def _reader_key_texts(
    resolution: cross_file_keys.Resolution, paths: list[str]
) -> dict[str, frozenset[str]]:
    """Per reader among ``paths``, the argument texts that mean this flag's
    key: ``FlagKeys.NewCheckout``."""
    found: dict[str, frozenset[str]] = {}
    described = _described_key_texts(resolution, paths)
    for path in paths:
        resolved = str(Path(path).resolve())
        spelled = _php_reference_text if path.endswith(".php") else _reference_text
        texts = {spelled(ref) for ref in resolution.readers.get(resolved, ())} | described.get(path, frozenset())
        if texts:
            found[path] = frozenset(texts)
    return found


def _described_key_texts(
    resolution: cross_file_keys.Resolution, paths: list[str]
) -> dict[str, frozenset[str]]:
    """Per file among ``paths``, the key as a test double spells it there. C#: a
    mock setup naming the key (``Setup(x => x.IsEnabled(Keys.X))``) is an
    expression tree, no read; PHP: a Pennant write
    (``Feature::deactivate(Voucher::class)``) is none either. The resolution
    proved what each names all the same."""
    described: dict[str, set[str]] = {}
    for refusal in resolution.refusals:
        if refusal.described:
            described.setdefault(str(Path(refusal.path).resolve()), set()).add(refusal.described)
    found = {path: described.get(str(Path(path).resolve())) for path in paths}
    return {path: frozenset(texts) for path, texts in found.items() if texts}


def _php_test_file(path: str, repo_dir: str) -> bool:
    """Whether ``path`` holds test code only: a test, or a file beside tests."""
    parts = Path(os.path.relpath(path, Path(repo_dir).resolve())).parts
    return parts[-1].endswith(("Test.php", "TestCase.php")) or any(p.lower() in ("test", "tests") for p in parts[:-1])


def _pennant_pins_left(
    summaries,
    paths: list[str],
    flag_key: str,
    treatment: bool,
    accessors: tuple[str, ...],
    key_texts: Mapping[str, frozenset[str]],
    repo_dir: str,
    gated: bool = False,
) -> tuple[tuple[str, str, str], ...]:
    """A row per line of a kept PHP test that still sets the flag to the
    removed value (:func:`mock_stubs.pennant_pins_left`), for the customer to
    run. Only once a read was folded: until then nothing about it changed. Or
    where a route is ``gated`` on the flag, which the customer is told to take
    out by hand."""
    if not gated and not any(
        mock_stubs.folded_a_read(s.original_content, s.content, _grammar_of(s.path, "php"), accessors)
        for s in summaries
        if s.original_content != s.content
    ):
        return ()
    texts = {str(Path(path).resolve()): found for path, found in key_texts.items()}
    held = {str(Path(s.path).resolve()): s for s in summaries}
    rows = []
    for path in sorted({str(Path(p).resolve()) for p in paths} | set(held)):
        summary = held.get(path)
        if summary is not None and file_deletion.deleted(summary):
            continue
        try:
            source = summary.content if summary is not None else Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line, call, reach in mock_stubs.pennant_pins_left(
            source, flag_key, treatment, texts.get(path, ()), _php_test_file(path, repo_dir)
        ):
            note = "it sets the removed value" + (f" for {reach}" if reach else "")
            rows.append((os.path.relpath(path, Path(repo_dir).resolve()), indirect_assertions.TEST_TO_RUN, f"{line}\n{call}\n{note}"))
    return tuple(rows)


def _php_mock_lines(doubles) -> dict[str, list[str]]:
    """Per file, the stubs and verifications deleted from its PHP tests."""
    lines: dict[str, list[str]] = {}
    for p in doubles:
        if isinstance(p, mock_stubs.Prepass) and p.language == "php":
            for path, removals in p.removals.items():
                texts = [r.text for r in removals if r.kind in (mock_stubs.STUB, mock_stubs.VERIFICATION)]
                if texts:
                    lines.setdefault(str(Path(path).resolve()), []).extend(texts)
    return lines


def _setups_to_run(summaries, setups: list[tuple], repo_dir: str) -> tuple[tuple[str, str, str], ...]:
    """A row per C# Moq setup, ``(path, text read, line index, statement,
    check)``, that a ``VerifyAll()`` may check (:meth:`cs_moq_reach.Reach.may_check`),
    ``check`` being that call's ``(path, text read, line index, path shown)``;
    both lines as they stand now."""
    now = {os.path.abspath(str(s.path)): s for s in summaries}
    maps: dict[tuple[str, str], Callable[[int], int | None]] = {}

    def line_now(path: str, before: str, line: int) -> int | None:
        summary = now.get(os.path.abspath(path))
        if summary is None:
            return line
        if file_deletion.deleted(summary):
            return None
        if (path, before) not in maps:
            maps[path, before] = _line_map(before, summary.content)
        return maps[path, before](line)

    rows = []
    for path, before, line, statement, (checked_in, text, checked_at, shown) in setups:
        at, check = line_now(path, before, line), line_now(checked_in, text, checked_at)
        if at is None or check is None:
            continue
        why = (
            f"`VerifyAll` at `{shown}:{check + 1}` may check this setup: it may fail if this call was the only one "
            "the setup answered"
        )
        rows.append((os.path.relpath(path, repo_dir), indirect_assertions.TEST_TO_RUN, f"{at + 1}\n{statement}\n{why}"))
    return tuple(dict.fromkeys(rows))


def _line_map(before: str, after: str) -> Callable[[int], int | None]:
    """Where each line of ``before`` stands in ``after``, both counted from 0;
    ``None`` for one that was removed."""
    old, new = before.splitlines(), after.splitlines()
    opcodes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()

    def now(line: int) -> int | None:
        for tag, i1, i2, j1, j2 in opcodes:
            if i1 <= line < i2:
                if tag == "equal":
                    return j1 + line - i1
                return min(j1 + line - i1, j2 - 1) if tag == "replace" else None
        return None

    return now


def _php_mocks_lost(
    summaries, doubles, flag_key: str, treatment: bool, accessors: tuple[str, ...],
    key_texts: Mapping[str, frozenset[str]], resolution: cross_file_keys.Resolution, repo_dir: str,
) -> tuple[tuple[str, str, str], ...]:
    """A row per kept PHP test that lost a mock's line and may fail for it
    (:func:`mock_stubs.php_tests_losing_mocks`). ``call_left`` refused where a
    call surely needs the mock; any other mention of the flag left may be one."""
    removed = {
        path: mocks for path, texts in _php_mock_lines(doubles).items()
        if (mocks := [t for _, t in {("", t) for t in texts} - set(mock_stubs.pennant_lines([("", t) for t in texts]))])
    }
    if not removed:
        return ()
    survivor = php_surviving_reads.first(repo_dir, flag_key, resolution)
    where = survivor.split(" `")[0] if survivor is not None else None
    texts = {str(Path(path).resolve()): found for path, found in key_texts.items()}
    now = {str(Path(s.path).resolve()): s for s in summaries}
    before: dict[str, str] = {}
    for p in doubles:
        if isinstance(p, mock_stubs.Prepass) and p.language == "php":
            for path, source in p.originals.items():
                before.setdefault(str(Path(path).resolve()), source)
    rows = []
    for path, lines in sorted(removed.items()):
        summary = now.get(path)
        if summary is not None and file_deletion.deleted(summary):
            continue
        try:
            after = summary.content if summary is not None else Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line, text, why in mock_stubs.php_tests_losing_mocks(
            before.get(path, after), after, lines, flag_key, treatment, accessors, texts.get(path, ()), where
        ):
            rows.append((
                os.path.relpath(path, Path(repo_dir).resolve()), indirect_assertions.TEST_TO_RUN, f"{line}\n{text}\n{why}"
            ))
    return tuple(rows)


def _php_predictions_left(
    summaries, doubles, flag_key: str, accessors: tuple[str, ...], key_texts: Mapping[str, frozenset[str]], repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """A row per prediction left in a PHP test of a call the application made
    only on the way to the read (:func:`mock_stubs.php_predictions_left`)."""
    removed = _php_mock_lines(doubles)
    if not removed:
        return ()
    texts = {str(Path(path).resolve()): found for path, found in key_texts.items()}
    methods: set[str] = set()
    for s in summaries:
        path = str(Path(s.path).resolve())
        if s.original_content != s.content and path not in removed:
            kept = mock_stubs.php_calls_before_reads(s.content, flag_key, accessors, texts.get(path, ()))
            methods |= mock_stubs.php_calls_before_reads(s.original_content, flag_key, accessors, texts.get(path, ())) - kept
    return tuple(
        (
            os.path.relpath(s.path, repo_dir), indirect_assertions.TEST_TO_RUN,
            f"{line}\n{text}\nit expects a call the code made on the way to the flag's read",
        )
        for s in summaries
        if not file_deletion.deleted(s)
        for line, text in mock_stubs.php_predictions_left(s.content, removed.get(str(Path(s.path).resolve()), ()), methods)
    )


def _reference_text(ref: cross_file_keys.KeyReference) -> str:
    """How the read spells the key: ``FlagKeys.NewCheckout``."""
    if ref.accessor == "nameof()":
        return f"nameof({ref.owner}.{ref.member})"
    return ".".join(p for p in (ref.owner, ref.member, ref.accessor) if p)


def _php_reference_text(ref: cross_file_keys.KeyReference) -> str:
    """The same in PHP: ``Keys::NOTICE``, ``Key::Notice->value``, ``NOTICE``."""
    named = f"{ref.owner}::{ref.member}" if ref.owner else ref.member
    return f"{named}->{ref.accessor}" if ref.accessor else named


def _external_keys(
    language: str, resolution: cross_file_keys.Resolution, proven: list[str]
) -> dict[str, frozenset[str]]:
    """Per proven Kotlin reader, the argument texts that mean this flag's key.

    Empty for every other language: their readers are folded by generated
    reader rules, not by a pre-pass.
    """
    if language != "kt":
        return {}
    return {
        path: frozenset(
            ".".join(p for p in (ref.owner, ref.member, ref.accessor) if p)
            for ref in resolution.readers[str(Path(path).resolve())]
        )
        for path in proven
    }


def _remove_never_read_entries(
    summaries, resolution: cross_file_keys.Resolution, repo_dir: str
) -> tuple[list, cross_file_keys.Resolution, tuple[tuple[str, str, str], ...]]:
    """Delete the enum entry of a Kotlin flag nothing reads, and its ``when``
    arms; see :mod:`flag_cleanup.kt_unread_entries`. Only a run that changes
    nothing else: the flag has no read to fold."""
    if any(s.original_content != s.content for s in summaries):
        return summaries, resolution, ()
    held = {str(Path(s.path).resolve()): s for s in summaries}

    def current(path: str) -> str:
        found = held.get(str(Path(path).resolve()))
        return found.content if found is not None else Path(path).read_text(encoding="utf-8")

    outcome = kt_unread_entries.remove(resolution, repo_dir, current)
    if outcome is None:
        return summaries, resolution, ()
    # Asked again right before the first write: nothing is written through a
    # symlink or out of the checkout, and one bad path writes nothing at all.
    if not all(outcome.writable(path) for path in outcome.texts):
        logger.warning("keeping the never-read enum entry: a file it would edit is a symlink or lies outside the checkout")
        return summaries, resolution, ()
    befores = {path: current(path) for path in outcome.texts}
    result = []
    for path, text in outcome.texts.items():
        Path(path).write_text(text, encoding="utf-8")
        found = held.get(str(Path(path).resolve()))
        result.append(Rewrite(found.path if found is not None else path, befores[path], text))
    covered = {str(Path(r.path).resolve()) for r in result}
    kept = [s for s in summaries if str(Path(s.path).resolve()) not in covered]
    return kept + result, outcome.resolution, outcome.rows


def _drop_stranded_key_imports(summaries, resolution: cross_file_keys.Resolution) -> list:
    """Remove from each rewritten Kotlin reader the key imports it no longer uses."""
    if not resolution.readers:
        return summaries
    result = []
    for summary in summaries:
        if (
            summary.original_content == summary.content
            or str(Path(summary.path).resolve()) not in resolution.readers
        ):
            result.append(summary)
            continue
        cleaned = cross_file_kotlin.drop_stranded_imports(
            summary.content, resolution.declarations
        )
        if cleaned == summary.content:
            result.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, cleaned))
    return result


def _rewrite_python_key_imports(
    summaries, resolution: cross_file_keys.Resolution, repo_dir: str
) -> list:
    """Rewrite each Python reader's import of a key constant its folds stranded."""
    if not resolution.readers:
        return summaries
    result = []
    for summary in summaries:
        resolved = str(Path(summary.path).resolve())
        if summary.original_content == summary.content or resolved not in resolution.readers:
            result.append(summary)
            continue
        visible = tuple(d for d in resolution.declarations if d.path != resolved)
        cleaned = cross_file_python.rewrite_stranded_imports(
            resolved, summary.content, visible, repo_dir
        )
        if cleaned == summary.content:
            result.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        result.append(Rewrite(summary.path, summary.original_content, cleaned))
    return result


def _without_dropped(
    resolution: cross_file_keys.Resolution, dropped: tuple[tuple[str, int, int, str], ...]
) -> cross_file_keys.Resolution:
    """``resolution`` for the report, without the one mention of the entry
    each dropped override held: its line may hold others, which stay."""
    if not dropped:
        return resolution
    gone = Counter((Path(path).resolve(), named) for path, _line, named, _text in dropped)
    paths = {path for path, _named in gone}
    left = []
    for refusal in resolution.refusals:
        place = (Path(refusal.path).resolve(), refusal.line)
        if refusal.entry and refusal.reason == cross_file_keys.NOT_A_READ and place[0] in paths and gone[place]:
            gone[place] -= 1
        else:
            left.append(refusal)
    return replace(resolution, refusals=tuple(left))


def _settle_dart_overrides(
    summaries,
    paths: list[str],
    accessors: tuple[str, ...],
    negated: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
    repo_dir: str,
    treatment: bool,
) -> tuple[list, tuple[tuple[str, int, int, str], ...]]:
    """Apply :func:`dart_override_pins.settle`. With each override dropped:
    ``(path, line, line naming the entry, "call\\nvalue")``, by the lines of
    the file before the run, as the findings about it give them."""
    if not any(s.original_content != s.content for s in summaries):
        return summaries, ()
    dropped: list[tuple[str, int, int, str]] = []
    result = list(summaries)
    held = {str(Path(s.path).resolve()): i for i, s in enumerate(result)}
    opposite = frozenset(rule_synthesis.plain_name(n) for n in negated)
    names = tuple(dict.fromkeys([*(rule_synthesis.plain_name(a) for a in accessors), *opposite]))
    for edit in dart_override_pins.settle(repo_dir, paths, names, opposite, resolution, treatment):
        git_ops.before_writing([edit.path])
        Path(edit.path).write_bytes(edit.after.encode("utf-8"))
        index = held.get(str(Path(edit.path).resolve()))
        if index is None:
            result.append(Rewrite(edit.path, edit.before, edit.after))
        else:
            result[index] = Rewrite(result[index].path, result[index].original_content, edit.after)
        original = edit.before if index is None else result[index].original_content
        dropped.extend((edit.path, *row) for row in dart_override_pins.overrides(original, names, resolution))
    return result, tuple(dropped)


def _rewrite_dart_key_imports(
    summaries, resolution: cross_file_keys.Resolution, repo_dir: str
) -> list:
    """Trim or delete each Dart reader's import of a key constant its folds
    stranded. A part's imports are its library's, so that file is edited."""
    if not resolution.readers:
        return summaries
    result = list(summaries)
    held = {str(Path(s.path).resolve()): i for i, s in enumerate(result)}
    for summary in summaries:
        resolved = str(Path(summary.path).resolve())
        if summary.original_content == summary.content or resolved not in resolution.readers:
            continue
        library = cross_file_dart.part_library(resolved, summary.content, repo_dir)
        target = resolved if library is None else str(library)
        index = held.get(target)
        if index is None:
            with open(target, encoding="utf-8", newline="") as handle:
                before = current = handle.read()
            path = target
        else:
            before, current, path = result[index].original_content, result[index].content, result[index].path
        visible = tuple(d for d in resolution.declarations if d.path != target)
        cleaned = cross_file_dart.rewrite_stranded_imports(
            target, current, visible, resolution.readers[resolved], repo_dir
        )
        if cleaned == current:
            continue
        # A part's library may be no candidate of the run, so it is brought
        # under the flag's undo here. ``newline=""``: CRLF stays CRLF.
        git_ops.before_writing([path])
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(cleaned)
        if index is None:
            held[target] = len(result)
            result.append(Rewrite(path, before, cleaned))
        else:
            result[index] = Rewrite(path, before, cleaned)
    return result


def _barrel_resolver(repo_dir: str):
    """``(from_file, specifier) -> file`` as the TypeScript profile resolves it."""
    from flag_cleanup import cross_file_ts

    stop = cross_file_ts._stop_for(repo_dir)
    return lambda from_file, specifier: cross_file_ts._resolve(
        str(Path(from_file).resolve()), specifier, stop, workspace=True
    )


def _key_constant_locals(
    resolution: cross_file_keys.Resolution, language: str
) -> dict[str, frozenset[str]]:
    """Per proven TypeScript-family reader (resolved), the local names its
    plain reads of a key constant from another file are spelled with."""
    if not cross_file_keys.family(language) & {"ts", "tsx", "js"}:
        return {}
    return {
        path: names
        for path, refs in resolution.readers.items()
        if (names := frozenset(r.member for r in refs if r.owner is None and r.declaration is None))
    }


#: Languages whose run is refused when it rewrites nothing while a read of a
#: key constant is left (:func:`_refuse_held_reads`). The others still end such
#: a run as "nothing to change", with the read named in the log only.
_REFUSES_HELD_READS = frozenset({"csharp"})


def _standing_key_reads(repo_dir: str, flag_key: str, accessors: Iterable[str]) -> dict[str, list[tuple[int, str]]]:
    """Every call of an accessor (or the SDK's own read) in a C# file, Razor
    component or view of the checkout, ignored ones included, that takes the
    flag's key as an argument: the literal, a string constant of the checkout
    holding it, or a local the file binds to either. ``{path: [(line, text)]}``.

    Asked only of a run that rewrote nothing, by text: whatever kept such a
    call from folding, the flag is still read there, and the run must say so
    rather than end as "nothing to change"."""
    from flag_cleanup import cross_file_csharp, cs_stub_receivers

    names = {rule_synthesis.plain_name(a).rsplit(".", 1)[-1] for a in accessors if a}
    names |= set(cross_file_csharp._READ_CALLEES)
    names.discard("")
    if not names:
        return {}
    root = source_index.checkout_root(repo_dir)
    literal = {f'"{flag_key}"', f'@"{flag_key}"'}
    consts = set(mock_stubs._checkout_key_names(root, flag_key))
    declared = re.compile(
        rf'\b(?:const|static\s+readonly)\s+string\s+@?(\w+)\s*=\s*@?"{re.escape(flag_key)}"\s*;'
    )
    texts: dict[str, str] = {}
    for file in source_index.files(root, (".cs", ".razor", ".cshtml"), with_ignored=True):
        try:
            texts[str(file.path)] = Path(file.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    for path, text in texts.items():
        if path.endswith(".cs"):
            consts.update(declared.findall(text))
    # `Owner.Name` spells the key only when a type `Owner` holds a constant
    # `Name` of the key; another type's constant of the same name, holding
    # another value, does not. A qualifier the checkout declares no type of
    # (an alias, a `using static`) is judged by the name alone.
    owned = _key_const_owners(texts, flag_key)
    foreign = _other_keys_consts(texts, flag_key)
    types = set(cs_stub_receivers._type_index(root))
    call = re.compile(r"(?<![\w$])(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")\s*(?:<[^<>()]*>)?\s*\(")

    def spells(argument: str, aliases: set[str]) -> bool:
        argument = re.sub(r"^\s*@?\w+\s*:(?!:)", "", argument).strip()
        argument = re.sub(r"\s+", "", argument)
        argument = re.sub(r"^this\.", "", argument)
        # Interpolated or concatenated: any piece spelling the key.
        if argument.startswith(("$", "@$")):
            if argument.lstrip("@$") == f'"{flag_key}"':
                return True
            holes = re.findall(r"\{([^{}]+?)(?:[,:][^{}]*)?\}", argument)
            return any(spells(h, aliases) for h in holes)
        if "+" in argument:
            pieces = re.findall(r'@?"(?:[^"\\]|\\.)*"|(?:@?\w+\.)*@?\w+', argument)
            return any(p != argument and spells(p, aliases) for p in pieces)
        last = argument.rsplit(".", 1)[-1].lstrip("@")
        if argument in literal:
            return True
        if re.fullmatch(r"(?:@?\w+\.)*@?\w+", argument) is None:
            return False
        if argument in aliases:
            return True
        if place is not None and argument.lstrip("@") in consts and foreign(*place, argument.lstrip("@")):
            return False
        if "." in argument:
            owner = argument.rsplit(".", 2)[-2].lstrip("@")
            if owner in types:
                return (owner, last) in owned
        return last in consts

    #: ``(path, offset)`` of the call being judged.
    place: tuple[str, int] | None = None

    # A field or property holding the key (`string Key => Keys.Migration;`,
    # `readonly string _key = …;`, `Key { get; } = …;`), in any file.
    members: set[str] = set()
    member = re.compile(
        r"\b(?:string|String)\s+@?(\w+)\s*(?:=>\s*([^;]+?)\s*;|\{\s*get\s*(?:=>\s*([^;]+?)\s*;|;)[^}]*\}"
        r"\s*(?:=\s*([^;]+?)\s*;)?|=\s*([^;]+?)\s*;)"
    )
    for _ in range(3):
        for text in texts.values():
            for m in member.finditer(text):
                if re.search(r"\bconst\s+$", text[max(0, m.start() - 40):m.start()]):
                    continue  # a constant: judged by its owner above
                value = next((g for g in m.groups()[1:] if g), None)
                if value is not None and spells(value, members):
                    members.add(m.group(1))
    # A method some call hands an argument spelling the key: its parameters
    # may hold the key wherever they go.
    def arguments_at(text: str, opened: int) -> list[str]:
        depth, at, part, parts = 0, opened, "", []
        while at < len(text):
            ch = text[at]
            if ch in "([{":
                depth += 1
                if depth == 1:
                    at += 1
                    continue
            elif ch in ")]}":
                depth -= 1
                if depth == 0:
                    parts.append(part)
                    break
            if ch == "," and depth == 1:
                parts.append(part)
                part = ""
            else:
                part += ch
            at += 1
        return parts

    header = re.compile(r"\b(\w+)\s*(?:<[^<>()]*>)?\s*\(([^()]*)\)\s*(?:\{|=>)")
    invoked = re.compile(r"(?<![\w$.])(?:\w+\s*\.\s*)?(\w+)\s*(?:<[^<>()]*>)?\s*\(")
    takers: set[str] = set()
    for _ in range(3):
        grown = False
        for text in texts.values():
            for m in invoked.finditer(text):
                if m.group(1) in takers or m.group(1) in names:
                    continue
                if any(spells(a, members) for a in arguments_at(text, m.end() - 1)):
                    takers.add(m.group(1))
                    grown = True
        if not grown:
            break

    def parameters_of_takers(text: str, at: int) -> set[str]:
        """The parameters of the nearest method header before ``at`` whose
        name is a taker."""
        heads = [h for h in header.finditer(text, 0, at) if h.group(1) not in ("if", "while", "for", "foreach", "switch", "catch", "using", "lock")]
        if not heads or heads[-1].group(1) not in takers:
            return set()
        return set(re.findall(r"(\w+)\s*(?:=[^,]*)?(?:,|$)", heads[-1].group(2)))

    found: dict[str, list[tuple[int, str]]] = {}
    for path, text in sorted(texts.items()):
        if not call.search(text):
            continue

        aliases: set[str] = set()
        local = re.compile(r"\b(?:var|string|const\s+string)\s+@?(\w+)\s*=\s*([^;]+?)\s*;")
        for _ in range(3):
            aliases |= {m.group(1) for m in local.finditer(text) if spells(m.group(2), aliases | members)}
        aliases |= members
        for match in call.finditer(text):
            place = (path, match.start())
            opened = match.end() - 1
            depth, at, part, parts = 0, opened, "", []
            while at < len(text):
                ch = text[at]
                if ch in "([{":
                    depth += 1
                    if depth == 1:
                        at += 1
                        continue
                elif ch in ")]}":
                    depth -= 1
                    if depth == 0:
                        parts.append(part)
                        break
                if ch == "," and depth == 1:
                    parts.append(part)
                    part = ""
                else:
                    part += ch
                at += 1
            held = aliases | parameters_of_takers(text, match.start())
            if any(spells(p, held) for p in parts):
                line = text.count("\n", 0, match.start()) + 1
                found.setdefault(path, []).append((line, text.splitlines()[line - 1].strip()))
    return found


def _key_const_owners(texts: dict[str, str], flag_key: str) -> set[tuple[str, str]]:
    """``(type, constant)`` for every string constant of the key in the C#
    files of ``texts``, by the type declaration that encloses it."""
    owned: set[tuple[str, str]] = set()
    needle = f'"{flag_key}"'
    for path, text in texts.items():
        if not path.endswith(".cs") or needle not in text:
            continue
        root = syntax._parse(text, "csharp")
        for const in key_const.key_consts(root, text.encode("utf-8"), "csharp", flag_key):
            node = const.name_nodes[0] if const.name_nodes else None
            while node is not None and node.type not in (
                "class_declaration", "struct_declaration", "record_declaration", "interface_declaration"
            ):
                node = node.parent
            name = node.child_by_field_name("name") if node is not None else None
            if name is not None:
                owned.add((name.text.decode("utf-8", "replace"), const.name))
    return owned


_CS_TYPES = ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")
#: Where a name in C# can only be read. Any other place may bind it.
_CS_READ_PLACES = frozenset({"argument", "attribute_argument", "binary_expression", "interpolation", "return_statement"})


def _cs_may_bind(node: Node, name: str) -> bool:
    """Whether some place in ``node`` may bind ``name``: any mention of it
    not standing in :data:`_CS_READ_PLACES`."""
    pending = [node]
    while pending:
        node = pending.pop()
        if node.child_count == 0:
            if node.text.decode("utf-8", "replace").lstrip("@") == name and (
                node.parent is None or node.parent.type not in _CS_READ_PLACES
            ):
                return True
        else:
            pending.extend(node.children)
    return False


def _cs_const_value(member: Node, name: str) -> str | None:
    """The plain string literal the ``const`` field ``member`` sets ``name``
    to, ``None`` for anything else."""
    if member.type != "field_declaration" or not any(c.type == "modifier" and c.text == b"const" for c in member.children):
        return None
    declarators = [d for c in member.named_children if c.type == "variable_declaration" for d in c.named_children
                   if d.type == "variable_declarator"]
    if len(declarators) != 1:
        return None
    named = declarators[0].child_by_field_name("name")
    value = next((c for c in declarators[0].named_children if c.type == "string_literal"), None)
    if named is None or value is None or named.text.decode("utf-8", "replace").lstrip("@") != name:
        return None
    text = value.text.decode("utf-8", "replace")
    return None if "\\" in text else text[1:-1]


def _other_keys_consts(texts: dict[str, str], flag_key: str) -> Callable[[str, int, str], bool]:
    """``(path, character offset, name)`` -> whether the bare ``name`` is
    PROVEN to mean a constant holding another value there: a type around the
    place declares it as a ``const`` set to another plain string, once, and
    nothing between the two may give the name another meaning. A type passed
    on the way that has a base list, is ``partial`` or may bind the name
    itself ends the walk unproven, since saying "another key's" of a read of
    this flag would hide it."""
    roots: dict[str, Node] = {}

    def foreign(path: str, at: int, name: str) -> bool:
        if not path.endswith(".cs"):
            return False
        if path not in roots:
            roots[path] = syntax._parse(texts[path], "csharp")
        # A name may be spelled with a Unicode escape, which no text comparison sees.
        if roots[path].has_error or re.search(r"\\[uU][0-9A-Fa-f]{4}", texts[path]):
            return False
        offset = len(texts[path][:at].encode("utf-8"))
        node = roots[path].named_descendant_for_byte_range(offset, offset)
        member = None  # the member of the type around the place that holds it
        while node is not None:
            if node.type in _CS_TYPES:
                body = node.child_by_field_name("body")
                members = body.named_children if body is not None else []
                values = [v for v in (_cs_const_value(m, name) for m in members) if v is not None]
                header = [c for c in node.children if body is None or c.id != body.id]
                if member is not None and _cs_may_bind(member, name) or any(_cs_may_bind(c, name) for c in header):
                    return False
                if values:
                    conditional = any(m.type.startswith("preproc") and _cs_may_bind(m, name) for m in members)
                    return len(values) == 1 and values[0] != flag_key and not conditional
                if (
                    any(c.type == "base_list" or (c.type == "modifier" and c.text == b"partial") for c in node.children)
                    or _cs_may_bind(node, name)
                ):
                    return False
            if node.type != "declaration_list":
                member = node
            node = node.parent
        return False

    return foreign


def _refuse_held_reads(
    resolution: cross_file_keys.Resolution,
    withheld: dict[str, str],
    repo_dir: str,
    display_name: str,
    flag_key: str,
    standing: dict[str, list[tuple[int, str]]] | None = None,
) -> None:
    """Refuse a run that changed nothing while a read of a key constant
    stands unfolded: one of another file's constant the resolution could not
    fold (:attr:`cross_file_keys.Resolution.held_reads`), or one in a file
    whose own constant Gate 2 withheld (``withheld``: path to the line
    :func:`key_const_kept.withheld_message` logged for it).

    Left alone it would end as "nothing to change", although the flag is
    still read: a refusal must never be spelled the way nothing matched is.
    Each file is named with the read and what kept its file from folding.
    """
    def reported(path: str) -> str:
        """What the resolution reported in ``path``, by line."""
        resolved = str(Path(path).resolve())
        return "; ".join(
            dict.fromkeys(
                f"line {r.line} ({r.reason}): `{r.text}`"
                for r in sorted(resolution.refusals, key=lambda r: r.line)
                if str(Path(r.path).resolve()) == resolved
            )
        )

    def elsewhere() -> str:
        """Every mention the resolution reported, by file and line: what keeps
        a declaration it blocks without a refusal in the declaring file."""
        return "; ".join(
            dict.fromkeys(
                f"{os.path.relpath(r.path, repo_dir)}:{r.line} ({r.reason}): `{r.text}`"
                for r in sorted(cross_file_keys.listed(resolution), key=lambda r: (r.path, r.line))
            )
        )

    reasons: dict[str, str] = {}
    for path, message in withheld.items():
        why = reported(path)
        kept_by = "" if why or not _is_blocked(resolution, path) else elsewhere()
        reasons[path] = message.removeprefix(f"{path}: ") + (
            f" (reported in the file: {why})" if why
            else f" (the declaration is kept for: {kept_by})" if kept_by
            else ""
        )
    for path in sorted({row.path for row in resolution.held_reads}):
        reads = "; ".join(
            f"line {row.line}: `{row.text}`" for row in resolution.held_reads if row.path == path
        )
        why = reported(path)
        reasons[path] = (
            f"reads the flag through a key constant declared in another file ({reads}), and "
            "that read is left unfolded, because "
            + (
                f"the file also names the constant where this run cannot prove a read ({why})"
                if why
                else "the file is outside what this run rewrites"
            )
        )
    for path, calls in (standing or {}).items():
        if any(str(Path(p).resolve()) == str(Path(path).resolve()) for p in reasons):
            continue
        reasons[path] = "still calls the flag's accessor with an argument spelling its key, unrewritten (" + "; ".join(
            f"line {line}: `{text}`" for line, text in calls
        ) + ")"
    refused = sorted(reasons)
    named = "; ".join(f"{os.path.relpath(path, repo_dir)} {reasons[path]}" for path in refused)
    raise UnsafeRewriteError(
        f"the {display_name} transform refused flag {flag_key!r}: nothing was rewritten, "
        f"but a read of the flag stands: {named}",
        refused=refused,
        discarded=[],
        reasons=reasons,
    )


def _proven_readers(
    resolution: cross_file_keys.Resolution, paths: list[str]
) -> list[str]:
    """The resolution's proven readers, spelled as they are in ``paths``.

    A reader missing from ``paths`` (outside what the caller let the engine
    touch) is left out; :func:`_resolve_cross_file` keeps every declaration
    when that happens.
    """
    by_resolved = {str(Path(p).resolve()): p for p in paths}
    return [by_resolved[r] for r in sorted(resolution.readers) if r in by_resolved]


def _refuse_unrewritten_readers(
    resolution: cross_file_keys.Resolution,
    covered: Iterable[str],
    repo_dir: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] = (),
) -> None:
    """Refuse the flag when a proven reader of a configured sibling file type
    (a ``.tsx`` reader of a ``.ts`` key constant) is not one this pass rewrites.

    Only this pass folds a read of a constant its own file type declares, and
    :func:`candidate_files` leaves such a reader to its own pass when that file
    also holds the key, or a constant another file type declares, in code. Its
    own pass rewrites the rest of the file but not this read, which then stays
    while the flag's other reads, overrides and tests go: a partial removal.
    A reader of a file type the run does not configure stays the user's to
    leave, reported as the reason the declaration is kept, as before; so does
    every reader when the caller did not name the run's languages.

    Only the TypeScript family's runs refuse. Ruby and ERB form a family too,
    but a view left to the ERB run is the partial removal it always was
    (reported, the declaration kept); that is a separate decision.
    """
    if language not in _TS_FAMILY_RUNS:
        return
    configured = _RUN_LANGUAGES.get()
    others = (cross_file_keys.family(language) & configured) - {language}
    if not others:
        return
    rewritten = {str(Path(p).resolve()) for p in covered}
    stuck: dict[str, str] = {}
    patterns: tuple[re.Pattern[str], re.Pattern[str]] | None = None
    for path, refs in sorted(resolution.readers.items()):
        if path in rewritten or not any(_language_spec(o).owns(path) for o in others):
            continue
        if patterns is None:
            wrappers = wrapper_inline.profile(language) is not None
            patterns = tuple(  # type: ignore[assignment]
                cross_file_keys.mention_pattern(names)
                for names in _sibling_claims(Path(repo_dir), sorted(others), flag_key, accessors, wrappers)
            )
        why = _SIBLING_HOLDS.get((language, flag_key, os.path.realpath(path)))
        if why is None:
            try:
                why = _sibling_hold(Path(path).read_text(encoding="utf-8"), path, flag_key, *patterns)
            except (OSError, UnicodeDecodeError):
                why = "could not be read"
        names = ", ".join(f"`{n}`" for n in sorted({r.member for r in refs}))
        stuck[path] = (
            f"reads the flag through {names}, which only the {_language_spec(language).display_name} "
            "pass can fold, but this pass was not handed the file"
            + (f": it {why}, so its own pass takes it and keeps that read" if why else ", so the read would stay")
        )
    if stuck:
        raise UnsafeRewriteError(
            f"the {_language_spec(language).display_name} transform refused flag {flag_key!r}: a reader "
            "of its key constant would keep its read ("
            + "; ".join(f"{os.path.relpath(path, repo_dir)}: {why}" for path, why in stuck.items()) + ")",
            refused=sorted(stuck),
            discarded=[],
            reasons=stuck,
        )


def _resolve_cross_file(
    repo_dir: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    paths: list[str],
    with_const: list[str],
    without_const: list[str],
    *,
    treatment: bool | None = None,
    negated: tuple[str, ...] = (),
) -> tuple[
    cross_file_keys.Resolution,
    list[str],
    frozenset[str],
    list[str],
    list[str],
    list[str],
]:
    """Resolve key constants read from other files, and regroup the engine's files.

    Returns ``(resolution, reader_paths, reader_const, regained, with_const,
    without_const)``:

    * ``reader_paths`` -- the proven readers, for the reader invocation. Only
      when this language ships ``<base>_xconst.toml``; otherwise a reader stays
      in the Gate 2 group it was already in.
    * ``regained`` -- declaring files Gate 2 withheld only because another file
      reads their constant, which the resolution has now proven deletable. They
      move to the const group, and only if every proven reader is in
      ``reader_paths`` (one the reader invocation does not rewrite would be
      left pointing at nothing) and the file still passes the in-file Gate 2
      check. Kotlin has no reader invocation: its sentinel pre-pass folds a
      proven read wherever the reader sits, so there every proven reader has
      to be among the files handed to the transform instead, and each stays
      in its Gate 2 group. A declaring file that is also
      a reader is never regained, so the reader invocation never needs the
      const rules for a file whose declaration it would delete.
    * ``reader_const`` -- the readers Gate 2 allowed the const rules for (a
      reader that also holds the key may declare constants of its own).

    Every file that neither holds the key nor is a proven reader leaves both
    groups: it is in ``paths`` for the undo snapshot alone.
    """
    key_paths = _key_paths(paths, flag_key)
    # The files this run can write, which is where a barrel's line for a
    # constant can be removed (see :mod:`flag_cleanup.ts_barrels`).
    editable = ts_barrels.editable.set(frozenset(str(Path(p).resolve()) for p in paths))
    ts_barrels.judged.set(set())  # read back by `ts_barrels.apply`
    # A negated accessor's read is proven like any other here; its reader
    # rule writes the opposite literal (`_reader_rules`), and the dead-branch
    # reasoning leaves its branches alone (`cross_file_keys.NEGATED_READS`).
    negating = cross_file_keys.NEGATED_READS.set(frozenset(rule_synthesis.plain_name(n) for n in negated))
    try:
        resolution = cross_file_keys.resolve(
            repo_dir, language, flag_key, key_paths, (*accessors, *negated), treatment=treatment
        )
        if language == "go" and resolution.blocked and go_setters.declared() and not resolution.kept_by_setters:
            # A declaration some refusal keeps (a `.Fallback()` read, say)
            # still means something to a setter of it: deleting the setter on
            # its own would change what the kept code does. So the setters
            # stay mentions, like any other, and the declaration stays.
            with go_setters.suspended():
                resolution = cross_file_keys.resolve(
                    repo_dir, language, flag_key, key_paths, accessors, treatment=treatment
                )
    finally:
        cross_file_keys.NEGATED_READS.reset(negating)
        ts_barrels.editable.reset(editable)
    proven = _proven_readers(resolution, paths)
    template = RULES_DIR / f"{_language_spec(language).rule_base}_xconst.toml"
    reader_paths = proven if template.exists() else []

    # The readers this run rewrites. Kotlin's are covered by the pre-pass's
    # external keys, which `_transform_flag` builds from exactly `proven`.
    covered = proven if language == "kt" else reader_paths
    _refuse_unrewritten_readers(resolution, covered, repo_dir, language, flag_key, accessors)
    # Every other proven reader -- one in another file type of the family, or
    # outside the files handed to the transform -- keeps its read, so it keeps
    # the declaration, and is reported as the reason.
    resolution = cross_file_keys.report_uncovered(
        resolution, covered, _language_spec(language).extensions
    )
    # A profile whose readers fold only with a deletable declaration drops
    # every reader an uncovered one keeps (see
    # `Profile.readers_need_deletable`); for every other profile this keeps
    # the lists as they are.
    still = set(resolution.readers)
    proven = [p for p in proven if str(Path(p).resolve()) in still]
    reader_paths = [p for p in reader_paths if str(Path(p).resolve()) in still]
    covered = [p for p in covered if str(Path(p).resolve()) in still]
    regained: list[str] = []
    if len(covered) == len(resolution.readers):
        deletable = resolution.deletable
        proven_set = set(proven)
        for path in without_const:
            if str(Path(path).resolve()) not in deletable or path in proven_set:
                continue
            source = Path(path).read_text(encoding="utf-8")
            if _const_safe_at(path, source, language, flag_key, accessors, treatment):
                regained.append(path)
    elif resolution.readers:
        logger.info(
            "%d proven reader(s) of a key constant are outside the files this "
            "run rewrites, so every declaration is kept",
            len(resolution.readers) - len(covered),
        )

    # A declaring file some refusal keeps loses the const rules, whatever the
    # in-file gate decided: that gate asks only whether another file spells
    # the constant's name AND its owner, and a subclass reading it bare, say,
    # spells only the name. The refusal is what the pull request reports as
    # the reason the declaration stayed, so it has to stay.
    withheld = [p for p in with_const if _is_blocked(resolution, p)]
    with_const = [p for p in with_const if p not in withheld]
    without_const = without_const + withheld
    # A declaring file no other file names is the in-file gate's alone: its
    # own findings are the reason it stays only where that gate kept it too.
    if resolution.home_findings:
        folding = {str(Path(p).resolve()) for p in with_const}
        resolution = replace(
            resolution,
            refusals=resolution.refusals
            + tuple(r for r in resolution.home_findings if r.path not in folding),
        )

    keyed = set(key_paths)
    readers = set(reader_paths)
    reader_const = frozenset(p for p in with_const if p in readers)
    stays = keyed | set(proven)
    with_const = [p for p in with_const + regained if p in stays and p not in readers]
    without_const = [
        p for p in without_const if p not in regained and p in stays and p not in readers
    ]
    return resolution, reader_paths, reader_const, regained, with_const, without_const


def _delete_feature_classes(
    summaries: list,
    resolution: cross_file_keys.Resolution,
    reader_paths: Iterable[str],
    unprocessable: Iterable[str],
    repo_dir: str,
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[cross_file_keys.Refusal, ...]]:
    """Delete the file of each feature class the resolution proved deletable.

    A feature class is deletable once every mention of it in the repository
    is a proven read (``resolution.deletable``) and every proven reader was
    rewritten: none of them is one the engine could not process. Its file
    goes only when the class is all it holds; a class sharing its file is
    kept and reported at its declaration, so the pull request says why it
    stayed. Returns the summaries, a ``bindings`` row per deleted class, and
    the refusals for the classes kept.
    """
    from flag_cleanup import cross_file_php_features

    classes = [
        d
        for d in resolution.declarations
        if d.kind == cross_file_keys.FEATURE_CLASS and not d.third_party
    ]
    if not classes:
        return summaries, (), ()
    stuck = {str(Path(p).resolve()) for p in unprocessable}
    if stuck & ({str(Path(p).resolve()) for p in reader_paths} | set(resolution.readers)):
        return summaries, (), ()
    gone: list[str] = []
    rows: list[tuple[str, str, str]] = []
    kept: list[cross_file_keys.Refusal] = []
    for decl in classes:
        if decl.path not in resolution.deletable or decl.path in stuck:
            continue
        try:
            source = Path(decl.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not cross_file_php_features.deletable_alone(source, decl) or _composer_names(
            decl.path, repo_dir
        ):
            line, text = next(
                (
                    (number, each.strip())
                    for number, each in enumerate(source.splitlines(), start=1)
                    if re.search(rf"\bclass\s+{re.escape(decl.name)}\b", each, re.IGNORECASE)
                ),
                (1, ""),
            )
            kept.append(
                cross_file_keys.Refusal(decl.path, line, cross_file_keys.UNSUPPORTED_FORM, text)
            )
            continue
        gone.append(decl.path)
        rows.append(
            (
                os.path.relpath(decl.path, repo_dir),
                cross_file_php_features.REMOVED_FEATURE_CLASS,
                f"{decl.name}::class",
            )
        )
    if gone:
        summaries = file_deletion.delete(summaries, gone, Rewrite)
    return summaries, tuple(rows), tuple(kept)


def _composer_names(path: str, repo_dir: str) -> bool:
    """Whether a ``composer.json`` between ``path`` and the checkout's root
    names the file (a ``files`` or ``classmap`` autoload entry), which
    deleting it would break."""
    name = Path(path).name
    root = Path(repo_dir).resolve()
    for parent in Path(path).resolve().parents:
        manifest = parent / "composer.json"
        try:
            if manifest.is_file() and name in manifest.read_text(encoding="utf-8"):
                return True
        except (OSError, UnicodeDecodeError):
            return True
        if parent == root:
            break
    return False


def _is_blocked(resolution: cross_file_keys.Resolution, path: str) -> bool:
    """Whether a refusal keeps a declaration in ``path`` (see ``Resolution.blocked``)."""
    return str(Path(path).resolve()) in resolution.blocked


def _refused_at(resolution: cross_file_keys.Resolution | None, path: str) -> bool:
    """Whether the cross-file resolution reports a refusal in ``path`` itself
    (an owner reflecting over itself, a module handed on whole)."""
    if resolution is None:
        return False
    resolved = str(Path(path).resolve())
    return any(r.path == resolved for r in resolution.refusals)


def _refuse_unproven_saga_calls(spec: _Language, paths, accessors, flag_key: str) -> None:
    """Refuse the flag when a file holds ``yield call(<accessor>, KEY)`` whose
    ``call`` is not shown to be redux-saga's (:mod:`flag_cleanup.ts_saga_calls`)."""

    def parse(path: str):
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if "call" not in text:
            return None
        return ts_syntax._parse(text, ts_flag_maps._language(path))

    found = ts_saga_calls.refusals(paths, accessors, flag_key, parse)
    if found:
        raise UnsafeRewriteError(
            f"the {spec.display_name} transform refused flag {flag_key!r}: "
            + "; ".join(f"{path}: {why}" for path, why in sorted(found.items())),
            refused=sorted(found),
            discarded=[],
            reasons=found,
        )


def _refuse_map_writes(spec: _Language, repo_dir: str, flag_key: str, treatment: bool) -> None:
    """Refuse the flag when :func:`ts_flag_maps.refusals` finds the key written or
    spelled where a `flag-maps` fold cannot account for it. Asked before the engine.

    An entry forcing the flag off in a listed map (:mod:`ts_forced_off`) goes
    with a flag removed as off, and refuses one removed as on."""
    forced = ts_forced_off.entries(checkout_root(repo_dir), flag_key)
    if forced and treatment:
        reasons = {
            e.path: f"line {e.line}: `{e.table}` is given the flag forced off, which a removal keeping it on cannot honour"
            for e in reversed(forced)
        }
        raise UnsafeRewriteError(
            f"the {spec.display_name} transform refused flag {flag_key!r}: the code forces the flag off ("
            + "; ".join(f"{path}: {why}" for path, why in sorted(reasons.items())) + ")",
            refused=sorted(reasons),
            discarded=[],
            reasons=reasons,
        )
    # A test's proven pin (`ts_test_pins`) is stripped like a literal one.
    pins = ts_test_pins.entries(checkout_root(repo_dir), flag_key)
    map_refusals = ts_flag_maps.refusals(checkout_root(repo_dir), flag_key, exempt_entries=[*forced, *pins])
    if map_refusals:
        raise UnsafeRewriteError(
            f"the {spec.display_name} transform refused flag {flag_key!r}: the key is also written "
            "or spelled where a `flag-maps` fold cannot account for it ("
            + "; ".join(f"{path}: {why}" for path, why in sorted(map_refusals.items())) + ")",
            refused=sorted(map_refusals),
            discarded=[],
            reasons=map_refusals,
        )


def _key_paths(paths: list[str], flag_key: str) -> list[str]:
    return [
        p
        for p in paths
        if _names_key(Path(p).read_text(encoding="utf-8", errors="replace"), flag_key, p)
    ]


@dataclass(frozen=True)
class _ReaderGroup:
    """The readers that share one set of proven references, and their rules.

    A clone matches its reference by TEXT alone -- the bare ``K`` of
    ``import { NAME as K }``, the ``ns`` of ``import * as ns`` -- and that text
    means the constant only in the file it was proven in. Another reader can
    bind the same text to something else entirely (``const K = "other"``), so
    each reader is run under the clones of its own references and no others.

    A reader whose text lacks the key needs the base seeds' key hole removed,
    or the engine skips the file (``keyless``). One whose text holds the key
    too needs them as shipped, or its own direct reads are left standing
    (``keyed``).
    """

    paths: frozenset[str]
    keyless: str
    keyed: str


@dataclass(frozen=True)
class _ReaderRules:
    """The rule texts for the reader invocations, and which reader gets which.

    A keyed reader also gets the const rules when Gate 2 allowed them.
    """

    groups: tuple[_ReaderGroup, ...]
    keyed_paths: frozenset[str]
    const_paths: frozenset[str]


def _reader_rules(
    spec: _Language,
    flag_key: str,
    rules_file: Path,
    accessors: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
    reader_paths: list[str],
    reader_const: frozenset[str],
    *,
    reader_entries: list | None = None,
) -> _ReaderRules | None:
    """The rules each reader of the key constant runs under. A proven entry in
    a reader (a map forced off with an imported key, :mod:`ts_forced_off`)
    gets its delete rule added for the readers holding it: the entry rules run
    only over the files spelling the key."""
    if not reader_paths:
        return None
    entry_rules: dict[str, str] = {}
    for entry in reader_entries or ():
        for path in reader_paths:
            if os.path.realpath(path) == os.path.realpath(entry.path):
                entry_rules[path] = ts_defaults_tables.rule_text(
                    (RULES_DIR / "ts_defaults_template.toml").read_text(encoding="utf-8"),
                    [e for e in reader_entries if os.path.realpath(e.path) == os.path.realpath(path)],
                )
    template = (RULES_DIR / f"{spec.rule_base}_xconst.toml").read_text(encoding="utf-8")
    positional = _key_position_templates_for(RULES_DIR / f"{spec.rule_base}_xconst.toml")
    # `flags[KEY]` with KEY a proven reference: the `flag-maps` clones.
    flag_maps = tuple(sorted(ts_flag_maps.names())) if spec.rule_base == "ts" else ()
    base = rules_file.read_text(encoding="utf-8")
    keyed = frozenset(_key_paths(reader_paths, flag_key))
    # The wrapper pass's sentinel, when a reader also calls a keyless wrapper
    # this run inlines (see `rule_synthesis.cross_file_key_rules`'s `marked`).
    sentinel = kotlin_sentinel.sentinel_for(flag_key)
    # Grouped by the exact set of references each reader was proven to make,
    # so readers proven alike still share one invocation, and by whether the
    # reader carries a wrapper mark.
    by_refs: dict[tuple[frozenset, bool], list[str]] = {}
    for path in reader_paths:
        refs = resolution.readers[str(Path(path).resolve())]
        marked = sentinel in Path(path).read_text(encoding="utf-8", errors="replace")
        by_refs.setdefault(
            (frozenset((r.owner, r.member, r.accessor, r.provider) for r in refs), marked, entry_rules.get(path, "")),
            [],
        ).append(path)
    groups: list[_ReaderGroup] = []
    for (_refs, marked, extra), paths in by_refs.items():
        refs = [
            ref
            for path in paths
            for ref in resolution.readers[str(Path(path).resolve())]
        ]
        groups.append(
            _ReaderGroup(
                paths=frozenset(paths),
                keyless=rule_synthesis.cross_file_key_rules(
                    base, template, refs, accessors=accessors, marked=marked,
                    positional_text=positional, flag_maps=flag_maps,
                ) + ("\n" + extra if extra else ""),
                keyed=rule_synthesis.cross_file_key_rules(
                    base, template, refs, accessors=accessors, strip_key_hole=False,
                    marked=marked, positional_text=positional, flag_maps=flag_maps,
                ) + ("\n" + extra if extra else ""),
            )
        )
    return _ReaderRules(
        groups=tuple(groups),
        keyed_paths=keyed,
        const_paths=reader_const & keyed,
    )


#: Languages whose key constant, kept by a mention elsewhere, keeps its reads
#: folding. A Rails view or a request spec reaches a concern whole so often that
#: without this a Ruby key constant would almost never fold. A Go or Python test
#: seeding a store with the constant does the same. A Go constant cannot be
#: assigned at all; a Ruby or Python one can, which `_rewrites_constants` asks.
_FOLDS_KEPT_CONSTANTS = frozenset({"ruby", "go", "python"})

#: Languages whose key constant folds its reads whatever else uses the name
#: (a log line, a Remote Config defaults map entry), when it provably holds the
#: key at every read: the declaration stays, so the other uses keep resolving.
#: See :mod:`flag_cleanup.key_const_kept`.
_FOLDS_ANY_KEPT_CONSTANT = key_const_kept.FOLDS_ANY_KEPT_CONSTANT

#: What replaces a Ruby constant at run time without spelling its name. Spelled
#: anywhere in a checkout, a kept constant may not hold the key when it is read.
_CONSTANT_WRITES = re.compile(r"\b(?:const_set|remove_const)\b")


def _execute_groups(
    *,
    with_const: list[str],
    without_const: list[str],
    const_rules_file: Path,
    collected: list,
    reader_paths: Iterable[str] = (),
    reader_rules: _ReaderRules | None = None,
    kept_declarations: Iterable[str] = (),
    own_rules: Mapping[str, str] | None = None,
    **kwargs,
) -> list:
    """Run the engine over both Gate 2 groups, collecting every summary.

    Two invocations rather than one because the const-propagation rules are
    withheld from the files Gate 2 distrusts; an empty group is skipped.

    ``collected`` is extended IN PLACE and must be owned by the caller. That is
    not a style choice: the first group's rewrites are already on disk when the
    second group panics, so the caller needs those summaries to roll them back.
    Returning them instead loses them on exactly the path that needs them —
    which is the regression `test_an_engine_panic_in_the_second_group_rolls_back
    _the_first` exists to catch, and did.

    ``own_rules`` holds, per file, the clones for the reads it makes of its own
    key constant through the owner: put in front of that file's const rules,
    in an invocation of its own. Every other file runs as it did.
    """
    for group, use_const_rules in ((with_const, True), (without_const, False)):
        if not group:
            continue
        for own, members in own_file_keys.grouped(group, own_rules or {}):
            with _in_front(own, const_rules_file if use_const_rules else None) as const_file:
                _execute_each_grammar(collected, paths=members, const_rules_file=const_file, **kwargs)
    kept_declarations = list(kept_declarations)
    if kept_declarations:
        with tempfile.TemporaryDirectory(prefix="ff-const-reads-") as scratch:
            reads_only = Path(scratch) / const_rules_file.name
            reads_only.write_text(
                rule_synthesis.without_rules(
                    const_rules_file.read_text(encoding="utf-8"), "delete_flag_key_"
                ),
                encoding="utf-8",
            )
            for own, members in own_file_keys.grouped(kept_declarations, own_rules or {}):
                with _in_front(own, reads_only) as const_file:
                    _execute_each_grammar(collected, paths=members, const_rules_file=const_file, **kwargs)
    reader_paths = list(reader_paths)
    if reader_paths and reader_rules is not None:
        _execute_readers(reader_paths, reader_rules, const_rules_file, collected, kwargs, own_rules or {})
    return collected


@contextlib.contextmanager
def _in_front(own: str, const_rules_file: Path | None) -> Iterator[Path | None]:
    """``const_rules_file`` itself when ``own`` is empty, or a copy with the
    ``own`` rules first (seeds fire in declaration order). For a file that runs
    without const rules (None), ``own`` alone."""
    if not own:
        yield const_rules_file
        return
    with tempfile.TemporaryDirectory(prefix="ff-own-const-") as scratch:
        joined = Path(scratch) / "own_const.toml"
        rest = "" if const_rules_file is None else const_rules_file.read_text(encoding="utf-8")
        joined.write_text(f"{own}\n{rest}", encoding="utf-8")
        yield joined


def _execute_each_grammar(
    collected: list, *, paths: list[str], language: str, **kwargs
) -> None:
    """:func:`_execute` once per grammar among ``paths``, extending ``collected``.

    Every path is of ``language`` except a cross-file reader of a sibling file
    type, which the engine must be handed under its own grammar: the
    ``typescript`` language silently skips a ``.tsx`` file, and the JSX rules
    are a compile error under it. ``collected`` is extended after each
    invocation, for the reason :func:`_execute_groups` gives.
    """
    by_grammar: dict[str, list[str]] = {}
    for path in paths:
        by_grammar.setdefault(_grammar_of(path, language), []).append(path)
    for grammar, members in by_grammar.items():
        overrides: dict[str, object] = {}
        if grammar != language:
            overrides = {"piranha_language": _LANGUAGES[grammar].piranha_id}
        collected.extend(_execute(paths=members, **{**kwargs, **overrides}))


def _execute_readers(
    reader_paths: list[str],
    rules: _ReaderRules,
    const_rules_file: Path,
    collected: list,
    kwargs: dict,
    own_rules: Mapping[str, str],
) -> None:
    """The third invocation: proven cross-file readers, under the reader rules.

    Run once per :class:`_ReaderGroup`, so no reader is handed another
    reader's clones. A reader without the key gets no entry rules either: every
    one of them is a seed holding the key hole, and one such seed is enough for
    the engine to skip a file that lacks the key.
    """
    with tempfile.TemporaryDirectory(prefix="flag-cleanup-xconst-") as tmp:
        for index, group in enumerate(rules.groups):
            members = [p for p in reader_paths if p in group.paths]
            if not members:
                continue
            keyless = [p for p in members if p not in rules.keyed_paths]
            keyed_const = [
                p for p in members if p in rules.keyed_paths and p in rules.const_paths
            ]
            keyed_plain = [
                p
                for p in members
                if p in rules.keyed_paths and p not in rules.const_paths
            ]
            keyless_file = Path(tmp) / f"xconst_rules_{index}.toml"
            keyless_file.write_text(group.keyless, encoding="utf-8")
            keyed_file = Path(tmp) / f"xconst_keyed_rules_{index}.toml"
            keyed_file.write_text(group.keyed, encoding="utf-8")
            invocations = (
                (keyless, keyless_file, None, {**kwargs, "entries_rules_file": None}),
                (keyed_const, keyed_file, const_rules_file, kwargs),
                (keyed_plain, keyed_file, None, kwargs),
            )
            for paths, rules_file, const_file, group_kwargs in invocations:
                if not paths:
                    continue
                for own, own_paths in own_file_keys.grouped(paths, own_rules):
                    with _in_front(own, const_file) as fronted:
                        _execute_each_grammar(
                            collected,
                            paths=own_paths,
                            const_rules_file=fronted,
                            **{**group_kwargs, "rules_file": rules_file},
                        )


def _execute_ctor_param_rules(
    paths: list[str],
    language: str,
    rules_text: str,
    repo_dir: str,
    widths: Mapping[str, int] | None = None,
) -> list:
    """Run the rendered constructor-parameter rules over ``paths``, once per grammar.

    A run of its own, after the fold: only the declaring files and the proven
    callers, with no const, JSX, entry or edge rules beside it. Returns the
    engine's summaries of the files it changed. See
    :mod:`flag_cleanup.ctor_param_removal`.

    ``widths`` gives a file the widest line the engine may join a parameter or
    argument list onto when these deletions leave it one element; it reaches
    the engine as that file's ``print_width`` fact. A file without one keeps
    the layout the deletion left.
    """
    facts = {
        os.path.abspath(path): [{"print_width": str(width)}]
        for path, width in (widths or {}).items()
    }
    collected: list = []
    with tempfile.TemporaryDirectory(prefix="flag-cleanup-ctor-") as tmp:
        rules_file = Path(tmp) / "ctor_rules.toml"
        rules_file.write_text(rules_text, encoding="utf-8")
        by_grammar: dict[str, list[str]] = {}
        for path in paths:
            by_grammar.setdefault(_grammar_of(path, language), []).append(path)
        for grammar, members in sorted(by_grammar.items()):
            spec = _LANGUAGES[grammar]
            collected.extend(
                _execute(
                    paths=members,
                    piranha_language=spec.piranha_id,
                    rules_file=rules_file,
                    const_rules_file=None,
                    edges_file=Path(tmp) / "no_edges.toml",
                    substitutions={},
                    argument_flags=_load_argument_flags(spec.rule_base),
                    flag_key="(constructor parameters)",
                    repo_dir=repo_dir,
                    file_facts={
                        path: facts[os.path.abspath(path)]
                        for path in members
                        if os.path.abspath(path) in facts
                    },
                )
            )
    return collected


def _quarantine_and_retry(
    paths: list[str],
    language: str,
    flag_key: str,
    run_groups,
    accessors: tuple[str, ...] = (),
    *,
    repo_dir: str | None = None,
    reader_paths: Iterable[str] = (),
    regained: Iterable[str] = (),
    proven: Iterable[str] = (),
    blocked: frozenset[str] = frozenset(),
    treatment: bool | None = None,
    kept_declarations: Iterable[str] = (),
) -> tuple[list, list[str]]:
    """Find the file(s) the engine cannot process, then transform the rest.

    An abort is all-or-nothing per INVOCATION, so one unprocessable file used to
    abandon the whole flag — permanently, on every future run. Measured against a
    real repository: a single file using `satisfies`, a `const` type parameter,
    `accessor` and `using` (all valid, all TypeScript 4.9-5.2) made every flag in
    that repository unproposable, because the engine's bundled grammar is older
    than the source. Neither escape hatch helped — `ignore` silences a *flag*,
    not a *file*, and `directories` only works if the file sits in a separable
    subtree. That is most current TypeScript repositories.

    This re-runs one file at a time to find which of them the engine chokes on.
    The survivors are then transformed together, and the offenders are RETURNED
    rather than swallowed: they hold a live read this tool did not remove, so
    they belong in the same "still references this flag, not processed" caveat
    that an unsupported extension earns, in the log and in the pull-request body.

    Deliberately reached only on the abort path. The batched run is the fast one,
    and paying N invocations per flag on every run to pre-empt a rare failure
    would be the wrong trade.

    Note what is NOT softened: Gate 1's :class:`UnsafeRewriteError` still
    abandons the whole flag. The two failures mean different things — an abort is
    "the engine cannot represent this file", which is a non-rewrite much like an
    unsupported extension, while a Gate 1 refusal is "our rules produced
    something bad for a file we did understand", and that one must never become a
    partial removal.

    Nor is every abort the first kind. Only the engine's refusal to read a file
    (:data:`_UNREADABLE_INPUT`) is; any other abort — its post-rewrite syntax
    self-check, its reserved-word check — is the second kind raised from inside
    the engine: it read the file, rewrote it, and rejected what it wrote. A
    probe that ends that way stops the whole flag, exactly as a Gate 1 refusal
    does.

    A file that DECLARES a key constant the run keeps (``kept_declarations``)
    is not quarantinable: readers in other files were judged against that
    declaration, so withholding it would fold their reads against a constant
    nobody could read. It is probed first and ALONE, and one the engine cannot
    parse refuses the flag by name. Probed alone because the declarations ride
    every engine invocation, so one that cannot be read used to fail every
    other file's probe too and take the whole batch down as "unprocessable".
    """
    readers = frozenset(reader_paths)
    declarations = [str(p) for p in kept_declarations]
    for declaration in declarations:
        probe: list = []
        try:
            run_groups(
                collected=probe, with_const=[], without_const=[], kept_declarations=[declaration]
            )
        except PiranhaTransformError as abort:
            if _UNREADABLE_INPUT not in str(abort):
                raise
            raise PiranhaTransformError(
                f"{declaration} declares a key constant for {flag_key!r} and cannot "
                "be parsed, so the reads of it in other files cannot be removed "
                "soundly. Nothing was written for this flag; fix the file's syntax "
                f"or exclude it. Engine message: {abort}"
            ) from (abort.__cause__ or abort)
        finally:
            _restore(probe)
    regained_set = frozenset(regained)

    def unblocked(group: list[str]) -> tuple[list[str], list[str]]:
        """``group`` split into (not kept by a refusal, kept by one)."""
        kept = [p for p in group if str(Path(p).resolve()) in blocked]
        return [p for p in group if p not in kept], kept

    allowed, withheld = _partition_by_const_safety(
        [p for p in paths if p not in readers], language, flag_key, accessors,
        repo_dir=repo_dir, treatment=treatment,
    )
    allowed, kept = unblocked(allowed)
    withheld = withheld + kept
    # The cross-file regrouping is part of the decision the real run made: a
    # proven reader goes to the reader invocation, and a regained declaring
    # file to the const group.
    const_ok = frozenset(allowed) | (regained_set & frozenset(withheld))
    survivors: list[str] = []
    unprocessable: list[str] = []
    for path in paths:
        if path in declarations:
            continue
        # Probed under the SAME Gate 2 decision the real run would make — which
        # is why `accessors` has to reach this far. Forcing the const rules on
        # here would abort for a file they were withheld from and quarantine it
        # for a reason the real run never had; computing the partition without
        # the accessors would do the mirror image, withholding from the probe a
        # file the real run cleans.
        one: dict[str, list[str]] = {"with_const": [path], "without_const": []}
        if path in readers:
            one = {"with_const": [], "without_const": [], "reader_paths": [path]}
        elif path not in const_ok:
            one = {"with_const": [], "without_const": [path]}
        probe: list = []
        try:
            run_groups(collected=probe, kept_declarations=[], **one)
        except PiranhaTransformError as abort:
            if _UNREADABLE_INPUT not in str(abort):
                # The engine READ this file — it refuses one it cannot, with
                # that message, before any rule runs — and then rejected its
                # own rewrite of it. That is a defect in the rewrite, not in
                # the source, so it gets the Gate 1 treatment: the whole flag
                # stops. Quarantining it would offer the other files as a
                # partial removal (or, with nothing else to rewrite, a clean
                # "no changes") and blame a grammar that read the file fine.
                # Chained to the engine's own panic, as `_execute` chains it.
                raise PiranhaTransformError(
                    f"the transform engine rewrote {path} while removing "
                    f"{flag_key!r} and then refused its own result. The file "
                    "parses; the rewrite of it is wrong, so nothing was "
                    f"written for this flag. Engine message: {abort}"
                ) from (abort.__cause__ or abort)
            unprocessable.append(path)
        else:
            survivors.append(path)
        finally:
            # Always, including after an abort: the probe is a question, not a
            # transform, and the real run below re-does the work for whatever
            # survived. Leaving a probe's bytes on disk would double-apply the
            # rewrite and put it outside the summaries Gate 1 later judges.
            _restore(probe)
    if not survivors:
        return [], unprocessable
    with_const, without_const = _partition_by_const_safety(
        [p for p in survivors if p not in readers], language, flag_key, accessors,
        repo_dir=repo_dir, treatment=treatment,
    )
    with_const, kept = unblocked(with_const)
    without_const = without_const + kept
    # A regained declaration may go only while every proven reader is still
    # being rewritten. One the engine could not process keeps reading it.
    # `proven` adds the readers a pre-pass folds in their own Gate 2 group
    # (Kotlin), which `reader_paths` never lists.
    if not (readers | frozenset(proven)) & frozenset(unprocessable):
        back = [p for p in without_const if p in regained_set]
        with_const = with_const + back
        without_const = [p for p in without_const if p not in back]
    groups: dict[str, list[str]] = {
        "with_const": with_const,
        "without_const": without_const,
    }
    if readers:
        groups["reader_paths"] = [p for p in survivors if p in readers]
    summaries: list = []
    try:
        run_groups(collected=summaries, **groups)
    except PiranhaTransformError:
        # A file that passed its own probe and then aborted in company. Nothing
        # sound is left to offer, so restore and let the caller report the abort.
        _restore(summaries)
        raise
    return summaries, unprocessable


def _write_generated_rules(
    destination: Path,
    rules_file: Path,
    const_rules_file: Path,
    accessors: tuple[str, ...],
    *,
    key_positions: dict[str, int | str] | None = None,
    async_accessors: frozenset[str] = frozenset(),
    flag_maps: tuple[str, ...] = (),
) -> tuple[Path, Path]:
    """Write accessor-extended copies of the rule files and return their paths.

    Copies rather than edits: the shipped rules are what the tests read and
    what a reader reviews, and a run that rewrote them in place would leave a
    customer's checkout of this image differing from the image.

    A missing const file is normal — only some languages have one — and is
    passed straight back so the caller's ``.exists()`` check still decides.

    A ``<base>_accessors.toml`` sibling, if present, supplies the blocks to
    CLONE in place of that file's own seed rules. Only Python has them, and
    only because its SDK read is generic over the flag's type: its seed anchors
    a boolean literal as the sole type evidence, which is right for
    ``variation`` and wrong for a wrapper that exists to hide that argument.
    Such a file is never staged into the engine's config directory, so it is
    inert unless something asks for it here. The lookup is by STEM, so
    ``python_const.toml`` finds ``python_const_accessors.toml`` and the const
    rules get the same treatment for the same reason.

    **The const file gets both treatments, and they are different questions.**
    ``with_accessor_guards`` extends a re-binding guard (which only a READ-const
    file has); ``with_accessor_const_rules`` clones the seed rules (which every
    KEY-const file has). Running only the first is #2730: a wrapper named in
    ``accessors`` could not reach a key hoisted to a constant, silently.
    Guards first, then clones, so a clone inherits an already-extended guard
    rather than needing its own pass -- no shipped file has both today, and this
    is the order that stays right when one does.
    """
    generated = destination / rules_file.name
    generated.write_text(
        rule_synthesis.with_flag_maps(
            rule_synthesis.with_accessors(
                rules_file.read_text(encoding="utf-8"),
                (*accessors, *sorted(async_accessors)),
                templates_text=_accessor_templates_for(rules_file),
                key_positions=key_positions,
                positional_text=_key_position_templates_for(rules_file),
                async_accessors=async_accessors,
            ),
            flag_maps,
            _key_position_templates_for(rules_file),
        ),
        encoding="utf-8",
    )
    if not const_rules_file.exists():
        return generated, const_rules_file
    generated_const = destination / const_rules_file.name
    generated_const.write_text(
        rule_synthesis.with_negated_const_rules(
            rule_synthesis.with_accessor_const_rules(
                rule_synthesis.with_flag_maps(
                    rule_synthesis.with_accessor_guards(
                        const_rules_file.read_text(encoding="utf-8"), accessors
                    ),
                    flag_maps,
                    _key_position_templates_for(const_rules_file),
                    before_trailing_rules=True,
                ),
                accessors,
                templates_text=_accessor_templates_for(const_rules_file),
                key_positions=key_positions,
                positional_text=_key_position_templates_for(const_rules_file),
            ),
            tuple(a for a in accessors if rule_synthesis.is_negated(a)),
        ),
        encoding="utf-8",
    )
    return generated, generated_const


def _accessor_templates_for(rules_file: Path) -> str | None:
    """The ``<stem>_accessors.toml`` beside ``rules_file``, or ``None``."""
    templates = rules_file.with_name(f"{rules_file.stem}_accessors.toml")
    return templates.read_text(encoding="utf-8") if templates.exists() else None


def _key_position_templates_for(rules_file: Path) -> str | None:
    """The ``<stem>_key_positions.toml`` beside ``rules_file``, or ``None``."""
    templates = rules_file.with_name(f"{rules_file.stem}_key_positions.toml")
    return templates.read_text(encoding="utf-8") if templates.exists() else None


#: The languages whose pre-pass exists only to mark keyless-wrapper calls.
_SPAN_ONLY_PREPASS = frozenset({"java", "csharp", "go", "ts", "tsx", "js", "python", "dart", "php", "blade", "ruby", "erb", "swift"})


def _sentinel_prepass(
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] = (),
    const_key_paths: frozenset[str] = frozenset(),
    external_keys: dict[str, frozenset[str]] | None = None,
    wrapper_spans: dict[str, tuple[kotlin_sentinel.Span, ...]] | None = None,
) -> kotlin_sentinel.SentinelPrePass | None:
    """The pre-pass this language needs, or ``None`` for the languages that don't.

    Kotlin always has one, and it is a workaround for a specific engine
    limitation rather than a general stage — see
    :mod:`flag_cleanup.kotlin_sentinel`. Java, C#, Go, Dart, PHP, Ruby, Swift and the TS family have one only when
    there are keyless-wrapper calls to mark (``wrapper_spans``, see
    :mod:`flag_cleanup.wrapper_inline`): it marks those and nothing else, and
    the sentinel rules in ``rules/java.toml``, ``rules/csharp.toml``,
    ``rules/go.toml``, ``rules/dart.toml``, ``rules/php.toml``, ``rules/ruby.toml``, ``rules/swift.toml`` and ``rules/ts.toml`` fold them. Keeping the decision in one function means the places `run_piranha`
    has to care about it all ask the same question.
    """
    spans = dict(wrapper_spans or {})
    if language in _SPAN_ONLY_PREPASS and spans:
        return kotlin_sentinel.SentinelPrePass(
            flag_key=flag_key,
            sentinel=kotlin_sentinel.sentinel_for(flag_key),
            extra_spans=spans,
            marks_reads=False,
        )
    if language != "kt":
        return None
    return kotlin_sentinel.SentinelPrePass(
        flag_key=flag_key,
        sentinel=kotlin_sentinel.sentinel_for(flag_key),
        accessors=accessors,
        const_key_paths=const_key_paths,
        external_keys=dict(external_keys or {}),
        extra_spans=spans,
    )


def _tidy_trailing_whitespace(summaries, language: str) -> list:
    """Re-emit every changed summary with stranded trailing whitespace removed.

    A no-op for a language or a file that produced none, in which case the
    original summary object is passed through untouched rather than copied.
    """
    tidied = []
    for summary in summaries:
        if summary.original_content == summary.content:
            tidied.append(summary)
            continue
        cleaned = strip_introduced_trailing_whitespace(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if cleaned == summary.content:
            tidied.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        tidied.append(Rewrite(summary.path, summary.original_content, cleaned))
    return tidied


def _collapse_blank_runs(summaries, language: str) -> list:
    """TypeScript family: shorten each run of blank lines a deletion made
    longer than the file had there (:func:`collapse_introduced_blank_runs`),
    which Prettier would otherwise report. Every other language's passes
    take the blank lines with what they delete."""
    if language not in _TS_GRAMMARS:
        return summaries
    tidied = []
    for summary in summaries:
        if summary.original_content == summary.content or file_deletion.deleted(summary):
            tidied.append(summary)
            continue
        cleaned = collapse_introduced_blank_runs(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if cleaned == summary.content:
            tidied.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        tidied.append(Rewrite(summary.path, summary.original_content, cleaned))
    return tidied


def _collapse_entry_double_spaces(summaries, language: str, entry_paths: set[str]) -> list:
    """Collapse the mid-line double space an entry deletion leaves.

    Only files the entry rules edited: every other deletion this tool makes
    is a statement or a branch, which never produces the shape, and a pass
    that looked at every rewritten file would be scanning for an artefact it
    cannot have made.
    """
    tidied = []
    for summary in summaries:
        if summary.original_content == summary.content or summary.path not in entry_paths:
            tidied.append(summary)
            continue
        cleaned = collapse_introduced_double_spaces(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if cleaned == summary.content:
            tidied.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        tidied.append(Rewrite(summary.path, summary.original_content, cleaned))
    return tidied


#: A carriage return that does not begin a CRLF: the one byte a file can hold
#: inside a token that the stray-`\r` tidy could mistake for its residue.
_LONE_CARRIAGE_RETURN = re.compile(r"\r(?!\n)")


def _collapse_carriage_returns(summaries, language: str, entry_paths: set[str]) -> list:
    """Drop the stray carriage return a whole-line deletion leaves in a CRLF file.

    The files the entry rules touched, every rewritten Python file, and every
    other rewritten file whose input held no LONE ``\r``. Any fold of an
    ``if`` leaves it, in every language, through the read rules alone: the
    kept branch's last line takes the ``\r`` of the line the fold removed
    (``return newPath(u);\r\r\n``). The guard that keeps a run inside a token
    asks for the grammar's LEAVES, and Dart's multi-line strings and PHP's
    heredocs hold bytes no leaf covers, so a ``\r`` inside one would be taken
    for whitespace. In a file where every ``\r`` began a ``\r\n`` that cannot
    matter: no token held a ``\r`` of its own, so a doubled one is a pair the
    transform broke. A file that did hold one is tidied only where the
    residue was measured, as before.

    A SEPARATE pass placed LAST, after the `;` strip — which is
    what makes it cover two residues rather than one. The engine leaves
    `},\r\r\n` directly (a whole-line deletion takes the line's `\n` and
    strands its `\r` on the line above), but the `;`-separated object type
    reaches the shape only once `strip_dangling_type_separators` has cut the
    dangling `;`: the engine hands over `{\r;\r\n`, which no `\r\r\n` rule
    can see. Running before that pass would fix the first and miss the second.

    Since engine 0.33.0 the engine keeps a file that was CRLF throughout CRLF
    through its own deletions and folds, so on such a file the first residue
    no longer arrives. The pass stays as defence in depth, and for the second.
    """
    tidied = []
    for summary in summaries:
        if summary.original_content == summary.content or not (
            summary.path in entry_paths
            or _grammar_of(summary.path, language) == "python"
            or _LONE_CARRIAGE_RETURN.search(summary.original_content) is None
        ):
            tidied.append(summary)
            continue
        cleaned = collapse_introduced_carriage_returns(
            summary.original_content, summary.content, _grammar_of(summary.path, language)
        )
        if cleaned == summary.content:
            tidied.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        tidied.append(Rewrite(summary.path, summary.original_content, cleaned))
    return tidied


def _strip_type_separators(summaries, language: str, entry_paths: set[str]) -> list:
    """TypeScript family only: drop the `;` a type-member deletion leaves dangling."""
    if language not in ("ts", "tsx", "js"):
        return summaries
    tidied = []
    for summary in summaries:
        if summary.original_content == summary.content or summary.path not in entry_paths:
            tidied.append(summary)
            continue
        cleaned = strip_dangling_type_separators(
            summary.content, _grammar_of(summary.path, language)
        )
        if cleaned == summary.content:
            tidied.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        tidied.append(Rewrite(summary.path, summary.original_content, cleaned))
    return tidied


def _fold_php_literals(summaries) -> list:
    """Finish the literal conditions the engine's PHP cascade cannot reach.

    One pass rather than the Python path's two: PHP has no binding to inline —
    the built-ins already do that — so the only thing left is the literal
    condition. See :mod:`flag_cleanup.php_fold` for which two shapes those are
    and why neither is expressible as a rule. The engine folds the
    ``switch (true)`` multi-way guard itself.
    """
    folded = []
    for summary in summaries:
        if summary.original_content == summary.content:
            folded.append(summary)
            continue
        # Before Gate 1, like every text pass.
        result = fold_php_literal_conditions(summary.original_content, summary.content)
        if result == summary.content:
            folded.append(summary)
            continue
        Path(summary.path).write_text(result, encoding="utf-8")
        folded.append(Rewrite(summary.path, summary.original_content, result))
    return folded


#: Rounds of (inline → re-run the engine) before the Python marker pass gives
#: up. A runaway guard only: every round deletes at least one binding and a
#: file holds finitely many, so it converges on its own. Chaining needs more
#: than one — `b = a or other` becomes a literal binding only once `a` has been
#: inlined and the engine has folded what that produced — but a second round
#: firing at all is already rare, and a file needing five is not a file this
#: tool should keep paying engine invocations for.
_MAX_MARKER_ROUNDS = 5


def _inline_python_bindings(
    before: str, after: str, marker: str, *, language: str, path: str | None = None, repo_dir: str | None = None
) -> str:
    del language  # one grammar; the signature matches the TypeScript inliner's
    inlined = inline_literal_bindings(before, after, marker)
    if inlined != after or path is None or repo_dir is None:
        return inlined
    # A private attribute the fold bound to a literal, when nothing outside its
    # class can see it (:mod:`flag_cleanup.python_attribute_fold`).
    return python_attribute_fold.inline_attribute_reads(before, after, marker, path=path, repo_dir=repo_dir)


def _inline_ts_bindings(
    before: str, after: str, marker: str, *, language: str, path: str | None = None, repo_dir: str | None = None
) -> str:
    """A local the fold bound to a literal (:mod:`flag_cleanup.ts_fold`), or,
    when there is none, a JSX prop it made one literal at every call site
    (:mod:`flag_cleanup.ts_constant_props`), or a private function's parameter
    it made one literal at every call (:mod:`flag_cleanup.ts_constant_params`).
    One of them per round: each refuses a file that already holds the marker.
    When none fires, the props, then the private function parameters, the run
    left unread are deleted (:mod:`flag_cleanup.ts_unread_props`,
    :func:`flag_cleanup.ts_constant_params.drop_unread_params`): those write
    no marker, and come last because a round of the others is usually what
    strands them. Last of all, a test helper's parameter every call now
    passes ``{}`` to (:func:`flag_cleanup.ts_constant_params.drop_empty_object_params`),
    which leaves ``flags={{}}`` for the passes after the engine."""
    inlined = ts_saga_yield.unwrap_yielded_literals(before, after, language, marker, path, repo_dir)
    if inlined != after:
        return inlined
    inlined = ts_fold.inline_literal_bindings(before, after, language, marker)
    if inlined != after:
        return inlined
    inlined = ts_constant_props.inline_constant_props(before, after, language, marker)
    if inlined != after:
        return inlined
    inlined = ts_constant_params.inline_constant_params(before, after, language, marker)
    if inlined != after:
        return inlined
    inlined = ts_unread_props.drop_unread_props(before, after, language)
    if inlined != after:
        return inlined
    inlined = ts_constant_params.drop_unread_params(before, after, language)
    if inlined != after:
        return inlined
    return ts_constant_params.drop_empty_object_params(before, after, language, path, repo_dir)


#: The languages whose post-engine inliner hands its result back to the engine
#: through a marker rule. Each needs that rule in its base rules file; a
#: language listed here without one would have every marker survive and every
#: such file unwound, which is safe and useless.
def _no_single_file_inline(
    before: str, after: str, marker: str, *, language: str, path: str | None = None, repo_dir: str | None = None
) -> str:
    """Java, Kotlin and Go have no single-file inliner: their one marker pass,
    a private helper's parameter, is proven across files (``_BOUND_ACROSS_FILES``)."""
    del before, marker, language, path, repo_dir
    return after


def _inline_ruby_bindings(
    before: str, after: str, marker: str, *, language: str, path: str | None = None, repo_dir: str | None = None
) -> str:
    """The reads of an instance variable the fold bound to a literal, where
    every write of it in the checkout stores that literal
    (:mod:`flag_cleanup.ruby_ivar_fold`). Ruby files only: an ERB template's
    instance variables are the controller's, and are never folded there."""
    if language != "ruby" or path is None or repo_dir is None or _grammar_of(path, language) != "ruby":
        return after
    return ruby_ivar_fold.inline_ivar_reads(before, after, marker, path=path, repo_dir=repo_dir)


_BOUND_LITERAL_INLINERS = {
    "python": _inline_python_bindings,
    "ruby": _inline_ruby_bindings,
    "ts": _inline_ts_bindings,
    "tsx": _inline_ts_bindings,
    "js": _inline_ts_bindings,
    "java": _no_single_file_inline,
    "kt": _no_single_file_inline,
    "go": _no_single_file_inline,
}


def _inline_exported_props(files, repo_dir: str, *, language: str, marker: str, in_run):
    """A prop of an exported component the fold made one literal at every
    element across the checkout (:mod:`flag_cleanup.ts_exported_props`)."""
    return ts_exported_props.inline_exported_props(files, language, marker, repo_dir, in_run)


def _inline_private_params(files, repo_dir: str, *, language: str, marker: str, in_run):
    """A private helper's parameter the fold made one literal at every call
    (:mod:`flag_cleanup.private_constant_params`). Java and Kotlin edit one
    file, Go every file of the package, but each proves its calls against the
    whole checkout, which only this hook is handed."""
    planned = private_constant_params.inline_across(files, repo_dir, language, marker, in_run)
    if planned:
        return planned
    # A private field the fold left assigned one literal in the constructor
    # (:mod:`flag_cleanup.jvm_constant_fields`): moved into the declaration,
    # where the engine's own field inline takes it.
    return jvm_constant_fields.inline_across(files, repo_dir, language, marker, in_run)


#: The languages with an inliner whose edit spans files, or whose proof needs
#: the checkout, run by :func:`_inline_bound_reads` in a round no single-file
#: inline used: the grammars with JSX, and the private helpers of Java, Kotlin
#: and Go.
_BOUND_ACROSS_FILES = {
    "tsx": _inline_exported_props,
    "js": _inline_exported_props,
    "java": _inline_private_params,
    "kt": _inline_private_params,
    "go": _inline_private_params,
}


#: A local bound to a boolean literal on a line of its own, as the inliners
#: of :func:`_inline_bound_reads` find it: ``const on = true;``, ``on = True``,
#: a trailing comment allowed (``x: str = True  # type: ignore[assignment]``).
_LITERAL_DECLARATION = re.compile(
    r"^[ \t]*(?:(?:export[ \t]+)?(?:const|let|var)[ \t]+)?([A-Za-z_$][\w$]*)[ \t]*(?::[^=\n]*)?="
    r"[ \t]*(?:true|false)[ \t]*;?[ \t]*(?:(?:#|//)[^\n]*)?\r?$",
    re.IGNORECASE | re.MULTILINE,
)


def _dropped_literal_bindings(previous: str, inlined: str) -> set[str]:
    """The names of the literal bindings ``previous`` holds and the inliner's
    ``inlined`` no longer does: each a binding of the folded read, inlined."""
    kept = Counter(m.group(1) for m in _LITERAL_DECLARATION.finditer(inlined))
    held = Counter(m.group(1) for m in _LITERAL_DECLARATION.finditer(previous))
    return {name for name, count in held.items() if count > kept[name]}


def _inline_bound_reads(
    summaries,
    *,
    inline,
    language: str,
    run_groups,
    with_const: list[str],
    marker: str,
    repo_dir: str,
    entries: tuple[tuple[str, str], ...],
    entry_paths: set[str],
    dead_loops: list[tuple[str, str]] | None = None,
    assertions: list[tuple[str, str, str]] | None = None,
    bound_reads: dict[str, set[str]] | None = None,
    inline_across=None,
):
    """Resolve reads the fold left bound to a local, through the engine (#3029).

    `python_fold.inline_literal_bindings` is the only way a read bound to a
    name is resolved at all — no rule of ours can do it, because the useful
    edit deletes the binding AND rewrites its references, two edits in
    different places — and it runs after the engine because it needs the whole
    file in hand. That placement is what broke: **Piranha's cascade is driven
    by edges from the rule that created a literal**, so a literal written by
    Python code once the engine has exited reaches no edge and stops where it
    lands. `use_legacy or other` became `True or other` while the identical
    read written INLINE folded to `True`.

    So the inliner substitutes a call to a marker instead of the literal, and
    this hands the result back to the engine, where `python.toml`'s marker rule
    creates the literal inside the cascade. A bound read then folds exactly
    like a direct one — which is the property to assert, and the reason there
    is no Python re-implementation of `boolean_expression_simplify` here: a
    second copy of the engine's cascade is what kept the TypeScript parenthesis
    defect alive in the engine for a full release, because the downstream copy
    was the one running.

    The TypeScript family runs the same loop with
    :func:`flag_cleanup.ts_fold.inline_literal_bindings`, for a different gap:
    its const rules inline a binding of the READ, but not one of an expression
    around it that only the fold turns into a literal (``const show = on ||
    x``). ``inline`` is whichever of the two the language uses.

    Five things are load-bearing:

    * **It runs inside the rule-file window**, before the engine's first pass
      is torn down, and BEFORE every text pass. Later would mean re-rendering
      the accessor clones, and it would also mean the whitespace tidy, the
      stranded-statement pass and the re-indent all judging content the engine
      was about to rewrite again.
    * **The per-round path list is narrowed to the files the inline changed.**
      The cost of this pass is one engine invocation per round, and a
      repository whose Python never binds a read pays nothing: nothing is
      staged, so nothing runs.
    * **A round that aborts puts its own files back and stops.** The engine's
      panic is per invocation, so the previous round's output is still the
      best answer available; leaving the marker text on disk instead would
      ship an identifier that does not exist.
    * **A marker that survives its round costs that FILE, not the run.** It
      means the engine did not consume something this pass wrote, which is the
      one outcome that must never reach a diff — and unwinding to the
      pre-inline content leaves the binding standing, which the residue gate
      then refuses loudly rather than quietly.
    * **Entries are accumulated per round rather than read once at the end.**
      `_flag_keyed_entries` needs the engine's summaries, and everything this
      returns for a changed file is a plain `Rewrite`, which carries no rule
      names. In practice a later round finds none — the first pass has already
      taken the registry lines — but reading them here costs nothing and does
      not depend on that staying true. ``dead_loops``, when given, is extended
      the same way with :func:`_engine_stranded`, and there a later round
      matters: ``while use:`` over a bound read only becomes ``while False:``
      once this pass has inlined it. ``bound_reads``, when given, gains per
      path the names whose literal binding a kept round dropped
      (:func:`_dropped_literal_bindings`), for the leading-comment pass.
    """
    const_group = set(with_const)
    originals = {s.path: s.original_content for s in summaries}
    current = {s.path: s for s in summaries}
    # A file whose marker the engine did not consume is unwound and then NOT
    # offered again. Without this it is staged, re-run and unwound once per
    # remaining round — the inline is deterministic, so every round reproduces
    # the round that just failed — which turns one bad file into
    # `_MAX_MARKER_ROUNDS` engine invocations that cannot succeed.
    declined: set[str] = set()

    for _ in range(_MAX_MARKER_ROUNDS):
        staged: dict[str, tuple[str, str]] = {}
        for path, summary in current.items():
            if summary.original_content == summary.content or path in declined:
                continue
            inlined = inline(
                summary.original_content,
                summary.content,
                marker,
                language=_grammar_of(path, language),
                path=path,
                repo_dir=repo_dir,
            )
            if inlined != summary.content:
                staged[path] = (summary.content, inlined)
        # Only when no single file had anything: an edit spanning files
        # (``inline_across``) is all or nothing, so it goes in a round of its
        # own, and a file it reaches that the run had not changed joins it.
        together: set[str] = set()
        if not staged and inline_across is not None:
            across = inline_across(
                {
                    p: (s.original_content, s.content)
                    for p, s in current.items()
                    if p not in declined
                },
                repo_dir,
            )
            # A file it reaches that the run had not changed is usually
            # outside the candidate snapshot: under the undo before writing.
            git_ops.before_writing(list(across))
            for path, (previous, rewritten) in across.items():
                originals.setdefault(path, previous)
                staged[path] = (previous, rewritten)
            together = set(across)
        if not staged:
            break

        for path, (_, inlined) in staged.items():
            Path(path).write_text(inlined, encoding="utf-8")

        produced: list = []
        try:
            run_groups(
                with_const=[p for p in staged if p in const_group],
                without_const=[p for p in staged if p not in const_group],
                collected=produced,
            )
        except PiranhaTransformError:
            logger.warning(
                "the transform engine aborted while resolving %d "
                "read(s) bound to a local; those file(s) keep the result of "
                "the previous pass: %s",
                len(staged),
                ", ".join(sorted(staged)),
            )
            for path, (previous, _) in staged.items():
                Path(path).write_text(previous, encoding="utf-8")
            break

        round_entries, round_paths = _flag_keyed_entries(produced, repo_dir)
        entries += round_entries
        entry_paths |= round_paths

        results = {s.path: s for s in produced}

        def _content(path: str) -> str:
            summary = results.get(path)
            return summary.content if summary is not None else staged[path][1]

        # A cross-file edit whose marker survived in one file is unwound in
        # every file: the others no longer pass a prop that file still takes.
        unwind_together = any(marker in _content(p) for p in together)
        for path, (previous, inlined) in staged.items():
            content = _content(path)
            if marker in content or (unwind_together and path in together):
                # Never a diff. The engine left behind something this pass
                # wrote, so the file would ship a call to an identifier that
                # does not exist — and unlike a bad fold it parses, so Gate 1
                # could not see it from the syntax alone.
                logger.warning(
                    "a bound-read marker survived the engine in %s; that file "
                    "keeps the result of the previous pass",
                    path,
                )
                Path(path).write_text(previous, encoding="utf-8")
                declined.add(path)
                if path not in current:
                    originals.pop(path, None)
                continue
            current[path] = Rewrite(path, originals[path], content)
            if bound_reads is not None:
                bound_reads.setdefault(path, set()).update(_dropped_literal_bindings(previous, inlined))

        # After the unwind above, not with the entries: a loop the engine
        # deleted in a file this round put back is still on disk.
        if dead_loops is not None:
            dead_loops.extend(
                _engine_stranded(
                    [s for s in produced if s.path not in declined], language, repo_dir
                )
            )
        if assertions is not None:
            assertions.extend(
                _engine_assertions([s for s in produced if s.path not in declined], repo_dir)
            )

    return list(current.values()), entries, entry_paths


def _constant_rules(rules_file: Path, marks: Mapping[str, str]) -> str:
    """The sentinel rules of ``rules_file`` (every rule naming the
    ``sentinel`` hole), once per ``marks`` entry (sentinel -> literal), with
    the sentinel and the literal written in, as TOML text.

    The pass after the fold folds each mark to a member's value, which need
    not be the value the flag serves. So ``treated`` is not substituted: the
    values are written into copies of the rules, one copy per value, and no
    other seed rule is handed in, since it would fold a read the first pass
    declined. Each copy keeps its group, so the cleanup cascade runs from its
    literal as it does from the first pass's."""
    import json
    import tomllib

    lines: list[str] = []
    rules = [
        rule
        for rule in tomllib.loads(rules_file.read_text(encoding="utf-8")).get("rules", ())
        if "sentinel" in rule.get("holes", ())
    ]
    for sentinel, literal in marks.items():
        for rule in rules:
            copy = dict(rule)
            copy["name"] = f"{rule['name']}_{literal}"
            for key in ("query", "replace"):
                if key in copy:
                    copy[key] = copy[key].replace("@sentinel", sentinel).replace("@treated", literal)
            copy["holes"] = [h for h in rule["holes"] if h not in ("sentinel", "treated")]
            lines.append("[[rules]]")
            lines += [f"{key} = {json.dumps(value)}" for key, value in copy.items()]
            lines.append("")
    return "\n".join(lines)


def _inline_constant_members(
    summaries,
    *,
    language: str,
    plan: wrapper_inline.WrapperPlan,
    paths: list[str],
    run_groups,
    rules_file: Path,
    flag_key: str,
    repo_dir: str,
    assertions: list,
) -> list:
    """Fold the proven calls of each member the fold reduced to one value,
    and add the member to ``plan`` as complete so close-out deletes it.

    ONE engine invocation for every member, whatever its value: each call is
    marked with its value's sentinel (:func:`_constant_rules`). One, because
    the spans are proven on the bytes on disk now, and a second invocation
    would read them off a file the first had rewritten. Inside the rule-file
    window and before every text pass, for the reasons
    :func:`_inline_bound_reads` gives. An abort, or a mark left behind, puts
    every file back and inlines nothing: those members stay, still reported
    as returning a constant.
    """
    from flag_cleanup import constant_inline

    if not constant_inline.supported(language):
        return summaries
    by_resolved = {str(Path(p).resolve()): p for p in paths}
    changed = {
        s.path: (s.original_content, s.content) for s in summaries if s.original_content != s.content
    }
    known = frozenset(w.label for w in plan.wrappers) | frozenset(f.wrapper for f in plan.findings)
    planned = constant_inline.plan(language, repo_dir, changed, known, lambda p: p in by_resolved)
    if not planned:
        return summaries
    spec = _language_spec(language)
    literals = {
        constant_inline.sentinel_for(flag_key, value): spec.true_literal if value else spec.false_literal
        for value in sorted({m.value for m in planned})
    }
    spans: dict[str, list] = {}
    for member in planned:
        sentinel = constant_inline.sentinel_for(flag_key, member.value)
        for path, found in member.spans.items():
            for span in found:
                # A `kotlin_sentinel.Mark`: its suffix is written after the
                # mark (a property read's `()`).
                spans.setdefault(by_resolved[path], []).append((sentinel, span))
    names = sorted(literals)
    originals: dict[str, str] = {}
    try:
        for path, marks in spans.items():
            source = mock_stubs._read_exact(path)
            if any(name in source for name in names):
                raise kotlin_sentinel.SentinelCollisionError(path)
            data = source.encode("utf-8")
            # Every span is checked against these bytes before any is
            # spliced: one proven on a different text refuses them all.
            for _sentinel, span in marks:
                kotlin_sentinel.check_span(data, span)
            for sentinel, span in sorted(marks, key=lambda m: m[1][0], reverse=True):
                data = data[: span.start] + (sentinel + span.suffix).encode("utf-8") + data[span.end :]
            originals[path] = source
            mock_stubs._write_exact(path, data.decode("utf-8"))
        cs_typeless_arms.current().mark_every(originals, summaries)
    except kotlin_sentinel.SentinelCollisionError as exc:
        if isinstance(exc, kotlin_sentinel.StaleSpanError):
            logger.warning(
                "not inlining members that now return a constant; they are kept: %s",
                exc,
            )
        for path, source in originals.items():
            mock_stubs._write_exact(path, source)
        return summaries

    def put_back(why: str) -> list:
        logger.warning(
            "%s while inlining members that now return a constant; they are kept: %s",
            why,
            ", ".join(m.wrapper.label for m in planned),
        )
        for path, source in originals.items():
            mock_stubs._write_exact(path, source)
        return summaries

    produced: list = []
    with tempfile.TemporaryDirectory(prefix="flag-cleanup-constants-") as tmp:
        rules = Path(tmp) / "constant_rules.toml"
        rules.write_text(_constant_rules(rules_file, literals), encoding="utf-8")
        try:
            run_groups(
                with_const=[],
                without_const=sorted(originals),
                collected=produced,
                rules_file=rules,
                entries_rules_file=None,
            )
        except PiranhaTransformError:
            return put_back("the transform engine aborted")
    results = {s.path: s.content for s in produced}
    contents = {path: results.get(path, mock_stubs._read_exact(path)) for path in originals}
    if any(name in content for content in contents.values() for name in names):
        # Never a diff: the engine left a mark this pass wrote.
        return put_back("a mark survived the engine")
    current = {s.path: s for s in summaries}
    for path, content in contents.items():
        prior = current.get(path)
        current[path] = Rewrite(path, prior.original_content if prior is not None else originals[path], content)
    assertions.extend(_engine_assertions(produced, repo_dir))
    plan.wrappers = plan.wrappers + tuple(m.wrapper for m in planned)
    plan.complete = plan.complete | frozenset(m.wrapper.label for m in planned)
    return list(current.values())


def _hold_ruby_locals(
    paths: Iterable[str],
    resolution: cross_file_keys.Resolution,
    keys: tuple[str, ...],
    sentinel: str,
    held: dict[str, tuple[str, ruby_held_locals.Held]],
) -> None:
    """Write :func:`ruby_held_locals.hold` of each file, recording in ``held``
    each one it changed, as it was, before it is written."""
    for path in dict.fromkeys(paths):
        try:
            source = Path(path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        constants = _key_constant_names(resolution, [Rewrite(path, source, source)], keys)
        found = ruby_held_locals.hold(source, (*keys, sentinel, *sorted(constants)))
        if found is not None:
            held[path] = (source, found)
            Path(path).write_text(found.text, encoding="utf-8", newline="")


def _release_ruby_locals(summaries, held: dict[str, tuple[str, ruby_held_locals.Held]]) -> tuple[list, dict[str, str]]:
    """Undo :func:`_hold_ruby_locals`. A file whose local is gone for all that
    is put back, with the reason."""
    released = []
    reasons: dict[str, str] = {}
    untouched = dict(held)
    moot = frozenset(
        summary.path
        for summary in summaries
        if summary.path in held
        and summary.content != summary.original_content
        and ruby_held_locals.moot(summary.content, held[summary.path][1])
    )
    if moot:
        raise _HoldMoot(moot)
    for summary in summaries:
        untouched.pop(summary.path, None)
        if summary.path not in held:
            released.append(summary)
            continue
        source, found = held[summary.path]
        result = source
        if summary.content != summary.original_content:
            result = None if found.blocked else ruby_held_locals.release(summary.content, source, found)
        if result is None:
            result = source
            reasons[summary.path] = (
                "a method here reads its locals by name (`binding`, `eval`), and the local holding the "
                "flag could not be kept for it. Write the read where the local is used, then run again"
            )
        Path(summary.path).write_text(result, encoding="utf-8", newline="")
        released.append(Rewrite(summary.path, source, result))
    for path, (source, _found) in untouched.items():
        Path(path).write_text(source, encoding="utf-8", newline="")
    return released, reasons


def _collapse_python_constant_functions(summaries, repo_dir: str) -> tuple[list, tuple]:
    """Reduce each function the fold made constant to its ``return``, and write it back.

    Returns the summaries and a ``bindings`` row per function, for the pull
    request body.
    """
    collapsed = []
    rows: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            collapsed.append(summary)
            continue
        result, report = python_constant_function.collapse_reporting(
            summary.original_content, summary.content
        )
        if result == summary.content:
            collapsed.append(summary)
            continue
        Path(summary.path).write_text(result, encoding="utf-8", newline="")
        collapsed.append(Rewrite(summary.path, summary.original_content, result))
        relative = os.path.relpath(summary.path, repo_dir)
        for name, removed, literal in report:
            noun = "statement" if removed == 1 else "statements"
            rows.append(
                (
                    relative,
                    python_constant_function.COLLAPSED_FUNCTION,
                    f"{name}() now always returns {literal}; {removed} {noun} removed",
                )
            )
    return collapsed, tuple(rows)


def _inline_python_literals(summaries) -> list:
    """Inline, with the bare literal, a read still bound to a name, and write it back."""
    folded = []
    for summary in summaries:
        if summary.original_content == summary.content:
            folded.append(summary)
            continue
        result = inline_literal_bindings(summary.original_content, summary.content)
        if result == summary.content:
            folded.append(summary)
            continue
        Path(summary.path).write_text(result, encoding="utf-8")
        folded.append(Rewrite(summary.path, summary.original_content, result))
    return folded


def _mark_scopes(paths: Iterable[str], language: str) -> dict[str, tuple[str, str]]:
    """Write :func:`scope_kinds.mark` of each file; per file it changed, the
    text as it was and as it is now."""
    scoped: dict[str, tuple[str, str]] = {}
    if language not in scope_kinds.LANGUAGES:
        return scoped
    for path in dict.fromkeys(paths):
        try:
            source = Path(path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text = scope_kinds.mark(source, language)
        if text != source:
            Path(path).write_text(text, encoding="utf-8", newline="")
            scoped[path] = (source, text)
    return scoped


def _restore_scopes(summaries, scoped: dict[str, tuple[str, str]], language: str) -> tuple[list, dict[str, str]]:
    """Take the marks of :func:`_mark_scopes` out again and write back what a
    function lost with its removed branch, with a reason per file where that
    cannot be done."""
    kept = []
    reasons: dict[str, str] = {}
    left = dict(scoped)
    for summary in summaries:
        left.pop(summary.path, None)
        if summary.path not in scoped:
            kept.append(summary)
            continue
        source, marked = scoped[summary.path]
        folded = summary.content
        if folded == marked:
            result, reason = source, None
        else:
            if language == "php":
                # The conditions the engine leaves standing: they may hold a `yield` too.
                folded = fold_php_literal_conditions(marked, folded)
            result, reason = scope_kinds.restore(source, folded, language)
        if reason is not None:
            reasons[summary.path] = reason
        Path(summary.path).write_text(result, encoding="utf-8", newline="")
        kept.append(Rewrite(summary.path, source, result))
    # The files the engine had nothing to say about.
    for path, (source, _marked) in left.items():
        Path(path).write_text(source, encoding="utf-8", newline="")
    return kept, reasons


def _remove_stranded_statements(
    summaries, language: str, repo_dir: str
) -> tuple[list, tuple[tuple[str, str], ...]]:
    """Delete unreachable statements and dead loops from each changed file; report what went.

    Paths are reported relative to ``repo_dir`` because they end up in a pull
    request body, where an absolute container path means nothing.
    """
    cleaned_summaries = []
    stranded: list[tuple[str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            cleaned_summaries.append(summary)
            continue
        grammar = _grammar_of(summary.path, language)
        cleaned, removed = remove_unreachable_statements(
            summary.original_content, summary.content, grammar
        )
        # The engine deletes the loops its fold made dead and reports them by
        # rule name (`_engine_stranded`). What it declines and this side can
        # still finish goes in the same list: Swift's loop under a comment...
        cleaned, dead = remove_dead_loops(summary.original_content, cleaned, grammar)
        removed = removed + dead
        # ...and the TypeScript family's `for` it declined: its initialiser
        # runs. See :mod:`flag_cleanup.ts_dead_code`.
        if grammar in _TS_GRAMMARS:
            cleaned, dead = ts_dead_code.remove_dead_loops(
                summary.original_content, cleaned, grammar
            )
            removed = removed + dead
        if not removed:
            cleaned_summaries.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        cleaned_summaries.append(
            Rewrite(summary.path, summary.original_content, cleaned)
        )
        relative = os.path.relpath(summary.path, repo_dir)
        stranded.extend((relative, statement) for statement in removed)
    return cleaned_summaries, tuple(stranded)


#: The grammars :mod:`flag_cleanup.ts_dead_code` reads.
_TS_GRAMMARS = frozenset({"ts", "tsx", "js"})


def _remove_orphans(summaries, language: str) -> list:
    """:func:`flag_cleanup.ts_dead_code.remove_orphans` (or Go's
    :func:`flag_cleanup.go_dead_code.remove_orphans`) over each changed file."""
    cleaned = []
    for summary in summaries:
        grammar = _grammar_of(summary.path, language)
        if summary.original_content == summary.content or grammar not in _TS_GRAMMARS | {"go"}:
            cleaned.append(summary)
            continue
        if grammar == "go":
            result = go_dead_code.remove_orphans(summary.original_content, summary.content)
        else:
            result = ts_dead_code.remove_orphans(summary.original_content, summary.content, grammar)
        if result == summary.content:
            cleaned.append(summary)
            continue
        Path(summary.path).write_text(result, encoding="utf-8")
        cleaned.append(Rewrite(summary.path, summary.original_content, result))
    return cleaned


def _realign_go_comment_columns(summaries) -> list:
    """:func:`flag_cleanup.go_comment_columns.realign` over each changed Go file."""
    realigned = []
    for summary in summaries:
        if summary.original_content == summary.content or _grammar_of(summary.path, "go") != "go":
            realigned.append(summary)
            continue
        result = go_comment_columns.realign(summary.original_content, summary.content)
        if result == summary.content:
            realigned.append(summary)
            continue
        Path(summary.path).write_text(result, encoding="utf-8")
        realigned.append(Rewrite(summary.path, summary.original_content, result))
    return realigned


#: ``bindings`` kinds that say code was kept, whose text is that code.
_KEPT_CODE_KINDS = frozenset({inert_calls.HOOK_CALL_KEPT, "bare import"})


def _without_stale_kept_rows(bindings, summaries, repo_dir: str):
    """``bindings`` less each :data:`_KEPT_CODE_KINDS` row whose code is no
    longer a whole statement of its file's final text, compared with
    whitespace collapsed (``useParams();`` is not kept by a remaining
    ``const { id } = useParams();``). A file this run did not change, no
    longer holds, or that does not parse keeps its rows."""
    from flag_cleanup import ts_scope, unused

    statements: dict[str, frozenset[str] | None] = {}

    def final(path: str) -> frozenset[str] | None:
        if path not in statements:
            found = None
            for s in summaries:
                if os.path.relpath(s.path, repo_dir) == path and not file_deletion.deleted(s):
                    grammar = ts_scope.grammar(s.path)
                    root = unused._parse(s.content, grammar) if grammar in _TS_GRAMMARS else None
                    if root is not None and not root.has_error:
                        found = frozenset(
                            " ".join(n.text.decode("utf-8", "replace").split())
                            for n in _walk_nodes(root)
                            if n.type.endswith(("statement", "declaration"))
                        )
                    break
            statements[path] = found
        return statements[path]

    kept = []
    for b in bindings:
        if b[1] in _KEPT_CODE_KINDS:
            held = final(b[0])
            if held is not None and " ".join(b[2].split()) not in held:
                continue
        kept.append(b)
    return tuple(kept)


def _walk_nodes(root):
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.children)


def _delete_declared_calls(
    summaries, language: str, repo_dir: str
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[tuple[str, str], ...]]:
    """Delete each discarded call this run left behind whose callee the
    customer listed in ``side-effect-free-calls``, or that calls a read-only
    hook of :data:`flag_cleanup.inert_calls.BUILT_IN_HOOKS`; report what went.
    Also returns ``(path, package)`` for each hook call deleted, whose
    package's load the file then need not keep (see
    :func:`flag_cleanup.inert_load.releasing`). See :mod:`flag_cleanup.inert_calls`."""
    if not inert_calls.declared() and language not in _TS_GRAMMARS:
        return list(summaries), (), ()
    cleaned_summaries = []
    rows: list[tuple[str, str, str]] = []
    released: list[tuple[str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content or file_deletion.deleted(summary):
            cleaned_summaries.append(summary)
            continue
        grammar = _grammar_of(summary.path, language)
        # The built-in hooks first: a call the customer ALSO declared is then
        # deleted on the audit, which releases its package's load too.
        kept_hooks: list[tuple[str, str]] = []
        cleaned, hooks = inert_calls.remove_hooks(
            summary.original_content, summary.content, grammar, path=summary.path, root=repo_dir, kept=kept_hooks
        )
        relative = os.path.relpath(summary.path, repo_dir)
        cleaned, gone = inert_calls.remove(
            summary.original_content, cleaned, grammar, path=summary.path, root=repo_dir
        )
        # A hook call the audit kept for a test's mock that the customer's
        # word then deleted has one outcome, deleted; and its package's load
        # is released as the audit's own deletion would release it.
        for text, package in kept_hooks:
            if text in gone:
                released.append((summary.path, package))
            else:
                rows.append((relative, inert_calls.HOOK_CALL_KEPT, text))
        if not gone and not hooks:
            cleaned_summaries.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        cleaned_summaries.append(Rewrite(summary.path, summary.original_content, cleaned))
        rows.extend((relative, inert_calls.DECLARED_CALL, text) for text in gone)
        rows.extend((relative, inert_calls.HOOK_CALL, text) for text, _package in hooks)
        released.extend((summary.path, package) for _text, package in hooks)
    return cleaned_summaries, tuple(rows), tuple(released)


def _remove_stranded_bindings(
    summaries, language: str, repo_dir: str, *, include_methods: bool = False
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Delete the imports and locals each fold stranded; report what went.

    Paths are relative to ``repo_dir`` because they end up in a pull request
    body, where an absolute container path means nothing.
    """
    cleaned_summaries = []
    bindings: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            cleaned_summaries.append(summary)
            continue
        grammar = _grammar_of(summary.path, language)
        cleaned, acted = remove_stranded_bindings(
            summary.original_content,
            summary.content,
            grammar,
            include_methods=include_methods,
            path=summary.path,
            root=repo_dir,
        )
        if not acted:
            cleaned_summaries.append(summary)
            continue
        Path(summary.path).write_text(cleaned, encoding="utf-8")
        cleaned_summaries.append(
            Rewrite(summary.path, summary.original_content, cleaned)
        )
        relative = os.path.relpath(summary.path, repo_dir)
        kept = "marked import" if grammar == "python" else "bare import"
        for c in acted:
            if c.declared is not None:
                # Deleted on the customer's word rather than a proof, and named
                # as such; a module marker left in its place is named too.
                bindings.append((relative, DECLARED_LOAD, c.declared))
                if c.replacement is None:
                    continue
            if grammar == "python" and c.kind == "variable" and c.replacement is not None:
                bindings.append((relative, "marked local", c.replacement.strip()))
                continue
            bindings.append(
                (relative, "module marker" if c.replacement == MODULE_MARKER else kept, c.replacement)
                if c.replacement is not None
                else (relative, c.kind, c.text)
            )
    return cleaned_summaries, tuple(bindings)


def _clip(text: str, limit: int = 200) -> str:
    text = ts_new.plain(text)
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def _unread_locals(
    summaries, language: str, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """``(path, "unread local", declaration)`` for each Kotlin local the fold
    left unread and the stranded-binding pass kept, because its initializer
    may do work. Nothing is written."""
    found: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content or file_deletion.deleted(summary):
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        found.extend(
            (relative, "unread local", _clip(" ".join(c.text.split())))
            for c in unread_locals(
                summary.original_content, summary.content, _grammar_of(summary.path, language)
            )
        )
    return tuple(found)


def _unread_primary_parameters(
    summaries, language: str, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """``(path, "unread parameter", label)`` for each C# primary-constructor
    parameter the fold left unread. Nothing is written."""
    found: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            continue
        if _grammar_of(summary.path, language) != "csharp":
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        found.extend(
            (relative, "unread parameter", label)
            for label in unread_parameters(summary.original_content, summary.content)
        )
    return tuple(found)


def _unread_private_members(
    summaries, language: str, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """``(path, "unread member", label)`` for each TypeScript, JavaScript,
    Java or Kotlin private member, and each Dart or C# private field, the fold
    left unread.
    Nothing is written."""
    found: list[tuple[str, str, str]] = []
    eligibility = jvm_class_eligibility.Eligibility(repo_dir)
    for summary in summaries:
        if summary.original_content == summary.content:
            continue
        grammar = _grammar_of(summary.path, language)
        if grammar == "dart":
            labels = dart_field_removal.unread_fields(summary.original_content, summary.content)
        elif grammar in ("ts", "tsx", "js"):
            labels = unread_members(summary.original_content, summary.content, grammar)
        elif grammar in ("java", "kt"):
            labels = jvm_unread_members.unread_members(
                summary.original_content, summary.content, grammar, eligibility
            )
        elif grammar == "csharp":
            labels = cs_unread_fields.unread_fields(summary.original_content, summary.content)
        else:
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        found.extend((relative, "unread member", label) for label in labels)
    return tuple(found)


def _unread_plain_constructor_parameters(
    summaries, language: str, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """``(path, "unread constructor parameter", label)`` for each plain
    TypeScript, JavaScript or Kotlin primary-constructor parameter the run
    left unread.
    Nothing is written."""
    found: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content:
            continue
        grammar = _grammar_of(summary.path, language)
        if grammar == "kt":
            labels = jvm_unread_members.unread_constructor_parameters(
                summary.original_content, summary.content
            )
        elif grammar in ("ts", "tsx", "js"):
            labels = unread_constructor_parameters(summary.original_content, summary.content, grammar)
        else:
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        found.extend((relative, "unread constructor parameter", label) for label in labels)
        if grammar in ("ts", "tsx", "js"):
            found.extend(
                (relative, UNREAD_FACTORY_PARAMETER, label)
                for label in unread_factory_parameters(summary.original_content, summary.content, grammar)
            )
    return tuple(found)


def _unread_constructor_rows(
    summaries, language: str, repo_dir: str
) -> tuple[tuple[str, str, str], ...]:
    """Every row the removal pass below may act on: C# primary-constructor
    parameters, TypeScript and JavaScript private members, and plain
    TypeScript and JavaScript constructor parameters, each left unread."""
    return (
        _unread_primary_parameters(summaries, language, repo_dir)
        + _unread_private_members(summaries, language, repo_dir)
        + _unread_plain_constructor_parameters(summaries, language, repo_dir)
    )


def _remove_unread_method_parameters(
    summaries, plan: wrapper_inline.WrapperPlan, statuses: list, repo_dir: str
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Remove each C# static method's parameter typed as the interface of a
    completed gate family that the run left unread, with each call's
    argument; see :mod:`~flag_cleanup.method_param_csharp`. Returns the
    summaries and the rows naming what went, plus what it stranded."""
    complete = {f.wrapper for f in statuses if f.reason == wrapper_inline.COMPLETE}
    types = frozenset(
        w.interface.name
        for w in plan.wrappers
        if w.language == "csharp" and w.interface is not None and w.label in complete
    )
    if not types:
        return summaries, ()
    unread: list[tuple[str, str, str]] = []
    for summary in summaries:
        if summary.original_content == summary.content or _grammar_of(summary.path, "csharp") != "csharp":
            continue
        relative = os.path.relpath(summary.path, repo_dir)
        unread.extend(
            (relative, "unread method parameter", label)
            for label in method_param_csharp.unread_parameters(summary.original_content, summary.content, types)
        )
    if not unread:
        return summaries, ()
    result = ctor_param_removal.remove(
        summaries,
        "csharp",
        tuple(unread),
        repo_dir,
        engine=lambda paths, rules, widths: _execute_ctor_param_rules(paths, "csharp", rules, repo_dir, widths=widths),
    )
    for path, _kind, label in result.unread:
        logger.info("keeping the unread parameter %s in %s", label, path)
    return result.summaries, result.rows


def _remove_unread_constructor_parameters(
    summaries, language: str, unread: tuple[tuple[str, str, str], ...], repo_dir: str
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[tuple[str, str, str], ...]]:
    """Remove each unread constructor parameter whose callers can be proven;
    see :mod:`~flag_cleanup.ctor_param_removal`.

    Returns the summaries, the unread rows still unread, and the rows naming
    what went, plus anything the deletions stranded. JavaScript has no
    parameter properties, but it has ``#`` fields.

    A deleted argument can be the last read of a parameter of the type that
    passed it: ``class Passing(IClient c) : Svc(c)`` leaves ``c`` unread once
    ``Svc`` loses ``client``, which is CS9113 again. Whatever the removal left
    unread is offered to the same pass, round after round until a round
    strands nothing, so it goes with its own callers or is reported like any
    other. Each row is offered once, and each round that rewrites deletes a
    parameter, so this ends.
    """
    if language not in ("ts", "tsx", "js", "csharp", "dart", "java", "kt") or not unread:
        return summaries, unread, ()
    offered = set(unread)
    pending = unread
    still: tuple[tuple[str, str, str], ...] = ()
    rows: tuple[tuple[str, str, str], ...] = ()
    names: tuple[tuple[str, str], ...] = ()
    rewritten: set[str] = set()
    while pending:
        result = ctor_param_removal.remove(
            summaries,
            language,
            pending,
            repo_dir,
            engine=lambda paths, rules, widths: _execute_ctor_param_rules(
                paths, language, rules, repo_dir, widths=widths
            ),
        )
        still += result.unread
        if not result.rewritten:
            break
        summaries = result.summaries
        rewritten |= result.rewritten
        rows += result.rows
        names += result.argument_names
        pending = tuple(
            row
            for row in _unread_constructor_rows(summaries, language, repo_dir)
            if row not in offered
        )
        offered.update(pending)
    if not rewritten:
        return summaries, still, ()
    # A deleted argument can strand the local it named, and a deleted
    # parameter the import of its type: the same pass, over these files only.
    touched = [s for s in summaries if s.path in rewritten]
    cleaned, stranded = _remove_stranded_bindings(touched, language, repo_dir)
    by_path = {s.path: s for s in cleaned}
    summaries = [by_path.get(s.path, s) for s in summaries]
    kept = ctor_param_removal.kept_argument_locals(
        summaries, tuple(dict.fromkeys(names)), language, repo_dir
    )
    return summaries, still, tuple(dict.fromkeys(rows)) + stranded + kept


def _settle_test_doubles(
    summaries,
    doubles: list[mock_stubs.Prepass] | None,
    language: str,
    accessors: tuple[str, ...],
    repo_dir: str,
    unprocessable: list[str],
    read_elsewhere: bool = False,
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Keep or undo the test-double pre-pass, after the engine.

    A stub is deleted on the strength of the read it stubs having been folded,
    and that read usually lives in another file. If no rewrite in this run
    removed a real read — a key the rules cannot match, or ``tests/``
    configured as a directory of its own — everything is undone and
    :func:`transform_flag` runs again without the pass (see there for why
    keeping the engine's output is not an option).

    Kept, every edited file becomes a summary whose "before" is the
    customer's own text, so the diff, Gate 1 and the rollback all see it.
    """
    # A stub pinned to the kept value was hidden from the engine; from here on
    # it is spelled as it stays.
    pinned = {path for p in doubles or () for path in getattr(p, "pinned", ())}
    if pinned:
        for p in doubles:
            if isinstance(p, mock_stubs.Prepass):
                p.unpin(pinned)
        summaries = [
            Rewrite(s.path, mock_stubs.unpin(s.original_content), mock_stubs.unpin(s.content), getattr(s, "deleted", False))
            if os.path.abspath(s.path) in pinned
            else s
            for s in summaries
        ]
    # A pass may only report (a test left for the customer's CI to judge,
    # `cs_loose_defaults`): its rows count without an edit.
    passes = [p for p in doubles or () if p.originals or getattr(p, "removals", None)]
    if not passes:
        return summaries, ()
    # A file the engine could not process is reported as left untouched. A
    # second pass (the keyless wrappers' doubles) withdraws first, since its
    # "original" is the first pass's output.
    for stub_pass in reversed(passes):
        stub_pass.withdraw(unprocessable)
    passes = [p for p in passes if p.originals or getattr(p, "removals", None)]
    if not passes:
        return summaries, ()
    changed = [s for s in summaries if s.original_content != s.content]
    if read_elsewhere or any(getattr(p, "removed_a_read", False) for p in passes) or any(
        mock_stubs.folded_a_read(
            s.original_content, s.content, _grammar_of(s.path, language), accessors
        )
        for s in changed
    ):
        if language == "php" and not read_elsewhere and not any(
            getattr(p, "removed_a_read", False) for p in passes
        ) and not php_pennant_tests.only_own_reads() and any(
            r.kind == mock_stubs.TEST for p in passes for removals in p.removals.values() for r in removals
        ) and not any(
            mock_stubs.php_reads_outside_tests(s.content, accessors)
            < mock_stubs.php_reads_outside_tests(s.original_content, accessors)
            for s in changed
        ):
            _restore(changed)
            for stub_pass in reversed(passes):
                stub_pass.restore_all()
            raise _OnlyTestReads
        for stub_pass in reversed(passes):
            summaries = stub_pass.rebase(summaries, Rewrite)
        return summaries, tuple(r for p in passes for r in p.report(repo_dir))
    _restore(changed)
    for stub_pass in reversed(passes):
        stub_pass.restore_all()
    raise _NoReadFolded


def _accessor_patch_refusals(
    repo_dir: str,
    flag_key: str,
    treatment: bool,
    accessors: tuple[str, ...],
    key_texts: Mapping[str, frozenset[str]] | None,
    changed,
    doubles,
    unprocessable: list[str],
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """Why each Python file holding a patch of the accessor stops the removal
    (:func:`python_accessor_patches.refusal_reason`), and a file whose patch
    the pre-pass resolved on the strength of a module whose read did not fold; and, when none
    does, the tests that set the flag through a helper (:mod:`flag_cleanup.python_flag_overrides`)."""
    names = python_accessor_patches.accessor_names(accessors)
    if not names:
        return {}, []
    originals: dict[str, str] = {}
    folded: set[str] = set()
    for summary in changed:
        resolved = str(Path(summary.path).resolve())
        originals[resolved] = summary.original_content
        if mock_stubs.folded_a_read(
            _gate_baseline(doubles, summary.path, summary.original_content), summary.content, "python", accessors
        ):
            folded.add(resolved)
    context = python_accessor_patches.Context(
        repo_dir, flag_key, treatment, names,
        {str(Path(p).resolve()): v for p, v in (key_texts or {}).items()},
        originals,
        python_accessor_patches.keyed_later(accessors),
    )
    def still_reads(module: str) -> bool:
        try:
            text = Path(module).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True
        return mock_stubs.performs_a_read(text, "python", flag_key, accessors, context.texts(module))

    skipped = {str(Path(p).resolve()) for p in unprocessable}
    reasons: dict[str, str] = {}
    overriding: set[str] = set()
    for prepass in doubles or ():
        if isinstance(prepass, python_accessor_patches.Prepass):
            left = python_accessor_patches.unfolded_reliance(prepass, frozenset(folded), still_reads)
            if left is None:
                left = python_accessor_patches.unobserved(
                    prepass,
                    {str(Path(s.path).resolve()): (s.original_content, s.content) for s in changed},
                )
            if left is not None:
                reasons[prepass.spelled.get(left[0], left[0])] = left[1]
    for path in python_accessor_patches.candidate_files(repo_dir, names):
        if path in skipped or path in reasons:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        reason = python_accessor_patches.refusal_reason(text, path, context, frozenset(folded), overriding)
        if reason is not None:
            reasons[path] = reason
    replaced, replacing = python_assigned_pins.judged(context, frozenset(folded), overriding, still_reads)
    for path, reason in replaced.items():
        if path not in skipped:
            reasons.setdefault(path, reason)
    if reasons:
        return reasons, []
    return reasons, [*(python_flag_overrides.rows(overriding, context) if overriding else ()), *replacing]


def _gate_baseline(doubles, path: str, original: str) -> str:
    """What Gate 1 compares ``path``'s result against: the text the last
    test-double pass that edited it left (what the engine saw), else
    ``original``."""
    for stub_pass in reversed(doubles or ()):
        if os.path.abspath(path) in stub_pass.edited:
            return stub_pass.edited[os.path.abspath(path)]
    return original


#: What the C# test-double pass deletes that answered the read with the kept
#: value in a test it keeps: a stub line, a helper's pinned parameter, a
#: theory's rows, a phase, a member rebuilt with the kept value.
_KEPT_VALUE_KINDS = frozenset(
    {
        mock_stubs.STUB,
        mock_stubs.PINNED_PARAMETER,
        mock_stubs.TEST_ROWS,
        mock_stubs.TEST_PHASE,
        mock_stubs.REBUILT,
    }
)


def _kept_value_stubs_taken(doubles, kinds=_KEPT_VALUE_KINDS, language: str = "csharp") -> list[tuple[str, str]]:
    """``(path, text)`` of each answer of the kept value the ``language`` test-double
    pass of the read itself (not a keyless wrapper's) deleted from a test it
    keeps (:data:`_KEPT_VALUE_KINDS`); with a stub pinned, a stub line that
    still went (``kinds``): the rest only follow a stub that stays."""
    return [
        (path, removal.text)
        for stub_pass in doubles or ()
        if stub_pass.language == language and stub_pass.wrapper is None
        for path, removals in sorted(stub_pass.removals.items())
        for removal in removals
        if removal.kind in kinds
    ]


#: Set while a run makes several passes: each pass hands its late checks back
#: in :attr:`TransformOutcome.late_checks` instead of asking them itself.
_DEFER_LATE_CHECKS: contextvars.ContextVar[bool] = contextvars.ContextVar("flag_cleanup_defer_late_checks", default=False)


@contextlib.contextmanager
def deferring_late_checks() -> Iterator[None]:
    """For a caller that runs :func:`refuse_late_checks` itself, after its last
    pass and before anything is made of the result."""
    token = _DEFER_LATE_CHECKS.set(True)
    try:
        yield
    finally:
        _DEFER_LATE_CHECKS.reset(token)


def refuse_late_checks(checks: Iterable, flag_key: str) -> None:
    """Raise :class:`UnsafeRewriteError` when a check of ``checks`` does not
    hold on the files as they are now. Writes nothing."""
    from flag_cleanup import cs_gate_delete

    reasons = dict(found for found in map(cs_gate_delete.late_key_check, checks) if found is not None)
    if not reasons:
        return
    named = "; ".join(f"{path} ({why})" for path, why in sorted(reasons.items()))
    logger.warning("refusing to transform for flag %r: %s", flag_key, named)
    raise UnsafeRewriteError(
        f"a gated declaration on flag {flag_key!r} cannot be deleted: {named}",
        refused=sorted(reasons),
        discarded=[],
        reasons=reasons,
    )


def _restore(summaries: Iterable) -> None:
    """Put every rewritten file back to the bytes it had before this call.

    The two rollback paths — Gate 1 refusing a rewrite, and an engine panic
    part-way through Gate 2's second invocation — are the same operation, and
    keeping them one function is what stops the second from being forgotten
    again. Summaries whose content did not change are skipped, so this is safe
    to hand the whole list.
    """
    for summary in summaries:
        if summary.original_content != summary.content:
            Path(summary.path).write_text(summary.original_content, encoding="utf-8")


def checkout_root(repo_dir: str) -> str:
    """The root of the git checkout holding ``repo_dir``, or ``repo_dir`` itself.

    ``repo_dir`` is the directory this run was configured to transform, which
    can be a subdirectory of the repository. A file elsewhere in the same
    checkout can still read a constant declared under it, so every question of
    the form "does anything else mention this?" is asked of the whole
    checkout. Read-only (`git rev-parse`); outside a git checkout the answer is
    ``repo_dir``.
    """
    directory = Path(repo_dir)
    if not directory.is_dir():
        directory = directory.parent
    top = source_index.toplevel(os.path.realpath(directory))
    if top:
        return top
    if repo_dir not in _OUTSIDE_A_CHECKOUT:
        _OUTSIDE_A_CHECKOUT.add(repo_dir)
        logger.info(
            "%s is not inside a git checkout; other readers of a key constant are "
            "looked for under it only",
            repo_dir,
        )
    return repo_dir


#: The directories :func:`checkout_root` has already reported falling back for.
_OUTSIDE_A_CHECKOUT: set[str] = set()


def _source_index(repo_dir: str, language: str | None = None) -> dict[Path, str]:
    """Every readable source file in ``repo_dir``'s checkout (resolved path -> text).

    The whole checkout, not just ``repo_dir``: a reader outside the configured
    directory is still a reader (see :func:`checkout_root`). Built once per
    partition and shared by every declaring file in it. Every source extension
    the tool knows is included, because a constant declared in one language is
    routinely read from another (a Java constant from Kotlin, a TS constant from
    a .js file). The files are :mod:`~flag_cleanup.source_index`'s listing; the
    text is read here, because a pass earlier in the same flag may have
    rewritten it.

    For Ruby and ERB it also holds the Ruby no language here claims: views
    (``.jbuilder``, ``.haml``, ``.slim``), project files (``Rakefile``,
    ``Gemfile``, ``config.ru``) and scripts with a Ruby shebang (``bin/setup``),
    any of which can read a Ruby constant. No other language's index lists them.
    """
    suffixes: frozenset[str] = KNOWN_EXTENSIONS
    if language in ruby_owner_reach.LANGUAGES:
        suffixes |= source_index.RUBY_SUFFIXES | source_index.NO_SUFFIX
    index: dict[Path, str] = {}
    for source in source_index.files(repo_dir, suffixes):
        try:
            text = source.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not source.path.suffix and not ruby_owner_reach.is_ruby(source.path, text):
            continue  # a `Makefile`, a `LICENSE`, a shell script
        index[Path(source.resolved)] = text
    return index


def _rewrites_constants(repo_dir: str, language: str) -> bool:
    """Whether any file of the checkout may replace a constant of ``language``
    at run time. The spellings are Ruby's, so Ruby in a repository of several
    languages says nothing about another language's constant."""
    return language in ruby_owner_reach.LANGUAGES and any(_CONSTANT_WRITES.search(text) for text in _source_index(repo_dir, language).values())


def _token(word: str) -> re.Pattern[str]:
    # Shared with the cross-file resolution, so both count a `"$NAME"`
    # template as a mention; see `cross_file_keys.mention_pattern`.
    return cross_file_keys.mention_pattern([word])


def _referenced_elsewhere(
    index: dict[Path, str],
    declaring_path: str,
    consts: tuple[VisibleKeyConst, ...],
    language: str | None = None,
) -> list[str]:
    """Other source files that could be reading one of ``consts``.

    Deliberately textual and deliberately wide: a comment or a string naming the
    constant counts. The question is whether deleting the declaration could
    strand something, and over-answering "yes" only keeps a line that a later
    run will remove once the readers are resolved. A reader has to mention the
    constant's name and, for a type member, the owning type's name too; an
    unexported Go name is only readable from the declaring directory.

    A Ruby reader need not spell either: it can reach the owner whole and read
    the constant by a computed name (``Gate.const_get(n)``), or spell the
    constant through a class that inherits it (``Sub::NAME``). Both are
    :mod:`~flag_cleanup.ruby_owner_reach`'s to find, and each hit is logged
    with the line that reaches the owner. That one includes the declaring file:
    an owner listing its own constants (``def self.all = constants``) keeps
    them, so the declaring file can be among the paths returned.
    """
    declaring = Path(declaring_path).resolve()
    ruby = language in ruby_owner_reach.LANGUAGES
    families: dict[str, frozenset[str]] = {}
    if ruby:
        for owner in sorted({c.owner for c in consts if c.owner}):
            families[owner] = ruby_owner_reach.family(index, owner)
    patterns = [
        (
            c,
            _token(c.name),
            cross_file_keys.mention_pattern(families.get(c.owner, (c.owner,))) if c.owner else None,
        )
        for c in consts
    ]
    hits: list[str] = []
    for path, text in index.items():
        if path == declaring:
            continue
        for const, name_re, owner_re in patterns:
            if const.same_directory_only and path.parent != declaring.parent:
                continue
            # A template that is not parsed cannot show whose constant a name
            # it spells is, so the name alone keeps it.
            if name_re.search(text) and (
                owner_re is None or owner_re.search(text) or (ruby and ruby_owner_reach.unparsed(path))
            ):
                hits.append(str(path))
                break
    if ruby:
        for owner in sorted({c.owner for c in consts}, key=lambda o: o or ""):
            for path, line, form in ruby_owner_reach.reaching(index, owner, families):
                logger.info(
                    "%s:%d reaches %s whole (%s), so it can read key constant %s",
                    path,
                    line,
                    owner or "the top level",
                    form,
                    ", ".join(c.name for c in consts if c.owner == owner),
                )
                if str(path) not in hits:
                    hits.append(str(path))
    return hits


def _kept_branch_safe(
    path: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    treatment: bool,
    negated: tuple[str, ...],
) -> bool:
    """Gate 2's kept-branch question (``kept_branches=True``) for ``path``:
    every use of its key constant beyond the reads is inside a block the fold
    deletes or keeps. ``accessors`` holds the negated names too, read as the
    opposite of the served value (:func:`rule_synthesis.negating`). In C# a
    mention in the kept block counts only when its value cannot reach a flag
    read (:func:`cs_mention_sinks.is_sink`)."""
    from flag_cleanup import cs_mention_sinks

    sink = (
        (lambda node, kept: cs_mention_sinks.is_sink(node, str(Path(path).parent), accessors, kept, path))
        if language == "csharp"
        else None
    )
    with rule_synthesis.negating(negated), key_const.kept_mention_sink(sink), cs_mention_sinks.one_question():
        return _const_safe_at(
            path, Path(path).read_text(encoding="utf-8"), language, flag_key, accessors,
            treatment, kept_branches=True,
        )


def _const_safe_at(path: str, *args, marked: dict | None = None, **kwargs) -> bool:
    """:func:`const_path_is_safe` for the file at ``path``: a Go handle's
    constructor is proven from the repository around it, and ``marked``
    (:func:`ts_async_reads.const_marks`) names the property reads of a key
    constant the run marks and folds."""
    spans = (marked or {}).get(str(Path(path).resolve()), frozenset())
    with key_const.go_file(path), key_const.marked_reads(spans):
        return const_path_is_safe(*args, **kwargs)


def _gated_const_reads(
    sites: list[ts_async_reads.Site],
    gated: dict[str, frozenset[tuple[int, int, bytes]]],
    with_const: list[str],
    flag_key: str,
    display_name: str,
    kept: Iterable[str] = (),
) -> list[ts_async_reads.Site]:
    """``sites`` without the constant-keyed reads Gate 2 did not count as
    removable: such a read stays, and so does its constant. Where Gate 2 did
    (the file is in ``with_const``), every read it counted must still be marked
    on the bytes the engine gets, or the declaration would go with a read left;
    the flag is refused instead. A file whose declaration the run keeps
    (``kept``) is not counted by Gate 2: its marked reads fold, as its awaited
    ones do, and the declaration stays."""
    allowed = {str(Path(p).resolve()) for p in with_const}
    stays = {str(Path(p).resolve()) for p in kept}
    kept: list[ts_async_reads.Site] = []
    marked: dict[str, set] = {}
    for site in sites:
        path = str(Path(site.path).resolve())
        if site.const_key:
            span = (*site.call, Path(site.path).read_bytes()[site.call[0] : site.call[1]])
            if (path not in allowed and path not in stays) or span not in gated.get(path, ()):
                continue
            if path in allowed:
                marked.setdefault(path, set()).add(span)
        kept.append(site)
    lost = sorted(p for p in allowed if not gated.get(p, frozenset()) <= marked.get(p, set()))
    if lost:
        raise UnsafeRewriteError(
            f"the {display_name} transform refused flag {flag_key!r}: a read of its key "
            "constant changed between the checks and the rewrite",
            refused=lost,
            discarded=[],
        )
    return kept


def _dead_reference_survived(
    original: str,
    rewritten: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    treatment: bool,
    negated: tuple[str, ...],
) -> bool:
    """:func:`key_const.dead_reference_survived`, judged as Gate 2 judged the
    file: ``accessors`` holds the negated names too, read as the opposite of
    the served value (:func:`rule_synthesis.negating`)."""
    with rule_synthesis.negating(negated):
        return key_const.dead_reference_survived(original, rewritten, language, flag_key, accessors, treatment)


def _partition_by_const_safety(
    paths: list[str],
    language: str,
    flag_key: str,
    accessors: tuple[str, ...] = (),
    *,
    repo_dir: str | None = None,
    treatment: bool | None = None,
    marked: dict | None = None,
) -> tuple[list[str], list[str]]:
    """Split candidate files into (const rules allowed, const rules withheld).

    ``accessors`` must be the SAME tuple the const rules were cloned for in
    :func:`_write_generated_rules`. Gate 2 asks whether every surviving
    reference to a hoisted key is a read the const rules remove, and the clones
    are half the answer -- pass one without the other and the feature is either
    inert (gate withholds the file the clone would have cleaned) or unsafe (the
    delete rule strands a reference nothing rewrote). See #2730.

    ``repo_dir`` extends that question past the file. The const rules' delete
    guard is file-scoped, so a declaration that another file could read would be
    deleted with nothing left to define it. Such a file is withheld whole, and
    "another file" means anywhere in ``repo_dir``'s git checkout. A
    declaration no other file can name (private, local, not exported) is never
    withheld on that ground, however many other files reuse its identifier.

    ``treatment`` lets a reference inside the block a read's fold deletes go
    with it (C# and Java); the post-transform check
    ``key_const.dead_reference_survived`` refuses the flag if it did not.
    """
    allowed, withheld = [], []
    index: dict[Path, str] | None = None
    with cross_file_keys.steady_indexes(language):
        for path in paths:
            try:
                source = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):  # pragma: no cover - filtered earlier
                withheld.append(path)
                continue
            allowed_here = _const_safe_at(path, source, language, flag_key, accessors, treatment, marked=marked)
            if not allowed_here and language == "go":
                grouped = key_const.go_positional_key_consts(source, flag_key)
                if grouped:
                    logger.warning(
                        "%s: key constant %s is in a `const ( ... )` block whose entries "
                        "depend on their position (`iota`, or an entry with no value "
                        "repeating the one above it), so removing it could change the "
                        "others: it is kept, and so are its reads",
                        path,
                        ", ".join(grouped),
                    )
            if allowed_here and repo_dir is not None:
                consts = externally_visible_key_consts(source, language, flag_key)
                if consts:
                    enclosed = cross_file_php.enclosed_in(repo_dir, [path], flag_key) if language == "php" else None
                    if enclosed is not None:
                        # An unreadable file never gets here: it would make this None.
                        texts = {Path(p): Path(p).read_text(encoding="utf-8") for p in sorted(enclosed)}
                    else:
                        texts = index = index if index is not None else _source_index(repo_dir, language)
                    elsewhere = _referenced_elsewhere(texts, path, consts, language)
                    if elsewhere:
                        logger.info(
                            "%s: key constant %s is referenced from %d file(s), "
                            "so its declaration is kept",
                            path,
                            ", ".join(c.name for c in consts),
                            len(elsewhere),
                        )
                        allowed_here = False
            (allowed if allowed_here else withheld).append(path)
    return allowed, withheld


def _partition_by_readability(
    paths: list[str], language: str
) -> tuple[list[str], list[str]]:
    """Split candidate files into (hand to the engine, skip and report).

    Only ever splits anything for a language whose profile opts in — Dart today
    — so for every other language this is one dict lookup per file and both
    lists come back as they went in. See
    :func:`~flag_cleanup.syntax.source_is_unreadable`.

    An unreadable file is NOT dropped: it goes to the caller's `unprocessable`,
    the same channel a file the engine could not parse uses, so the pull request
    says the flag is still referenced there. A file that cannot be READ at all
    (a decoding error) is left in the transform list rather than skipped here —
    `_candidate_files` already byte-matched it, so this would be a new failure
    mode, and the engine's own abort path is the one that has always handled it.
    """
    readable, skipped = [], []
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - filtered earlier
            readable.append(path)
            continue
        (skipped if source_is_unreadable(source, language) else readable).append(path)
    if skipped:
        # Named by display name rather than hardcoded, because the opt-in lives
        # on the profile: the day a second language takes it, this line must not
        # still say Dart. The `await` hint stays — it is the only shape known to
        # reach here, and a warning that says only "could not be parsed" leaves
        # the reader with nothing to do about it.
        logger.warning(
            "%d %s file(s) could not be parsed and were left untouched: %s. "
            "In Dart this is almost always a local named `await` — valid Dart "
            "that no tree-sitter grammar can read back; rename it and the next "
            "run will clean the file",
            len(skipped),
            _LANGUAGES[language].display_name,
            ", ".join(skipped),
        )
    return readable, skipped


def _execute(
    *,
    paths: list[str],
    piranha_language: str,
    rules_file: Path,
    const_rules_file: Path | None,
    edges_file: Path,
    substitutions: dict[str, str],
    argument_flags: dict[str, object],
    flag_key: str,
    repo_dir: str,
    entries_rules_file: Path | None = None,
    file_facts: Mapping[str, list[dict[str, str]]] | None = None,
):
    """Run Piranha over ``paths``, optionally with the const rules prepended.

    Piranha requires a config directory with canonically-named files, so one is
    assembled per run from the flat per-language files. The const rules are
    PREPENDED because seed rules fire in declaration order and they must see the
    initialiser before the generic rule rewrites it.

    The entry rules are APPENDED, and order does not matter for them: every one
    is a seed rule that matches on its own.

    ``file_facts`` are per-file facts for the engine, by path, beside the Go
    import facts this computes itself.
    """
    with tempfile.TemporaryDirectory(prefix="ff-piranha-cfg-") as cfg_dir:
        cfg = Path(cfg_dir)
        rules = rules_file.read_text(encoding="utf-8")
        if const_rules_file is not None and const_rules_file.exists():
            rules = const_rules_file.read_text(encoding="utf-8") + "\n" + rules
        if entries_rules_file is not None and entries_rules_file.exists():
            rules = rules + "\n" + entries_rules_file.read_text(encoding="utf-8")
        # The trivial-assertion rules are reached only by edges in the base
        # edges file, so they ride with it: appended wherever it is used.
        if edges_file.name.endswith("_edges.toml"):
            assertions = edges_file.with_name(
                edges_file.name.removesuffix("_edges.toml") + "_assertions.toml"
            )
            if assertions.exists():
                rules = rules + "\n" + assertions.read_text(encoding="utf-8")
        (cfg / "rules.toml").write_text(rules, encoding="utf-8")
        edges = edges_file.read_text(encoding="utf-8") if edges_file.exists() else ""
        if edges:
            (cfg / "edges.toml").write_text(edges, encoding="utf-8")

        # Go: the name each unaliased import is guessed to bind, so the engine
        # can delete one its own fold stranded (see
        # :func:`~flag_cleanup.unused.go_import_facts`). Then whatever the
        # caller computed, such as a TypeScript file's line width (see
        # :func:`_print_width_facts`).
        facts = _go_file_facts(paths) if piranha_language == "go" else {}
        facts.update({os.path.abspath(path): found for path, found in (file_facts or {}).items()})
        args = PiranhaArguments(
            piranha_language,
            paths_to_codebase=paths,
            substitutions=substitutions,
            path_to_configurations=str(cfg),
            dry_run=False,  # rewrite files in place
            # The engine deletes a file whose text becomes exactly empty unless
            # told not to. A removal that empties a file leaves it in place,
            # empty, as it always has: the file set a run commits and rolls
            # back is the one it started with.
            delete_file_if_empty=False,
            **({"file_facts": facts} if facts else {}),
            **argument_flags,
        )
        try:
            opened_by = _opened_by(rules, substitutions) if piranha_language in _SEPARATED_LANGUAGES else None
            summaries = _execute_separated(args, paths, piranha_language, flag_key, opened_by)
        except BaseException as exc:  # noqa: BLE001 - see below
            # pyo3 surfaces a Rust panic as pyo3_runtime.PanicException, which
            # derives from BaseException rather than Exception, so it can only
            # be caught this broadly. Anything else (KeyboardInterrupt, a real
            # Exception) is re-raised untouched. Matched by module + name rather
            # than by import because pyo3_runtime is not importable directly.
            if (type(exc).__module__, type(exc).__name__) != (
                "pyo3_runtime",
                "PanicException",
            ):
                raise
            message = str(exc)
            if ts_joined.holds_mark(message):
                # The panic quotes the file as the engine had it, marks and all.
                raise PiranhaTransformError(
                    f"Piranha aborted while removing {flag_key!r} from {repo_dir}: "
                    f"{ts_joined.without_marks(message)}"
                ) from None
            raise PiranhaTransformError(
                f"Piranha aborted while removing {flag_key!r} from {repo_dir}: {message}"
            ) from exc
        # What each run saw and wrote: Gate 1 judges a C# test the grammar
        # misgroups by the tree the engine folded along.
        for summary in summaries:
            syntax.record_engine_view(summary.path, summary.original_content, summary.content)
        return summaries


#: The engine's language names under which statements are kept apart.
_SEPARATED_LANGUAGES = {
    _LANGUAGES[name].piranha_id: name for name in ("ts", "tsx", "js")
}


# The same rules serve every engine call of a flag, and every flag of a run
# whose accessors don't change.
@lru_cache(maxsize=16)
def _seed_holes(rules: str) -> frozenset[str]:
    """The holes of the rules in ``rules`` the engine starts from."""
    return frozenset(
        name for rule in tomllib.loads(rules).get("rules", ())
        if rule.get("is_seed_rule", True) for name in rule.get("holes", ())
    )


def _opened_by(rules: str, substitutions: Mapping[str, str]) -> re.Pattern | None:
    """What a file has to contain for the engine to open it under ``rules``, or
    ``None`` when it opens every file: one of the values it fills the holes of
    the rules it starts from with, ``true`` and ``false`` aside."""
    names = _seed_holes(rules)
    if not names:
        return None
    values = [v for v in map(substitutions.get, sorted(names)) if v and v.lower() not in ("true", "false")]
    try:
        return re.compile("|".join(values)) if values else None
    except re.error:
        return None


def _execute_separated(
    args, paths: list[str], piranha_language: str, flag_key: str, opened_by: re.Pattern | None = None
) -> list:
    """The engine's run, with the statements of a TypeScript or JavaScript file
    kept apart while it edits (:mod:`flag_cleanup.ts_joined`). Every file it
    marked is on disk without its marks when this returns or raises. A file
    without ``opened_by`` is one the engine won't open, and is not parsed."""
    grammar = _SEPARATED_LANGUAGES.get(piranha_language)
    if grammar is None:
        return execute_piranha(args)
    marked: dict[str, ts_joined.Separated] = {}
    try:
        for path in paths:
            try:
                source = Path(path).read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if opened_by is not None and not opened_by.search(source):
                continue
            try:
                separated = ts_joined.separate(source, grammar)
            except ts_joined.MarkLeft as problem:
                raise PiranhaTransformError(f"{path} can't be edited for {flag_key!r}: {problem}") from problem
            if separated is not None:
                marked[path] = separated
                Path(path).write_bytes(separated.marked.encode("utf-8"))
        if not marked:
            return execute_piranha(args)
        by_path = {os.path.abspath(path): path for path in marked}
        summaries = []
        for summary in execute_piranha(args):
            path = by_path.get(os.path.abspath(summary.path))
            if path is None and ts_joined.holds_mark(summary.content):
                raise PiranhaTransformError(f"removing {flag_key!r} moved a mark into {summary.path}")
            if path is not None:
                separated = marked[path]
                try:
                    content = ts_joined.rejoin(separated, summary.content, grammar)
                except ts_joined.MarkLeft as problem:
                    raise PiranhaTransformError(f"removing {flag_key!r} from {path}: {problem}") from problem
                if content is None:
                    raise PiranhaTransformError(
                        f"removing {flag_key!r} from {path} would run two statements "
                        "together without a semicolon"
                    )
                summary = ts_joined.SeparatedSummary(summary, separated, content)
                Path(path).write_bytes(content.encode("utf-8"))
                del marked[path]
            summaries.append(summary)
        return summaries
    finally:
        for path, separated in marked.items():
            Path(path).write_bytes(separated.original.encode("utf-8"))


def _print_width_facts(paths: list[str], repo_dir: str) -> dict[str, list[dict[str, str]]]:
    """Each file's ``print_width`` fact, the width :func:`ts_list_join.line_limit`
    reads for it, by absolute path. A file it gives no width joins nothing.

    The engine joins, under this width, a layout its own edits made
    unnecessary: a parameter or argument list shrunk to one element, a value
    wrapped after its ``=`` or ``:``, and a JSX element spread over lines.
    Read off the customer's bytes, before any pass marks a file: a mark is a
    long identifier, and a file whose width falls back to its longest line
    would otherwise measure the mark."""
    facts = {}
    for path in paths:
        try:
            original = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        width = ts_list_join.line_limit(path, original, repo_dir)
        if width is not None:
            facts[os.path.abspath(path)] = [{"print_width": str(width)}]
    return facts


def _formatter_width_facts(
    paths: list[str], language: str, repo_dir: str
) -> dict[str, list[dict[str, str]]]:
    """Each Python or Dart file's ``print_width`` fact, the width its
    formatter writes to (:mod:`flag_cleanup.line_width`), by absolute path.
    The engine puts a Python bracket pair or a Dart initializer its own edit
    let fit back on one line under it. Read off the customer's bytes, before
    any pass marks a file. Other languages get none."""
    if language not in ("python", "dart"):
        return {}
    facts = {}
    for path in paths:
        if language == "python":
            if not path.endswith((".py", ".pyi")):
                continue
            try:
                original = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            width = line_width.python_line_limit(path, original, repo_dir)
        else:
            if not path.endswith(".dart"):
                continue
            width = line_width.dart_page_width(path, repo_dir)
        if width is not None:
            facts[os.path.abspath(path)] = [{"print_width": str(width)}]
    return facts


def _jsx_runtime_facts(paths: list[str], repo_dir: str) -> dict[str, list[dict[str, str]]]:
    """The ``jsx_runtime = "automatic"`` fact for each file in ``paths`` that
    holds JSX (by text, ``</`` or ``/>``, as the engine's guard finds it) and
    whose every compiler config sets the automatic runtime
    (:func:`~flag_cleanup.cross_file_ts.jsx_automatic`), by absolute path.

    Under that runtime an element calls a function the compiler imports
    itself, never one the file binds, so the engine's stranded-import
    specifier rules lift their JSX guard for a file carrying the fact. A file
    with an ``@jsx`` pragma still keeps the guard: the engine withholds on the
    pragma whatever the fact says. Any doubt about the config answers no fact,
    which keeps the guard: a missed tidy rather than a broken build."""
    from flag_cleanup import cross_file_ts

    facts = {}
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError:
            continue
        if (b"</" in data or b"/>" in data) and cross_file_ts.jsx_automatic(path, repo_dir):
            facts[os.path.abspath(path)] = [{"jsx_runtime": "automatic"}]
    return facts


def _ts_file_facts(paths: list[str], repo_dir: str) -> dict[str, list[dict[str, str]]]:
    """:func:`_print_width_facts`, :func:`_jsx_runtime_facts` and
    :func:`_module_scope_facts` together, by absolute path: one fact each, side
    by side in the file's list."""
    facts = _print_width_facts(paths, repo_dir)
    for found in (_jsx_runtime_facts(paths, repo_dir), _module_scope_facts(paths, repo_dir)):
        for path, more in found.items():
            facts.setdefault(path, []).extend(more)
    return facts


def _module_scope_facts(paths: list[str], repo_dir: str) -> dict[str, list[dict[str, str]]]:
    """The ``module_scope_reflection = "none"`` fact for every file in ``paths``,
    by absolute path, when nothing in the checkout reaches a module's top-level
    binding by name from another file
    (:func:`~flag_cleanup.cross_file_ts.module_scope_reflection`, the rewire API).
    The engine deletes a module-private function the fold stranded only in a file
    carrying it; without it, every such function stays."""
    from flag_cleanup import cross_file_ts

    if cross_file_ts.module_scope_reflection(repo_dir):
        return {}
    return {os.path.abspath(path): [{"module_scope_reflection": "none"}] for path in paths}


def _go_file_facts(paths: list[str]) -> dict[str, list[dict[str, str]]]:
    """:func:`~flag_cleanup.unused.go_import_facts` and
    :func:`~flag_cleanup.go_predeclared.unshadowed_facts` for each Go file in
    ``paths``, by absolute path."""
    facts = {}
    for path in paths:
        if not path.endswith(".go"):
            continue
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found = go_import_facts(source) + go_predeclared.unshadowed_facts(path, source)
        if found:
            facts[os.path.abspath(path)] = found
    return facts


def _summaries_to_diff(summaries, repo_dir: str) -> str:
    """Build a single unified diff from Piranha's per-file output summaries.

    Hunks are ordered by path. Piranha returns its summaries in an order that
    varies between runs, and Gate 2 can split one transform across two engine
    invocations whose results are simply concatenated — so without this the
    same flag over the same tree produces a differently-ordered diff each time.
    That string is what the customer reads in a dry run.
    """
    # Spelled from the REPOSITORY root, whatever directory this pass swept,
    # so the diffs of several passes concatenate into one patch that applies
    # from the checkout root. The residue passes hand back absolute paths and
    # the engine hands back paths as it was given them; both go through the
    # one helper every other rendered path uses.
    root = report_paths.repository_root(repo_dir)
    # Outside a checkout there is no repository root, and the swept directory
    # stands in for it. `repo_dir` may name a single FILE (a supported
    # `directories` value), in which case it is relativised against its
    # parent, so the header names the file rather than `.`.
    if root is None:
        fallback = Path(repo_dir)
        root = str(fallback.parent if fallback.is_file() else fallback)
    chunks: list[str] = []
    for summary in sorted(summaries, key=lambda s: s.path):
        before = summary.original_content
        after = summary.content
        gone = file_deletion.deleted(summary)
        if before == after and not gone:
            continue
        chunks.append(file_diff(report_paths.shown(summary.path, root), before, after, gone=gone))
    return "".join(chunks)


def file_diff(rel: str, before: str, after: str, *, gone: bool = False) -> str:
    """The unified diff of one file, ``rel`` from the repository root, taking
    ``before`` to ``after`` (or deleting it, with ``gone``)."""
    # A deleted file is spelled the way git spells one: its new side is
    # /dev/null. An empty file has no hunk, so its headers stand alone.
    tofile = "/dev/null" if gone else f"b/{rel}"
    diff = list(
        difflib.unified_diff(
            _lines(before),
            _lines(after),
            fromfile=f"a/{rel}",
            tofile=tofile,
        )
    )
    if not diff:
        diff = [f"--- a/{rel}\n", f"+++ {tofile}\n"]
    return "".join(_terminated(diff))


#: What git prints for a file whose final line carries no terminator. Emitted
#: verbatim so the diff says which side lacked one instead of quietly implying
#: both had it.
_NO_NEWLINE_MARKER = "\\ No newline at end of file\n"


def _lines(text: str) -> list[str]:
    """``text`` as newline-terminated lines, split the way **git** splits it.

    ``str.splitlines`` also breaks on ``\\f``, ``\\v``, ``\\x1c`` and
    ``\\u2028`` — all of which are legal *inside* a TypeScript string literal
    and none of which git treats as a line break. Splitting on those produced
    a diff with more lines than the file has, at offsets the reviewer cannot
    match up against their editor. Only the final line can come back
    unterminated here, which is what makes :func:`_terminated` exact.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _terminated(diff: Iterable[str]) -> Iterator[str]:
    """``diff`` with every line newline-terminated, git's marker where it was not.

    ``unified_diff`` emits content lines exactly as handed to it, so the last
    line of a file with no trailing newline arrives unterminated and fuses
    with whatever is printed next — the other side of its own hunk, and then
    the following file's ``--- a/…`` header, which vanishes. The diff is the
    entire visible result of a dry run, so a swallowed header means the
    customer approves a change they were never shown.

    Only content lines can be unterminated: the headers carry ``unified_diff``'s
    own ``lineterm``, which is left at its ``"\\n"`` default.
    """
    for line in diff:
        if line.endswith("\n"):
            yield line
        else:
            yield f"{line}\n"
            yield _NO_NEWLINE_MARKER
