"""Parse Action inputs (environment variables) into a typed :class:`Config`.

This runs inside the CUSTOMER's CI. ``FEATUREFLIP_API_TOKEN`` is THEIR
Featureflip API token — never a Featureflip-internal secret (see the package
docstring in ``flag_cleanup/__init__.py``). ``GITHUB_TOKEN``/
``GITHUB_REPOSITORY`` are runner-provided and belong to ``github_ops``,
not this module.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from flag_cleanup.client import token_is_sendable
from flag_cleanup.piranha_runner import CODE_KEY_RE, KEY_POSITION_LANGUAGES, supported_languages
from flag_cleanup.rule_synthesis import SUFFIXED_ACCESSOR_LANGUAGES
from flag_cleanup.ts_gates import Gate, parse_gate
from flag_cleanup.urls import redact_userinfo

# The Featureflip public API origin. Overridable (``FEATUREFLIP_API_URL``) so
# the Action can be pointed at a staging/self-hosted instance.
DEFAULT_API_URL = "https://api.featureflip.io"
DEFAULT_STALENESS = "dead"

#: What this invocation is for. ``remove`` is everything the Action did before
#: archive-on-merge existed, and stays the default so an existing workflow that
#: never sets ``mode`` keeps behaving identically.
#:
#: Each is a separate invocation on its own trigger, never two phases of one
#: run: ``remove`` runs on a schedule against a checkout, ``archive-on-merge``
#: runs on a merged pull request and touches no source at all, ``archive-sweep``
#: runs on a schedule and touches no source either. Splitting them on an
#: explicit input rather than sniffing ``GITHUB_EVENT_NAME`` is deliberate —
#: both archive modes need a token that can WRITE to the customer's flags, and a
#: behaviour that turns itself on because somebody added a trigger for an
#: unrelated reason is the wrong way to reach for that.
DEFAULT_MODE = "remove"
MODE_REMOVE = "remove"
MODE_ARCHIVE_ON_MERGE = "archive-on-merge"
#: Re-attempt every archive that deferred. Scheduled and project-wide rather
#: than pull-request-scoped. Needs ``GITHUB_TOKEN`` with ``pull-requests:
#: read`` — as does ``archive-on-deploy`` below, which shares its lookup;
#: ``archive-on-merge`` is the one archive mode that needs nothing from it. See
#: :mod:`flag_cleanup.backlog`.
MODE_ARCHIVE_SWEEP = "archive-sweep"
#: Archive the outstanding flags a successful deployment actually shipped.
#: Deployment-scoped rather than pull-request-scoped: it fires on the deploy
#: rather than on the merge, so it can tell whether the removal is running —
#: see :mod:`flag_cleanup.deploy`, and note it narrows the sweep's backlog
#: rather than replacing the sweep. Needs ``GITHUB_TOKEN`` for the same reason
#: the sweep does, plus ``contents: read`` to compare commits.
MODE_ARCHIVE_ON_DEPLOY = "archive-on-deploy"
#: Re-run the transform for the flag whose removal pull request this comment
#: was left on. Human-initiated and pull-request-scoped: the branch names the
#: flag, so there is no key to pass and no way to aim it at another one.
MODE_PR_COMMAND = "pr-command"
MODES = (
    MODE_REMOVE,
    MODE_ARCHIVE_ON_MERGE,
    MODE_ARCHIVE_SWEEP,
    MODE_ARCHIVE_ON_DEPLOY,
    MODE_PR_COMMAND,
)

#: Which GitHub deployment environment ``archive-on-deploy`` acts on. A
#: deployment to anything else is reported and archives nothing, so the default
#: is the environment whose name almost every pipeline already uses — and a
#: wrong one is visible on the very first run rather than silently inert.
DEFAULT_DEPLOYMENT_ENVIRONMENT = "production"

#: The endpoint's ``?staleness=`` enum, verbatim. Validated here rather than
#: sent blind: a typo would otherwise reach the API, come back 4xx, and surface
#: as a raw ``httpx.HTTPStatusError`` traceback — while every other malformed
#: input gets a clean message and exit 2.
STALENESS_VALUES = ("dead", "stale")

# Empty on purpose: unset means "ask the repository what its default branch
# is" (``orchestrate._resolve_base``). Guessing ``main`` here was wrong for
# every ``master`` repository, where it made GitHub reject every pull request
# — a guaranteed first-run failure, not an edge case.
DEFAULT_BASE_BRANCH = ""

#: Most pull requests one run may propose before it stops. Deliberately small.
#:
#: Every other safety argument in this tool bounds how wrong ONE pull request
#: can be; none of them bounded how MANY. A project with 200 dead flags would
#: have had 200 branches pushed and 200 pull requests opened against a
#: customer's repository on the first run — and if anything about that run was
#: wrong, all 200 were wrong. A limit converts that into a mistake somebody
#: notices at 10 and can stop.
#:
#: The remainder is not lost: the next scheduled run picks up where this one
#: stopped, because `already_handled` skips what has been proposed. Set
#: `max-prs: 0` to lift the limit once a repository has been through a few
#: rounds and the diffs are trusted.
DEFAULT_MAX_PRS = 10


class ConfigError(ValueError):
    """A required environment variable was missing or malformed."""


@dataclass(frozen=True, slots=True)
class Config:
    """Everything the orchestrator needs, resolved once at startup.

    ``api_token`` is kept OUT of ``__repr__``. This is the one secret-bearing
    object in the tool, and a ``Config`` is exactly the kind of thing that ends
    up inside a debug log line or an exception message ("failed with
    config=...") — at which point it is in the customer's workflow log, which
    is world-readable on a public repository.
    """

    api_token: str = field(repr=False)
    org: str
    project: str
    api_url: str = DEFAULT_API_URL
    #: See :data:`MODES`. Everything below this line is ``remove``-only EXCEPT
    #: ``api_url``, ``dry_run``, ``deployment_environment`` and
    #: ``deployed_refs``, each of which names the modes that read it; no
    #: archive mode touches a checkout, so none of them reads a transform
    #: input.
    mode: str = DEFAULT_MODE
    #: ``archive-on-deploy`` only: the deployment environment whose successful
    #: deployments authorize an archive. Ignored by every other mode.
    deployment_environment: str = DEFAULT_DEPLOYMENT_ENVIRONMENT
    #: ``archive-sweep`` only: git refs (tags, branches or commit shas) that
    #: stand for what is deployed. When set, a flag is archived only once its
    #: removal's merge commit is contained in EVERY one of them. Empty is the
    #: ungated sweep, which archives on the merge alone. See
    #: :func:`flag_cleanup.backlog.partition_by_containment`.
    deployed_refs: tuple[str, ...] = ()
    staleness: str = DEFAULT_STALENESS
    directories: tuple[str, ...] = (".",)
    languages: tuple[str, ...] = supported_languages()
    #: Extra function names to treat as flag reads, on top of each language's
    #: own SDK names. Empty is the historical behaviour. See
    #: :data:`_ACCESSOR_RE` for why these are held to a stricter shape than
    #: flag keys are.
    accessors: tuple[str, ...] = ()
    #: JSX components that render their children only while a flag is on,
    #: with the prop carrying the key — ``FlagGate[flag]`` entries in the same
    #: ``accessors`` input, split out here because nothing that reads
    #: ``accessors`` can use one. See :mod:`flag_cleanup.ts_gates`.
    gates: tuple[Gate, ...] = ()
    #: Accessors whose key is not their first argument, with its index:
    #: ``flag_is_active[1]`` in the input is ``("flag_is_active", 1)`` here, and
    #: its bare name is in ``accessors``. Python, TypeScript and JavaScript; see
    #: :func:`flag_cleanup.rule_synthesis.with_accessors`. ``getFlag{key}`` is
    #: ``("getFlag", "key")``: the key is the property of that name in the
    #: object-literal argument (TypeScript and JavaScript only).
    key_positions: tuple[tuple[str, int | str], ...] = ()
    #: Accessors written with position 0 (``has[0]``). They read as the plain name does, which
    #: is in ``accessors``, but the position is the customer's word: see
    #: :mod:`flag_cleanup.python_declared_key`.
    first_argument_accessors: tuple[str, ...] = ()
    #: Accessors that return the flag's OPPOSITE (``isDisabled('k')``),
    #: written ``!isDisabled`` in the ``accessors`` input. Held apart from
    #: ``accessors`` on purpose: every pass that reads ``accessors`` takes a
    #: read to return the served value, so a name here reaches only the
    #: generated rules, which fold it to the complement. See
    #: :func:`flag_cleanup.rule_synthesis.negating`.
    negated_accessors: tuple[str, ...] = ()
    #: Names in the ``accessors`` input that read as the flag's opposite
    #: (``isDisabled``) and say neither ``!name`` nor ``+name``. In neither list
    #: above, so nothing folds their reads; a flag the checkout reads through
    #: one is refused, naming it. See :func:`reads_as_negative`.
    ambiguous_accessors: tuple[str, ...] = ()
    #: Accessors that return an OBJECT whose member holds the flag's value,
    #: written ``useBooleanFlag.value`` in the ``accessors`` input, as
    #: ``(name, member)``. In no list above: no rule folds a call of one.
    #: TypeScript and JavaScript; see :mod:`flag_cleanup.ts_member_reads`.
    member_accessors: tuple[tuple[str, str], ...] = ()
    #: The ``ready-members`` input, as ``(name, member)``: a member of a
    #: :attr:`member_accessors` result that says the value is ready to use
    #: (``booleanFlag.isReady``), read as ``true`` once the flag is a
    #: constant. Only a member declared here is ever folded that way.
    ready_members: tuple[tuple[str, str], ...] = ()
    ignore: frozenset[str] = frozenset()
    #: Flag keys this run may propose, as an ALLOWlist. Empty — the default —
    #: means no filtering, so an existing workflow is unaffected.
    #:
    #: Not a way around `already_handled`: a flag named here is still skipped
    #: if it has already been proposed. This scopes a sweep (and, with
    #: `dry_run`, previews exactly one flag without touching GitHub at all);
    #: re-proposing a flag whose pull request was closed is `mode:
    #: pr-command`'s job, where a human asks for it on the pull request itself.
    #:
    #: `ignore` WINS when a key is in both. Deny beating allow is the safe
    #: direction, and `ignore` is documented as the way to silence a flag this
    #: tool refuses to process — an allowlist must not resurrect it.
    flags: frozenset[str] = frozenset()
    #: Empty means "resolve the repository's default branch at run time".
    base_branch: str = DEFAULT_BASE_BRANCH
    pr_labels: tuple[str, ...] = ()
    dry_run: bool = False
    #: Inline keyless wrappers at their proven call sites (Kotlin, Java); see
    #: :mod:`flag_cleanup.wrapper_inline`. ``False`` folds the read inside a
    #: wrapper and stops there.
    inline_wrappers: bool = True
    #: Module specifiers the customer declares load nothing, spelled exactly
    #: as their imports spell them. A stranded import of one is deleted where
    #: it would otherwise be kept bare for its load; see
    #: :func:`flag_cleanup.inert_load.declaring`. Their word, not a proof, so
    #: every such deletion is named in the pull request.
    side_effect_free_modules: tuple[str, ...] = ()
    #: Function names the customer declares do nothing when called, held to
    #: the ``accessors`` shape. A discarded call to one that this run left
    #: behind is deleted instead of kept; see :mod:`flag_cleanup.inert_calls`.
    #: Their word, not a proof, so every such deletion is named in the pull
    #: request.
    side_effect_free_calls: tuple[str, ...] = ()
    #: Go only: function names the customer's tests set a flag with
    #: (``featureflag.Set(org, Flag, true)``), held to the ``accessors``
    #: shape. A call that this tool proves is such a setter for the flag being
    #: removed is resolved like a test double's stub; see
    #: :mod:`flag_cleanup.go_setters`.
    test_setters: tuple[str, ...] = ()
    #: Accessors the customer declares return the flag's value for the key they are
    #: handed, by qualified name (``sentry.features.has``): a call that resolves to
    #: exactly one of them is not judged by the key proof. Their word, not a proof;
    #: see :mod:`flag_cleanup.trusted_accessors`.
    trusted_accessors: tuple[str, ...] = ()
    #: Go only, for now: logging entry points the customer declares harmless, as
    #: ``<import path>.<Function>`` (``github.com/acme/app/pkg/logger.L``). A call
    #: rooted at one (``logger.L().Warn(…)``) counts as a logging call for the key
    #: proof. Their word, not a proof; see :mod:`flag_cleanup.trusted_loggers`.
    trusted_loggers: tuple[str, ...] = ()
    #: TypeScript and JavaScript: getters the customer declares read text from
    #: outside the program, as ``<receiver>.<method>`` (``store.get``). A
    #: ``flag-maps`` write keyed by the result of one counts as an override a
    #: person sets by hand. Their word, not a proof; see
    #: :mod:`flag_cleanup.trusted_sources`.
    trusted_sources: tuple[str, ...] = ()
    #: Most pull requests one run may propose; ``0`` means no limit. A bound on
    #: blast radius rather than on correctness — see :data:`DEFAULT_MAX_PRS`.
    max_prs: int = DEFAULT_MAX_PRS
    #: ``(featureflip_key, code_key)`` pairs from ``key-aliases``: the code
    #: spells the flag ``code_key``, so every search of the code uses that
    #: spelling, while everything about the flag ITSELF (its branch, the
    #: already-handled lookup, the API calls, ``flags``/``ignore``, the
    #: archive modes) keeps the Featureflip key. See :meth:`code_key`.
    key_aliases: tuple[tuple[str, str], ...] = ()
    #: ``flag-maps``: names of objects whose keys are flag keys (``flags[KEY]``),
    #: read by TypeScript and JavaScript. See :mod:`flag_cleanup.ts_flag_maps`.
    flag_maps: tuple[str, ...] = ()
    #: ``workspace-packages``: whether a TS/JS import of a workspace package
    #: by name is followed to its source (``follow``) or left
    #: ``import-unresolved`` (``off``, the default); see
    #: :func:`flag_cleanup.ts_workspace.following`.
    workspace_packages: str = "off"
    #: ``independent-test-files``: TypeScript and JavaScript. Globs, relative to
    #: the repository root, of the test files whose tests the customer declares
    #: each pass whatever other tests of the file ran before them. See
    #: :func:`flag_cleanup.ts_isolation.declaring_independent`.
    independent_test_files: tuple[str, ...] = ()
    #: ``isolated-test-mocks``: TypeScript and JavaScript. The customer's word
    #: that each test file runs in a module registry of its own and that no
    #: setup file loads application code under a test's mocks, so a module
    #: mock of a key constant's module counts only for a test file whose own
    #: loads (or a setup file's) may reach a read. See
    #: :func:`flag_cleanup.ts_key_mocks.isolating`.
    isolated_test_mocks: bool = False
    #: ``isolated-test-files``: TypeScript and JavaScript. Globs, relative to the
    #: repository root, of the test files the customer declares run in a module
    #: registry of their own, whatever the runner's configuration and scripts
    #: say. See :func:`flag_cleanup.ts_isolation.declaring`.
    isolated_test_files: tuple[str, ...] = ()
    #: ``built-workspace-packages``: TypeScript and JavaScript, with
    #: ``workspace-packages: follow``. Names of the workspace packages the
    #: customer declares are built by ``tsc`` from their own source before the
    #: tests run. See :func:`flag_cleanup.ts_workspace.declaring_built`.
    built_workspace_packages: tuple[str, ...] = ()

    def code_key(self, flag_key: str) -> str:
        """``flag_key`` as the code spells it: its alias, or itself."""
        for featureflip_key, code_key in self.key_aliases:
            if featureflip_key == flag_key:
                return code_key
        return flag_key

    def code_keys(self) -> frozenset[str]:
        """Every spelling an alias maps a flag to."""
        return frozenset(code_key for _, code_key in self.key_aliases)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Build a :class:`Config` from the process environment.

        Pass ``env`` explicitly in tests to avoid depending on real process
        state. Raises :class:`ConfigError` when a required variable
        (``FEATUREFLIP_API_TOKEN``/``_ORG``/``_PROJECT``) is missing or blank,
        or when ``FEATUREFLIP_LANGUAGES`` names something unsupported.

        Every value is stripped, and a **set-but-empty** variable falls back to
        its default rather than overriding it with ``""``. Both matter because
        of how Actions inputs reach here: an unset workflow input arrives as
        the empty string (not as an absent key), so ``.get(k, default)`` alone
        would hand ``api_url=""`` straight to httpx and fail at request time
        with ``ValueError: unknown url type``. A secret piped through a shell
        similarly arrives with a trailing newline, which would go into the
        ``Authorization`` header verbatim; an org with surrounding spaces would
        be percent-encoded into the request path as ``%20``.
        """
        env = os.environ if env is None else env
        required = ("FEATUREFLIP_API_TOKEN", "FEATUREFLIP_ORG", "FEATUREFLIP_PROJECT")
        # Whitespace-only counts as missing: it passes a bare truthiness check
        # but produces a malformed header or an unusable path.
        missing = [name for name in required if not _get(env, name, "")]
        if missing:
            raise ConfigError(f"missing required environment variable(s): {', '.join(missing)}")
        # Only the ENDS are stripped above. Anything left inside — the second
        # line of a secret pasted with its neighbour, a stray space — would
        # fail in the HTTP layer with a message quoting the whole header,
        # token included, and in `pr-command` mode that message is posted on
        # the pull request. So: refused here, and never echoed.
        if not token_is_sendable(_get(env, "FEATUREFLIP_API_TOKEN", "")):
            raise ConfigError(
                "FEATUREFLIP_API_TOKEN contains whitespace, a control character or a "
                "non-ASCII character, so it cannot be sent in an Authorization "
                "header. Check the secret holds exactly one token on one line. The "
                "value is not shown."
            )

        languages = _split_csv(
            _get(env, "FEATUREFLIP_LANGUAGES", ""), default=supported_languages()
        )
        unknown = [name for name in languages if name not in supported_languages()]
        if unknown:
            # Caught here rather than deep inside run_piranha, where it would
            # surface as a raw ValueError traceback part-way through a run.
            raise ConfigError(
                f"unsupported FEATUREFLIP_LANGUAGES value(s): {', '.join(unknown)}; "
                f"expected one or more of {', '.join(supported_languages())}"
            )

        flag_maps = _parse_flag_maps(_get(env, "FEATUREFLIP_FLAG_MAPS", ""))
        if flag_maps and not {"ts", "tsx", "js"} & set(languages):
            # Every other language ignores the input, which would then match nothing.
            raise ConfigError(
                "FEATUREFLIP_FLAG_MAPS names a map of flags, which only a TypeScript or "
                "JavaScript run reads, but FEATUREFLIP_LANGUAGES includes neither"
            )
        member_accessors, other_accessors = _parse_member_accessors(_get(env, "FEATUREFLIP_ACCESSORS", ""))
        if member_accessors and not {"ts", "tsx", "js"} & set(languages):
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS value(s) "
                f"{', '.join(repr(f'{name}.{member}') for name, member in member_accessors)} name the "
                "member of an accessor's object result, which only a TypeScript or JavaScript run "
                "reads, but FEATUREFLIP_LANGUAGES includes neither"
            )
        ready_members = _parse_ready_members(_get(env, "FEATUREFLIP_READY_MEMBERS", ""), member_accessors)
        accessors, gates, key_positions, negated_accessors, ambiguous_accessors = _parse_accessors(other_accessors)
        clash = sorted(
            {name for name, _m in member_accessors}
            & {*accessors, *negated_accessors, *ambiguous_accessors, *(n for n, _ in key_positions)}
        )
        if clash:
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS names {', '.join(repr(n) for n in clash)} both with a member "
                "(`name.member`) and without; an accessor returns the flag's value or an object "
                "holding it, never both"
            )
        properties = [name for name, at in key_positions if isinstance(at, str)]
        if properties and not {"ts", "tsx", "js"} & set(languages):
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS value(s) "
                f"{', '.join(repr(f'{name}{{{dict(key_positions)[name]}}}') for name in properties)} "
                "name a property of an object-literal argument, which only a TypeScript or "
                "JavaScript run reads, but FEATUREFLIP_LANGUAGES includes neither"
            )
        if key_positions and not KEY_POSITION_LANGUAGES & set(languages):
            # Every other language's run drops them, so the input would be
            # read and then silently match nothing.
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS value(s) "
                f"{', '.join(repr(f'{name}[{index}]') for name, index in key_positions if isinstance(index, int))} "
                "name the position of the key, which only a Python, Go, TypeScript or "
                "JavaScript run reads, but FEATUREFLIP_LANGUAGES includes none of them"
            )
        suffixed = [
            name for name in (*accessors, *negated_accessors, *ambiguous_accessors) if name.endswith(("?", "!"))
        ]
        if suffixed and not SUFFIXED_ACCESSOR_LANGUAGES & set(languages):
            # Every configured run would drop these (`accessors_for`), so the
            # input would be read and then silently match nothing.
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS value(s) "
                f"{', '.join(repr(name) for name in suffixed)} end in ? or !, which "
                "only a Ruby method name can, but FEATUREFLIP_LANGUAGES includes "
                "neither ruby nor erb"
            )

        # Lower-cased before the check: the wire value is lowercase, but the
        # API's own `status` field is PascalCase, so "Dead" is an easy thing
        # for a human to write in a workflow.
        staleness = _get(env, "FEATUREFLIP_STALENESS", DEFAULT_STALENESS).lower()
        if staleness not in STALENESS_VALUES:
            raise ConfigError(
                f"unsupported FEATUREFLIP_STALENESS value: "
                f"{_get(env, 'FEATUREFLIP_STALENESS', DEFAULT_STALENESS)!r}; "
                f"expected one of {', '.join(STALENESS_VALUES)}"
            )

        # Lower-cased like `staleness`, and for the same reason: the value is
        # hand-written in a workflow file, where `Archive-On-Merge` is an easy
        # and harmless-looking thing to type.
        mode = _get(env, "FEATUREFLIP_MODE", DEFAULT_MODE).lower()
        if mode not in MODES:
            raise ConfigError(
                f"unsupported FEATUREFLIP_MODE value: "
                f"{_get(env, 'FEATUREFLIP_MODE', DEFAULT_MODE)!r}; "
                f"expected one of {', '.join(MODES)}"
            )

        api_url = _get(env, "FEATUREFLIP_API_URL", DEFAULT_API_URL)
        _ensure_absolute_url(api_url)

        return cls(
            api_token=_get(env, "FEATUREFLIP_API_TOKEN", ""),
            org=_get(env, "FEATUREFLIP_ORG", ""),
            project=_get(env, "FEATUREFLIP_PROJECT", ""),
            api_url=api_url,
            mode=mode,
            # NOT lower-cased, unlike `mode` and `staleness`: those are this
            # tool's own enums, while this names an environment the customer
            # created in GitHub and may legitimately have capitalised. The
            # comparison in `deploy._skip_reason` is case-insensitive instead,
            # so the value is carried through as written and still matches.
            deployment_environment=_get(
                env,
                "FEATUREFLIP_DEPLOYMENT_ENVIRONMENT",
                DEFAULT_DEPLOYMENT_ENVIRONMENT,
            ),
            deployed_refs=_parse_deployed_refs(_get(env, "FEATUREFLIP_DEPLOYED_REFS", "")),
            staleness=staleness,
            directories=_split_csv(_get(env, "FEATUREFLIP_DIRECTORIES", "."), default=(".",)),
            languages=languages,
            accessors=accessors,
            key_positions=key_positions,
            first_argument_accessors=_first_argument_accessors(other_accessors, accessors),
            negated_accessors=negated_accessors,
            ambiguous_accessors=ambiguous_accessors,
            member_accessors=member_accessors,
            ready_members=ready_members,
            side_effect_free_modules=_split_csv(
                _get(env, "FEATUREFLIP_SIDE_EFFECT_FREE_MODULES", ""), default=()
            ),
            side_effect_free_calls=_parse_call_names(
                _get(env, "FEATUREFLIP_SIDE_EFFECT_FREE_CALLS", ""), "FEATUREFLIP_SIDE_EFFECT_FREE_CALLS"
            ),
            test_setters=_parse_call_names(
                _get(env, "FEATUREFLIP_TEST_SETTERS", ""), "FEATUREFLIP_TEST_SETTERS"
            ),
            trusted_accessors=_parse_trusted_accessors(
                _get(env, "FEATUREFLIP_TRUSTED_ACCESSORS", ""), accessors
            ),
            trusted_loggers=_parse_trusted_loggers(_get(env, "FEATUREFLIP_TRUSTED_LOGGERS", "")),
            trusted_sources=_parse_trusted_sources(_get(env, "FEATUREFLIP_TRUSTED_SOURCES", "")),
            gates=gates,
            ignore=frozenset(_split_csv(_get(env, "FEATUREFLIP_IGNORE", ""), default=())),
            flags=frozenset(_split_csv(_get(env, "FEATUREFLIP_FLAGS", ""), default=())),
            base_branch=_get(env, "FEATUREFLIP_BASE_BRANCH", DEFAULT_BASE_BRANCH),
            pr_labels=_split_csv(_get(env, "FEATUREFLIP_PR_LABELS", ""), default=()),
            dry_run=_parse_bool(
                "FEATUREFLIP_DRY_RUN", _get(env, "FEATUREFLIP_DRY_RUN", "")
            ),
            inline_wrappers=_parse_bool(
                "FEATUREFLIP_INLINE_WRAPPERS",
                _get(env, "FEATUREFLIP_INLINE_WRAPPERS", "true"),
            ),
            max_prs=_parse_non_negative_int(
                "FEATUREFLIP_MAX_PRS",
                _get(env, "FEATUREFLIP_MAX_PRS", str(DEFAULT_MAX_PRS)),
            ),
            key_aliases=_parse_key_aliases(_get(env, "FEATUREFLIP_KEY_ALIASES", "")),
            flag_maps=flag_maps,
            workspace_packages=_parse_workspace_packages(_get(env, "FEATUREFLIP_WORKSPACE_PACKAGES", "off")),
            independent_test_files=_parse_test_file_globs(
                "FEATUREFLIP_INDEPENDENT_TEST_FILES", _get(env, "FEATUREFLIP_INDEPENDENT_TEST_FILES", "")
            ),
            isolated_test_mocks=_parse_bool(
                "FEATUREFLIP_ISOLATED_TEST_MOCKS", _get(env, "FEATUREFLIP_ISOLATED_TEST_MOCKS", "false")
            ),
            isolated_test_files=_parse_isolated_test_files(_get(env, "FEATUREFLIP_ISOLATED_TEST_FILES", "")),
            built_workspace_packages=_parse_built_workspace_packages(
                _get(env, "FEATUREFLIP_BUILT_WORKSPACE_PACKAGES", ""),
                _get(env, "FEATUREFLIP_WORKSPACE_PACKAGES", "off"),
            ),
        )


