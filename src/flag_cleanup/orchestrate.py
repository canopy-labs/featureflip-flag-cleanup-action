"""The run loop: fetch removal candidates, run Piranha per flag, open one PR each.

Runs inside the CUSTOMER's CI. Every configured directory is preflighted once
(inside a git work tree, no uncommitted changes) before anything is written.
Then for every candidate this module fans the flag out across each configured
directory/language, collects Piranha's diff, and ALWAYS undoes the transform —
success, no match, or a caught refusal (:class:`PiranhaTransformError` /
:class:`UnsafeRewriteError`) — before moving to the next candidate.

That undo is the safety-critical operation in the whole tool, so it is
**verified, not assumed**: the files Piranha could rewrite are snapshotted
before it runs, ``git checkout`` is the coarse net, and the snapshot then
restores anything git missed (untracked/gitignored source is the ordinary
case) and re-reads every file to prove it matches. A reset that cannot be
proved raises and aborts the run — one flag's deletions reaching another
flag's pull request is the worst outcome this tool has.

Two things a naive "diff is non-empty -> flag fully removed" story would hide
are surfaced explicitly instead of swallowed:

* a REFUSED transform — the engine aborting (``PiranhaTransformError``) or
  Gate 1 rejecting a rewrite (``UnsafeRewriteError``) — abandons the flag
  entirely, under its own ``action_taken`` (``engine-error`` /
  ``unsafe-rewrite``) and never as ``no-changes``. Refusing is the safe
  answer; refusing *quietly* is not, because "this repository has nothing to
  clean up" and "I declined to clean it up" are opposite facts that the
  customer reads off the same line. Both make the run exit non-zero;
* the refusal is flag-wide, not per (directory x language): ``run_piranha``'s
  all-or-nothing rollback covers ONE invocation, so the loop below is what
  makes it cover the flag. Without that, a repository whose ``.ts`` rewrite
  was refused and whose ``.tsx`` rewrite succeeded would get a pull request
  claiming to remove the flag while half of it stayed behind;
* any reference to the flag key still in the tree AFTER the rewrite is both
  logged and written into the PR body, so a customer is never misled into
  thinking the flag was fully removed. The scan asks the question the customer
  is actually asking — "does this repository still mention the key?" — over
  every source extension the tool knows, not only the ones the configured
  languages leave out, because an extension being configured is not evidence
  that the engine had anything to say about a given occurrence of the key.

With ``config.dry_run`` set, that is all that happens: diffs are computed and
returned, and nothing is written to GitHub. A dry run that has a token still
READS — the same idempotency lookup a real run makes — so a flag a real run
would report as already handled is not previewed as a pull request it would
never open. Otherwise each flag with a non-empty
diff also gets a branch, a commit and a pull request — **draft** when the flag
is merely ``Stale``, ready for review when it is ``Dead``. Three properties
that path is built around:

* **Idempotent.** ``github_ops.already_handled_pull_request`` runs BEFORE
  Piranha, so a flag already proposed costs nothing and can never get a
  second PR — and, when what it finds is still an OPEN pull request, that
  flag's ``FlagResult`` still carries its URL, so the reporter below can link
  it again even though this run did not open it.
* **One flag per PR.** Branch/commit/push happen while that flag's edits (and
  only that flag's) are on disk, inside the same window that the unconditional
  reset closes.
* **Per-flag failure isolation.** Anything that goes wrong for one flag —
  a rejected push, a 403 from the API, an unrepresentable key — is logged,
  recorded on that flag's :class:`FlagResult`, and the run continues with the
  next candidate, leaving the checkout on its original ref with no stray
  branch. The one deliberate exception is a failure to restore that ref, which
  aborts the run: continuing would build every later PR on top of this flag's
  commit.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Protocol

import httpx

from flag_cleanup import cs_mention_sinks, diff_fold, git_ops, github_ops, go_key_slots, go_scope, go_setters, inert_calls, inert_load, jvm_entry_accessors, key_proof, mock_stubs, nesting, rule_synthesis, prerequisite_hold, python_declared_key, python_key_reach, report_paths, python_stored_attributes, removed_refusals, ruby_owner_reach, source_index, ts_flag_maps, ts_key_names, trusted_accessors, trusted_loggers, trusted_sources, ts_isolation, ts_key_calls, ts_key_mocks, ts_trusted_reads, ts_workspace, wildcard_stubs, wrapper_csharp, wrapper_python
from flag_cleanup.constant_wrappers import (
    ConstantWrapper,
    find_constant_wrappers,
    note_constant_wrappers,
)
from flag_cleanup.client import (
    Candidate,
    FeatureflipApiError,
    FeatureflipClient,
    OrganizationReadOnlyError,
    RemovalPrPermissionError,
)
from flag_cleanup.config import PLATFORM_KEY_RE, Config, reads_as_negative
from flag_cleanup.forge import (
    Forge,
    ForgeApiError,
    ForgeAuthError,
    ForgeConfigError,
    HandledPullRequest,
    OpenPullRequest,
)
from flag_cleanup.github_ops import (
    GitHubApi,
    GitHubEnv,
    UnsafeFlagKeyError,
)
from flag_cleanup.run_context import resolve_forge
from flag_cleanup import ts_table_keys
from flag_cleanup.piranha_runner import (
    file_diff,
    _direct_key_holders,
    _file_bindings,
    key_holders_among,
    KNOWN_EXTENSIONS,
    PiranhaTransformError,
    TABLE_HOLD_PREFIX,
    TransformOutcome,
    UnsafeRewriteError,
    deferring_late_checks,
    refuse_late_checks,
    UnsupportedFlagKeyError,
    candidate_files,
    checkout_root,
    ensure_supported_code_key,
    ensure_supported_key,
    accessor_mentions,
    key_constant_names,
    plan_reads,
    plan_registry_default,
    transform_flag,
    source_files,
)
from flag_cleanup.pr_content import (
    _GENERATED_DIRS,
    commit_message,
    deleted_files,
    is_dead,
    note_declined_entries,
    note_enum_findings,
    note_unresolved_references,
    note_family_doubles,
    note_wrapper_findings,
    without_inlined,
    note_deleted_tests,
    note_kept,
    note_deleted_removed_branch_comments,
    note_flag_state_comments,
    note_removed_comments,
    note_call_site_comments,
    note_reworded_comments,
    note_removed_entries,
    note_removed_defaults,
    note_off_branch_tests,
    note_renamed_tests,
    note_untyped_nulls,
    note_enum_entries,
    note_key_module_mocks,
    note_other_flags_tests,
    note_stored_attributes,
    note_rewritten_build_output,
    pr_body,
    pr_title,
)
from flag_cleanup.residue import Residue, classify as classify_residue, live_references

logger = logging.getLogger(__name__)

#: The two ways the transform can REFUSE rather than find nothing. Both are
#: caught in one place and both abandon the whole flag — see
#: :func:`piranha_transform`.
TransformRefusal = PiranhaTransformError | UnsafeRewriteError

# Mirrors piranha_runner._SKIP_DIRS: never scan a vendored dependency tree.
_SKIP_DIRS = frozenset({".git", "node_modules"})

_RECOGNIZED_STATUSES = frozenset({"dead", "stale"})

#: Attribute stamped onto an exception that aborts :func:`run`, carrying the
#: results of the candidates that DID complete. An abort is rare and always
#: serious, but the flags already proposed are real work whose outcome the
#: customer still needs — throwing it away turns one bad flag into a run with
#: no report at all.
PARTIAL_RESULTS_ATTR = "partial_results"

#: Attribute stamped onto an aborting exception carrying the :class:`FlagResult`
#: of the candidate that was *being processed* when it aborted. That candidate
#: never returns a result the normal way, so without this the flag the run
#: actually died on is the one flag missing from the report.
ABORTING_RESULT_ATTR = "aborting_result"

#: Attribute stamped onto any exception that escapes :func:`run` AFTER the
#: preflight passed — i.e. once candidates could have been modified.
#:
#: It exists because the same exception TYPE means opposite things on either
#: side of that line. :class:`~flag_cleanup.git_ops.PreflightError` raised by
#: :func:`preflight` means "the run never started"; raised mid-run by
#: ``git_ops.work_dir`` (a configured directory that vanished under us) it means
#: "some flags already have pull requests". Keying the exit code off the type
#: alone reported the second case as exit 2 — documented as *nothing was
#: modified* — and skipped the partial report, so a customer whose fourth flag
#: hit a vanished directory saw no per-flag lines and no record of the three
#: pull requests that had just been opened for them.
RUN_STARTED_ATTR = "run_started"


class _Client(Protocol):
    """Structural type for the ``client`` parameter of :func:`run`.

    Matches :class:`~flag_cleanup.client.FeatureflipClient` — a plain stub is
    enough in tests, no need to subclass or monkeypatch httpx.
    """

    def removal_candidates(
        self, org: str, project: str, staleness: str
    ) -> Iterable[Candidate]: ...

    def flag_keys(self, org: str, project: str) -> Iterable[str]: ...

    def set_removal_pr(self, org: str, project: str, key: str, url: str) -> None: ...


@dataclass(frozen=True, slots=True)
class FlagResult:
    """The outcome of processing one removal candidate.

    ``action_taken`` is one of:

    * ``"ignored"`` — the key was in ``config.ignore``; Piranha never ran.
    * ``"not-selected"`` — ``config.flags`` names an allowlist and this key
      was not on it; Piranha never ran.
    * ``"blocked"`` — live flags still list this one as a prerequisite
      (``blocked_by`` names them), so removing it now is out of order; the
      engine never ran. When a removal pull request for it is already open,
      it was put on hold and ``pr_url`` names it. When one was already merged
      or closed, ``prior_removal`` says which: such a flag is never proposed
      again, so the report must not promise that it will be. Reachable in a
      dry run too, which looks the pull request up but never holds it.
    * ``"engine-error"`` — the engine aborted (it could read none of the
      files, or rejected its own rewrite of one); ``diff`` is empty, but this is a REFUSAL, not a no-match.
    * ``"unsafe-rewrite"`` — Gate 1 refused the rewrite of at least one file
      and it was rolled back, taking the whole flag's transform with it;
      ``refused_files`` names the file(s). Also a refusal, and the one most
      likely to repeat on every future run until a human changes that file.
    * ``"dry-run"`` — Piranha ran to completion; ``diff`` may still be empty
      if nothing matched.
    * ``"already-handled"`` — the branch or a prior PR (open **or** closed)
      already exists on the remote; nothing was run, nothing was opened.
      ``prior_removal`` says which, when it was not an open pull request.
      ``pr_url`` names that pull request when it is still OPEN — found up
      front by this run's own idempotency check, not opened by this run —
      so the reporter below can (re-)link it in Featureflip. A CLOSED pull
      request, or a branch with no pull request at all, leaves ``pr_url``
      empty: the former is the customer's "no thanks" and must never be
      reported as if it were ready.
    * ``"duplicate"`` — the same key appeared earlier in THIS run and was
      already dealt with; nothing was run, nothing was opened.
    * ``"unsafe-key"`` — the key cannot be represented as a git branch name,
      or cannot be substituted into the rewrite rules safely.
    * ``"no-changes"`` — Piranha found nothing to rewrite; no branch, no PR.
    * ``"pr-opened"`` — a PR was opened; ``pr_url`` is set.
    * ``"failed"`` — this flag errored (push rejected, API refused, ...); the
      run continued with the next candidate.

    A dry run produces only ``dry-run``, ``ignored``, ``not-selected``,
    ``unsafe-key``, ``duplicate``, ``blocked``, ``already-handled``,
    ``engine-error`` and ``unsafe-rewrite`` — everything that WRITES to
    GitHub is unreachable, but every refusal is reachable and is reported identically in both modes, and
    so is ``already-handled`` whenever the dry run has a token to ask with.
    That symmetry is the point of dry-run: a flag a real run would refuse, or
    would skip, must be visible in the dry run that preceded it. Without a
    token a dry run cannot know, and logs that it did not ask.

    ``diff`` is what the transform COMPUTED, not a claim that it survived:
    ``failed`` carries the diff it would have proposed, because the failure
    (a rejected push, a refused API call) happened after the rewrite and
    knowing what was computed is diagnostic. That is the opposite rule to
    ``unprocessed_files`` below, and the difference is the point — a diff
    describes work, while ``unprocessed_files`` describes the repository, and
    only the second one can be a lie once the transform is rolled back.

    ``unprocessed_files`` lists files that still mention the key once the
    rewrite is on disk — an uncovered extension, a file the engine could not
    parse, or (most often) a mention no rule can match, such as a registry
    entry or a test stub. It is on the result (not merely logged) because it is
    the one caveat that changes what the diff *means*: a PR that removes a flag
    from ``.ts`` while a registry still declares it is not the "flag is gone"
    the title claims, so it is surfaced in the PR body too. Populated only for
    the actions where the transform actually ran and a claim was made
    (``dry-run``, ``no-changes``, ``pr-opened``).
    """

    key: str
    treatment: bool
    status: str
    diff: str
    action_taken: str
    pr_url: str = ""
    unprocessed_files: tuple[str, ...] = ()
    #: ``(path, line, text)`` for each comment line still naming the flag,
    #: kept because it also says something else. Its file is not in
    #: ``unprocessed_files``: the run read it and decided, and the reviewer's
    #: job there is to reword a sentence, not to finish a removal.
    kept_comments: tuple[tuple[str, int, str], ...] = ()
    #: Files whose rewrite Gate 1 refused (``unsafe-rewrite`` only). On the
    #: result rather than only in a log line for the same reason
    #: ``unprocessed_files`` is: it is the one thing the customer can act on,
    #: and it decides whether this flag will ever be proposable.
    refused_files: tuple[str, ...] = ()
    #: ``(file, reason)`` for each refused file: which Gate 1 check stopped it,
    #: worded for the reader. Most are not syntax errors at all, and a refusal
    #: that named no cause sent people looking for one in a file that parsed.
    refusal_reasons: tuple[tuple[str, str], ...] = ()
    #: Live flags that still list this one as a prerequisite (``blocked``
    #: only). On the result so the run's report can say what it waits on.
    blocked_by: tuple[str, ...] = ()
    #: What an earlier run left for this flag when it was not an OPEN pull
    #: request: ``"merged"``, ``"closed"`` (without merging) or ``"branch"``
    #: (a branch with no pull request). ``blocked`` and ``already-handled``
    #: only. ``prior_removal_url`` names the pull request; it is for the report
    #: and is never linked in Featureflip — that is ``pr_url``'s job, and only
    #: for an open one.
    prior_removal: str = ""
    prior_removal_url: str = ""


#: Actions whose ``pr_url`` names a pull request that is open for this flag right
#: now: one this run opened, one an overlapping run opened seconds earlier, or one
#: the up-front already-handled check found still open (#3201 F4) — a PR an
#: earlier run or Action version opened and never reported, for instance. A
#: closed ("no thanks") pull request, or a branch with no pull request at all,
#: leaves ``pr_url`` empty and is never reported. A held pull request is still the
#: removal pull request for its flag, so it stays linked.
_REPORTABLE_ACTIONS = frozenset({"pr-opened", "already-handled", "blocked"})


class _RemovalPrReporter:
    """Tells Featureflip which pull request removes each flag. Best effort.

    The pull request already exists by the time this runs, so nothing here may
    fail the flag, the run, or the branch: every error becomes a warning. A
    permission refusal is about the token rather than the flag, so it switches
    reporting off for the rest of the run instead of repeating once per flag.
    """

    def __init__(self, client: _Client, org: str, project: str) -> None:
        self._client = client
        self._org = org
        self._project = project
        self._enabled = True

    def report(self, result: FlagResult) -> None:
        if (
            not self._enabled
            or not result.pr_url
            or result.action_taken not in _REPORTABLE_ACTIONS
        ):
            return
        try:
            self._client.set_removal_pr(self._org, self._project, result.key, result.pr_url)
        except OrganizationReadOnlyError as exc:
            self._enabled = False
            logger.warning("%s", exc)
        except RemovalPrPermissionError as exc:
            self._enabled = False
            logger.warning(
                "not linking removal pull requests in Featureflip for the rest "
                "of this run: %s", exc
            )
        except Exception as exc:  # noqa: BLE001 - reporting must never fail a flag
            logger.warning(
                "could not link %s to flag %s in Featureflip: %s",
                result.pr_url, result.key, exc,
            )


def run(
    config: Config,
    client: _Client | None = None,
    github: GitHubEnv | None = None,
    gh: GitHubApi | None = None,
    forge: Forge | None = None,
) -> list[FlagResult]:
    """Fetch removal candidates and, unless dry-running, open a PR per flag.

    ``client`` defaults to a real :class:`FeatureflipClient` built from
    ``config``; ``github``/``gh`` default to the runner's ``GITHUB_*``
    environment and an authenticated :class:`GitHubApi`. All three are
    injectable so tests never touch the network. ``forge``, when given, is
    used as is in place of ``github``/``gh`` (see
    :func:`~flag_cleanup.run_context.resolve_forge`).

    With ``config.dry_run`` set, nothing is written to GitHub. ``github``/``gh``
    (or a ``GITHUB_TOKEN`` in the environment) are used only for the read-only
    idempotency lookup, so a dry run reports ``already-handled`` where a real
    run would; with no token at all, not one request is made.

    Raises :class:`~flag_cleanup.git_ops.PreflightError` before touching the
    network or the filesystem if any configured directory is missing, is not
    inside a git working tree, or has uncommitted changes, and
    :class:`~flag_cleanup.github_ops.BaseRefError` if the checkout is not a
    safe place to cut removal branches from. Both fire before any candidate is
    processed, so nothing has been modified when they do.
    """
    preflight(config)

    owns_client = client is None
    resolved_client: _Client = (
        client if client is not None else FeatureflipClient(config.api_url, config.api_token)
    )

    resolved_forge: Forge | None = None
    owns_forge = False
    if not config.dry_run:
        # Resolved before the first API call so a missing GITHUB_TOKEN fails
        # immediately rather than after a page of candidates has been fetched.
        resolved_forge, owns_forge = resolve_forge(forge=forge, github=github, gh=gh)
    else:
        # Optional here: a dry run with no token still previews every diff, it
        # just cannot tell which flags a real run would skip as already handled.
        try:
            resolved_forge, owns_forge = resolve_forge(forge=forge, github=github, gh=gh)
        except ForgeConfigError as exc:
            logger.info(
                "dry run: %s — not checking for existing removal pull "
                "requests, so a flag that already has one is previewed as "
                "if it had none",
                exc,
            )

    # Accumulated (not built as a comprehension) so an abort mid-run — a
    # failed reset on candidate 3 — does not also destroy the record of what
    # candidates 1 and 2 did. See PARTIAL_RESULTS_ATTR.
    results: list[FlagResult] = []
    # Flipped once every read-only setup step has succeeded and candidate
    # processing is about to begin — NOT on entry to the `try`. The marker means
    # "a candidate may have been modified", and `_resolve_base` runs before any
    # of them: it only issues GETs (the default branch, then the base..HEAD
    # comparison). Stamping it on everything inside the block made
    # `BaseRefError` unreachable in `__main__`'s exit-2 branch even though it is
    # listed there, so the `pull_request`-trigger misconfiguration that
    # `ensure_head_on_base` exists to catch exited 1 with a traceback instead of
    # the documented exit 2 and one-liner (README "Which branch PRs target").
    started = False
    # Run-scoped, because the per-flag ownership pass structurally cannot be the
    # last word: flag N+1's `reset_worktree` rewrites flag N's files. See
    # `git_ops.OwnershipLedger`.
    ledger = git_ops.OwnershipLedger()
    try:
        known_flag_keys = fetch_known_flag_keys(resolved_client, config)
        # One flag key can legitimately appear twice in one paginated fetch
        # (a cursor re-read, a backend listing it under two reasons). Without
        # this the second copy's `already_handled` would have to see the branch
        # the first copy pushed *seconds* earlier, making correctness depend on
        # the remote's read-after-write timing. Dry-run dedupes the same way,
        # or its preview — and its `max-prs` count — shows the copy twice.
        seen_branches: set[str] = set()
        if config.dry_run:
            process = partial(
                _process_candidate,
                config=config,
                seen_branches=seen_branches,
                ledger=ledger,
                known_flag_keys=known_flag_keys,
                lookup=(
                    _ReadOnlyLookup(resolved_forge) if resolved_forge is not None else None
                ),
            )
            # Never in dry-run: no pull request has actually been opened, so
            # there is nothing yet for Featureflip to link.
            reporter = None
        else:
            process = partial(
                _process_candidate_for_pr,
                config=config,
                forge=resolved_forge,
                base=_resolve_base(config, resolved_forge),
                seen_branches=seen_branches,
                ledger=ledger,
                known_flag_keys=known_flag_keys,
            )
            reporter = _RemovalPrReporter(resolved_client, config.org, config.project)
        started = True
        # One listing of the checkout's source files for the whole run: every
        # flag's changes are undone before the next starts, so no candidate
        # adds or removes a file another one would see. See `source_index`.
        # The declared side-effect-free modules hold for the same span.
        with source_index.run_scope(), inert_load.declaring(
            config.side_effect_free_modules
        ), inert_calls.declaring(config.side_effect_free_calls), go_setters.declaring(
            config.test_setters
        ), ts_key_names.declaring(config.code_keys()), ts_workspace.following(
            config.workspace_packages == "follow"
        ), ts_workspace.declaring_built(config.built_workspace_packages), trusted_loggers.declaring(config.trusted_loggers), trusted_sources.declaring(config.trusted_sources), ts_trusted_reads.declaring(config.trusted_accessors), ts_key_mocks.isolating(
            config.isolated_test_mocks
        ), ts_isolation.declaring(config.isolated_test_files), ts_isolation.declaring_independent(
            config.independent_test_files
        ):
            for entry, why in ts_trusted_reads.unresolved(config.directories, config.languages, config.trusted_accessors):
                logger.warning("trusted-accessors entry %r trusts nothing: %s", entry, why)
            proposed = 0
            for candidate in resolved_client.removal_candidates(
                config.org, config.project, config.staleness
            ):
                try:
                    result = process(candidate)
                except RecursionError:
                    # One file nested deeper than the interpreter can walk must
                    # not end the run, or cost every later flag its turn. The
                    # tree is already restored: the transform's own unwinding
                    # ran as this propagated.
                    result = _too_deep_result(candidate, config)
                results.append(result)
                if reporter is not None:
                    reporter.report(result)
                proposed += 1 if _is_proposal(result) else 0
                if config.max_prs and proposed >= config.max_prs:
                    # Stop cleanly rather than propose the rest. This is a
                    # blast-radius limit, not an error: correctness arguments bound
                    # what a bug can do to ONE pull request, and nothing bounded how
                    # many of them a single run could open against a customer's
                    # repository. Counted on proposals, so ignored/no-changes/
                    # already-handled candidates cost nothing against it.
                    logger.warning(
                        "stopping after %d proposal(s): the max-prs limit. Remaining "
                        "candidates were not attempted and will be proposed on the "
                        "next run — raise `max-prs` (or set it to 0 for no limit) to "
                        "do more in one go",
                        proposed,
                    )
                    break
    except BaseException as exc:
        # Stamped BEFORE the results check inside `_attach_partial_results`:
        # "candidate processing began" is true even when no candidate completed,
        # and that is precisely the case (abort on candidate 1) where the
        # distinction is easiest to get wrong.
        if started:
            try:
                setattr(exc, RUN_STARTED_ATTR, True)
            except AttributeError:  # pragma: no cover - types with __slots__
                pass
        _attach_partial_results(exc, results)
        raise
    finally:
        # Once per run, not per flag: nothing between candidates reads `.git`
        # as the customer's user, and this walks the whole git directory.
        # Deliberately last, and in the `finally`, because an aborted run is
        # exactly when a half-written `.git` is left behind.
        #
        # The two passes are disjoint — the ledger holds source files it
        # captured, this one walks `.git` — so their order is free. Both are
        # here rather than per-flag, and for the same reason: only the end of
        # the run is after the last thing that can take a file back.
        ledger.restore()
        git_ops.restore_repository_ownership(config.directories)
        if owns_client:
            resolved_client.close()  # type: ignore[union-attr]
        if owns_forge and resolved_forge is not None:
            resolved_forge.close()
    return results


def _is_proposal(result: FlagResult) -> bool:
    """Did this candidate cost one of the run's proposals?

    A pull request in a real run; in a dry run, a diff that a real run WOULD
    have turned into one. Counting them identically is what keeps `max-prs`
    inside dry-run's promise: a dry run that surveyed fifty flags while the
    real run would stop at ten is a preview of a run that never happens.

    Everything else is free. A flag that is ignored, already handled, or has
    nothing to change did not use up any of the customer's review capacity,
    and a refusal did not either — capping those would only delay the report
    of a problem.
    """
    if result.action_taken == "pr-opened":
        return True
    return result.action_taken == "dry-run" and bool(result.diff)


def fetch_known_flag_keys(client: _Client, config: Config) -> frozenset[str]:
    """The project's flag list, for the entry rules' sibling evidence.

    Public (no leading underscore): ``pr_command`` regenerates a flag's
    removal through :func:`piranha_transform` and has to hand it the SAME
    evidence set the run that opened the pull request handed it, or the
    regenerated removal quietly under-removes. Calling ``client.flag_keys``
    from there instead would duplicate the degradation policy below, and a
    second copy is free to drift into aborting a command on an API hiccup.

    Once per run, never per candidate. A failure DEGRADES rather than aborts,
    because this is a tidiness improvement layered on the primary job and a run
    that removed no flag because a second endpoint hiccupped would be a
    regression on that job. With the empty set the registry prong
    matches nothing, the stub prong is unaffected, and the residual caveat
    still names the registry file — nothing is silently lost.
    """
    try:
        keys = frozenset(client.flag_keys(config.org, config.project))
    except (FeatureflipApiError, httpx.HTTPError) as exc:
        logger.warning(
            "could not fetch the project's flag list (%s); flag-keyed registry "
            "entries will be reported under \"still reference this flag\" "
            "rather than removed this run",
            exc,
        )
        return frozenset()
    logger.info(
        "fetched %d flag key(s) for %s/%s; an entry keyed by a removed flag is "
        "deleted when another key beside it is one of these",
        len(keys), config.org, config.project,
    )
    return keys


def preflight(config: Config) -> None:
    """Validate every configured directory BEFORE anything can be written.

    Ordered first in :func:`run` on purpose. Every check describes a condition
    under which this tool cannot safely operate, and all of them are cheap;
    finding out mid-run instead means Piranha has already rewritten source
    files that the failing reset then cannot restore.

    Public, and called from :mod:`flag_cleanup.pr_command` as well, because
    ``pr-command`` mode transforms, commits and FORCE-PUSHES the same working
    tree from a second entry point — one shared function is what stops the two
    entry points disagreeing about what "safe to operate in" means, and means a
    check added here covers both the day it is added.
    """
    try:
        for directory in config.directories:
            git_ops.ensure_work_tree(directory)
            git_ops.ensure_clean(directory)
        git_ops.ensure_one_repository(config.directories)
    except BaseException:
        # A refused preflight can still have written to `.git`: `ensure_clean`
        # runs `git status`, which opportunistically rewrites a stale index.
        # That particular file is harmless left as root's (see
        # `restore_repository_ownership` on why), so this is here to keep the
        # property unconditional — "this tool never leaves paths the customer
        # cannot write" — rather than true only for the preflights that happen
        # not to write today. Inside the function rather than around its call
        # site so both callers get it; `pr_command` reaches this before its own
        # `finally` exists.
        git_ops.restore_repository_ownership(config.directories)
        raise


def _resolve_base(config: Config, forge: Forge) -> str:
    """Settle which branch every pull request targets, and check we can cut from HEAD.

    Two failures this closes, both of which used to be guaranteed on a first
    run for a large class of repositories:

    * an unset ``base-branch`` meant ``main``, so every pull request in a
      ``master`` repository was rejected;
    * removal branches are cut from HEAD, which is only sound while HEAD is
      contained in the base branch (see
      :func:`~flag_cleanup.github_ops.ensure_head_on_base`).

    Both are answered once per run, not once per flag: the answer cannot change
    mid-run, and N copies of the same failure is not a better report than one.
    """
    base = config.base_branch.strip()
    if not base:
        base = forge.default_branch()
    forge.ensure_head_on_base(
        base,
        git_ops.head_sha(git_ops.work_dir(config.directories[0])),
    )
    return base


def _attach_partial_results(exc: BaseException, results: list[FlagResult]) -> None:
    """Record the completed results on the aborting exception, and log them.

    Includes the candidate the run died on, if it managed to say what happened
    to it (see :data:`ABORTING_RESULT_ATTR`) — that flag is the most
    interesting line in the report, and it is the one that would otherwise be
    missing.
    """
    aborting = getattr(exc, ABORTING_RESULT_ATTR, None)
    if aborting is not None:
        results = [*results, aborting]
    if not results:
        return
    logger.error(
        "run aborted after %d candidate(s): %s",
        len(results),
        ", ".join(f"{r.key}={r.action_taken}" for r in results),
    )
    try:
        setattr(exc, PARTIAL_RESULTS_ATTR, list(results))
    except AttributeError:  # pragma: no cover - exception types with __slots__
        pass


def _process_candidate(
    candidate: Candidate,
    config: Config,
    seen_branches: set[str],
    ledger: git_ops.OwnershipLedger,
    known_flag_keys: frozenset[str] = frozenset(),
    lookup: _ReadOnlyLookup | None = None,
) -> FlagResult:
    """Dry run: compute the diff, touch nothing else.

    ``lookup`` asks GitHub the PR path's idempotency question, read-only, when
    the run has a token to ask with.
    """
    if candidate.key in config.ignore:
        logger.info("skipping %s: listed in the ignore config", candidate.key)
        return FlagResult(candidate.key, candidate.treatment, candidate.status, "", "ignored")

    if config.flags and candidate.key not in config.flags:
        # After `ignore`, so a key in both lists is reported as ignored: deny
        # beats allow. Free against `max_prs` — `_is_proposal` does not count
        # it — so an allowlisted sweep is not silently truncated by the flags
        # it skipped on the way.
        logger.info(
            "skipping %s: the flags allowlist does not name it", candidate.key
        )
        return FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "not-selected"
        )

    _warn_on_unrecognized_status(candidate)

    # Asked here too, in the same order as the PR path, even though a dry run
    # creates no branch: `removal_branch` is the ONLY check that refuses a key
    # for being unrepresentable as a git ref (blank once stripped, or over 240
    # characters escaped), and skipping it let a dry run print a clean
    # `[dry-run]` plus the diff it would propose for a flag the very next real
    # run refuses outright. The name is also what the lookup below asks about.
    branch, unsafe_key = _branch_or_refusal(candidate)
    if unsafe_key is not None:
        return unsafe_key

    unsupported = _unsupported_key_result(candidate, config, known_flag_keys)
    if unsupported is not None:
        return unsupported

    duplicate = _duplicate_result(candidate, branch, seen_branches)
    if duplicate is not None:
        return duplicate

    # Asked once, before either check that needs it, and in the PR path's
    # order: blocked first, then already handled. Never holds or releases —
    # those are writes.
    handled = lookup.find(branch) if lookup is not None else None

    if candidate.blocked_by:
        return _blocked_result(candidate, handled)

    if handled is not None and handled.handled:
        return _already_handled_result(candidate, handled)

    unprocessed: tuple[str, ...] = ()
    wrappers: tuple[ConstantWrapper, ...] = ()
    enum_held: tuple[tuple[str, str], ...] = ()
    sorted_residue = Residue()
    with piranha_transform(candidate, config, ledger, known_flag_keys) as (
        diff,
        transform_error,
        _snapshot,
        unprocessable,
        _stranded,
        _bindings,
        entries,
        declined,
        test_doubles,
        deleted_tests,
        kept,
        unresolved,
        enum_findings,
        wrapper_findings,
    ):
        # Inside the `with`, and for the same reason the PR path computes it
        # there: `_unprocessed_references` reads the REWRITTEN tree, and the
        # context manager rolls those edits back on exit. Asked one line later
        # it would answer about the original files and report every call site
        # this run had just cleaned — a dry run whose whole promise is to
        # preview a real run would have contradicted the real run's own body.
        if transform_error is None:
            unprocessed = all_unprocessed(config, config.code_key(candidate.key), unprocessable)
            sorted_residue = sort_residue(config, unprocessed, config.code_key(candidate.key), diff)
            enum_held = sorted_residue.enum_held
            wrappers = without_inlined(
                find_constant_wrappers(diff, config.directories), wrapper_findings
            )

    if transform_error is not None:
        return _refusal_result(candidate, transform_error)

    _warn_on_unprocessed_references(
        config, config.code_key(candidate.key), unprocessed, sorted_residue
    )
    note_removed_comments(_bindings)
    note_deleted_removed_branch_comments(_bindings)
    note_reworded_comments(_bindings)
    note_call_site_comments(_bindings)
    note_flag_state_comments(_bindings)
    note_renamed_tests(_bindings)
    note_off_branch_tests(_bindings)
    note_enum_entries(_bindings)
    note_key_module_mocks(_bindings)
    note_other_flags_tests(_bindings)
    note_stored_attributes(_bindings)
    note_removed_defaults(_bindings)
    note_untyped_nulls(_bindings)
    note_wrapper_findings(wrapper_findings)
    note_family_doubles(test_doubles)
    note_constant_wrappers(wrappers)
    note_rewritten_build_output(diff)
    note_removed_entries(entries)
    note_declined_entries(declined)
    note_unresolved_references(unresolved)
    note_enum_findings(enum_findings, enum_held)
    note_deleted_tests(deleted_tests)
    note_kept(kept)

    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        diff,
        "dry-run",
        unprocessed_files=_not_comment_only(unprocessed, sorted_residue),
        kept_comments=sorted_residue.comment_lines,
    )


def _duplicate_result(
    candidate: Candidate, branch: str, seen_branches: set[str]
) -> FlagResult | None:
    """``duplicate`` when this run already dealt with ``branch``; else claim it."""
    if branch in seen_branches:
        logger.info(
            "skipping %s: this run already handled %s", candidate.key, branch
        )
        return FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "duplicate"
        )
    seen_branches.add(branch)
    return None


def _process_candidate_for_pr(
    candidate: Candidate,
    config: Config,
    forge: Forge,
    base: str,
    seen_branches: set[str],
    ledger: git_ops.OwnershipLedger,
    known_flag_keys: frozenset[str] = frozenset(),
) -> FlagResult:
    """Compute the diff and, if there is one, open this flag's removal PR."""
    if candidate.key in config.ignore:
        logger.info("skipping %s: listed in the ignore config", candidate.key)
        return FlagResult(candidate.key, candidate.treatment, candidate.status, "", "ignored")

    if config.flags and candidate.key not in config.flags:
        # After `ignore`, so a key in both lists is reported as ignored: deny
        # beats allow. Free against `max_prs` — `_is_proposal` does not count
        # it — so an allowlisted sweep is not silently truncated by the flags
        # it skipped on the way.
        logger.info(
            "skipping %s: the flags allowlist does not name it", candidate.key
        )
        return FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "not-selected"
        )

    _warn_on_unrecognized_status(candidate)

    branch, unsafe_key = _branch_or_refusal(candidate)
    if unsafe_key is not None:
        return unsafe_key

    unsupported = _unsupported_key_result(candidate, config, known_flag_keys)
    if unsupported is not None:
        return unsupported

    duplicate = _duplicate_result(candidate, branch, seen_branches)
    if duplicate is not None:
        return duplicate

    if candidate.blocked_by:
        return _blocked_result(
            candidate, _hold_open_removal(candidate, forge, branch)
        )

    # Not `config.directories[0]` raw: a configured entry may name a single
    # file, and a file cannot be a subprocess cwd.
    repo_dir = git_ops.work_dir(config.directories[0])
    diff = ""
    pr_url = ""
    action = "failed"
    original_ref = ""
    created_branch = False
    pushed = False
    pr_created = False
    unprocessed: tuple[str, ...] = ()
    # Pre-bound beside `unprocessed` and for its reason: both are read after
    # the `with` below, and a path that never enters it must not turn a
    # reportable failure into a NameError on the way out.
    declined: tuple[tuple[str, str], ...] = ()
    deleted_tests: tuple[tuple[str, str], ...] = ()
    kept: tuple[tuple[str, str], ...] = ()
    unresolved: tuple[tuple[str, int, str, str], ...] = ()
    enum_findings: tuple[tuple[str, int, str, str], ...] = ()
    wrapper_findings: tuple[tuple[str, int, str, str, str], ...] = ()
    enum_held: tuple[tuple[str, str], ...] = ()
    sorted_residue = Residue()
    refused: tuple[str, ...] = ()
    reasons: tuple[tuple[str, str], ...] = ()
    snapshot: git_ops.WorktreeSnapshot | None = None
    try:
        # Asked first: an already-proposed flag must cost nothing and must
        # never reach the point where a second PR could be opened. Also names
        # a still-OPEN pull request's URL when that is why this flag is
        # handled — a transient reporting failure, a permission upgrade, or a
        # PR an earlier Action version opened all leave exactly this shape
        # (#3201 F4), and the result's `pr_url` is what lets the reporter
        # below link it again.
        handled = forge.handled(branch)
        if handled.handled:
            if handled.open_pull is not None:
                # Not blocked any more (that check ran above): undo a hold an
                # earlier run placed. A no-op when the PR is not on hold.
                _release_hold(forge, handled.open_pull, candidate.key)
            return _already_handled_result(candidate, handled)

        original_ref = git_ops.current_ref(repo_dir)
        with piranha_transform(candidate, config, ledger, known_flag_keys) as (
            diff,
            transform_error,
            snapshot,
            unprocessable,
            stranded,
            bindings,
            entries,
            declined,
            test_doubles,
            deleted_tests,
            kept,
            unresolved,
            enum_findings,
            wrapper_findings,
        ):
            # Inside the `with`, this flag's edits — and only this flag's —
            # are on disk. That is the only window in which the commit can be
            # made, and it closes with the unconditional reset on exit.
            if transform_error is not None:
                action = _refusal_action(transform_error)
                refused = _refused_files(transform_error)
                reasons = _refusal_reasons(transform_error)
            elif not diff:
                logger.info("no changes for %s: opening no PR", candidate.key)
                action = "no-changes"
                unprocessed = all_unprocessed(config, config.code_key(candidate.key), unprocessable)
                sorted_residue = sort_residue(config, unprocessed, config.code_key(candidate.key))
                enum_held = sorted_residue.enum_held
            else:
                # Computed BEFORE the PR is opened so the body can carry the
                # caveat. A PR titled "remove flag X" whose repo still reads X
                # from a .js file must say so where the reviewer will see it.
                unprocessed = all_unprocessed(config, config.code_key(candidate.key), unprocessable)
                # Sorted while the rewrite is still on disk, for the same
                # reason `unprocessed` is computed here.
                residue = sort_residue(config, unprocessed, config.code_key(candidate.key), diff)
                sorted_residue = residue
                enum_held = residue.enum_held
                # Same window, same reason: the members it reads are only
                # constants while the rewrite is on disk.
                wrappers = find_constant_wrappers(diff, config.directories)
                git_ops.create_branch(repo_dir, branch)
                created_branch = True
                git_ops.commit_changes(
                    repo_dir, config.directories, commit_message(candidate)
                )
                git_ops.push_branch(
                    repo_dir,
                    branch,
                    forge.push_url,
                    forge.token,
                    basic_user=forge.git_basic_user,
                )
                pushed = True
                pr_url = forge.open_change(
                    branch=branch,
                    base=base,
                    title=pr_title(candidate),
                    body=pr_body(
                        candidate,
                        config,
                        unprocessed,
                        stranded,
                        bindings,
                        note_rewritten_build_output(diff),
                        entries=entries,
                        declined=declined,
                        test_doubles=test_doubles,
                        residue=residue,
                        deleted_tests=deleted_tests,
                        unresolved=unresolved,
                        enum_findings=enum_findings,
                        wrapper_findings=wrapper_findings,
                        wrappers=wrappers,
                        left_in_place=kept,
                        deleted_files=deleted_files(diff),
                    ),
                    labels=config.pr_labels,
                    draft=not is_dead(candidate.status),
                )
                # Tracked separately from `pr_url`: `open_pr` raises only when
                # no PR was created, but it can legitimately return an empty
                # URL for one that was. Deleting the branch in that case would
                # close the pull request we just opened.
                pr_created = True
                action = "pr-opened"
    except ForgeAuthError as exc:
        # Not a bad flag: this token cannot do this for ANY flag, so failing
        # each one in turn would produce N identical errors (and, before the
        # cleanup below, N orphan branches). Abort with the one real message.
        logger.error(
            "aborting: %s refused this token while processing %s. %s",
            forge.display_name,
            candidate.key,
            forge.token_refused_hint,
        )
        _record_aborting_flag(exc, candidate, "failed")
        raise
    except (
        subprocess.CalledProcessError,
        git_ops.WorktreeResetError,
        git_ops.PreflightError,
    ) as exc:
        # The only failures raised as these are from the transform's undo:
        # `git checkout` exiting non-zero, the snapshot proving a file is still
        # not back to its pre-transform bytes, or a configured directory having
        # gone missing under us (which stops the reset before it starts).
        # Either way this flag's edits may still be on disk, so continuing
        # would contaminate the next flag's diff — and its commit. Abort the
        # whole run instead; this is not a "bad flag".
        logger.error("aborting: could not reset the worktree after %s", candidate.key)
        _record_aborting_flag(exc, candidate, action, pr_url)
        raise
    except RecursionError:
        # Not "a bug in this tool" like the rest: a file nested past what the
        # interpreter can walk. `run` turns it into a refusal that names the
        # file, once the cleanup below has put the checkout back.
        raise
    except Exception as exc:  # noqa: BLE001 - one bad flag must not end the run
        # An expected refusal (GitHub said no, git said no) is one clear line.
        # Anything else is a bug in this tool and needs its stack.
        expected = isinstance(exc, (ForgeApiError, git_ops.GitCommandError))
        logger.error(
            "failed to propose removal of %s: %s",
            candidate.key,
            exc,
            exc_info=not expected,
        )
        action = "failed"
    finally:
        if pushed and not pr_created:
            # The push landed but THIS run opened no pull request. Left alone,
            # that branch makes `already_handled` report this flag as handled on
            # EVERY future run — a silent, permanent wedge that only a human
            # deleting the branch can clear. Undo it here, before the local
            # cleanup, so the network operation happens while the checkout is
            # still exactly where the push came from.
            #
            # But "we did not open one" is not "there is none": an overlapping
            # run (the weekly `schedule` plus a `workflow_dispatch`, or a job
            # re-run) produces a byte-identical tree and commit, so its push
            # succeeds as a no-op and only its POST fails, with GitHub's 422
            # "A pull request already exists". Deleting a pull request's head
            # branch CLOSES it — so this used to destroy the PR the other run
            # had just opened, and `already_handled` counts closed PRs, so the
            # flag was then retired forever. Ask before deleting.
            existing = _existing_pull_request(forge, branch)
            if existing is None:
                _discard_pushed_branch(repo_dir, branch, forge)
            elif existing.confirmed:
                logger.info(
                    "%s already has a pull request (%s) — keeping the branch "
                    "and reporting the flag as already handled",
                    branch,
                    existing.url or "URL not reported",
                )
                pr_url = existing.url
                action = "already-handled"
                # This run computed a diff and pushed it, but the pull request
                # is the OTHER run's — so reporting a removal diff here says
                # "this is what I did" about work this run did not do, and
                # `--dry-run` would print it under a flag it also calls
                # already handled. `FlagResult` documents `already-handled` as
                # "nothing was run, nothing was opened"; keep that true. The
                # `else` below already drops `unprocessed` for the same reason.
                diff = ""
            else:
                # Could not tell. Keeping a branch that has no pull request
                # wedges one flag until a human deletes it; deleting one that
                # does closes a pull request. Keep, and stay loud: `action`
                # remains whatever the failure set, so the build is still red.
                logger.error(
                    "pushed %s but could not open a pull request for it, and "
                    "could not check whether one already exists — leaving the "
                    "branch in place rather than risk closing a pull request. "
                    "If %s has no pull request, delete it by hand or this flag "
                    "will be reported as already handled on every future run",
                    branch,
                    branch,
                )
        if created_branch:
            # The transform's undo has already put the pre-transform bytes
            # back, which leaves the tree dirty *relative to the removal-branch
            # commit* — so this checkout would be refused without clearing it
            # first. Clearing is safe: it discards only bytes this tool wrote,
            # and switching to `original_ref` immediately restores the very
            # same content the snapshot holds.
            # Every raising step below is wrapped so the outcome reached so far
            # — including a pull request that WAS opened — still reaches the
            # report. These run in a `finally`, so nothing above has recorded
            # this candidate: `pr_url` is a local and the `return` at the end of
            # the function is never reached once one of them raises. Without
            # this, a run that opened a PR and then failed to restore the ref
            # reported the abort with no line for the flag and no URL, which is
            # exactly what ABORTING_RESULT_ATTR exists to prevent.
            try:
                for directory in config.directories:
                    git_ops.reset_worktree(directory)
                # A failure here is NOT swallowed: leaving the repo on our
                # branch would put this flag's commit into every later flag's
                # PR. It is only annotated on the way past.
                git_ops.restore_ref(repo_dir, original_ref)
            except BaseException as exc:
                logger.error(
                    "aborting: could not restore the checkout after %s", candidate.key
                )
                _record_aborting_flag(exc, candidate, action, pr_url)
                raise
            try:
                git_ops.delete_branch(repo_dir, branch)
            except Exception as exc:  # noqa: BLE001 - cosmetic cleanup only
                logger.warning("could not delete local branch %s: %s", branch, exc)
            if snapshot is not None:
                # Re-assert AFTER the ref switch, because that is the last
                # thing to touch the tree. The verification the next candidate
                # depends on has to be the final word, not an earlier one.
                #
                # Ownership for the same reason, and it is not redundant with
                # the pass inside `_undo_transform`: `restore_ref` is another
                # `git checkout`, so running as root it replaces these files
                # again and re-breaks the owner that pass had just put back.
                # Non-fatal by design — see `restore_ownership`.
                snapshot.restore_ownership()
                try:
                    snapshot.verify()
                except git_ops.WorktreeResetError as exc:
                    logger.error(
                        "aborting: the worktree could not be proved clean "
                        "after %s",
                        candidate.key,
                    )
                    _record_aborting_flag(exc, candidate, action, pr_url)
                    raise

    if action in {"pr-opened", "no-changes"}:
        _warn_on_unprocessed_references(
            config, config.code_key(candidate.key), unprocessed, sorted_residue
        )
        note_removed_comments(bindings)
        note_deleted_removed_branch_comments(bindings)
        note_reworded_comments(bindings)
        note_call_site_comments(bindings)
        note_flag_state_comments(bindings)
        note_renamed_tests(bindings)
        note_off_branch_tests(bindings)
        note_enum_entries(bindings)
        note_key_module_mocks(bindings)
        note_other_flags_tests(bindings)
        note_stored_attributes(bindings)
        note_removed_defaults(bindings)
        note_untyped_nulls(bindings)
        # Logged on BOTH outcomes, not only alongside a pull request, because
        # `no-changes` is the one where the body cannot say it: a repository
        # whose only mention of the flag is an override pinning it to the
        # branch being removed produces an empty diff, opens nothing, and would
        # otherwise report a bare "no changes" about a decision the tool made
        # deliberately. Duplicating the body's paragraph on `pr-opened` is the
        # cheaper half of that trade, and matches `unprocessed` above.
        note_declined_entries(declined)
        note_unresolved_references(unresolved)
        note_enum_findings(enum_findings, enum_held)
        note_wrapper_findings(wrapper_findings)
        note_family_doubles(test_doubles)
        note_deleted_tests(deleted_tests)
        note_kept(kept)
    else:
        # `unprocessed` is computed BEFORE the branch/commit/push (the PR body
        # needs it), so a flag that fails after that point still holds a list
        # describing a transform that has since been rolled back. Reporting it
        # printed "[failed] my-flag" followed by "warning: 3 unprocessed
        # reference(s) remain" — a caveat about an incomplete removal for a
        # flag that was not removed at all, pointing at files the customer
        # cannot act on. `FlagResult` documents the field as populated only
        # where the transform ran AND a claim was made; this keeps that true.
        unprocessed = ()
        sorted_residue = Residue()

    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        diff,
        action,
        pr_url,
        unprocessed_files=_not_comment_only(unprocessed, sorted_residue),
        kept_comments=sorted_residue.comment_lines,
        refused_files=refused,
        refusal_reasons=reasons,
    )


