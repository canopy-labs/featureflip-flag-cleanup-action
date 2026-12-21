"""Generate extra rewrite rules for a project's own flag-read accessors.

Most codebases do not call the SDK at the point of the flag read. They wrap it
-- ``useFlag('web-onboarding')`` over a typed registry -- because that is the
tidy thing to do. The rules ship knowing only the SDK's own names, so every
such call site is invisible to the engine and the flag reports ``no-changes``:
a green run, no pull request, and nothing anywhere saying why. This module is
what lets a project name its wrapper.

**Why generate rules instead of widening a predicate.** A query may hold only
one top-level pattern, so alternation over callee names is not expressible in
one rule, and the obvious escape -- ``(#any-of? @sdk_fn "a" "b")`` -- is
SILENTLY IGNORED by Piranha's bundled tree-sitter. An ignored predicate does
not fail; it stops constraining, leaving ``@sdk_fn`` unbound so the rule
matches *any* call whose first argument is the flag key. See the
``#any-of?`` section of this tool's CLAUDE.md, and
``test_rules_use_no_ignored_predicates``. So: one rule per name, each with
``#eq?``, which means cloning.

**What makes cloning cheap.** The seed read rules carry
``groups = [...]`` and the ``*_edges.toml`` files wire the cleanup cascade on
the GROUP, never on a rule name. A clone that keeps its template's groups
inherits the entire cascade with no edge changes at all.

**Kotlin does not come through here.** Its rule matches a sentinel rather than
a name, because Kotlin rules cannot read a string literal and so cannot tell
one flag's guard from another's. Accessor support for Kotlin lives in
``kotlin_sentinel``, which is what knows the names there.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = [
    "SUFFIXED_ACCESSOR_LANGUAGES",
    "SynthesisError",
    "accessors_for",
    "cross_file_key_rules",
    "generated_rule_names",
    "is_negated",
    "negating",
    "with_negated_const_rules",
    "with_accessors",
    "with_accessor_const_rules",
    "with_accessor_guards",
]


#: The languages whose method names may end in `?` or `!`: Ruby, and ERB,
#: whose code is Ruby. A run of any other language never sees such a name.
SUFFIXED_ACCESSOR_LANGUAGES = frozenset({"ruby", "erb"})

#: Laravel Pennant's read, `Feature::active('k')`, as the `accessors` input names it.
PENNANT_ACTIVE = "active"
#: The function the engine's Blade view reads Pennant's `@feature(...)` directive
#: family through. No PHP code defines it; the engine refuses a template that
#: spells it.
BLADE_FEATURE = "__blade_feature"


_POSITIONED = re.compile(
    r"\A(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?P<index>[1-9])\]|\{(?P<prop>[A-Za-z_$][A-Za-z0-9_$]*)\})\Z"
)


def encode_positions(accessors, positions: Mapping[str, int | str] | None) -> tuple[str, ...]:
    """``accessors`` with each one that has a key position spelled ``name[index]``,
    or ``name{prop}`` for a key that is a property of an object-literal argument.

    The passes that take a key to be the FIRST argument compare a callee's name
    with the accessor set, so ``get[1]`` never matches ``get(KEY, …)`` there,
    and the passes that know about positions read the index back with
    :func:`positions_of`. One tuple carries both, so a pass that is not told
    about positions cannot treat a positioned accessor as a first-argument one.
    """
    positions = positions or {}
    return tuple(_spelled(name, positions[name]) if name in positions else name for name in accessors)


def _spelled(name: str, position: int | str) -> str:
    return f"{name}{{{position}}}" if isinstance(position, str) else f"{name}[{position}]"


def plain_name(accessor: str) -> str:
    """``accessor`` without the position :func:`encode_positions` spelled onto it."""
    match = _POSITIONED.match(accessor)
    return match["name"] if match is not None else accessor


def positions_of(accessors) -> dict[str, int | str]:
    """The ``{name: index}`` (``{name: property}`` for a property key) of the entries :func:`encode_positions` spelled."""
    found: dict[str, int | str] = {}
    for accessor in accessors:
        match = _POSITIONED.match(accessor)
        if match is not None:
            found[match["name"]] = int(match["index"]) if match["index"] else match["prop"]
    return found


def accessors_for(language: str, accessors: tuple[str, ...]) -> tuple[str, ...]:
    """``accessors`` as one ``language``'s run takes them.

    A name ending in `?` or `!` cannot be a callee anywhere but Ruby, so it is
    dropped for every other language rather than handed on to match nothing.
    Dropped, not merely harmless: those runs build patterns, rule names and
    stub matchers from the names, and none of that code has to consider a
    character no identifier of its language can hold.
    """
    if language in SUFFIXED_ACCESSOR_LANGUAGES:
        return accessors
    kept = tuple(name for name in accessors if not name.endswith(("?", "!")))
    if language == "blade" and PENNANT_ACTIVE in kept and BLADE_FEATURE not in kept:
        # Pennant's `@feature('k')` is `Feature::active('k')`, and the engine's
        # Blade view reads it through `__blade_feature('k')`: a run that folds
        # `Feature::active` folds the directive too, and one that does not
        # leaves both. The view has no other spelling of it, so nothing else
        # can match the name.
        kept = (*kept, BLADE_FEATURE)
    return kept


class SynthesisError(RuntimeError):
    """A rule file did not have the shape this module requires.

    Raised rather than returning the text unchanged: a silent no-op here means
    the accessor the customer configured is quietly ignored, which is the exact
    failure this module exists to remove.
    """


#: The predicate that pins a seed rule to one callee name. The capture name is
#: shared by every language whose rules match a literal (`ts`, `java`, `go`,
#: `python`, `swift`); Kotlin uses the same capture for its sentinel, which is
#: why the sentinel value is excluded below.
_SDK_FN_PREDICATE = re.compile(r'\(#eq\? @sdk_fn "([^"]*)"\)')

#: A Kotlin seed rule reads `(#eq? @sdk_fn "@sentinel")`. `@` cannot start an
#: identifier, so this also rejects any other hole that lands in this position.
_HOLE = re.compile(r"\A@")

_RULE_HEADER = "[[rules]]"

#: A query line opening with this is an ARM only an accessor clone carries.
#: The seed keeps it as a tree-sitter comment, so the SDK's own name never
#: matches the shape; :func:`_for_accessor` uncomments it in each clone. A
#: language reaches for it when a call shape is a flag read for a wrapper the
#: customer names but somebody else's method for the SDK's own name: PHP's
#: static call, `Feature::active('k')`, is the case that needed it (the PHP SDK
#: has no static read, so `Other::boolVariation('k', …)` is not ours).
_ACCESSOR_ARM = re.compile(r"^([ \t]*); accessor-arm: ", re.MULTILINE)


def _for_accessor(block: str, accessor: str) -> str:
    """``block`` with its callee predicate naming ``accessor`` and every
    accessor-only arm switched on. The ONE place a callee is swapped, so a
    seed clone and a cross-file reader clone cannot disagree about the shapes
    an accessor reaches -- and so the one place a NEGATED accessor's clone is
    complemented (:func:`negating`)."""
    swapped = _SDK_FN_PREDICATE.sub(f'(#eq? @sdk_fn "{accessor}")', block, count=1)
    swapped = _ACCESSOR_ARM.sub(r"\1", swapped)
    if plain_name(accessor) in _NEGATED.get():
        return _complemented(swapped, accessor)
    return swapped


_NEGATED: ContextVar[frozenset[str]] = ContextVar("negated_accessors", default=frozenset())


def is_negated(accessor: str) -> bool:
    """Whether ``accessor`` is being read as the flag's opposite (:func:`negating`)."""
    return plain_name(accessor) in _NEGATED.get()