#: An accessor name is pasted into the rewrite rules as TEXT, inside a
#: tree-sitter predicate string: `(#eq? @sdk_fn "NAME")`. A name containing a
#: quote therefore closes that string and appends whatever follows to the
#: query, which is arbitrary control over what the engine rewrites in the
#: customer's repository. Flag keys get a laxer allow-list because a key
#: legitimately contains `-`; an accessor is a function name in the target
#: language, so it can be held to the identifier shape every one of those
#: languages shares — and is, deliberately, at the narrowest point.
#:
#: The one widening is a single trailing `?` or `!`, which is part of a Ruby
#: method's name (`enabled?`, `is_enabled?`) and of no other supported
#: language's. Neither character is special anywhere such a name is written:
#: a query string literal escapes only `"` and `\`, a TOML basic string the
#: same, and `#eq?`/`#not-eq?` compare text rather than match a pattern. Every
#: Python pattern built from a name escapes it. Such a name reaches only the
#: languages in :data:`~flag_cleanup.rule_synthesis.SUFFIXED_ACCESSOR_LANGUAGES`;
#: see :func:`~flag_cleanup.rule_synthesis.accessors_for`.
_ACCESSOR_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*[?!]?\Z")


#: ``flag_is_active[1]``: a Python accessor whose key is the argument at that
#: index, counting from 0. Up to 9, which is further than any real read puts
#: it; each index is one more anchored wildcard in the generated rule.
_KEY_POSITION_RE = re.compile(
    r"\A(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?P<index>[0-9])\]|\{(?P<prop>[A-Za-z_$][A-Za-z0-9_$]*)\})\Z"
)