def _branch_or_refusal(candidate: Candidate) -> tuple[str, FlagResult | None]:
    """The removal branch for ``candidate``, or the refusal that replaces it.

    One helper rather than an inline ``try`` in the PR path, because the dry
    run has to ask the identical question in the identical order. It used to
    live only where the branch was needed, which made the branch-name rules
    (blank once stripped, or too long once escaped) the one refusal a dry run
    could not see — and a refusal invisible in dry-run mode is the one the
    customer meets for the first time on a real run, as a red build with no
    pull request.
    """
    try:
        return github_ops.removal_branch(candidate.key), None
    except UnsafeFlagKeyError as exc:
        logger.error(
            "skipping %r: cannot build a safe branch name for it (%s)", candidate.key, exc
        )
        return "", FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "unsafe-key"
        )


def _unsupported_key_result(
    candidate: Candidate, config: Config, known_flag_keys: frozenset[str] = frozenset()
) -> FlagResult | None:
    """Refuse, loudly, a key that cannot be substituted into the rules.

    Asked in BOTH modes and before the transform, so a dry run reports exactly
    what a real run would refuse. Reported as ``unsafe-key`` — the same outcome
    as a key that cannot be a branch name, because it is the same fact from the
    customer's side: this flag can never be proposed until it is renamed.

    A key the ``key-aliases`` input maps is searched for by its code spelling,
    so that is what is checked, against the code-key alphabet. Then, aliased or
    not, the spelling must belong to this flag alone: another flag of the
    project spelled the same way in the code (one aliased onto this flag's key,
    or this flag aliased onto another's) would have its reads removed too.
    """
    code_key = config.code_key(candidate.key)
    try:
        if code_key in config.code_keys():
            ensure_supported_code_key(code_key)
        else:
            ensure_supported_key(candidate.key)
    except UnsupportedFlagKeyError as exc:
        logger.error("skipping %s", exc)
        return FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "unsafe-key"
        )
    conflict = _code_key_conflict(candidate, config, known_flag_keys)
    if conflict is not None:
        logger.error("skipping %s: %s", candidate.key, conflict)
        return FlagResult(
            candidate.key, candidate.treatment, candidate.status, "", "unsafe-key"
        )
    return None


