"""What a removal pull request says: its title, body and commit message.

Extracted from ``orchestrate`` so ``pr_command`` produces byte-identical
content when it regenerates a pull request. A second implementation would
drift — and the first thing to drift would be the caveats, which are the part
a reviewer most needs to be able to trust.

Nothing here touches the network, the filesystem or git: given a candidate and
a config it returns strings.
"""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import quote

from dataclasses import replace

from flag_cleanup import call_site_comments, comment_sentences, report_paths, stale_comments
from flag_cleanup.client import Candidate
from flag_cleanup.config import Config
from flag_cleanup.discarded_calls import DISCARDED_CALL, HOISTED_CALL
from flag_cleanup.failing_assertions import FLAG_VALUE_ASSERTION
from flag_cleanup.inert_calls import DECLARED_CALL, HOOK_CALL, HOOK_CALL_KEPT
from flag_cleanup.argument_effects import DROPPED_INOUT
from flag_cleanup.ts_argument_effects import ASSUMED_CONTEXT, DROPPED_CALL
from flag_cleanup.ts_unread_members import UNREAD_FACTORY_PARAMETER
from flag_cleanup.constant_args_csharp import KEPT as KEPT_CONSTANT, REMOVED as REMOVED_CONSTANT
from flag_cleanup.constant_method_csharp import INLINED as INLINED_CONSTANT_METHOD, KEPT as KEPT_CONSTANT_METHOD
from flag_cleanup.forwarder_csharp import INLINED as INLINED_FORWARDER, KEPT as KEPT_FORWARDER
from flag_cleanup.passthrough_csharp import DELETED as DELETED_PASSTHROUGH, KEPT as KEPT_PASSTHROUGH, NAMED as NAMED_PASSTHROUGH
from flag_cleanup.cross_file_keys import (
    ENUM_DYNAMIC,
    ENUM_UNPROVEN,
    KEPT,
    LEFT,
    LEFT_COMPETING,
    NAME_NOT_UNIQUE,
    ROUTE_GATE,
    ROUTE_GATE_UNREAD,
    TEST_OVERRIDE,
    TEST_OVERRIDE_DROPPED,
)
from flag_cleanup import go_emptied, go_handles, go_store_defaults
from flag_cleanup.mock_stubs import (
    DUPLICATE_TEST,
    FALSE_TITLE,
    INERT_OVERRIDE,
    KEY_MODULE_MOCK,
    ACCESSOR_MODULE_MOCK,
    MockedModule,
    BEFORE_EVERY_TEST,
    OTHER_FLAGS_TEST,
    one_line,
    FOLDED_TEST,
    GATE_NAMED,
    PINNED_PARAMETER,
    PINNED_STUB,
    REBUILT,
    RENAMED_FOR_GATE,
    RENAMED_METHOD,
    EMPTIED_SUITE,
    OWN_TEST,
    SETTER_TEST,
    SETUP_TEST,
    REACHED_TEST,
    DEFAULT_TEST,
    DEFAULT_TEST_KEPT,
    SIBLING_TEST,
    KEPT_VALUE_TEST,
    OTHER_DEFINITION,
    TEST,
    TEST_CLASS,
    TEST_DEFINITION,
    TEST_PHASE,
    TEST_ROWS,
    THEORY_FACT,
    COUNT_WORD,
)
from flag_cleanup.python_patches import DeletedClass
from flag_cleanup.residue import Residue
from flag_cleanup import cs_gate_delete
from flag_cleanup.removed_state_tests import REMOVED_STATE_MIXED_TEST, REMOVED_STATE_TEST
from flag_cleanup.inert_load import DECLARED_LOAD
from flag_cleanup.python_constant_function import COLLAPSED_FUNCTION
from flag_cleanup import python_stored_attributes, ts_title_state
from flag_cleanup.ruby_guard_methods import EMPTIED_KIND as EMPTIED_METHOD
from flag_cleanup.python_attribute_fold import REMOVED_KIND as REMOVED_ATTRIBUTE
from flag_cleanup.ruby_ivar_fold import KEPT_KIND as KEPT_IVAR
from flag_cleanup.indirect_assertions import TEST_TO_RUN
from flag_cleanup.python_assigned_pins import REPLACING_TEST
from flag_cleanup.python_flag_overrides import OVERRIDING_TEST
from flag_cleanup.ruby_reports import CONSTANT_CONDITION, LEFT_PIN, LEFT_PINS, RED_TEST, TITLED_OFF_TEST, UNREAD_TEST
from flag_cleanup.ruby_reports import UNSET_DEFAULT as FLIPPER_UNSET_DEFAULT
from flag_cleanup.cross_file_php_features import REMOVED_FEATURE_CLASS
from flag_cleanup.kt_unread_entries import ENUM_DATA_PATH, REMOVED_ENUM_BRANCH, REMOVED_ENUM_ENTRY
from flag_cleanup.ts_readiness_gates import EDITED_COMMENT, KEPT_GUARD, NAMED_IN_COMMENT, REMOVED_GATE, REMOVED_GUARD
from flag_cleanup.ts_test_providers import UNWRAPPED_PROVIDER
from flag_cleanup.ts_hook_deps import EMPTIED_EFFECT
from flag_cleanup.ts_tests import (
    IDENTICAL_TEST, OFF_BRANCH_TEST, REMOVED_DEFAULT, RENAMED_TEST, STALE_HELPER, STALE_PREMISE, STALE_TITLE,
    VACUOUS_ASSERTION,
)
from flag_cleanup.urls import without_userinfo

if TYPE_CHECKING:
    from flag_cleanup.constant_wrappers import ConstantWrapper

logger = logging.getLogger(__name__)

#: Directory names a build usually writes into. Used in exactly two places,
#: both chosen so that being WRONG about one is cheap:
#:
#: 1. Skipped when scanning for references the transform could not process.
#:    That scan's answer is rendered in the PR body as "N file(s) still
#:    reference this flag and were not processed", so its cost is a wrong,
#:    scary caveat on a complete removal. A repository that commits its
#:    compiled output (a published library: ``dist/index.js``,
#:    ``dist/index.mjs``) got that caveat on every PR, naming build artefacts
#:    the reviewer cannot act on and that the next build regenerates anyway.
#: 2. :func:`_rewritten_build_output`, which annotates the PR body with the
#:    generated files this run DID rewrite.
#:
#: NOT applied to the transform, and #2634 is the record of why that stayed
#: true once the js language made these directories reachable. These names are
#: conventions, not guarantees: a repository that keeps hand-written source in
#: one of them must still be cleaned correctly, and a `.ts` file here is
#: processed exactly as before. The asymmetry is the whole design — the worst
#: case of a wrong skip is a missing warning, or a mislabelled note, about a
#: generated file; the worst case of a wrong TRANSFORM skip is a flag left
#: half-removed, in a pull request claiming it was removed.
#:
#: That asymmetry USED TO BE UNREACHABLE on this side, and the history is worth
#: keeping: ``_unprocessed_references`` scanned only the extensions no
#: configured language covered, so with `js` configured a `.js` file was never
#: examined and this constant was dead code for it — #2634's "move both halves
#: or neither" could not be honoured by editing this set, because emptying it
#: entirely still yielded no caveat. The scan now covers every known extension,
#: so the skip below is live again and is the only thing keeping committed build
#: output out of the caveat. Pinned by
#: ``test_emptying_the_generated_dirs_skip_now_restores_the_caveat``.
_GENERATED_DIRS = frozenset(
    {"dist", "build", "out", "coverage", ".next", ".nuxt", ".output", ".svelte-kit", ".turbo"}
)


def is_dead(status: str) -> bool:
    """Is this candidate ``Dead`` (ready PR) rather than ``Stale`` (draft)?

    ``status`` arrives PascalCase on the wire (``"Dead"``/``"Stale"``), so the
    comparison is case-insensitive — a literal ``== "dead"`` would quietly
    make EVERY pull request a draft. Anything unrecognized is treated as the
    safer draft case, matching what ``_warn_on_unrecognized_status`` promises.
    """
    return status.strip().lower() == "dead"


def pr_title(candidate: Candidate) -> str:
    # A PR title is plain text, not markdown — no code fences here.
    word = "dead" if is_dead(candidate.status) else "stale"
    return f"Remove {word} feature flag: {_one_line(candidate.key)}"


def commit_message(candidate: Candidate) -> str:
    served = "true" if candidate.treatment else "false"
    return (
        f"chore: remove feature flag {_one_line(candidate.key)}\n"
        "\n"
        f"Status: {_one_line(candidate.status)}. The flag serves {served}, so the "
        f"code behind the {'on' if candidate.treatment else 'off'} branch was kept.\n"
        "\n"
        "Generated by the Featureflip flag-cleanup Action (deterministic Piranha "
        "rewrite, no LLM).\n"
    )


def _and_list(items: list[str]) -> str:
    """Join for prose: ``a``; ``a and b``; ``a, b and c``."""
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _rewritten_build_output(diff: str) -> tuple[str, ...]:
    """Paths in ``diff`` that sit under a conventionally-generated directory.

    Since #2607 the js language covers `.js`/`.mjs`/`.jsx`/`.cjs`, so a
    repository that commits its bundles has them REWRITTEN rather than merely
    reported (#2634). That is the correct behaviour and this tool keeps it: a
    generated-dir file is transformed like any other, so no live read can
    survive one and the "flag removed" claim stays true. Measured, the rewrite
    lands even on minified output — bundlers mangle local names but preserve
    property access and string literals, so `t.client.boolVariation("k",!1)`
    matches the rules exactly as the source it came from does.

    What it costs is review: a minified hunk is unreviewable in practice, and a
    reviewer who finds one in a PR titled "Remove dead feature flag" has no way
    to tell why it is there. So the body names them, the way ``stranded``
    names the statements it deleted — the fix for #2634 is information, not a
    behaviour change.

    Reading the DIFF rather than the candidate list is deliberate: the diff is
    the authoritative record of what this pull request actually contains, so
    the note cannot name a file the PR does not touch. And it is the safe place
    to be approximate — a header-shaped content line mislabels a note, which a
    reviewer can ignore, where the same slip in a transform-side prune would
    half-remove a flag. Every edge case named below is pinned by
    ``test_rewritten_build_output_reads_only_real_diff_headers``, including
    that spoof, which is asserted to produce the stray name rather than
    pretended not to exist.
    """
    paths: list[str] = []
    lines = diff.splitlines()
    for index, line in enumerate(lines[:-1]):
        if not line.startswith("--- a/") or not lines[index + 1].startswith("+++ b/"):
            continue
        before, after = line[len("--- a/") :], lines[index + 1][len("+++ b/") :]
        # `_summaries_to_diff` never renames, so the two halves of a real
        # header always agree. A content line that merely LOOKS like one
        # (`++ b/x` added renders as `+++ b/x`) is unlikely to be preceded by
        # a matching `--- a/x`, and costs only a stray name if it is.
        if before != after:
            continue
        # `parts[:-1]` — directory components only, so a FILE named `dist`
        # is not mistaken for the directory.
        if not _GENERATED_DIRS.isdisjoint(PurePosixPath(before).parts[:-1]):
            paths.append(before)
    return tuple(dict.fromkeys(paths))


#: ``bindings`` kinds that name something KEPT, each with a callout of its own,
#: rather than a binding this run removed.
REPORTED_BINDING_KINDS = frozenset(
    {
        "bare import",
        "marked import",
        "marked local",
        "module marker",
        "unread parameter",
        "unread member",
        "unread constructor parameter",
        UNREAD_FACTORY_PARAMETER,
        "unread local",
        "untyped null",
        "removed parameter",
        "removed member",
        "changed constructor",
        "kept argument local",
        "failing assertion",
        TEST_TO_RUN,
        REMOVED_STATE_TEST,
        REMOVED_STATE_MIXED_TEST,
        "constant guard",
        COLLAPSED_FUNCTION,
        EMPTIED_METHOD,
        KEPT_IVAR,
        CONSTANT_CONDITION,
        OVERRIDING_TEST,
        REPLACING_TEST,
        *LEFT_PINS,
        FLIPPER_UNSET_DEFAULT,
        TITLED_OFF_TEST,
        REMOVED_ATTRIBUTE,
        *python_stored_attributes.KINDS,
        "unread binding",
        "emptied override",
        "dropped default argument",
        "removed comment",
        comment_sentences.REWORDED_KIND,
        call_site_comments.CALL_SITE_KIND,
        stale_comments.REMOVED_BRANCH_KIND,
        stale_comments.KEPT_BRANCH_KIND,
        stale_comments.FLAG_STATE_KIND,
        stale_comments.DELETED_REMOVED_BRANCH_KIND,
        stale_comments.KEPT_DIRECTIVE_KIND,
        stale_comments.KEPT_DIRECTIVE_EMPTY_BLOCK_KIND,
        stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_KIND,
        stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_EMPTY_BLOCK_KIND,
        stale_comments.REMOVED_TYPE_CHECKER_DIRECTIVE_KIND,
        stale_comments.DELETED_TYPE_CHECKER_DIRECTIVE_KIND,
        RENAMED_TEST,
        VACUOUS_ASSERTION,
        STALE_TITLE,
        STALE_PREMISE,
        STALE_HELPER,
        IDENTICAL_TEST,
        OFF_BRANCH_TEST,
        KEY_MODULE_MOCK,
        ACCESSOR_MODULE_MOCK,
        OTHER_FLAGS_TEST,
        UNWRAPPED_PROVIDER,
        EMPTIED_EFFECT,
        REMOVED_DEFAULT,
        INERT_OVERRIDE,
        DECLARED_LOAD,
        REMOVED_FEATURE_CLASS,
        REMOVED_ENUM_ENTRY,
        REMOVED_ENUM_BRANCH,
        ENUM_DATA_PATH,
        DISCARDED_CALL,
        HOISTED_CALL,
        DROPPED_CALL,
        ASSUMED_CONTEXT,
        DROPPED_INOUT,
        DECLARED_CALL,
        go_handles.SIDE_EFFECTS,
        INLINED_FORWARDER,
        KEPT_FORWARDER,
        REMOVED_CONSTANT,
        KEPT_CONSTANT,
        INLINED_CONSTANT_METHOD,
        KEPT_CONSTANT_METHOD,
        DELETED_PASSTHROUGH,
        KEPT_PASSTHROUGH,
        NAMED_PASSTHROUGH,
        REMOVED_GATE,
        REMOVED_GUARD,
        KEPT_GUARD,
        NAMED_IN_COMMENT,
        EDITED_COMMENT,
        HOOK_CALL,
        HOOK_CALL_KEPT,
    }
)