#: The words that make an accessor's name read as the flag's OPPOSITE:
#: ``isDisabled``, ``is_not_enabled``, ``featureOff``, ``isHidden``, Pennant's
#: ``inactive``. Compared against the name's words (split at ``_`` and at each
#: lower-to-upper case change), never as substrings, so ``isOffered`` and
#: ``noticeEnabled`` are not caught; ``on`` followed or preceded by ``off``
#: (``isOnOff``, ``on_off_flag``) names a toggle, not its off state. A name
#: holding one must say which way it reads: ``!name`` when it returns the
#: opposite of the served value, ``+name`` when it returns the served value
#: regardless of its name. Folding it either way by guess is the failure this
#: exists to stop: a read folded as the served value when it returns the
#: opposite keeps the branch the removal was meant to delete.
NEGATIVE_WORDS = frozenset(
    {
        "not", "no", "non", "isnt", "disable", "disabled", "deactivated", "inactive",
        "off", "hidden", "blocked", "unavailable", "optout",
    }
)

_WORD_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def reads_as_negative(name: str) -> bool:
    """Whether ``name``, a function name, holds a word of :data:`NEGATIVE_WORDS`."""
    words = [
        word.lower()
        for part in name.rstrip("?!").split("_")
        for word in _WORD_RE.findall(part)
    ]
    # `opt_out`/`optOut` is one word here.
    words = [
        "optout" if (word, nxt) == ("opt", "out") else word
        for word, nxt in zip(words, [*words[1:], ""])
    ]
    for index, word in enumerate(words):
        if word not in NEGATIVE_WORDS:
            continue
        if word == "off" and "on" in words[max(index - 1, 0) : index + 2]:
            continue
        return True
    return False