def _code_key_conflict(
    candidate: Candidate, config: Config, known_flag_keys: frozenset[str]
) -> str | None:
    """Why ``candidate``'s spelling in the code may also be another flag's, or
    ``None`` when it is this flag's alone.

    Asked from what the configuration says first, so a project flag list that
    could not be read never turns the answer into "no": every key
    ``key-aliases`` names is checked, whatever the list holds, which catches
    an unaliased flag that some alias maps another flag onto. Then the list.
    A list that does not hold the candidate itself is not the project's flag
    list (it could not be fetched, or ``pr-command`` did not fetch it), so an
    alias whose spelling is a key Featureflip could hold (``new-ui``) is
    refused: nothing can rule out a flag of that name whose reads it is.
    """
    code_key = config.code_key(candidate.key)
    named = set(known_flag_keys) | {key for key, _ in config.key_aliases}
    sharing = sorted(
        key for key in named if key != candidate.key and config.code_key(key) == code_key
    )
    if sharing:
        return (
            f"the code spells it {code_key!r}, and so it spells "
            f"{', '.join(repr(key) for key in sharing)}, so a removal cannot tell their "
            "reads apart. Change `key-aliases` so each flag has a spelling of its own"
        )
    if (
        code_key != candidate.key
        and PLATFORM_KEY_RE.match(code_key)
        and candidate.key not in known_flag_keys
    ):
        return (
            f"`key-aliases` spells it {code_key!r}, which could be another flag's own "
            "key, and the project's flag list could not be read to rule that out, so "
            "a removal could delete that flag's reads. It is retried on the next run"
        )
    return None