@contextlib.contextmanager
def negating(names) -> Iterator[None]:
    """Clone every rule generated for one of ``names`` as a read of the flag's
    OPPOSITE: ``isDisabled('k')`` written ``!isDisabled`` in the ``accessors``
    input.

    The complement is made where the treatment meets the read, in the clone's
    own holes, rather than downstream: a clone whose ``replace`` writes the
    UNTREATED literal hands the engine's cascade exactly the literal the
    customer's code would have computed, so every fold built on a read (``if``,
    ``!``, ``&&``/``||``, a ternary, a bound local, a dead loop) applies to it
    unchanged, in every language whose read is a cloned rule.
    """
    token = _NEGATED.set(frozenset(names))
    try:
        yield
    finally:
        _NEGATED.reset(token)


#: The holes whose value depends on the treatment, each paired with the one
#: that holds the opposite treatment's value. A complemented clone swaps every
#: pair, in its query and its ``replace`` alike.
_TREATMENT_HOLES = {
    "treated": "untreated",
    "untreated": "treated",
    "safe_nav_false_flag_name": "safe_nav_true_flag_name",
    "safe_nav_true_flag_name": "safe_nav_false_flag_name",
}
_TREATMENT_HOLE_RE = re.compile(
    r'(?P<lead>@|")(?P<hole>' + "|".join(sorted(_TREATMENT_HOLES, key=len, reverse=True)) + r')\b'
)
_REPLACE_LINE = re.compile(r'^replace = "(?P<value>.*)"$', re.MULTILINE)


def _complemented(block: str, accessor: str) -> str:
    """``block`` reading the opposite of the served value: every treatment hole
    swapped for its pair (see :data:`_TREATMENT_HOLES`).

    Refuses a block whose ``replace`` writes a value no treatment hole decides
    (anything but a deletion, a treatment hole, or a receiver chosen by a
    treatment-keyed query): swapping nothing there would fold the negated read
    to the served value, which is the defect this exists to prevent.
    """
    decided_by_query = re.search(r"@safe_nav_(?:true|false)_flag_name\b", block) is not None
    for match in _REPLACE_LINE.finditer(block):
        value = match["value"]
        if value and re.search(r"@(?:un)?treated\b", value) is None and not decided_by_query:
            raise SynthesisError(
                f"the rule cloned for the negated accessor {accessor!r} writes "
                f"{value!r}, which no treatment hole decides; it cannot be complemented"
            )
    return _TREATMENT_HOLE_RE.sub(lambda m: m["lead"] + _TREATMENT_HOLES[m["hole"]], block)


@dataclass(frozen=True)
class _Block:
    """One ``[[rules]]`` block, kept as text rather than parsed.

    Text, because the round trip matters: these files carry the reasoning for
    every predicate in them, `tomllib` is read-only, and hand-writing TOML with
    multi-line query strings is exactly where a silent corruption would come
    from. A clone therefore differs from its template in the two lines we
    rewrite and nowhere else, which `test_a_clone_differs_only_in_name_and_callee`
    pins.
    """

    text: str
    name: str
    callee: str

    @property
    def shape(self) -> str:
        """The block with its identity removed, for de-duplicating templates.

        TypeScript has two seed rules that are identical apart from the callee
        name, so one template covers both. Python has two that are genuinely
        different shapes and both need cloning. Comparing shape rather than
        counting blocks is what gets both right.

        Comments and the name line are stripped before comparing. A block runs
        from its own ``[[rules]]`` to the next one, so it carries the comment
        block written for the rule BELOW it -- text that says nothing about
        this rule's shape. Leaving it in made TypeScript's two identical seeds
        look like two shapes and generated a redundant duplicate rule per
        accessor.
        """
        without_name = re.sub(
            r'^name = ".*"$', "", _strip_comments(self.text), flags=re.MULTILINE
        )
        return _SDK_FN_PREDICATE.sub("", without_name)