_MEMBER_ACCESSOR_RE = re.compile(r"\A(?P<name>[A-Za-z_][A-Za-z0-9_]*)\.(?P<member>[A-Za-z_][A-Za-z0-9_]*)\Z")


def _parse_member_accessors(value: str) -> tuple[tuple[tuple[str, str], ...], str]:
    """Split ``name.member`` items (an accessor returning an object whose
    ``member`` is the flag's value) out of ``FEATUREFLIP_ACCESSORS``; return
    them and the rest of the value. A name may be given one member only.
    Exactly ``name.member``: a gate component (``Flags.Gate[name]``) and any
    other dotted item are left to :func:`_parse_accessors`."""
    pairs: dict[str, str] = {}
    rest: list[str] = []
    for item in _split_csv(value, default=()):
        match = _MEMBER_ACCESSOR_RE.match(item)
        if match is None:
            # Anything else, `Flags.Gate[name]` and `a.b.c` included, is for
            # `_parse_accessors` to accept or reject.
            rest.append(item)
            continue
        name, member = match["name"], match["member"]
        if pairs.get(name, member) != member:
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS names {name!r} with two members; one member holds the flag's value"
            )
        pairs[name] = member
    return tuple(pairs.items()), ", ".join(rest)


def _parse_ready_members(
    value: str, member_accessors: tuple[tuple[str, str], ...]
) -> tuple[tuple[str, str], ...]:
    """``FEATUREFLIP_READY_MEMBERS``: ``name.member`` items, each naming an
    accessor declared with its member in ``FEATUREFLIP_ACCESSORS`` and another
    member of its result, one per accessor."""
    declared = dict(member_accessors)
    pairs: dict[str, str] = {}
    for item in _split_csv(value, default=()):
        match = _MEMBER_ACCESSOR_RE.match(item)
        if match is None:
            raise ConfigError(
                f"FEATUREFLIP_READY_MEMBERS item {item!r} is not `name.member` "
                "(such as `useBooleanFlag.isReady`)"
            )
        name, member = match["name"], match["member"]
        if name not in declared:
            raise ConfigError(
                f"FEATUREFLIP_READY_MEMBERS names {item!r}, but FEATUREFLIP_ACCESSORS does not "
                f"declare {name!r} with the member holding the flag's value (such as `{name}.value`)"
            )
        if member == declared[name]:
            raise ConfigError(
                f"FEATUREFLIP_READY_MEMBERS names {item!r}, the member FEATUREFLIP_ACCESSORS "
                "declares as the flag's value; the ready member is another one"
            )
        if pairs.get(name, member) != member:
            raise ConfigError(f"FEATUREFLIP_READY_MEMBERS names {name!r} with two members; give one")
        pairs[name] = member
    return tuple(pairs.items())