def _refusal_action(error: TransformRefusal) -> str:
    """Which ``action_taken`` a refused transform reports.

    Never ``no-changes``: a refusal and a no-match are opposite facts and the
    customer needs to tell them apart. That distinction is the whole reason
    ``engine-error`` exists, and ``unsafe-rewrite`` is its Gate 1 twin.
    """
    return "unsafe-rewrite" if isinstance(error, UnsafeRewriteError) else "engine-error"


def _refused_files(error: TransformRefusal) -> tuple[str, ...]:
    return error.refused if isinstance(error, UnsafeRewriteError) else ()


def _refusal_reasons(error: TransformRefusal) -> tuple[tuple[str, str], ...]:
    if not isinstance(error, UnsafeRewriteError):
        return ()
    return tuple((path, error.reasons[path]) for path in error.refused if path in error.reasons)


#: The ``HandledPullRequest.state`` values that ``FlagResult.prior_removal``
#: carries. An OPEN pull request is not among them: that one is ``pr_url``.
_PRIOR_REMOVAL_STATES = frozenset({"merged", "closed", "branch"})


def _prior_removal(handled: HandledPullRequest | None) -> tuple[str, str]:
    """``(prior_removal, prior_removal_url)`` for a result, from the lookup."""
    if handled is None or handled.state not in _PRIOR_REMOVAL_STATES:
        return "", ""
    return handled.state, handled.closed_pr_url


def _note_blocked(candidate: Candidate, prior: str, prior_url: str) -> None:
    """Say why ``candidate`` was not proposed, and what happens to it next.

    "Proposed on the first run after that" is true only when nothing was ever
    proposed. A merged removal is waiting on an ARCHIVE, and a declined one,
    or a branch left without a pull request, is never proposed again: the
    idempotency check that runs once the flag is unblocked says so.
    """
    dependents = ", ".join(candidate.blocked_by)
    named = f" in {prior_url}" if prior_url else ""
    if prior == "merged":
        logger.warning(
            "not proposing %s: its removal was already merged%s. It can be "
            "archived once %s, which still use it as a prerequisite, are archived",
            candidate.key, named, dependents,
        )
    elif prior == "closed":
        logger.warning(
            "not proposing %s: its removal pull request%s was closed without "
            "merging, so it is not proposed again. It is also still a "
            "prerequisite of %s",
            candidate.key, named, dependents,
        )
    elif prior == "branch":
        logger.warning(
            "not proposing %s: its removal branch already exists with no pull "
            "request, so it is not proposed again. It is also still a "
            "prerequisite of %s",
            candidate.key, dependents,
        )
    else:
        logger.warning(
            "not proposing %s: it is still a prerequisite of %s. Remove and "
            "archive those flags first; %s is proposed on the first run after that",
            candidate.key, dependents, candidate.key,
        )


def _hold_open_removal(
    candidate: Candidate, forge: Forge, branch: str
) -> HandledPullRequest | None:
    """Look up ``branch``'s removal pull request and put an open one on hold.

    The hold is best effort: a GitHub refusal is a warning, and the outcome is
    ``blocked`` either way, because nothing was proposed. The archive endpoint
    refuses this flag while its dependents are live, whatever happens here.
    ``None`` when the lookup itself failed.
    """
    handled: HandledPullRequest | None = None
    try:
        handled = forge.handled(branch)
        if handled.open_pull is not None:
            prerequisite_hold.hold(forge, handled.open_pull, candidate.key, candidate.blocked_by)
    except Exception as exc:  # noqa: BLE001 - a hold must never end the run
        # Broad on purpose, and that includes an auth error the PR path would
        # stop on: nothing is being proposed here, so there is nothing to stop.
        logger.warning(
            "could not check %s for an open pull request to hold: %s", branch, exc, exc_info=True
        )
    return handled


def _blocked_result(candidate: Candidate, handled: HandledPullRequest | None) -> FlagResult:
    """``blocked``, naming whatever removal pull request the lookup found.

    Shared by both modes so a dry run and a real run describe a blocked flag
    identically; only the real run has put an open one on hold.
    """
    prior, prior_url = _prior_removal(handled)
    _note_blocked(candidate, prior, prior_url)
    open_pull = handled.open_pull if handled is not None else None
    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        "",
        "blocked",
        pr_url=open_pull.html_url if open_pull is not None else "",
        blocked_by=candidate.blocked_by,
        prior_removal=prior,
        prior_removal_url=prior_url,
    )


def _already_handled_result(candidate: Candidate, handled: HandledPullRequest) -> FlagResult:
    prior, prior_url = _prior_removal(handled)
    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        "",
        "already-handled",
        pr_url=handled.open_pr_url,
        prior_removal=prior,
        prior_removal_url=prior_url,
    )


class _ReadOnlyLookup:
    """A dry run's idempotency lookup: the PR path's question, never its writes.

    The lookup refines the preview, it is not what the preview is for, so a
    failure falls back to previewing the diff. A token that cannot read pull
    requests at all stops the asking for the rest of the run, once, rather
    than warning per flag.
    """

    def __init__(self, forge: Forge) -> None:
        self._forge = forge
        self._enabled = True

    def find(self, branch: str) -> HandledPullRequest | None:
        if not self._enabled:
            return None
        try:
            return self._forge.handled(branch)
        except ForgeAuthError as exc:
            self._enabled = False
            logger.warning(
                "dry run: not checking for existing removal pull requests for "
                "the rest of this run (%s). A flag a real run would report as "
                "already handled is previewed as if it had none",
                exc,
            )
        except Exception as exc:  # noqa: BLE001 - a read must never end a dry run
            logger.warning(
                "dry run: could not check %s for an existing removal pull "
                "request (%s); previewing its diff anyway",
                branch,
                exc,
            )
        return None


def _release_hold(forge: Forge, pull: OpenPullRequest, key: str) -> None:
    """:func:`prerequisite_hold.release`, as a warning rather than a failed flag.

    The flag is already handled whatever happens here; a hold left in place
    is retried on the next run.
    """
    try:
        prerequisite_hold.release(forge, pull, key)
    except Exception as exc:  # noqa: BLE001 - a release must never fail the flag
        logger.warning(
            "could not release the hold on pull request #%s: %s", pull.number, exc, exc_info=True
        )


def _refusal_result(candidate: Candidate, error: TransformRefusal) -> FlagResult:
    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        "",
        _refusal_action(error),
        refused_files=_refused_files(error),
        refusal_reasons=_refusal_reasons(error),
    )


def _too_deep_result(candidate: Candidate, config: Config) -> FlagResult:
    """A refusal for a flag whose analysis ran out of stack, naming the files.

    ``unsafe-rewrite`` and not ``no-changes``: nothing was decided about this
    flag, and the build goes red until a person looks.
    """
    found = nesting.deep_files(config.directories, config.languages, config.code_key(candidate.key))
    reasons = tuple(
        (
            path,
            f"nested {depth} levels deep, more than the analysis can follow "
            "(a very long chain of operators, usually in generated code). Leave "
            "the file out of the scanned directories or split the expression",
        )
        for path, depth in found
    )
    logger.error(
        "abandoning the removal of %s: analysis ran out of stack on %s. No pull "
        "request will be opened for this flag until that is resolved",
        candidate.key,
        ", ".join(path for path, _ in found) or "a file that names it",
    )
    return FlagResult(
        candidate.key,
        candidate.treatment,
        candidate.status,
        "",
        "unsafe-rewrite",
        refused_files=tuple(path for path, _ in found),
        refusal_reasons=reasons,
    )


def _record_aborting_flag(
    exc: BaseException, candidate: Candidate, action: str, pr_url: str = ""
) -> None:
    """Stamp this candidate's outcome onto the exception aborting the run.

    ``action`` is the outcome reached so far, NOT a hardcoded ``"failed"``: a
    worktree-undo failure happens *after* the body ran, so the flag may well
    have had its pull request opened successfully. Reporting that one as failed
    would hide a PR the customer now has.
    """
    try:
        setattr(
            exc,
            ABORTING_RESULT_ATTR,
            FlagResult(
                candidate.key, candidate.treatment, candidate.status, "", action, pr_url
            ),
        )
    except AttributeError:  # pragma: no cover - exception types with __slots__
        pass


@dataclass(frozen=True, slots=True)
class _ExistingPullRequest:
    """What a post-failure lookup could establish about a pushed branch.

    ``confirmed`` is the only thing that may downgrade the flag to
    ``already-handled``; a lookup that failed answers ``confirmed=False``,
    which keeps the branch without claiming anything about it. ``url`` can be
    empty even when confirmed — GitHub does not always name it.
    """

    confirmed: bool
    url: str = ""


def _existing_pull_request(forge: Forge, branch: str) -> _ExistingPullRequest | None:
    """Is there already a pull request from ``branch``? ``None`` = provably not.

    ``None`` is the ONLY answer that permits deleting the pushed branch, which
    is why the lookup failing is not folded into it: deleting the head branch
    of a pull request closes that pull request and (via ``already_handled``,
    which counts closed ones) retires the flag permanently, while keeping a
    branch that has none costs one flag until a human deletes it. The two
    mistakes are not the same size, so an unanswerable lookup takes the
    smaller one.
    """
    try:
        url = forge.existing_change(branch)
    except Exception as exc:  # noqa: BLE001 - the caller cannot act on the type
        logger.warning(
            "could not check whether %s already has a pull request: %s", branch, exc
        )
        return _ExistingPullRequest(confirmed=False)
    if url is None:
        return None
    return _ExistingPullRequest(confirmed=True, url=url)


def _discard_pushed_branch(repo_dir: str, branch: str, forge: Forge) -> None:
    """Delete a pushed branch whose pull request never opened. Never raises.

    Runs inside a ``finally`` that may already be propagating a failure, so it
    cannot be allowed to replace it. But it also cannot fail quietly: a branch
    left on the remote is read as "already handled" forever, so a delete that
    itself fails is reported at ERROR naming exactly what a human must remove.
    """
    try:
        git_ops.delete_remote_branch(
            repo_dir, branch, forge.push_url, forge.token, basic_user=forge.git_basic_user
        )
    except Exception as exc:  # noqa: BLE001 - reported, never raised from here
        logger.error(
            "pushed %s but could not open a pull request for it, AND could not "
            "delete the branch afterwards (%s). Delete %s in %s by hand — until "
            "it is gone, this flag will be reported as already handled on every "
            "future run and no pull request will be opened for it",
            branch,
            exc,
            branch,
            forge.repository,
        )


def _removed_anyway(kept_entry: tuple[str, str], removed: set[tuple[str, str]]) -> bool:
    """Whether a kept entry, ``(path, "flag-keyed entry <text> kept: ...")``, is
    one the re-run deleted after all, as ``(path, text)``."""
    path, reason = kept_entry
    return any(
        removed_path == path and reason.startswith(f"flag-keyed entry {text} kept:")
        for removed_path, text in removed
    )