def _strip_comments(text: str) -> str:
    """Drop whole-line comments and blank lines.

    Only ever used for comparing and trimming, never for what is handed to the
    engine: the rules keep every word of their reasoning.
    """
    return "\n".join(
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def _strip_comments_keep_markers(text: str) -> str:
    """Drop comment lines except the `# xconst:` markers the cloner selects on."""
    return "\n".join(
        line
        for line in text.splitlines()
        if not line.lstrip().startswith("#") or line.lstrip().startswith("# xconst:")
    )


def _split_blocks(text: str) -> list[str]:
    """Split a rules file on ``[[rules]]``, keeping the preamble at index 0."""
    parts = text.split(f"\n{_RULE_HEADER}\n")
    return [parts[0]] + [f"{_RULE_HEADER}\n{part}" for part in parts[1:]]


def without_rules(rules_text: str, prefix: str) -> str:
    """``rules_text`` without every rule whose name starts with ``prefix``, and
    their filters. At least one must go: a prefix matching nothing means a
    rule was renamed and the caller would keep what it meant to drop."""
    blocks = _split_blocks(rules_text)
    kept = [block for block in blocks if f'\nname = "{prefix}' not in block]
    assert len(kept) < len(blocks), prefix
    return "\n".join(kept) + "\n"


#: A ``[[rules]]`` block carrying this is a seed rule that must NOT become an
#: accessor template. Explicit, for the same reason ``accessor-guard: none`` is:
#: a rule that should not be cloned looks, structurally, exactly like one nobody
#: has thought about yet, and inferring the difference would silently drop a
#: template the day a seed grew a filter.
#:
#: ``ts.toml``'s sync-OpenFeature seed carries it. That rule only fires in a file
#: importing ``@openfeature/web-sdk``, which says nothing about a customer's own
#: wrapper — and the ordinary call-shaped seed beside it already clones into a
#: rule matching that wrapper's bare call with no import condition at all. So the
#: clone would be a strictly narrower duplicate of one already generated, plus a
#: gate that reads as meaningful and is not.
#:
#: IT MUST BE WRITTEN INSIDE THE BLOCK, below the ``name`` line. Blocks are split
#: on ``[[rules]]``, so a marker placed in the comment header ABOVE that line
#: lands in the PREVIOUS rule's block and opts out the wrong seed — silently,
#: because the template COUNT is unchanged when the two rules have different
#: shapes. `test_an_opted_out_seed_is_not_cloned_for_an_accessor` asserts on the
#: clones themselves rather than on that count for exactly this reason; it is
#: how the misplacement was found.
_NO_ACCESSOR_TEMPLATE_MARKER = re.compile(
    r"^#\s*accessor-template:\s*none\b", re.MULTILINE
)


#: A ``[[rules]]`` block carrying this is the template for an accessor named
#: with the index of its key (``flag_is_active[1]``), and only for one: its
#: ``__KEY_POSITION__`` becomes an anchored wildcard per argument before the
#: key. Written inside the block, for the reason the marker above is.
_KEY_POSITION_TEMPLATE_MARKER = re.compile(
    r"^#\s*accessor-template:\s*key-(?P<kind>position|property)\b", re.MULTILINE
)
_KEY_POSITION = "__KEY_POSITION__"
#: A ``[[rules]]`` block carrying this is the template for redux-saga's
#: ``yield call(ACCESSOR, KEY)``, cloned for every accessor read with the key
#: first (see :mod:`flag_cleanup.ts_saga_calls`). Written inside the block.
_SAGA_CALL_TEMPLATE_MARKER = re.compile(r"^#\s*accessor-template:\s*saga-call\b", re.MULTILINE)
#: ``key-property`` is the same for an accessor named with the property of its
#: object-literal argument that holds the key (``getFlag{key}``): its
#: ``__KEY_PROPERTY__`` becomes that property's name.
_KEY_PROPERTY = "__KEY_PROPERTY__"
#: The same name as regex source (no backslash: ``$`` becomes ``[$]``).
_KEY_PROPERTY_RE = "__KEY_PROPERTY_RE__"


def _as_regex(name: str) -> str:
    # The one escape the Python predicate uses, so the two sides cannot drift.
    from flag_cleanup.ts_syntax import regex_safe

    return regex_safe(name)


#: A seed whose query matches the ``await`` expression rather than the call.
_AWAITED_QUERY = re.compile(r"^\s*\(await_expression\b", re.MULTILINE)

def _seed_blocks(blocks: list[str], *, kind: str | None = None) -> list[_Block]:
    seeds = []
    for block in blocks[1:]:
        match = _SDK_FN_PREDICATE.search(block)
        if match is None or _HOLE.match(match.group(1)):
            continue
        if _NO_ACCESSOR_TEMPLATE_MARKER.search(block) is not None:
            continue
        marker = _KEY_POSITION_TEMPLATE_MARKER.search(block)
        found = marker["kind"] if marker is not None else None
        if found is None and _SAGA_CALL_TEMPLATE_MARKER.search(block) is not None:
            found = "saga-call"
        if found != kind:
            continue
        name = re.search(r'^name = "(.*)"$', block, flags=re.MULTILINE)
        if name is None:
            raise SynthesisError(f"a [[rules]] block has no name:\n{block[:200]}")
        seeds.append(_Block(text=block, name=name.group(1), callee=match.group(1)))
    return seeds


def _trim_trailing_commentary(block: str) -> str:
    lines = block.splitlines()
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
        lines.pop()
    return "\n".join(lines) + "\n"


def generated_rule_names(accessor: str, count: int) -> list[str]:
    """The names a given accessor's clones will carry.

    Exposed so tests and error messages can talk about them without
    re-deriving the scheme. Two rules sharing a name is a hard engine error, so
    the scheme has to be collision-free against both the shipped names and the
    other accessors': shipped names never contain ``__accessor_``.
    """
    return [f"generated__accessor_{accessor}__{index}" for index in range(count)]


def with_accessors(
    rules_text: str,
    accessors: tuple[str, ...],
    *,
    templates_text: str | None = None,
    before_trailing_rules: bool = False,
    key_positions: Mapping[str, int | str] | None = None,
    positional_text: str | None = None,
    async_accessors: frozenset[str] = frozenset(),
) -> str:
    """Return ``rules_text`` plus one cloned rule per accessor per shape.

    ``positional_text`` names a different source for the ``key-position``
    blocks alone, for a language whose plain templates are its own seed rules
    (TypeScript: `rules/ts_key_positions.toml`).

    ``async_accessors`` (TypeScript family only) names accessors whose un-awaited
    reads are decided per site and marked (see :mod:`flag_cleanup.ts_async_reads`).
    They get only the AWAITED clone: the bare-call clone would fold every
    un-awaited read, including the ones that must be left or kept as a Promise.

    ``key_positions`` maps an accessor to the index of its key argument when
    that is not 0 (``flag_is_active[1]`` in the input). Such an accessor is
    cloned from the source's ``accessor-template: key-position`` block alone,
    with one anchored wildcard per argument before the key; a source with no
    such block (every language but Python, and Python's const file) clones
    nothing for it, so no rule anywhere matches it with the key first.

    ``accessors`` empty returns the input unchanged and byte-identical -- the
    historical path stays exactly the historical path.

    ``templates_text`` names a DIFFERENT source for the blocks to clone, for a
    language whose seed rules carry a constraint that must not ride along.
    Python is the only one: its SDK read is generic over the flag's type, so
    its seed anchors a boolean literal as the sole type evidence, and a
    wrapper exists precisely to hide that argument. The templates are cloned
    and then discarded -- only ``rules_text`` and the clones are returned, so a
    template can never itself become an active rule. See
    ``rules/python_accessors.toml``.

    ``before_trailing_rules`` puts the generated block immediately after the
    LAST seed rule instead of at the end of the file. Seed rules fire in
    DECLARATION ORDER, so where the clones land is behaviour, not layout, and
    the two rule-file shapes want different answers:

    * A language file (the default) ends in cleanup rules that are reached by
      an edge from a group, never by matching a callee, so appending is right
      and is what has always shipped.
    * A ``<base>_const.toml`` ends in a CALLEE-AGNOSTIC declaration delete,
      guarded by "no call still takes this constant as its first argument".
      Appended at the end, every clone fired after that guard had already
      looked -- the wrapper's read folded away and the declaration survived,
      leaving a key string that makes every future run report the flag as still
      referenced. Measured on all nine const files while closing #2730.
    """
    if not accessors:
        return rules_text

    source = rules_text if templates_text is None else templates_text
    blocks = _split_blocks(source)
    seeds = _seed_blocks(blocks)
    if not seeds:
        raise SynthesisError(
            "no seed rule with a literal (#eq? @sdk_fn \"...\") predicate; "
            "custom accessors cannot be expressed for this language"
        )

    # A seed fires before its clones, so a negated accessor sharing a seed's
    # callee would be folded by the seed, to the served value: refused loudly.
    shadowed = sorted({a for a in accessors if a in _NEGATED.get()} & {seed.callee for seed in seeds})
    if shadowed:
        raise SynthesisError(
            f"the negated accessor(s) {', '.join(repr(a) for a in shadowed)} share the SDK "
            "read's own name, which already folds to the served value"
        )

    templates: list[_Block] = []
    seen_shapes: set[str] = set()
    for seed in seeds:
        if seed.shape not in seen_shapes:
            seen_shapes.add(seed.shape)
            templates.append(seed)
    positions = dict(key_positions or {})
    positional_blocks = blocks if positional_text is None else _split_blocks(positional_text)
    positional = _seed_blocks(positional_blocks, kind="position") if positions else []
    # Only from a separate positional source: a language whose plain templates
    # are its own seed rules has no saga form.
    saga = _seed_blocks(positional_blocks, kind="saga-call") if positional_text is not None else []
    by_property = _seed_blocks(positional_blocks, kind="property") if positions else []
    awaited_templates = [t for t in templates if _AWAITED_QUERY.search(t.text)]
    if async_accessors and not awaited_templates:
        raise SynthesisError("an async accessor needs an awaited seed rule to clone")

    generated = []
    for accessor in accessors:
        if accessor in async_accessors:
            templates_for = awaited_templates
        else:
            templates_for = templates
        index = positions.get(accessor, 0)
        if isinstance(index, str):
            chosen = [
                _Block(
                    text=t.text.replace(_KEY_PROPERTY_RE, _as_regex(index)).replace(_KEY_PROPERTY, index),
                    name=t.name,
                    callee=t.callee,
                )
                for t in by_property
            ]
        elif index:
            chosen = [
                _Block(
                    text=template.text.replace(_KEY_POSITION, "(_) . " * index),
                    name=template.name,
                    callee=template.callee,
                )
                for template in positional
            ]
        else:
            # Not for an accessor whose reads are decided per site: its
            # key-constant accounting does not count the saga read either.
            chosen = [*templates_for, *(saga if accessor not in async_accessors else [])]
        names = generated_rule_names(accessor, len(chosen))
        for new_name, template in zip(names, chosen, strict=True):
            clone = re.sub(
                r'^name = ".*"$',
                f'name = "{new_name}"',
                template.text,
                count=1,
                flags=re.MULTILINE,
            )
            clone = _for_accessor(clone, accessor)
            # A block ends where the next `[[rules]]` begins, so its tail is the
            # comment block written for the rule BELOW it. Carried into a clone
            # appended at the end of the file, that commentary would describe a
            # rule that is not there.
            generated.append(_trim_trailing_commentary(clone))

    rule = "# " + "=" * 73 + "\n"
    banner = (
        "\n" + rule
        + "# GENERATED at run time from the seed rules above, one per name in the\n"
          "# `accessors` input. Not checked in, and not editable: change the input.\n"
        + rule
    )
    head, tail = _split_at_last_seed(rules_text) if before_trailing_rules else (rules_text, "")
    block = head.rstrip("\n") + "\n" + banner + "\n" + "\n".join(generated)
    if not tail:
        return block
    return block.rstrip("\n") + "\n" + rule + "# END GENERATED\n" + rule + "\n" + tail


#: A ``[[rules]]`` block carrying this is the template for a read of a flag MAP
#: (``flags[KEY]``), cloned once per name in the ``flag-maps`` input with
#: ``__FLAG_MAP__`` replaced by the name.
_FLAG_MAP_MARKER = re.compile(r"^#\s*accessor-template:\s*flag-map\b", re.MULTILINE)
_FLAG_MAP = "__FLAG_MAP__"


def with_flag_maps(
    rules_text: str,
    flag_maps: tuple[str, ...],
    templates_text: str | None,
    *,
    before_trailing_rules: bool = False,
) -> str:
    """``rules_text`` plus one clone of each ``flag-map`` template per name.

    Only a source with such blocks clones anything (the TypeScript family's
    ``*_key_positions.toml``); every other returns ``rules_text`` unchanged, as
    does an empty ``flag_maps``. ``before_trailing_rules`` lands the clones
    before a const file's callee-agnostic declaration delete, for the reason
    :func:`with_accessors` gives.
    """
    if not flag_maps or not templates_text:
        return rules_text
    templates = [b for b in _split_blocks(templates_text)[1:] if _FLAG_MAP_MARKER.search(b)]
    if not templates:
        return rules_text
    generated = []
    for index, name in enumerate(flag_maps):
        for template in templates:
            clone = template.replace(_FLAG_MAP, name)
            clone = re.sub(
                r'^name = "(.*)"$', rf'name = "generated__flag_map_{index}__\1"', clone, count=1, flags=re.MULTILINE
            )
            generated.append(_trim_trailing_commentary(clone))
    rule = "# " + "=" * 73 + "\n"
    banner = (
        "\n" + rule
        + "# GENERATED at run time from the flag-map templates, one per name in the\n"
          "# `flag-maps` input. Not checked in, and not editable: change the input.\n"
        + rule
    )
    head, tail = _split_at_last_seed(rules_text) if before_trailing_rules else (rules_text, "")
    block = head.rstrip("\n") + "\n" + banner + "\n" + "\n".join(generated)
    if not tail:
        return block
    return block.rstrip("\n") + "\n" + rule + "# END GENERATED\n" + rule + "\n" + tail


def _split_at_last_seed(rules_text: str) -> tuple[str, str]:
    """``rules_text`` cut just after its last callee-pinned rule.

    The anchor is the last ``[[rules]]`` block carrying a literal
    ``(#eq? @sdk_fn "...")`` -- not the last block that became a TEMPLATE. The
    two differ for a seed carrying ``accessor-template: none`` and for a
    language whose templates come from a separate file (Python), and in both
    cases what is wanted here is the positional question -- where do the
    callee-pinned rules stop -- rather than the cloning one.

    Falls back to ``(rules_text, "")`` when there is no such block, which puts
    the caller back on the append path. Only reachable for a file with no seed
    at all, and :func:`with_accessors` has already raised for that.
    """
    blocks = _split_blocks(rules_text)
    anchor = None
    for index, block in enumerate(blocks[1:], start=1):
        match = _SDK_FN_PREDICATE.search(block)
        if match is not None and not _HOLE.match(match.group(1)):
            anchor = index
    if anchor is None or anchor == len(blocks) - 1:
        return rules_text, ""
    return "\n".join(blocks[: anchor + 1]), "\n".join(blocks[anchor + 1 :])


#: A ``<base>_const.toml`` whose header carries this declares that it binds no
#: name to a flag READ, so there is no re-binding guard for an accessor to
#: extend. It is an explicit opt-out rather than an inference from the file's
#: shape: "no guard present" is exactly what a TS-shaped file that FORGOT one
#: looks like, and that file must still fail loudly. `csharp_const.toml` carries
#: it because it resolves a flag KEY — the const holds the key string, never the
#: read's result, so no call of any name can be re-bound to it.
#:
#: **IT IS NOT A STATEMENT THAT THE FILE NEEDS NOTHING FROM THIS MODULE**, and
#: reading it that way is exactly what #2730 was. A key-const file has no GUARD
#: to extend and still has SEED RULES TO CLONE: without the clones, a wrapper
#: named in ``accessors`` cannot reach a key hoisted to a constant, and the run
#: reports `no-changes` with nothing saying why. The two questions are separate
#: and are asked by separate markers -- see :data:`_NO_ACCESSOR_CLONE_MARKER`.
_NO_ACCESSOR_GUARD_MARKER = re.compile(r"^#\s*accessor-guard:\s*none\b", re.MULTILINE)


#: A ``<base>_const.toml`` whose header carries this declares that its rules
#: must NOT be cloned per accessor. The other half of the split above.
#:
#: `kt_const.toml` carries it, and is the only file that does. Kotlin resolves a
#: hoisted key in the SENTINEL PRE-PASS rather than in a rule --
#: `kotlin_sentinel._callee_spans` already marks every accessor's call -- so the
#: file ships no callee-keyed seed at all and there is nothing to clone. Written
#: down rather than inferred from "this file has no `@sdk_fn` predicate": that
#: is also what a file whose seed rule was renamed looks like, and
#: :func:`with_accessor_const_rules` must keep failing loudly for that one.
#:
#: FILE-scoped, unlike :data:`_NO_ACCESSOR_TEMPLATE_MARKER`, which opts a single
#: block out of the template set. Deliberately a different word from that
#: marker's: the same string carrying two scopes is how a marker written in the
#: wrong place would silently mean the wrong thing.
_NO_ACCESSOR_CLONE_MARKER = re.compile(r"^#\s*accessor-clones:\s*none\b", re.MULTILINE)


def with_accessor_const_rules(
    const_rules_text: str,
    accessors: tuple[str, ...],
    *,
    templates_text: str | None = None,
    key_positions: Mapping[str, int | str] | None = None,
    positional_text: str | None = None,
) -> str:
    """Return ``const_rules_text`` plus one cloned rule per accessor per shape.

    The KEY-const rules resolve a flag key hoisted to a constant, and every one
    of them is pinned to an SDK callee name by the same
    ``(#eq? @sdk_fn "...")`` predicate the language's own seed rules carry. So
    they clone exactly the same way, and until #2730 nothing cloned them: a
    project that both wrapped the SDK and hoisted its keys -- the two things
    this tool's README recommends -- got a green run, no pull request, and no
    explanation. That is the same silent no-op #2525 and #2671 closed for the
    SDK's own names, one composition step further out.

    **This is only half a fix, and shipping the other half is not optional.**
    `key_const.path_is_safe` withholds the whole const file from any source
    where a surviving reference to the constant is not a read these rules
    remove. Emit the clones without telling that gate about the accessors and
    every such file is withheld, so the clones never run and the feature looks
    exactly as broken as before; tell the gate without emitting the clones and
    the delete rule takes a declaration a live call still reads. The runner
    passes one ``accessors`` tuple to both.

    A file carrying ``accessor-clones: none`` is returned untouched --
    `kt_const.toml`, whose fold is the sentinel pre-pass rather than a rule.

    ``templates_text`` behaves as it does in :func:`with_accessors`, for the
    same language: `python_const_accessors.toml`.
    """
    if not accessors or not const_rules_text:
        return const_rules_text
    if _NO_ACCESSOR_CLONE_MARKER.search(const_rules_text) is not None:
        return const_rules_text
    return with_accessors(
        const_rules_text,
        accessors,
        templates_text=templates_text,
        before_trailing_rules=True,
        key_positions=key_positions,
        positional_text=positional_text,
    )


def with_accessor_guards(const_rules_text: str, accessors: tuple[str, ...]) -> str:
    """Add each accessor to the const rules' re-binding guard.

    That guard is an AND of ``(#not-eq? @callee "...")`` predicates meaning
    "this name is bound to a call whose callee is not a flag read". An accessor
    missing from it is not cosmetic: the const-propagation rules will inline a
    binding they were supposed to leave alone.

    A const-rules file that propagates a flag KEY rather than a flag READ has no
    such guard and needs none; it says so with an ``accessor-guard: none`` line
    and is returned untouched. That line says nothing about whether the file's
    own rules get cloned -- :func:`with_accessor_const_rules` answers that, and
    conflating the two is #2730.

    A NEGATED accessor (:func:`negating`) is never added. The guard is what
    keeps the const rules from inlining a name bound to the read, and those
    rules write the TREATED literal for each use of it: lifting the guard for
    a read of the opposite value inverts every use. Left out, such a binding
    keeps the guard, and the read itself is folded, complemented, by its clone.
    """
    accessors = tuple(name for name in accessors if plain_name(name) not in _NEGATED.get())
    if not accessors or not const_rules_text:
        return const_rules_text

    if _NO_ACCESSOR_GUARD_MARKER.search(const_rules_text) is not None:
        return const_rules_text

    pattern = re.compile(r'(?P<block>(?:^[ \t]*\(#not-eq\? @callee "[^"]*"\)\n)+)', re.MULTILINE)
    if pattern.search(const_rules_text) is None:
        raise SynthesisError(
            "the const rules carry no (#not-eq? @callee ...) guard to extend; "
            "an accessor added without it would inline a binding it must not"
        )

    def extend(match: re.Match[str]) -> str:
        block = match.group("block")
        indent = re.match(r"[ \t]*", block).group(0)
        existing = set(re.findall(r'\(#not-eq\? @callee "([^"]*)"\)', block))
        additions = "".join(
            f'{indent}(#not-eq? @callee "{name}")\n'
            for name in accessors
            if name not in existing
        )
        return block + additions

    return pattern.sub(extend, const_rules_text)


#: A const-rules block carrying this is a READ-const rule a NEGATED accessor
#: gets its own copy of. Written inside the block, below its ``name`` line, for
#: the same reason :data:`_NO_ACCESSOR_TEMPLATE_MARKER` is.
_NEGATED_CONST_CLONE_MARKER = re.compile(r"^#\s*negated-const-clone:\s*yes\b", re.MULTILINE)
_GUARD_RUN = re.compile(r'(?:^[ \t]*\(#not-eq\? @callee "[^"]*"\)\n)+', re.MULTILINE)
_NOT_OPTIONAL_CALL = re.compile(r'^([ \t]*)\(#not-match\? @sdk_callee "\[\?\]\[\.\]"\)\n', re.MULTILINE)


def with_negated_const_rules(const_rules_text: str, negated: tuple[str, ...]) -> str:
    """``const_rules_text`` plus, per negated accessor, a copy of each READ-const
    rule that propagates the read's OPPOSITE.

    ``const DISABLED = isDisabled('k')`` is a binding of the flag's opposite.
    The const rules inline every use of such a name with the TREATED literal, so
    the ordinary ones are held back from it (:func:`with_accessor_guards` never
    lists a negated name) and the binding was left ``const DISABLED = false;``
    with its uses standing, where the positive form is inlined whole. Each copy
    is the template with three changes: it matches only a binding whose callee
    IS the negated accessor, its guard blocks every OTHER callee (so a name
    bound to anything else, the SDK's own read included, is left to its own
    rules), and it writes the UNTREATED literal.
    """
    names = tuple(dict.fromkeys(plain_name(name) for name in negated))
    if not names or not const_rules_text:
        return const_rules_text
    blocks = _split_blocks(const_rules_text)
    templates = [b for b in blocks[1:] if _NEGATED_CONST_CLONE_MARKER.search(b) is not None]
    if not templates:
        return const_rules_text
    out = [blocks[0]]
    for block in blocks[1:]:
        out.append(block)
        if block not in templates:
            continue
        for name in names:
            out.append(_negated_const_clone(block, name))
    return "\n".join(out)


def _negated_const_clone(block: str, name: str) -> str:
    clone = re.sub(r'^name = "([^"]*)"$', lambda m: f'name = "{m[1]}__accessor_{name}"', block, count=1, flags=re.MULTILINE)
    # The clone's own commentary is the template's: keep the rule, drop the prose.
    clone = _strip_comments(clone)
    if clone.count('replace = "@treated"') > 1 or "@sdk_callee" not in clone:
        raise SynthesisError(f"the const rule cannot be cloned for the negated accessor {name!r}")
    if 'replace = "@treated"' in clone:
        clone = clone.replace('replace = "@treated"', 'replace = "@untreated"')
        clone = re.sub(r'^holes = \[(.*)\]$', lambda m: "holes = [" + m[1].replace('"treated"', '"untreated"') + "]", clone, count=1, flags=re.MULTILINE)
    clone, narrowed = _NOT_OPTIONAL_CALL.subn(lambda m: f'{m[0]}{m[1]}(#eq? @sdk_fn "{name}")\n', clone, count=1)
    if not narrowed:
        raise SynthesisError(f"the const rule cannot be cloned for the negated accessor {name!r}")
    clone, guarded = _GUARD_RUN.subn(lambda m: f'{re.match(r"[ \t]*", m[0])[0]}(#not-eq? @callee "{name}")\n', clone)
    if not guarded:
        raise SynthesisError(f"the const rule cannot be cloned for the negated accessor {name!r}")
    return "\n" + clone + "\n"


_HOLES_LINE = re.compile(r"^holes = \[(.*)\]$", re.MULTILINE)
#: Holes whose value a keyless reader never holds. The engine skips a file
#: that holds none of its seeds' query-hole values, so one such hole left on
#: any base seed skips every reader: the key, which a reader names only
#: through the constant, and the bound-read marker, which is only ever written
#: into a file after a first pass (and a marker round re-runs the file under
#: the base rules, not these). `ts.toml`'s marker rule alone made the engine
#: skip every TypeScript reader.
_READER_ABSENT_HOLES = frozenset(
    {"stale_flag_name", "marker", "safe_nav_true_flag_name", "safe_nav_false_flag_name"}
)


def _without_comment_lines(text: str) -> str:
    """Drop whole-line comments, leaving every multi-line string untouched.

    The base file's commentary describes rules running on files that hold the
    key, which a reader does not; the generated file carries rules only.
    """
    kept: list[str] = []
    in_string = False
    for line in text.splitlines():
        if not in_string and line.lstrip().startswith("#"):
            continue
        kept.append(line)
        if line.count('"""') % 2 == 1:
            in_string = not in_string
    return "\n".join(kept) + "\n"


def _query_text(text: str) -> str:
    """``text`` as written inside a query's string literal inside a TOML basic
    string: each backslash escaped once for each. Only a PHP owner holds one
    (``\\App\\Flags\\Keys``); a raw ``\\A`` would fail TOML parsing, and one
    escape alone would leave the query matching ``AppFlagsKeys``."""
    return text.replace("\\", "\\\\\\\\")


#: The wrapper pass's mark. A reader carries it only when it also calls a
#: keyless wrapper this run inlines, so it is stripped like the key for every
#: other reader -- see ``rules/java.toml``'s sentinel rules.
_SENTINEL_HOLE = "sentinel"


def _without_holes(absent: frozenset[str]):
    def strip(match: re.Match[str]) -> str:
        holes = [h.strip() for h in match.group(1).split(",") if h.strip()]
        kept = [h for h in holes if h.strip("\"'") not in absent]
        return f"holes = [{', '.join(kept)}]"

    return strip


_without_key_hole = _without_holes(_READER_ABSENT_HOLES)


def cross_file_key_rules(
    base_rules_text: str,
    template_text: str,
    references,
    *,
    accessors: tuple[str, ...] = (),
    strip_key_hole: bool = True,
    marked: bool = False,
    positional_text: str | None = None,
    flag_maps: tuple[str, ...] = (),
) -> str:
    """Rules for the reader invocation: one clone per proven reference.

    A reader names a key constant declared in another file and never the key
    itself, so no shipped seed can reach it. Each template block is cloned for
    every distinct ``(owner, member)`` the resolution proved, and again for
    every configured accessor: an accessor read is proven like an SDK read, and
    a proven read with no rule to remove it would be left pointing at a
    declaration the same run deletes. An enum entry's read is cloned from the
    `# xconst: enum-*` block of its shape, once per `(owner, member, accessor)`;
    a TypeScript entry read as ``ns.Flags.X`` (an owner spelled ``ns.Flags``)
    from the `# xconst: enum-nested` blocks, where the template has them.

    The clones go FIRST (seeds fire in declaration order). The base rules
    follow so their cleanup cascade and edges resolve, with ``stale_flag_name``
    and ``marker`` removed from every ``holes`` line: the engine skips a file
    that holds none of its seeds' hole values, which would skip every reader.
    A base seed left holding the literal text ``@stale_flag_name`` or
    ``@marker`` can never match, which is the intent -- in a reader only the
    clones may fire.

    ``strip_key_hole=False`` keeps the base rules as shipped, for a reader whose
    text holds the key too: there the engine does not skip the file, and the
    stripped seeds would leave that reader's direct reads standing.

    ``marked`` says the reader also holds the wrapper pass's sentinel. When it
    does not, the ``sentinel`` hole is stripped too, for the same reason as the
    key: a seed whose query names a value the file lacks makes the engine skip
    the file. Measured: Java's sentinel rules alone made every reader skip.

    ``flag_maps`` (the ``flag-maps`` input) clones the ``# xconst: flag-map-*``
    blocks of ``positional_text`` once per plain reference and per name: the
    ``flags[KEY]`` read with KEY the reference.
    """
    blocks = [
        b for b in _split_blocks(_strip_comments_keep_markers(template_text))[1:]
    ]
    qualified = [b for b in blocks if "# xconst: qualified" in b]
    bare = [b for b in blocks if "# xconst: bare" in b]
    if not qualified or not bare:
        raise SynthesisError(
            "a cross-file reader template needs a `# xconst: qualified` and a "
            "`# xconst: bare` block"
        )

    distinct: list[tuple[str | None, str, str, str]] = []
    for ref in references:
        key = (ref.owner, ref.member, getattr(ref, "accessor", ""), getattr(ref, "provider", ""))
        if key not in distinct:
            distinct.append(key)
    # A provider read (`ref.watch(provider(Owner.X))`) is the outer call: a
    # first-argument clone for the provider's name would fold the inner call,
    # a provider object, into `ref.watch(true)`.
    providers = {key[3] for key in distinct if key[3]}
    riverpod = [b for b in blocks if "# xconst: riverpod" in b]
    if providers and not riverpod:
        raise SynthesisError("a riverpod provider read needs a `# xconst: riverpod` block")

    enum_blocks: dict[str, list[str]] = {}
    for block in blocks:
        marker = re.search(r"# xconst: (enum-[a-z-]+)", block)
        if marker is not None:
            enum_blocks.setdefault(marker.group(1), []).append(block)

    positioned = positions_of(accessors)
    positional = {
        kind: [b for b in _split_blocks(_strip_comments_keep_markers(positional_text))[1:] if f"# xconst: {kind}" in b]
        for kind in ("qualified", "bare", "property-qualified", "property-bare")
    } if positional_text is not None and positioned else {}
    saga_blocks = {
        kind: [b for b in _split_blocks(_strip_comments_keep_markers(positional_text))[1:] if f"# xconst: saga-{kind}\n" in b]
        for kind in ("qualified", "bare")
    } if positional_text is not None else {}
    map_blocks = {
        kind: [b for b in _split_blocks(_strip_comments_keep_markers(positional_text))[1:] if f"# xconst: flag-map-{kind}\n" in b]
        for kind in ("qualified", "bare")
    } if positional_text is not None and flag_maps else {}
    if flag_maps and positional_text is not None and not all(map_blocks.values()):
        raise SynthesisError("a flag-map reader template needs `# xconst: flag-map-qualified` and `-bare` blocks")
    # A positioned accessor is not a first-argument one: the loops below see plain names only.
    accessors = tuple(a for a in accessors if a not in {_spelled(n, i) for n, i in positioned.items()})

    accessors = tuple(a for a in accessors if plain_name(a) not in providers)

    clones: list[str] = []
    for index, (owner, member, accessor, provider) in enumerate(distinct):
        if provider:
            for block in riverpod:
                block = block.replace("__XCONST_PROVIDER__", _query_text(provider))
                block = block.replace("__XCONST_OWNER__", _query_text(owner or ""))
                block = block.replace("__XCONST_MEMBER__", _query_text(member))
                clone = re.sub(
                    r'^name = "(.*)"$',
                    lambda m: f'name = "{m.group(1)}__{index}"',
                    block,
                    count=1,
                    flags=re.MULTILINE,
                )
                clones.append(_RULE_HEADER + "\n" + clone.removeprefix(_RULE_HEADER).strip() + "\n")
            continue
        # `ns.Flags.X`: an entry read through a namespace of its file.
        nested = (
            enum_blocks.get("enum-nested")
            if owner is not None and "." in owner and not accessor
            else None
        )
        namespace, owner_text = owner.rsplit(".", 1) if nested else ("", owner or "")
        if accessor:
            shape = (
                f"enum-{'qualified' if owner is not None else 'bare'}"
                f"-{'call' if accessor.endswith('()') else 'field'}"
            )
            # A template's blocks for this one accessor come first: C#'s generic
            # call blocks are `nameof(Owner.Member)`, its `ToString()` is a
            # method on the member (`# xconst: enum-qualified-call-tostring`).
            chosen = enum_blocks.get(f"{shape}-{accessor.removesuffix('()').lower()}") or enum_blocks.get(shape)
            if not chosen:
                raise SynthesisError(
                    f"a read through an enum accessor needs a `# xconst: {shape}` block"
                )
        elif nested:
            chosen = nested
        else:
            chosen = qualified if owner is not None else bare
        if not accessor and not nested:
            for name, at in positioned.items():
                shape = ("property-" if isinstance(at, str) else "") + ("qualified" if owner is not None else "bare")
                for template in positional.get(shape, []):
                    block = template.replace("__XCONST_OWNER__", _query_text(owner_text))
                    block = block.replace("__XCONST_MEMBER__", _query_text(member))
                    block = block.replace(_KEY_POSITION, "(_) . " * at if isinstance(at, int) else "")
                    block = block.replace(_KEY_PROPERTY_RE, _as_regex(str(at))).replace(_KEY_PROPERTY, str(at))
                    block = block.replace("__XCONST_OWNER_RE__", _as_regex(owner_text))
                    block = block.replace("__XCONST_MEMBER_RE__", _as_regex(member))
                    clone = re.sub(
                        r'^name = "(.*)"$',
                        lambda m: f'name = "{m.group(1)}__{index}__accessor_{name}"',
                        _for_accessor(block, name),
                        count=1,
                        flags=re.MULTILINE,
                    )
                    clones.append(_RULE_HEADER + "\n" + clone.removeprefix(_RULE_HEADER).strip() + "\n")
            for accessor_name in accessors:
                for template in saga_blocks.get("qualified" if owner is not None else "bare", []):
                    block = template.replace("__XCONST_OWNER__", _query_text(owner_text))
                    block = block.replace("__XCONST_MEMBER__", _query_text(member))
                    clone = re.sub(
                        r'^name = "(.*)"$',
                        lambda m: f'name = "{m.group(1)}__{index}__accessor_{accessor_name}"',
                        _for_accessor(block, accessor_name),
                        count=1,
                        flags=re.MULTILINE,
                    )
                    clones.append(_RULE_HEADER + "\n" + clone.removeprefix(_RULE_HEADER).strip() + "\n")
            for map_index, map_name in enumerate(flag_maps):
                for template in map_blocks.get("qualified" if owner is not None else "bare", []):
                    block = template.replace("__XCONST_OWNER__", _query_text(owner_text))
                    block = block.replace("__XCONST_MEMBER__", _query_text(member)).replace(_FLAG_MAP, map_name)
                    clone = re.sub(
                        r'^name = "(.*)"$',
                        lambda m: f'name = "{m.group(1)}__{index}__flag_map_{map_index}"',
                        block,
                        count=1,
                        flags=re.MULTILINE,
                    )
                    clones.append(_RULE_HEADER + "\n" + clone.removeprefix(_RULE_HEADER).strip() + "\n")
        for block in chosen:
            block = block.replace("__XCONST_NAMESPACE__", _query_text(namespace))
            block = block.replace("__XCONST_OWNER__", _query_text(owner_text))
            block = block.replace("__XCONST_MEMBER__", _query_text(member))
            block = block.replace("__XCONST_ACCESSOR__", _query_text(accessor.removesuffix("()")))
            variants = [("", block)]
            if _SDK_FN_PREDICATE.search(block) is not None:
                variants += [
                    (
                        f"__accessor_{accessor}",
                        _for_accessor(block, accessor),
                    )
                    for accessor in accessors
                ]
            for suffix, variant in variants:
                clone = re.sub(
                    r'^name = "(.*)"$',
                    lambda m: f'name = "{m.group(1)}__{index}{suffix}"',
                    variant,
                    count=1,
                    flags=re.MULTILINE,
                )
                clones.append(
                    _RULE_HEADER + "\n" + clone.removeprefix(_RULE_HEADER).strip() + "\n"
                )
    stripped_base = _without_comment_lines(base_rules_text)
    absent = (_READER_ABSENT_HOLES if strip_key_hole else frozenset()) | (
        frozenset() if marked else frozenset({_SENTINEL_HOLE})
    )
    if absent:
        stripped_base = _HOLES_LINE.sub(_without_holes(absent), stripped_base)
    return "\n".join(clones) + "\n" + stripped_base