def _first_argument_accessors(value: str, accessors: tuple[str, ...]) -> tuple[str, ...]:
    """The names of ``value`` written ``name[0]``."""
    found = [_KEY_POSITION_RE.match(item.removeprefix("+")) for item in _split_csv(value, default=())]
    named = {match["name"] for match in found if match is not None and match["index"] == "0"}
    return tuple(name for name in accessors if name in named)


def _parse_accessors(
    value: str,
) -> tuple[
    tuple[str, ...],
    tuple[Gate, ...],
    tuple[tuple[str, int | str], ...],
    tuple[str, ...],
    tuple[str, ...],
]:
    """Split, validate and de-duplicate ``FEATUREFLIP_ACCESSORS``.

    Returns the function names and, separately, the gate components
    (``Component[prop]``, or ``Component[prop?show:otherwise]`` for one that
    takes a boolean). A gate never reaches the rules: it is matched in
    Python, against the parsed tree, so it is held to its own shape rather than
    to the function-name one.

    Third, the accessors written with the index of their key
    (``flag_is_active[1]``): the name joins the function names, and the index
    is returned beside it. ``[0]`` is the plain name
    (:func:`_first_argument_accessors` keeps that it was written).

    Fourth, the NEGATED accessors, written ``!name``: a read that returns the
    opposite of the served value. A negated accessor takes no key position,
    and neither marker applies to a gate component.

    Fifth, the AMBIGUOUS names: ones that read as negative
    (:func:`reads_as_negative`) with no marker. They leave the function names
    (and their key positions); a flag read through one is refused. ``+name``
    declares such a name an ordinary accessor.

    De-duplication is not tidiness. Each name becomes one generated rule, and
    two rules sharing a name is a hard engine error — so a repeated value would
    turn a harmless typo into a run that cannot start.
    """
    names = _split_csv(value, default=())
    negated: dict[str, None] = {}
    confirmed: set[str] = set()
    for item in names:
        if item.startswith("!"):
            negated[item[1:]] = None
        elif item.startswith("+"):
            # `+flag_off[1]` confirms `flag_off`: the position is parsed below.
            confirmed.add(re.split(r"[\[{]", item[1:], maxsplit=1)[0])
    names = tuple(item[1:] if item.startswith("+") else item for item in names if not item.startswith("!"))
    bad_negated = [name for name in negated if not _ACCESSOR_RE.match(name)]
    if bad_negated:
        raise ConfigError(
            f"unsupported FEATUREFLIP_ACCESSORS value(s): "
            f"{', '.join(repr('!' + name) for name in bad_negated)}; a negated accessor "
            "is a plain function name after the `!`, matching [A-Za-z_][A-Za-z0-9_]* "
            "with at most one trailing ? or ! (Ruby only). It cannot carry a key "
            "position, a key property or a gate component"
        )
    plain = {re.split(r"[\[{]", name, maxsplit=1)[0] for name in names}
    both = sorted(name for name in negated if name in plain)
    if both:
        raise ConfigError(
            f"FEATUREFLIP_ACCESSORS names {', '.join(repr(n) for n in both)} both "
            "negated (`!name`) and not; a read returns the served value or its "
            "opposite, never both"
        )
    gates = {gate: None for name in names if (gate := parse_gate(name)) is not None}
    names = tuple(name for name in names if parse_gate(name) is None)
    positions: dict[str, int | str] = {}
    first: set[str] = set()  # written `name[0]`
    plain: list[str] = []
    for name in names:
        match = _KEY_POSITION_RE.match(name)
        if match is None:
            plain.append(name)
            continue
        plain.append(match["name"])
        index = match["prop"] if match["prop"] else int(match["index"])
        if index == 0:
            first.add(match["name"])
        if positions.get(match["name"], index) != index or index and match["name"] in first:
            raise ConfigError(
                f"FEATUREFLIP_ACCESSORS names {match['name']!r} with two key positions; "
                "an accessor reads its key from one argument"
            )
        if index:
            positions[match["name"]] = index
    clashing = sorted(name for name in positions if name in names)
    if clashing:
        raise ConfigError(
            f"FEATUREFLIP_ACCESSORS names {', '.join(repr(n) for n in clashing)} both "
            "with and without a key position; an accessor reads its key from one argument"
        )
    names = tuple(plain)
    invalid = [name for name in names if not _ACCESSOR_RE.match(name)]
    if invalid:
        raise ConfigError(
            f"unsupported FEATUREFLIP_ACCESSORS value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be a function "
            "name in your source, matching [A-Za-z_][A-Za-z0-9_]* with at most one "
            "trailing ? or ! (Ruby only), a gate component and its key prop, "
            "like FlagGate[flag], or a boolean gate component and its props, like "
            "ConditionallyRender[condition?show:elseShow]. Function names are "
            "substituted into the rewrite rules as text, so anything else either "
            "fails the engine or silently changes which calls are matched"
        )
    seen: dict[str, None] = {}
    for name in names:
        seen[name] = None
    # A name that reads as the flag's opposite and says neither `!` nor `+`
    # is no accessor for the run: a flag read through it is refused, naming
    # it (`orchestrate._refuse_ambiguous_accessors`), every other flag goes
    # ahead.
    ambiguous = tuple(name for name in seen if name not in confirmed and reads_as_negative(name))
    for name in ambiguous:
        del seen[name]
        positions.pop(name, None)
    return tuple(seen), tuple(gates), tuple(positions.items()), tuple(negated), ambiguous