@contextmanager
def piranha_transform(
    candidate: Candidate,
    config: Config,
    ledger: git_ops.OwnershipLedger,
    known_flag_keys: frozenset[str] = frozenset(),
) -> Iterator[
    tuple[
        str,
        TransformRefusal | None,
        git_ops.WorktreeSnapshot,
        tuple[str, ...],
        tuple[tuple[str, str], ...],
        tuple[tuple[str, str, str], ...],
        tuple[tuple[str, str], ...],
        tuple[tuple[str, str], ...],
        tuple[tuple[str, int, str, str], ...],
    ]
]:
    """Run Piranha for one candidate; yield the outcome; always undo.

    Public (no leading underscore): ``pr_command`` regenerates a flag's
    removal through this exact context manager, so a re-run produces the same
    diff the original run did rather than a second implementation that could
    drift from it.

    Yields ``(diff, error, snapshot, unprocessable, stranded, bindings,
    entries)`` — ``unprocessable`` names files the ENGINE could not process,
    ``stranded`` the unreachable statements the fold deleted in the languages
    where leaving them standing breaks the build (Java, Dart, the TypeScript
    family — see :func:`~flag_cleanup.syntax._unreachable_dialect`),
    ``bindings`` the imports/local variables the fold left stranded, and
    ``entries`` the flag-keyed registry/override/type-member entries deleted
    under the ``rules/<base>_entries.toml`` prong, and ``declined`` the ones
    those same prongs LEFT because their value is the branch being removed
    (#3050) — see :class:`~flag_cleanup.piranha_runner.TransformOutcome`.
    The next-to-last element, ``kept``, is ``(path, reason)`` for what the
    transform deliberately left in place although a rule would have removed
    it: a test file that still uses the key as data, and a registry entry kept
    because something still names the key (see :func:`_live_references`).
    The last, ``unresolved``, is ``(path, line, reason, text)`` for each
    reference to a cross-file key constant the run could not prove is a read
    of this flag, and so why its declaration was kept. A 13th element,
    ``enum_findings``, is ``(path, line, reason, text)`` for what the run found
    about enum entries holding the key, and a 14th, ``wrapper_findings``,
    ``(path, line, reason, text, wrapper)`` for what became of each keyless
    wrapper (see :mod:`flag_cleanup.wrapper_inline`).

    The body of the ``with`` runs while the edits are still on disk — that is
    what lets the PR path commit them. On exit the tree is restored no matter
    how the body finished, and the restoration is *proved* rather than assumed
    (see :func:`_undo_transform`).

    The snapshot is taken BEFORE the first ``run_piranha`` call and covers
    every file the engine could rewrite for this candidate, across all
    configured directories and languages. It is yielded so the PR path can
    re-assert it after the branch cleanup, which is the last thing to touch
    the tree.
    """
    if config.code_key(candidate.key) in config.code_keys():
        logger.info(
            "searching the code for flag %s as %r, its spelling in `key-aliases`",
            candidate.key,
            config.code_key(candidate.key),
        )
    plan = _transform_plan(candidate, config)
    snapshot = git_ops.WorktreeSnapshot.take(_transform_targets(plan))
    # Registered here, BEFORE the engine runs and regardless of how this
    # candidate ends: a refused rewrite has still written to these files before
    # its rollback, and the container run left leaked files behind exactly such
    # a refusal. Recording at snapshot time is also what makes the ledger's
    # first-value-wins rule meaningful — this is the owner from before the run.
    ledger.record(snapshot.ownership)
    diff_parts: list[str] = []
    unprocessable: list[str] = []
    stranded: list[tuple[str, str]] = []
    bindings: list[tuple[str, str, str]] = []
    entries: list[tuple[str, str]] = []
    declined: list[tuple[str, str]] = []
    test_doubles: list[tuple[str, str, str]] = []
    deleted_tests: list[tuple[str, str]] = []
    kept: list[tuple[str, str]] = []
    unresolved: list[tuple[str, int, str, str]] = []
    enum_findings: list[tuple[str, int, str, str]] = []
    wrapper_findings: list[tuple[str, int, str, str, str]] = []
    transform_error: TransformRefusal | None = None
    # The Go flag stores the key proof accepts for this flag, whose setters the
    # test-double pass then takes (:func:`flag_cleanup.go_setters.proving`).
    proving = go_setters.proving()
    # A C# kept mention is proven a mention of this flag's key constant: its
    # value is one of these (:data:`flag_cleanup.cs_mention_sinks.FLAG_SPELLINGS`).
    spellings = cs_mention_sinks.FLAG_SPELLINGS.set(frozenset({candidate.key, config.code_key(candidate.key)}))
    try:
        try:
            _refuse_ambiguous_code_key(candidate, config, known_flag_keys)
            _refuse_ambiguous_accessors(candidate, config)
            _refuse_unproven_accessors(candidate, config)
            # Read before any pass writes: a removal may delete a declaration
            # whose name a negated read it could not fold still spells.
            negated_constants = (
                key_constant_names(
                    sorted({checkout_root(d) for d in config.directories}), config.code_key(candidate.key)
                )
                if config.negated_accessors
                else frozenset()
            )
            # `flag-maps`: asked before any pass writes, whether this flag is
            # read through a listed map, in a position the rules fold or not.
            # Either way the key is accounted for after the passes: a read
            # left in a value position (`Boolean(toggles.KEY)`) still reads
            # the flag, so it refuses it, as it does beside a folded read,
            # instead of the run reporting that nothing matched.
            map_read = bool(config.flag_maps) and ts_flag_maps.has_read(
                [f for _directory, lang, files in plan if lang in ("ts", "tsx", "js") for f in files],
                config.code_key(candidate.key),
                config.flag_maps,
                folded_only=False,
            )
            with git_ops.guarding_writes(snapshot, ledger), deferring_late_checks():
                outcomes = _run_plan(plan, candidate, config, known_flag_keys)
            kept_entries: list[tuple[str, str]] = []
            # A flag-keyed entry deleted while something still names the key
            # changes what that mention does. A registry is usually what the
            # key's TYPE is derived from and what a lookup by key reads its
            # default out of, so the mention stops compiling or crashes; a
            # seeded default or a test override is what a read that still runs
            # gets, so it silently starts answering differently. Either way the
            # pull request's whole effect can be a behaviour change dressed as
            # a removal. So when anything but a comment (or a TS-family test
            # title) still names the key once the removal is on disk, the whole
            # removal is undone and run again without ANY entry rule (both
            # prongs), and the entries it would have deleted are reported as
            # kept. Nothing else changes between the two runs; see
            # `_live_references`.
            if any(o.entries for o in outcomes):
                live = _live_references(
                    config,
                    config.code_key(candidate.key),
                    [path for o in outcomes for path in o.unprocessable],
                )
                if live:
                    first = [entry for o in outcomes for entry in o.entries]
                    # A table the first run kept is kept by the re-run too,
                    # which has no entry rules to hold back and so no reason
                    # to give: carry the first run's, or the table reads as a
                    # file that still names the key for nothing anyone can see.
                    held = [row for o in outcomes for row in o.kept if row[1].startswith(TABLE_HOLD_PREFIX)]
                    _undo_transform(config, snapshot, pending=None)
                    with git_ops.guarding_writes(snapshot, ledger), deferring_late_checks():
                        outcomes = _run_plan(
                            plan, candidate, config, known_flag_keys, entries=False
                        )
                    named = ", ".join((os.path.relpath(p) for p in live[:5])) + (
                        f" and {len(live) - 5} more" if len(live) > 5 else ""
                    )
                    kept_entries = [
                        (
                            path,
                            f"flag-keyed entry {text} kept: {len(live)} file(s) still "
                            f"name the key outside a comment or test title ({named}). "
                            "Deleting the entry would break code typed against it or "
                            "change the value a read that still runs gets",
                        )
                        for path, text in first
                    ] + held
                    if not any(o.diff for o in outcomes):
                        # The entries WERE the whole removal: every read of the
                        # key is still there. Withholding them leaves an empty
                        # diff, which must not be reported as "nothing matched":
                        # the run found something to remove and declined to.
                        # Refused, with the reason on each entry's file, so the
                        # build goes red and the customer is told which reads to
                        # rewrite (or which accessor to declare).
                        raise UnsafeRewriteError(
                            f"every change for {candidate.key!r} was a flag-keyed "
                            f"entry, and {len(live)} file(s) still name the key "
                            f"({named})",
                            refused=sorted({path for path, _text in first}),
                            reasons={
                                path: (
                                    "only flag-keyed entries would change, and "
                                    f"{len(live)} file(s) still name the key "
                                    f"outside a comment ({named}): deleting the "
                                    "entry while the flag is still read is a "
                                    "behaviour change, not a removal. Rewrite "
                                    "those reads, or name their wrapper in "
                                    "`accessors`"
                                )
                                for path, _text in first
                            },
                        )
            # A negated accessor (`!isDisabled`) is folded only by the rule that
            # matches its read, complemented there. Every other pass (test
            # doubles, wrappers, key constants) is blind to it, so anything left
            # that could still be such a read or a double of one -- any file of
            # the checkout holding both the accessor's name and the key, or a
            # constant bound to it -- would describe the removed branch as live
            # beside the folded reads. Asked only of a run that changed
            # something, and refused whole, rolled back by the handler below.
            if config.negated_accessors and any(o.diff for o in outcomes):
                left = accessor_mentions(
                    sorted({checkout_root(d) for d in config.directories}),
                    config.code_key(candidate.key),
                    config.negated_accessors,
                    negated_constants,
                )
                if left:
                    reasons = {
                        path: (
                            f"still names `{name}` and the flag's key (or a constant holding it) after "
                            f"the removal. `{name}` is a negated accessor (`!{name}`): only a read the "
                            "rules match is folded, to the opposite of the served value, and a test "
                            "double of it, a read through a key constant or a read in another shape "
                            "is not, so the flag is refused rather than left half-removed. Rewrite "
                            "what is left by hand, then run again"
                        )
                        for path, name in left.items()
                    }
                    raise UnsafeRewriteError(
                        f"the removal of {candidate.key!r} was refused: "
                        + "; ".join(f"{os.path.relpath(path)}: {why}" for path, why in sorted(reasons.items())),
                        refused=sorted(reasons),
                        reasons=reasons,
                    )
            # A C# test double the stub pass could not settle (a helper's
            # `Returns(on)`, a lambda, the removed value in a constructor, an
            # expression-bodied `Verify`) is left describing a read that the
            # fold took away, and the test around it may now run the branch
            # this removal deletes or assert a call that is gone: refused
            # rather than opened with tests that fail. See
            # `mock_stubs.live_leftovers`.
            live_doubles = _live_csharp_doubles(plan, config, config.code_key(candidate.key), candidate.treatment, outcomes)
            if live_doubles:
                raise UnsafeRewriteError(
                    f"the removal of {candidate.key!r} was refused: "
                    + "; ".join(f"{os.path.relpath(path)}: {why}" for path, why in sorted(live_doubles.items())),
                    refused=sorted(live_doubles),
                    reasons=live_doubles,
                )
            # ...and then, ONCE, after every pass has run: the fold of a map read is
            # sound only if the key is spelled nowhere else in the checkout.
            # Anything but an inert document that still holds it refuses the
            # whole flag, which the handler below rolls back.
            if map_read or any(o.map_read for o in outcomes):
                left = ts_flag_maps.survivors(
                    [checkout_root(d) for d in config.directories], config.code_key(candidate.key), config.flag_maps
                )
                if left:
                    raise UnsafeRewriteError(
                        f"the removal of {candidate.key!r} was refused: after the fold the key is still "
                        "spelled where a `flag-maps` fold cannot account for it ("
                        + "; ".join(f"{path}: {why}" for path, why in sorted(left.items())[:10])
                        + (f"; and {len(left) - 10} more" if len(left) > 10 else "")
                        + ")",
                        refused=sorted(left),
                        reasons=left,
                    )
            # What an attribute gate's proof left to the final files, asked
            # after the last pass and before anything is made of the result.
            refuse_late_checks([check for o in outcomes for check in o.late_checks], candidate.key)
            for outcome in outcomes:
                if outcome.diff:
                    diff_parts.append(outcome.diff)
                # Files the engine could not process at all. They still hold a
                # live read, so they belong in the same caveat an unsupported
                # extension earns — see `TransformOutcome.unprocessable`.
                unprocessable.extend(outcome.unprocessable)
                stranded.extend(outcome.stranded)
                bindings.extend(outcome.bindings)
                entries.extend(outcome.entries)
                declined.extend(outcome.declined)
                test_doubles.extend(outcome.test_doubles)
                deleted_tests.extend(outcome.deleted_tests)
                kept.extend(outcome.kept)
                unresolved.extend(outcome.unresolved)
                enum_findings.extend(outcome.enum_findings)
                wrapper_findings.extend(outcome.wrapper_findings)
            # The re-run drops the entry PRONGS, not every pass that deletes an
            # entry: an override valued at a name provably a boolean is removed
            # after the engine whatever the prongs did. Such an entry is gone
            # from the diff, so listing it as kept too would contradict it.
            removed_by_rerun = set(entries)
            kept.extend(entry for entry in kept_entries if not _removed_anyway(entry, removed_by_rerun))
            # Each language pass asks the repository-wide table question, so a
            # held table arrives once per pass: list it once.
            kept[:] = list(dict.fromkeys(kept))
        except (PiranhaTransformError, UnsafeRewriteError) as exc:
            # Both are refusals, and both abandon the flag ENTIRELY — note the
            # try wraps the whole directory x language loop, so a refusal in
            # the `.ts` pass is not followed by a `.tsx` pass whose diff would
            # then be proposed on its own. That matters: `run_piranha`'s
            # all-or-nothing rollback is scoped to ONE invocation, so without
            # this the tool would open a pull request titled "removes flag X"
            # carrying only the half of the removal that happened to succeed,
            # with no mention of the half it refused.
            transform_error = exc
            if isinstance(exc, UnsafeRewriteError):
                logger.error(
                    "abandoning the removal of %s: %s. No pull request will be "
                    "opened for this flag, and none will be on any future run "
                    "until those file(s) change",
                    candidate.key,
                    exc,
                )
            else:
                logger.error("Piranha aborted while removing %s: %s", candidate.key, exc)
        # A refused transform yields NO diff, even if an earlier directory or
        # language produced one: that diff is a partial removal nobody will
        # ever be shown, and printing it in a dry run would advertise a change
        # this tool has just decided not to make.
        yield (
            ("" if transform_error is not None else _folded_diff(diff_parts, config, snapshot)),
            transform_error,
            snapshot,
            # Dropped alongside the diff when the flag was refused: nothing
            # was removed, so there is no incomplete removal to caveat — and
            # nothing was deleted, so there is no deletion to disclose.
            () if transform_error is not None else tuple(unprocessable),
            () if transform_error is not None else tuple(stranded),
            () if transform_error is not None else tuple(bindings),
            # Dropped with the rest on refusal: nothing was deleted, so there
            # is nothing to disclose.
            () if transform_error is not None else tuple(entries),
            # And dropped for the OPPOSITE reason, which is worth keeping
            # straight: this list is what the rules DECLINED to delete. On a
            # refusal the whole removal is abandoned and the file is untouched
            # either way, so naming a preserved entry would explain a decision
            # inside a pull request that was never opened.
            () if transform_error is not None else tuple(declined),
            # Dropped on refusal like the other deletions: none happened.
            () if transform_error is not None else tuple(test_doubles),
            # Dropped with the diff it describes: on a refusal no test was
            # deleted.
            () if transform_error is not None else tuple(deleted_tests),
            # Dropped too: on a refusal everything was left in place, and
            # singling some of it out would explain a pull request never opened.
            () if transform_error is not None else tuple(kept),
            # Dropped on refusal: the declaration it explains was never judged.
            () if transform_error is not None else tuple(unresolved),
            # Dropped on refusal like `unresolved`: nothing was judged.
            () if transform_error is not None else tuple(enum_findings),
            # Dropped on refusal too: nothing was inlined or deleted.
            () if transform_error is not None else tuple(wrapper_findings),
        )
    except BaseException as body_error:
        # try/except/else rather than `finally`: the undo needs to know whether
        # a failure is already in flight so it can chain onto it instead of
        # replacing it. `finally` cannot see that without sys.exc_info(), which
        # also picks up an unrelated except-block further up the stack.
        go_setters.done_proving(proving)
        cs_mention_sinks.FLAG_SPELLINGS.reset(spellings)
        _undo_transform(config, snapshot, pending=body_error)
        raise
    else:
        go_setters.done_proving(proving)
        cs_mention_sinks.FLAG_SPELLINGS.reset(spellings)
        _undo_transform(config, snapshot, pending=None)