def _removed_feature_class_lines(removed: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Laravel Pennant feature class whose file was
    deleted, or nothing."""
    if not removed:
        return []
    count = len(removed)
    return [
        f"> **{count} feature class{'' if count == 1 else 'es'} deleted.** "
        f"{'Its' if count == 1 else 'Each'} name is this flag's key, every place "
        "in the repository that named the class was a read of the flag, and "
        f"every read was removed above, so the file holding "
        f"{'it' if count == 1 else 'each'} went with it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_enum_entry_lines(
    entries: list[tuple[str, str]], branches: list[tuple[str, str]]
) -> list[str]:
    """The callout naming each enum entry deleted because nothing read it,
    and each ``when`` branch that named it, or nothing."""
    if not entries:
        return []
    count = len(entries)
    rows = [*[(p, t) for p, t in entries], *[(p, t) for p, t in branches]]
    return [
        f"> **{count} enum entr{'y' if count == 1 else 'ies'} deleted.** "
        f"{'Its' if count == 1 else 'Each'} holds this flag's key and no code "
        "reads it: every mention in the repository was the declaration or a "
        "`when` branch that only names it. The enum is not iterated, looked up "
        "by name or ordered by position anywhere this run could find. Check the "
        "stored values and the remote configuration that still carry the key:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
        "",
    ]


def _enum_data_path_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The warning naming each deleted enum entry that stored or incoming data may still name. It
    is given for every deletion, since a library that reads or writes enums by name can reach the
    enum through a type this run cannot follow; the libraries found in the repository are named
    when there are any."""
    if not rows:
        return []
    items = []
    for entry, libraries in (text.partition(": ")[::2] for _, text in rows[:20]):
        found = f" (found in this repository: {libraries})" if libraries else ""
        items.append(
            f"> - Stored or incoming data that names {_md_code(entry)} (JSON, request parameters, "
            f"database rows) will no longer decode{found}."
        )
    return [
        "> **Check stored and incoming data for the deleted enum "
        f"entr{'y' if len(rows) == 1 else 'ies'}.** A library that reads or writes enums by name "
        "can reach the enum through a type this run cannot follow:",
        ">",
        *items,
        *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
        "",
    ]


def _declared_load_lines(declared: list[tuple[str, str]]) -> list[str]:
    """The callout naming each import deleted on the customer's
    ``side-effect-free-modules`` input, or nothing."""
    if not declared:
        return []
    count = len(declared)
    return [
        f"> **ℹ️ {count} import{' was' if count == 1 else 's were'} deleted on "
        "your `side-effect-free-modules` input.** The removal left "
        f"{'it' if count == 1 else 'each'} with nothing to import, and it would "
        "have stayed as a bare import for its module load. You listed that "
        "module as one whose load does nothing, so it went; nothing here proved "
        "it. Restore the line if the module does work when it loads:",
        ">",
        *[
            f"> - {_md_code(path)}: {_md_code(specifier)} is listed in `side-effect-free-modules`"
            for path, specifier in declared[:20]
        ],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _bare_import_lines(bare_imports: list[tuple[str, str]]) -> list[str]:
    """The callout naming each import cut down to a bare one, or nothing.

    A TypeScript or JavaScript import whose names the fold left unused is not
    deleted when the original file loaded its module, because loading a module
    can do work and nothing here can tell whether this one does: the import
    becomes a bare ``import "…"`` that keeps the load. Most modules do nothing
    on load, so most of these lines are junk to the reviewer, and a generic
    sentence left them to be found in the diff. Each is named instead, with
    the exact line to delete.

    A CommonJS ``const { client } = require("…")`` is the same case in the
    other module system: it is cut down to ``require("…");``, which keeps the
    load and binds nothing, so it is listed here too and the heading names
    whichever spellings the list holds.

    A Go import a fold stranded is kept as a blank ``import _ "…"`` only when the
    package's load was found to do work (:mod:`flag_cleanup.go_load_effects`), so
    those get a callout of their own that says so.
    """
    go = [(path, text) for path, text in bare_imports if text.startswith('import _ "')]
    if go:
        rest = [(path, text) for path, text in bare_imports if not text.startswith('import _ "')]
        count = len(go)
        noun = "import was" if count == 1 else "imports were"
        return [
            f"> **{count} Go {noun} kept as a blank `import _` so the package still "
            "loads.** Nothing in the file uses the package any more, but Go runs a "
            "package's `init` functions and `var` initializers whenever it is imported, "
            "and this one's may do work: an `init`, or a `var` set by a call, in it or in "
            "a package it imports. If this program does not need that work, delete the line:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in go[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
            *_bare_import_lines(rest),
        ]
    if not bare_imports:
        return []
    count = len(bare_imports)
    noun = "import was" if count == 1 else "imports were"
    spellings = " or ".join(
        f"`{spelling}`"
        for spelling in ("import", "require")
        if any(text.startswith(spelling) for _, text in bare_imports)
    )
    return [
        f"> **{count} {noun} kept as a bare {spellings} so the module still "
        "loads.** Nothing in the file uses what it imported any more, but the "
        "original file loaded the module, and loading it may do work such as "
        "creating a client or registering a handler. This tool cannot tell "
        "whether it does. If it does nothing, delete the line:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in bare_imports[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _module_marker_lines(marked: list[tuple[str, str]]) -> list[str]:
    """The callout naming each file whose last import became ``export {};``, or
    nothing.

    The line is in the diff with no visible reason for it, so the reason is
    given here: an ``import`` or ``export`` is what makes a TypeScript or
    JavaScript file a module, and deleting the last one would have turned the
    file into a script.
    """
    if not marked:
        return []
    count = len(marked)
    noun = "file" if count == 1 else "files"
    return [
        f"> **{count} {noun} kept as a module with `export {{}};`.** The fold "
        "left the file's last `import` unused, so the import was removed. An "
        "`import` or `export` is what makes a file a module, though, and "
        "without one it becomes a script: top-level `await` stops compiling "
        "and top-level names become globals. `export {};` keeps it a module "
        "and loads nothing. If the file never needed to be a module, delete "
        "the line:",
        ">",
        *[f"> - {_md_code(path)}" for path, _ in marked[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_parameter_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each C# primary-constructor parameter the fold left
    unread, or nothing.

    First of the binding notes because it is the one that can fail a build:
    CS9113 is a warning, and an error under ``TreatWarningsAsErrors``. Nothing
    was changed, so each is listed for the reviewer to act on; see
    :mod:`~flag_cleanup.primary_constructor` for why it is not removed.
    """
    if not unread:
        return []
    count = len(unread)
    noun = "parameter is" if count == 1 else "parameters are"
    return [
        f"> **⚠️ {count} primary-constructor {noun} no longer read.** Every "
        "read was a flag read this pull request removed, so the C# compiler "
        "now warns CS9113 (`Parameter '…' is unread`), which fails the build "
        "in a project with `TreatWarningsAsErrors`. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "removing a parameter changes the constructor that every `new` and "
        "every dependency-injection registration of the type calls. Remove "
        f"{'it' if count == 1 else 'each'} along with the argument callers "
        "pass, or suppress CS9113 for it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_constructor_lines(
    removed: list[tuple[str, str]], changed: list[tuple[str, str]]
) -> list[str]:
    """The note naming each constructor parameter this pull request removed,
    with every caller's argument, or nothing.

    Not a warning: the removal was proven against every caller in the
    repository. The one thing no proof can see is a caller outside it, which
    is what the second list is for.
    """
    if not removed:
        return []
    count = len(removed)
    noun = "constructor parameter was" if count == 1 else "constructor parameters were"
    lines = [
        f"> **{count} {noun} removed.** Every read of "
        f"{'it' if count == 1 else 'them'} was a flag read this pull request "
        "removed, or an assignment to a private field removed with it, so the "
        "parameter and the argument each caller passed for it were deleted:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]
    if changed:
        one = len(changed) == 1
        lines += [
            "> **Constructor signature changed.** "
            f"{'This class is' if one else 'These classes are'} exported or "
            "public, so code outside this repository that constructs "
            f"{'it' if one else 'them'} must drop the same argument:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in changed[:20]],
            *([f"> - ...and {len(changed) - 20} more"] if len(changed) > 20 else []),
            "",
        ]
    return lines


def _forwarder_lines(inlined: list[tuple[str, str]], kept: list[tuple[str, str]]) -> list[str]:
    """The notes naming each C# method this removal left doing nothing but
    calling one method on one of its parameters: inlined at every call and
    deleted, or kept for the reason given. See
    :mod:`~flag_cleanup.forwarder_csharp`."""
    lines: list[str] = []
    if inlined:
        count = len(inlined)
        lines += [
            f"> **{count} helper{' was' if count == 1 else 's were'} inlined.** This "
            f"removal left {'it' if count == 1 else 'each'} doing nothing but calling "
            "one method on one of its parameters. Every call in the repository now "
            f"makes that call directly, and the helper went with its doc comment:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in inlined[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if kept:
        count = len(kept)
        lines += [
            f"> **ℹ️ {count} helper{' now only forwards' if count == 1 else 's now only forward'} "
            "a call.** This removal left "
            f"{'it' if count == 1 else 'each'} doing nothing but calling one method on "
            "one of its parameters. It was kept for the reason given, so its callers "
            "could make that call directly, and its doc comment may still describe "
            "what was removed:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in kept[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    return lines


def _constant_parameter_lines(removed: list[tuple[str, str]], kept: list[tuple[str, str]]) -> list[str]:
    """The notes naming each C# parameter or record property this removal
    left passed one literal everywhere: removed with its arguments, its
    reads folded, or kept for the reason given. See
    :mod:`~flag_cleanup.constant_args_csharp`."""
    lines: list[str] = []
    if removed:
        count = len(removed)
        lines += [
            f"> **{count} parameter{' was' if count == 1 else 's were'} removed.** This "
            f"removal left every call passing the same literal for {'it' if count == 1 else 'each'}, "
            "so the literal now stands where it was read, the branch it chose against is gone, "
            "and the argument went from every call. A test that passed the other value, "
            "or read it, went too:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if kept:
        count = len(kept)
        lines += [
            f"> **⚠️ {count} parameter{' is' if count == 1 else 's are'} now passed the same literal "
            "at every call this removal changed.** "
            f"{'It was' if count == 1 else 'Each was'} kept for the reason given, so the branch "
            f"{'it chooses' if count == 1 else 'each chooses'} against may now be dead; check whether "
            "it can go:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in kept[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    return lines


def _passthrough_lines(
    deleted: list[tuple[str, str]], kept: list[tuple[str, str]], named: list[tuple[str, str]]
) -> list[str]:
    """The notes naming each C# filter, middleware or pipeline behaviour
    this removal left only calling the next step: deleted with its
    registrations and attributes, or kept for the reason given, and the
    prose still naming a deleted one. See
    :mod:`~flag_cleanup.passthrough_csharp`."""
    lines: list[str] = []

    def listed(rows: list[tuple[str, str]]) -> list[str]:
        return [
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
            *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
            "",
        ]

    if deleted:
        count = len(deleted)
        lines += [
            f"> **{count} pipeline step{' was' if count == 1 else 's were'} deleted.** This removal left "
            f"{'it' if count == 1 else 'each'} doing nothing but calling the next step, so "
            f"{'it' if count == 1 else 'each'} went with every registration and attribute applying it:",
            ">",
            *listed(deleted),
        ]
    if named:
        lines += [
            "> **ℹ️ Prose still names a deleted pipeline step.** Reword or delete it:",
            ">",
            *listed(named),
        ]
    if kept:
        count = len(kept)
        lines += [
            f"> **⚠️ {count} pipeline step{' now does' if count == 1 else 's now do'} nothing but call "
            "the next one.** "
            f"{'It was' if count == 1 else 'Each was'} kept for the reason given; check whether it can go:",
            ">",
            *listed(kept),
        ]
    return lines


def _constant_method_lines(inlined: list[tuple[str, str]], kept: list[tuple[str, str]]) -> list[str]:
    """The notes naming each C# method this removal left returning one
    ``bool`` literal: inlined at every call and deleted, or kept for the
    reason given. See :mod:`~flag_cleanup.constant_method_csharp`."""
    lines: list[str] = []
    if inlined:
        count = len(inlined)
        lines += [
            f"> **{count} method{' was' if count == 1 else 's were'} inlined.** This removal left "
            f"{'it' if count == 1 else 'each'} returning the same `true` or `false` whatever "
            "it was given. Every call in the repository now has that literal, the branch it "
            "chose against is gone, and the method went (with its class, or its file, when "
            "nothing else was left in it). A test that called it went too:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in inlined[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if kept:
        count = len(kept)
        lines += [
            f"> **⚠️ {count} method{' now returns' if count == 1 else 's now return'} the same "
            "literal whatever it is given.** "
            f"{'It was' if count == 1 else 'Each was'} kept for the reason given, so a caller "
            "may still branch on a value that no longer changes; check whether it can go:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in kept[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    return lines


def _removed_member_lines(removed: list[tuple[str, str]]) -> list[str]:
    """The note naming each private field this pull request removed, or nothing.

    Not a warning: nothing the deletion skipped could do work. See
    :mod:`~flag_cleanup.ts_field_removal`.
    """
    if not removed:
        return []
    count = len(removed)
    noun = "private field was" if count == 1 else "private fields were"
    return [
        f"> **{count} {noun} removed.** Every read of "
        f"{'it' if count == 1 else 'them'} was a flag read this pull request "
        "removed, and nothing its deletion skips can do work: its initializer, "
        "if any, is a literal, a name or a property access, and the only thing "
        "writing it was a constructor statement, deleted with it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_dart_field_lines(removed: list[tuple[str, str]]) -> list[str]:
    """The note naming each Dart private field this pull request removed, or
    nothing. Not a warning; see :mod:`~flag_cleanup.dart_field_removal`."""
    if not removed:
        return []
    count = len(removed)
    noun = "Dart private field was" if count == 1 else "Dart private fields were"
    return [
        f"> **{count} {noun} removed.** Every read of "
        f"{'it' if count == 1 else 'them'} was a flag read this pull request "
        "removed, so `dart analyze` would report `unused_field`, and nothing its "
        "deletion skips can do work: its initializer, if any, is constant, "
        "calls a constructor that only builds the object, or never runs "
        "because the field is `late` or `static`. A constructor parameter "
        "that only set it went "
        "too, with the argument every caller in the repository passed for it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_csharp_field_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each C# private field the fold left unread, or
    nothing. The compiler is silent; IDE0052 reports it, an error under
    ``EnforceCodeStyleInBuild``. See :mod:`~flag_cleanup.cs_unread_fields`
    for when one is removed instead."""
    if not unread:
        return []
    count = len(unread)
    noun = "field is" if count == 1 else "fields are"
    return [
        f"> **⚠️ {count} C# private {noun} no longer read.** Every read was a "
        "flag read this pull request removed. The compiler does not warn, but "
        "the IDE0052 analyzer does, which fails a build that enforces code style. "
        f"{'It was' if count == 1 else 'They were'} left in place because the "
        "constructor parameter that sets it could not be removed safely (a "
        "caller of the class could not be proven, or its argument may do work), "
        "or something other than one constructor parameter sets it. Remove "
        f"{'it' if count == 1 else 'each'}, with whatever sets it and any "
        "argument callers pass for it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_dart_field_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Dart private field the fold left unread, or
    nothing. ``dart analyze`` reports it as ``unused_field`` and exits
    non-zero. See :mod:`~flag_cleanup.dart_field_removal` for when one is
    removed instead."""
    if not unread:
        return []
    count = len(unread)
    noun = "field is" if count == 1 else "fields are"
    return [
        f"> **⚠️ {count} Dart private {noun} no longer read.** Every read was a "
        "flag read this pull request removed, and `dart analyze` now reports "
        "`unused_field`, which fails a CI that gates on the analyzer. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "a constructor that sets it could not be changed safely (a caller of "
        "the class could not be proven, or its argument may do work), its "
        "initializer may do work, it is annotated or still assigned, deleting "
        "it would leave an import or a private declaration unused, or its "
        "library has `part` files. Remove "
        f"{'it' if count == 1 else 'each'}, with whatever sets it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _failing_assertion_lines(failing: list[tuple[str, str]]) -> list[str]:
    """The callout naming each assertion the removal turned into one that can
    only fail, or nothing. Nothing edits these: the test checked the branch
    this pull request deletes, and whether to delete or rewrite it is the
    reviewer's call."""
    if not failing:
        return []
    count = len(failing)
    noun = "assertion now fails" if count == 1 else "assertions now fail"
    return [
        f"> **⚠️ {count} {noun}.** {'It' if count == 1 else 'Each'} checked a flag read "
        "this pull request replaced with a literal, and the literal is the value the "
        f"assertion rejects, so the test {'it is in' if count == 1 else 'each is in'} "
        "described the branch that was removed. Delete or rewrite "
        f"{'it' if count == 1 else 'each'}:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in failing[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _test_to_run_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming each line whose tests may now fail, where the code does
    not settle it (:func:`flag_cleanup.indirect_assertions.rows`), or nothing.
    A line many tests run comes first, so the cut does not hide it."""
    if not rows:
        return []

    def reach(row: tuple[str, str]) -> int:
        if row[1].endswith("every test that calls it") or row[0].rsplit("/", 1)[-1] == "Pest.php":
            return 0
        return 1 if row[1].endswith("every test this hook runs before") else 2

    count = len(rows)
    listed = [(path, *text.split("\n", 2)) for path, text in sorted(rows, key=reach)[:20]]
    return [
        f"> **⚠️ The tests behind {count} line{'' if count == 1 else 's'} may now fail, so run them "
        "before merging.** The removal may have changed what they check, and that can't be settled "
        f"from the code. {'The line was' if count == 1 else 'The lines were'} kept:",
        ">",
        *[f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}: {note}" for path, line, text, note in listed],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_state_test_lines(deleted: list[tuple[str, str]]) -> list[str]:
    """The callout naming each test deleted because every assertion in it
    became one that can only fail, or nothing."""
    if not deleted:
        return []
    count = len(deleted)
    noun = "test was" if count == 1 else "tests were"
    return [
        f"> **⚠️ {count} {noun} deleted.** Every assertion in "
        f"{'it' if count == 1 else 'each'} checked a flag read this pull request "
        "replaced with a literal, and the literal is the value the assertion rejects, "
        f"so {'it' if count == 1 else 'each'} tested only the branch that was removed. "
        "Nothing else in it asserted, and nothing it used was left unused. Check "
        f"{'it' if count == 1 else 'each one'}:",
        ">",
        *[f"> - {_md_code(path)} — {_md_code(title)}" for path, title in deleted[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_state_mixed_test_lines(deleted: list[tuple[str, str]]) -> list[str]:
    """The callout naming each test deleted although it asserted other things
    too, with the assertion of the flag's read that decided it, or nothing.
    Each row's text is the title, a newline, then the assertions."""
    if not deleted:
        return []
    count = len(deleted)
    noun = "test was" if count == 1 else "tests were"
    rows = []
    for path, text in deleted[:20]:
        title, _, quoted = text.partition("\n")
        rows.append(f"> - {_md_code(path)} — {_md_code(title)}, which asserted {_md_code(quoted)}")
    return [
        f"> **⚠️ {count} {noun} deleted that asserted other things too.** "
        f"{'It' if count == 1 else 'Each'} compared this flag's read with `true` or `false`, "
        "and this pull request replaced the read with the literal that comparison rejects: "
        f"{'the test' if count == 1 else 'each test'} ran in the state this pull request removes "
        "(a stub or a setting put it there), so what else it asserted describes that state too. "
        f"Check {'it' if count == 1 else 'each one'}:",
        ">",
        *rows,
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _declared_call_lines(declared: list[tuple[str, str]]) -> list[str]:
    """The callout naming each discarded call deleted because its callee is
    listed in the customer's ``side-effect-free-calls`` input, or nothing."""
    if not declared:
        return []
    count = len(declared)
    noun = "call was" if count == 1 else "calls were"
    return [
        f"> **{count} discarded {noun} deleted on your word.** The removal left "
        f"{'it' if count == 1 else 'each'} running only for its side effects, and "
        "`side-effect-free-calls` names the function as having none, so "
        f"{'it was' if count == 1 else 'they were'} deleted rather than kept. If one "
        "does do work, restore it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in declared[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _handle_constructor_lines(deleted: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Go flag handle deleted although its
    constructor does more than build it, or nothing."""
    if not deleted:
        return []
    count = len(deleted)
    return [
        f"> **{'A flag handle was' if count == 1 else f'{count} flag handles were'} "
        "deleted whose constructor does more than build it.** The constructor "
        "still runs for every other flag, but nothing it did for this one happens "
        "any more: registering it in a store or a fallback map, counting it, logging "
        "it, or anything else in its body. Code that lists, counts or orders every "
        "registered flag, such as a test asserting the set, now sees one fewer. "
        "Nothing left in the repository names the key:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in deleted[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _readiness_lines(rows: list[tuple[str, str, str]]) -> list[str]:
    """The callouts for the waits for flags to load that this removal left
    guarding no flag read: the gate components removed, the waits removed on
    their own, and the waits kept. Nothing when there are none."""
    gates = [(path, text) for path, kind, text in rows if kind == REMOVED_GATE]
    removed = [(path, text) for path, kind, text in rows if kind == REMOVED_GUARD]
    kept = [(path, text) for path, kind, text in rows if kind == KEPT_GUARD]
    lines: list[str] = []
    if gates:
        lines += [
            "> **A component that only waited for the flags to load was removed.** "
            "This removal took out the last flag it read, which left it waiting for "
            "the flag client to be ready and then rendering its children: a delay "
            "with nothing to wait for. Every place that rendered it now renders "
            "its child directly, and its file and its own test file were deleted:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in gates[:20]],
            *([f"> - ...and {len(gates) - 20} more"] if len(gates) > 20 else []),
            "",
        ]
    if removed:
        count = len(removed)
        lines += [
            f"> **{count} wait{'' if count == 1 else 's'} for the flags to load "
            f"{'was' if count == 1 else 'were'} removed.** This removal took out the "
            f"last flag read {'it' if count == 1 else 'each'} protected, and nothing "
            "left beside it can read a flag, so it only delayed the page. Restore "
            "it if something else depends on the wait:",
            ">",
            *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if kept:
        count = len(kept)
        lines += [
            f"> **{count} wait{'' if count == 1 else 's'} for the flags to load "
            f"{'was' if count == 1 else 'were'} kept.** This removal took out the "
            f"last flag read {'it' if count == 1 else 'each'} protected, so it now "
            "delays the page for nothing, but it could not be removed safely for "
            "the reason given. Delete it by hand if nothing else needs it:",
            ">",
            *[f"> - {_md_code(path)}: {text}" for path, text in kept[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    edited = [(path, *comment_sentences.decode(text)) for path, kind, text in rows if kind == EDITED_COMMENT]
    if edited:
        count = len(edited)
        lines += [
            f"> **{count} comment{' was' if count == 1 else 's were'} edited.** "
            f"{'It' if count == 1 else 'Each'} compared its own code with a component this "
            "pull request deleted, in a clause opening a sentence (`Like X, …`). The "
            "clause was cut and the next word capitalised; nothing else was touched:",
            ">",
            *[
                f"> - {_md_code(f'{path}:{line}')}: {_md_code(before)} became {_md_code(after)}"
                for path, line, before, after in edited[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    named = _state_rows(rows, NAMED_IN_COMMENT)
    if named:
        count = len(named)
        lines += [
            f"> **ℹ️ {count} comment{' names' if count == 1 else 's name'} a component "
            "this pull request deleted.** Comments are never edited by this tool; "
            f"reword or delete {'it' if count == 1 else 'each'}:",
            ">",
            *[f"> - {_md_code(path)} line {line}: {_md_code(text)}" for path, line, text in named[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    return lines
def _test_scaffolding_lines(
    vacuous: list[tuple[str, str]], titles: list[tuple[str, str]], premises: list[tuple[str, str]] = (),
    helpers: list[tuple[str, str]] = (),
) -> list[str]:
    """The callout naming each kept test line that may still describe the
    removed branch, or nothing."""
    if not vacuous and not titles and not premises and not helpers:
        return []
    count = len(vacuous) + len(titles) + len(premises) + len(helpers)
    lines = [
        f"> **{count} test line{'' if count == 1 else 's'} may still describe the removed "
        f"branch.** Each is in a test this pull request kept. Check "
        f"{'it' if count == 1 else 'each'}, and delete or reword it:",
        ">",
    ]
    if vacuous:
        lines.append(
            "> - An assertion that something is NOT shown, where only the removed "
            "branch ever showed it, so it now passes whatever the code does:"
        )
        lines += [f">   - {_md_code(path)}: {_md_code(text)}" for path, text in vacuous[:20]]
        if len(vacuous) > 20:
            lines.append(f">   - ...and {len(vacuous) - 20} more")
    if titles:
        lines.append(
            "> - A title that still speaks of the flag beside a test about the "
            "removed branch that this pull request deleted:"
        )
        lines += [f">   - {_md_code(path)}: {_md_code(text)}" for path, text in titles[:20]]
        if len(titles) > 20:
            lines.append(f">   - ...and {len(titles) - 20} more")
    if premises:
        lines.append(
            "> - A title saying the flag is off, on a test kept because what it "
            "asserts still holds without the flag; only the title is out of date:"
        )
        lines += [f">   - {_md_code(path)}: {_md_code(text)}" for path, text in premises[:20]]
        if len(premises) > 20:
            lines.append(f">   - ...and {len(premises) - 20} more")
    if helpers:
        lines.append(
            "> - A test helper whose name still speaks of a flag, though this pull request took "
            "out the flag it was given; only the name is out of date:"
        )
        lines += [f">   - {_md_code(path)}: {_md_code(text)}" for path, text in helpers[:20]]
        if len(helpers) > 20:
            lines.append(f">   - ...and {len(helpers) - 20} more")
    return [*lines, ""]


def _identical_test_lines(identical: list[tuple[str, str]]) -> list[str]:
    """The callout naming each pair of kept tests this pull request left
    doing exactly the same thing, or nothing."""
    if not identical:
        return []
    count = len(identical)
    lines = [
        f"> **{count} pair{'' if count == 1 else 's'} of kept tests now do exactly the same "
        f"thing.** This pull request took the flag's value out of "
        f"{'one of them' if count == 1 else 'one of each pair'}, so one of the two tests "
        "nothing the other does not. They were left as they are: neither, or both, pinned the "
        "branch this pull request deleted, or the file stores a snapshot under each title. "
        f"Delete or rewrite one of {'them' if count == 1 else 'each pair'}:",
        ">",
    ]
    for path, text in identical[:20]:
        title, _, sibling = text.partition("\n")
        lines.append(f"> - {_md_code(path)}: {_md_code(title)}, the same as {_md_code(sibling)}")
    if count > 20:
        lines.append(f"> - ...and {count - 20} more")
    return [*lines, ""]


def _unwrapped_provider_lines(unwrapped: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Featureflip test provider this run unwrapped,
    or nothing."""
    if not unwrapped:
        return []
    count = len(unwrapped)
    noun = "test provider was" if count == 1 else "test providers were"
    return [
        f"> **{count} Featureflip {noun} unwrapped.** This pull request emptied "
        f"{'its' if count == 1 else 'their'} flag overrides, and nothing the test "
        "renders loads a Featureflip module, even through the modules it imports, "
        f"so {'it was' if count == 1 else 'each was'} replaced by what it wrapped:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unwrapped[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _emptied_effect_lines(effects: list[tuple[str, str]]) -> list[str]:
    """The callout naming each React effect this run deleted because the
    fold left its callback empty, or nothing."""
    if not effects:
        return []
    count = len(effects)
    noun = "effect was" if count == 1 else "effects were"
    return [
        f"> **{count} emptied React {noun} deleted.** Folding the flag out left "
        f"{'its' if count == 1 else 'each'} callback with nothing to run. Every hook "
        "after it in the component moves up one place, the same in every render, "
        "which React allows:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in effects[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _kept_hook_call_lines(kept: list[tuple[str, str]]) -> list[str]:
    """The callout naming each discarded read-only hook call kept because a
    test mocks or spies on that hook, or nothing."""
    if not kept:
        return []
    count = len(kept)
    noun = "hook call is" if count == 1 else "hook calls are"
    return [
        f"> **{count} discarded {noun} kept.** Nothing reads "
        f"{'its' if count == 1 else 'their'} result, but a test in this repository "
        "mocks or spies on the hook and may count its calls. Delete "
        f"{'it' if count == 1 else 'each'} if that test does not:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in kept[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _hook_call_lines(hooks: list[tuple[str, str]]) -> list[str]:
    """The callout naming each discarded call to a read-only framework hook
    the removal left behind and then deleted, or nothing."""
    if not hooks:
        return []
    count = len(hooks)
    noun = "hook call was" if count == 1 else "hook calls were"
    return [
        f"> **{count} discarded {noun} deleted.** Nothing read "
        f"{'its' if count == 1 else 'their'} result any more, and "
        f"{'it is' if count == 1 else 'each is'} a React, React Router or Featureflip "
        "hook that only reads a value, called unconditionally at the top of its "
        "component, so deleting it changes nothing the component renders:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in hooks[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _discarded_call_lines(discarded: list[tuple[str, str]]) -> list[str]:
    """The callout naming each call the removal kept running as a discard
    (`_ = getClient(…)`), or nothing.

    Its local was left unread, but the call may do work, so it was not
    deleted. Often it only fetched a client or built a context for the read
    that went, which the reviewer can tell and the run cannot.
    """
    if not discarded:
        return []
    count = len(discarded)
    noun = "call is" if count == 1 else "calls are"
    return [
        f"> **{count} {noun} kept only to be discarded.** "
        f"{'Its' if count == 1 else 'Each'} result was stored in a variable that "
        "only the removed flag read used. A call can have side effects, so "
        f"{'it was' if count == 1 else 'each was'} kept as `_ = …` and still runs. "
        "If it only fetched a client or built an evaluation context for that read, "
        "delete the line, and then anything only it used. Naming the function in "
        "`side-effect-free-calls` has later removals delete such calls themselves:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in discarded[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _hoisted_call_lines(hoisted: list[tuple[str, str]]) -> list[str]:
    """The callout naming each receiver or argument of a folded flag read that
    calls something, kept as `_ = …` ahead of the statement, or nothing.

    Go runs a call's receiver and arguments before the call, so they ran
    whatever the flag said; folding the read would have stopped them. Very
    often the call only built a context or fetched a client for the read
    (`r.Context()`, `getClient()`), which the reviewer can tell and the run
    cannot.
    """
    if not hoisted:
        return []
    count = len(hoisted)
    noun = "call is" if count == 1 else "calls are"
    return [
        f"> **{count} {noun} kept from the removed flag read.** "
        f"{'It was' if count == 1 else 'Each was'} a receiver or an argument of the read "
        "and called something, which Go ran before the read whatever the flag said, so "
        f"{'it was' if count == 1 else 'each was'} kept as `_ = …` ahead of the statement, "
        "in the order Go ran it. If it only built a context or fetched a client for the "
        "read, delete the line, and then anything only it used. Naming the function in "
        "`side-effect-free-calls` has later removals delete such calls themselves:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in hoisted[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _assumed_context_lines(assumed: list[tuple[str, str]]) -> list[str]:
    """The callout naming each value a removed read was handed that was taken
    for the evaluation context by its name, or nothing."""
    if not assumed:
        return []
    count = len(assumed)
    return [
        f"> **{count} {'value' if count == 1 else 'values'} taken for the context of a removed read.** Nothing "
        "used that read's answer, and such a read is removed only when it was not handed a callback. "
        f"{'This value was' if count == 1 else 'These values were'} taken for the read's evaluation context by "
        "name. If one is a function that was given the flag's answer, it is no longer "
        "called. The lines are those before the removal:",
        ">",
        *[f"> - {_md_code(path)} line {line}: {_md_code(value)}"
          for path, text in assumed[:20] for line, _colon, value in [text.partition(": ")]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _dropped_call_lines(dropped: list[tuple[str, str]]) -> list[str]:
    """The callout naming each call, and what goes like one, that no longer
    runs because the flag read it was an argument of is gone, or nothing.

    Most built the evaluation context for that read, which the reviewer can
    tell and the run cannot.
    """
    if not dropped:
        return []
    count = len(dropped)
    # A `return`, `throw` or `print` in an argument is listed here too.
    noun = "call or expression no longer runs" if count == 1 else "calls or expressions no longer run"
    named = [(path, *text.partition(": ")[::2]) for path, text in dropped[:20]]
    return [
        f"> **{count} {noun}.** {'It was' if count == 1 else 'Each was'} an argument of a "
        "removed flag read, so it went with the read. That is right for a call that only "
        "built the read's evaluation context. If it did anything else, put it back as a "
        "statement of its own. Naming the function in `side-effect-free-calls` stops later "
        "removals from listing it. The lines are those before the removal:",
        ">",
        *[f"> - {_md_code(path)} line {line}: {_md_code(call)}" for path, line, call in named],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _dropped_inout_lines(dropped: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Swift ``&value`` a removed read was handed, or
    nothing."""
    if not dropped:
        return []
    count = len(dropped)
    named = [(path, *text.partition(": ")[::2]) for path, text in dropped[:20]]
    return [
        f"> **{count} {'value is' if count == 1 else 'values are'} no longer passed `inout`.** A removed flag "
        "read was handed `&value`, so it could have changed it. Check that nothing relied on that. The lines "
        "are those before the removal:",
        ">",
        *[f"> - {_md_code(path)} line {line}: {_md_code(value)}" for path, line, value in named],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _constant_guard_lines(guards: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Laravel guard helper the fold made constant, or
    nothing. One that passed was deleted; one that always stops was rewritten to
    the call it was (``abort_unless(false, 404)`` to ``abort(404)``), and the
    code after it can no longer run."""
    if not guards:
        return []
    count = len(guards)
    noun = "guard was" if count == 1 else "guards were"
    return [
        f"> **{count} Laravel {noun} decided.** Each was an `abort_unless`, `abort_if`, "
        "`throw_unless` or `throw_if` call on a flag read this pull request replaced "
        "with a literal. A guard that now always passes is deleted. One that now "
        "always stops is rewritten to the `abort` or `throw` it was, and whatever "
        "follows it in the same block is unreachable, which a reviewer may want to delete:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in guards[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _collapsed_function_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Python function the fold left returning one value
    on every path, now reduced to that return, or nothing. The statements it
    lost were checked to do nothing else, but they were the customer's."""
    if not rows:
        return []
    count = len(rows)
    noun = "function was" if count == 1 else "functions were"
    return [
        f"> **{count} {noun} reduced to a constant.** Folding the flag out left every "
        "`return` of each one the same literal. The statements before them only fed "
        "that result (assignments, environment reads, string tests and comparisons), "
        "and none of them could do anything else, so they were removed:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _emptied_method_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Ruby method the fold left with an empty body, or
    nothing. Each is kept, because something outside the file may still call it
    by name, and a reviewer may want to delete it with its callers."""
    if not rows:
        return []
    count = len(rows)
    noun = "method was" if count == 1 else "methods were"
    return [
        f"> **{count} {noun} left empty.** Folding the flag out removed every "
        "statement of each one, so it now does nothing and returns `nil`. Each is "
        "kept because its callers, a callback registered elsewhere, a route or a "
        "view may still name it; a reviewer may want to delete it together with them:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _constant_condition_lines(rows: list[tuple[str, str]]) -> list[str]:
    if not rows:
        return []
    count = len(rows)
    noun = "condition is" if count == 1 else "conditions are"
    return [
        f"> **⚠️ {count} {noun} now constant but left in place.** The other side calls "
        "a method, and folding would stop it running. The branch such a condition "
        "can no longer reach is still in the file: check the call has no effect you "
        "need, then remove both:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _left_pin_lines(candidate: Candidate, rows: tuple[tuple[str, str, str], ...]) -> list[str]:
    """The callout naming the pins of the removed value left in Ruby specs, and
    the tests still here that may have run with it."""
    if not rows:
        return []
    called = {LEFT_PIN: "hook pin ", RED_TEST: "test "}
    noted = {UNREAD_TEST: ", which may be a test that runs with the removed value; check it"}
    listed = [
        f"> - {_md_code(path)}: {called.get(kind, '')}{_md_code(text)}{noted.get(kind, '')}" for path, kind, text in rows[:30]
    ]
    more = Counter(path for path, _, _ in rows[30:])
    listed += [f"> - ...and {count} more in {_md_code(path)}" for path, count in more.items()]
    return [
        f"> **⚠️ Specs may have run with `{candidate.key}` at the removed value.** The tests listed "
        "were not deleted, because the code does not show that they always ran with it: a hook, "
        "a helper or the test itself sets the flag in a way that may not apply to every test, or "
        "a test beside them sets the kept value. The ones about the removed branch fail "
        "now. Update or delete them, and the pins listed, before merging:",
        ">",
        *listed,
        "",
    ]


def _overriding_test_lines(candidate: Candidate, rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming the Python tests that set the flag through a helper
    (:mod:`flag_cleanup.python_flag_overrides`), or nothing."""
    if not rows:
        return []
    count = len(rows)
    more = Counter(path for path, _ in rows[30:])
    return [
        f"> **⚠️ {count} test{'' if count == 1 else 's'} that set{'s' if count == 1 else ''} `{candidate.key}` may now fail.** "
        "Each names the flag through a helper that overrides flags for a test, and the code doesn't show "
        "that it always hands over the kept value. The code no longer asks for the flag, so what the test "
        "sets has no effect. Update or delete the ones about the removed branch before merging:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:30]],
        *[f"> - ...and {n} more in {_md_code(path)}" for path, n in more.items()],
        "",
    ]


def _replacing_test_lines(candidate: Candidate, rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming the Python tests that run with something in the accessor's place
    (:mod:`flag_cleanup.python_assigned_pins`), or nothing."""
    if not rows:
        return []
    count = len(rows)
    more = Counter(path for path, _ in rows[30:])
    return [
        f"> **⚠️ {count} test{'' if count == 1 else 's'} that replace{'s' if count == 1 else ''} the function reading "
        f"`{candidate.key}` may now fail.** Each runs with something else in the function's place, by an assignment, that "
        "answers the removed value or an unclear one, and it runs or may run code this pull request changed. That code no "
        "longer calls the function. Run them, and update or delete the ones about the removed branch before merging:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:30]],
        *[f"> - ...and {n} more in {_md_code(path)}" for path, n in more.items()],
        "",
    ]


def _flipper_unset_lines(candidate: Candidate, bindings: tuple[tuple[str, str, str], ...]) -> list[str]:
    if not any(kind == FLIPPER_UNSET_DEFAULT for _, kind, _ in bindings):
        return []
    titled = sorted({(path, text) for path, kind, text in bindings if kind == TITLED_OFF_TEST})
    return [
        f"> **⚠️ Specs that never enable `{candidate.key}` may now fail.** Flipper answers "
        "`false` for a feature a test never enabled, and `false` was the removed value: "
        "such a spec ran the branch this pull request deletes, and now runs the kept one. "
        "Which specs reach a read of the flag cannot be told from the code alone. Run them "
        "before merging.",
        *(
            [
                ">",
                "> These tests are still here, titled as running with the flag off:",
                ">",
                *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in titled[:20]],
                *([f"> - ...and {len(titled) - 20} more"] if len(titled) > 20 else []),
            ]
            if titled
            else []
        ),
        "",
    ]


def _kept_ivar_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Ruby instance variable the fold left assigned a
    literal, or nothing. Its reads later in the same method were folded where
    that was proven; the assignment stays, because a view or another method
    may read it."""
    if not rows:
        return []
    count = len(rows)
    noun = "instance variable now holds" if count == 1 else "instance variables now hold"
    return [
        f"> **{count} {noun} a constant.** The flag read it stored was replaced by "
        "the literal. Its reads later in the same method were folded where nothing "
        "else in the repository can change it; the assignment is kept because a "
        "view, another method or a serializer may still read it, and a reviewer may "
        "want to fold those too:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_attribute_lines(rows: list[tuple[str, str]]) -> list[str]:
    """The callout naming each private Python attribute the run folded at its
    reads and deleted, or nothing."""
    if not rows:
        return []
    count = len(rows)
    noun = "private attribute was" if count == 1 else "private attributes were"
    return [
        f"> **{count} {noun} removed.** The flag read it stored was replaced by the "
        "literal at every read, and the assignment deleted: nothing else in the "
        "repository names it. Check that nothing outside the repository reads it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _stored_attribute_rows(bindings, kind: str) -> list[tuple[str, str]]:
    return [(path, text) for path, found, text in bindings if found == kind]


def _stored_attribute_lines(bindings: tuple[tuple[str, str, str], ...]) -> list[str]:
    """The callouts of :mod:`flag_cleanup.python_stored_attributes`: each attribute that now
    holds the literal with every use of it, the test files naming the flag, and a trusted
    accessor's own tests."""
    module = python_stored_attributes
    lines: list[str] = []

    def listed(rows: list[str]) -> list[str]:
        return [">", *rows[:20], *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []), ""]

    if stored := _stored_attribute_rows(bindings, module.STORED_KIND):
        one = len(stored) == 1
        lines += [
            f"> **⚠️ This removal is partial: {len(stored)} attribute{' that stores' if one else 's that store'} the flag "
            f"{'is' if one else 'are'} kept.** The flag read became the literal; everything that reads or sets the "
            "attribute stays as written and still works, so the removed branch is still in the code. Finish the "
            "removal by hand:",
            *listed([
                f"> - {_md_code('{}:{}'.format(path, text.partition(chr(10))[0]))}: {_md_code(text.partition(chr(10))[2])}"
                for path, text in stored
            ]),
        ]
        if uses := _stored_attribute_rows(bindings, module.USE_KIND):
            lines += [
                "> Every place that names such an attribute, by its name alone, so some may be another object's:",
                *listed([
                    f"> - {_md_code(path)}: {_md_code(text.partition(chr(10))[0])}, line{'s' if ',' in text else ''} "
                    + text.partition("\n")[2]
                    for path, text in uses
                ]),
            ]
    if tests := _stored_attribute_rows(bindings, module.TEST_KIND):
        lines += [
            f"> **⚠️ {len(tests)} file{' of test code names' if len(tests) == 1 else 's of test code name'} this flag, so "
            "run your tests before merging: some may now fail.** A test that turns the flag off now runs with it on, or "
            "the other way round:",
            *listed([f"> - {_md_code(path)}, line{'s' if ',' in text else ''} {text}" for path, text in tests]),
        ]
    if reach := _stored_attribute_rows(bindings, module.REACH_KIND):
        one = len(reach) == 1
        lines += [
            f"> **ℹ️ {len(reach)} other test file{'' if one else 's'} may rely on this flag.** "
            f"{'It uses' if one else 'They use'} the module the flag is read through, import one that names it, or only compare its key:",
            *listed([
                f"> - {_md_code(path)}" + (f", line{'s' if ',' in text else ''} {text}" if text else ": its other tests")
                for path, text in reach
            ]),
        ]
    if stored:
        lines += [
            "> **Run your whole test suite before merging.** The lists above show tests that name the flag directly. "
            "Others can reach it through a constant, a fixture or a helper.",
            "",
        ]
    if own := _stored_attribute_rows(bindings, module.OWN_TESTS_KIND):
        lines += [
            f"> **ℹ️ {len(own)} test file{'' if len(own) == 1 else 's'} of a trusted accessor "
            f"{'was' if len(own) == 1 else 'were'} kept as written.** The tests hand the accessor this flag's key as test "
            "data, and the accessor stays. Run them before merging, and change the key before you delete the flag's "
            "definition:",
            *listed([f"> - {_md_code(path)}" for path, _ in own]),
        ]
    return lines


def _kept_argument_local_lines(kept: list[tuple[str, str]]) -> list[str]:
    """The callout naming each local whose only reader was an argument this
    pull request removed with a constructor parameter, or nothing.

    The local stays because its initializer may do work (a call, a mock), so
    it is now declared and never read.
    """
    if not kept:
        return []
    count = len(kept)
    noun = "local is" if count == 1 else "locals are"
    return [
        f"> **⚠️ {count} {noun} no longer read.** {'It was' if count == 1 else 'Each was'} "
        "passed only as the argument of a constructor parameter this pull request "
        f"removed. {'It was' if count == 1 else 'They were'} left in place because "
        "the value it is set to may do work. Remove "
        f"{'it' if count == 1 else 'each'} if that work is not needed:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in kept[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _untyped_advice(path: str) -> str:
    """What a ``null`` with no type may do in the language of ``path``: Kotlin
    fails to compile or picks another overload, Dart takes it as ``dynamic``
    and may throw."""
    if path.endswith(".dart"):
        return "is now `null` without a type; a call on it can throw when the program runs, so write its old type"
    return "is now `null` without a type; if the build fails there, or another overload may now be called, write its old type"


def _untyped_null_lines(untyped: list[tuple[str, str]]) -> list[str]:
    """Each variable the removal left a ``null`` with no type, and that is used
    in a way that may need one."""
    if not untyped:
        return []
    return [
        "> **Check these variables, which have lost their type:**",
        ">",
        *[f"> - {_md_code(name)} in {_md_code(path)} {_untyped_advice(path)}" for path, name in untyped[:20]],
        *([f"> - ...and {len(untyped) - 20} more"] if len(untyped) > 20 else []),
        "",
    ]


def _unread_local_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each local the fold left declared and never read, or nothing.

    The local stays because its initializer may do work (a call, a builder
    chain), so deleting it is the reviewer's call.
    """
    if not unread:
        return []
    count = len(unread)
    noun = "local is" if count == 1 else "locals are"
    return [
        f"> **⚠️ {count} {noun} no longer read.** {'It was' if count == 1 else 'Each was'} "
        "read only by code this pull request removed. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        f"the value {'it is' if count == 1 else 'they are'} set to may do work. Remove "
        f"{'it' if count == 1 else 'each'} if that work is not needed:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_member_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each TypeScript or JavaScript private member the fold
    left unread, or nothing.

    The TypeScript family's counterpart of :func:`_unread_parameter_lines`,
    and next to it for the same reason: under ``noUnusedLocals`` it fails
    ``tsc``. See :mod:`~flag_cleanup.ts_field_removal` and
    :mod:`~flag_cleanup.ctor_param_ts` for when one is removed instead.
    """
    if not unread:
        return []
    count = len(unread)
    noun = "member is" if count == 1 else "members are"
    return [
        f"> **⚠️ {count} private class {noun} no longer read.** Every read was "
        "a flag read this pull request removed. With `noUnusedLocals` on, "
        "`tsc` now reports it (TS6133, or TS6138 for a constructor parameter "
        "property), and ESLint's recommended `no-unused-private-class-members` "
        "reports a `#` member in any project. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "removing a constructor parameter property changes the constructor "
        "that every `new` and every dependency-injection registration of the "
        "class calls, and not every caller could be proven, or because a "
        "field's initializer may do work or something other than a "
        "constructor parameter assigns it. Remove "
        f"{'it' if count == 1 else 'each'}, with any argument callers pass for "
        "it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


#: The source files whose unread rows get the JVM callout.
_JVM_SUFFIXES = (".java", ".kt", ".kts")


def _unread_jvm_lines(unread: list[tuple[str, str]], parameters: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Java or Kotlin private member, and each plain
    Kotlin primary-constructor parameter, the fold left unread, or nothing.

    Neither compiler rejects one; the linters JVM builds commonly gate on
    do. See :mod:`~flag_cleanup.jvm_unread_members`.
    """
    rows = unread + parameters
    if not rows:
        return []
    count = len(rows)
    noun = "member or constructor parameter is" if count == 1 else "members or constructor parameters are"
    return [
        f"> **⚠️ {count} Java/Kotlin private {noun} no longer read.** Every "
        "read was a flag read this pull request removed. The compiler accepts "
        "it, but detekt (`UnusedPrivateProperty`, `UnusedParameter`), Error "
        "Prone (`UnusedVariable`), PMD (`UnusedPrivateField`) and Sonar report "
        "it, which fails a build that gates on them. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "removing it changes the constructor that every caller and every "
        "dependency-injection container or framework calls, and not every "
        "construction of the class could be proven, or because its "
        "initializer may do work, an annotation or framework may still use "
        "it, or something other than a constructor parameter sets it. Remove "
        f"{'it' if count == 1 else 'each'}, with any argument callers pass for "
        "it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_factory_parameter_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each TypeScript or JavaScript factory function's
    parameter this pull request left unread, or nothing: the members that
    read it were this flag's, and they were folded or deleted."""
    if not unread:
        return []
    count = len(unread)
    noun = "parameter is" if count == 1 else "parameters are"
    return [
        f"> **⚠️ {count} factory {noun} no longer read.** The members that "
        "read it returned this flag, and this pull request folded or deleted "
        "them. With `noUnusedParameters` on, `tsc` now reports it (TS6133), and "
        "ESLint's `no-unused-vars` does when it is the last parameter. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "removing a parameter changes every call of the function. Remove "
        f"{'it' if count == 1 else 'each'}, with the argument callers pass for "
        "it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_constructor_parameter_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each plain TypeScript or JavaScript constructor
    parameter this pull request left unread, or nothing.

    Usually a subclass's: its ``super(…)`` passed the parameter on, and lost
    that argument when the base class's parameter was removed. Next to the
    private members for the same reason, though it fails ``tsc`` only under
    ``noUnusedParameters``. See :func:`flag_cleanup.ctor_param_ts.plan_parameter`
    for when one is removed instead.
    """
    if not unread:
        return []
    count = len(unread)
    noun = "parameter is" if count == 1 else "parameters are"
    return [
        f"> **⚠️ {count} constructor {noun} no longer read.** Every read was "
        "removed by this pull request: a flag read, or the argument a "
        "`super(…)` call passed on to a parameter removed from the base class. "
        "With `noUnusedParameters` on, `tsc` now reports it (TS6133), and "
        "ESLint's `no-unused-vars` does when it is the last parameter. "
        f"{'It was' if count == 1 else 'They were'} left in place because "
        "removing a parameter changes the constructor that every `new` of the "
        "class calls, and not every caller could be proven. Remove "
        f"{'it' if count == 1 else 'each'}, with the argument callers pass for "
        "it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _unread_binding_lines(unread: list[tuple[str, str]]) -> list[str]:
    """The callout naming each binding left unread by a deleted override, or nothing.

    The override read the binding and nothing else did (that is what made the
    entry deletable, see :mod:`~flag_cleanup.ts_bound_overrides`), so the
    binding is now dead. It is not removed: a parameter is part of a signature
    every caller passes into.
    """
    if not unread:
        return []
    count = len(unread)
    noun = "binding is" if count == 1 else "bindings are"
    return [
        f"> **{count} {noun} no longer read.** {'It' if count == 1 else 'Each'} "
        "held the value an override of this flag was set to, and that override "
        "was removed. "
        f"{'It was' if count == 1 else 'They were'} left in place because a "
        "call may still pass it, and removing a parameter changes every call "
        f"that does. Remove {'it' if count == 1 else 'each'}, and any argument "
        "callers pass for it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in unread[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _emptied_override_lines(emptied: list[tuple[str, str]]) -> list[str]:
    """The callout naming each object literal the entry deletions emptied, or nothing.

    Reported rather than removed: the literal is harmless, but the prop or
    argument carrying it may be pointless now, and whether it can go depends on
    whether it is optional, which is declared somewhere else.
    """
    if not emptied:
        return []
    count = len(emptied)
    noun = "literal was" if count == 1 else "literals were"
    return [
        f"> **ℹ️ {count} override {noun} left empty.** Removing this flag's "
        f"entry left {'it' if count == 1 else 'each'} as `{{}}`. That is "
        "harmless, but if the prop or argument carrying it is optional, it can "
        "go too:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in emptied[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _dropped_argument_lines(dropped: list[tuple[str, str]]) -> list[str]:
    """The callout naming each call or element a literal equal to the
    callee's default was left out of, or nothing."""
    if not dropped:
        return []
    count = len(dropped)
    noun = "argument was" if count == 1 else "arguments were"
    return [
        f"> **{count} {noun} left out as the callee's default.** Removing this "
        f"flag left {'it' if count == 1 else 'each'} equal to the value the "
        "function or component it was passed to already defaults that "
        "parameter or prop to: an override this removal emptied to `{}`, a "
        "value it folded, or the default it wrote in where a function it "
        "removed an option from used to read that option. The call passes "
        "the same value without it:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in dropped[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _removed_comment_lines(removed: list[tuple[str, str]]) -> list[str]:
    """The callout naming each comment deleted because it described nothing
    but what this pull request removes, or nothing."""
    if not removed:
        return []
    count = len(removed)
    noun = "comment was" if count == 1 else "comments were"
    return [
        f"> **{count} {noun} removed.** Each named only this flag (or a type "
        "this pull request deletes) and said nothing else, sat directly above "
        "this flag's read, a variable holding it or its registry entry, which "
        "this pull request deleted, or described the flag's state directly "
        "above a statement this pull request deleted, or was a paragraph of "
        "its own above statements this pull request deleted, or (TypeScript "
        "and JavaScript) sat directly above a statement or registry entry this "
        "pull request deleted and named nothing still in the file, so it "
        "described code that is gone, or was a tool directive for the line below it "
        "(`//nolint`, `eslint-disable-next-line`) whose statements this pull "
        "request deleted, so it suppressed nothing. A comment that names this flag and also says something "
        "else is kept, and listed further down. The removed comments, in full:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in removed[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _deleted_removed_branch_lines(rows: list[tuple[str, int, str]], deleted: str) -> list[str]:
    """The callout naming each comment deleted because every sentence of it
    described the branch this pull request removed."""
    if not rows:
        return []
    count = len(rows)
    noun = "comment describing" if count == 1 else "comments describing"
    verb = "was" if count == 1 else "were"
    return [
        f"> **{count} {noun} the removed branch {verb} deleted.** "
        f"{'It' if count == 1 else 'Each'} sat on code this pull request changed, "
        f"and every sentence of it described the flag as **{deleted}** and said "
        "nothing else, so it described code that is gone. A comment is deleted "
        "whole or not at all; this tool never rewrites one. The deleted "
        "comments, by their line before this change:",
        ">",
        *[f"> - {_md_code(f'{path}:{line}')}: {_md_code(text)}" for path, line, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _reworded_comment_lines(reworded: list[tuple[str, str]]) -> list[str]:
    """The callout naming each comment cut down to its remaining sentences:
    the ones naming this flag (or a type this pull request deletes) went, the
    rest stays as written."""
    if not reworded:
        return []
    count = len(reworded)
    noun = "comment was" if count == 1 else "comments were"
    rows = []
    for path, text in reworded[:20]:
        line, before, after = comment_sentences.decode(text)
        before, after = comment_sentences.preview(before, after)
        rows.append(f"> - {_md_code(f'{path}:{line}')}: {_md_code(before)} became {_md_code(after)}")
    return [
        f"> **{count} {noun} reworded.** Each had text that named this flag "
        "(or a type this pull request deletes, or was the flag's half of a "
        "condition such as `release flag + Pro plan`, a `key=value` item "
        "in a list, a parenthetical such as `(the flag)`, a leading `Does not "
        "check the flag;` or a `Like <deleted name>:` lead-in) and was cut down "
        "to the rest. Nothing else in the comment "
        "was touched, but read each result once, since a comment is prose and "
        "nothing checks it:",
        ">",
        *rows,
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _call_site_comment_lines(rows: list[tuple[str, int, str]]) -> list[str]:
    """The callout naming each comment at a call of a function that lost a
    read of this flag and still mentions a flag or a gate. Nothing was edited."""
    if not rows:
        return []
    count = len(rows)
    noun = "comment" if count == 1 else "comments"
    return [
        f"> **{count} {noun} at {'a call' if count == 1 else 'calls'} of a function that lost a read of "
        "this flag still mention a flag or a gate.** The calls did not change, "
        "so these were not edited. They may describe a condition the function no "
        "longer checks:",
        ">",
        *[f"> - {_md_code(f'{path}:{line}')}: {_md_code(text)}" for path, line, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _state_rows(bindings, kind: str) -> list[tuple[str, int, str]]:
    """``(path, line, text)`` for each ``kind`` row, whose text is ``"<line>: <comment>"``."""
    rows = []
    for path, row_kind, text in bindings:
        if row_kind == kind:
            line, _, comment = text.partition(": ")
            rows.append((path, int(line) if line.isdigit() else 0, comment))
    return rows


def _type_checker_directive_lines(
    rewritten: list[tuple[str, int, str]],
    emptied: list[tuple[str, int, str]] = (),
    removed: list[tuple[str, int, str]] = (),
    deleted: list[tuple[str, int, str]] = (),
) -> list[str]:
    """The warning naming each type-checker directive (``@ts-expect-error``,
    ``@ts-ignore``, ``# type: ignore``) whose type error this pull request may
    have moved: those over code it rewrote, those kept above nothing because
    deleting them would empty their block, and those removed with a
    declaration whose value was inlined into its uses, and those removed with
    the statements below them (``removed`` and ``deleted`` rows carry the line
    before this pull request). Nothing, when there are none. A directive is
    shown as written."""
    count = len(rewritten) + len(emptied) + len(removed) + len(deleted)
    if not count:
        return []
    one = count == 1

    def items(rows: list[tuple[str, int, str]], when: str = "") -> list[str]:
        return [
            *[f"> - {_md_code(path)} line {line}{when}: {_md_code_as_written(text)}" for path, line, text in rows[:20]],
            *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
        ]

    lines = [
        f"> **⚠️ {count} type-checker {'directive needs' if one else 'directives need'} a type-checker run.** "
        f"{'It' if one else 'Each'} silenced a type error on one line, and this pull request changed the code "
        f"around {'it' if one else 'each'}. Only the type checker can tell where that error is now: an unused "
        "`@ts-expect-error` fails TypeScript (`TS2578`), an unused `# type: ignore` fails mypy under "
        "`warn_unused_ignores`, and an error that moved fails wherever it landed. Run the type checker on "
        "this branch, and delete, move or restore each directive as the result requires.",
    ]
    if rewritten:
        lines += [
            ">",
            "> Kept as they were, over code this pull request rewrote (a flag read replaced by its value, or "
            "other code moved under the directive); the error may be gone, still there, or on another line:",
            ">",
            *items(rewritten),
        ]
    if emptied:
        lines += [
            ">",
            "> Kept above nothing: the code each covered was deleted, and deleting the directive would leave "
            f"its block empty, which some linters report (ESLint `no-empty`). {_unused_effect(emptied)} "
            "delete each, and the block too if nothing needs it:",
            ">",
            *items(emptied),
        ]
    if removed:
        lines += [
            ">",
            "> Removed: a type-checker directive was removed with the declaration it covered, or with a line "
            "this pull request deleted from a statement that stays; the type error may now appear where the "
            "value is used, or in what is left of the statement. Each line below is the file's before this "
            "pull request:",
            ">",
            *items(removed, " before this pull request"),
        ]
    if deleted:
        lines += [
            ">",
            "> Removed with the statements below it, which this pull request deleted. Deleting code can change "
            "the types the code after it sees (a narrowing the deleted code made), so a type error may now "
            "appear there. Each line below is the file's before this pull request:",
            ">",
            *items(deleted, " before this pull request"),
        ]
    return [*lines, ""]


def _unused_effect(rows: list[tuple[str, int, str]]) -> str:
    """What an unused directive of ``rows`` does: only ``@ts-expect-error``
    fails the build when it suppresses nothing."""
    expecting = sum("@ts-expect-error" in text for _, _, text in rows)
    if not expecting:
        return "Each suppresses nothing now;"
    if expecting == len(rows):
        return "An unused `@ts-expect-error` fails TypeScript (`TS2578`) until it goes;"
    return "An unused `@ts-expect-error` fails TypeScript (`TS2578`) until it goes, and any other suppresses nothing;"


def _kept_directive_lines(
    changed: list[tuple[str, int, str]], empty_block: list[tuple[str, int, str]] = ()
) -> list[str]:
    """The callouts naming each next-line tool directive (``//nolint``,
    ``eslint-disable-next-line``) this pull request kept: first those above
    code it changed, then those kept only because deleting them would leave
    their block empty. Nothing, when there are none. A directive is shown as
    written, its inner spacing included."""

    def items(rows: list[tuple[str, int, str]]) -> list[str]:
        return [
            *[f"> - {_md_code(path)} line {line}: {_md_code_as_written(text)}" for path, line, text in rows[:20]],
            *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
        ]

    lines: list[str] = []
    if changed:
        count = len(changed)
        one = count == 1
        lines += [
            f"> **ℹ️ {count} tool {'directive sits' if one else 'directives sit'} above code this pull "
            "request changed.** "
            f"{'It applies' if one else 'Each applies'} only to the line or statement directly below "
            f"{'it' if one else 'its own'}, and the code under {'it' if one else 'each'} changed: rewritten "
            "by this pull request, or moved under it when the code around it was rewritten. So "
            f"{'it' if one else 'each'} may now suppress nothing, or something it never covered, and a "
            "linter that reports unused suppressions (golangci-lint's `nolintlint`, ESLint's "
            f"`--report-unused-disable-directives`) may fail on {'it' if one else 'them'}. This tool deletes such a directive "
            "only when the statements below it were deleted and nothing it wrote took their place; check "
            f"{'it' if one else 'each'} and delete {'it' if one else 'those'} nothing below still needs:",
            ">",
            *items(changed),
            "",
        ]
    if empty_block:
        count = len(empty_block)
        one = count == 1
        lines += [
            f"> **ℹ️ {count} tool {'directive was' if one else 'directives were'} kept: deleting "
            f"{'it' if one else 'them'} would empty the block.** "
            f"The {'statement it applied to was' if one else 'statements they applied to were'} deleted, "
            f"so {'it suppresses' if one else 'they suppress'} nothing now, but "
            f"{'it is' if one else 'each is'} all that is left in {'its' if one else 'their'} block, and "
            "some linters report an empty block (ESLint `no-empty`, staticcheck `SA9003` for a branch). "
            f"Delete {'it' if one else 'each'}, and the block too if nothing needs it:",
            ">",
            *items(empty_block),
            "",
        ]
    return lines


def _md_code_as_written(value: str) -> str:
    """:func:`_md_code` for one line shown as written: its inner spacing is kept."""
    text = value.replace("\r", "").replace("\n", " ").strip()
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _flag_state_comment_lines(
    removed: list[tuple[str, int, str]],
    kept_rows: list[tuple[str, int, str]],
    near: list[tuple[str, int, str]],
    deleted: str,
    kept: str,
) -> list[str]:
    """The callouts naming each comment that describes the flag's state:
    first those describing the branch this pull request deleted, then those
    describing the branch it kept, then those beside its changes that
    describe some flag's state without naming this one. Nothing, when there
    are none. Comments are never edited for this."""

    def items(rows: list[tuple[str, int, str]]) -> list[str]:
        return [
            *[f"> - {_md_code(path)} line {line}: {_md_code(text)}" for path, line, text in rows[:20]],
            *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
        ]

    lines: list[str] = []
    if removed:
        count = len(removed)
        noun = "comment describes" if count == 1 else "comments describe"
        lines += [
            f"> **ℹ️ {count} {noun} behaviour this pull request removed.** "
            f"{'It describes' if count == 1 else 'Each describes'} the flag as "
            f"**{deleted}**, and the {deleted} branch is the one this pull request "
            "deleted, so the comment is now false rather than just out of date. "
            f"{'It was' if count == 1 else 'Each was'} kept because it also says "
            "something else, is a doc comment, or does not sit on code this pull "
            "request changed, and this tool deletes a comment whole but never "
            f"rewrites one; reword or delete {'it' if count == 1 else 'each'}:",
            ">",
            *items(removed),
            "",
        ]
    if kept_rows:
        count = len(kept_rows)
        noun = "comment describes" if count == 1 else "comments describe"
        lines += [
            f"> **ℹ️ {count} {noun} the flag as **{kept}**, the branch this pull "
            "request kept; that is now unconditional.** The code "
            f"{'it describes' if count == 1 else 'they describe'} no longer depends "
            "on the flag, so a qualifier like \"only while the flag is "
            f"{kept}\" no longer holds. This tool never rewrites a comment; "
            f"reword {'it' if count == 1 else 'each'}:",
            ">",
            *items(kept_rows),
            "",
        ]
    if near:
        count = len(near)
        noun = "comment" if count == 1 else "comments"
        verb = "describes" if count == 1 else "describe"
        lines += [
            f"> **ℹ️ {count} {noun} next to code this pull request changed "
            f"{verb} a flag's state without naming this flag** (\"while the "
            "flag is on\"). That it is about this flag is a guess from the "
            "wording, so nothing was changed; check that "
            f"{'it still reads' if count == 1 else 'each still reads'} true:",
            ">",
            *items(near),
            "",
        ]
    return lines


def _renamed_tests(bindings: tuple[tuple[str, str, str], ...]) -> list[tuple[str, str, str]]:
    """``(path, old title, new title)`` for each test title the run rewrote."""
    return [
        (path, *text.split("\n", 1))
        for path, kind, text in bindings
        if kind == RENAMED_TEST and "\n" in text
    ]


def _removed_defaults(bindings: tuple[tuple[str, str, str], ...]) -> list[tuple[str, str]]:
    """``(path, entry)`` for each registry entry whose default was the removed
    branch; see :data:`~flag_cleanup.ts_tests.REMOVED_DEFAULT`."""
    return [(path, text) for path, kind, text in bindings if kind == REMOVED_DEFAULT]


def _inert_override_lines(
    bindings: tuple[tuple[str, str, str], ...], kept: str, deleted: str
) -> list[str]:
    """The callout for setters of the removed value that stay: the read each
    steered is folded to the kept branch, so they no longer have an effect."""
    rows = [(path, text) for path, kind, text in bindings if kind == INERT_OVERRIDE]
    if not rows:
        return []
    count = len(rows)
    return [
        f"> **⚠️ {count} {'override' if count == 1 else 'overrides'} no longer "
        f"{'has' if count == 1 else 'have'} an effect.** Each sets the flag to "
        f"the **{deleted}** value, but every read of the flag now returns the "
        f"**{kept}** one, so whatever switches it on (a command-line option, a "
        "test helper) silently does nothing. The lines were left in place:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in rows[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


#: The rows of a test that replaces a module the flag's key or read goes through.
_MODULE_MOCK_KINDS = frozenset({KEY_MODULE_MOCK, ACCESSOR_MODULE_MOCK})


def _key_module_mocks(bindings: tuple[tuple[str, str, str], ...]) -> list[tuple[str, str, str, str]]:
    """``(test file, mocked module, line, kind)`` for each
    :data:`KEY_MODULE_MOCK` and :data:`ACCESSOR_MODULE_MOCK` row, every field
    one line (:func:`mock_stubs.one_line`). A row that does not carry a
    :class:`MockedModule` whose line is all digits is dropped: its text is the
    customer's, and nothing else of it is shown."""
    rows = []
    for path, kind, text in bindings:
        if kind not in _MODULE_MOCK_KINDS or not isinstance(text, MockedModule):
            continue
        line = str(text.line)
        if not re.fullmatch(r"\d+", line):
            continue
        rows.append((one_line(path), one_line(text.module), line, kind))
    return rows


def _key_module_mock_lines(bindings: tuple[tuple[str, str, str], ...]) -> list[str]:
    """The warning naming each test that replaces a module the flag's key is
    declared in, left as it is, or nothing."""
    rows = _key_module_mocks(bindings)
    if not rows:
        return []
    count = len(rows)
    if all(kind == KEY_MODULE_MOCK for *_, kind in rows):
        what = "the module this flag's key is declared in"
        taken = "the key a read takes under that test may not be the one the code declares"
    else:
        what = "a module this flag's key is declared in or its read goes through"
        taken = (
            "the key a read takes, or what it answers, under that test may not be what the code "
            "gives it"
        )
    return [
        f"> **⚠️ {count} test{'' if count == 1 else 's'} replace{'s' if count == 1 else ''} "
        f"{what}; check "
        f"{'it' if count == 1 else 'each one'}.** "
        f"{'It mocks' if count == 1 else 'Each mocks'} that module (a factory, an object or a "
        f"manual mock), so {taken}, and the test may behave differently after the removal. The "
        "mocks were left as they are, even where a factory names the removed key:",
        ">",
        *[
            f"> - {_md_code(path)} (line {line}) replaces {_md_code(module)}"
            for path, module, line, _kind in rows[:20]
        ],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _other_flags_tests(bindings: tuple[tuple[str, str, str], ...]) -> list[tuple[str, str, bool]]:
    """``(file, line, whether it runs before every test)`` for each
    :data:`OTHER_FLAGS_TEST` row, one line each."""
    return [
        (one_line(path), str(text.line), text.module == BEFORE_EVERY_TEST)
        for path, kind, text in bindings
        if kind == OTHER_FLAGS_TEST and isinstance(text, MockedModule) and re.fullmatch(r"\d+", str(text.line))
    ]


_OTHER_FLAGS = (
    "as far as the code shows, sets only other flags; if it renders code that read this one, it may now fail"
)
_OTHER_FLAGS_SETUP = (
    "runs before every test and, as far as the code shows, sets only other flags; a test that renders code that "
    "read this one may now fail"
)


def _other_flags_test_lines(bindings: tuple[tuple[str, str, str], ...]) -> list[str]:
    """The warning naming each test that sets other flags on the client this
    flag was read from, or nothing."""
    rows = _other_flags_tests(bindings)
    if not rows:
        return []
    count = sum(not everywhere for _path, _line, everywhere in rows)
    one = len(rows) == 1
    what = [f"{count} test{'' if count == 1 else 's'}"] if count else []
    if count < len(rows):
        what.append("code that runs before every test")
    said = " and ".join(what)
    run = "all tests" if count < len(rows) else "it" if one else "them"
    return [
        f"> **⚠️ {said[0].upper()}{said[1:]} set{'s' if one else ''} other flags on the client "
        f"this one was read from; run {run} before merging.** "
        f"{'It was' if one else 'They were'} left as {'it is' if one else 'they are'}:",
        ">",
        *[
            f"> - {_md_code(path)} (line {line}): {_OTHER_FLAGS_SETUP if everywhere else _OTHER_FLAGS}"
            for path, line, everywhere in rows
        ],
        "",
    ]


def _removed_default_lines(
    defaults: list[tuple[str, str]], kept: str, deleted: str, any_deleted: bool
) -> list[str]:
    """The warning that the flag's default was the branch this pull request
    deleted, or nothing.

    Every test that leaves the flag unset ran that branch and now runs the
    kept one. Nothing names the flag in such a test, so no rewrite can find
    it unless its title says what it tests; any other one that asserted the
    removed behaviour fails, and only running the suite shows which.
    """
    if not defaults:
        return []
    taken = (
        "The deleted tests above whose titles said so are gone; any other "
        if any_deleted
        else "Any "
    )
    return [
        f"> **⚠️ The flag's default was its {deleted} branch, the one this pull "
        f"request deleted.** A test that never set the flag ran that branch, and "
        f"now runs the **{kept}** branch instead. {taken}test that asserted the "
        f"{deleted} behaviour without saying so in its title will fail. Run the "
        "test suite before merging:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(entry)}" for path, entry in defaults[:20]],
        *([f"> - ...and {len(defaults) - 20} more"] if len(defaults) > 20 else []),
        "",
    ]


#: How many kept tests to check the pull request names: fewer than deleted ones,
#: which matter more to its reader. The log names them all.
_OFF_BRANCH_SHOWN = 10

#: How many deleted groups and tests it names, and how many tests of one group.
_DELETED_SHOWN = 20
_DELETED_SHOWN_PER_GROUP = 5


def _off_branch_test_lines(rows: list[tuple[str, str]], deleted: str) -> list[str]:
    """The warning naming each kept test whose title says it tests the
    deleted branch, which runs that branch, but which nothing proves fails
    once it is gone, or nothing."""
    if not rows:
        return []
    count = len(rows)
    return [
        f"> **⚠️ {count} kept test{'' if count == 1 else 's'} may describe the {deleted} "
        "branch this pull request deleted; delete by hand if so.** "
        f"{'Its' if count == 1 else 'Each'} title may describe that branch; check whether it still "
        "passes. It was left as it is for one of these reasons: nothing beside it proves it fails "
        "(no test of the kept branch does the same thing up to an opposite assertion) and its title "
        "does not name this flag in words only its key has (\"when the flag is off\" may mean another "
        "flag, or none); its title names this flag beside a word for that state but can be read another "
        "way (\"the `my-flag` button disabled\", \"unless `my-flag` is on\"), or a test inside its group "
        "says otherwise; its title is one identifier with no spaces, whose words can as well "
        "be a component's or a handler's name; or its file was not edited because a comment "
        "elsewhere still names this flag. Delete or "
        f"rewrite {'it' if count == 1 else 'each one'} "
        "that fails:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(title)}" for path, title in rows[:_OFF_BRANCH_SHOWN]],
        *(
            [f"> - ...and {count - _OFF_BRANCH_SHOWN} more, all named in the run's log"]
            if count > _OFF_BRANCH_SHOWN
            else []
        ),
        "",
    ]


def _deleted_test_rows(deleted_tests: tuple[tuple[str, str], ...]) -> list[str]:
    """The list of deleted tests: groups first, each with its first few tests."""
    lines, entries = [], ts_title_state.grouped(deleted_tests)
    for path, title, inside in entries[:_DELETED_SHOWN]:
        lines.append(f"> - {_md_code(path)} — {_md_code(title)}")
        lines += [f">   - {_md_code(test)}" for test in inside[:_DELETED_SHOWN_PER_GROUP]]
        if len(inside) > _DELETED_SHOWN_PER_GROUP:
            left = len(inside) - _DELETED_SHOWN_PER_GROUP
            lines.append(f">   - ...and {left} more in this group, all named in the run's log")
    left = sum(max(1, len(inside)) for _path, _title, inside in entries[_DELETED_SHOWN:])
    return lines + ([f"> - ...and {left} more, all named in the run's log"] if left else [])


def _renamed_test_lines(renamed: list[tuple[str, str, str]], kept: str) -> list[str]:
    """The callout naming each test title rewritten because it named the
    flag's kept state, or the removed one the kept test no longer runs, old
    and new, or nothing."""
    if not renamed:
        return []
    count = len(renamed)
    noun = "test was" if count == 1 else "tests were"
    return [
        f"> **{count} {noun} renamed.** {'Its' if count == 1 else 'Each'} title "
        "named a condition on this flag that no longer exists once the flag is "
        f"gone: its **{kept}** branch, the one this pull request keeps, or the "
        "branch it removes, which the test no longer runs. The condition was "
        "dropped from the title and the rest was kept. The edit was made from "
        "the title alone, so check each one:",
        ">",
        *[
            f"> - {_md_code(path)}: {_md_code(old)} → {_md_code(new)}"
            for path, old, new in renamed[:20]
        ],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _marked_import_lines(marked: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Python import kept whole and marked, or nothing.

    The Python counterpart of :func:`_bare_import_lines`, and a note of its
    own because the line is a different one: Python has no import that loads
    a module without binding a name, so the statement keeps every byte and
    gains ``# noqa: F401``. Even the name is not safe to drop, because the
    name imported from a package can be a submodule only this line loads.
    """
    if not marked:
        return []
    count = len(marked)
    noun = "import was" if count == 1 else "imports were"
    return [
        f"> **{count} {noun} kept and marked `# noqa: F401` so the module "
        "still loads.** Nothing in the file uses what it imported any more, "
        "but loading a Python module runs it, which may do work such as "
        "creating a client or registering a handler, and a name imported "
        "from a package may be a submodule that only this line loads. This "
        "tool cannot tell whether either is true. If neither is, delete the "
        "line:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in marked[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _marked_local_lines(marked: list[tuple[str, str]]) -> list[str]:
    """The callout naming each Python local kept and marked ``# noqa: F841``,
    or nothing.

    The removal left the local unread, but its value reads a name or an
    attribute, and reading an attribute can run code (a property, a lazy
    settings object), so the assignment is not deleted.
    """
    if not marked:
        return []
    count = len(marked)
    noun = "local variable was" if count == 1 else "local variables were"
    return [
        f"> **{count} {noun} kept and marked `# noqa: F841`.** Nothing reads "
        "it any more, but its value reads an attribute or a name, and reading "
        "an attribute can run code (a property, or a settings object that "
        "configures itself on first use). This tool cannot tell whether it "
        "does. If it does not, delete the line:",
        ">",
        *[f"> - {_md_code(path)}: {_md_code(text)}" for path, text in marked[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
    ]


def _folded_detail(moved: int, new: int, repeated: int) -> str:
    """What a fold moved into the sibling, counted in ``Assert`` calls."""
    if not moved:
        return "the sibling already made each of its assertions"
    text = f"{new} assertion(s) the sibling did not make, moved in {moved} statement(s)"
    if repeated:
        text += f", which also repeat {repeated} the sibling already makes"
    return text


def _under(path: str, directories: tuple[str, ...]) -> bool:
    """Whether the root-relative ``path`` is one of ``directories`` or inside one."""
    return any(d in ("", ".") or path == d or path.startswith(d.rstrip("/") + "/") for d in directories)


def _refusal_block(rows: tuple[tuple[str, int, str], ...], text: str) -> list[str]:
    files = list(dict.fromkeys(path for path, _, _ in rows))
    return [
        f"> **ℹ️ {len(files)} {text}",
        ">",
        *[f"> - {_md_code(f'{path}:{line}')} — {_md_code(code)}" for path, line, code in rows[:20]],
        *([f"> - ...and {len(rows) - 20}{'+' if len(rows) >= 500 else ''} more line(s)"] if len(rows) > 20 else []),
        "",
    ]


def without_pinned(residue: Residue, test_doubles: tuple[tuple[str, str, str], ...]) -> Residue:
    """``residue`` without the stubs this run kept answering the kept value
    (``stub pinned to the kept value``): a read of the flag survives them, so
    they are no dead setup, and the body lists them on their own."""
    pinned = {text for _, kind, text in test_doubles if kind == PINNED_STUB}
    if not pinned:
        return residue
    return replace(residue, stubbed=tuple(row for row in residue.stubbed if row[1] not in pinned))


def _shown_rows(rows: tuple[tuple, ...], show) -> tuple[tuple, ...]:
    """``rows`` with each row's leading path spelled by ``show``."""
    return tuple((show(row[0]), *row[1:]) for row in rows)


def _shown_residue(residue: Residue, show) -> Residue:
    """``residue`` with every path spelled by ``show``. ``outside`` is left
    alone: it is already relative to the checkout root, and read against the
    working directory it could name a different file. ``generated_spelled`` is
    relative to the checkout root too."""
    return replace(
        residue,
        stubbed=_shown_rows(residue.stubbed, show),
        comment_only=tuple(show(path) for path in residue.comment_only),
        generated_comment_only=tuple(show(path) for path in residue.generated_comment_only),
        enum_held=_shown_rows(residue.enum_held, show),
        title_only=tuple(show(path) for path in residue.title_only),
        comment_lines=_shown_rows(residue.comment_lines, show),
        path_only=tuple(show(path) for path in residue.path_only),
        literal_only=tuple(show(path) for path in residue.literal_only),
        namespace_only=tuple(show(path) for path in residue.namespace_only),
        plain_strings=tuple(show(path) for path in residue.plain_strings),
        plain_string_lines=_shown_rows(residue.plain_string_lines, show),
        wildcard_stubbed=_shown_rows(residue.wildcard_stubbed, show),
        kept_assertions=_shown_rows(residue.kept_assertions, show),
    )


def _shown_wrapper(wrapper: ConstantWrapper, show) -> ConstantWrapper:
    """``wrapper`` with its own path, its siblings' and its callers' spelled by ``show``."""
    return replace(
        wrapper,
        path=show(wrapper.path),
        siblings=tuple((name, show(path)) for name, path in wrapper.siblings),
        callers=tuple(show(path) for path in wrapper.callers),
    )


#: ``bindings`` kinds that announce a file's deletion: kept for a file the
#: pull request deletes, which :func:`pr_body` otherwise names no more.
ANNOUNCES_DELETION = frozenset({REMOVED_GATE, REMOVED_FEATURE_CLASS, DELETED_PASSTHROUGH})


def deleted_files(diff: str) -> frozenset[str]:
    """The paths ``diff`` deletes outright: a ``--- a/<path>`` header whose
    ``+++`` side is ``/dev/null``."""
    found: set[str] = set()
    previous = ""
    for line in diff.splitlines():
        if line == "+++ /dev/null" and previous.startswith("--- a/"):
            found.add(previous[len("--- a/") :])
        previous = line
    return frozenset(found)


def _outside(rows, gone: frozenset[str]):
    return tuple(row for row in rows if row[0] not in gone)


def pr_body(
    candidate: Candidate,
    config: Config,
    unprocessed: tuple[str, ...] = (),
    stranded: tuple[tuple[str, str], ...] = (),
    bindings: tuple[tuple[str, str, str], ...] = (),
    generated: tuple[str, ...] = (),
    entries: tuple[tuple[str, str], ...] = (),
    declined: tuple[tuple[str, str], ...] = (),
    test_doubles: tuple[tuple[str, str, str], ...] = (),
    residue: Residue = Residue(),
    deleted_tests: tuple[tuple[str, str], ...] = (),
    wrappers: tuple[ConstantWrapper, ...] = (),
    left_in_place: tuple[tuple[str, str], ...] = (),
    unresolved: tuple[tuple[str, int, str, str], ...] = (),
    enum_findings: tuple[tuple[str, int, str, str], ...] = (),
    wrapper_findings: tuple[tuple[str, int, str, str, str], ...] = (),
    deleted_files: frozenset[str] = frozenset(),
) -> str:
    """The PR description: what was removed, why, and which branch survived.

    States ``treatment`` in plain English so a reviewer can sanity-check the
    deletion without reading the Piranha rules — the single most likely way
    for this tool to be wrong is keeping the branch the flag was NOT serving.

    ``unprocessed`` (files that still mention the key after the rewrite) is
    called out prominently when non-empty: merging a PR titled "remove flag X"
    while the repo still declares or reads X is the failure mode this tool most
    needs to avoid causing silently.

    ``generated`` is the opposite case and must not be confused with it: those
    files WERE rewritten and the removal really is complete. They are named
    only because a reviewer cannot be expected to make sense of a minified
    hunk. See :func:`_rewritten_build_output`.

    ``bindings`` is a THIRD case, distinct from both: an import or local
    variable the fold left with no remaining use, named for the same reason
    ``stranded`` is — sound by construction, but the code was the customer's.
    It is a separate field, and gets a separate sentence, because
    ``stranded``'s sentence is specifically about statements the language's own
    toolchain proves unreachable, and printing that for an import would be
    false. See :func:`~flag_cleanup.unused.remove_stranded_bindings`. Its
    ``"bare import"`` entries are pulled out into a callout of their own:
    those statements were kept, not removed, and each is a line the reviewer
    is asked to judge (see :func:`_bare_import_lines`). So are its
    ``"unread parameter"`` entries, which name a C# parameter left in place
    that the build may now reject (see :func:`_unread_parameter_lines`), its
    ``"unread member"`` entries, the TypeScript family's counterpart (see
    :func:`_unread_member_lines`), its ``"unread constructor parameter"``
    entries, a plain parameter the family's run left unused (see
    :func:`_unread_constructor_parameter_lines`), and the family's ``"unread binding"``,
    ``"emptied override"`` and ``"dropped default argument"`` entries (see
    :func:`_unread_binding_lines`, :func:`_emptied_override_lines` and
    :func:`_dropped_argument_lines`). Its ``"removed default"`` entries are
    not bindings at all: each names a registry entry whose default was the
    removed branch, which gets a warning of its own (see
    :func:`_removed_default_lines`). :data:`REPORTED_BINDING_KINDS` is the set.

    ``entries`` is a FOURTH case: a flag-keyed entry — a registry line, an
    override property, an object-type member — deleted under one of the two
    evidence prongs the `*_entries.toml` rules carry (a sibling key that is
    another flag of this project, or a boolean value). Not a read, and named
    for the same reason
    ``bindings`` is: the code was the customer's, and the evidence rule that
    justified deleting it is the thing a reviewer needs to see.

    ``declined`` is the FIFTH, and the only one that is about something this
    tool did NOT do. Those entries set the flag to the branch this removal
    deletes, so both entry prongs left them alone (#3050) and they surface in
    ``unprocessed`` as residual references — where the generic caveat can only
    guess at what they are. This field is what lets the body say which of those
    files the tool understood and why it stopped, so a reviewer reads one
    paragraph instead of bisecting a red build.

    ``test_doubles`` is a SIXTH: what the test-double pre-pass deleted (see
    :mod:`~flag_cleanup.mock_stubs`). Tests whose mock returned the removed
    value get their own warning, because a whole test went; the stub and
    verification lines that went from tests which stayed are listed beneath
    it. Named because each was the customer's test code. A C# test that read
    a keyless wrapper's member through a sibling implementation this run
    deleted (``sibling test``), and a test helper parameter a pin removed
    (``pinned parameter``, one row per helper), and an assertion whose whole
    subject was the flag read (``flag value assertion``), each get a list of
    their own: none is a mock line.

    ``residue`` sorts ``unprocessed`` rather than adding to it. A test that
    still stubs the removed read, a file naming the flag only in comments and
    one naming it only in test titles each get their own paragraph, and only what is left keeps the generic
    caveat — one undifferentiated list used to put a test about to fail beside
    a doc comment, with nothing to say which mattered.

    ``deleted_tests`` is the SEVENTH, and the TypeScript family's answer to the
    same shape: there the entry rules strip every pin, and a test whose title
    says it exercises the removed branch is deleted whole (see
    :mod:`~flag_cleanup.ts_tests`). That choice reads a title, which makes it a
    heuristic, so each one is named with the title it was chosen by.

    ``wrappers`` is the EIGHTH, and like ``declined`` it is about work left
    undone: members the fold reduced to a constant whose callers still branch
    on them. The callers name no flag key, so nothing above catches them —
    not even ``unprocessed``. See :mod:`flag_cleanup.constant_wrappers`.

    ``left_in_place`` is the NINTH: things a rule would have removed and the transform
    deliberately put back, each with its reason — a test still handing the key
    to the code under test, and a registry entry kept because something still
    names the key. Those files also appear in ``unprocessed``; this says why.
    """
    # Every path below is spelled from the repository root, whichever pass
    # produced it and however the directories were configured.
    show = report_paths.displayer(config.directories)
    unprocessed = tuple(show(path) for path in unprocessed)
    generated = tuple(show(path) for path in generated)
    stranded = _shown_rows(stranded, show)
    bindings = _shown_rows(bindings, show)
    entries = _shown_rows(entries, show)
    declined = _shown_rows(declined, show)
    test_doubles = _shown_rows(test_doubles, show)
    residue = without_pinned(_shown_residue(residue, show), test_doubles)
    deleted_tests = _shown_rows(deleted_tests, show)
    wrappers = tuple(_shown_wrapper(wrapper, show) for wrapper in wrappers)
    left_in_place = _shown_rows(left_in_place, show)
    unresolved = _shown_rows(unresolved, show)
    enum_findings = _shown_rows(enum_findings, show)
    wrapper_findings = _shown_rows(wrapper_findings, show)
    # A file the pull request deletes outright is named once, by the callout
    # that says why it went; what other passes said about its lines (an entry
    # removed, a test deleted or renamed) describes a file no longer there.
    if deleted_files:
        gone = frozenset(deleted_files) | {show(path) for path in deleted_files}
        stranded = _outside(stranded, gone)
        bindings = tuple(b for b in bindings if b[0] not in gone or b[1] in ANNOUNCES_DELETION)
        entries = _outside(entries, gone)
        declined = _outside(declined, gone)
        deleted_tests = _outside(deleted_tests, gone)
        left_in_place = _outside(left_in_place, gone)
    served = "true" if candidate.treatment else "false"
    kept, deleted = ("on", "off") if candidate.treatment else ("off", "on")
    renamed_tests = _renamed_tests(bindings)
    removed_defaults = _removed_defaults(bindings)
    off_branch_tests = [(path, text) for path, kind, text in bindings if kind == OFF_BRANCH_TEST]
    key_module_mocks = tuple(b for b in bindings if b[1] in _MODULE_MOCK_KINDS)
    other_flags_tests = tuple(b for b in bindings if b[1] == OTHER_FLAGS_TEST)
    inert_overrides = tuple(b for b in bindings if b[1] == INERT_OVERRIDE)
    code_key = config.code_key(candidate.key)
    flag_url = (
        f"{_without_userinfo(config.api_url)}/api/v1/orgs/{quote(config.org, safe='')}"
        f"/projects/{quote(config.project, safe='')}"
        f"/flags/{quote(candidate.key, safe='')}"
    )
    lines = [
        f"Removes the {_md_code(candidate.key)} feature flag from this repository.",
        "",
        "| | |",
        "| --- | --- |",
        f"| **Flag** | {_md_cell(_md_code(candidate.key))} |",
        *(
            # Only for a key `key-aliases` maps to another spelling: the one
            # this run searched the code for, so a reviewer can match the diff
            # to the flag.
            [f"| **Code key** | {_md_cell(_md_code(code_key))} — the flag's spelling in this "
             "repository, set by `key-aliases` |"]
            if code_key != candidate.key
            else []
        ),
        f"| **Status** | {_md_cell(_md_code(candidate.status))} |",
        # Code-spanned like every other server-supplied value: `reason` is API
        # text, and left bare it renders as live markdown in the customer's PR.
        f"| **Reason** | {_md_cell(_md_code(candidate.reason))} |",
        f"| **Treatment** | `{served}` — the flag serves `{served}`, so the "
        f"**{kept}** branch of each check was kept and the **{deleted}** branch "
        "deleted. |",
        # Deliberately NOT a link: this is the API resource (a dashboard deep
        # link cannot be built — that route is keyed by internal ids, and a
        # removal candidate carries only the key), and it needs a bearer token,
        # so auto-linking it would send a reviewer to a 401. In a code span it
        # reads as what it is: the identity of the flag this PR came from.
        f"| **Flag (API resource)** | {_md_cell(_md_code(flag_url))} |",
        "",
    ]
    if not is_dead(candidate.status):
        lines += [
            f"Opened as a **draft** because this flag is {_md_code(candidate.status)}, "
            "not `Dead` — confirm it really is settled, then mark the PR ready.",
            "",
        ]
    stubbed_paths = list(dict.fromkeys(path for path, _ in residue.stubbed))
    held_paths = [path for path, _ in residue.enum_held]
    sorted_out = (
        set(stubbed_paths)
        | set(residue.comment_only)
        | set(residue.generated_comment_only)
        | set(residue.title_only)
        | set(residue.path_only)
        | set(residue.literal_only)
        | set(residue.namespace_only)
        | set(residue.plain_strings)
        | set(held_paths)
    )
    generic = tuple(path for path in unprocessed if path not in sorted_out)
    if residue.stubbed:
        lines += [
            f"> **⚠️ {len(stubbed_paths)} test file(s) still stub the read this "
            "pull request removed.** Each line below describes the flag read to "
            "a mock, and nothing performs that read any more: the setup is dead, "
            "and an assertion beside it about what the flag returned may now "
            "fail. Whether the test should now expect the kept branch or go "
            "entirely is your call, so they were left for you:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in residue.stubbed[:20]
            ],
            *(
                [f"> - ...and {len(residue.stubbed) - 20} more"]
                if len(residue.stubbed) > 20
                else []
            ),
            "",
        ]
    if residue.refusals:
        swept = tuple(show(directory) for directory in config.directories)
        within = tuple(row for row in residue.refusals if _under(row[0], swept))
        apart = tuple(row for row in residue.refusals if not _under(row[0], swept))
        if within:
            lines += _refusal_block(
                within,
                "file(s) still handle a refusal this pull request removed.** The run deleted "
                "code that refused with a message, so the server may no longer send it, but "
                "these lines still spell it: a mapping from the response, a test that feeds "
                "it in, a description or comment that promises it. Nothing here names the "
                "flag, so no scan above could find them, and nothing was changed; check "
                "whether each may now be dead:",
            )
        if apart:
            lines += _refusal_block(
                apart,
                "file(s) outside the swept directories still handle a refusal this pull "
                "request removed; not examined.** The run deleted code that refused with a "
                "message, and these lines, in a part of the repository this run does not "
                "read, still spell it, as a client of that response might. They were left "
                "exactly as they are; check whether each may now be dead:",
            )
    if residue.wildcard_stubbed:
        lines += [
            f"> **⚠️ {len(residue.wildcard_stubbed)} test line(s) stub a read this "
            "pull request removed with a wildcard key**, so no key says which flag "
            "each one is for. A wildcard stub answers for every flag read through "
            "that call, the removed one among them, and a test that relied on it "
            "to reach the deleted branch may now fail. Check them by hand:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in residue.wildcard_stubbed[:20]
            ],
            *(
                [f"> - ...and {len(residue.wildcard_stubbed) - 20} more"]
                if len(residue.wildcard_stubbed) > 20
                else []
            ),
            "",
        ]
    if residue.kept_assertions:
        lines += [
            f"> **⚠️ {len(residue.kept_assertions)} test assertion(s) still expect a call with this flag's key**, "
            "and were kept: each matches a call another function makes with the same text, not a read of the "
            "flag. Whether that call still runs was not checked, so run these tests:",
            ">",
            *[f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}" for path, line, text in residue.kept_assertions[:20]],
            *([f"> - ...and {len(residue.kept_assertions) - 20} more"] if len(residue.kept_assertions) > 20 else []),
            "",
        ]
    if residue.unused_trust:
        lines += [
            f"> **ℹ️ {len(residue.unused_trust)} `trusted-accessors` entry(ies) trusted nothing here:**",
            ">",
            *[f"> - {_md_code(entry)}: {_md_code(why)}" for entry, why in residue.unused_trust[:20]],
            "",
        ]
    unprocessed = generic
    if unprocessed:
        shown = unprocessed[:20]
        lines += [
            f"> **⚠️ {len(unprocessed)} file(s) still reference this flag**, so "
            "this PR does **not** remove every mention of it. The reference may "
            "not be a flag read the transform can rewrite (a registry entry, a "
            "key constant a log line still uses, a test stub, a comment), its extension may be outside the configured "
            f"languages ({_md_cell(', '.join(config.languages))}), or the "
            "engine may not have been able to parse the file — check them by "
            "hand:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(unprocessed) - len(shown)} more"]
                if len(unprocessed) > len(shown)
                else []
            ),
            "",
        ]
    # Comments describing the flag's state, those describing the deleted
    # branch first: a kept comment naming the flag moves up here when it
    # does, and is not listed again below.
    #
    # Only while nothing still READS the flag. A kept comment sits in a file
    # this run did not change, so what it describes is whatever reads the
    # flag elsewhere, and "now false" / "now unconditional" is a claim about
    # every one of those reads. With one still standing (a file in the generic
    # caveat above, or an enum entry still holding the key) the claim may be
    # untrue, so the comment stays in the plain comments-only list below.
    still_read = bool(unprocessed or held_paths)
    removed_branch = [
        row
        for row in residue.comment_lines
        if not still_read
        and stale_comments.describes_removed(row[2], code_key, candidate.treatment)
    ]
    kept_branch = [
        row
        for row in residue.comment_lines
        if not still_read
        and row not in removed_branch
        and stale_comments.describes_kept(row[2], code_key, candidate.treatment)
    ]
    lines += _type_checker_directive_lines(
        _state_rows(bindings, stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_KIND),
        _state_rows(bindings, stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_EMPTY_BLOCK_KIND),
        _state_rows(bindings, stale_comments.REMOVED_TYPE_CHECKER_DIRECTIVE_KIND),
        _state_rows(bindings, stale_comments.DELETED_TYPE_CHECKER_DIRECTIVE_KIND),
    )
    lines += _flag_state_comment_lines(
        removed_branch + _state_rows(bindings, stale_comments.REMOVED_BRANCH_KIND),
        kept_branch + _state_rows(bindings, stale_comments.KEPT_BRANCH_KIND),
        _state_rows(bindings, stale_comments.FLAG_STATE_KIND),
        deleted,
        kept,
    )
    lines += _kept_directive_lines(
        _state_rows(bindings, stale_comments.KEPT_DIRECTIVE_KIND),
        _state_rows(bindings, stale_comments.KEPT_DIRECTIVE_EMPTY_BLOCK_KIND),
    )
    # Each comment-only file with the lines naming the flag, so the reviewer
    # reads the sentence to fix here rather than searching for it. A file
    # whose every such line was listed above, under what it describes, is not
    # listed again: it would show as a path with nothing under it.
    named: dict[str, list[tuple[int, str]]] = {}
    listed_above: set[str] = set()
    for path, line, text in residue.comment_lines:
        if (path, line, text) in removed_branch or (path, line, text) in kept_branch:
            listed_above.add(path)
            continue
        named.setdefault(path, []).append((line, text))
    comment_only = tuple(
        path for path in residue.comment_only if path in named or path not in listed_above
    )
    if comment_only:
        shown = comment_only[:20]
        lines += [
            f"> **ℹ️ {len(comment_only)} file(s) mention this flag only "
            "in comments.** Nothing there can break, but prose describing the "
            "flag may now describe behaviour that is gone. Each of these "
            "comments also says something else, so it was kept for you to "
            "reword:",
            ">",
            *[
                item
                for path in shown
                for item in (
                    f"> - {_md_code(path)}",
                    *[f">   - line {line}: {_md_code(text)}" for line, text in named.get(path, [])[:5]],
                )
            ],
            *(
                [f"> - ...and {len(comment_only) - len(shown)} more"]
                if len(comment_only) > len(shown)
                else []
            ),
            "",
        ]
    if residue.generated_spelled:
        shown = residue.generated_spelled[:20]
        lines += [
            f"> **ℹ️ {len(residue.generated_spelled)} generated file(s) still spell this "
            "flag.** The run does not edit generated files: a hand edit is overwritten by "
            "the next regeneration, and a repository's drift check fails on one. Remove "
            "the flag from the source they are generated from, then regenerate them:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.generated_spelled) - len(shown)} more"]
                if len(residue.generated_spelled) > len(shown)
                else []
            ),
            "",
        ]
    if residue.generated_comment_only:
        shown = residue.generated_comment_only[:20]
        lines += [
            f"> **ℹ️ {len(residue.generated_comment_only)} "
            "generated file(s) mention this flag only in comments.** Their text was not "
            "listed above for rewording: a hand edit is overwritten by the next "
            "regeneration, and a repository's drift check fails on one. The text comes "
            "from the source the file is generated from: reword the matching text "
            "there (among the comments listed above, if that source is in this "
            "repository), then regenerate:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.generated_comment_only) - len(shown)} more"]
                if len(residue.generated_comment_only) > len(shown)
                else []
            ),
            "",
        ]
    # A file with a kept test that may fail is named with that test below.
    may_fail = {path for path, _title in off_branch_tests}
    title_only = [path for path in residue.title_only if path not in may_fail]
    if title_only:
        shown = title_only[:20]
        lines += [
            f"> **ℹ️ {len(title_only)} test file(s) name this flag only "
            "in test titles** (and perhaps comments). A title is never read as "
            "a key. One describing the flag's state now describes a condition that "
            "no longer exists:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(title_only) - len(shown)} more"]
                if len(title_only) > len(shown)
                else []
            ),
            "",
        ]
    if residue.path_only:
        shown = residue.path_only[:20]
        lines += [
            f"> **ℹ️ {len(residue.path_only)} file(s) name this flag's key only "
            "as a URL path segment** (`/…/key`), and perhaps in comments. That "
            "is usually an endpoint named after the feature rather than a flag "
            "read, so they were left alone; look again only if your code "
            "fetches flags by URL:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.path_only) - len(shown)} more"]
                if len(residue.path_only) > len(shown)
                else []
            ),
            "",
        ]
    if residue.literal_only:
        shown = residue.literal_only[:20]
        lines += [
            f"> **ℹ️ {len(residue.literal_only)} file(s) name this flag's key only "
            "as a string value in a literal** (an element of an array that also "
            "holds a computed value, such as a query cache key "
            "`['key', id]`), and perhaps in comments. That is usually a value "
            "named after the feature rather than a flag read, so they were left "
            "alone; look again only if your code reads flags by keys held in a "
            "list:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.literal_only) - len(shown)} more"]
                if len(residue.literal_only) > len(shown)
                else []
            ),
            "",
        ]
    if residue.namespace_only:
        shown = residue.namespace_only[:20]
        lines += [
            f"> **ℹ️ {len(residue.namespace_only)} file(s) name this flag's key only "
            "as a segment of a package, namespace or import path** "
            "(`package com.example.key`, `import com.example.key.Type`), and "
            "perhaps in comments. That is code organised under a package named "
            "after the feature, not a flag read, so they were left alone:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.namespace_only) - len(shown)} more"]
                if len(residue.namespace_only) > len(shown)
                else []
            ),
            "",
        ]
    if residue.plain_strings:
        count = len(residue.plain_strings)
        plain_lines = residue.plain_string_lines[:30]
        lines += [
            f"> **ℹ️ {count} file(s) still name this flag's key, but only as a plain string in "
            "no flag read** (and perhaps in comments). Each string below is an argument of a "
            "call that is not a flag read: no SDK call, accessor or wrapper this run knows, "
            "and no stub of one. That is usually a job, scope or log name spelled like the "
            "flag, so they were left alone; look again only if one of these calls reads flags "
            "by key:",
            ">",
            *[f"> - {_md_code(f'{path}:{line}')}: {_md_code(text)}" for path, line, text in plain_lines],
            *(
                [f"> - ...and {len(residue.plain_string_lines) - len(plain_lines)} more"]
                if len(residue.plain_string_lines) > len(plain_lines)
                else []
            ),
            "",
        ]
    if residue.outside:
        shown = residue.outside[:20]
        lines += [
            f"> **ℹ️ {len(residue.outside)} file(s) outside the swept directories "
            "also name this flag; not examined.** This run reads and rewrites only "
            f"{_md_cell(', '.join(_md_code(d) for d in config.directories))}, so "
            "these were left exactly as they are:",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(residue.outside) - len(shown)} more"]
                if len(residue.outside) > len(shown)
                else []
            ),
            "",
        ]
    if generated:
        shown = generated[:20]
        # Only the directories actually present — naming all nine reads as
        # boilerplate and tells the reviewer nothing about THIS diff.
        roots = sorted(
            {
                part
                for path in generated
                for part in PurePosixPath(path).parts[:-1]
                if part in _GENERATED_DIRS
            }
        )
        # No `_md_cell`: these are our own literals from `_GENERATED_DIRS`,
        # not API-supplied values, so there is no `|` to escape and escaping
        # would imply otherwise.
        named = _and_list([f"`{root}/`" for root in roots])
        noun = "a directory" if len(roots) == 1 else "directories"
        lines += [
            f"> **ℹ️ This diff includes {len(generated)} build-output file(s).** "
            f"They sit under {named} — {noun} a build normally writes — so if "
            "that is what they are, your next build regenerates them from the "
            "sources this PR just cleaned, and their hunks need no review. "
            "They were rewritten rather than skipped so no read of the flag "
            "survives anywhere in the tree: a minified bundle still reads the "
            "flag, and leaving one alone would make this PR claim more than "
            "it did.",
            ">",
            *[f"> - {_md_code(path)}" for path in shown],
            *(
                [f"> - ...and {len(generated) - len(shown)} more"]
                if len(generated) > len(shown)
                else []
            ),
            "",
        ]
    if stranded:
        # Named rather than left to the diff. The deletion is behaviour-neutral
        # by construction — the language's own toolchain proves these can never
        # run, and the alternative was a branch that cannot go green — but it
        # removes code the customer wrote, and that is not something a reviewer
        # should have to discover.
        #
        # The sentence names every language this can fire for rather than one,
        # because `stranded` is accumulated across the languages of a single
        # run: `_transform_all` extends one list per language, so a PR can
        # carry strands from more than one and there is no single language to
        # name. It said "which Java rejects at compile time" while the repair
        # was Java-only, and kept saying it for the TS family that #2807 added
        # — a false sentence in a customer's pull request.
        lines += [
            f"> **{len(stranded)} statement(s) could never run and were "
            "removed.** Folding the flag out either left every path above them "
            "returning, which your toolchain rejects rather than warns about "
            "(a compile error in Java (JLS 14.21), a non-zero `dart analyze`, "
            "and a `no-unreachable` error under `eslint:recommended` in "
            "JavaScript and TypeScript), or turned a loop's condition into "
            "`false`, so the loop never runs. Nothing changes behaviour — but "
            "they were yours, so here they are:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(statement)}"
                for path, statement in stranded[:20]
            ],
            *(
                [f"> - ...and {len(stranded) - 20} more"]
                if len(stranded) > 20
                else []
            ),
            "",
        ]
    bare_imports = [(path, text) for path, kind, text in bindings if kind == "bare import"]
    declared_loads = [(path, text) for path, kind, text in bindings if kind == DECLARED_LOAD]
    feature_classes = [
        (path, text) for path, kind, text in bindings if kind == REMOVED_FEATURE_CLASS
    ]
    marked_imports = [
        (path, text) for path, kind, text in bindings if kind == "marked import"
    ]
    enum_entries = [(path, text) for path, kind, text in bindings if kind == REMOVED_ENUM_ENTRY]
    enum_branches = [(path, text) for path, kind, text in bindings if kind == REMOVED_ENUM_BRANCH]
    enum_data_paths = [(path, text) for path, kind, text in bindings if kind == ENUM_DATA_PATH]
    marked_locals = [
        (path, text) for path, kind, text in bindings if kind == "marked local"
    ]
    module_markers = [
        (path, text) for path, kind, text in bindings if kind == "module marker"
    ]
    unread_parameters = [
        (path, text) for path, kind, text in bindings if kind == "unread parameter"
    ]
    unread_members = [
        (path, text) for path, kind, text in bindings if kind == "unread member"
    ]
    unread_constructor_parameters = [
        (path, text) for path, kind, text in bindings if kind == "unread constructor parameter"
    ]
    unread_factory_parameters = [
        (path, text) for path, kind, text in bindings if kind == UNREAD_FACTORY_PARAMETER
    ]
    removed_parameters = [
        (path, text) for path, kind, text in bindings if kind == "removed parameter"
    ]
    removed_members = [
        (path, text) for path, kind, text in bindings if kind == "removed member"
    ]
    changed_constructors = [
        (path, text) for path, kind, text in bindings if kind == "changed constructor"
    ]
    unread_locals = [(path, text) for path, kind, text in bindings if kind == "unread local"]
    untyped_nulls = [(path, text) for path, kind, text in bindings if kind == "untyped null"]
    kept_argument_locals = [
        (path, text) for path, kind, text in bindings if kind == "kept argument local"
    ]
    failing_assertions = [
        (path, text) for path, kind, text in bindings if kind == "failing assertion"
    ]
    removed_state_tests = [
        (path, text) for path, kind, text in bindings if kind == REMOVED_STATE_TEST
    ]
    removed_state_mixed_tests = [
        (path, text) for path, kind, text in bindings if kind == REMOVED_STATE_MIXED_TEST
    ]
    constant_guards = [
        (path, text) for path, kind, text in bindings if kind == "constant guard"
    ]
    unread_bindings = [
        (path, text) for path, kind, text in bindings if kind == "unread binding"
    ]
    emptied = [
        (path, text) for path, kind, text in bindings if kind == "emptied override"
    ]
    dropped_arguments = [
        (path, text) for path, kind, text in bindings if kind == "dropped default argument"
    ]
    removed_comments = [
        (path, text) for path, kind, text in bindings if kind == "removed comment"
    ]
    reworded_comments = [
        (path, text) for path, kind, text in bindings if kind == comment_sentences.REWORDED_KIND
    ]
    call_site_rows = _state_rows(bindings, call_site_comments.CALL_SITE_KIND)
    deleted_branch_comments = _state_rows(bindings, stale_comments.DELETED_REMOVED_BRANCH_KIND)
    discarded_calls = [
        (path, text) for path, kind, text in bindings if kind == DISCARDED_CALL
    ]
    hoisted_calls = [
        (path, text) for path, kind, text in bindings if kind == HOISTED_CALL
    ]
    dropped_calls = [
        (path, text) for path, kind, text in bindings if kind == DROPPED_CALL
    ]
    assumed_contexts = [
        (path, text) for path, kind, text in bindings if kind == ASSUMED_CONTEXT
    ]
    dropped_inouts = [
        (path, text) for path, kind, text in bindings if kind == DROPPED_INOUT
    ]
    declared_calls = [
        (path, text) for path, kind, text in bindings if kind == DECLARED_CALL
    ]
    handle_constructors = [
        (path, text) for path, kind, text in bindings if kind == go_handles.SIDE_EFFECTS
    ]
    inlined_forwarders = [
        (path, text) for path, kind, text in bindings if kind == INLINED_FORWARDER
    ]
    kept_forwarders = [
        (path, text) for path, kind, text in bindings if kind == KEPT_FORWARDER
    ]
    removed_constants = [
        (path, text) for path, kind, text in bindings if kind == REMOVED_CONSTANT
    ]
    kept_constants = [
        (path, text) for path, kind, text in bindings if kind == KEPT_CONSTANT
    ]
    inlined_constant_methods = [
        (path, text) for path, kind, text in bindings if kind == INLINED_CONSTANT_METHOD
    ]
    kept_constant_methods = [
        (path, text) for path, kind, text in bindings if kind == KEPT_CONSTANT_METHOD
    ]
    passthroughs = {
        kind: [(path, text) for path, k, text in bindings if k == kind]
        for kind in (DELETED_PASSTHROUGH, KEPT_PASSTHROUGH, NAMED_PASSTHROUGH)
    }
    readiness = [
        b for b in bindings if b[1] in (REMOVED_GATE, REMOVED_GUARD, KEPT_GUARD, NAMED_IN_COMMENT, EDITED_COMMENT)
    ]
    hook_calls = [
        (path, text) for path, kind, text in bindings if kind == HOOK_CALL
    ]
    kept_hook_calls = [
        (path, text) for path, kind, text in bindings if kind == HOOK_CALL_KEPT
    ]
    unwrapped_providers = [
        (path, text) for path, kind, text in bindings if kind == UNWRAPPED_PROVIDER
    ]
    emptied_effects = [
        (path, text) for path, kind, text in bindings if kind == EMPTIED_EFFECT
    ]
    vacuous_assertions = [
        (path, text) for path, kind, text in bindings if kind == VACUOUS_ASSERTION
    ]
    stale_titles = [
        (path, text) for path, kind, text in bindings if kind == STALE_TITLE
    ]
    stale_premises = [
        (path, text) for path, kind, text in bindings if kind == STALE_PREMISE
    ]
    stale_helpers = [
        (path, text) for path, kind, text in bindings if kind == STALE_HELPER
    ]
    identical_tests = [
        (path, text) for path, kind, text in bindings if kind == IDENTICAL_TEST
    ]
    constant_conditions = [(path, text) for path, kind, text in bindings if kind == CONSTANT_CONDITION]
    flipper_unset = tuple(b for b in bindings if b[1] in (FLIPPER_UNSET_DEFAULT, TITLED_OFF_TEST))
    overriding = [(path, text) for path, kind, text in bindings if kind == OVERRIDING_TEST]
    replacing = [(path, text) for path, kind, text in bindings if kind == REPLACING_TEST]
    left_pins = tuple(b for b in bindings if b[1] in LEFT_PINS)
    tests_to_run = [(path, text) for path, kind, text in bindings if kind == TEST_TO_RUN]
    bindings = tuple(b for b in bindings if b[1] not in REPORTED_BINDING_KINDS)
    lines += _unread_parameter_lines(unread_parameters)
    lines += _unread_member_lines(
        [m for m in unread_members if not m[0].endswith((".dart", ".cs", *_JVM_SUFFIXES))]
    )
    lines += _unread_csharp_field_lines([m for m in unread_members if m[0].endswith(".cs")])
    lines += _unread_dart_field_lines([m for m in unread_members if m[0].endswith(".dart")])
    lines += _unread_jvm_lines(
        [m for m in unread_members if m[0].endswith(_JVM_SUFFIXES)],
        [p for p in unread_constructor_parameters if p[0].endswith(_JVM_SUFFIXES)],
    )
    lines += _unread_constructor_parameter_lines(
        [p for p in unread_constructor_parameters if not p[0].endswith(_JVM_SUFFIXES)]
    )
    lines += _unread_factory_parameter_lines(unread_factory_parameters)
    lines += _removed_member_lines([m for m in removed_members if not m[0].endswith(".dart")])
    lines += _removed_dart_field_lines([m for m in removed_members if m[0].endswith(".dart")])
    lines += _removed_constructor_lines(removed_parameters, changed_constructors)
    lines += _forwarder_lines(inlined_forwarders, kept_forwarders)
    lines += _constant_parameter_lines(removed_constants, kept_constants)
    lines += _constant_method_lines(inlined_constant_methods, kept_constant_methods)
    lines += _passthrough_lines(
        passthroughs[DELETED_PASSTHROUGH], passthroughs[KEPT_PASSTHROUGH], passthroughs[NAMED_PASSTHROUGH]
    )
    lines += _failing_assertion_lines(failing_assertions)
    lines += _test_to_run_lines(tests_to_run)
    lines += _removed_state_test_lines(removed_state_tests)
    lines += _removed_state_mixed_test_lines(removed_state_mixed_tests)
    lines += _test_scaffolding_lines(vacuous_assertions, stale_titles, stale_premises, stale_helpers)
    lines += _identical_test_lines(identical_tests)
    lines += _constant_guard_lines(constant_guards)
    lines += _collapsed_function_lines(
        [(path, text) for path, kind, text in bindings if kind == COLLAPSED_FUNCTION]
    )
    lines += _emptied_method_lines(
        [(path, text) for path, kind, text in bindings if kind == EMPTIED_METHOD]
    )
    lines += _kept_ivar_lines([(path, text) for path, kind, text in bindings if kind == KEPT_IVAR])
    lines += _constant_condition_lines(constant_conditions)
    lines += _left_pin_lines(candidate, left_pins)
    lines += _overriding_test_lines(candidate, overriding)
    lines += _replacing_test_lines(candidate, replacing)
    lines += _flipper_unset_lines(candidate, flipper_unset)
    lines += _removed_attribute_lines([(path, text) for path, kind, text in bindings if kind == REMOVED_ATTRIBUTE])
    lines += _stored_attribute_lines(bindings)
    lines += _kept_argument_local_lines(kept_argument_locals)
    lines += _unread_local_lines(unread_locals)
    lines += _untyped_null_lines(untyped_nulls)
    lines += _declared_call_lines(declared_calls)
    lines += _handle_constructor_lines(handle_constructors)
    lines += _readiness_lines(readiness)
    lines += _hook_call_lines(hook_calls)
    lines += _kept_hook_call_lines(kept_hook_calls)
    lines += _unwrapped_provider_lines(unwrapped_providers)
    lines += _emptied_effect_lines(emptied_effects)
    lines += _discarded_call_lines(discarded_calls)
    lines += _hoisted_call_lines(hoisted_calls)
    lines += _dropped_call_lines(dropped_calls)
    lines += _assumed_context_lines(assumed_contexts)
    lines += _dropped_inout_lines(dropped_inouts)
    lines += _unread_binding_lines(unread_bindings)
    emptied_rows = [b for b in bindings if b[1] in (go_emptied.FUNCTION, go_emptied.CALL)]
    if emptied_rows:
        bindings = tuple(b for b in bindings if b not in emptied_rows)
        functions = [b for b in emptied_rows if b[1] == go_emptied.FUNCTION]
        noun = "function was" if len(functions) == 1 else "functions were"
        lines += [
            f"> **{len(functions)} emptied {noun} deleted, with {len(emptied_rows) - len(functions)} "
            "call(s).** Folding the flag out left each with an empty body, so every call did "
            "nothing. A function is deleted only when it is unexported, has no result, and every "
            "use of its name in its package is a plain call statement whose arguments are names, "
            "member reads or literals:",
            ">",
            *[f"> - {_md_code(path)} — {kind}: {_md_code(text)}" for path, kind, text in emptied_rows[:20]],
            *([f"> - ...and {len(emptied_rows) - 20} more"] if len(emptied_rows) > 20 else []),
            "",
        ]
    lines += _dropped_argument_lines(dropped_arguments)
    lines += _emptied_override_lines(emptied)
    lines += _removed_comment_lines(removed_comments)
    lines += _deleted_removed_branch_lines(deleted_branch_comments, deleted)
    lines += _reworded_comment_lines(reworded_comments)
    lines += _call_site_comment_lines(call_site_rows)
    lines += _declared_load_lines(declared_loads)
    lines += _removed_feature_class_lines(feature_classes)
    lines += _removed_enum_entry_lines(enum_entries, enum_branches)
    lines += _enum_data_path_lines(enum_data_paths)
    lines += _bare_import_lines(bare_imports)
    lines += _marked_import_lines(marked_imports)
    lines += _marked_local_lines(marked_locals)
    lines += _module_marker_lines(module_markers)
    if bindings:
        # A THIRD case alongside `stranded`, sharing its reasoning — sound by
        # construction, but the code was the customer's — without sharing its
        # sentence: that one is specifically about Java statements javac
        # proves unreachable, and an import is not that.
        #
        # The sentences below are deliberately conditional on the counts, and
        # the variable sentence is deliberately PHRASED AS POLICY rather than
        # as an assertion about this run: `Candidate.kind` in `unused.py` is
        # decided before `_apply()` chooses discard-vs-delete, so nothing here
        # knows which one happened to any given variable in this tuple. Saying
        # "were rewritten" when every listed variable was actually an inert
        # deletion would tell the customer something false about their own PR.
        import_count = sum(1 for _, kind, _ in bindings if kind == "import")
        method_count = sum(1 for _, kind, _ in bindings if kind == "private method")
        local_function_count = sum(1 for _, kind, _ in bindings if kind == "local function")
        function_count = sum(1 for _, kind, _ in bindings if kind == "private function")
        parameter_count = sum(1 for _, kind, _ in bindings if kind == "unused parameter")
        option_count = sum(1 for _, kind, _ in bindings if kind == "unused option")
        guard_count = sum(1 for _, kind, _ in bindings if kind == "guard method")
        variable_count = (
            len(bindings)
            - import_count
            - method_count
            - local_function_count
            - function_count
            - parameter_count
            - option_count
            - guard_count
        )

        def _plural(n: int, noun: str) -> str:
            return f"{n} {noun}" if n == 1 else f"{n} {noun}s"

        counted = []
        if import_count:
            counted.append(_plural(import_count, "import"))
        if variable_count:
            counted.append(_plural(variable_count, "local variable"))
        if method_count:
            counted.append(_plural(method_count, "private method"))
        if local_function_count:
            counted.append(_plural(local_function_count, "local function"))
        if function_count:
            counted.append(_plural(function_count, "module-private function"))
        if parameter_count:
            counted.append(_plural(parameter_count, "parameter"))
        if option_count:
            counted.append(_plural(option_count, "function option"))
        if guard_count:
            counted.append(_plural(guard_count, "callback guard method"))

        sentences = [
            # Go is the only unconditionally-true claim here: javac has no
            # built-in lint for either shape and never warns; an unused C#
            # local is a real compiler warning (CS0219) but an unused `using`
            # is an analyzer/IDE concern (IDE0005), not the base compiler; and
            # TypeScript's noUnusedLocals/noUnusedParameters are off by
            # default. So the weaker, defensible claim: a compile error in
            # Go, at most a linter/analyzer/opt-in setting elsewhere.
            "Leaving these in place is a compile error in Go; in Java, C# "
            "and TypeScript it usually is not — at most a linter, "
            "analyzer, or opt-in compiler setting flags it — so in those "
            "three this cleanup is tidiness rather than a fix."
        ]
        if import_count:
            sentences.append(
                "Every import listed here is deleted outright; one kept for "
                "its module load is named in its own note."
            )
        if variable_count:
            sentences.append(
                "A variable whose initializer could have a side effect is "
                "rewritten to discard its value rather than deleted, so "
                "nothing stops running; one whose initializer cannot have a "
                "side effect is deleted along with its declaration."
            )
        if method_count:
            sentences.append(
                "A private method is deleted, with the doc comment directly "
                "above it, only when nothing else in its file still names it; "
                "a method in a `partial` type, an overloaded one, or one "
                "carrying an attribute or annotation is never touched."
            )
        if local_function_count:
            sentences.append(
                "A C# local function is deleted only when its last call was "
                "in code this cleanup removed and nothing left where it is "
                "visible still names it."
            )
        if function_count:
            sentences.append(
                "A function declared at the top level of an ES module and not "
                "exported is deleted, with the `/** */` comment directly above "
                "it, only when nothing else in its file names it, not even in a "
                "string, a comment or a type. One under any other comment is "
                "kept, and so is every function in a script, in a CommonJS file, "
                "in a file holding JSX that is not proven to compile with the "
                "automatic runtime, and in a repository that uses rewire."
            )
        if parameter_count:
            sentences.append(
                "A parameter is deleted only when an override of this flag was "
                "its last reader, it is the last parameter of a function that "
                "nothing outside its file can call, and no remaining call "
                "passes it."
            )
        if guard_count:
            sentences.append(
                "A callback guard method the fold emptied is deleted with the "
                "`before_action` that names it, only when that callback is a "
                "plain statement of the same class, the method is private or "
                "protected, and the name is spelled nowhere else in the "
                "checkout, not even in a string, a symbol or a comment. A "
                "guard reached only by a computed `send(\"...#{x}...\")` "
                "cannot be seen."
            )
        if option_count:
            sentences.append(
                "A function option is deleted only when the fold's literal was "
                "the last thing setting it: every call in the checkout, in any "
                "file, was read and none passes it, the function is reached "
                "only through plain imports and direct calls, and its default "
                "is written where the function read it."
            )

        lines += [
            f"> **{len(bindings)} unused binding(s) were removed.** Folding "
            "the flag out left these with no remaining use — "
            f"{_and_list(counted)}. " + " ".join(sentences),
            ">",
            *[
                f"> - {_md_code(path)} — {kind}: {_md_code(text)}"
                for path, kind, text in bindings[:20]
            ],
            *(
                [f"> - ...and {len(bindings) - 20} more"]
                if len(bindings) > 20
                else []
            ),
            "",
        ]
    mocked_tests = [(path, text) for path, kind, text in test_doubles if kind == "test"]
    test_classes = [(path, DeletedClass.of(text)) for path, kind, text in test_doubles if kind == TEST_CLASS]
    kept_value_tests = [(path, text) for path, kind, text in test_doubles if kind == KEPT_VALUE_TEST]
    definitions = [(path, text) for path, kind, text in test_doubles if kind == TEST_DEFINITION]
    setter_tests = [(path, text) for path, kind, text in test_doubles if kind == SETTER_TEST]
    setup_tests = [(path, text) for path, kind, text in test_doubles if kind == SETUP_TEST]
    reached_tests = [(path, text) for path, kind, text in test_doubles if kind == REACHED_TEST]
    default_tests = [(path, text) for path, kind, text in test_doubles if kind == DEFAULT_TEST]
    default_kept = [(path, text) for path, kind, text in test_doubles if kind == DEFAULT_TEST_KEPT]
    sibling_tests = [(path, text) for path, kind, text in test_doubles if kind == SIBLING_TEST]
    own_tests = [(path, text) for path, kind, text in test_doubles if kind == OWN_TEST]
    emptied_suites = [(path, text) for path, kind, text in test_doubles if kind == EMPTIED_SUITE]
    pinned = [(path, text) for path, kind, text in test_doubles if kind == PINNED_PARAMETER]
    pinned_stubs = [(path, text) for path, kind, text in test_doubles if kind == PINNED_STUB]
    phases = [(path, text) for path, kind, text in test_doubles if kind == TEST_PHASE]
    rows = [(path, text) for path, kind, text in test_doubles if kind == TEST_ROWS]
    rebuilt = [(path, text) for path, kind, text in test_doubles if kind == REBUILT]
    false_titles = [(path, text) for path, kind, text in test_doubles if kind == FALSE_TITLE]
    facts = [(path, text) for path, kind, text in test_doubles if kind == THEORY_FACT]
    counts = [(path, text) for path, kind, text in test_doubles if kind == COUNT_WORD]
    renamed_methods = [
        (path, *[*text.split("\n", 2), ""][:3]) for path, kind, text in test_doubles if kind == RENAMED_METHOD and "\n" in text
    ]
    renamed_for_gate = [
        (path, *[*text.split("\n", 2), ""][:3]) for path, kind, text in test_doubles if kind == RENAMED_FOR_GATE and "\n" in text
    ]
    gate_named = [(path, *text.split(": ", 1)) for path, kind, text in test_doubles if kind == GATE_NAMED and ": " in text]
    duplicates = [(path, *text.split(": ", 1)) for path, kind, text in test_doubles if kind == DUPLICATE_TEST and ": " in text]
    folded = [(path, *text.split("\n")) for path, kind, text in test_doubles if kind == FOLDED_TEST and text.count("\n") == 4]
    mock_lines = [
        (path, text)
        for path, kind, text in test_doubles
        if kind not in _NOT_MOCK_LINES and kind != _TRIVIAL_ASSERTION
    ]
    trivial = [(path, text) for path, kind, text in test_doubles if kind == _TRIVIAL_ASSERTION]
    gate_rows = [(path, kind, text) for path, kind, text in test_doubles if kind in _GATE_KINDS]
    if gate_rows:
        lines += [
            f"> **⚠️ Code behind an attribute gate was deleted ({len(gate_rows)} item(s)).** The flag "
            f"stays {'on' if candidate.treatment else 'off'}, so what the gate decorates can never run. "
            "Each item below was proven to belong to it only: an action or controller whose name and routes "
            "no other code spells, and tests whose only subject it was. Anything not proven refuses the flag "
            "instead. Types only the deleted code used are kept, and listed as now unused.",
            ">",
            *[f"> - {_md_code(path)} — {kind}: {_md_code(text)}" for path, kind, text in gate_rows],
            "",
        ]
    if mocked_tests:
        count = len(mocked_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted.** Each mocked the flag read to "
            f"return `{'false' if candidate.treatment else 'true'}` — the "
            f"**{deleted}** branch, which this pull request deletes — so its "
            "assertions describe behaviour the code can no longer produce. The "
            "choice was made from the mock's own return value, not the test's "
            f"name; a test {'not listed below ' if kept_value_tests else 'outside the classes listed below ' if test_classes else ''}"
            "whose mock returned the kept value stayed, without the mock:",
            ">",
            *_every_test([(_OWN, _test_row(path, text)) for path, text in mocked_tests]),
            "",
        ]
    removed_value = "false" if candidate.treatment else "true"
    lines += _kept_value_test_lines(kept_value_tests, removed_value, deleted)
    lines += _test_definition_lines(definitions)
    lines += _test_class_lines(test_classes, removed_value, deleted)
    if reached_tests:
        count = len(reached_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted with a shared setup helper's pin of the "
            f"{'false' if candidate.treatment else 'true'} value.** The helper set the flag to the "
            f"**{deleted}** value this pull request deletes, then built the service every test below "
            "uses, and each of them can reach a read of the flag through it (every call the proof "
            "could not follow keeps the flag refused). The helper's pin went with them. Check that "
            "nothing else in them was worth keeping:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in reached_tests[:50]],
            *([f"> - ...and {count - 50} more"] if count > 50 else []),
            "",
        ]
    if setup_tests:
        count = len(setup_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted with its class's setup stub.** The class's "
            f"setup method stubbed the flag read to return `{'false' if candidate.treatment else 'true'}` "
            f"— the **{deleted}** branch, which this pull request deletes — so every test of the "
            "class that does not stub the read itself ran that branch. A class with one test "
            "loses it whether or not it reaches the read. In a class with several, the tests "
            "that can reach the read (through the class under test's methods and the test's own "
            "helpers) are deleted, and the tests that provably cannot stay. A reached test may "
            "never have got as far as the read, and a test that relied on a re-stub hidden in "
            "another file's helper is deleted too. Every deleted test is listed; check that "
            "nothing in them was worth keeping:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in setup_tests],
            "",
        ]
    if default_tests:
        count = len(default_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted without stubbing the flag.** Each built "
            "a loose test double of the type the flag is read through (or a "
            "`SutProvider` of a class that reads it) and never stubbed this flag, "
            "so the read answered the double's default, `false`: the branch this "
            "pull request deletes. A test that also exercises something else "
            "loses that coverage too; check that each one is about this flag:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in default_tests[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if default_kept:
        count = len(default_kept)
        noun = "test relies" if count == 1 else "tests rely"
        lines += [
            f"> **⚠️ {count} {noun} on the flag being off, and {'was' if count == 1 else 'were'} kept.** "
            "Each builds a loose test double of the type the flag is read through "
            "(or a `SutProvider` of a class that reads it) and never stubs this "
            "flag, so before this pull request the read answered `false`. With the "
            "flag now always on, a test whose assertions depended on the off "
            "branch will fail; one that only exercises something else still "
            "passes. Your CI decides: delete or update those that fail:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in default_kept[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if setter_tests:
        count = len(setter_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted.** Each pinned the flag with a test "
            f"setter to `{'false' if candidate.treatment else 'true'}` — the "
            f"**{deleted}** branch, which this pull request deletes — so its "
            "assertions describe behaviour the code can no longer produce. The "
            "choice was made from the setter's own literal, not the test's "
            "name; a test whose setter pinned the kept value stayed, without "
            "the setter:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in setter_tests[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    unset_default = [path for path, kind, _ in test_doubles if kind == go_store_defaults.UNSET_DEFAULT]
    if unset_default:
        count = len(unset_default)
        noun = "This test package" if count == 1 else "These test packages"
        lines += [
            f"> **⚠️ Tests that never set `{candidate.key}` may now fail.** The in-memory "
            "flag store answers `false` for a flag a test never set, and `false` was the "
            "removed value: a test that builds the store without setting this flag ran the "
            "branch this pull request deletes, and now runs the kept one. Which tests reach a "
            f"read of the flag cannot be told from the code alone, so none was changed. {noun} "
            "may build a store this run could not prove is set to `true` for every id "
            "before it is read; check their tests before merging:",
            ">",
            *[f"> - {_md_code(path)}" for path in unset_default[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    flag_value = [(path, text) for path, kind, text in test_doubles if kind == FLAG_VALUE_ASSERTION]
    if flag_value:
        count = len(flag_value)
        noun = "assertion of the flag's own value was" if count == 1 else "assertions of the flag's own value were"
        lines += [
            f"> **{count} {noun} deleted.** Each compared the flag read, and "
            "nothing else, with an expression that is not a literal. With the "
            "read gone it tested no code this pull request keeps, and it would "
            f"fail wherever that expression is not `{'true' if candidate.treatment else 'false'}`. "
            "A test left with nothing in it is listed here too:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in flag_value[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if sibling_tests:
        count = len(sibling_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted with a sibling implementation.** Each "
            "read the member through an implementation this pull request deletes:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in sibling_tests[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if emptied_suites:
        count = len(emptied_suites)
        lines += [
            f"> **⚠️ {count} test {'suite was' if count == 1 else 'suites were'} deleted.** "
            "Deleting the tests above left each with no test, which Jest and Vitest report as a failure:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in emptied_suites[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if own_tests:
        count = len(own_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted with the wrapper it tested.** Each "
            "called one wrapper this pull request removes or reduces to a constant "
            "(a member of an object the test built with an injected fake, or a "
            "function called with arguments built from literals and fakes) and "
            "asserted only about its result, or what it passed the fake. It tested "
            "only the wrapper's forwarding of the flag read, which the removal "
            "folds, so the assertion no longer tests anything:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in own_tests[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if rows:
        count = len(rows)
        noun = "parameterised test lost rows" if count == 1 else "parameterised tests lost rows"
        lines += [
            f"> **⚠️ {count} {noun}.** Each `[InlineData]` row removed passed "
            f"`{'false' if candidate.treatment else 'true'}` — the **{deleted}** branch — "
            "to a test helper whose parameter chose the flag's stubbed value. The "
            "rows left no longer pass it, and the parameter is gone:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in rows[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if facts:
        count = len(facts)
        noun = "parameterised test was" if count == 1 else "parameterised tests were"
        lines += [
            f"> **{count} {noun} left with one row, and {'is' if count == 1 else 'are'} now "
            f"{'a `[Fact]`' if count == 1 else '`[Fact]`s'}.** Once the rows of the removed value "
            "went, each `[Theory]` kept a single `[InlineData]` row, so its parameters were "
            "constants. The parameters are gone, and each value is written where its parameter "
            "was read:",
            ">",
            *[f"> - {_md_code(path)} — {_one_line(text)}" for path, text in facts[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if counts:
        count = len(counts)
        lines += [
            f"> **{count} doc comment{'' if count == 1 else 's'} on edited members "
            f"count{'s' if count == 1 else ''} gates: reword {'it' if count == 1 else 'them'}.** "
            "One gate fewer decides the behaviour now, so \"both\", \"either\" and \"two\" may no "
            "longer be true:",
            ">",
            *[f"> - {_md_code(path)} — {_one_line(text)}" for path, text in counts[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if rebuilt:
        count = len(rebuilt)
        noun = "test now runs" if count == 1 else "tests now run"
        lines += [
            f"> **⚠️ {count} {noun} with the kept value: review {'it' if count == 1 else 'them'}.** "
            f"Each built a test fake with `{'false' if candidate.treatment else 'true'}` — the "
            f"**{deleted}** branch — through another member of a public test helper "
            "(`Off() => Create(false)`), not by passing the value itself. Nothing was deleted: the "
            "helper's parameter is gone and the fake is built with the kept value, so a test that "
            "asserted on the removed behaviour may now fail:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in rebuilt[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if phases:
        count = len(phases)
        noun = "part of a test was" if count == 1 else "parts of tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted.** Each set a test fake to "
            f"`{'false' if candidate.treatment else 'true'}` — the **{deleted}** "
            "branch — part-way through a test, and back to the kept value "
            "further on. The statements in between asserted behaviour the code "
            "can no longer produce; the rest of each test still runs:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in phases[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
        ]
        if false_titles:
            one = len(false_titles) == 1
            lines += [
                ">",
                f"> ⚠️ {'This test is' if one else 'These tests are'} still named for what happened "
                f"at `{'false' if candidate.treatment else 'true'}`, which no longer runs, so "
                f"{'its name is' if one else 'their names are'} now false. Rename "
                f"{'it' if one else 'each'}, or delete {'it' if one else 'it'} if another test "
                "already covers what is left:",
                ">",
                *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in false_titles[:20]],
                *([f"> - ...and {len(false_titles) - 20} more"] if len(false_titles) > 20 else []),
            ]
        lines.append("")
    if renamed_methods:
        count = len(renamed_methods)
        noun = "kept test was" if count == 1 else "kept tests were"
        lines += [
            f"> **{count} {noun} renamed.** {'Its' if count == 1 else 'Each'} name said the gate "
            f"this pull request removes was **{kept}**, the branch it keeps, in a part of the name "
            "of its own. Once the gate is gone that says nothing, so the part was dropped. No code or "
            "configuration spells the old name; where a document still does, it is listed under the "
            "rename, for you to update:",
            ">",
            *[
                f"> - {_md_code(path)}: {_md_code(old)} → {_md_code(new)}"
                + (f" (the old name is still written in {written})" if written else "")
                for path, old, new, written in renamed_methods[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if renamed_for_gate:
        count = len(renamed_for_gate)
        noun = "kept test was" if count == 1 else "kept tests were"
        lines += [
            f"> **{count} {noun} renamed for the gate {'it' if count == 1 else 'each'} still sets.** "
            f"{'Its' if count == 1 else 'Each'} name spoke of several gates at once (`Either`, `Both` or "
            "`Any`), and this pull request removes one of them. The test now sets exactly one other "
            "gate's fake, to the state its name gave, so the name says that gate instead, spelled from "
            "the fake's type. No code or configuration spells the old name; where a document still "
            "does, it is listed under the rename, for you to update:",
            ">",
            *[
                f"> - {_md_code(path)}: {_md_code(old)} → {_md_code(new)}"
                + (f" (the old name is still written in {written})" if written else "")
                for path, old, new, written in renamed_for_gate[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if gate_named:
        count = len(gate_named)
        noun = "kept test is" if count == 1 else "kept tests are"
        lines += [
            f"> **⚠️ {count} {noun} still named for the state of the gate this pull request "
            f"removes.** {'Its' if count == 1 else 'Each'} name says the gate is on or off, which "
            "no longer means anything. It was left as written, for the reason given; rename it "
            "by hand:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(name)}: {reason}" for path, name, reason in gate_named[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if folded:
        count = len(folded)
        lines += [
            f"> **{count} cut-down {'test was' if count == 1 else 'tests were'} folded into "
            f"{'its sibling' if count == 1 else 'their siblings'}.** After the cut, what was left "
            "arranged and acted, token for token, as a sibling test in the same class does, and "
            "then only asserted, under a name that described the removed value. Its assertions "
            "the sibling did not already make now run at the end of the sibling, and the test "
            "was deleted:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(name)} into {_md_code(sibling)}: "
                + _folded_detail(int(moved), int(new), int(repeated))
                for path, name, sibling, moved, new, repeated in folded[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if duplicates:
        count = len(duplicates)
        noun = "kept test" if count == 1 else "kept tests"
        lines += [
            f"> **⚠️ {count} {noun} may now duplicate another test.** The run cut "
            f"{'it' if count == 1 else 'each'} down, and what is left begins the way a "
            "sibling test does. Nothing was deleted; compare what each asserts, and delete one "
            "only if the other covers it:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(name)}: {reason}" for path, name, reason in duplicates[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if pinned:
        # The row's text carries its own code spans (the helper's signature,
        # fenced against its own backticks, and the parameter's name).
        count = len(pinned)
        noun = "parameter was" if count == 1 else "parameters were"
        lines += [
            f"> **{count} test helper {noun} removed.** Each one only chose the "
            "value a stub of a deleted wrapper returned, and every remaining "
            "call passed the value the flag serves:",
            ">",
            *[f"> - {_md_code(path)} — {_one_line(text)}" for path, text in pinned[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if pinned_stubs:
        count = len(pinned_stubs)
        noun = "stub was" if count == 1 else "stubs were"
        lines += [
            f"> **{count} test {noun} kept, answering `{'true' if candidate.treatment else 'false'}`.** "
            "Code this pull request does not rewrite still reads the flag, and a test may reach it "
            "through the same test double, so each stub of the read now answers the value every "
            "read this pull request removed was replaced with. Delete them once nothing reads the "
            "flag:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in pinned_stubs[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if trivial:
        count = len(trivial)
        noun = "assertion was" if count == 1 else "assertions were"
        lines += [
            f"> **{count} {noun} deleted.** Each became trivially true once "
            "the flag read it checked was replaced with a literal, so it no "
            "longer tested anything. The tests around them still run, against "
            "the kept branch:",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in trivial[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if mock_lines:
        count = len(mock_lines)
        noun = "line was" if count == 1 else "lines were"
        lines += [
            f"> **{count} mock {noun} deleted.** Each stubbed or verified the "
            "flag read this pull request replaced with a literal: a stub of it "
            "is dead, and a verification that it happens could only fail now. "
            "The tests around them still run, against the kept branch:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in mock_lines[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if entries:
        count = len(entries)
        noun = "entry was" if count == 1 else "entries were"
        lines += [
            f"> **{count} flag-keyed {noun} removed.** Each was an entry keyed by "
            "this flag in a literal (or, in Go, a map assignment) that is "
            "provably about flags: either "
            "another key in the same map is a different flag of this project, "
            "or the entry's value is a boolean (a literal, or a name bound only "
            "to one). None is a flag read — these are "
            "the registry and override lines a reviewer used to delete by hand.",
            ">",
            *[f"> - {_md_code(path)} — {_md_code(text)}" for path, text in entries[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if declined:
        count = len(declined)
        noun = "entry was" if count == 1 else "entries were"
        it = "this entry" if count == 1 else "each of these"
        lines += [
            f"> **⚠️ {count} flag-keyed {noun} deliberately left in "
            f"place.** {it.capitalize()} pins the flag to its **{deleted}** "
            "branch — the one this pull request just deleted — so the code "
            "around it may be exercising behaviour that no longer exists. "
            "Stripping the entry would not fix that, it would hide it: a test "
            "whose subject is the removed branch would keep running and start "
            "asserting something the code can no longer do. A type member "
            "declaring the flag in the same file is kept too, so the entry "
            "still type-checks. Delete the entry, or the code it belongs to, "
            "by hand:",
            ">",
            *[
                f"> - {_md_code(path)} — {_md_code(text)}"
                for path, text in declined[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    lines += route_gate_lines(unresolved)
    competing, unproven = split_competing(unresolved)
    if unproven:
        count = len(unproven)
        noun = "reference" if count == 1 else "references"
        lines += [
            f"> **⚠️ {count} {noun} to this flag's key constant could not be "
            "resolved**, so the constant's declaration is kept. Each line below "
            "names a place that reads the constant, or might, and the reason. "
            "Once none of them names it any more (rewritten by hand, or renamed "
            "where it is really another constant), a later run deletes the "
            "declaration:",
            ">",
            *[
                f"> - {_md_code(f'{path}:{line}')} — `{reason}`"
                + (f" — {_md_code(text)}" if text else "")
                for path, line, reason, text in unproven[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
        if any(reason == "generated-barrel" for _p, _l, reason, _t in unproven):
            lines += [
                "> The `generated-barrel` rows import the constant through a file "
                "that is generated and gitignored, so it is not in this checkout. "
                "Generate it before running, so the run can follow the re-export "
                "to the constant.",
                "",
            ]
        lines += unknown_module_lines(unproven)
    if competing:
        count = len(competing)
        noun = "declaration" if count == 1 else "declarations"
        lines += [
            f"> **ℹ️ This flag's key constant has {count} competing {noun}**, "
            "so none of them, and none of their reads, was touched. The same "
            "qualified name is declared more than once (in another source set, "
            "build variant or module, or in the other JVM language), and which "
            "one a reader gets is decided by the build, not by anything in the "
            "source. That is usually deliberate. Check every variant before "
            "removing the constant:",
            ">",
            *[
                f"> - {_md_code(f'{path}:{line}')}"
                + (f" — {_md_code(text)}" if text else "")
                for path, line, _reason, text in competing[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    lines += _enum_lines(enum_findings, residue.enum_held)
    if deleted_tests:
        count = ts_title_state.count_of(deleted_tests)
        noun = "test was" if count == 1 else "tests were"
        lines += [
            f"> **⚠️ {count} {noun} deleted.** Each ran the flag's "
            f"**{deleted}** branch — the one this pull request just deleted — "
            "by pinning the flag to it or by leaving the flag unset where its "
            "default serves it, and its title says that branch is what it tests "
            "(where the title does not name the flag, a test of the kept branch "
            "beside it also does exactly the same thing up to an assertion made "
            "the other way), so its assertions describe behaviour "
            "the code can no longer produce. A test that ran both branches in "
            "turn lost only the part that ran the deleted one, and says so. "
            "Check each one. Other overrides pinning that branch were stripped "
            "like any other entry: their tests are about something that holds "
            "either way.",
            ">",
            *_deleted_test_rows(deleted_tests),
            "",
        ]
    lines += _off_branch_test_lines(off_branch_tests, deleted)
    lines += _key_module_mock_lines(key_module_mocks)
    lines += _other_flags_test_lines(other_flags_tests)
    lines += _removed_default_lines(removed_defaults, kept, deleted, bool(deleted_tests))
    lines += _inert_override_lines(inert_overrides, kept, deleted)
    lines += _renamed_test_lines(renamed_tests, kept)
    if wrapper_findings:
        lines += _wrapper_lines(wrapper_findings)
    wrappers = without_inlined(wrappers, wrapper_findings)
    if wrappers:
        lines += _constant_wrapper_lines(wrappers)
    # Quarantined files first: they have their own reason and their own block.
    unparseable = tuple(row for row in left_in_place if row[1].startswith("unparseable:"))
    left_in_place = tuple(row for row in left_in_place if not row[1].startswith("unparseable:"))
    if unparseable:
        count = len(unparseable)
        lines += [
            f"> **⚠️ {count} file{'' if count == 1 else 's'} could not be parsed "
            "(`unparseable`).** The transform engine does not read "
            f"{'it' if count == 1 else 'them'}, so "
            f"{'it was' if count == 1 else 'they were'} left exactly as "
            f"{'it was' if count == 1 else 'they were'}, and any read of this "
            "flag in them is still there. The rest of the flag was removed. "
            "Fix the syntax the engine rejects, or change them by hand:",
            ">",
            *[
                f"> - {_md_code(path)}" + _withheld_detail(reason)
                for path, reason in unparseable[:20]
            ],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    if left_in_place:
        count = len(left_in_place)
        lines += [
            f"> **ℹ️ {count} thing{'' if count == 1 else 's'} deliberately left "
            "in place.** A rule would have removed "
            f"{'it' if count == 1 else 'each'}, but the rest of this removal "
            "would not have built without it:",
            ">",
            *[f"> - {_md_code(path)} — {_one_line(reason)}" for path, reason in left_in_place[:20]],
            *([f"> - ...and {count - 20} more"] if count > 20 else []),
            "",
        ]
    lines += [
        "The rewrite is deterministic (AST transforms), with no LLM involved. "
        "References the tool could not rewrite with confidence were left "
        "untouched, so review the diff before merging.",
        "",
        "_Generated by the Featureflip flag-cleanup Action._",
    ]
    return _fitted(lines)


#: The longest description this writes. GitHub refuses a pull request whose body is over
#: 65,536 characters; the rest is room for a note added on an update.
_BODY_LIMIT = 64_000
#: The most of it one list of deleted tests takes.
_TEST_LIST_LIMIT = 24_000


def _fitted(lines: list[str]) -> str:
    """The description, cut at a line when it is longer than GitHub accepts."""
    body = "\n".join(lines)
    if len(body) <= _BODY_LIMIT:
        return body
    size, shown = 0, 0
    for line in lines:
        if size + len(line) + 1 > _BODY_LIMIT - 400:
            break
        size, shown = size + len(line) + 1, shown + 1
    return "\n".join(
        [
            *lines[:shown],
            "",
            f"**⚠️ This description was cut: {len(lines) - shown} more lines did not fit.** "
            "The diff shows every change, those the missing lines describe included.",
            "",
            "_Generated by the Featureflip flag-cleanup Action._",
        ]
    )


#: What a row of a list of deleted tests names (:func:`_every_test`).
_CLASS, _OWN, _INHERITED, _UNREAD = "class", "test", "inherited test", "base class"


def _every_test(rows: list[tuple[str, str]]) -> list[str]:
    """Every row of a list of deleted tests, each given with what it names. One too long
    for a description ends in how many of each are missing, and where to find them."""
    size, shown = 0, 0
    for _, row in rows:
        if size + len(row) + 1 > _TEST_LIST_LIMIT:
            break
        size, shown = size + len(row) + 1, shown + 1
    missing = Counter(kind for kind, _ in rows[shown:])
    found = [row for _, row in rows[:shown]]
    if missing[_OWN] or missing[_CLASS]:
        whole = f", {missing[_CLASS]} whole class{'' if missing[_CLASS] == 1 else 'es'} among them" if missing[_CLASS] else ""
        found.append(f"> - ...and {missing[_OWN]} more{whole}, too many to list here: the diff shows each one")
    if missing[_INHERITED] or missing[_UNREAD]:
        parts = [
            f"{missing[kind]} {noun}{'' if missing[kind] == 1 else plural}"
            for kind, noun, plural in ((_INHERITED, "inherited test", "s"), (_UNREAD, "base class", "es"))
            if missing[kind]
        ]
        found.append(
            f"> - ...and {' and '.join(parts)} not named here, which the diff does not show: "
            "look at the bases of the deleted classes"
        )
    return found


def _test_row(path: str, text: str) -> str:
    name = text.removesuffix(OTHER_DEFINITION)
    note = "" if name == text else " (another definition stays; check that it still runs)"
    return f"> - {_md_code(path)} — {_md_code(name)}{note}"


def _kept_value_test_lines(tests: list[tuple[str, str]], removed: str, deleted: str) -> list[str]:
    """The callout for the kept-value tests a Python class that stays loses."""
    if not tests:
        return []
    count = len(tests)
    it, was = ("It", "was") if count == 1 else ("Each", "were")
    return [
        f"> **⚠️ {count} test{'' if count == 1 else 's'} that set the kept value {was} deleted.** {it} is in a test class "
        f"pinned to `{removed}` — the **{deleted}** branch, which this pull request deletes — and may run code outside "
        "its own setting, at the class's value. The class stays, for its tests shown not to. "
        f"{it} may be worth keeping, so check {'it' if count == 1 else 'each one'}:",
        ">",
        *_every_test([(_OWN, _test_row(path, text)) for path, text in tests]),
        "",
    ]


def _test_definition_lines(definitions: list[tuple[str, str]]) -> list[str]:
    """The callout for a deleted definition of a test that another definition still runs."""
    if not definitions:
        return []
    count = len(definitions)
    return [
        f"> **⚠️ {count} duplicate test definition{' was' if count == 1 else 's were'} deleted.** The file defines "
        f"{'this test' if count == 1 else 'each of these tests'} more than once, and this pull request leaves "
        "another definition in place, so a test of that name still runs:",
        ">",
        *_every_test([(_OWN, f"> - {_md_code(path)} — {_md_code(text)}") for path, text in definitions]),
        "",
    ]


def _test_class_lines(classes: list[tuple[str, DeletedClass]], removed: str, deleted: str) -> list[str]:
    """The callout for the Python test classes deleted whole, each with every test it had."""
    if not classes:
        return []
    count, tests = len(classes), sum(len(cls.tests) for _, cls in classes)
    rows: list[tuple[str, str]] = []
    for path, cls in classes:
        rows.append(
            (_CLASS, f"> - {_md_code(path)} — class {_md_code(cls.name)}, {len(cls.tests)} test{'' if len(cls.tests) == 1 else 's'}:")
        )
        rows += [
            (_OWN, f">   - {_md_code(test)}" + (", which set the kept value itself" if test in cls.kept else ""))
            for test in cls.tests
        ]
        rows += [(_INHERITED, f">   - {_md_code(test)}, inherited: it no longer runs for this class") for test in cls.inherited]
        rows += [
            (_UNREAD, f">   - any test inherited from {_md_code(base)}, whose code this run could not look up")
            for base in cls.unread
        ]
    kept = any(cls.kept for _, cls in classes)
    return [
        f"> **⚠️ {count} test class{'' if count == 1 else 'es'} with {tests} test{'' if tests == 1 else 's'} "
        f"{'was' if count == 1 else 'were'} deleted.** {'It' if count == 1 else 'Each'} pinned the flag to `{removed}` for the "
        f"whole class — the **{deleted}** branch, which this pull request deletes."
        + (
            " A test that set the kept value itself went too: code the class runs around it "
            "may read the flag at the class's value. It is marked below, and may be worth keeping."
            if kept
            else ""
        )
        + f" Check that nothing else {'it' if count == 1 else 'they'} covered is lost:",
        ">",
        *_every_test(rows),
        "",
    ]


def _withheld_detail(reason: str) -> str:
    """`` — <engine reason>`` for a template the engine withheld, empty for a plain parse failure."""
    marker = "unparseable: the engine withheld this template: "
    return f" — {_one_line(reason[len(marker):])}" if reason.startswith(marker) else ""


_GATE_KINDS = (
    cs_gate_delete.ACTION, cs_gate_delete.CONTROLLER, cs_gate_delete.TEST, cs_gate_delete.REGISTRATION,
    cs_gate_delete.PRIVATE, cs_gate_delete.UNUSED, cs_gate_delete.STUB,
)
#: Not refusals: what became of a keyless wrapper (see `wrapper_inline`).
_WRAPPER_STATUSES = ("complete", "partial")
#: Not refusals either: a sibling implementation deleted with a complete
#: wrapper, a doc comment's reference to it rewritten to plain text, and what
#: the C# residue pass did with what the family left behind. Grouped with
#: the refusals, and told apart from them on rendering.
_WRAPPER_NOTES = ("sibling", "shared", "doc-reference", "residue", "residue-kept", "residue-kept-options", "residue-prose")
#: The ``test_doubles`` kind of an assertion the fold made trivially true and
#: the engine deleted (``piranha_runner.TRIVIAL_ASSERTION``): listed apart
#: from the mock lines, since it neither stubbed nor verified anything.
_TRIVIAL_ASSERTION = "assertion"
#: Test-double removal kinds that are not a mock line.
_NOT_MOCK_LINES = (
    cs_gate_delete.ACTION, cs_gate_delete.CONTROLLER, cs_gate_delete.TEST, cs_gate_delete.REGISTRATION,
    cs_gate_delete.PRIVATE, cs_gate_delete.UNUSED, cs_gate_delete.STUB,
    go_store_defaults.UNSET_DEFAULT, TEST, TEST_CLASS, KEPT_VALUE_TEST, TEST_DEFINITION, SETTER_TEST, SETUP_TEST, REACHED_TEST, DEFAULT_TEST, DEFAULT_TEST_KEPT, SIBLING_TEST, OWN_TEST, EMPTIED_SUITE, PINNED_PARAMETER, PINNED_STUB, TEST_PHASE, TEST_ROWS, REBUILT, FLAG_VALUE_ASSERTION,
    FALSE_TITLE, THEORY_FACT, COUNT_WORD, RENAMED_METHOD, RENAMED_FOR_GATE, GATE_NAMED, DUPLICATE_TEST, FOLDED_TEST,
)


def _by_wrapper(
    findings: tuple[tuple[str, int, str, str, str], ...],
) -> dict[str, tuple[tuple[str, int, str, str, str] | None, list[tuple[str, int, str, str, str]]]]:
    """wrapper label -> (its status row or ``None``, its refusal rows), in order."""
    grouped: dict[str, tuple[tuple | None, list]] = {}
    for finding in findings:
        status, refusals = grouped.get(finding[4], (None, []))
        if finding[2] in _WRAPPER_STATUSES:
            status = finding
        else:
            refusals.append(finding)
        grouped[finding[4]] = (status, refusals)
    return grouped


def without_inlined(
    wrappers: tuple[ConstantWrapper, ...],
    wrapper_findings: tuple[tuple[str, int, str, str, str], ...],
) -> tuple[ConstantWrapper, ...]:
    """``wrappers`` less the members the run inlined (completely or partly).

    Those have their own section, which names every caller still left; the
    "now returns a constant" one would tell the reviewer to fix callers the
    run already fixed. A wrapper that did not qualify is kept: its siblings
    and callers are exactly what that section is for.
    """
    inlined = {
        label
        for label, (status, _) in _by_wrapper(wrapper_findings).items()
        if status is not None
    }
    return tuple(w for w in wrappers if w.member not in inlined)


def _wrapper_lines(findings: tuple[tuple[str, int, str, str, str], ...]) -> list[str]:
    """The body section for keyless wrappers: what was inlined, and what was left."""
    grouped = _by_wrapper(findings)
    inlined = {label: v for label, v in grouped.items() if v[0] is not None}
    lines: list[str] = []
    if inlined:
        partial = sum(1 for status, _ in inlined.values() if status[2] == "partial")
        siblings = any(
            r[2] == "sibling"
            for status, rows in inlined.values()
            if status[2] == "complete"
            for r in rows
        )
        lines += [
            "> **🔁 Wrappers inlined.** Each member below took no key and, with "
            "this flag removed, returns one value. Every call this run could tie "
            "to it was folded to that value, and a member nothing calls any more "
            "was deleted.",
            *(
                [
                    ">",
                    "> A sibling implementation's member is deleted with the wrapper: "
                    "every caller now gets the value the flag serves, whichever "
                    "implementation was bound."
                ]
                if siblings
                else []
            ),
            ">",
        ]
        for label, (status, rows) in list(inlined.items())[:20]:
            path, line = status[0], status[1]
            notes = [r for r in rows if r[2] in _WRAPPER_NOTES]
            refusals = [r for r in rows if r[2] not in _WRAPPER_NOTES]
            if status[2] == "complete":
                lines.append(
                    f"> - {_md_code(label)} ({_md_code(f'{path}:{line}')}) — complete: "
                    "every caller folded, and the member deleted."
                )
                lines += _residue_lines(notes)
                continue
            lines.append(
                f"> - {_md_code(label)} ({_md_code(f'{path}:{line}')}) — partial: kept, "
                "because these were left as they are:"
            )
            lines += [
                f">   - {_md_code(f'{p}:{n}')} ({r})" + (f" {_md_code(_one_line(t))}" if t else "")
                for p, n, r, t, _ in refusals[:20]
            ]
            if len(refusals) > 20:
                lines.append(f">   - ...and {len(refusals) - 20} more")
        if partial:
            lines += [
                ">",
                "> A kept member is left as this run left it: returning the "
                "value the flag serves, or, where it says `not-folded`, still "
                "reading the flag. Check each remaining caller before relying "
                "on the member staying.",
            ]
        lines.append("")
    refused = {
        label: (status, [r for r in rows if r[2] not in _WRAPPER_NOTES])
        for label, (status, rows) in grouped.items()
        if status is None and any(r[2] not in _WRAPPER_NOTES for r in rows)
    }
    if refused:
        lines += [
            "> **ℹ️ Wrappers not inlined.** The read inside each was folded, but "
            "its callers were left, for the reason given:",
            ">",
            *[
                f"> - {_md_code(label)} ({_md_code(f'{r[0][0]}:{r[0][1]}')}) — {r[0][2]}"
                for label, (_, r) in list(refused.items())[:20]
            ],
            "",
        ]
    return lines


def _residue_lines(notes: list[tuple[str, int, str, str, str]]) -> list[str]:
    """A complete wrapper's notes: its siblings, the doc comments rewritten
    to plain text, then what the family left behind, removed or kept, and
    the prose still naming what went."""
    lines: list[str] = []

    def listed(rows: list) -> list[str]:
        out = [f">   - {_md_code(f'{p}:{n}')} — {_one_line(t)}" for p, n, _, t, _ in rows[:20]]
        return out + ([f">   - ...and {len(rows) - 20} more"] if len(rows) > 20 else [])

    siblings = [r for r in notes if r[2] == "sibling"]
    if siblings:
        lines.append(">   Sibling implementations, each deleted with it:")
        lines += listed(siblings)
    shared = [r for r in notes if r[2] == "shared"]
    if shared:
        lines.append(
            ">   Implementations that also serve another interface, left as they are "
            "(they already returned the value that stays):"
        )
        lines += listed(shared)
    documented = [r for r in notes if r[2] == "doc-reference"]
    if documented:
        lines.append(">   Doc comments that referred to it, now plain text (check the prose around each still holds):")
        lines += [f">   - {_md_code(f'{p}:{n}')} — {_md_code(_one_line(t))}" for p, n, _, t, _ in documented]
    removed = [r for r in notes if r[2] == "residue"]
    if removed:
        lines.append(
            ">   What the family left behind, removed with it (a `changed constructor` "
            "can no longer be called with the argument it dropped):"
        )
        lines += listed(removed)
    kept = [r for r in notes if r[2] == "residue-kept"]
    if kept:
        lines.append(
            ">   What the family left behind was kept (the empty interface, the "
            "member-less classes, their registrations and the constructor "
            "parameters taking the interface build as they are), because:"
        )
        lines += [f">   - {_md_code(f'{p}:{n}')} — {_one_line(t)}" for p, n, _, t, _ in kept]
    kept_options = [r for r in notes if r[2] == "residue-kept-options"]
    if kept_options:
        lines.append(
            ">   The options setting the family read was kept (its class property and "
            "configuration keys), because:"
        )
        lines += [f">   - {_md_code(f'{p}:{n}')} — {_one_line(t)}" for p, n, _, t, _ in kept_options]
    prose = [r for r in notes if r[2] == "residue-prose"]
    if prose:
        lines.append(">   Comments and documents still naming a type this deleted (the prose may be stale):")
        lines += listed(prose)
    return lines


def note_wrapper_findings(findings: tuple[tuple[str, int, str, str, str], ...]) -> None:
    """Log what became of each keyless wrapper, one line each.

    WARNING, like the other notes here: a dry run has no pull request body,
    so this is where it shows every caller a real run would leave, and that a
    member the diff deletes went because nothing called it any more.
    """
    for label, (status, rows) in _by_wrapper(findings).items():
        notes = [r for r in rows if r[2] in _WRAPPER_NOTES]
        refusals = [r for r in rows if r[2] not in _WRAPPER_NOTES]
        if status is None and not refusals:
            continue  # notes alone: nothing became of a wrapper to report
        if status is None:
            first = refusals[0]
            logger.warning(
                "%s: not inlined (%s) at %s:%d", label, first[2], first[0], first[1]
            )
        elif status[2] == "complete":
            siblings = [r for r in notes if r[2] == "sibling"]
            documented = [r for r in notes if r[2] == "doc-reference"]
            logger.warning(
                "%s: complete — inlined at its call sites and deleted%s%s",
                label,
                (" (siblings: " + "; ".join(f"{p}:{n} {_one_line(t)}" for p, n, _, t, _ in siblings) + ")")
                if siblings
                else "",
                (" (doc comments now plain text: " + "; ".join(f"{p}:{n}" for p, n, _, _, _ in documented) + ")")
                if documented
                else "",
            )
            removed = [r for r in notes if r[2] == "residue"]
            if removed:
                logger.warning(
                    "%s: residue removed: %s", label,
                    "; ".join(f"{p}:{n} {_one_line(t)}" for p, n, _, t, _ in removed),
                )
            for p, n, _, t, _ in (r for r in notes if r[2] in ("residue-kept", "residue-kept-options")):
                logger.warning("%s: residue kept at %s:%d: %s", label, p, n, _one_line(t))
        else:
            logger.warning(
                "%s: partial — kept; remaining callers: %s",
                label,
                "; ".join(
                    f"{p}:{n} ({r})" + (f" {_one_line(t)}" if t else "")
                    for p, n, r, t, _ in refusals
                ),
            )


def _constant_wrapper_lines(wrappers: tuple[ConstantWrapper, ...]) -> list[str]:
    """The body section for members the fold reduced to a constant.

    Siblings are named with an explicit warning because they are the trap: a
    reviewer who inlines the constant at every caller also overrides whatever
    the sibling returns, and the sibling is usually the local-development or
    test path, where nobody looks until it misbehaves.
    """
    count = len(wrappers)
    noun = "member now returns" if count == 1 else "members now return"
    lines = [
        f"> **⚠️ {count} {noun} a constant, but callers still branch on "
        f"{'it' if count == 1 else 'them'}.** The flag read inside was folded "
        "away, and the calls name no flag key, so the transform cannot follow "
        "them: every check on the result still runs. Remove the checks, and the "
        "member once nothing calls it, by hand:",
        ">",
    ]
    for wrapper in wrappers[:20]:
        value = "true" if wrapper.value else "false"
        lines.append(
            f"> - {_md_code(wrapper.member)} in {_md_code(wrapper.path)} always "
            f"returns `{value}`."
        )
        if wrapper.types:
            lines.append(
                ">   Declared against "
                f"{_and_list([_md_code(t) for t in wrapper.types])}."
            )
        if wrapper.siblings:
            shown = wrapper.siblings[:20]
            lines.append(
                ">   Other implementations, untouched by this PR. Inlining the "
                "constant at a call through the shared type overrides what "
                "these return: "
                + ", ".join(f"{_md_code(name)} in {_md_code(path)}" for name, path in shown)
                + (f", and {len(wrapper.siblings) - len(shown)} more" if len(wrapper.siblings) > len(shown) else "")
                + "."
            )
        if wrapper.callers:
            shown_callers = wrapper.callers[:20]
            lines.append(
                ">   Files that name one of these types and call "
                f"{_md_code('.' + wrapper.member.rsplit('.', 1)[-1])}: "
                + ", ".join(_md_code(path) for path in shown_callers)
                + (f", and {len(wrapper.callers) - len(shown_callers)} more" if len(wrapper.callers) > len(shown_callers) else "")
                + "."
            )
    if count > 20:
        lines.append(f"> - ...and {count - 20} more")
    lines.append("")
    return lines


def _without_userinfo(url: str) -> str:
    """Strip credentials before this URL is written into a pull-request body.

    Thin alias over :func:`flag_cleanup.urls.without_userinfo`, which is shared
    with the API client — see that module for why one home rather than three.
    """
    return without_userinfo(url)


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _md_code(value: str) -> str:
    """Wrap ``value`` in a code span that its own backticks cannot break out of."""
    text = _one_line(value)
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _md_cell(value: str) -> str:
    """Escape a value for a markdown table cell.

    Flag keys come from the API, so a stray ``|`` is a plausible way for a PR
    body to come out mangled. GFM honours ``\\|`` inside code spans too.
    """
    return _one_line(value).replace("|", r"\|")


def note_rewritten_build_output(diff: str) -> tuple[str, ...]:
    """Log the build-output files this run rewrote, and return them.

    The PR body carries the same list, but `--dry-run` opens no PR and prints
    the diff instead — so without this the one mode whose entire purpose is
    previewing what a real run would do is the mode that explains a minified
    hunk least. Mirrors :func:`_warn_on_unprocessed_references`, at INFO
    rather than WARNING: nothing here is wrong, the removal is complete, and
    these files regenerate.
    """
    generated = _rewritten_build_output(diff)
    if generated:
        logger.info(
            "%d rewritten file(s) are build output and your next build "
            "regenerates them from the sources just cleaned: %s",
            len(generated),
            ", ".join(generated),
        )
    return generated


def note_removed_comments(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the comments this run deleted for naming only the flag; the dry
    run's only outlet besides the diff."""
    removed = [(path, text) for path, kind, text in bindings if kind == "removed comment"]
    if removed:
        logger.info(
            "%d comment(s) naming only this flag removed: %s",
            len(removed),
            "; ".join(f"{path}: {text}" for path, text in removed),
        )


def note_deleted_removed_branch_comments(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the comments this run deleted because every sentence of them
    described the branch it removed; the dry run's only outlet besides the
    diff."""
    rows = [
        f"{path}:{text}"
        for path, kind, text in bindings
        if kind == stale_comments.DELETED_REMOVED_BRANCH_KIND
    ]
    if rows:
        logger.info("%d comment(s) describing only the removed branch deleted: %s", len(rows), "; ".join(rows))


def note_reworded_comments(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the comments this run cut down to their remaining sentences; the
    dry run's only outlet besides the diff."""
    rows = []
    for path, kind, text in bindings:
        if kind == comment_sentences.REWORDED_KIND:
            line, before, after = comment_sentences.decode(text)
            rows.append(f"{path}:{line}: {before} -> {after}")
    if rows:
        logger.info("%d comment(s) reworded, the sentences naming this flag cut: %s", len(rows), "; ".join(rows))


def note_call_site_comments(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the comments at calls of a function that lost a read of the flag;
    the dry run's only outlet. Nothing was edited for them."""
    rows = [f"{path}:{text}" for path, kind, text in bindings if kind == call_site_comments.CALL_SITE_KIND]
    if rows:
        logger.info("%d comment(s) at calls of a function that lost a flag read (kept): %s", len(rows), "; ".join(rows))


def note_flag_state_comments(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the comments beside this run's changes that describe a flag's
    state without naming it, those describing the deleted branch first; the
    dry run's only outlet. Nothing was edited for them."""
    for kind, what in (
        (stale_comments.REMOVED_BRANCH_KIND, "describe behaviour this run removed"),
        (stale_comments.KEPT_BRANCH_KIND, "describe the branch this run kept, now unconditional"),
        (stale_comments.FLAG_STATE_KIND, "beside the changes describe a flag's state"),
        (stale_comments.KEPT_DIRECTIVE_KIND, "are tool directives above code this run changed"),
        (stale_comments.KEPT_DIRECTIVE_EMPTY_BLOCK_KIND, "are tool directives kept: deleting them would empty the block"),
    ):
        rows = [f"{path}:{text}" for path, row_kind, text in bindings if row_kind == kind]
        if rows:
            logger.info("%d comment(s) %s (kept): %s", len(rows), what, "; ".join(rows))
    # The type-checker rows are the pull request's warning, and say what
    # happened to each directive: a warning here too.
    for kind, what in (
        (
            stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_KIND,
            "type-checker directive(s) kept over code this run rewrote; run the type checker",
        ),
        (
            stale_comments.KEPT_TYPE_CHECKER_DIRECTIVE_EMPTY_BLOCK_KIND,
            "type-checker directive(s) kept above nothing (deleting them would empty the block); "
            "run the type checker",
        ),
        (
            stale_comments.REMOVED_TYPE_CHECKER_DIRECTIVE_KIND,
            "type-checker directive(s) removed with the declaration it covered, or with a line deleted from "
            "a statement that stays (line before this run); the type error may now appear where the value is "
            "used, or in what is left of the statement",
        ),
        (
            stale_comments.DELETED_TYPE_CHECKER_DIRECTIVE_KIND,
            "type-checker directive(s) removed with the statements below it (line before this run); "
            "deleting them may change the types the code after them sees",
        ),
    ):
        rows = [f"{path}:{text}" for path, row_kind, text in bindings if row_kind == kind]
        if rows:
            logger.warning("%d %s: %s", len(rows), what, "; ".join(rows))


def note_removed_defaults(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the registry entries whose default was the removed branch; the dry
    run's only outlet for the warning :func:`pr_body` carries."""
    defaults = _removed_defaults(bindings)
    if defaults:
        logger.warning(
            "the flag's default was the branch being removed, so tests that never "
            "set it now run the kept branch; run the test suite: %s",
            "; ".join(f"{path}: {_one_line(entry)}" for path, entry in defaults),
        )


def note_untyped_nulls(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the variables :func:`pr_body` lists as left a ``null`` with no type;
    the dry run's only outlet for it besides the diff."""
    untyped = [(path, name) for path, kind, name in bindings if kind == "untyped null"]
    if untyped:
        logger.warning(
            "variables that have lost their type: %s",
            "; ".join(f"{path}: {name} {_untyped_advice(path)}" for path, name in untyped),
        )


def note_enum_entries(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the deleted enum entries and the stored-data warning :func:`pr_body` gives for each;
    the dry run's only outlet for it besides the diff."""
    entries = [text for _, kind, text in bindings if kind == REMOVED_ENUM_ENTRY]
    if not entries:
        return
    logger.info("%d unread enum entr%s deleted: %s", len(entries), "y" if len(entries) == 1 else "ies", ", ".join(entries))
    for _, kind, text in bindings:
        if kind != ENUM_DATA_PATH:
            continue
        entry, _, libraries = text.partition(": ")
        found = f" (found in this repository: {libraries})" if libraries else ""
        logger.warning(
            "check stored and incoming data: data that names %s (JSON, request parameters, "
            "database rows) will no longer decode%s",
            entry,
            found,
        )


def note_key_module_mocks(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log each test that replaces a module the flag's key is declared in or
    its read goes through, the warning :func:`pr_body` gives; the dry run's
    only outlet for it."""
    # Every field is one line (:func:`_key_module_mocks`): a test path or a
    # specifier holding a newline could otherwise start a workflow command.
    for path, module, line, kind in _key_module_mocks(bindings):
        what = (
            "the module this flag's key is declared in"
            if kind == KEY_MODULE_MOCK
            else "a module this flag's read goes through"
        )
        logger.warning(
            "%s (line %s) replaces %s, " + what + "; the test may "
            "behave differently after the removal: check it",
            path,
            line,
            module,
        )


def note_other_flags_tests(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log what :func:`_other_flags_test_lines` says: a dry run's only outlet for it."""
    for path, line, everywhere in _other_flags_tests(bindings):
        said = _OTHER_FLAGS_SETUP if everywhere else _OTHER_FLAGS
        logger.warning("%s (line %s): %s: run %s", path, line, said, "the tests" if everywhere else "it")


def note_stored_attributes(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log what :func:`_stored_attribute_lines` says: a dry run's only outlet for it."""
    module = python_stored_attributes
    for kind, what in (
        (module.STORED_KIND, "partial removal: %d attribute(s) that store the flag are kept, now with the literal: %s"),
        (module.USE_KIND, "%d file(s) name a kept attribute that stores the flag, and are left as they are: %s"),
        (module.TEST_KIND, "%d file(s) of test code name the flag; they, and tests using their fixtures, may now fail: run them: %s"),
        (module.REACH_KIND, "%d other test file(s) use the module the flag is read through: %s"),
        (module.OWN_TESTS_KIND, "%d test file(s) of a trusted accessor are kept as written; run them before merging: %s"),
    ):
        if rows := _stored_attribute_rows(bindings, kind):
            logger.warning(
                what, len(rows), "; ".join(f"{path}{': ' if text else ''}{_one_line(text)}" for path, text in rows)
            )


def note_renamed_tests(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log the test titles this run rewrote; the dry run's only outlet besides
    the diff."""
    renamed = _renamed_tests(bindings)
    if renamed:
        logger.info(
            "%d test title(s) naming this flag's kept branch rewritten: %s",
            len(renamed),
            "; ".join(f"{path}: {_one_line(old)} -> {_one_line(new)}" for path, old, new in renamed),
        )


def note_off_branch_tests(bindings: tuple[tuple[str, str, str], ...]) -> None:
    """Log each kept test whose title may describe the removed branch: the
    pull request names the first few only."""
    rows = [(path, text) for path, kind, text in bindings if kind == OFF_BRANCH_TEST]
    if rows:
        logger.info(
            "%d kept test(s) may describe the removed branch: %s",
            len(rows),
            "; ".join(f"{path}: {_one_line(title)}" for path, title in rows),
        )


def note_removed_entries(entries: tuple[tuple[str, str], ...]) -> None:
    """Log the flag-keyed entries this run deleted; the dry run's only outlet.

    Each entry's text is flattened through :func:`_one_line`, as
    :func:`pr_body` already does for the same values: a deleted entry is
    routinely multi-line (`'k': {\n  default: false,\n},`), and a newline
    inside one item of a `; `-joined list turns a single log record into what
    reads as several unattributed ones in the workflow log.
    """
    if entries:
        logger.info(
            "%d flag-keyed entr%s removed (registry lines, override properties, "
            "type members): %s",
            len(entries),
            "y" if len(entries) == 1 else "ies",
            "; ".join(f"{path}: {_one_line(text)}" for path, text in entries),
        )


def note_family_doubles(test_doubles: tuple[tuple[str, str, str], ...]) -> None:
    """Log the tests deleted with a sibling implementation, the parts of
    tests run with a fake at the removed value, and the test helper
    parameters pins removed.

    WARNING, like :func:`note_wrapper_findings`: a dry run has no pull request
    body, and each is a change to the customer's test code the diff shows only
    as lines gone.
    """
    sibling_tests = [(p, t) for p, kind, t in test_doubles if kind == SIBLING_TEST]
    own_tests = [(p, t) for p, kind, t in test_doubles if kind == OWN_TEST]
    emptied_suites = [(p, t) for p, kind, t in test_doubles if kind == EMPTIED_SUITE]
    pinned = [(p, t) for p, kind, t in test_doubles if kind == PINNED_PARAMETER]
    pinned_stubs = [(p, t) for p, kind, t in test_doubles if kind == PINNED_STUB]
    phases = [(p, t) for p, kind, t in test_doubles if kind == TEST_PHASE]
    rows = [(p, t) for p, kind, t in test_doubles if kind == TEST_ROWS]
    rebuilt = [(p, t) for p, kind, t in test_doubles if kind == REBUILT]
    false_titles = [(p, t) for p, kind, t in test_doubles if kind == FALSE_TITLE]
    facts = [(p, t) for p, kind, t in test_doubles if kind == THEORY_FACT]
    counts = [(p, t) for p, kind, t in test_doubles if kind == COUNT_WORD]
    renamed = [(p, t) for p, kind, t in test_doubles if kind in (RENAMED_METHOD, RENAMED_FOR_GATE)]
    gate_named = [(p, t) for p, kind, t in test_doubles if kind == GATE_NAMED]
    duplicates = [(p, t) for p, kind, t in test_doubles if kind == DUPLICATE_TEST]
    folded = [(p, t) for p, kind, t in test_doubles if kind == FOLDED_TEST]
    unset_default = [p for p, kind, _ in test_doubles if kind == go_store_defaults.UNSET_DEFAULT]
    if unset_default:
        logger.warning(
            "%d test package%s may build the in-memory flag store without setting this flag, "
            "and so read its unset answer `false`, which was the removed value: tests there "
            "may now fail; check them before merging: %s",
            len(unset_default),
            "" if len(unset_default) == 1 else "s",
            ", ".join(unset_default[:20]) + (f" and {len(unset_default) - 20} more" if len(unset_default) > 20 else ""),
        )
    if folded:
        logger.warning(
            "%d cut-down test%s folded into a sibling: %s",
            len(folded),
            "" if len(folded) == 1 else "s",
            "; ".join(f"{p}: {' -> '.join(t.split(chr(10))[:2])}" for p, t in folded),
        )
    if duplicates:
        logger.warning(
            "%d kept test%s cut down to what a sibling test also does: %s",
            len(duplicates),
            "" if len(duplicates) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in duplicates),
        )
    if false_titles:
        logger.warning(
            "%d test%s cut to the kept value still named for the removed one: %s",
            len(false_titles),
            "" if len(false_titles) == 1 else "s",
            "; ".join(f"{p}: {t}" for p, t in false_titles),
        )
    if facts:
        logger.warning(
            "%d [Theory] test%s left with one row rewritten as [Fact]: %s",
            len(facts),
            "" if len(facts) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in facts),
        )
    if counts:
        logger.warning(
            "%d doc comment%s on edited members count gates: %s",
            len(counts),
            "" if len(counts) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in counts),
        )
    if renamed:
        logger.warning(
            "%d kept test%s renamed for the removed gate: %s",
            len(renamed),
            "" if len(renamed) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t.replace(chr(10), ' -> '))}" for p, t in renamed),
        )
    if gate_named:
        logger.warning(
            "%d kept test%s still named for the removed gate's state: %s",
            len(gate_named),
            "" if len(gate_named) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in gate_named),
        )
    if rebuilt:
        logger.warning(
            "%d test%s now run%s with the kept value through a test helper; review: %s",
            len(rebuilt),
            "" if len(rebuilt) == 1 else "s",
            "s" if len(rebuilt) == 1 else "",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in rebuilt),
        )
    if rows:
        logger.warning(
            "%d parameterised test%s lost rows of the removed value: %s",
            len(rows),
            "" if len(rows) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in rows),
        )
    if phases:
        logger.warning(
            "%d test phase%s deleted, each run with a fake at the removed value: %s",
            len(phases),
            "" if len(phases) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in phases),
        )
    if sibling_tests:
        logger.warning(
            "%d test%s deleted with a sibling implementation: %s",
            len(sibling_tests),
            "" if len(sibling_tests) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in sibling_tests),
        )
    if emptied_suites:
        logger.warning(
            "%d test suite%s left with no test deleted: %s",
            len(emptied_suites),
            "" if len(emptied_suites) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in emptied_suites),
        )
    if own_tests:
        logger.warning(
            "%d test%s deleted with the wrapper it tested: %s",
            len(own_tests),
            "" if len(own_tests) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in own_tests),
        )
    if pinned_stubs:
        logger.warning(
            "%d stub%s of the read kept answering the kept value, since a read of the flag survives: %s",
            len(pinned_stubs),
            "" if len(pinned_stubs) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in pinned_stubs),
        )
    if pinned:
        logger.warning(
            "%d test helper parameter%s removed: %s",
            len(pinned),
            "" if len(pinned) == 1 else "s",
            "; ".join(f"{p}: {_one_line(t)}" for p, t in pinned),
        )


def note_deleted_tests(deleted_tests: tuple[tuple[str, str], ...]) -> None:
    """Log the tests this run deleted because they test the removed branch.

    WARNING, like :func:`note_declined_entries`: the deletion was chosen from a
    test's title and what it asserts, and a reviewer should confirm each one.
    """
    if deleted_tests:
        count = ts_title_state.count_of(deleted_tests)
        logger.warning(
            "%d test%s deleted or cut because %s title and assertions say %s the "
            "branch this removal deletes — check %s: %s",
            count,
            " was" if count == 1 else "s were",
            "its" if count == 1 else "their",
            "it tests" if count == 1 else "they test",
            "it" if count == 1 else "them",
            "; ".join(f"{path}: {_one_line(title)}" for path, title in deleted_tests),
        )


def note_kept(kept: tuple[tuple[str, str], ...]) -> None:
    """Log what the transform deliberately left in place, and why."""
    if kept:
        logger.warning(
            "%d thing%s deliberately left in place, because the removal would not "
            "build without %s: %s",
            len(kept),
            " was" if len(kept) == 1 else "s were",
            "it" if len(kept) == 1 else "them",
            "; ".join(f"{path}: {_one_line(reason)}" for path, reason in kept),
        )


#: Findings made at an enum entry's own declaration: a profile judged the
#: file, so the residue scan's generic enum paragraph would say it twice.
_DECLARATION_SITE = (KEPT, LEFT, LEFT_COMPETING, ENUM_UNPROVEN)

#: Why an entry was left in place, as one clause after its name.
_LEFT_BECAUSE = {
    LEFT: "the places listed above may still need it.",
    LEFT_COMPETING: (
        "another declaration with the same name exists, so no read through it "
        "was resolved. Those reads still evaluate the flag and are not listed: "
        "find them by hand."
    ),
}


def unjudged_enum_held(
    enum_findings: tuple[tuple[str, int, str, str], ...],
    enum_held: tuple[tuple[str, str], ...],
) -> list[tuple[str, str]]:
    """The ``enum_held`` files no declaration-site finding already explains.

    Compared as whole paths: both are spelled under their configured directory
    (see ``orchestrate._run_plan``), and a suffix match would let a kept
    ``src/flags.ts`` in one directory hide another directory's.
    """
    judged = {os.path.abspath(f[0]) for f in enum_findings if f[2] in _DECLARATION_SITE}
    return [(path, text) for path, text in enum_held if os.path.abspath(path) not in judged]


def unknown_module_lines(rows) -> list[str]:
    """What to do about the ``unknown-module`` rows of a list, if any."""
    if not any(row[2] == "unknown-module" for row in rows):
        return []
    return [
        "> The `unknown-module` rows take a whole module this run cannot place, so it may be the file "
        "that declares the key, and the code there may change the key. If the name is an alias, "
        "write it down where the run reads it: under `paths` in a `tsconfig.json` or "
        "`jsconfig.json`, or under `imports` in `package.json`. If it is a package, declare it "
        "in `package.json`. For a name built at run time, import what is needed by name instead "
        "of the whole module, or load it by one plain string.",
        "",
    ]


def _enum_lines(
    enum_findings: tuple[tuple[str, int, str, str], ...],
    enum_held: tuple[tuple[str, str], ...],
) -> list[str]:
    """The pull request's paragraphs about enum entries holding the key."""
    kept = [f for f in enum_findings if f[2] == KEPT]
    left = [f for f in enum_findings if f[2] in _LEFT_BECAUSE]
    dynamic = [f for f in enum_findings if f[2] == ENUM_DYNAMIC]
    competing = [f for f in enum_findings if f[2] == NAME_NOT_UNIQUE]
    refused = [
        f
        for f in enum_findings
        if f[2] not in (KEPT, ENUM_DYNAMIC, NAME_NOT_UNIQUE, TEST_OVERRIDE, TEST_OVERRIDE_DROPPED, *_LEFT_BECAUSE)
    ]
    overrides = list(dict.fromkeys(f for f in enum_findings if f[2] == TEST_OVERRIDE))
    dropped = list(dict.fromkeys(f for f in enum_findings if f[2] == TEST_OVERRIDE_DROPPED))
    held = unjudged_enum_held(enum_findings, enum_held)
    lines: list[str] = []

    def listed(rows):
        rows = list(rows)
        return [
            *rows[:20],
            *([f"> - ...and {len(rows) - 20} more"] if len(rows) > 20 else []),
            "",
        ]

    if refused:
        # Not told apart: a row may be a read or only keep the entry. Nor is the list
        # complete: a read through an entry that was not proven has no row.
        one = len(refused) == 1
        lines += [
            "> **⚠️ The enum entry or class attribute stays.** "
            + (
                "1 place uses the enum or class as a whole, loads a file this run can't name, or could "
                "not be resolved. It may still read this flag, and so may a place that is not listed. "
                if one else
                f"{len(refused)} places use the enum or class as a whole, load a file this run can't name, or "
                "could not be resolved. Some may still read this flag, and so may a place that is not listed. "
            )
            + "Before you archive the flag, check each place listed, search for the entry's name, and "
            "rewrite every read of the flag. Then delete the entry by hand:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')} — `{reason}`"
                + (f" — {_md_code(text)}" if text else "")
                for path, line, reason, text in refused
            ),
        ]
        lines += unknown_module_lines(refused)
    if overrides:
        lines += [
            f"> **⚠️ {len(overrides)} test override(s) of this flag's provider were left as "
            "they are.** Such a test may fail, or set a value nothing reads any more. Each line "
            "names the override and the value it sets:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')} — {_md_code(call)} sets {_md_code(value)}"
                for path, line, _reason, text in overrides
                for call, _, value in [text.partition("\n")]
            ),
        ]
    if dropped:
        noun = "test override" if len(dropped) == 1 else "test overrides"
        lines += [
            f"> **ℹ️ {len(dropped)} {noun} of this flag's provider dropped.** Each set the value "
            "this pull request keeps, and no code reads the flag through that provider any more. "
            "Each line gives the place before this change:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')} — {_md_code(call)} set {_md_code(value)}"
                for path, line, _reason, text in dropped
                for call, _, value in [text.partition("\n")]
            ),
        ]
    if competing:
        noun = "declaration" if len(competing) == 1 else "declarations"
        lines += [
            f"> **ℹ️ The enum entry holding this flag's key has {len(competing)} "
            f"competing {noun}**, so no read through it was touched. The same name "
            "is declared more than once (in another source set, build variant or "
            "module, or in the other JVM language), or another declaration can "
            "stand in for its enum, and which one a reader gets is decided by the "
            "build, not by anything in the source. That is usually deliberate. "
            "Check every variant before removing the entry:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')}" + (f" — {_md_code(text)}" if text else "")
                for path, line, _reason, text in competing
            ),
        ]
    if left:
        lines += [
            f"> **ℹ️ {len(left)} enum entr{'y' if len(left) == 1 else 'ies'} holding "
            "this flag's key "
            f"{'was' if len(left) == 1 else 'were'} left in place for you to delete:**",
            ">",
            *listed(
                f"> - {_md_code(text)} ({_md_code(f'{path}:{line}')}) was left in "
                f"place; {_LEFT_BECAUSE[reason]}"
                for path, line, reason, text in left
            ),
        ]
    if dynamic:
        lines += [
            f"> **⚠️ The enum holding this flag's key is used dynamically in "
            f"{len(dynamic)} place(s)** (`values()`, `entries`, `valueOf`, `cases()`, "
            "`from()`, a class literal, or the enum object itself). A use like this can reach the "
            "entry without naming it, so the flag may still be evaluated there. "
            "Check each one before archiving the flag:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}"
                for path, line, _reason, text in dynamic
            ),
        ]
    if kept:
        lines += [
            f"> **ℹ️ {len(kept)} enum entr{'y' if len(kept) == 1 else 'ies'} holding "
            f"this flag's key {'was' if len(kept) == 1 else 'were'} left in place, "
            f"and no read through {'it' if len(kept) == 1 else 'them'} that this "
            "run could find remains.** Removing an enum entry can change stored "
            "values, lookups by name or value and iteration over the enum, none "
            "of which a build catches. Delete each one once nothing depends on it:",
            ">",
            *listed(
                f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}"
                for path, line, _reason, text in kept
            ),
        ]
    if held:
        lines += [
            f"> **ℹ️ {len(held)} file(s) still hold this flag's key in an enum "
            "entry, and this run resolved no read through it.** Enum-held keys "
            "are resolved only in Dart, Java, Kotlin, PHP, Python, Swift and TypeScript, and only through "
            "the forms the README lists. For each one, resolve the reads through "
            "it by hand; delete the entry only once nothing depends on it, since "
            "removing an enum entry can change stored values, lookups by name "
            "or value and iteration over the enum:",
            ">",
            *listed(f"> - {_md_code(path)} — {_md_code(text)}" for path, text in held),
        ]
    return lines


def split_competing(
    unresolved: tuple[tuple[str, int, str, str], ...],
) -> tuple[
    tuple[tuple[str, int, str, str], ...], tuple[tuple[str, int, str, str], ...]
]:
    """``unresolved`` as (competing declarations, every other refusal but the
    route gates: :func:`route_gate_lines`).

    A competing declaration is a build variant or a second module, not a
    reference anyone has to rewrite, so it is reported apart.
    """
    competing = tuple(u for u in unresolved if u[2] == NAME_NOT_UNIQUE)
    return competing, tuple(u for u in unresolved if u[2] not in (NAME_NOT_UNIQUE, *_ROUTE_GATES))


_ROUTE_GATES = (ROUTE_GATE, ROUTE_GATE_UNREAD)


def route_gate_lines(unresolved: tuple[tuple[str, int, str, str], ...]) -> list[str]:
    """The pull request's paragraph about a route middleware naming the flag
    that stays."""
    lines: list[str] = []
    unread = [u for u in unresolved if u[2] == ROUTE_GATE_UNREAD]
    if unread:
        lines = [
            "> **⚠️ Route middleware this run can't read may still ask for this "
            "feature.** So the class that defines it was kept. If none of these "
            "lines asks for it, delete the class before you archive the flag:",
            ">",
            *[f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}" for path, line, _reason, text in unread[:20]],
            *([f"> - ...and {len(unread) - 20} more"] if len(unread) > 20 else []),
            "",
        ]
    gates = [u for u in unresolved if u[2] == ROUTE_GATE]
    if not gates:
        return lines
    count = len(gates)
    noun, verb = ("route gate", "names") if count == 1 else ("route gates", "name")
    return [
        f"> **⚠️ {count} {noun} still {verb} this flag.** Laravel Pennant's "
        "`EnsureFeaturesAreActive` keeps asking for it there. A class that defines "
        "the feature stays with it. Before you archive the flag, decide each one: "
        "take the middleware off, or delete the routes behind it:",
        ">",
        *[f"> - {_md_code(f'{path}:{line}')} — {_md_code(text)}" for path, line, _reason, text in gates[:20]],
        *([f"> - ...and {count - 20} more"] if count > 20 else []),
        "",
        *lines,
    ]


def note_enum_findings(
    enum_findings: tuple[tuple[str, int, str, str], ...],
    enum_held: tuple[tuple[str, str], ...] = (),
) -> None:
    """Log what the run found about enum entries, so a dry run shows it too."""
    overrides = list(dict.fromkeys(f for f in enum_findings if f[2] == TEST_OVERRIDE))
    if overrides:
        logger.warning(
            "%d test override%s of this flag's provider left as %s: %s",
            len(overrides),
            "" if len(overrides) == 1 else "s",
            "it is" if len(overrides) == 1 else "they are",
            "; ".join(f"{path}:{line} {_one_line(text)}" for path, line, _reason, text in overrides),
        )
    dropped = list(dict.fromkeys(f for f in enum_findings if f[2] == TEST_OVERRIDE_DROPPED))
    if dropped:
        logger.info(
            "%d test override(s) of this flag's provider dropped: %s",
            len(dropped),
            "; ".join(f"{path}:{line} {_one_line(text)}" for path, line, _reason, text in dropped),
        )
    issues = [
        f for f in enum_findings if f[2] not in (KEPT, TEST_OVERRIDE, TEST_OVERRIDE_DROPPED, *_LEFT_BECAUSE)
    ]
    if issues:
        logger.warning(
            "%d finding%s about enum entries holding the flag's key: %s",
            len(issues),
            "" if len(issues) == 1 else "s",
            "; ".join(
                f"{path}:{line} ({reason})" + (f" {_one_line(text)}" if text else "")
                for path, line, reason, text in issues
            ),
        )
    left = [f for f in enum_findings if f[2] in _LEFT_BECAUSE]
    if left:
        logger.warning(
            "%s",
            "; ".join(
                f"{text} ({path}:{line}) was left in place; {_LEFT_BECAUSE[reason].rstrip('.')}"
                for path, line, reason, text in left
            ),
        )
    kept = [f for f in enum_findings if f[2] == KEPT]
    if kept:
        logger.warning(
            "%d enum entr%s left in place, and no read through %s that this run "
            "could find remains: %s",
            len(kept),
            "y was" if len(kept) == 1 else "ies were",
            "it" if len(kept) == 1 else "them",
            "; ".join(f"{text} ({path}:{line})" for path, line, _reason, text in kept),
        )
    held = unjudged_enum_held(enum_findings, enum_held)
    if held:
        logger.warning(
            "%d file(s) still hold the flag's key in an enum entry, and this run "
            "resolved no read through it; resolve the reads by hand, and delete "
            "the entry only once nothing depends on it: %s",
            len(held),
            "; ".join(f"{path} ({_one_line(text)})" for path, text in held),
        )


def note_unresolved_references(unresolved: tuple[tuple[str, int, str, str], ...]) -> None:
    """Log the key-constant references this run could not prove.

    WARNING, like :func:`note_declined_entries`: a kept declaration is not in
    the diff, so without this a dry run could not show why it stayed.
    """
    gates = [u for u in unresolved if u[2] == ROUTE_GATE]
    if gates:
        logger.warning(
            "%d route gate(s) still name the flag: %s",
            len(gates),
            "; ".join(f"{path}:{line} {_one_line(text)}" for path, line, _reason, text in gates),
        )
    unread = [u for u in unresolved if u[2] == ROUTE_GATE_UNREAD]
    if unread:
        logger.warning(
            "the feature class was kept: route middleware this run can't read may still ask for this feature: %s",
            "; ".join(f"{path}:{line} {_one_line(text)}" for path, line, _reason, text in unread),
        )
    unresolved = tuple(u for u in unresolved if u[2] not in _ROUTE_GATES)
    if unresolved:
        logger.warning(
            "%d reference%s to the flag's key constant could not be resolved, so "
            "its declaration is kept: %s",
            len(unresolved),
            "" if len(unresolved) == 1 else "s",
            "; ".join(
                f"{path}:{line} ({reason})" + (f" {_one_line(text)}" if text else "")
                for path, line, reason, text in unresolved
            ),
        )


def note_declined_entries(declined: tuple[tuple[str, str], ...]) -> None:
    """Log the flag-keyed entries this run DECLINED to delete.

    The mirror of :func:`note_removed_entries`, and needed for a reason that
    one does not have: an entry the rules deleted is in the diff, so the dry
    run would show it even with no log line, while an entry they declined is
    in neither the diff nor the engine's summaries. Without this, a `--dry-run`
    preview of a file the tool deliberately left alone is indistinguishable
    from one it never looked at.

    WARNING rather than INFO, unlike its counterpart. This is the one outcome
    here that asks the reviewer to do something — read the enclosing test and
    decide whether it is still about anything — where a removed entry is a
    thing already done.
    """
    if declined:
        logger.warning(
            "%d flag-keyed entr%s left in place because %s value is the branch "
            "this removal deletes — the enclosing code may be exercising "
            "behaviour that no longer exists, so check %s by hand: %s",
            len(declined),
            "y was" if len(declined) == 1 else "ies were",
            "its" if len(declined) == 1 else "their",
            "it" if len(declined) == 1 else "them",
            "; ".join(f"{path}: {_one_line(text)}" for path, text in declined),
        )
