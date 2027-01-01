"""Re-run the transform for the flag whose removal pull request was commented on.

`remove` mode opens one pull request per dead flag and, by design, never opens
a second: `github_ops.already_handled` counts a CLOSED pull request too,
because re-proposing a removal a customer turned down is worse than proposing
nothing. That is right for a schedule, and it leaves no way for a human to say
"actually, do that one again" — which is what this mode is.

**Which flag, without an input.** `github_ops.removal_branch` is a documented
bijection, so the branch a removal pull request already carries encodes its
flag key losslessly, and `flag_key_from_branch` inverts it with an exact
re-encode check. The pull request the comment is on therefore names the flag:
there is nothing to type and no way to aim a re-run at a different one.
`archive.py` resolves its flag the same way.

**Why it regenerates from base.** Re-running the transform on the pull
request's own branch would need no force push at all — and produces nothing.
Seed rules are synthesized per flag from a call site naming the key as a
string literal (`rule_synthesis`), so on a branch where the previous run
already deleted those call sites nothing seeds and the diff comes back empty.
The regeneration has to start from a tree that still reads the flag, which is
exactly the checkout `actions/checkout` hands an `issue_comment` run: the base
branch. `ensure_head_on_base` therefore passes here unchanged — HEAD *is* the
base — and it is called with the PULL REQUEST's own base, not the configured
one, so a pull request targeting some other branch is refused rather than
regenerated against the wrong tree.

**What it never does.** It does not delete the branch. `orchestrate` deletes a
pushed branch when a run opened no pull request, to stop an orphan wedging the
flag forever — but here the branch already HAS a pull request, and deleting a
pull request's head branch closes it. Since `already_handled` counts closed
pull requests, that would retire the flag permanently: a failure strictly
worse than the one it was recovering from.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from flag_cleanup.failing_assertions import FLAG_VALUE_ASSERTION
from flag_cleanup import python_stored_attributes, ts_title_state
from flag_cleanup.indirect_assertions import TEST_TO_RUN
from flag_cleanup.python_assigned_pins import REPLACING_TEST
from flag_cleanup.python_flag_overrides import OVERRIDING_TEST
from flag_cleanup import (
    ruby_reports,
    constant_wrappers,
    cross_file_keys,
    constant_args_csharp,
    constant_method_csharp,
    passthrough_csharp,
    forwarder_csharp,
    git_ops,
    github_ops,
    go_setters,
    inert_calls,
    inert_load,
    orchestrate,
    pr_content,
    source_index,
    ts_isolation,
    ts_key_mocks,
    ts_key_names,
    ts_workspace,
    trusted_loggers,
    trusted_sources,
    ts_trusted_reads,
    call_site_comments,
    comment_sentences,
    stale_comments,
)
from flag_cleanup.client import Candidate, FeatureflipClient
from flag_cleanup.config import Config, STALENESS_VALUES
from flag_cleanup.github_ops import GitHubApi, GitHubEnv, flag_key_from_branch
from flag_cleanup.pr_event import PullRequestComment, commented_pull_request
from flag_cleanup.run_context import github_env_from
from flag_cleanup.residue import Residue
from flag_cleanup.python_patches import DeletedClass
from flag_cleanup.kt_unread_entries import ENUM_DATA_PATH, REMOVED_ENUM_BRANCH, REMOVED_ENUM_ENTRY
from flag_cleanup.removed_state_tests import REMOVED_STATE_MIXED_TEST, REMOVED_STATE_TEST
from flag_cleanup.discarded_calls import DISCARDED_CALL, HOISTED_CALL
from flag_cleanup.ts_argument_effects import ASSUMED_CONTEXT, DROPPED_CALL
from flag_cleanup.argument_effects import DROPPED_INOUT
from flag_cleanup.inert_calls import DECLARED_CALL, HOOK_CALL, HOOK_CALL_KEPT
from flag_cleanup.inert_load import DECLARED_LOAD
from flag_cleanup.ts_test_providers import UNWRAPPED_PROVIDER
from flag_cleanup.mock_stubs import ACCESSOR_MODULE_MOCK, INERT_OVERRIDE, KEY_MODULE_MOCK, KEPT_VALUE_TEST, OTHER_FLAGS_TEST, PINNED_STUB, TEST_CLASS, TEST_DEFINITION
from flag_cleanup.ts_tests import (
    IDENTICAL_TEST, OFF_BRANCH_TEST, REMOVED_DEFAULT, RENAMED_TEST, STALE_HELPER, STALE_PREMISE, STALE_TITLE,
    VACUOUS_ASSERTION,
)

logger = logging.getLogger(__name__)

#: The mention a command must start with. Not configurable: a customer who
#: could rename it would also have to keep every reply and every line of the
#: README in step with it, and there is nothing to gain.
COMMAND_PREFIX = "@featureflip-cleanup"

#: Regenerate, refusing if a human has committed to the branch.
COMMAND_RERUN = "rerun"
#: Regenerate over those commits anyway. The escape hatch is a different word
#: a human types on the pull request rather than a workflow input, because an
#: input is set once and then applies to every future run in silence.
COMMAND_RECREATE = "recreate"
COMMANDS = (COMMAND_RERUN, COMMAND_RECREATE)

#: Attribute stamped onto any exception that escapes a run which had ALREADY
#: replaced the pull request's branch.
#:
#: The force-push is not the last thing this mode does: the `PATCH` that
#: rewrites the title and body comes after it, so does the reply, and so does
#: the worktree restore in `_regenerate`'s `finally`. Every one of those can
#: fail with the branch already rewritten — a token without
#: `pull-requests: write`, a 422, a locked pull request, a refused undo — and
#: the failure reply's most actionable sentence is whether anything was
#: pushed. Without this marker that sentence read "Nothing was pushed" on all
#: of them, which is precisely backwards: the branch is gone and the pull
#: request's description still narrates the diff it used to hold.
FORCE_PUSHED_ATTR = "flag_cleanup_force_pushed"

#: Attribute stamped onto any exception that escapes a run whose `PATCH` had
#: ALSO landed — so the pull request's title and body already describe the new
#: diff and only the run's own tail failed.
#:
#: Needed because the marker above is BINARY while the outcome has three
#: states, and the third is the one that matters most. `snapshot.verify()`, the
#: `restore_ref`, `reset_worktree`, `ledger.restore()` and the reply POST all
#: come after the `PATCH`, so a run can reach the failure reply with the branch
#: replaced AND the pull request correctly updated. Reporting that as "the pull
#: request could not be updated, so its description still describes the
#: previous diff" is false twice over, and it points the reader at the pull
#: request when a refused undo means the thing to look at is their CHECKOUT —
#: which is exactly why `__main__` keeps a traceback for that failure rather
#: than summarising it.
PULL_REQUEST_UPDATED_ATTR = "flag_cleanup_pull_request_updated"

#: Attribute stamped onto any exception that escapes a run which had REOPENED
#: a closed pull request.
#:
#: The reopen is its own write, made before the push (see `_regenerate` for
#: why it cannot ride on the `PATCH` after it), so a push that then fails
#: leaves the pull request open at its previous head. That is deliberate — it
#: is not closed again — and the reply is the only place the person who typed
#: the command learns it.
PULL_REQUEST_REOPENED_ATTR = "flag_cleanup_pull_request_reopened"


def branch_was_force_pushed(exc: BaseException) -> bool:
    """Whether ``exc`` escaped a run that had already replaced the branch.

    Read by ``__main__`` when it composes the failure reply. An attribute on
    the exception rather than a return value because the information has to
    survive the stack unwinding — which is the only way this fact ever reaches
    a caller.
    """
    return getattr(exc, FORCE_PUSHED_ATTR, False) is True


def pull_request_was_updated(exc: BaseException) -> bool:
    """Whether ``exc`` escaped a run whose ``PATCH`` had also landed.

    Only ever meaningful alongside :func:`branch_was_force_pushed` — the
    `PATCH` is unreachable before the push — so the reply reads them as a
    sequence rather than as two independent facts.
    """
    return getattr(exc, PULL_REQUEST_UPDATED_ATTR, False) is True


def pull_request_was_reopened(exc: BaseException) -> bool:
    """Whether ``exc`` escaped a run that had reopened a closed pull request.

    Independent of the other two markers: the reopen comes BEFORE the push, so
    it can be the only write that landed.
    """
    return getattr(exc, PULL_REQUEST_REOPENED_ATTR, False) is True


@dataclass(slots=True)
class _RemoteWrites:
    """How far the run got through the two writes it makes to the customer's
    repository, readable after the stack unwinds past them.

    Passed down rather than returned for the same reason as the attributes
    above: the paths that need it are the ones where nothing is returned at
    all. Owned by :func:`_run` so the marking happens in one place, which
    keeps the `try`/`finally` in :func:`_regenerate` — already the most
    delicate block in this module — exactly as it was.

    Each field is set immediately after its own call RETURNS, never before it
    is attempted: a field set ahead of the call it describes would report a
    write that had failed, which is the same class of lie the whole record
    exists to stop telling.
    """

    reopened: bool = False
    pushed: bool = False
    patched: bool = False


@dataclass(frozen=True, slots=True)
class PrCommandResult:
    """What one pr-command run did, for a single reportable line."""

    action_taken: str
    detail: str
    key: str | None = None
    pull_request: int | None = None
    diff: str = ""


def parse_command(body: str) -> str | None:
    """The command in ``body``, or ``None``.

    A command must be a WHOLE LINE — the mention, whitespace, one known verb,
    nothing else — matched case-insensitively. Prose that merely names it
    ("we should @featureflip-cleanup rerun this next week") does not fire it,
    and neither does a backticked mention, because a line beginning with a
    backtick does not begin with the mention.

    Deliberately strict about the trailing text: "@featureflip-cleanup rerun
    please" is a person talking, and guessing that they meant the command is
    the sort of helpfulness that force-pushes a branch nobody asked about.

    Only lines the comment SHOWS as text are read: a line inside a fenced or
    indented code block is a command being explained ("to discard this,
    comment ``@featureflip-cleanup recreate``"), and one inside an HTML comment
    is not rendered at all. See :func:`_rendered_text_lines`.
    """
    for line in _rendered_text_lines(body):
        stripped = line.strip()
        lowered = stripped.lower()
        if not lowered.startswith(COMMAND_PREFIX):
            continue
        # Require a boundary character (or end of line) right after the
        # mention — without this, "@featureflip-cleanuprerun" (no space)
        # would slice at len(COMMAND_PREFIX) and parse as `rerun`.
        rest = stripped[len(COMMAND_PREFIX) :]
        if rest and not rest[0].isspace():
            continue
        verb = rest.strip().lower()
        if verb in COMMANDS:
            return verb
    return None


# A fence opener: up to any indentation, three or more backticks or tildes. A
# backtick fence's info string cannot itself hold a backtick, which is what
# keeps a one-line ```...``` (inline code) from opening a block.
_FENCE_OPEN = re.compile(r"^\s*(?:(`{3,})[^`]*|(~{3,}).*)$")
_HTML_COMMENT = re.compile(r"<!--.*?-->")


def _rendered_text_lines(body: str) -> Iterator[str]:
    """The lines of ``body`` that are neither code nor inside an HTML comment.

    Errs towards treating a line as code: a fence opener is recognised at any
    indentation, and any line indented four columns or more is skipped even
    where Markdown would fold it into the paragraph above. The cost of that is
    a command that does not fire and says so (``not-a-command``); the cost of
    the opposite is a command nobody issued.
    """
    fence = ""
    in_comment = False
    for line in body.splitlines():
        if fence:
            # Closed only by the same character, at least as many, and
            # nothing after it; an unclosed fence runs to the end.
            closing = line.strip()
            if closing.startswith(fence) and closing == closing[0] * len(closing):
                fence = ""
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        opener = _FENCE_OPEN.match(line)
        if opener:
            fence = opener.group(1) or opener.group(2)
            continue
        if "<!--" in _HTML_COMMENT.sub("", line):
            # Opens a comment this line does not close. The line itself still
            # carries the marker, so it can never be a whole-line command.
            in_comment = True
            continue
        expanded = line.expandtabs(4)
        if len(expanded) - len(expanded.lstrip(" ")) >= 4:
            continue
        yield line


def run_pr_command(
    config: Config,
    env: Mapping[str, str] | None = None,
    *,
    gh: GitHubApi | None = None,
    github: GitHubEnv | None = None,
    client: object | None = None,
) -> PrCommandResult:
    """Act on the command in the comment that triggered this run.

    ``gh``/``github``/``client`` are injectable so tests never open a socket.

    Raises :class:`~flag_cleanup.pr_event.PullRequestEventError` when the
    workflow is wired wrongly, and the ``github_ops``/``git_ops`` errors when
    an operation is refused. Nothing here is caught and turned into a green
    run: a command a human typed and watched must not report success it did
    not have.
    """
    comment = commented_pull_request(env)
    if comment is None:
        return PrCommandResult(
            action_taken="not-a-pull-request",
            detail="the comment was left on an issue, so there is nothing to re-run",
        )

    command = parse_command(comment.body)
    if command is None:
        return PrCommandResult(
            action_taken="not-a-command",
            detail=f"the comment carries no `{COMMAND_PREFIX}` command",
            pull_request=comment.number,
        )

    resolved_github = github if github is not None else github_env_from(env)
    owns_gh = gh is None
    resolved_gh = (
        gh
        if gh is not None
        else GitHubApi(resolved_github.token, api_url=resolved_github.api_url)
    )
    try:
        return _run(config, comment, command, resolved_gh, resolved_github, client)
    finally:
        if owns_gh:
            resolved_gh.close()


def _run(
    config: Config,
    comment: PullRequestComment,
    command: str,
    gh: GitHubApi,
    github: GitHubEnv,
    client: object | None,
) -> PrCommandResult:
    repo = github.repository

    permission = github_ops.actor_permission(gh, repo, comment.commenter)
    if permission not in github_ops.WRITE_PERMISSIONS:
        # SILENT: no reply, exit 0. `issue_comment` fires for anyone who can
        # comment, which on a public repository is anyone at all — a reply
        # here would turn this into an amplifier for whoever types the mention.
        logger.info(
            "ignoring a %s command from %s: permission %r is not enough",
            command,
            comment.commenter,
            permission,
        )
        return PrCommandResult(
            action_taken="not-permitted",
            detail=(
                f"{comment.commenter} does not have write access, so the "
                f"{command} command was ignored"
            ),
            pull_request=comment.number,
        )

    pull = github_ops.pull_request(gh, repo, comment.number)

    key = flag_key_from_branch(pull.head_ref)
    if key is None:
        return _reply(
            gh,
            repo,
            comment.number,
            PrCommandResult(
                action_taken="not-a-removal-branch",
                detail=(
                    f"`{pull.head_ref}` was not opened by this Action, so there "
                    "is no flag to re-run"
                ),
                pull_request=comment.number,
            ),
        )

    if key in config.ignore:
        # `ignore` is documented as the way to silence a flag this Action
        # refuses to process — an allowlist (`flags`) must not resurrect it,
        # and neither may a comment command: that would let anyone with write
        # access reach back around a decision already made in the workflow's
        # own configuration. Checked before the merged/foreign-commit/
        # candidate checks below, mirroring `orchestrate._process_candidate*`,
        # where `ignore` is also the very first thing asked.
        return _reply(
            gh,
            repo,
            comment.number,
            PrCommandResult(
                action_taken="rerun-ignored",
                detail=(
                    f"`{key}` is in this workflow's `ignore` list, so the "
                    f"{command} command was refused. Remove it from `ignore` "
                    "first if you want this flag regenerated. Nothing was pushed"
                ),
                key=key,
                pull_request=comment.number,
            ),
        )

    if pull.merged:
        return _reply(
            gh,
            repo,
            comment.number,
            PrCommandResult(
                action_taken="rerun-merged",
                detail=(
                    f"this pull request already merged, so `{key}` is gone from "
                    "the base branch and there is nothing left to remove"
                ),
                key=key,
                pull_request=comment.number,
            ),
        )

    if command == COMMAND_RERUN:
        commits = github_ops.branch_commits(gh, repo, pull.base_ref, pull.head_ref)
        foreign = github_ops.foreign_commits(commits, git_ops.BOT_EMAIL)
        if foreign:
            # Nothing has been pushed at this point and nothing will be.
            named = ", ".join(f"`{sha[:12]}`" for sha in foreign)
            return _reply(
                gh,
                repo,
                comment.number,
                PrCommandResult(
                    action_taken="rerun-refused",
                    detail=(
                        f"{len(foreign)} commit(s) on `{pull.head_ref}` were not "
                        f"made by this Action ({named}), and a re-run replaces the "
                        f"branch. Nothing was pushed. Comment "
                        f"`{COMMAND_PREFIX} {COMMAND_RECREATE}` to regenerate "
                        f"anyway — those commits will be lost. Full SHAs: "
                        f"{', '.join(foreign)}"
                    ),
                    key=key,
                    pull_request=comment.number,
                ),
            )

    owns_client = client is None
    active = client if client is not None else FeatureflipClient(config.api_url, config.api_token)
    try:
        found = _find_candidate(active, config, key)
        # Read here, inside the client's lifetime, because the transform needs
        # it and the transform runs after this block closes. Skipped when the
        # flag is not a candidate: that run is about to refuse and has nothing
        # to spend a second request on.
        #
        # `orchestrate`'s own helper, not a second call to `client.flag_keys`:
        # a failure to fetch this list must DEGRADE (the flag-keyed entries are
        # reported instead of removed), never abort. A private copy of that
        # policy here would be free to drift into failing the command on an API
        # hiccup, and the regenerated removal would then differ from the one
        # that opened the pull request for a reason nobody could see.
        known_flag_keys = (
            orchestrate.fetch_known_flag_keys(active, config)
            if found is not None
            else frozenset()
        )
    finally:
        if owns_client:
            active.close()

    if found is None:
        return _reply(
            gh,
            repo,
            comment.number,
            PrCommandResult(
                action_taken="rerun-not-a-candidate",
                detail=(
                    f"`{key}` is not among the removal candidates for "
                    f"`{config.org}/{config.project}` in either tier "
                    f"({', '.join(STALENESS_VALUES)}). It may have been archived, "
                    "deleted, or brought back into use. Nothing was pushed"
                ),
                key=key,
                pull_request=comment.number,
            ),
        )

    candidate, tier = found
    if candidate.blocked_by:
        # The scheduled run holds this pull request for the same reason; a
        # command must not regenerate or re-ready it out of order.
        return _reply(
            gh,
            repo,
            comment.number,
            PrCommandResult(
                action_taken="rerun-blocked",
                detail=(
                    f"`{key}` is still a prerequisite of "
                    f"{', '.join(f'`{k}`' for k in candidate.blocked_by)}. Remove and "
                    "archive those flags first, then run this command again. "
                    "Nothing was pushed"
                ),
                key=key,
                pull_request=comment.number,
            ),
        )
    written = _RemoteWrites()
    try:
        return _regenerate(
            config,
            comment,
            command,
            gh,
            github,
            pull,
            candidate,
            tier,
            known_flag_keys,
            written,
        )
    except BaseException as exc:
        # `BaseException`, because a cancelled workflow (Actions sends SIGINT)
        # between the push and the `PATCH` leaves exactly the same half-done
        # state a `GitHubApiError` does.
        if written.pushed:
            setattr(exc, FORCE_PUSHED_ATTR, True)
            # And the marker `__main__` reads to decide exit 2 vs exit 1, for
            # the reason `orchestrate` set it: exit 2 is DOCUMENTED as "nothing
            # was modified", and once the branch is replaced that is no longer
            # true. It matters for one narrow path and the path is real —
            # `reset_worktree` in `_regenerate`'s `finally` resolves each
            # configured directory through `git_ops.work_dir`, which raises
            # `PreflightError` if one vanished under the run. Without this, a
            # directory deleted mid-run reported the same exit code as a
            # checkout the preflight refused before touching anything.
            setattr(exc, orchestrate.RUN_STARTED_ATTR, True)
        if written.patched:
            setattr(exc, PULL_REQUEST_UPDATED_ATTR, True)
        if written.reopened:
            setattr(exc, PULL_REQUEST_REOPENED_ATTR, True)
            # A reopen alone already falsifies exit 2's "nothing was
            # modified": the pull request changed state even when the push
            # behind it then failed.
            setattr(exc, orchestrate.RUN_STARTED_ATTR, True)
        raise


def _regenerate(
    config: Config,
    comment: PullRequestComment,
    command: str,
    gh: GitHubApi,
    github: GitHubEnv,
    pull: github_ops.PullRequest,
    candidate: Candidate,
    tier: str,
    known_flag_keys: frozenset[str],
    written: _RemoteWrites,
) -> PrCommandResult:
    """Rebuild the diff from base and put it on the branch.

    The checkout is the BASE branch — ``actions/checkout`` gives an
    ``issue_comment`` run the default branch, and the pull request's branch is
    never checked out, only pushed to. ``ensure_head_on_base`` is therefore
    satisfied by construction; it is called anyway, against the PULL REQUEST's
    base rather than the configured one, because a pull request targeting some
    other branch would otherwise be regenerated against a tree this run never
    saw.

    Everything that composes the pull request comes from the same functions
    the scheduled run composes it with, given the same arguments — the
    transform through :func:`~flag_cleanup.orchestrate.piranha_transform`, the
    caveat through :func:`~flag_cleanup.orchestrate.all_unprocessed`, the
    description through :func:`~flag_cleanup.pr_content.pr_body`. An argument
    dropped here is a field that silently disappears from the customer's pull
    request on a re-run, so this call site mirrors the one that opened it.
    """
    key = candidate.key
    repo = github.repository
    # The SAME preflight `orchestrate.run` opens with, and it is load-bearing
    # in a way it is not there. This mode commits every configured directory
    # and FORCE-PUSHES the result over a pull request's branch, then resets
    # the worktree in the `finally` below: without `ensure_clean`, an
    # uncommitted edit a customer happened to have in their checkout is
    # committed under a `chore: remove feature flag ...` message, published
    # over their pull request, and then destroyed locally by that reset.
    # `remove` mode is immune only because it refuses to start; nothing but
    # this call makes the same true here.
    #
    # The whole preflight rather than `ensure_clean` alone, for two more
    # reasons that bite on this path exactly as they do on that one:
    # `ensure_work_tree` turns a mistyped directory into a refusal instead of
    # a raw git error out of `head_sha` two lines down, and
    # `ensure_one_repository` covers the pathspec `commit_changes` builds from
    # every configured directory against the FIRST one's repository. Sharing
    # the function is also what stops the two entry points drifting apart
    # about what "safe to operate in" means.
    #
    # Placed at the top of the REGENERATION rather than at the top of the
    # mode, on purpose. Everything upstream of here is a read or a reply --
    # the permission check (whose silence for a non-writer is deliberate, and
    # which a raise ahead of it would turn into an amplifier), and the
    # `ignore`/merged/foreign-commit refusals, each of which has a better
    # answer to give than a git error. This is the last statement before the
    # transform, so it still refuses before anything is transformed,
    # committed or pushed.
    orchestrate.preflight(config)
    repo_dir = git_ops.work_dir(config.directories[0])
    # `base_is_configured_input=False`: `pull.base_ref` is THIS pull request's
    # own base, not the workflow's `base-branch` input, so a refusal here must
    # not tell the customer to change that input — see
    # `github_ops.ensure_head_on_base`'s docstring.
    github_ops.ensure_head_on_base(
        gh, repo, pull.base_ref, git_ops.head_sha(repo_dir), base_is_configured_input=False
    )

    ledger = git_ops.OwnershipLedger()
    original_ref = git_ops.current_ref(repo_dir)
    created_branch = False
    snapshot: git_ops.WorktreeSnapshot | None = None
    try:
        with source_index.run_scope(), inert_load.declaring(
            config.side_effect_free_modules
        ), inert_calls.declaring(
            config.side_effect_free_calls
        ), go_setters.declaring(config.test_setters), ts_key_names.declaring(
            config.code_keys()
        ), ts_workspace.following(
            config.workspace_packages == "follow"
        ), ts_workspace.declaring_built(config.built_workspace_packages), trusted_loggers.declaring(config.trusted_loggers), trusted_sources.declaring(config.trusted_sources), ts_trusted_reads.declaring(config.trusted_accessors), ts_key_mocks.isolating(
            config.isolated_test_mocks
        ), ts_isolation.declaring(config.isolated_test_files), ts_isolation.declaring_independent(
            config.independent_test_files
        ), orchestrate.piranha_transform(
            candidate, config, ledger, known_flag_keys
        ) as (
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
            if transform_error is not None:
                # Not turned into a reply: a refused transform is the one
                # outcome where the branch, the pull request and the customer's
                # code are all still exactly as they were, and the reason is a
                # multi-line engine or gate message that belongs in the job log
                # rather than compressed into a comment. Raising keeps the run
                # red, which is the module's contract for everything it cannot
                # complete.
                raise transform_error
            unprocessed = orchestrate.all_unprocessed(config, config.code_key(key), unprocessable)
            residue = orchestrate.sort_residue(config, unprocessed, config.code_key(key), diff)
            wrappers = pr_content.without_inlined(
                constant_wrappers.find_constant_wrappers(diff, config.directories),
                wrapper_findings,
            )
            if not diff:
                # Loud, not silent: an open pull request is proposing a removal
                # the code no longer needs. Nothing is pushed and the pull
                # request is not touched — in particular the branch is left
                # alone, because deleting it would close the very pull request
                # this is telling a human to look at.
                return _reply(
                    gh,
                    repo,
                    comment.number,
                    PrCommandResult(
                        action_taken="rerun-empty",
                        detail=(
                            f"regenerating `{key}` from `{pull.base_ref}` produced "
                            "an empty diff — nothing in the configured directories "
                            "reads this flag any more. The branch and this pull "
                            "request are unchanged; it can be closed"
                        ),
                        key=key,
                        pull_request=comment.number,
                    ),
                )

            if config.dry_run:
                # No branch, no commit, no push, no PATCH: a dry run proves
                # the regeneration would succeed and stops there. `diff` was
                # already computed above by the same transform a real run
                # uses, so this reports the real regeneration's shape rather
                # than a separate, possibly-drifting preview of it.
                #
                # An input literally named `dry-run` being silently ignored on
                # the one destructive path in this tool is not a documentation
                # gap to paper over — a customer who carries `dry-run: true`
                # over from their `remove` workflow, which is a completely
                # reasonable habit, must not get a real force-push for it.
                commits = github_ops.branch_commits(gh, repo, pull.base_ref, pull.head_ref)
                draft_note = _draft_note(pull, candidate)
                caveats = _dry_run_caveats(
                    unprocessed, stranded, bindings, entries, declined,
                    test_doubles, residue, deleted_tests, wrappers, kept, unresolved,
                    enum_findings, wrapper_findings,
                )
                return _reply(
                    gh,
                    repo,
                    comment.number,
                    PrCommandResult(
                        action_taken="rerun-dry-run",
                        detail=(
                            f"regenerating `{key}` from `{pull.base_ref}` would "
                            f"force-push `{pull.head_ref}` ({command}), replacing "
                            f"{len(commits)} existing commit(s) on it. Nothing was "
                            "pushed and this pull request was not updated. The "
                            f"flag is in the `{tier}` tier."
                            + (f" {draft_note.strip()}" if draft_note else "")
                            + caveats
                        ),
                        key=key,
                        pull_request=comment.number,
                        diff=diff,
                    ),
                )

            git_ops.create_branch(repo_dir, pull.head_ref)
            created_branch = True
            git_ops.commit_changes(
                repo_dir, config.directories, pr_content.commit_message(candidate)
            )
            if pull.state == "closed":
                # BEFORE the push, as its own write. GitHub refuses to reopen a
                # closed pull request once its head branch has been
                # force-pushed, so a reopen sent with the title and body after
                # the push was rejected every time — leaving the branch on the
                # new diff and the pull request closed at the old one, with no
                # way left to reopen it. Here the head still matches
                # `pull.head_sha`, which is what GitHub checks.
                #
                # Placed after the local commit so nothing that can fail
                # locally sits between it and the push. If the push then
                # fails, the pull request is left OPEN at its previous head
                # rather than closed again: closing is only safe if the push
                # provably landed nothing, and closing over a push that DID
                # land recreates exactly the wedge this ordering removes. The
                # marker below is what lets the failure reply say so.
                github_ops.update_pull_request(gh, repo, pull.number, state="open")
                written.reopened = True
            # Leased against the head sha this run READ from the pull request,
            # for both commands: `recreate` waives the ownership guard above,
            # never the lease. A write that landed on the branch between that
            # read and this push is rejected rather than silently lost.
            git_ops.force_push_branch(
                repo_dir, pull.head_ref, github.push_url, github.token, pull.head_sha
            )
            # From here on the customer's branch has been replaced, so every
            # later failure -- the `PATCH`, the reply, the undo in the
            # `finally` -- has to be reported as such rather than as "nothing
            # was pushed". Set immediately after the call and nowhere else: a
            # rejected lease raises out of it and leaves this `False`, which is
            # correct, because a rejected lease pushes nothing.
            written.pushed = True
            body = pr_content.pr_body(
                candidate,
                config,
                unprocessed,
                stranded,
                bindings,
                pr_content.note_rewritten_build_output(diff),
                entries=entries,
                declined=declined,
                test_doubles=test_doubles,
                residue=residue,
                deleted_tests=deleted_tests,
                wrappers=wrappers,
                left_in_place=kept,
                unresolved=unresolved,
                enum_findings=enum_findings,
                wrapper_findings=wrapper_findings,
                deleted_files=pr_content.deleted_files(diff),
            )
            draft_note = _draft_note(pull, candidate)
            github_ops.update_pull_request(
                gh,
                repo,
                pull.number,
                title=pr_content.pr_title(candidate),
                body=body + draft_note,
            )
            # AFTER the `PATCH` returns, for the reason the record's docstring
            # gives: the reply, the ref restore, `snapshot.verify()` and
            # `ledger.restore()` are all still to come, and a failure in any of
            # them leaves the branch replaced and the pull request correctly
            # updated. Without this the reply told that person their pull
            # request still described the previous diff, which sends them to
            # read a body that is already right — and away from the checkout a
            # refused undo may have left holding this flag's edits.
            written.patched = True
            action = "rerun-reopened" if pull.state == "closed" else "rerun-updated"
            return _reply(
                gh,
                repo,
                comment.number,
                PrCommandResult(
                    action_taken=action,
                    detail=(
                        f"regenerated `{key}` from `{pull.base_ref}` and "
                        f"force-pushed `{pull.head_ref}` ({command}). "
                        f"The flag is in the `{tier}` tier."
                        + (f" {draft_note.strip()}" if draft_note else "")
                    ),
                    key=key,
                    pull_request=comment.number,
                    diff=diff,
                ),
            )
    finally:
        # Deliberately NOT `orchestrate`'s pushed-branch cleanup. That deletes
        # a branch whose run opened no pull request; this branch HAS one, and
        # deleting a pull request's head branch CLOSES it — which, because
        # `already_handled` counts closed pull requests, would retire the flag
        # permanently. A failed re-run leaves the remote branch exactly where
        # it is, on every path including this one.
        if created_branch:
            # The transform's undo has already put the pre-transform bytes
            # back, which leaves the tree dirty relative to the removal-branch
            # commit — so the checkout below would be refused without clearing
            # it first.
            #
            # `reset_worktree` restores tracked files from the index
            # unconditionally, so "this discards only bytes this tool wrote"
            # is NOT a property of this line. It is a property of the
            # `orchestrate.preflight` call at the top of this function, which
            # refuses the whole command unless every configured directory is
            # already free of uncommitted changes to tracked files. Delete
            # that call and this line quietly destroys the customer's own
            # work — after the commit above has already published it.
            for directory in config.directories:
                git_ops.reset_worktree(directory)
            # NOT swallowed: leaving the customer's checkout sitting on the
            # removal branch would put this commit into whatever the rest of
            # their job does with the working tree.
            git_ops.restore_ref(repo_dir, original_ref)
            try:
                git_ops.delete_branch(repo_dir, pull.head_ref)
            except Exception as exc:  # noqa: BLE001 - LOCAL cleanup only
                logger.warning(
                    "could not delete local branch %s: %s", pull.head_ref, exc
                )
        if snapshot is not None:
            # Re-asserted AFTER the ref switch, because that is the last thing
            # to touch the tree: `restore_ref` is another `git checkout`, so
            # running as root it replaces these files again and re-breaks the
            # owner the transform's own undo had just put back. The
            # verification is what proves the customer's checkout really is
            # back to the bytes it arrived with, rather than assuming it.
            snapshot.restore_ownership()
            snapshot.verify()
        ledger.restore()
        git_ops.restore_repository_ownership(config.directories)


def _dry_run_caveats(
    unprocessed: tuple[str, ...],
    stranded: tuple[tuple[str, str], ...],
    bindings: tuple[tuple[str, str, str], ...],
    entries: tuple[tuple[str, str], ...],
    declined: tuple[tuple[str, str], ...],
    test_doubles: tuple[tuple[str, str, str], ...] = (),
    residue: Residue = Residue(),
    deleted_tests: tuple[tuple[str, str], ...] = (),
    wrappers: tuple[constant_wrappers.ConstantWrapper, ...] = (),
    kept: tuple[tuple[str, str], ...] = (),
    unresolved: tuple[tuple[str, int, str, str], ...] = (),
    enum_findings: tuple[tuple[str, int, str, str], ...] = (),
    wrapper_findings: tuple[tuple[str, int, str, str, str], ...] = (),
) -> str:
    """A short summary of what a real run's pull-request body would call out.

    A real run folds every one of these into `pr_content.pr_body` — the
    still-referenced-flag warning, the unreachable statements a language's own
    toolchain proves dead, the stranded imports/locals a fold left with no
    remaining use, the flag-keyed registry/override/type-member entries a
    removal strands, the entries whose value is the branch being removed and
    which the rules therefore left alone, the mocked tests and stub lines
    resolved with the read, the test files still stubbing it, the tests
    deleted because they test that branch (TypeScript family), the members
    left returning a constant, the files deliberately kept so the removal
    builds, and the key-constant references it could not resolve and the
    competing declarations it left alone. A dry run computes every
    one of them (they come from the
    same `piranha_transform` call the real run uses) and, without this,
    reported NONE of them — a preview quieter than the run it is supposed to
    preview, which is backwards for a preview. Counts only, not the full
    lists: this is a short reply on a pull request, not the pull request body
    itself, and a customer who wants the detail gets it from a real (or a
    `remove`-mode dry) run over the same code.
    """
    notes: list[str] = []
    # A file naming the flag only in kept comments is counted as what it is.
    # So is one naming its key only as plain strings in no flag read.
    unprocessed = tuple(
        path for path in unprocessed if path not in {*residue.comment_only, *residue.generated_comment_only, *residue.plain_strings}
    )
    if unprocessed:
        notes.append(f"{len(unprocessed)} file(s) would still reference this flag")
    if residue.plain_strings:
        notes.append(
            f"{len(residue.plain_strings)} file(s) would still name its key, only as a plain "
            "string in no flag read"
        )
    if residue.comment_lines:
        notes.append(
            f"{len(residue.comment_lines)} comment line(s) would still name this flag, "
            "each also saying something else"
        )
    if stranded:
        notes.append(f"{len(stranded)} unreachable statement(s) would be deleted")
    unread = sum(1 for _, kind, _ in bindings if kind == "unread parameter")
    unread_members = sum(1 for _, kind, _ in bindings if kind == "unread member")
    unread_ctor = sum(1 for _, kind, _ in bindings if kind == "unread constructor parameter")
    unread_bindings = sum(1 for _, kind, _ in bindings if kind == "unread binding")
    emptied = sum(1 for _, kind, _ in bindings if kind == "emptied override")
    left_out = sum(1 for _, kind, _ in bindings if kind == "dropped default argument")
    dropped = sum(1 for _, kind, _ in bindings if kind in ("unused parameter", "unused option"))
    removed_ctor = sum(1 for _, kind, _ in bindings if kind == "removed parameter")
    removed_members = sum(1 for _, kind, _ in bindings if kind == "removed member")
    removed_comments = sum(1 for _, kind, _ in bindings if kind == "removed comment")
    deleted_branch_comments = sum(
        1 for _, kind, _ in bindings if kind == stale_comments.DELETED_REMOVED_BRANCH_KIND
    )
    reworded_comments = sum(1 for _, kind, _ in bindings if kind == comment_sentences.REWORDED_KIND)
    renamed_tests = sum(1 for _, kind, _ in bindings if kind == RENAMED_TEST)
    scaffolding = sum(1 for _, kind, _ in bindings if kind in (VACUOUS_ASSERTION, STALE_TITLE, STALE_PREMISE, STALE_HELPER))
    identical_tests = sum(1 for _, kind, _ in bindings if kind == IDENTICAL_TEST)
    removed_defaults = sum(1 for _, kind, _ in bindings if kind == REMOVED_DEFAULT)
    enum_entries = sum(1 for _, kind, _ in bindings if kind == REMOVED_ENUM_ENTRY)
    enum_branches = sum(1 for _, kind, _ in bindings if kind == REMOVED_ENUM_BRANCH)
    enum_data_paths = sum(1 for _, kind, _ in bindings if kind == ENUM_DATA_PATH)
    off_branch = sum(1 for _, kind, _ in bindings if kind == OFF_BRANCH_TEST)
    key_mocks = sum(1 for _, kind, _ in bindings if kind == KEY_MODULE_MOCK)
    accessor_mocks = sum(1 for _, kind, _ in bindings if kind == ACCESSOR_MODULE_MOCK)
    other_flags = sum(1 for _, kind, _ in bindings if kind == OTHER_FLAGS_TEST)
    inert_overrides = sum(1 for _, kind, _ in bindings if kind == INERT_OVERRIDE)
    changed_ctor = sum(1 for _, kind, _ in bindings if kind == "changed constructor")
    unread_locals = sum(1 for _, kind, _ in bindings if kind == "unread local")
    untyped_nulls = sum(1 for _, kind, _ in bindings if kind == "untyped null")
    kept_locals = sum(1 for _, kind, _ in bindings if kind == "kept argument local")
    failing = sum(1 for _, kind, _ in bindings if kind == "failing assertion")
    constant_conditions = sum(1 for _, kind, _ in bindings if kind == ruby_reports.CONSTANT_CONDITION)
    unset_specs = sum(1 for _, kind, _ in bindings if kind == ruby_reports.UNSET_DEFAULT)
    titled_off = sum(1 for _, kind, _ in bindings if kind == ruby_reports.TITLED_OFF_TEST)
    to_run = sum(1 for _, kind, _ in bindings if kind == TEST_TO_RUN)
    stored = sum(1 for _, kind, _ in bindings if kind in python_stored_attributes.KINDS)
    overriding = sum(1 for _, kind, _ in bindings if kind == OVERRIDING_TEST)
    replacing = sum(1 for _, kind, _ in bindings if kind == REPLACING_TEST)
    left_pins = sum(1 for _, kind, _ in bindings if kind in ruby_reports.LEFT_PINS)
    removed_state = sum(1 for _, kind, _ in bindings if kind == REMOVED_STATE_TEST)
    removed_state_mixed = sum(1 for _, kind, _ in bindings if kind == REMOVED_STATE_MIXED_TEST)
    declared_loads = sum(1 for _, kind, _ in bindings if kind == DECLARED_LOAD)
    declared_calls = sum(1 for _, kind, _ in bindings if kind == DECLARED_CALL)
    hook_calls = sum(1 for _, kind, _ in bindings if kind == HOOK_CALL)
    kept_hooks = sum(1 for _, kind, _ in bindings if kind == HOOK_CALL_KEPT)
    providers = sum(1 for _, kind, _ in bindings if kind == UNWRAPPED_PROVIDER)
    discarded_calls = sum(1 for _, kind, _ in bindings if kind == DISCARDED_CALL)
    hoisted_calls = sum(1 for _, kind, _ in bindings if kind == HOISTED_CALL)
    dropped_calls = sum(1 for _, kind, _ in bindings if kind == DROPPED_CALL)
    assumed_contexts = sum(1 for _, kind, _ in bindings if kind == ASSUMED_CONTEXT)
    dropped_inouts = sum(1 for _, kind, _ in bindings if kind == DROPPED_INOUT)
    inlined_forwarders = sum(1 for _, kind, _ in bindings if kind == forwarder_csharp.INLINED)
    kept_forwarders = sum(1 for _, kind, _ in bindings if kind == forwarder_csharp.KEPT)
    removed_constants = sum(1 for _, kind, _ in bindings if kind == constant_args_csharp.REMOVED)
    kept_constants = sum(1 for _, kind, _ in bindings if kind == constant_args_csharp.KEPT)
    inlined_methods = sum(1 for _, kind, _ in bindings if kind == constant_method_csharp.INLINED)
    kept_methods = sum(1 for _, kind, _ in bindings if kind == constant_method_csharp.KEPT)
    deleted_steps = sum(1 for _, kind, _ in bindings if kind == passthrough_csharp.DELETED)
    kept_steps = sum(1 for _, kind, _ in bindings if kind == passthrough_csharp.KEPT)
    named_steps = sum(1 for _, kind, _ in bindings if kind == passthrough_csharp.NAMED)
    state_comments = sum(
        1 for _, kind, _ in bindings
        if kind
        in (
            stale_comments.REMOVED_BRANCH_KIND,
            stale_comments.KEPT_BRANCH_KIND,
            stale_comments.FLAG_STATE_KIND,
        )
    )
    call_site = sum(1 for _, kind, _ in bindings if kind == call_site_comments.CALL_SITE_KIND)
    cleaned = (
        len(bindings) - unread - unread_members - unread_ctor - unread_bindings - emptied - dropped
        - left_out
        - removed_ctor - removed_members - changed_ctor - kept_locals - unread_locals - untyped_nulls - removed_comments - reworded_comments
        - deleted_branch_comments
        - failing
        - constant_conditions
        - unset_specs
        - titled_off
        - left_pins
        - overriding
        - replacing
        - to_run
        - stored
        - removed_state
        - removed_state_mixed
        - state_comments
        - call_site
        - renamed_tests
        - scaffolding
        - identical_tests
        - removed_defaults
        - enum_entries
        - enum_branches
        - enum_data_paths
        - off_branch
        - key_mocks
        - accessor_mocks
        - other_flags
        - inert_overrides
        - declared_loads
        - declared_calls
        - hook_calls
        - kept_hooks
        - providers
        - discarded_calls
        - hoisted_calls
        - dropped_calls
        - assumed_contexts
        - dropped_inouts
        - inlined_forwarders
        - kept_forwarders
        - removed_constants
        - kept_constants
        - inlined_methods
        - kept_methods
        - deleted_steps
        - kept_steps
        - named_steps
    )
    if inlined_forwarders:
        notes.append(f"{inlined_forwarders} helper(s) left only forwarding a call would be inlined")
    if kept_forwarders:
        notes.append(f"{kept_forwarders} helper(s) left only forwarding a call would be kept (reported)")
    if removed_constants:
        notes.append(f"{removed_constants} parameter(s) passed one literal everywhere would be removed")
    if kept_constants:
        notes.append(f"{kept_constants} parameter(s) passed one literal everywhere would be kept (reported)")
    if inlined_methods:
        notes.append(f"{inlined_methods} method(s) returning one literal would be inlined")
    if kept_methods:
        notes.append(f"{kept_methods} method(s) returning one literal would be kept (reported)")
    if deleted_steps:
        notes.append(f"{deleted_steps} pipeline step(s) left only calling the next one would be deleted")
    if kept_steps:
        notes.append(f"{kept_steps} pipeline step(s) left only calling the next one would be kept (reported)")
    if declared_calls:
        notes.append(
            f"{declared_calls} discarded call(s) to a name listed in side-effect-free-calls "
            "would be deleted"
        )
    if scaffolding:
        notes.append(f"{scaffolding} kept test line(s) may still describe the removed branch (reported)")
    if identical_tests:
        notes.append(f"{identical_tests} pair(s) of kept tests would be left identical (reported)")
    if providers:
        notes.append(f"{providers} Featureflip test provider(s) would be unwrapped")
    if kept_hooks:
        notes.append(f"{kept_hooks} discarded hook call(s) kept because a test mocks the hook (reported)")
    if hook_calls:
        notes.append(f"{hook_calls} discarded call(s) to a read-only framework hook would be deleted")
    if discarded_calls:
        notes.append(f"{discarded_calls} call(s) would be kept only as a discard (reported)")
    if hoisted_calls:
        notes.append(f"{hoisted_calls} receiver or argument call(s) of a folded read would be kept (reported)")
    if dropped_calls:
        notes.append(f"{dropped_calls} argument call(s) of a folded read would no longer run (reported)")
    if assumed_contexts:
        notes.append(f"{assumed_contexts} argument(s) of a read whose answer nothing used taken for its context (reported)")
    if dropped_inouts:
        notes.append(f"{dropped_inouts} `inout` argument(s) of a folded read would no longer be passed (reported)")
    if declared_loads:
        notes.append(
            f"{declared_loads} import(s) of a module listed in side-effect-free-modules "
            "would be deleted"
        )
    if inert_overrides:
        notes.append(f"{inert_overrides} override(s) of the removed value no longer have an effect (reported)")
    if removed_defaults:
        notes.append(
            "the flag's default is the branch being removed, so tests that never "
            "set it would run the kept branch; run the test suite"
        )
    if off_branch:
        notes.append(
            f"{off_branch} kept test(s) say they test the removed branch and may fail (reported)"
        )
    if key_mocks:
        notes.append(
            f"{key_mocks} test(s) replace the module this flag's key is declared in and may "
            "behave differently after the removal (reported)"
        )
    if accessor_mocks:
        notes.append(
            f"{accessor_mocks} test(s) replace a module this flag's read goes through and may "
            "behave differently after the removal (reported)"
        )
    if other_flags:
        notes.append(
            f"{other_flags} test(s) or setup file(s), as far as the code shows, set only other flags on the client "
            "this one is read from; a test that renders code that read it may fail (reported)"
        )
    if enum_entries:
        notes.append(f"{enum_entries} unread enum entr{'y' if enum_entries == 1 else 'ies'} would be deleted")
    if enum_branches:
        notes.append(f"{enum_branches} branch(es) for a deleted enum entry would be deleted")
    if enum_data_paths:
        notes.append(
            "stored or incoming data (JSON, request parameters, database rows) that names a deleted "
            "enum entry would no longer decode; check it"
        )
    if cleaned:
        notes.append(f"{cleaned} stranded import(s)/local(s) would be cleaned up")
    if failing:
        notes.append(f"{failing} assertion(s) would only fail, and are left for review")
    if removed_state:
        notes.append(f"{removed_state} test(s) asserting only the removed branch would be deleted")
    if removed_state_mixed:
        notes.append(
            f"{removed_state_mixed} test(s) asserting other things too, but run only in the removed "
            "branch, would be deleted"
        )
    if dropped:
        notes.append(f"{dropped} unused parameter(s) would be removed")
    if removed_ctor:
        notes.append(
            f"{removed_ctor} constructor parameter(s) would be removed, "
            "with their callers' arguments"
        )
    if removed_members:
        notes.append(f"{removed_members} private field(s) would be removed")
    if removed_comments:
        notes.append(f"{removed_comments} comment(s) naming only this flag would be removed")
    if deleted_branch_comments:
        notes.append(
            f"{deleted_branch_comments} comment(s) describing only the removed branch would be deleted"
        )
    if reworded_comments:
        notes.append(f"{reworded_comments} comment(s) would be reworded, the sentences naming this flag cut")
    if state_comments:
        notes.append(
            f"{state_comments} comment(s) beside the changes would describe a flag's state "
            "(reported, not edited)"
        )
    if call_site:
        notes.append(
            f"{call_site} comment(s) at calls of a function that lost a flag read "
            "would be reported (not edited)"
        )
    if renamed_tests:
        notes.append(
            f"{renamed_tests} test title(s) naming this flag's kept branch would be rewritten"
        )
    if unread_locals:
        notes.append(f"{unread_locals} local(s) would be left unread after the flag read was removed")
    if untyped_nulls:
        notes.append(f"{untyped_nulls} variable(s) would be left a `null` without a type")
    if kept_locals:
        notes.append(
            f"{kept_locals} local(s) would be left unread after their argument was removed"
        )
    if unread:
        notes.append(
            f"{unread} C# primary-constructor parameter(s) would be left unread (CS9113)"
        )
    dart_members = sum(
        1 for path, kind, _ in bindings if kind == "unread member" and path.endswith(".dart")
    )
    cs_members = sum(
        1 for path, kind, _ in bindings if kind == "unread member" and path.endswith(".cs")
    )
    jvm_members = sum(
        1
        for path, kind, _ in bindings
        if kind in ("unread member", "unread constructor parameter")
        and path.endswith((".java", ".kt", ".kts"))
    )
    jvm_ctor = sum(
        1
        for path, kind, _ in bindings
        if kind == "unread constructor parameter" and path.endswith((".java", ".kt", ".kts"))
    )
    unread_ctor -= jvm_ctor
    if unread_members - dart_members - cs_members - (jvm_members - jvm_ctor):
        notes.append(
            f"{unread_members - dart_members - cs_members - (jvm_members - jvm_ctor)} TypeScript/JavaScript "
            "private member(s) would be left unread (TS6133/TS6138)"
        )
    if cs_members:
        notes.append(f"{cs_members} C# private field(s) would be left unread (IDE0052)")
    if jvm_members:
        notes.append(
            f"{jvm_members} Java/Kotlin private member(s) or constructor parameter(s) would be "
            "left unread"
        )
    if dart_members:
        notes.append(f"{dart_members} Dart private field(s) would be left unread (unused_field)")
    if unread_ctor:
        notes.append(
            f"{unread_ctor} TypeScript/JavaScript constructor parameter(s) would be "
            "left unread (TS6133)"
        )
    if unread_bindings:
        notes.append(
            f"{unread_bindings} binding(s) would be left unread by a removed override"
        )
    if left_out:
        notes.append(f"{left_out} argument(s) equal to the callee's default would be left out")
    if emptied:
        notes.append(f"{emptied} override literal(s) would be left empty")
    if entries:
        noun = "entry" if len(entries) == 1 else "entries"
        notes.append(f"{len(entries)} flag-keyed {noun} would be removed")
    if declined:
        noun = "entry" if len(declined) == 1 else "entries"
        notes.append(
            f"{len(declined)} flag-keyed {noun} would be LEFT IN PLACE, pinning "
            "the flag to the branch being removed"
        )
    removed_tests = sum(1 for _, kind, _ in test_doubles if kind in ("test", "setter test"))
    classes = [DeletedClass.of(text) for _, kind, text in test_doubles if kind == TEST_CLASS]
    kept_value_tests = sum(1 for _, kind, _ in test_doubles if kind == KEPT_VALUE_TEST)
    definitions = sum(1 for _, kind, _ in test_doubles if kind == TEST_DEFINITION)
    sibling_tests = sum(1 for _, kind, _ in test_doubles if kind == "sibling test")
    pinned = sum(1 for _, kind, _ in test_doubles if kind == "pinned parameter")
    pinned_stubs = sum(1 for _, kind, _ in test_doubles if kind == PINNED_STUB)
    residue = pr_content.without_pinned(residue, test_doubles)
    phases = sum(1 for _, kind, _ in test_doubles if kind == "test phase")
    flag_value = sum(1 for _, kind, _ in test_doubles if kind == FLAG_VALUE_ASSERTION)
    false_titles = sum(1 for _, kind, _ in test_doubles if kind == "false title")
    facts = sum(1 for _, kind, _ in test_doubles if kind == "theory made a fact")
    renamed_methods = sum(1 for _, kind, _ in test_doubles if kind == "renamed test method")
    renamed_for_gate = sum(1 for _, kind, _ in test_doubles if kind == "test renamed for the gate left")
    gate_named = sum(1 for _, kind, _ in test_doubles if kind == "named for the gate")
    duplicates = sum(1 for _, kind, _ in test_doubles if kind == "may duplicate")
    folded = sum(1 for _, kind, _ in test_doubles if kind == "folded into a sibling")
    rows = sum(1 for _, kind, _ in test_doubles if kind == "test rows")
    rebuilt = sum(1 for _, kind, _ in test_doubles if kind == "rebuilt with the kept value")
    unset_default = sum(1 for _, kind, _ in test_doubles if kind == "unset default")
    if unset_default:
        notes.append(
            f"{unset_default} test package(s) may build the in-memory flag store without setting the flag, "
            "and read its `false`, the removed value: their tests may fail (reported, not changed)"
        )
    if facts:
        notes.append(f"{facts} [Theory] test(s) left with one row would become [Fact]s")
    if renamed_methods:
        notes.append(f"{renamed_methods} kept test(s) would be renamed without the removed gate's state")
    if renamed_for_gate:
        notes.append(f"{renamed_for_gate} kept test(s) named for several gates would be renamed for the gate left")
    if gate_named or false_titles:
        notes.append(
            f"{gate_named + false_titles} kept test(s) would still be named for the removed gate's "
            "state (reported, not renamed)"
        )
    if folded:
        notes.append(f"{folded} cut-down test(s) would be folded into a sibling that arranges and acts the same way")
    if duplicates:
        notes.append(f"{duplicates} kept test(s) cut down to what a sibling test also does (reported, not deleted)")
    if constant_conditions:
        notes.append(f"{constant_conditions} constant condition(s) would be left in place (reported, not changed)")
    if unset_specs:
        notes.append("specs that never enable the flag may fail: Flipper's unset `false` was the removed value")
    overriding = sum(1 for _, kind, _ in bindings if kind == OVERRIDING_TEST)
    replacing = sum(1 for _, kind, _ in bindings if kind == REPLACING_TEST)
    if replacing:
        notes.append(f"{replacing} test(s) that replace the flag accessor by assignment may fail after the removal (reported)")
    if overriding:
        notes.append(f"{overriding} test(s) that set the flag through a helper may fail after the removal (reported)")
    left = sum(1 for _, kind, _ in bindings if kind in ruby_reports.LEFT_PINS)
    if left:
        notes.append(f"{left} `before` pin(s) of the removed value and test(s) under them would need attention (reported)")
    if stored:
        notes.append(
            f"{stored} row(s) about attributes that store the flag, tests that name it and a trusted accessor's own "
            "tests, all kept as written (reported)"
        )
    if to_run:
        notes.append(f"{to_run} line(s) of tests that may fail after the removal and should be run before merging (reported)")
    if removed_tests:
        notes.append(
            f"{removed_tests} test(s) whose mock returns the removed value "
            "would be deleted"
        )
    if classes:
        notes.append(
            f"{len(classes)} test class(es) pinned to the removed value would be deleted, "
            f"with {sum(len(c.tests) for c in classes)} test(s)"
        )
    if kept_value_tests:
        notes.append(
            f"{kept_value_tests} test(s) that set the kept value would be deleted from a class pinned to the removed one"
        )
    if definitions:
        notes.append(f"{definitions} definition(s) of a test another definition keeps running would be deleted")
    if sibling_tests:
        notes.append(
            f"{sibling_tests} test(s) reading through a deleted sibling "
            "implementation would be deleted"
        )
    if pinned:
        notes.append(f"{pinned} test helper parameter(s) would be removed")
    if pinned_stubs:
        notes.append(f"{pinned_stubs} stub(s) of the read would be kept answering the kept value, since a read survives")
    if phases:
        notes.append(f"{phases} part(s) of tests run with a fake at the removed value would be deleted")
    if flag_value:
        notes.append(f"{flag_value} assertion(s) of the flag's own value would be deleted")
    mock_lines = (
        len(test_doubles) - removed_tests - len(classes) - kept_value_tests - definitions - sibling_tests - pinned - pinned_stubs - phases - flag_value
        - false_titles - facts - renamed_methods - renamed_for_gate - gate_named - duplicates - folded - rows - rebuilt
        - unset_default
    )
    if mock_lines:
        notes.append(
            f"{mock_lines} mock stub/verification line(s) "
            "of the removed read would be deleted"
        )
    if residue.stubbed:
        files = len({path for path, _ in residue.stubbed})
        notes.append(
            f"{files} test file(s) would still stub the removed read"
        )
    if residue.wildcard_stubbed:
        notes.append(
            f"{len(residue.wildcard_stubbed)} test line(s) would still stub the "
            "removed read with a wildcard key"
        )
    if residue.kept_assertions:
        notes.append(f"{len(residue.kept_assertions)} test assertion(s) spelling this flag's key would be kept, to be run")
    if residue.unused_trust:
        notes.append(f"{len(residue.unused_trust)} `trusted-accessors` entry(ies) trusted nothing")
    if residue.generated_comment_only:
        notes.append(
            f"{len(residue.generated_comment_only)} generated file(s) would still name this flag in "
            "comments, to be fixed in their source and regenerated"
        )
    if residue.generated_spelled:
        notes.append(
            f"{len(residue.generated_spelled)} generated file(s) would still spell this flag, "
            "to be regenerated from their source"
        )
    if residue.refusals:
        notes.append(
            f"{len({path for path, _, _ in residue.refusals})} file(s) would still handle a "
            "refusal the removal deleted"
        )
    if deleted_tests:
        notes.append(
            f"{ts_title_state.count_of(deleted_tests)} test(s) testing the branch being removed "
            "would be deleted"
        )
    statuses = [f[2] for f in wrapper_findings if f[2] in ("complete", "partial")]
    if statuses:
        notes.append(
            f"{len(statuses)} keyless wrapper(s) would be inlined "
            f"({statuses.count('complete')} complete, {statuses.count('partial')} partial)"
        )
    siblings = sum(1 for f in wrapper_findings if f[2] == "sibling")
    if siblings:
        notes.append(f"{siblings} sibling implementation(s) would be deleted with its wrapper")
    documented = sum(1 for f in wrapper_findings if f[2] == "doc-reference")
    if documented:
        notes.append(f"{documented} doc comment reference(s) to a deleted wrapper would become plain text")
    if wrappers:
        notes.append(
            f"{len(wrappers)} member(s) would be left returning a constant that "
            "callers still branch on"
        )
    if kept:
        notes.append(
            f"{len(kept)} file(s)/entr(ies) would be deliberately left in place "
            "so the removal still builds"
        )
    gates = sum(1 for u in unresolved if u[2] == pr_content.ROUTE_GATE)
    if gates:
        notes.append(f"{gates} route gate(s) would still name the flag")
    if any(u[2] == pr_content.ROUTE_GATE_UNREAD for u in unresolved):
        notes.append("the feature class would be kept: route middleware this run can't read may still ask for it")
    competing, unproven = pr_content.split_competing(unresolved)
    if unproven:
        noun = "reference" if len(unproven) == 1 else "references"
        notes.append(
            f"{len(unproven)} {noun} to the flag's key constant could not be "
            "resolved, so its declaration would be kept"
        )
    if competing:
        noun = "declaration" if len(competing) == 1 else "declarations"
        notes.append(
            f"{len(competing)} competing {noun} of the flag's key constant "
            "(a build variant or another module) would be left untouched"
        )
    # A kept or left entry is the declaration a finding is about, not one more.
    declared = (cross_file_keys.KEPT, cross_file_keys.LEFT, cross_file_keys.LEFT_COMPETING)
    overrides = [f for f in enum_findings if f[2] == cross_file_keys.TEST_OVERRIDE]
    if overrides:
        notes.append(f"{len(overrides)} test override(s) of the flag's provider would be named")
    dropped = [f for f in enum_findings if f[2] == cross_file_keys.TEST_OVERRIDE_DROPPED]
    if dropped:
        notes.append(f"{len(dropped)} test override(s) of the flag's provider would be dropped")
    enum_issues = [
        f for f in enum_findings
        if f[2] not in (*declared, cross_file_keys.TEST_OVERRIDE, cross_file_keys.TEST_OVERRIDE_DROPPED)
    ]
    if enum_issues:
        notes.append(f"{len(enum_issues)} enum-entry finding(s) would be reported")
    if not notes:
        return ""
    return " " + "; ".join(notes) + "."


def _draft_note(pull: github_ops.PullRequest, candidate: Candidate) -> str:
    """A line for the body when the draft state no longer matches the tier.

    ``PATCH /pulls/{n}`` cannot flip draft <-> ready — that needs GraphQL — so
    the mismatch is reported rather than fixed. Silently leaving a stale draft
    is the outcome worth avoiding; adding a GraphQL client for one boolean is
    not worth it.
    """
    should_be_ready = pr_content.is_dead(candidate.status)
    if pull.draft and should_be_ready:
        return (
            f"\n\n> This pull request is still a **draft**, but `{candidate.key}` "
            f"is now `{candidate.status}`. Mark it ready for review when you are "
            "satisfied with the diff.\n"
        )
    if not pull.draft and not should_be_ready:
        return (
            f"\n\n> This pull request is **ready for review**, but "
            f"`{candidate.key}` is now `{candidate.status}` — a suggestion "
            "rather than a certainty. Convert it to a draft if you would "
            "rather hold it.\n"
        )
    return ""


def _find_candidate(client, config: Config, key: str):
    """The candidate for ``key`` and the tier it was found in, or ``None``.

    Searches the CONFIGURED tier first, then the other. A flag genuinely moves
    from `stale` to `dead` over the life of a pull request, and searching only
    the configured one would make this command permanently fail for exactly
    the pull requests most likely to need it. The tier is returned because it
    decides draft-vs-ready — which a `PATCH` cannot change, so the reply says
    it instead.

    `client` has no per-flag GET, so this is a listing scan. It stops at the
    first match rather than draining the pages behind it.
    """
    tiers = [config.staleness, *(t for t in STALENESS_VALUES if t != config.staleness)]
    for tier in tiers:
        for candidate in client.removal_candidates(config.org, config.project, tier):
            if candidate.key == key:
                return candidate, tier
    return None


def _reply(gh, repo: str, number: int, result: PrCommandResult) -> PrCommandResult:
    """Post the outcome on the pull request and return it unchanged."""
    github_ops.comment_on_pull_request(gh, repo, number, _reply_body(result))
    return result


def _reply_body(result: PrCommandResult) -> str:
    return f"**flag-cleanup — `{result.action_taken}`**\n\n{result.detail}\n"