def _folded_diff(parts: list[str], config: Config, snapshot: git_ops.WorktreeSnapshot) -> str:
    """The passes' diffs as one patch with one section per file
    (:mod:`flag_cleanup.diff_fold`), read while the removal is still on disk.

    A file two passes changed is shown from the snapshot's bytes to the file
    as it is now. Each pass spells its paths from the repository root (the
    swept directory outside a checkout); with more than one such root a path
    could name two files, so the diffs are then joined as they came.
    """
    roots = set()
    for directory in config.directories:
        root = report_paths.repository_root(directory)
        if root is None:
            root = os.path.dirname(directory) if os.path.isfile(directory) else directory
        roots.add(os.path.abspath(root))
    if len(roots) != 1:
        return "".join(parts)
    (root,) = roots

    # The snapshot spells a file the way the run reached it (through a
    # symlinked directory, say) while git reports the root resolved, so both
    # are compared resolved.
    captured = {os.path.realpath(path): (path, data) for path, data in snapshot.contents.items()}

    def render(rel: str) -> str | None:
        found = captured.get(os.path.realpath(os.path.join(root, rel)))
        if found is None:
            return None
        path, before = found
        try:
            # Bytes, decoded: a text read would turn CRLF and a lone CR into
            # LF, and show every line of such a file as rewritten.
            original = before.decode("utf-8")
            gone = not os.path.lexists(path)
            final = "" if gone else Path(path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if original == final and not gone:
            return ""
        return file_diff(rel, original, final, gone=gone)

    return diff_fold.fold(parts, render)


def _refuse_ambiguous_accessors(candidate: Candidate, config: Config) -> None:
    """Refuse a flag read through an accessor whose name reads as the flag's
    opposite (``isDisabled``) and was declared without saying which way it
    reads (``!name`` or ``+name``).

    Such a name is no accessor at all for the run (it is in neither
    ``accessors`` nor ``negated_accessors``), so nothing folds its reads; a
    flag none of whose files names it goes ahead untouched by it. One whose
    checkout holds the name beside the key is refused before anything is
    written, naming the accessor and both spellings that resolve it: folding
    it either way would be a guess, and the wrong guess keeps the branch the
    removal deletes.
    """
    if not config.ambiguous_accessors:
        return
    found = accessor_mentions(
        sorted({checkout_root(d) for d in config.directories}),
        config.code_key(candidate.key),
        config.ambiguous_accessors,
    )
    if not found:
        return
    reasons = {
        path: (
            f"names `{name}` beside the flag's key, and `accessors` declares `{name}` without "
            f"saying which way it reads: its name reads as the flag's opposite. Write `!{name}` "
            f"if it returns true while the flag is off, or `+{name}` if it returns the served "
            "value despite its name"
        )
        for path, name in found.items()
    }
    raise UnsafeRewriteError(
        f"the removal of {candidate.key!r} was refused: "
        + "; ".join(f"{os.path.relpath(path)}: {why}" for path, why in sorted(reasons.items())),
        refused=sorted(reasons),
        reasons=reasons,
    )


#: Source suffixes whose declarations of an accessor :func:`_refuse_unproven_accessors` judges.
_KEY_PROOF_SUFFIXES = (".kt", ".kts", ".java")
def _key_constants(roots: list[str], code_key: str) -> frozenset[str]:
    """The names the checkout binds to ``code_key`` (:func:`key_constant_names`), once per flag and run.

    Keyed on the flag alone: a run asks for a flag's constants only while that flag's
    pre-check runs, before its removal writes anything, so the files cannot change
    between two asks."""
    memo = source_index.run_memo("orchestrate.key_constants")
    key = (tuple(roots), code_key)
    if memo is not None and key in memo:
        return memo[key]
    found = frozenset(n.lstrip(".") for n in key_constant_names(roots, code_key))
    if memo is not None:
        memo[key] = found
    return found


def _language_sources_list(roots: list[str], suffixes: tuple[str, ...]) -> list[tuple[str, str]]:
    return [pair for root in roots for pair in _language_sources(root, suffixes)[1]]


def _language_sources(root: str, suffixes: tuple[str, ...]) -> tuple[str, list[tuple[str, str]]]:
    """``(digest, [(path, text)])`` of the files under ``root`` with one of ``suffixes``:
    the digest names their content, so a memo keyed on it is never stale."""
    import hashlib

    digest = hashlib.blake2b(digest_size=16)
    texts: list[tuple[str, str]] = []
    for source in source_index.files(root, suffixes, with_ignored=True):
        path = str(source.path)
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        texts.append((path, text))
        digest.update(path.encode("utf-8", "replace") + b"\0" + text.encode("utf-8", "replace") + b"\0")
    return digest.hexdigest(), texts


#: The key proof's other languages: (profile, the suffixes it judges calls in, the key's
#: positions for an accessor named without one). A Go accessor reads its key first or second.
#: The files whose constants a language's operand can name (a Razor `@code` block's
#: constant is a C# member).
_KEY_CONSTANT_SUFFIXES = {"go": (".go",), "python": (".py",), "csharp": (".cs", ".razor", ".cshtml")}

_KEY_PROFILES = {
    "go": (go_scope.KeyProfile, (".go",), frozenset({0, 1})),
    "python": (wrapper_python.KeyProfile, (".py",), frozenset({0})),
    "csharp": (wrapper_csharp.KeyProfile, (".cs",), frozenset({0})),
}


_OPENFEATURE_REFUSAL = (
    "reads the flag through `{name}`, an OpenFeature read, and your repository implements or registers an "
    "OpenFeature provider or hook, which may answer something other than this flag's value"
)


#: Per key-proof language: a pattern a call of the name must match somewhere in a file's
#: text, whatever else the file holds (None: no such shortcut). Python: the name, then
#: only whitespace, line continuations and comments before the `(`.
_CALL_SPELLINGS = {
    "python": lambda name: re.compile(rf"(?<!\w){re.escape(name)}(?:\s|\\\n|#[^\n]*)*\("),
    "go": lambda name: None,
    "csharp": lambda name: None,
}


#: The way out of a refusal over nothing but a keyword's name (:mod:`flag_cleanup.python_declared_key`).
_DECLARE_POSITION = (
    "; its calls name another flag and only a keyword's name is linked to this one, so if the key is always the first "
    "argument, declare the accessor as `{name}[0]`"
)
#: What a parameter that takes a flag's key is called.
_KEY_PARAMETER = re.compile(r"(?:name|key|(?:flag|feature|toggle|switch|gate)(?:_?(?:name|key|id|slug))?)", re.I)


def _key_is_another_argument(declarations) -> bool:
    """Whether one of an accessor's ``declarations`` names a later parameter as the key's, and
    not its first: ``def has(self, request, name)``."""
    return any(
        not _KEY_PARAMETER.fullmatch(first or "") and any(_KEY_PARAMETER.fullmatch(p or "") for p in rest)
        for first, *rest in (d.parameters for d in declarations if d.parameters)
    )


def _refuse_unproven_accessors(candidate: Candidate, config: Config) -> None:
    """Refuse a flag read through an accessor the repository declares when a
    declaration of it does not hand the key, untouched, to a read.

    ``isEnabled("new-checkout")`` folds to the served value of
    ``new-checkout``. An ``isEnabled`` that queries ``"android_" + key``, or
    answers ``when (key)`` / ``key == "x"`` itself, returns something else,
    and folding the call would write a value the code never had. Kotlin and
    Java declarations are judged by :func:`jvm_entry_accessors.key_refusal`;
    Go, Python and C# ones by :func:`key_proof.key_refusal` with that
    language's profile. A file holding a parsed call of a judged-wrong accessor
    handed the key (or a constant of it) refuses the flag before anything is
    written, naming the declaration and what it does with the key. An accessor
    the repository does not declare is the SDK's and refuses nothing.
    """
    languages = set(config.languages)
    if not config.accessors or not languages & ({"kt", "java"} | set(_KEY_PROFILES)):
        return
    roots = sorted({checkout_root(d) for d in config.directories})
    code_key = config.code_key(candidate.key)
    positions = dict(config.key_positions)
    constants: frozenset[str] | None = None
    reasons: dict[str, str] = {}

    def root_of(path: str) -> str:
        return next((r for r in roots if os.path.abspath(path).startswith(os.path.abspath(r) + os.sep)), roots[0])

    def refuse(path: str, name: str, finding, hand_off=None, hint: str = "") -> None:
        reads = (
            f"reads the flag through `{name}`"
            if hand_off is None
            else f"line {hand_off.line} may hand the flag's key to `{name}` in a form that cannot be folded (`{hand_off.snippet}`)"
        )
        reasons[path] = (
            f"{reads}, and the declaration at {os.path.relpath(finding.path)}:{finding.line} "
            f"{finding.why}, so the call may not return this flag's value{hint}"
        )

    # Kotlin and Java.
    names = [name for name in rule_synthesis.accessors_for("kt", config.accessors) if name not in positions]
    if languages & {"kt", "java"} and names:
        found = {
            path: name
            for path, name in accessor_mentions(roots, code_key, names).items()
            if path.endswith(_KEY_PROOF_SUFFIXES)
        }
        constants = _key_constants(roots, code_key) if found else frozenset()
        for path, name in sorted(found.items()):
            # A parsed call of the accessor handed the key or one of its constants: the
            # folded-text mention only narrows which files are parsed.
            calls = jvm_entry_accessors.key_calls(path, name, code_key, constants)
            if calls is not None and not calls:
                continue
            root = root_of(path)
            if key_proof.openfeature_read_refused(root, "jvm", name):
                reasons[path] = _OPENFEATURE_REFUSAL.format(name=name)
                continue
            finding = jvm_entry_accessors.key_refusal(
                root,
                name,
                kotlin_caller=path.endswith((".kt", ".kts")),
                arities=calls or frozenset(),
                test_caller=jvm_entry_accessors.is_test_path(path, root),
                caller=path,
                receivers=jvm_entry_accessors.key_receivers(path, name, code_key, constants),
            )
            if finding is not None:
                refuse(path, name, finding)

    # Go, Python and C#.
    trusted = frozenset(config.trusted_accessors)
    for language in sorted(languages & set(_KEY_PROFILES)):
        make, suffixes, default = _KEY_PROFILES[language]
        spelled = [
            name
            for name in rule_synthesis.accessors_for(language, config.accessors)
            if isinstance(positions.get(name, 0), int) and (language in ("go", "python") or name not in positions)
        ]
        if not spelled:
            continue
        # One profile per checkout and CONTENT for the run: it holds parsed declarations,
        # so it, and every answer memoised from it, is keyed on a digest of the
        # language's files, and a file a flag's removal changed is never answered from
        # a stale entry.
        profiles = source_index.run_memo("orchestrate.key_profiles")
        if profiles is None:
            profiles = {}
        read = {root: _language_sources(root, suffixes) for root in roots}
        # The files whose names an operand of the language can spell, every checkout's.
        constant_sources: list[tuple[str, str]] | None = None
        reach: python_key_reach.Reach | None = None
        held_cache: dict = {}  # (the same files and key for this flag's whole pre-check)

        def files_with_constants() -> list[tuple[str, str]]:
            nonlocal constant_sources
            if constant_sources is None:
                constant_sources = [pair for r in roots for pair in read[r][1]]
                extra = tuple(x for x in _KEY_CONSTANT_SUFFIXES[language] if x not in suffixes)
                if extra:
                    constant_sources += _language_sources_list(roots, extra)
            return constant_sources

        def bound_to_key() -> set[str]:
            if "direct" not in held_cache:
                held_cache["direct"] = {n.lstrip(".") for n in _direct_key_holders(files_with_constants(), code_key)}
            return held_cache["direct"]

        by_position = python_declared_key.Declared(
            (candidate.key, code_key), bound_to_key,
            lambda p, t: [*(found := _file_bindings(p, t))[0], *((new, old) for old, new in found[1])],
            lambda p, t: _direct_key_holders([(p, t)], code_key),
        )

        def reached() -> python_key_reach.Reach:
            nonlocal reach
            if reach is None:
                reach = python_key_reach.Reach(
                    [pair for r in roots for pair in read[r][1]],
                    code_key,
                    frozenset(spelled),
                    lambda p, judge=profile: judge.is_test(p, root_of(p)),
                    frozenset({candidate.key, code_key}),
                )
            return reach

        def way_out(path: str, text: str, name: str, held: frozenset[str], at: frozenset[int]) -> str:
            """What a refusal of ``path`` adds when the accessor, declared with position 0, would
            leave nothing in the file to refuse; the same questions as the loops below ask."""
            if language != "python" or name in positions or name in config.first_argument_accessors:
                return ""
            if _key_is_another_argument(profile.declarations(root, name)[0]):
                return ""
            calls = profile.key_calls(path, name, code_key, held, at, declared=by_position)
            if calls is None or calls and not (
                trusted
                and trusted_accessors.python_calls_trusted(path, name, code_key, held, at, trusted, root, declared=by_position)
            ):
                return ""
            for found in reached().hand_offs(path, text, name, at, True):
                if trusted and trusted_accessors.python_hand_off_trusted(path, found.accessors, trusted, root):
                    continue
                if profile.hand_off_site(path, found.accessors, name, code_key, held, at, declared=by_position)[0]:
                    return ""
            return _DECLARE_POSITION.format(name=f"+{name}" if reads_as_negative(name) else name)

        for root in roots:
            version, texts = read[root]
            profile = profiles.get((language, root, version))
            if profile is None:
                profile = profiles[(language, root, version)] = make(root)
            for name in spelled:
                at = frozenset({positions[name]}) if name in positions else default
                written_out = language == "python" and (name in positions or name in config.first_argument_accessors)
                declared = {"declared": by_position} if written_out else {}
                # Judge the declarations first: a call is refused only for a failing
                # declaration of its context that its program can load, so a file none of
                # them is visible from is never read, and an accessor with none never is.
                if key_proof.openfeature_read_refused(root, language, name):
                    # A direct read of OpenFeature's, the accessor declared nowhere here:
                    # the repository's own provider or hook may answer it.
                    word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
                    for path, text in texts:
                        if path in reasons or root_of(path) != root or name not in text or not word.search(text):
                            continue
                        calls = profile.key_calls(path, name, code_key, frozenset(), at, None)
                        if calls is None or calls:
                            reasons[path] = _OPENFEATURE_REFUSAL.format(name=name)
                    continue
                failing = key_proof.failing_declarations(profile, root, name, at, version)
                unparsed = "unparsed" in failing
                if not unparsed and not failing["production"] and not failing["test"]:
                    continue
                word = re.compile(rf"(?<!\w){re.escape(name)}(?![\w$])")
                called = _CALL_SPELLINGS[language](name)
                holders: dict[str, frozenset[str]] = {}  # path -> the names it hands the key by
                for path, text in [(p, t) for p, t in texts if name in t and word.search(t)]:
                    if path in reasons or root_of(path) != root or not os.path.exists(path):
                        continue  # (a file an earlier flag's removal deleted calls nothing)
                    test_caller = profile.is_test(path, root)
                    context = failing["test" if test_caller else "production"]
                    if not unparsed and not any(profile.visible(path, d) for d in context):
                        continue
                    opaque: list[str] = []
                    held: frozenset[str] = frozenset()
                    calls = profile.key_calls(path, name, code_key, frozenset(), at, opaque, **declared)
                    if calls is not None and opaque:
                        # A name handed as the key: only the flag's constants say whether it holds it.
                        held = frozenset(key_holders_among(files_with_constants(), code_key, opaque, held_cache))
                        if held:
                            calls = profile.key_calls(path, name, code_key, held, at, **declared)
                    holders[path] = held
                    if calls is not None and not calls:
                        continue
                    if calls is None and called is not None and not called.search(text):
                        continue  # a file that does not parse, but spells no call of the name
                    if trusted and language == "python" and trusted_accessors.python_calls_trusted(
                        path, name, code_key, held, at, trusted, root, **declared
                    ):
                        continue  # every key call is one of the customer's trusted accessors
                    spelled_with = held
                    for position in sorted(calls) if calls else sorted(at):
                        finding = key_proof.key_refusal(
                            profile,
                            root,
                            name,
                            frozenset({position}),
                            frozenset(calls[position]) if calls else frozenset(),
                            test_caller=test_caller,
                            caller=path,
                            version=version,
                            receivers=lambda p=path, n=name, at=frozenset({position}), c=spelled_with: profile.key_receivers(
                                p, n, code_key, c, at
                            ),
                            forms=(
                                profile.key_call_forms(path, name, code_key, held, frozenset({position}))
                                if hasattr(profile, "key_call_forms")
                                else None
                            ),
                            flag_key=code_key,
                        )
                        if finding is not None:
                            refuse(path, name, finding, hint=way_out(path, text, name, held, at))
                            break
                if language != "python" or reasons:
                    continue  # (a flag already refused is not searched further)
                # The key also reaches a call inside another value: a dictionary's entry, a
                # `partial`, a splat, a `parametrize` list.
                for path, text in [(p, t) for p, t in texts if name in t and word.search(t)]:
                    if path in reasons or root_of(path) != root or not os.path.exists(path):
                        continue
                    test_caller = profile.is_test(path, root)
                    context = failing["test" if test_caller else "production"]
                    if not unparsed and not any(profile.visible(path, d) for d in context):
                        continue
                    for hand_off in reached().hand_offs(path, text, name, at, written_out):
                        if trusted and trusted_accessors.python_hand_off_trusted(path, hand_off.accessors, trusted, root):
                            continue
                        left, arities, kinds = profile.hand_off_site(
                            path, hand_off.accessors, name, code_key, holders.get(path, frozenset()), at, **declared
                        )
                        if not left:
                            continue  # a call the loop above judged
                        finding = key_proof.key_refusal(
                            profile, root, name, left, arities, test_caller=test_caller, caller=path,
                            # The memo is per caller, and one file's calls differ in receiver.
                            version=(version, kinds), receivers=lambda k=kinds: k, flag_key=code_key,
                        )
                        if finding is not None:
                            refuse(path, name, finding, hand_off, way_out(path, text, name, holders.get(path, frozenset()), at))
                            break
    if not reasons:
        return
    raise UnsafeRewriteError(
        f"the removal of {candidate.key!r} was refused: "
        + "; ".join(f"{os.path.relpath(path)}: {why}" for path, why in sorted(reasons.items())),
        refused=sorted(reasons),
        reasons=reasons,
    )


def _refuse_ambiguous_code_key(
    candidate: Candidate, config: Config, known_flag_keys: frozenset[str]
) -> None:
    """Refuse a key whose code spelling is another flag's too, or is EXTENDED
    by another token.

    The first is :func:`_unsupported_key_result`'s check, which the remove
    modes have already made; asked again here because ``pr-command``
    regenerates through this transform and not through that function.

    Every search of the code holds the key to a boundary: a neighbouring
    letter, digit, ``_`` or ``-`` means a longer key, so ``new-ui`` never
    matches ``new-ui-shell``. That set was written for Featureflip's own keys,
    which hold no ``.`` or ``:``. A code key that does (``experimental.agents``)
    has a longer sibling those boundaries cannot see:
    ``experimental.agents.beta`` or ``beta.experimental.agents``. The rules
    compare whole literals and cannot confuse them, but a scan that reads
    text (a comment naming the flag, a test title, the residue) would take
    the longer one for this flag. Rather than teach every such scan the
    wider boundary, a flag whose spelling is extended anywhere a run reads
    is refused, naming each line, and nothing is written.

    Asked of the files the residue scan reads, generated directories
    included, since the transform reads those too. It is asked only where an
    alias says a longer key is there: of a dotted spelling ``key-aliases``
    gave this flag, and of a flag (``exp``) whose spelling another alias
    extends (``exp.agents``), whose scans would count every mention of the
    longer flag as one of this one.
    """
    code_key = config.code_key(candidate.key)
    conflict = _code_key_conflict(candidate, config, known_flag_keys)
    if conflict is not None:
        raise UnsafeRewriteError(
            f"flag {candidate.key!r}: {conflict}", refused=(), discarded=()
        )
    key = re.escape(code_key)
    token = r"[A-Za-z0-9_.:-]*"
    # The key after `x.` or `x:`, or followed by `.x` or `:x`, as a whole
    # token otherwise. The surrounding token is matched only to be named.
    extended = re.compile(
        rf"{token}[A-Za-z0-9_][.:]{key}(?![A-Za-z0-9_-]){token}"
        rf"|(?<![A-Za-z0-9_-]){key}[.:][A-Za-z0-9_]{token}"
    )
    # Asked of a dotted spelling `key-aliases` gave this flag, and of any
    # flag, aliased or not, whose spelling another alias EXTENDS (`exp` beside
    # `exp-agents=exp.agents`): either way a longer key is known to be there.
    # Without an alias neither is asked, so nothing changes for a run that
    # sets none.
    own = code_key in config.code_keys() and any(c in code_key for c in ".:")
    longer = any(
        extended.search(other) for other in config.code_keys() if other != code_key
    )
    if not (own or longer):
        return
    reasons: dict[str, str] = {}
    seen: set[str] = set()
    for directory in config.directories:
        for path in source_files(Path(directory), _RESIDUE_SUFFIXES, _SKIP_DIRS):
            resolved = str(path.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if code_key not in text:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                found = extended.search(line)
                if found is None:
                    continue
                reasons[str(path)] = (
                    f"line {number} spells {found.group(0)!r}, which extends the code key "
                    f"{code_key!r} with a '.' or ':', so a scan of the text could not tell "
                    "the two apart. Change `key-aliases` so neither spelling extends the "
                    "other, or add this flag to `ignore`"
                )
                break
    if reasons:
        raise UnsafeRewriteError(
            f"the code key {code_key!r} of flag {candidate.key!r} is extended by another "
            f"token in {len(reasons)} file(s)",
            refused=sorted(reasons),
            discarded=[],
            reasons=reasons,
        )


#: A code spelling that is also a name in every supported language.
_IDENTIFIER = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


#: The :class:`~flag_cleanup.piranha_runner.TransformOutcome` fields whose
#: rows start with a path relative to the directory their pass swept.
_DIRECTORY_RELATIVE_FIELDS = (
    "stranded",
    "bindings",
    "entries",
    "declined",
    "test_doubles",
    "deleted_tests",
    "kept",
    "unresolved",
    "enum_findings",
    "wrapper_findings",
)


def _run_plan(
    plan: list[tuple[str, str, list[str]]],
    candidate: Candidate,
    config: Config,
    known_flag_keys: frozenset[str],
    *,
    entries: bool = True,
) -> list[TransformOutcome]:
    """One transform per ``(directory, language)`` pass in ``plan``, in order.

    A refusal propagates out of the first pass that raises it, so a later pass
    never runs after an earlier one was refused; see :func:`piranha_transform`.

    Each pass reports every row it produces (stranded statements, bindings,
    entries, test doubles, deleted tests, kept files, enum findings,
    unresolved key-constant references and wrapper findings) relative to its
    own directory. They are re-spelled here under that directory, the way the
    residue scan spells the files it finds, so a finding is compared with the
    residue by path, ``src/flags.ts`` in one directory is never taken for
    another's, and one pull request never names a file from two roots.
    """

    def qualify(rows: tuple[tuple, ...], directory: str) -> tuple[tuple, ...]:
        return tuple(
            (os.path.normpath(os.path.join(directory, row[0])), *row[1:]) for row in rows
        )

    # Read before the first pass writes: a `.ts` registry's pass deletes the
    # entry a later `.tsx` pass's tests rely on. See `plan_registry_default`.
    # Everything below searches the code, so it is handed the key as the code
    # spells it, and the project's other keys the same way.
    code_key = config.code_key(candidate.key)
    known_flag_keys = frozenset(config.code_key(key) for key in known_flag_keys)
    if code_key != candidate.key and _IDENTIFIER.match(code_key):
        # An alias spelled as a name (`workspacesEnabled`, `DARK_MODE`) is an
        # unquoted object key or a type member too, and as one it is far more
        # often an ordinary property than a flag-keyed entry. The entry rules
        # would delete `{ darkMode: false }` from any object a candidate file
        # holds, guarded only by the name being spelled nowhere else. So no
        # entry is removed for such a flag: each stays, listed with the
        # files that still name it.
        entries = False
    flag_default = plan_registry_default(plan, code_key)
    reads = plan_reads(plan, code_key, config.accessors)
    outcomes: list[TransformOutcome] = []
    # The files this run rewrites, for the table proof: a call passing the
    # removed key keeps its table entry unless the run folds that call.
    folded = ts_table_keys.RUN_FILES.set(
        frozenset(
            # Plan files are spelled as the transform is handed them (from the
            # working directory, the pass's directory included).
            os.path.realpath(f) for _directory, language, files in plan
            if language in ("ts", "tsx", "js") for f in files
        )
    )
    try:
        _run_passes(plan, candidate, config, known_flag_keys, entries, code_key, flag_default, reads, qualify, outcomes)
    finally:
        ts_table_keys.RUN_FILES.reset(folded)
    return outcomes


def _leaving_accessor_tests(
    run: Callable[[list[str]], TransformOutcome], directory: str, language: str, files: list[str], code_key: str, config: Config
) -> TransformOutcome:
    """``run(files)``, and where it is refused over a Python trusted accessor's own tests, again
    without the files that refused: they hand the accessor the key as test data, and the
    accessor stays. Such a file is left as written and listed. A run that succeeds is not
    touched, and the refusal stands unless the second run stores the flag in an attribute
    (:mod:`flag_cleanup.python_stored_attributes`) and leaves those files as they were."""
    left: list[str] = []
    first: UnsafeRewriteError | None = None
    before: dict[str, bytes] = {}
    while True:
        kept = [f for f in files if f not in left]
        try:
            outcome = run(kept) if kept else TransformOutcome("")
            break
        except UnsafeRewriteError as error:
            refused = {os.path.realpath(p) for p in error.refused}
            own = {
                f: relied for f in files
                if language == "python" and f not in left and os.path.realpath(f) in refused
                and (relied := python_stored_attributes.own_tests(f, directory, code_key, frozenset(config.trusted_accessors)))
                is not None
            }
            if not own:
                raise first or error
            first = first or error
            left += own
            before.update({p: Path(p).read_bytes() for f, relied in own.items() for p in (f, *relied)})
    if first is None:
        return outcome
    module = python_stored_attributes
    if not any(kind == module.STORED_KIND for _, kind, _ in outcome.bindings) or any(
        Path(f).read_bytes() != text for f, text in before.items()
    ):
        raise first
    rows = tuple((os.path.relpath(f, directory), module.OWN_TESTS_KIND, "") for f in left)
    listed = {path for path, kind, _ in outcome.bindings if kind == module.TEST_KIND}
    rows += tuple(
        (path, module.TEST_KIND, module.key_lines(before[f].decode(), code_key))
        for f in left if (path := os.path.relpath(f, directory)) not in listed
    )
    return replace(outcome, bindings=outcome.bindings + rows)


def _run_passes(plan, candidate, config, known_flag_keys, entries, code_key, flag_default, reads, qualify, outcomes) -> None:
    """The passes of :func:`_run_plan`, appending to ``outcomes``."""
    for directory, language, files in plan:
        if not files:
            continue

        def run(paths: list[str], directory: str = directory, language: str = language) -> TransformOutcome:
            return transform_flag(
                directory,
                language,
                code_key,
                candidate.treatment,
                paths=paths,
                accessors=config.accessors,
                known_flag_keys=known_flag_keys,
                gates=config.gates,
                inline_wrappers=config.inline_wrappers,
                flag_default=flag_default,
                read_elsewhere=any(d == directory and lang != language for d, lang in reads),
                entries=entries,
                key_positions=config.key_positions,
                code_keys=config.code_keys(),
                flag_maps=config.flag_maps,
                negated_accessors=config.negated_accessors,
                member_accessors=config.member_accessors,
                ready_members=config.ready_members,
                languages=tuple(config.languages),
            )

        outcome = _leaving_accessor_tests(run, directory, language, files, code_key, config)
        outcomes.append(
            replace(
                outcome,
                **{
                    field: qualify(getattr(outcome, field), directory)
                    for field in _DIRECTORY_RELATIVE_FIELDS
                },
            )
        )


_CSHARP_DIFF_PATH = re.compile(r"^(?:\+\+\+ b|--- a)/.*\.cs$", re.MULTILINE)


def _live_csharp_doubles(
    plan: list[tuple[str, str, list[str]]],
    config: Config,
    flag_key: str,
    treatment: bool,
    outcomes: list[TransformOutcome],
) -> dict[str, str]:
    """``path -> reason`` for each C# file of the plan still holding a mock
    line of the read that may make a test fail (:func:`mock_stubs.live_leftovers`).

    Asked only of a run that rewrote a C# file, and only while no other C#
    file of the plan still performs a real read of the key: a stub of a read
    that still happens is still a stub of something."""
    if not any(_CSHARP_DIFF_PATH.search(o.diff) for o in outcomes if o.diff):
        return {}
    files = [f for _directory, language, paths in plan if language == "csharp" for f in paths]
    accessors = rule_synthesis.accessors_for("csharp", config.accessors)
    texts: dict[str, str] = {}
    for path in dict.fromkeys(files):
        try:
            texts[path] = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    # A verification of every setup may sit in any file (a base class's
    # `Dispose`), so the whole checkout is asked, an unreadable file counting.
    # The same walk finds the names another file may spell the key by (a
    # constant, an enum member), and the files that may spell them in a mock
    # line: a Moq expression tree is no read of a constant, so neither the
    # plan nor the stub passes saw it.
    verified = False
    names: set[str] = set()
    spelled: dict[str, str] = {}
    callee = re.compile(r"\b(?:" + "|".join(re.escape(a) for a in sorted(accessors, key=len, reverse=True)) + r")\s*\(") if accessors else None
    for root in sorted({checkout_root(d) for d in config.directories}):
        for listed in source_index.files(root, {".cs"}, with_ignored=False):
            try:
                text = Path(listed.resolved).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                verified = True
                continue
            if not verified and mock_stubs.verifies_every([text]):
                verified = True
            names |= mock_stubs.cs_key_names(text, flag_key)
            if callee is not None and callee.search(text):
                spelled[str(listed.resolved)] = text
    planned = {str(Path(p).resolve()) for p in texts}
    for resolved, text in spelled.items():
        if resolved not in planned:
            texts[resolved] = text
    key_texts = {path: mock_stubs.cs_key_spellings(text, names) for path, text in texts.items()}
    lefts = {
        path: mock_stubs.live_leftovers(text, flag_key, accessors, treatment, verified, key_texts[path])
        for path, text in texts.items()
    }
    # A file holding such a line is a test's: a mock line it holds may read
    # as a call, so only the others say whether the read still happens.
    # Asked of the plan's files only, as before the checkout-wide walk: a read
    # outside the run is no reason to keep a stub of the read it folds.
    if any(
        not lefts[path] and mock_stubs.performs_a_read(text, "csharp", flag_key, accessors, key_texts[path])
        for path, text in texts.items()
        if str(Path(path).resolve()) in planned
    ):
        return {}
    # A stub the run kept answering the kept value, because a read of the key
    # survives it (`mock_stubs.PINNED_STUB`), is one it decided. A Moq setup,
    # whose mock a verification of every setup may check, is never pinned.
    pinned = {text for o in outcomes for _, kind, text in o.test_doubles if kind == mock_stubs.PINNED_STUB}
    reasons: dict[str, str] = {}
    for path, left in lefts.items():
        left = [line for line in left if not any(text in line for text in pinned)]
        if left:
            reasons[path] = (
                f"still holds `{left[0]}`"
                + (f" and {len(left) - 1} more such line(s)" if len(left) > 1 else "")
                + ": a test double of the read this removal folds, which may make its test take the "
                "branch the removal deletes or expect a call that no longer happens. Resolve or "
                "delete those tests by hand, then run again"
            )
    return reasons


def _live_references(
    config: Config, flag_key: str, engine_skipped: Iterable[str]
) -> tuple[str, ...]:
    """The files that still name ``flag_key`` other than in a comment or a
    test title (see :func:`~flag_cleanup.residue.live_references`).

    Asked with the removal on disk, like :func:`all_unprocessed`, whose list
    this narrows. A file this cannot parse counts as live: keeping a registry
    entry it did not need costs the reviewer one line, deleting one it did
    costs a broken build.
    """
    return live_references(all_unprocessed(config, flag_key, engine_skipped), flag_key)


def _transform_plan(
    candidate: Candidate, config: Config
) -> list[tuple[str, str, list[str]]]:
    """``(directory, language, files)`` for every pass this candidate will make.

    Computed ONCE and then handed to both the snapshot and each
    ``run_piranha`` call. Deriving it twice — once here, once inside the engine
    wrapper — walked and byte-read the entire tree a second time per directory
    per language per candidate, so a 50-candidate run over a large checkout
    paid for a hundred full traversals it already had the answer to.

    A later pass therefore sees the file list as it was BEFORE an earlier
    pass rewrote anything. That is a superset (a rewrite can only remove
    mentions of the key, never add them), which is the safe direction: it is
    the same superset the snapshot covers, and handing the engine a file that
    no longer mentions the key matches no rule.
    """
    passes = [(directory, language) for directory in config.directories for language in config.languages]
    # PHP last: its pass keeps a test's line setting the flag while a view or a
    # script still names it (:mod:`flag_cleanup.php_surviving_reads`).
    passes.sort(key=lambda each: each[1] == "php")
    return [
        (
            directory,
            language,
            _committable(
                directory,
                candidate_files(
                    directory,
                    language,
                    config.code_key(candidate.key),
                    languages=config.languages,
                    accessors=config.accessors,
                    inline_wrappers=config.inline_wrappers,
                ),
            ),
        )
        for directory, language in passes
    ]


def _committable(directory: str, files: list[str]) -> list[str]:
    """``files`` narrowed to the ones a commit could actually carry.

    ``git_ops.commit_changes`` stages with ``--update`` — tracked files only —
    so an untracked, gitignored or submodule-owned file can be rewritten, appear
    in the reported diff, and still be absent from the pull request. That made
    ``--dry-run`` preview more than a real run delivers, which defeats the
    purpose of previewing at all.

    Filtering here rather than in ``piranha_runner`` keeps the engine wrapper
    free of any git knowledge and puts the decision next to the commit whose
    behaviour defines it. It also shrinks the snapshot, since the plan is what
    ``_transform_targets`` is built from.

    A directory git cannot answer for is left ALONE rather than emptied: the
    preflight has already established every configured directory is inside a
    work tree, so a failure here is something unexpected, and treating it as
    "nothing is committable" would silently turn every flag into ``no-changes``.
    """
    if not files:
        return files
    try:
        tracked = git_ops.tracked_files(directory)
    except (git_ops.GitCommandError, git_ops.PreflightError, OSError) as exc:
        logger.warning(
            "could not list tracked files under %s (%s); transforming every "
            "candidate file rather than assuming none are committable",
            directory,
            exc,
        )
        return files
    keep = [path for path in files if os.path.abspath(path) in tracked]
    for path in files:
        if os.path.abspath(path) not in tracked:
            logger.info(
                "skipping %s: git does not track it, so a removal commit "
                "could not include it",
                path,
            )
    return keep


def _transform_targets(plan: list[tuple[str, str, list[str]]]) -> list[str]:
    """Every file ``run_piranha`` could rewrite for this candidate.

    A superset of what the engine actually writes: ``run_piranha`` is passed
    exactly these paths as ``paths_to_codebase``, so nothing outside them can
    be modified, which is what makes a snapshot of it a complete undo.
    """
    return [path for _, _, files in plan for path in files]


def _undo_transform(
    config: Config,
    snapshot: git_ops.WorktreeSnapshot,
    *,
    pending: BaseException | None,
) -> None:
    """Undo everything Piranha wrote, and prove it — unconditionally.

    Runs on success, on no-match, after a caught ``PiranhaTransformError`` and
    after an exception from the ``with`` body: don't rely on today's "Piranha
    validates before writing" guarantee holding under an OOM mid-run.

    Two passes, because neither alone is sufficient:

    1. ``git checkout -- .`` per directory — restores tracked files, and also
       covers the (theoretical) case of a write outside the snapshot.
    2. the snapshot — restores what git did not (an untracked or gitignored
       source file, for which ``git checkout`` exits 0 having done nothing) and
       then re-reads every file to confirm it matches, raising
       :class:`~flag_cleanup.git_ops.WorktreeResetError` if not.

    Ordering matters: git runs first so the snapshot always has the last word.

    ``pending`` is the failure already propagating, if any. A failed undo still
    wins — an unreset tree is more dangerous than any single flag's error — but
    it is raised ``from`` the original and the original is logged, so the real
    cause is never replaced by "the reset failed".
    """
    try:
        for directory in config.directories:
            git_ops.reset_worktree(directory)
        snapshot.restore_and_verify()
    except BaseException as undo_error:
        if pending is None:
            raise
        logger.error(
            "could not undo the transform, and a failure was already in "
            "flight. The undo failure is raised because an unreset tree is "
            "the more dangerous of the two, but the ORIGINAL failure was: %r",
            pending,
        )
        raise undo_error from pending


def _warn_on_unrecognized_status(candidate: Candidate) -> None:
    """Log (not raise) when ``status`` is neither ``Dead`` nor ``Stale``.

    The contract says the API only ever returns those two, but a future
    backend change could add a third value. Nothing downstream crashes on it:
    :func:`is_dead` returns ``False`` for anything unrecognized, so the flag
    gets the safer treatment (a **draft** PR, like ``Stale``) — which is what
    the warning below promises, and is covered by
    ``test_run_treats_an_unrecognized_status_as_the_safer_draft_case``.
    ``candidate.status`` is NOT rewritten here; ``FlagResult.status`` and the
    PR body still carry the raw wire value.
    """
    if candidate.status.strip().lower() not in _RECOGNIZED_STATUSES:
        logger.warning(
            "flag %s has unrecognized status %r from the removal-candidates "
            "API (expected 'Dead' or 'Stale'); treating it as the safer "
            "'Stale' case downstream (its PR opens as a draft)",
            candidate.key,
            candidate.status,
        )


def _unprocessed_references(config: Config, flag_key: str) -> tuple[str, ...]:
    """Files that still mention ``flag_key`` once the rewrite is on disk.

    **Every known source extension, not only the unconfigured ones**, and the
    difference is the whole point of the scan. It used to derive the set from
    ``config.languages`` and look at what those languages do NOT cover, which
    encodes the premise "a configured language means the engine handled every
    occurrence in that file". That premise holds only for occurrences the rules
    can match, and every seed rule in ``rules/*.toml`` is anchored to a flag
    READ — a call whose first argument is the key as a literal. A key that
    appears anywhere else is invisible to them:

    * a registry or map entry (``'my-flag': { default: false },``), which is how
      a typed wrapper around the SDK usually declares its keys;
    * a test that stubs the flag by name (``renderWith({ 'my-flag': true })``),
      and the type annotation that goes with it;
    * a comment, or a string passed to something other than an accessor.

    None of those is a read, so the engine leaves them; all of them are things
    the reviewer has to delete by hand; and under the old rule none of them
    could be reported, because they live in ``.ts``/``.tsx`` files in a run
    configured for ``ts,tsx``. The caveat was silent exactly where the residue
    was, and a partial removal shipped as a clean one.

    **Read AFTER the transform, never before.** The question is about the
    rewritten tree, so a file the engine really did clean does not appear here
    and no rewritten call site is reported back at the customer. Both callers
    run it inside the ``piranha_transform`` window for that reason; running it
    once the context has rolled the edits back would name every file the run
    just fixed. A file the engine cleaned only PARTIALLY still mentions the key
    and is still reported, which is the case no before-and-subtract scheme
    could see.

    **It costs a tree walk it did not used to cost, and that is affordable
    because the tool already pays that price many times over.** With every
    language configured — the default — ``unprocessed_extensions`` returns the
    empty set, so the old scan returned immediately without walking anything at
    all. This one always walks. But ``piranha_runner._candidate_files`` already
    walks the same trees and reads every source file in them ONCE PER
    CONFIGURED LANGUAGE for each candidate, so this adds roughly a thirteenth
    to a cost that is already there, not a new kind of cost. Do not "optimise"
    it by scanning before the transform and subtracting the diff's files: that
    is the partial-rewrite blind spot described above.
    """
    # Deduplicated by resolved path, keeping the first spelling seen.
    # `directories: ., apps/web` is a natural monorepo config and the second is
    # inside the first, so without this one file is counted twice — and the PR
    # body says "2 file(s) still reference this flag" and lists it twice.
    seen: dict[str, str] = {}
    for directory in config.directories:
        for path in _files_matching(Path(directory), _RESIDUE_SUFFIXES, flag_key):
            seen.setdefault(str(path.resolve()), str(path))
    return tuple(seen.values())


#: Server-side templates that no language here rewrites: Twig, Latte, Smarty
#: and Phalcon's Volt (PHP), Jinja and Django's Jinja backend (Python). Their
#: suffix says what they are, so a mention of the key in one is a read.
_TEMPLATE_SUFFIXES = frozenset({".twig", ".latte", ".tpl", ".volt", ".j2", ".jinja", ".jinja2"})
#: ``.html`` and ``.htm`` are templates for Django and for every framework that
#: renders a page itself, and plain static pages for everyone else. They count
#: only when the key sits inside a ``{% … %}`` or ``{{ … }}`` tag.
_PAGE_TEMPLATE_SUFFIXES = frozenset({".html", ".htm"})
_TEMPLATE_TAG = re.compile(r"\{%.*?%\}|\{\{.*?\}\}", re.DOTALL)
#: .NET views: Razor (``.cshtml``, ``.razor``, VB's ``.vbhtml``) and Web Forms
#: (``.aspx``, ``.ascx``, ``.master``). Their code is C# or VB inside markup,
#: which no language here parses, so a read there
#: (``@if (await FeatureManager.IsEnabledAsync("key"))``, the
#: ``<feature name="key">`` tag helper) is never rewritten. Any mention counts,
#: as in a HAML view: the suffix says the file is a template.
_DOTNET_VIEW_SUFFIXES = frozenset({".cshtml", ".razor", ".vbhtml", ".aspx", ".ascx", ".master"})

#: What :func:`_unprocessed_references` reads: every suffix the tool knows, the
#: server templates and .NET views above, and the Ruby no language rewrites. That is views
#: (``.haml``, ``.slim``, ``.jbuilder``), project files (``config.ru``, a ``.gemspec``) and, among
#: files with no suffix, a ``Rakefile``, a ``Gemfile`` or a script with a Ruby
#: shebang. A read in one of them survives every removal, so this caveat is the
#: only place it can surface. They stay out of ``KNOWN_EXTENSIONS``, which also
#: feeds every language's cross-file scans.
_RESIDUE_SUFFIXES = (
    KNOWN_EXTENSIONS
    | source_index.RUBY_SUFFIXES
    | source_index.NO_SUFFIX
    | _TEMPLATE_SUFFIXES
    | _PAGE_TEMPLATE_SUFFIXES
    | _DOTNET_VIEW_SUFFIXES
)


def all_unprocessed(
    config: Config, flag_key: str, engine_skipped: Iterable[str]
) -> tuple[str, ...]:
    """Every file still reading ``flag_key`` that this run did not process.

    Public (no leading underscore): ``pr_command`` regenerates through the
    same path and needs the identical caveat, computed the identical way.

    Two sources, one caveat. :func:`_unprocessed_references` finds files that
    still mention the key once the rewrite is on disk, whatever the reason;
    ``engine_skipped`` holds files the engine could not parse at all,
    quarantined by
    :func:`~flag_cleanup.piranha_runner._quarantine_and_retry` so one file newer
    than its bundled grammar no longer kills the whole flag.

    They are merged rather than reported separately because the customer's
    question is the same for both — "does this pull request really remove the
    flag?" — and the answer has to be one list. Deduplicated by resolved path,
    keeping the first spelling seen, for the reason the extension scan already
    does it: overlapping configured directories can otherwise name one file
    twice.
    """
    seen: dict[str, str] = {}
    for path in (*_unprocessed_references(config, flag_key), *engine_skipped):
        seen.setdefault(os.path.abspath(path), path)
    return tuple(seen.values())


def _not_comment_only(unprocessed: tuple[str, ...], sorted_out: Residue) -> tuple[str, ...]:
    """``unprocessed`` without the files whose every mention is a kept comment."""
    prose = {*sorted_out.comment_only, *sorted_out.generated_comment_only}
    return tuple(path for path in unprocessed if path not in prose)


def _warn_on_unprocessed_references(
    config: Config,
    flag_key: str,
    unprocessed: tuple[str, ...],
    sorted_out: Residue = Residue(),
) -> None:
    # A file whose every mention is in a comment is not unprocessed: the run
    # read it, deleted each comment that named only the flag, and kept the
    # rest because they say something else. Those are logged as what they
    # are, line by line, as the pull request lists them. A test title is not
    # judged that way, so it stays below.
    show = report_paths.displayer(config.directories)
    if sorted_out.comment_lines:
        logger.info(
            "%d comment line(s) still name flag %r and were kept, because each "
            "also says something else — reword them by hand: %s",
            len(sorted_out.comment_lines),
            flag_key,
            "; ".join(
                f"{show(path)}:{line}: {text}" for path, line, text in sorted_out.comment_lines
            ),
        )
    if sorted_out.generated_comment_only:
        logger.info(
            "%d generated file(s) name flag %r only in comments; reword the text in their source "
            "and regenerate them: %s",
            len(sorted_out.generated_comment_only),
            flag_key,
            ", ".join(map(show, sorted_out.generated_comment_only)),
        )
    if sorted_out.refusals:
        logger.info(
            "%d line(s) still spell a refusal message the removal of flag %r deleted; "
            "check whether they are dead: %s",
            len(sorted_out.refusals),
            flag_key,
            "; ".join(f"{path}:{line}: {text}" for path, line, text in sorted_out.refusals),
        )
    if sorted_out.wildcard_stubbed:
        logger.warning(
            "%d test line(s) stub a read the removal of flag %r deleted with a "
            "wildcard key, so they may stub this flag; check them by hand: %s",
            len(sorted_out.wildcard_stubbed),
            flag_key,
            "; ".join(f"{show(path)}: {text}" for path, text in sorted_out.wildcard_stubbed),
        )
    if sorted_out.kept_assertions:
        logger.warning(
            "%d test assertion(s) expect a call with the text of flag %r and were kept, because the call each "
            "matches is another function's; run them: %s",
            len(sorted_out.kept_assertions),
            flag_key,
            "; ".join(f"{show(path)}:{line}: {text}" for path, line, text in sorted_out.kept_assertions),
        )
    unprocessed = _not_comment_only(unprocessed, sorted_out)
    if unprocessed and "go" in config.languages:
        # A Go accessor named without its key's index reads the key first or
        # second only: name the call and the spelling that would read it.
        for path, line, callee, index in go_key_slots.hints(
            unprocessed, flag_key, rule_synthesis.encode_positions(config.accessors, dict(config.key_positions))
        ):
            logger.warning(
                "%s:%d passes flag %r to the accessor `%s` as argument %d (counting from 0), "
                "and a Go accessor is read with its key first or second unless it is named "
                "with the index: add `%s[%d]` to `accessors` to remove this read",
                show(path), line, flag_key, callee, index, callee, index,
            )
    if unprocessed:
        # Deliberately does NOT name a single cause. The list has three sources
        # — an extension no configured language covers, a file the engine could
        # not parse, and (the common one, and the one that used to be invisible)
        # a mention that is not a flag read for any rule to match. It used to
        # say "with unsupported extensions", which reads as nonsense against a
        # `.ts` file in a run configured for `ts`.
        logger.warning(
            "%d file(s) still reference flag %r after the rewrite: the mention "
            "is not a flag read the rules can match (a registry entry, a test "
            "stub, a comment), or the extension is outside the configured "
            "languages (%s), or the transform engine could not parse the file "
            "— see the messages above: %s",
            len(unprocessed),
            flag_key,
            ", ".join(config.languages),
            ", ".join(map(show, unprocessed)),
        )


def sort_residue(
    config: Config, unprocessed: tuple[str, ...], flag_key: str, diff: str = ""
) -> Residue:
    """``unprocessed`` sorted by :func:`~flag_cleanup.residue.classify`, with
    the files outside the swept directories that name the flag beside it,
    and the test lines stubbing a read ``diff`` removed with a wildcard key.

    Public: ``pr_command`` regenerates the body through the same path."""
    return replace(
        classify_residue(unprocessed, flag_key, config.accessors),
        outside=outside_mentions(config, flag_key),
        generated_spelled=generated_spellings(config, flag_key),
        wildcard_stubbed=wildcard_stub_lines(config, diff),
        refusals=refusal_lines(config, diff),
        kept_assertions=ts_key_calls.reported(flag_key) if diff else (),
        unused_trust=ts_trusted_reads.notes(config.directories, config.languages, config.trusted_accessors),
    )


def generated_spellings(config: Config, flag_key: str) -> tuple[str, ...]:
    """Generated files of the checkout that still spell the key, for a run with
    ``flag-maps``: the survivors check does not count them."""
    if not config.flag_maps or not config.directories:
        return ()
    roots = [checkout_root(d) for d in config.directories]
    found = ts_flag_maps.generated_spellings(roots, config.code_key(flag_key), config.flag_maps)
    return tuple(os.path.relpath(path, roots[0]) for path in found)


def refusal_lines(config: Config, diff: str) -> tuple[tuple[str, int, str], ...]:
    """:func:`flag_cleanup.removed_refusals.find` over the whole checkout, for
    the refusal messages ``diff`` deleted."""
    messages = removed_refusals.removed_messages(diff) if diff else ()
    if not messages or not config.directories:
        return ()
    return removed_refusals.find(Path(checkout_root(config.directories[0])).resolve(), messages, _SKIP_DIRS | _GENERATED_DIRS)


def wildcard_stub_lines(config: Config, diff: str) -> tuple[tuple[str, str], ...]:
    """:func:`flag_cleanup.wildcard_stubs.find` over the swept directories,
    for the read callees ``diff`` removed a call of. Deduplicated by resolved
    path, like the residual scan, for overlapping directories."""
    names = (
        wildcard_stubs.removed_reads(diff, (*config.accessors, *config.negated_accessors))
        if diff
        else frozenset()
    )
    if not names:
        return ()
    seen: dict[str, Path] = {}
    for directory in config.directories:
        for path in source_files(Path(directory), wildcard_stubs.SUFFIXES, _SKIP_DIRS | _GENERATED_DIRS):
            seen.setdefault(str(path.resolve()), path)
    return wildcard_stubs.find(seen.values(), names)


def outside_mentions(config: Config, flag_key: str) -> tuple[str, ...]:
    """Files of the checkout outside every configured directory that name
    ``flag_key``, relative to the checkout root and sorted.

    Report only. Nothing outside ``directories`` is read by the transform or
    edited, which is right, but it means the pull request's silence about a
    file there would read as "no mention left". One ``git grep`` asks the
    whole checkout: tracked files and untracked ones git does not ignore,
    any type of text file (a ``README`` that names the flag counts), binary
    files skipped. Each hit is then held to the same key boundary as the
    in-scope scan (:func:`_mentions_flag_key`), so ``new-ui`` does
    not report ``new-ui-shell``, and the same skipped directories,
    so build output does not either. Outside a git checkout, or if git
    fails, nothing is reported.
    """
    if not config.directories:
        return ()
    root = Path(checkout_root(config.directories[0])).resolve()
    swept = [Path(directory).resolve() for directory in config.directories]
    if root in swept:
        return ()
    try:
        result = subprocess.run(
            ["git", "grep", "-l", "-I", "-z", "--untracked", "-F", "-e", flag_key],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except OSError:
        return ()
    if result.returncode not in (0, 1):
        # 1 is "nothing matched"; anything else is git failing.
        return ()
    found: list[str] = []
    for relative in sorted(r for r in result.stdout.decode("utf-8", "surrogateescape").split("\0") if r):
        parts = Path(relative).parts
        if any(part in _SKIP_DIRS or part in _GENERATED_DIRS for part in parts[:-1]):
            continue
        path = root / relative
        resolved = path.resolve()
        if any(resolved == directory or directory in resolved.parents for directory in swept):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _mentions_flag_key(text, flag_key):
            found.append(relative)
    return tuple(found)


def _mentions_flag_key(text: str, flag_key: str) -> bool:
    """Whether ``text`` references ``flag_key`` as a whole token.

    A bare substring test is fine in ``piranha_runner._candidate_files``, where
    it is only a prefilter and the rules decide. Here the answer is rendered in
    the PR body as "N file(s) still reference this flag and were not processed",
    so a false hit is a scary, wrong caveat attached to a complete removal —
    and short keys make that the common case, not the rare one: `search` matches
    `searchParams`, `new-ui` matches `new-ui-shell`.

    Boundaries are non-word characters rather than `\\b`, because a flag key may
    legitimately start or end with `-` (`\\b` does not fire between a space and a
    hyphen, so `\\bnew-ui\\b` misbehaves at the leading edge). `[A-Za-z0-9_-]`
    matches `ensure_supported_key`'s allow-list, so a neighbouring character
    from that set means this is a LONGER key, not this one.
    """
    pattern = rf"(?<![A-Za-z0-9_-]){re.escape(flag_key)}(?![A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _files_matching(root: Path, extensions: Iterable[str], flag_key: str) -> list[Path]:
    """Files under ``root`` with one of ``extensions`` whose text mentions the key.

    A file with no suffix counts only when it holds Ruby (a ``Rakefile``, a
    ``bin/`` script with a Ruby shebang): a ``Makefile`` or a shell script is
    configuration, which the scan does not read under any suffix either.

    The *question* is deliberately not ``piranha_runner._candidate_files``'s:
    that one is keyed on a language and prefilters with a substring, while this
    one is for the extensions no language covers and must be exact (see
    :func:`_mentions_flag_key`). Only the enumeration is shared, and it is
    shared precisely so the two skip lists cannot drift apart again.
    """
    hits: list[Path] = []
    for path in source_files(root, extensions, _SKIP_DIRS | _GENERATED_DIRS):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not path.suffix and not ruby_owner_reach.is_ruby(path, text):
            continue
        if not _mentions_flag_key(text, flag_key):
            continue
        if path.suffix in _PAGE_TEMPLATE_SUFFIXES and not any(
            _mentions_flag_key(tag, flag_key) for tag in _TEMPLATE_TAG.findall(text)
        ):
            continue  # a static page, or a template whose tags do not hold the key
        hits.append(path)
    return hits