def _parse_call_names(value: str, variable: str = "FEATUREFLIP_SIDE_EFFECT_FREE_CALLS") -> tuple[str, ...]:
    """Split, validate and de-duplicate ``FEATUREFLIP_SIDE_EFFECT_FREE_CALLS``
    (or another list of plain function names, named by ``variable``).

    Held to the ``accessors`` shape (:data:`_ACCESSOR_RE`) for the same
    reason: a name is compared with a callee's name, and anything that is not
    a plain function name would match nothing, silently. A gate component has
    no meaning here and is refused like any other non-name.
    """
    names = _split_csv(value, default=())
    invalid = [name for name in names if not _ACCESSOR_RE.match(name)]
    if invalid:
        raise ConfigError(
            f"unsupported {variable} value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be a function "
            "or method name in your source, matching [A-Za-z_][A-Za-z0-9_]* with at "
            "most one trailing ? or ! (Ruby only). A call is matched by the name it "
            "ends in, so anything else would match nothing"
        )
    return tuple(dict.fromkeys(names))


#: A qualified callable: dotted segments (a Python module path), the last one the
#: accessor's own name.
_TRUSTED_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\Z")


def _parse_trusted_accessors(value: str, accessors: tuple[str, ...]) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_TRUSTED_ACCESSORS``: qualified callables
    (``sentry.features.has``) whose last segment is one of ``accessors``. A name that is
    not qualified, or that names no accessor, would trust nothing, silently."""
    from flag_cleanup import ts_trusted_reads

    names = tuple(_split_csv(value.replace("\n", ","), default=()))
    ends = {
        name: ts_trusted_reads.accessor(name) if ts_trusted_reads.is_entry(name) else name.rpartition(".")[2]
        for name in names
    }
    invalid = [
        name for name in names
        if (ends[name] is None if ts_trusted_reads.is_entry(name) else not _TRUSTED_RE.match(name))
    ]
    if invalid:
        raise ConfigError(
            "unsupported FEATUREFLIP_TRUSTED_ACCESSORS value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be a qualified "
            "name, the module path and the accessor's name joined by dots "
            "(`myapp.features.has`), or, for TypeScript and JavaScript, the module's path from "
            "the repository root, `#` and the export (`src/lib/features#isOn`)"
        )
    plain = {a.split("[", 1)[0].split("{", 1)[0] for a in accessors}
    unknown = [name for name in names if ends[name] not in plain]
    if unknown:
        raise ConfigError(
            "FEATUREFLIP_TRUSTED_ACCESSORS value(s) "
            f"{', '.join(repr(name) for name in unknown)} end in a name that is not "
            "among FEATUREFLIP_ACCESSORS; a trusted accessor must also be an accessor"
        )
    return tuple(dict.fromkeys(names))


def _parse_test_file_globs(name: str, value: str) -> tuple[str, ...]:
    """Split and validate a test-file glob input (``name``), in the grammar of
    ``isolated-test-files`` (:func:`_parse_isolated_test_files`)."""
    from flag_cleanup import ts_isolation

    entries = ts_isolation.split_patterns(value)
    problems = [f"{entry!r} {why}" for entry in entries if (why := ts_isolation.pattern_problem(entry))]
    if problems:
        raise ConfigError(f"unsupported {name} value(s): " + "; ".join(problems))
    return tuple(dict.fromkeys(entries))


def _parse_isolated_test_files(value: str) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_ISOLATED_TEST_FILES``: path globs relative to the
    repository root, one per line or comma-separated. A glob that cannot be read would declare
    nothing, silently, so it fails the run."""
    from flag_cleanup import ts_isolation

    entries = ts_isolation.split_patterns(value)
    problems = [f"{entry!r} {why}" for entry in entries if (why := ts_isolation.pattern_problem(entry))]
    if problems:
        raise ConfigError("unsupported FEATUREFLIP_ISOLATED_TEST_FILES value(s): " + "; ".join(problems))
    return tuple(dict.fromkeys(entries))


#: An npm package name: lower case, an optional ``@scope/``, no leading ``.``
#: or ``_`` in either part, and none of the characters a path or version adds.
_PACKAGE_NAME_RE = re.compile(r"\A(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*\Z")


def _parse_built_workspace_packages(value: str, workspace_packages: str) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_BUILT_WORKSPACE_PACKAGES``: package names, one per line
    or comma-separated. A name that is not a package's, or the input without
    ``workspace-packages: follow``, would declare nothing, silently, so it fails the run."""
    names = tuple(dict.fromkeys(item.strip() for item in re.split(r"[,\n]", value) if item.strip()))
    invalid = [name for name in names if not _PACKAGE_NAME_RE.match(name)]
    if invalid:
        raise ConfigError(
            "unsupported FEATUREFLIP_BUILT_WORKSPACE_PACKAGES value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be a package name as its "
            "package.json spells it (`@acme/utils`), not a path, a glob or a version"
        )
    if names and workspace_packages.strip().lower() != "follow":
        raise ConfigError(
            "FEATUREFLIP_BUILT_WORKSPACE_PACKAGES needs FEATUREFLIP_WORKSPACE_PACKAGES=follow: "
            "without it no workspace package is followed, so the declaration would change nothing"
        )
    return names


def _parse_trusted_sources(value: str) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_TRUSTED_SOURCES``: ``<receiver>.<method>``
    entries (``store.get``). A bare name has no receiver to match, so it would trust
    nothing, silently."""
    from flag_cleanup import trusted_sources

    names = _split_csv(value, default=())
    invalid = [name for name in names if not trusted_sources.PATTERN.match(name)]
    if invalid:
        raise ConfigError(
            "unsupported FEATUREFLIP_TRUSTED_SOURCES value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be a receiver and a "
            "method joined by a dot (`store.get`)"
        )
    return tuple(dict.fromkeys(names))


def _parse_trusted_loggers(value: str) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_TRUSTED_LOGGERS``: ``<import path>.<Function>``
    entries (``github.com/acme/app/pkg/logger.L``). A bare name (``logger.L`` is read as
    the import path ``logger``) would match no import, so trust nothing, silently: the
    path must be one an import can spell, and the function a Go identifier."""
    from flag_cleanup import trusted_loggers

    names = _split_csv(value, default=())
    invalid = [name for name in names if not trusted_loggers.PATTERN.match(name)]
    if invalid:
        raise ConfigError(
            "unsupported FEATUREFLIP_TRUSTED_LOGGERS value(s): "
            f"{', '.join(repr(name) for name in invalid)}; each must be the import path "
            "of a Go package and the name of its logging function, joined by a dot "
            "(`github.com/acme/app/pkg/logger.L`)"
        )
    return tuple(dict.fromkeys(names))


#: A deployed ref is pasted into a compare URL's PATH, as the first half of
#: ``{ref}...{merge}``. Held to the characters a plain git ref name uses, so
#: none of the ways a value could change the question gets through: a ``...``
#: or ``..`` that re-splits the compare, a ``?`` or ``#`` that ends the path
#: early, whitespace, or the reflog syntax ``@{``. Narrower than git itself
#: allows, deliberately — a tag that needs more is rare, and one that slipped
#: through would compare against something nobody configured.
_DEPLOYED_REF_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._/+-]*\Z")


def _parse_deployed_refs(value: str) -> tuple[str, ...]:
    """Split, validate and de-duplicate ``FEATUREFLIP_DEPLOYED_REFS``.

    Newlines AND commas separate, because a YAML block scalar is the natural
    way to list refs in a workflow and every other list input here takes
    commas. De-duplicated keeping first position: each ref costs one compare
    per outstanding flag, and a repeat only pays for the same answer twice.
    """
    refs = tuple(item.strip() for item in re.split(r"[,\n]", value) if item.strip())
    invalid = [ref for ref in refs if not _is_plain_ref(ref)]
    if invalid:
        raise ConfigError(
            f"unsupported FEATUREFLIP_DEPLOYED_REFS value(s): "
            f"{', '.join(repr(ref) for ref in invalid)}; each must be a tag, branch "
            "or commit sha made of letters, digits and . _ / + -, starting with "
            "a letter, digit or _, with no '..', no '//', no '/'-separated part "
            "starting with '.', and not ending in '/', '.' or '.lock'. Each is "
            "compared against your removals' merge commits in a GitHub API path, "
            "so anything else would compare against a ref you did not name"
        )
    return tuple(dict.fromkeys(refs))


#: The key grammar Featureflip itself enforces: lowercase alphanumeric
#: segments joined by single ``-`` or ``_``. The left side of an alias names a
#: flag in Featureflip, so it can be nothing else.
PLATFORM_KEY_RE = re.compile(r"\A[a-z0-9]+(?:[_-][a-z0-9]+)*\Z")


#: The values of ``workspace-packages``.
WORKSPACE_PACKAGES_VALUES = ("off", "follow")


def _parse_workspace_packages(value: str) -> str:
    """``FEATUREFLIP_WORKSPACE_PACKAGES``, lower-cased; refused when it is not
    one of :data:`WORKSPACE_PACKAGES_VALUES`."""
    mode = value.strip().lower()
    if mode not in WORKSPACE_PACKAGES_VALUES:
        raise ConfigError(
            f"unsupported FEATUREFLIP_WORKSPACE_PACKAGES value: {value!r}; "
            f"expected one of {', '.join(WORKSPACE_PACKAGES_VALUES)}"
        )
    return mode


_FLAG_MAP_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")


def _parse_flag_maps(value: str) -> tuple[str, ...]:
    """Split and validate ``FEATUREFLIP_FLAG_MAPS``: comma- or newline-separated
    plain names. A name that is not an identifier, or is listed twice, refuses the
    run: the name decides which subscripts are folded to a literal."""
    names = [item.strip() for item in re.split(r"[,\n]", value) if item.strip()]
    for name in names:
        if _FLAG_MAP_NAME.match(name) is None:
            raise ConfigError(f"FEATUREFLIP_FLAG_MAPS entry {name!r} is not a plain identifier")
    if len(set(names)) != len(names):
        raise ConfigError("FEATUREFLIP_FLAG_MAPS lists a name more than once")
    return tuple(names)


def _parse_key_aliases(value: str) -> tuple[tuple[str, str], ...]:
    """Split and validate ``FEATUREFLIP_KEY_ALIASES``.

    Entries are ``featureflip-key=code-key``, separated by commas or newlines
    (a YAML block scalar is the natural way to list many). Strict, and every
    ambiguity refuses the run rather than picking a winner: an alias decides
    which code a removal deletes, so a typo here must never become a removal
    of the wrong reads.

    * The left side must be a key Featureflip can hold
      (:data:`PLATFORM_KEY_RE`); the right side a spelling the rewrite can
      search for (:data:`~flag_cleanup.piranha_runner.CODE_KEY_RE`).
    * A Featureflip key listed twice is refused, even with the same spelling.
    * Two Featureflip keys mapped to one spelling are refused: removing one
      would delete the other's reads.
    * A spelling that is also another entry's Featureflip key is refused, for
      the same reason: the code's reads of it would belong to two flags.
    """
    entries = [item.strip() for item in re.split(r"[,\n]", value) if item.strip()]
    aliases: dict[str, str] = {}
    owners: dict[str, str] = {}
    for entry in entries:
        featureflip_key, sep, code_key = entry.partition("=")
        featureflip_key, code_key = featureflip_key.strip(), code_key.strip()
        if not sep or not featureflip_key or not code_key:
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES entry {entry!r} is not featureflip-key=code-key"
            )
        if not PLATFORM_KEY_RE.match(featureflip_key):
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES entry {entry!r}: {featureflip_key!r} is not a "
                "Featureflip flag key (lowercase letters and digits, in segments joined "
                "by single '-' or '_')"
            )
        if not CODE_KEY_RE.match(code_key):
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES entry {entry!r}: {code_key!r} cannot be searched "
                "for safely. A code key is letters, digits, '_', '-', '.' and ':', and "
                "starts and ends with a letter, digit or '_'"
            )
        if featureflip_key in aliases:
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES names {featureflip_key!r} more than once; "
                "give each flag one code key"
            )
        if code_key in owners:
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES maps both {owners[code_key]!r} and "
                f"{featureflip_key!r} to {code_key!r}; the code's reads of it can "
                "belong to only one flag"
            )
        aliases[featureflip_key] = code_key
        owners[code_key] = featureflip_key
    for code_key, featureflip_key in owners.items():
        if code_key in aliases and code_key != featureflip_key:
            raise ConfigError(
                f"FEATUREFLIP_KEY_ALIASES maps {featureflip_key!r} to {code_key!r}, which "
                "is also a flag the input aliases; the code's reads of it can belong "
                "to only one flag"
            )
    return tuple(aliases.items())


def _is_plain_ref(ref: str) -> bool:
    return (
        _DEPLOYED_REF_RE.match(ref) is not None
        and ".." not in ref
        and "//" not in ref
        and not ref.endswith(("/", ".", ".lock"))
        # git forbids a component starting with `.`, and a `.` segment is one
        # a URL normaliser may silently drop, comparing a ref nobody named.
        and not any(part.startswith(".") for part in ref.split("/"))
    )


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    """``env[name]`` stripped, falling back to ``default`` when blank OR absent.

    The "blank" half is the point: ``.get(name, default)`` only fires on
    absence, so a set-but-empty variable silently defeats every default.
    """
    value = env.get(name)
    if value is None:
        return default
    return value.strip() or default


def _ensure_absolute_url(value: str) -> None:
    """Reject an ``api-url`` httpx cannot build a request from.

    Every other malformed input in this file aborts with a one-liner and exit
    2 before anything is touched. A scheme-less value (``api.featureflip.io``,
    the obvious thing to write) did not: it survived here, survived the
    preflight, and died on the first request as
    ``httpx.UnsupportedProtocol: Request URL is missing an 'http://' or
    'https://' protocol`` — a type ``__main__`` does not recognise, so the
    customer got a raw traceback and exit 1 where the README promises exit 2
    and "nothing was modified". The value is a workflow input, so a typo in it
    is configuration, not a bug.

    The host is not resolved and nothing is requested: this asks only whether
    the string is a URL httpx can send a request to. The value is echoed back
    through :func:`~flag_cleanup.urls.redact_userinfo` — not
    ``without_userinfo``, which parses the URL to keep the host and port
    intact, and much of what reaches these messages is by definition something
    that did not parse — because a self-hosted ``api-url`` may carry
    credentials and a workflow log is world-readable on a public repository.
    """
    try:
        parts = urlsplit(value)
        # `.port` is read for its PARSE, not its value: `SplitResult` splits
        # the authority lazily, so this is where an unbracketed IPv6 literal, a
        # non-numeric port or one outside 0-65535 actually raises. Left
        # unasked, those reached httpx instead — `httpx.InvalidURL`, a type
        # `__main__` does not recognise, so a typo'd port printed a traceback
        # and exited 1 rather than the documented exit 2.
        scheme, netloc, _port = parts.scheme.lower(), parts.netloc, parts.port
    except ValueError as exc:
        raise ConfigError(
            f"FEATUREFLIP_API_URL is not a valid URL: {redact_userinfo(value)!r} ({exc})"
        ) from exc
    if scheme not in ("http", "https") or not netloc:
        raise ConfigError(
            f"FEATUREFLIP_API_URL must be an absolute http(s) URL, got "
            f"{redact_userinfo(value)!r} — include the scheme, e.g. {DEFAULT_API_URL}"
        )
    # httpx turns URL userinfo into Basic auth, and on the wire that takes the
    # one `Authorization` header the Featureflip token needs: the token would
    # never be sent, every request would be refused, and the error would blame
    # the token. Both cannot travel, so this is refused rather than one of
    # them dropped without a word.
    if "@" in netloc:
        raise ConfigError(
            f"FEATUREFLIP_API_URL must not carry credentials, got "
            f"{redact_userinfo(value)!r}. Requests authenticate with "
            "FEATUREFLIP_API_TOKEN in the Authorization header, which user:password@ "
            "in the URL would replace; remove that part of the URL"
        )
    # `urlsplit` silently drops a tab or newline and keeps a NUL or DEL, and
    # never looks at IDNA, so each of those passed the checks above and died
    # at the first request as `httpx.InvalidURL` or an `IDNAError` —
    # tracebacks, exit 1. Asking httpx itself to parse the URL, and decoding
    # and length-checking the host the way the connection will, catches them
    # here instead.
    try:
        url = httpx.URL(value)
        url.host  # decodes `xn--` labels, raising on a malformed one
        url.raw_host.decode("ascii").encode("idna")  # empty or over-long labels
    except (httpx.InvalidURL, UnicodeError) as exc:
        raise ConfigError(
            f"FEATUREFLIP_API_URL is not a valid URL: {redact_userinfo(value)!r} ({exc})"
        ) from exc


def _parse_non_negative_int(name: str, value: str) -> int:
    """Parse a count, refusing anything that is not clearly one.

    Strict for the same reason :func:`_parse_bool` is: this value bounds how
    much a single run may do to the customer's repository, and a lenient parse
    fails toward the destructive side. ``int("10 ")`` works, ``int("ten")``
    raises a ``ValueError`` nobody catches, and a silent fallback to the
    default would turn ``max-prs: 1000`` typed as ``max-prs: 1OOO`` into a
    number the workflow never asked for — in either direction.
    """
    try:
        parsed = int(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None
    if parsed < 0:
        raise ConfigError(f"{name} cannot be negative, got {parsed} (use 0 for no limit)")
    return parsed


def _split_csv(value: str, *, default: tuple[str, ...]) -> tuple[str, ...]:
    """Split a comma-separated env value, trimming whitespace and blanks."""
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items or default


_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})


def _parse_bool(name: str, value: str) -> bool:
    """Parse a boolean env value, rejecting anything that isn't clearly one.

    Deliberately strict, because for ``dry-run``, the boolean it was written
    for, a lenient parse fails toward the destructive side: a typo like ``ture`` or a
    quoted ``"true"`` would silently read as False and open real pull requests
    against the customer's repository. Every other malformed input in this file
    aborts with a clear message before anything is touched (exit 2); this one
    must too, rather than being the one place a typo means "go ahead".
    """
    token = value.strip().lower()
    if token in _TRUE:
        return True
    if token in _FALSE:
        return False
    raise ConfigError(
        f"{name} must be one of true/false (also accepted: "
        f"1/0, yes/no, on/off) — got {value!r}. Refusing to guess, because "
        f"guessing wrong here opens real pull requests."
    )
