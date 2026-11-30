"""Delete the comments a removal leaves describing nothing but what it removed.

Once a flag is gone its key can survive in prose: ``// Gated by the
new-checkout flag.`` above code that no longer branches, or a trailing
``// new-checkout`` on a line the fold kept. Nothing reads a comment, so no
rule matches one, and every such line used to be a hand edit in the pull
request. For a C# gate family the same is true of a comment naming a type the
run deleted.

A comment goes only when it says nothing else. That is decided by WORDS, not
by guessing at meaning: take the comment's text, drop every spelling of a
removed name (the key, a deleted type, ``Type.Member`` on one), drop markup
and punctuation, and what is left must be words from :data:`VOCABULARY` —
articles, prepositions and the handful of words people use to describe a flag
(``gated``, ``behind``, ``enabled``, ``remove once rolled out``). One word
from outside it — a ticket number, a person, another type, ``copyright`` —
keeps the comment, and the pull request reports it instead. That is the
whole safety argument, and it is why a licence header, a ``TODO`` naming
other work or a sentence that also explains something else are never
touched: each of them carries such a word.

The unit is a comment, or one line of one:

* a run of single-line comments on consecutive lines, whatever their markers
  (or one block comment), goes whole when one line names a removed name and
  every line is the vocabulary and the names;
* otherwise a line goes alone when it is about them only AND is a sentence of
  its own: it starts one (the line before it in the comment ends one, there
  is none, or it opens with a capitalised word of the vocabulary) and it ends
  one (or nothing follows it). A line in the middle of a sentence stays, with
  the sentence;
* a doc comment (``///``, ``/**``) is never removed whole, because it documents
  a symbol that survives and some builds require one; only its lines go, and
  only while another line with words remains;
* a comment after code on the same line goes with the spaces before it. One
  with code after it on its line is never touched.

Comments inside strings are not comments to the parser, so they are never
seen. A docstring is a string.

Every rewrite is checked before it is kept: the file is parsed again and its
code tokens (every leaf outside a comment) must be exactly what they were. A
file that fails that is left as it was.

Separately, and only to REPORT: :func:`flag_state_comments` finds comments on
or directly above a changed line that describe a flag's state without naming
the key ("while the flag is off"), and :func:`describes_removed` and
:func:`describes_kept` say whether a comment describes the branch the run
deleted or the one it kept. None of them edits anything.

One kind of such comment IS deleted, whole and never rewritten:
:func:`removed_branch_comments` finds a comment on code the run changed
whose every sentence describes the removed branch and nothing else
(:func:`wholly_removed`), "Hidden while the flag is off." above a line the
fold rewrote. It described code that is gone.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import syntax, unused
from flag_cleanup.ts_tests import _HEDGES, _STATES, _removed_state_pattern

#: Words a comment may hold beside the removed names and still be ABOUT them
#: only. Function words, the vocabulary of flags, and the words of a removal
#: note. Deliberately small: a word missing here keeps a comment that could
#: have gone, which costs one reported line; a word wrongly here deletes
#: prose a reader needed.
VOCABULARY = frozenset(
    """
    a an the this that these those it its is are was were be been being
    by on off of for to in at with behind under via from and or but not no
    when while if unless until once whether only now still
    flag flags flagged feature features gate gates gated gating toggle toggles
    toggled switch kill rollout rolled roll out experiment experimental
    enabled enable enables disabled disable disables true false
    check checks checked guard guards guarded control controls controlled
    todo fixme remove removed delete deleted cleanup clean up after fully
    released see
    """.split()
)

#: Comment markers to strip from the front of a line, and the end of a block
#: comment from its back.
_LEADING_MARKER = re.compile(rb"^\s*(?:/{2,}!?|#+!?|/\*+!?|\*+(?!/))")
_TRAILING_MARKER = re.compile(rb"\*+/\s*$")
#: Doc-comment openers: such a comment documents a declaration that survives.
_DOC_MARKERS = (b"///", b"/**", b"//!")
#: An XML or HTML tag: its attribute values are kept as text (a ``cref`` names
#: a symbol), the rest of the tag is markup.
_TAG = re.compile(rb"</?[A-Za-z][^<>]*?/?>")
_ATTRIBUTE_VALUE = re.compile(rb"""=\s*(?:"([^"]*)"|'([^']*)')""")
#: A word in any script: a comment written in Russian or Japanese has words
#: outside the vocabulary too, and must not read as empty.
_WORD = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)?")
#: What may close a sentence after its last word: closing brackets, quotes,
#: emphasis and a closing tag.
_CLOSERS = re.compile(rb"(?:</[A-Za-z][^<>]*>|[\s)\]\"'`*_])+$")


@dataclass(frozen=True)
class Removal:
    """One comment, or one line of one, to delete: a byte span of the source."""

    start: int
    end: int
    #: 1-based line of the comment's first removed line.
    line: int
    #: The 0-based lines the span removes whole (none for a comment after
    #: code, which leaves its line).
    lines: tuple[int, ...]
    #: The removed comment on one line, for the pull request.
    text: str


def names_pattern(
    flag_key: str, type_names: Iterable[str] = (), constant_names: Iterable[str] = ()
) -> re.Pattern[bytes]:
    """Every spelling of a removed name: the key as a whole token, each
    deleted type, qualified or not, with any member read off it, and each
    deleted constant as a bare word only. A constant's name is not unique
    (``FLAG_KEY`` in every module), so ``other.FLAG_KEY`` is someone else's."""
    key = re.escape(flag_key.encode())
    alternatives = [rb"(?<![\w.-])" + key + rb"(?![\w-])(?!\.\w)"]
    for name in sorted(type_names):
        alternatives.append(
            rb"(?<![\w.])(?:[A-Za-z_]\w*\.)*" + re.escape(name.encode()) + rb"(?!\w)(?:\.\w+)*"
        )
    for name in sorted(set(constant_names) - set(type_names)):
        alternatives.append(rb"(?<![\w.$])" + re.escape(name.encode()) + rb"(?![\w$])(?!\.\w)")
    return re.compile(b"|".join(alternatives))


def _content(line: bytes) -> bytes:
    """A comment line without its markers."""
    return _TRAILING_MARKER.sub(b"", _LEADING_MARKER.sub(b"", line.rstrip(b"\r\n"))).strip()


def _plain(content: bytes) -> bytes:
    """``content`` with each tag replaced by its attribute values."""

    def values(match: re.Match[bytes]) -> bytes:
        found = [a or b for a, b in _ATTRIBUTE_VALUE.findall(match.group(0))]
        return b" " + b" ".join(found) + b" "

    return _TAG.sub(values, content)


def _words(content: bytes, names: re.Pattern[bytes]) -> list[str]:
    """The words of ``content`` that are not a removed name."""
    rest = names.sub(b" ", _plain(content))
    return _WORD.findall(rest.decode("utf-8", "replace"))


def _vocabulary_only(content: bytes, names: re.Pattern[bytes]) -> bool:
    return all(word.lower() in VOCABULARY for word in _words(content, names))


def about_only(content: bytes, names: re.Pattern[bytes]) -> bool:
    """Whether ``content`` names a removed name and says nothing else."""
    return bool(names.search(_plain(content))) and _vocabulary_only(content, names)


def _neutral(content: bytes, names: re.Pattern[bytes]) -> bool:
    """Whether ``content`` holds no word and no name: a blank comment line,
    a lone ``*``, a ``<summary>`` tag."""
    return not _words(content, names) and not names.search(_plain(content))


#: Capitalised, these open a sentence about a flag. Function words (``The``,
#: ``It``, ``Only``) are left out: one can be capitalised in the middle of a
#: wrapped sentence too.
_OPENERS = frozenset(
    "flag feature gate gated toggle toggled behind enabled disabled controlled "
    "guarded checked todo fixme remove see".split()
)


def _opens_sentence(content: bytes, names: re.Pattern[bytes]) -> bool:
    """Whether ``content`` starts with a capitalised flag word (``Gated``,
    ``Behind``, ``TODO``): a sentence opening, which a line in the middle of
    one does not have. A removed type name is capitalised too, and proves
    nothing."""
    words = _WORD.findall(_plain(content).decode("utf-8", "replace"))
    if not words or names.match(_plain(content).lstrip(b" `*_\"'(")):
        return False
    return words[0][0].isupper() and words[0].lower() in _OPENERS


def _balanced_tags(content: bytes) -> bool:
    """Whether every tag ``content`` opens it also closes: a doc-comment line
    holding half of ``<summary>…</summary>`` cannot go alone."""
    opened = len(re.findall(rb"<[A-Za-z][^<>]*?(?<!/)>", content))
    closed = len(re.findall(rb"</[A-Za-z][^<>]*>", content))
    return opened == closed


def _ends_sentence(content: bytes, colon: bool = False) -> bool:
    body = _CLOSERS.sub(b"", content)
    return body.endswith((b".", b"!", b"?") + ((b":",) if colon else ()))


def _comments(root: Node) -> list[Node]:
    found: list[Node] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if "comment" in node.type:
            found.append(node)
            continue
        stack.extend(reversed(node.children))
    return sorted(found, key=lambda n: n.start_byte)


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    at = data.find(b"\n")
    while at != -1:
        starts.append(at + 1)
        at = data.find(b"\n", at + 1)
    return starts


def plan(data: bytes, root: Node, names: re.Pattern[bytes]) -> list[Removal]:
    """The removals for ``data`` (parsed as ``root``), in source order."""
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]

    def line_of(offset: int) -> int:
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    removals: list[Removal] = []
    groups: list[list[Node]] = []
    for node in _comments(root):
        first, last = line_of(node.start_byte), line_of(node.end_byte)
        before = data[starts[first] : node.start_byte]
        after = data[node.end_byte : ends[last]]
        if after.strip():
            continue
        if before.strip():
            # After code on its line: a single-line comment about the names
            # only goes, with the spaces in front of it.
            if first != last or node.text.startswith(_DOC_MARKERS):
                continue
            if about_only(_content(node.text), names):
                # A line comment's node can hold the `\r` of a CRLF line.
                end = node.end_byte - (1 if data[node.end_byte - 1 : node.end_byte] == b"\r" else 0)
                start = node.start_byte
                while start > starts[first] and data[start - 1 : start] in (b" ", b"\t"):
                    start -= 1
                removals.append(
                    Removal(start, end, first + 1, (), node.text.decode("utf-8", "replace").strip())
                )
            continue
        # A run of single-line comments on consecutive lines is one comment,
        # whatever their markers: a `//` line between two `///` lines does not
        # end the doc comment for this purpose, and treating the run as one
        # only ever makes a removal harder.
        previous = groups[-1][-1] if groups else None
        if (
            previous is not None
            and first == last
            and line_of(previous.start_byte) == line_of(previous.end_byte)
            and line_of(previous.end_byte) + 1 == first
            and not data[previous.end_byte : node.start_byte].strip()
        ):
            groups[-1].append(node)
        else:
            groups.append([node])

    for group in groups:
        removals += _plan_group(group, data, starts, ends, line_of, names)
    return sorted(removals, key=lambda r: r.start)


def _plan_group(group, data, starts, ends, line_of, names) -> list[Removal]:
    first = line_of(group[0].start_byte)
    last = line_of(group[-1].end_byte)
    rows = list(range(first, last + 1))
    contents = [_content(data[starts[row] : ends[row]]) for row in rows]
    mentions = [i for i, c in enumerate(contents) if names.search(_plain(c))]
    if not mentions:
        return []
    doc = any(node.text.lstrip().startswith(_DOC_MARKERS) for node in group)
    worded = [i for i, c in enumerate(contents) if not _neutral(c, names)]
    # Whole: every line is the vocabulary and the names, and one names them
    # (`// Gated by the X flag.` above `// Remove once rolled out.`).
    if all(_vocabulary_only(contents[i], names) for i in worded):
        if doc:
            return []
        return [_whole_lines(rows, data, starts, ends)]
    # Line by line. A block comment's first and last lines carry its
    # delimiters, so only its inner lines can go.
    block = len(group) == 1 and first != last
    removals: list[Removal] = []
    for i in mentions:
        if block and i in (0, len(rows) - 1):
            continue
        if not about_only(contents[i], names) or not _balanced_tags(contents[i]):
            continue
        before = next((contents[j] for j in range(i - 1, -1, -1) if not _neutral(contents[j], names)), None)
        after = next((contents[j] for j in range(i + 1, len(rows)) if not _neutral(contents[j], names)), None)
        neighbour_above = contents[i - 1] if i > 0 else None
        starts_sentence = (
            before is None
            or _ends_sentence(before)
            # A header (`Rollout plan:`) keeps a line under it while it has
            # another: removing its only one would leave it heading nothing.
            or (_ends_sentence(before, colon=True) and after is not None)
            or (neighbour_above is not None and _neutral(neighbour_above, names))
            or _opens_sentence(contents[i], names)
        )
        ends_sentence = _ends_sentence(contents[i]) or after is None
        if starts_sentence and ends_sentence:
            removals.append(_whole_lines([rows[i]], data, starts, ends))
    return removals


def _whole_lines(rows: list[int], data: bytes, starts: list[int], ends: list[int]) -> Removal:
    text = " ".join(data[starts[r] : ends[r]].decode("utf-8", "replace").strip() for r in rows)
    return Removal(starts[rows[0]], ends[rows[-1]], rows[0] + 1, tuple(rows), text)


def _blank(line: bytes) -> bool:
    return not line.strip()


def _tidy(data: bytes, removals: list[Removal], grammar: str = "") -> list[tuple[int, int]]:
    """The byte spans to cut: each removal, with the blank line it would
    leave doubled (or stranded under an opening brace or above a closing one)."""
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]
    lines = [data[s:e] for s, e in zip(starts, ends)]
    gone = {row for r in removals for row in r.lines}
    spans = [(r.start, r.end) for r in removals if not r.lines]
    row = 0
    while row < len(lines):
        if row not in gone:
            row += 1
            continue
        top = row
        while row in gone:
            row += 1
        above = top - 1
        below = row
        has_above = above >= 0
        has_below = below < len(lines) and lines[below] != b""
        cut_start, cut_end = starts[top], ends[row - 1]
        if has_below and _blank(lines[below]):
            opens = (
                not has_above
                or _blank(lines[above])
                or lines[above].rstrip().endswith((b"{", b"(", b"["))
                or _opens_block(lines[above], grammar)
            )
            if opens:
                cut_end = ends[below]
                row += 1
        elif has_above and _blank(lines[above]) and (
            not has_below or lines[below].lstrip().startswith((b"}", b")", b"]"))
        ):
            cut_start = starts[above]
        spans.append((cut_start, cut_end))
    return sorted(spans)


#: A line that opens an indentation or keyword block, where a blank first
#: line would be stranded once the statements under it go.
_BLOCK_OPENERS = {
    "python": re.compile(rb":\s*(?:#.*)?$"),
    "ruby": re.compile(
        rb"^\s*(?:def|class|module|begin|if|unless|while|until|case|else|elsif|ensure|rescue|when)\b[^\n]*$"
        rb"|\bdo(?:\s*\|[^|\n]*\|)?\s*$"
    ),
}


def _opens_block(line: bytes, grammar: str) -> bool:
    pattern = _BLOCK_OPENERS.get(grammar)
    return pattern is not None and pattern.search(line.rstrip(b"\r\n")) is not None


def _code_tokens(root: Node) -> list[tuple[str, bytes]]:
    tokens: list[tuple[str, bytes]] = []
    # The root is never a token: a file that was only comments parses to a
    # root with no children once they go.
    stack = list(reversed(root.children))
    while stack:
        node = stack.pop()
        if "comment" in node.type:
            continue
        if node.child_count == 0:
            tokens.append((node.type, node.text))
            continue
        stack.extend(reversed(node.children))
    return tokens


def _parse(data: bytes, grammar: str) -> Node:
    text = data.decode("utf-8")
    if grammar in ("ts", "tsx", "js"):
        return unused._parse(text, grammar)
    return syntax._parse(text, grammar)


def rewrite(source: str, grammar: str, names: re.Pattern[bytes]) -> tuple[str, list[Removal]]:
    """``source`` without the comments about the removed names only, and what
    went. ``source`` itself, and nothing, when there is nothing to remove or
    the result would change a code token."""
    bom = source.startswith("\ufeff")
    data = source[1:].encode("utf-8") if bom else source.encode("utf-8")
    if not names.search(data):
        return source, []
    root = _parse(data, grammar)
    removals = plan(data, root, names)
    if not removals:
        return source, []
    after = _cut(data, root, removals, grammar)
    if after is None:
        return source, []
    text = after.decode("utf-8")
    return ("\ufeff" + text if bom else text), removals


def _cut(data: bytes, root: Node, removals: list[Removal], grammar: str) -> bytes | None:
    """``data`` without ``removals`` (and the blank lines they would double),
    or ``None`` when the result would change a code token."""
    spans = _tidy(data, removals, grammar)
    spans = sorted(spans + _emptied_literals(root, spans, grammar))
    out = bytearray()
    at = 0
    for start, end in spans:
        if start < at:
            start = at
        out += data[at:start]
        at = max(at, end)
    out += data[at:]
    after = bytes(out)
    if _code_tokens(_parse(after, grammar)) != _code_tokens(root):
        return None
    return after


def _emptied_literals(root: Node, spans: list[tuple[int, int]], grammar: str) -> list[tuple[int, int]]:
    """The insides of the TypeScript-family object and array literals whose
    every element is a comment ``spans`` remove: once they go, the literal is
    written ``{}`` / ``[]``, as Prettier writes an empty one."""
    if grammar not in ("ts", "tsx", "js"):
        return []
    found = []
    for node in _descendants(root):
        if node.type not in ("object", "array") or not node.named_children or node.child_count < 2:
            continue
        if all(
            child.type == "comment" and any(s <= child.start_byte and child.end_byte <= e for s, e in spans)
            for child in node.named_children
        ):
            found.append((node.children[0].end_byte, node.children[-1].start_byte))
    return found


def follow(row_text: str, source: str, removals: list[Removal]) -> int | None:
    """Where a prose row about this file now points, once ``removals`` went:
    ``None`` when its comment was removed, its new line when the text is on
    exactly one line, ``0`` when that cannot be told (the row is kept as it
    was). ``row_text`` is the line it names, or ``<tag> is now <text>`` for a
    rewritten doc reference, which is found by its new text."""
    needle = row_text.split(" is now ", 1)[1] if " is now " in row_text else row_text
    exact = " is now " not in row_text
    lines = source.split("\n")
    hits = [
        i for i, line in enumerate(lines)
        if (line.strip() == needle if exact else needle in line)
    ]
    if not hits and any(
        needle in r.text
        or (r.text and r.text in needle)
        # A reword names each original line, so a row for one of them is
        # found even though the comment's joined text is not on any line.
        or any(needle in raw for raw in getattr(r, "raw", ()))
        for r in removals
    ):
        return None
    return hits[0] + 1 if len(hits) == 1 else 0


# --- Comments that describe the flag's state without naming it ------------
#
# Report only: nothing below edits a byte.

#: The fixed phrases that describe a flag's state in prose: "the flag is
#: off", "flag is enabled", "while the flag …", "when the checkout flag …".
#: Deliberately narrow and anchored on the word ``flag`` (or ``toggle``): a
#: comment matching one is only REPORTED, but a report that fires on every
#: "when the user is enabled" would bury the ones that matter.
FLAG_STATE = re.compile(
    r"\b(?:flag|toggle)s?\s+(?:is|are|was|were)\s+(?:(?:turned|switched)\s+)?"
    r"(?:on|off|enabled|disabled)\b"
    r"|\b(?:while|when|whenever|if|unless)\s+the\s+"
    r"(?:[^\s]+\s+){0,2}?(?:flag|toggle)s?\b",
    re.IGNORECASE,
)

#: The comment kinds a run reports, as ``bindings`` rows.
REMOVED_BRANCH_KIND = "removed-branch comment"
KEPT_BRANCH_KIND = "kept-branch comment"
FLAG_STATE_KIND = "flag-state comment"


@dataclass(frozen=True)
class StateComment:
    """A comment near the run's changes that describes the flag's state."""

    #: 1-based line holding the start of the phrase.
    line: int
    #: That line's comment text.
    text: str
    #: Whether the comment describes the branch the run deleted, which makes
    #: it false rather than just stale.
    removed: bool
    #: Whether it describes the branch the run kept: that state is now the
    #: only one, so a qualifier like "only runs while" no longer holds.
    kept: bool = False


def describes_removed(text: str, flag_key: str, treatment: bool) -> bool:
    """Whether ``text`` describes the flag in the state whose branch a removal
    serving ``treatment`` deletes ("the flag is off" when ``true`` is served).

    The same words, and the same hedges ("even when the flag is off" holds in
    both states), that decide which tests are about the removed branch.
    """
    untreated = "false" if treatment else "true"
    return bool(_removed_state_pattern(flag_key, untreated).search(text)) and not _HEDGES.search(text)


def describes_kept(text: str, flag_key: str, treatment: bool) -> bool:
    """Whether ``text`` describes the flag in the state a removal serving
    ``treatment`` keeps ("the flag is on" when ``true`` is served), by the
    same words and hedges as :func:`describes_removed`."""
    treated = "true" if treatment else "false"
    return bool(_removed_state_pattern(flag_key, treated).search(text)) and not _HEDGES.search(text)


def _changed_rows(before: str, after: str) -> tuple[set[int], set[int]]:
    """The 0-based lines of ``after`` the run wrote, and the lines of
    ``after`` that lines the run deleted sat directly above."""
    matcher = difflib.SequenceMatcher(
        None, before.split("\n"), after.split("\n"), autojunk=False
    )
    written: set[int] = set()
    below_deletion: set[int] = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if j1 == j2:
            below_deletion.add(j1)
        written.update(range(j1, j2))
    return written, below_deletion


#: Where a sentence ends inside a comment's joined text.
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


def _sentence(text: str, at: int) -> str:
    """The sentence of ``text`` holding offset ``at``."""
    start = max((m.end() for m in _SENTENCE_END.finditer(text, 0, at)), default=0)
    end = _SENTENCE_END.search(text, at)
    return text[start : end.end() if end else len(text)]


#: "The flag" in prose, the subject of a comment about the flag's role
#: ("the flag only decides whether…") rather than its state. Reported only,
#: and only near the run's changes, like :data:`FLAG_STATE`.
THE_FLAG = re.compile(r"\bthe\s+(?:feature\s+)?flag\b(?!\s+(?:client|service|provider|sdk)\b)", re.IGNORECASE)

#: Words that vanish from a file when a branch goes without naming anything
#: a comment could be about.
_KEYWORDS = frozenset(
    """
    if else elif elsif when then end do return true false null nil none
    var let const val def fun func function new this self await async
    """.split()
)
_IDENTIFIER = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b")


def removed_names(before: str, after: str, root: Node) -> frozenset[str]:
    """Identifiers on the lines the run changed that appear nowhere in the
    code of ``after`` (parsed as ``root``; its comments do not count) and at
    least twice in ``before``: a local bound to the read (``seatCapFlagOn``),
    read and then inlined away. A comment naming one describes what the flag
    decided."""
    matcher = difflib.SequenceMatcher(
        None, before.split("\n"), after.split("\n"), autojunk=False
    )
    lines = before.split("\n")
    changed = {
        name
        for tag, i1, i2, _j1, _j2 in matcher.get_opcodes()
        if tag != "equal"
        for line in lines[i1:i2]
        for name in _IDENTIFIER.findall(line)
    }
    left = {
        name
        for _type, text in _code_tokens(root)
        for name in _IDENTIFIER.findall(text.decode("utf-8", "replace"))
    }
    return frozenset(
        name
        for name in changed - left - _KEYWORDS
        if len(re.findall(rf"\b{re.escape(name)}\b", before)) >= 2
    )


def _only_the_flag(text: str) -> bool:
    """Whether a trigger match is nothing but "the flag" (no state phrase)."""
    return THE_FLAG.fullmatch(text) is not None and FLAG_STATE.search(text) is None


def _trigger(names: frozenset[str], *, the_flag: bool = True) -> re.Pattern[str]:
    """What makes a comment near the run's changes worth reporting: a state
    phrase, "the flag", or a name the run removed."""
    parts = [FLAG_STATE.pattern, *([THE_FLAG.pattern] if the_flag else [])]
    if names:
        parts.append(r"(?-i:\b(?:" + "|".join(sorted(map(re.escape, names))) + r")\b)")
    return re.compile("|".join(f"(?:{part})" for part in parts), re.IGNORECASE)


def _indent(line: bytes) -> int:
    return len(line) - len(line.lstrip(b" \t"))


def _reaches_change(
    data: bytes, starts: list[int], ends: list[int], first: int, last: int, written: set[int], below: set[int]
) -> bool:
    """Whether the code below a comment reaches a line the run changed
    without a blank line and without leaving the comment's block.

    Leaving the block is read off indentation: a line indented less than the
    comment closes the block the comment is in. A comment at the left margin
    is never widened this way: there every top-level declaration below it
    shares its block."""
    indent = _indent(data[starts[first] : ends[first]])
    if indent == 0:
        return False
    row = last + 1
    while row < len(starts):
        line = data[starts[row] : ends[row]]
        if not line.strip() or _indent(line) < indent:
            return False
        if row in written or row in below:
            return True
        row += 1
    return False


#: Nodes that declare a function, method or class, in every grammar: the
#: declarations a doc comment sits above.
_DECLARATIONS = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",
    "class_declaration", "abstract_class_declaration", "function_definition",
    "method_declaration", "constructor_declaration", "local_function_statement",
    "class_definition", "method", "singleton_method",
})

#: A function value that is a declaration only when a name is bound to it
#: (``const Gate = () => …``).
_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "function"})

#: What a declaration can sit inside and still own the comment above it.
_DECLARATION_WRAPPERS = frozenset({
    "export_statement", "variable_declarator", "lexical_declaration",
    "variable_declaration", "decorated_definition",
})


def _enclosing_declaration_rows(
    data: bytes, root: Node, starts: list[int], ends: list[int], rows: set[int]
) -> set[int]:
    """The 0-based first rows of every function, method or class (with what
    exports or binds it) that encloses one of ``rows``: the row a doc comment
    on it ends directly above."""
    found: set[int] = set()
    row_of = _row_finder(starts)
    for row in rows:
        if row >= len(starts):
            continue
        line = data[starts[row] : ends[row]]
        offset = starts[row] + (len(line) - len(line.lstrip()) if line.strip() else 0)
        node = root.descendant_for_byte_range(offset, offset)
        while node is not None:
            if node.type in _DECLARATIONS or node.type in _FUNCTION_VALUES:
                statement, named = node, node.type in _DECLARATIONS
                while statement.parent is not None and statement.parent.type in _DECLARATION_WRAPPERS:
                    statement = statement.parent
                    named = named or statement.type == "variable_declarator"
                if named:
                    found.add(row_of(statement.start_byte))
            node = node.parent
    return found


def _comment_groups(data: bytes, root: Node, row_of) -> list[list[Node]]:
    """Adjacent own-line comments, grouped as :func:`plan` groups them; a
    comment after code is a group of its own."""
    starts = _line_starts(data)
    groups: list[list[Node]] = []
    for node in _comments(root):
        first = row_of(node.start_byte)
        own_line = not data[starts[first] : node.start_byte].strip()
        previous = groups[-1][-1] if groups else None
        if (
            previous is not None
            and own_line
            and row_of(previous.end_byte) + 1 == first
            and not data[previous.end_byte : node.start_byte].strip()
            and not data[starts[row_of(previous.start_byte)] : previous.start_byte].strip()
        ):
            groups[-1].append(node)
        else:
            groups.append([node])
    return groups


def _row_finder(starts: list[int]):
    def row_of(offset: int) -> int:
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    return row_of


def _group_texts(data: bytes, starts: list[int], ends: list[int], group: list[Node], first: int, last: int):
    """Each row's comment text (from the comment's start on its first row),
    and the rows' contents joined, with each row's offset into the join."""
    texts: list[str] = []
    for row in range(first, last + 1):
        begin = max(starts[row], group[0].start_byte) if row == first else starts[row]
        texts.append(data[begin : ends[row]].decode("utf-8", "replace").strip())
    contents = [_content(t.encode("utf-8")).decode("utf-8", "replace") for t in texts]
    joined = ""
    offsets: list[int] = []
    for content in contents:
        offsets.append(len(joined))
        joined += content + " "
    return texts, joined, offsets


def flag_state_comments(
    before: str,
    after: str,
    grammar: str,
    flag_key: str,
    treatment: bool,
    skip: frozenset[int] = frozenset(),
) -> list[StateComment]:
    """The comments of ``after`` near a line the run changed that describe a
    flag's state, or what it decided, without naming ``flag_key``.

    Near is on the changed line, directly above it, above it in the same
    block with no blank line between (the comment of the statement before a
    folded ``if``), or directly above a function, method or class that holds
    a changed line: its doc comment, which describes what the body did,
    however far down the fold sits. Describes is a state phrase (:data:`FLAG_STATE`), "the
    flag" (:data:`THE_FLAG`), or a local the run removed (see
    :func:`removed_names`).

    Such a comment sat beside the read the run folded, so "while the flag is
    off" is likely about THIS flag even though it never says which. That is a
    guess from the wording, which is why each is only reported: a comment
    line naming the key is decided by :func:`rewrite` and the kept-comment
    report instead, and is left out here, though another line of the same
    comment is not. A run of adjacent comments is one comment, so a phrase
    wrapped onto its next line is still found. A comment holding a 1-based
    line in ``skip`` was reported already, and is left out.
    """
    if before == after:
        return []
    data = after.encode("utf-8")
    try:
        root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - report only; an unparsable file reports nothing
        return []
    removed = removed_names(before, after, root)
    if grammar == "csharp":
        # A name counts only when it is an identifier of the CODE that went: the
        # words of a deleted comment ("the", "summary") name nothing, and "the
        # flag" alone is a role, not a state.
        in_code = {
            word
            for _type, text in _code_tokens(_parse(before.encode("utf-8"), grammar))
            for word in _IDENTIFIER.findall(text.decode("utf-8", "replace"))
        }
        removed = frozenset(name for name in removed if name in in_code)
    trigger = _trigger(removed)
    if not trigger.search(after):
        return []
    names = names_pattern(flag_key)
    written, below_deletion = _changed_rows(before, after)
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]
    row_of = _row_finder(starts)

    # The first row of each function, method or class around a changed line:
    # a doc comment directly above one describes the code the run changed,
    # however far down the change sits.
    declarations = _enclosing_declaration_rows(data, root, starts, ends, written | below_deletion)

    found: list[StateComment] = []
    for group in _comment_groups(data, root, row_of):
        first, last = row_of(group[0].start_byte), row_of(group[-1].end_byte)
        rows = range(first, last + 1)
        if any(r + 1 in skip for r in rows):
            continue
        near = any(r in written for r in rows) or last + 1 in written or last + 1 in below_deletion
        own_line = not data[starts[first] : group[0].start_byte].strip()
        documents = own_line and last + 1 in declarations
        if not near and not documents and not (
            own_line and _reaches_change(data, starts, ends, first, last, written, below_deletion)
        ):
            continue
        texts, joined, offsets = _group_texts(data, starts, ends, group, first, last)
        attached = any(r in written for r in rows) or last + 1 in written
        # The first phrase on a line that does not name the key: a line naming
        # it is the kept-comment report's, but the group's other lines are not.
        hits = [
            (row, match)
            for match in trigger.finditer(joined)
            for row in [max(i for i, offset in enumerate(offsets) if offset <= match.start())]
            if not names.search(texts[row].encode("utf-8"))
            # A tool directive instructs a tool, whatever its words say
            # (`# pylint: disable=…`, `//nolint:x // not yet migrated`).
            and not is_directive_line(
                texts[row].encode("utf-8"), _content(texts[row].encode("utf-8")).decode("utf-8", "replace")
            )
            # C#: "the flag" alone is a role, so it counts only for a comment
            # attached to a changed line (trailing it, or directly above it).
            and (grammar != "csharp" or attached or not _only_the_flag(match.group(0)))
        ]
        if not hits:
            continue
        at, match = hits[0]
        if documents and not near:
            # A doc comment covers the whole declaration, so the sentence
            # that describes a branch is the one to name, wherever it sits.
            at, match = next(
                (
                    (row, m)
                    for row, m in hits
                    if describes_removed(_sentence(joined, m.start()), flag_key, treatment)
                    or describes_kept(_sentence(joined, m.start()), flag_key, treatment)
                ),
                (at, match),
            )
        # Which branch it describes is read off its own sentence, so a hedge
        # in another sentence of the same comment ("whether any key exists")
        # does not cancel it.
        sentence = _sentence(joined, match.start())
        removed = describes_removed(sentence, flag_key, treatment)
        found.append(
            StateComment(
                first + at + 1,
                texts[at],
                removed,
                not removed and describes_kept(sentence, flag_key, treatment),
            )
        )
    return found


# --- The leading comment of a statement the run deleted outright ----------


@dataclass(frozen=True)
class LeadingComment:
    """A comment directly above a statement or entry the run deleted outright."""

    #: The whole comment as a removal of its lines in ``after``.
    removal: Removal
    #: 1-based lines of ``after`` the comment holds.
    rows: frozenset[int]
    #: Its first line's text, for the pull request.
    text: str
    #: Whether it describes a flag's state (:data:`FLAG_STATE`): such a
    #: comment explained only the statement that went, and goes with it.
    describes_state: bool
    #: Whether what went was the flag's own: its read, a binding of it, or
    #: its entry in a registry. Such a comment has lost its subject, whatever
    #: it says, and goes with it.
    own: bool = False
    #: Whether the comment is all that is left in its block: deleting it
    #: would leave the block empty, which lint rejects, so it stays.
    fills_block: bool = False
    #: Whether the comment was a paragraph of its own about what went: a
    #: plain comment (no doc comment, no directive) with a blank line, a
    #: block opener or the start of its member above it, directly above
    #: statements the run deleted whole, which a blank line or the end of
    #: their block followed. Nothing else is below it to describe, and it
    #: documents no declaration that stays.
    isolated: bool = False

    @property
    def goes(self) -> bool:
        """Whether the comment is deleted with what it sat above."""
        return (self.describes_state or self.own or self.isolated) and not self.fills_block


#: A comment that instructs a tool rather than describing code: never the
#: deleted statement's prose.
_DIRECTIVE = re.compile(
    r"\s*(?:eslint|@ts-|prettier-|istanbul|c8\b|noqa|pylint|type:|nolint|rubocop|swiftlint|#?pragma|#?region"
    r"|#?endregion|nosonar|biome-ignore|tslint:|deno-lint-ignore|deno-fmt-ignore|@flow\b|fmt:|pyright:|mypy:"
    r"|frozen_string_literal|ignore:|ignore_for_file|lint:ignore|swift-format-ignore)",
    re.IGNORECASE,
)
#: More directive SHAPES, for the pass that rewrites a comment's words. Each is
#: the exact spelling a tool reads, never a bare word: ``Licensed seats get
#: it.`` or ``Webpack bundles it lazily.`` is prose, and ``_DIRECTIVE`` above
#: (which decides what a deleted statement's comment may be taken with) stays
#: as it was.
_SHAPED_DIRECTIVE = re.compile(
    r"\s*(?:\+build\b|-\*-|<reference\b|<amd-|@phpstan|@psalm|noinspection\s+(?-i:[A-Z])|jshint\s+[\w-]+"
    r"|spdx-license-identifier:|copyright\s*(?:\(c\)|\u00a9|\d{4})|all rights reserved"
    r"|(?-i:webpack[A-Z])\w*\s*:|licen[sc]e\b[^.\n]*\b(?:header|notice)\b|(?:licensed|released)\s+under\b)",
    re.IGNORECASE,
)
#: A directive written with no space after the marker: Go's ``//go:embed``,
#: ``//go:generate``, ``//nolint:x``, cgo's ``//export Name`` and ``//line``.
#: Any ``//word:`` spelling is one, since prose is written with a space.
_BARE_DIRECTIVE = re.compile(rb"[ \t]*(?:/{2,}|#+)(?:\w[\w.-]*:\S|export\s|line\s|\+build)|[ \t]*#!")


def is_directive_line(raw: bytes, content: str) -> bool:
    """Whether one comment line (``raw``, its text with the marker and
    ``content``, the words after it) is a tool directive. Shared by the
    passes that rewrite a comment's words: one such line makes the whole
    comment off limits, since a directive's neighbours are often its
    arguments or its subject."""
    return bool(_DIRECTIVE.match(content) or _SHAPED_DIRECTIVE.match(content) or _BARE_DIRECTIVE.match(raw))


#: A line that continues the construct above it instead of starting a new one.
_CONTINUES = re.compile(r"(?:else|elif|except|finally|case|when|rescue|ensure|elsif)\b")


def _dedents(following: str, deleted: str) -> bool:
    """Whether the line after a deletion ends the block the deleted statement
    sat in, as Python's indentation does: code indented less than the
    statement, and not a comment (which may be anywhere) or a clause that
    continues the block above (``else``, ``except``, …)."""
    code = following.lstrip()
    if not code or code.startswith("#") or _CONTINUES.match(code):
        return False
    return len(following) - len(code) < len(deleted) - len(deleted.lstrip())


#: A comment line that is not plain prose, whatever tool reads it: a shebang,
#: an encoding or Ruby magic comment, or any ``tool:`` prefix.
_NOT_PROSE = re.compile(
    r"(?:coding[:=]|encoding\b|(?:frozen_string_literal|warn_indent|shareable_constant_value)\b"
    r"|[A-Za-z_@][\w.@-]*:\s*\S)",
    re.IGNORECASE,
)


def _plain_prose(texts: list[str]) -> bool:
    """Whether EVERY line of a comment group is plain prose. Sound by
    construction: one line that might instruct a tool keeps the whole group."""
    for text in texts:
        raw = text.encode("utf-8")
        content = _content(raw).decode("utf-8", "replace")
        if raw.startswith(b"#!") or is_directive_line(raw, content):
            return False
        if re.search(r"coding[:=]|-\*-", content, re.IGNORECASE) or _NOT_PROSE.match(content):
            return False
    return True


def _closes(line: bytes) -> bool:
    """Whether ``line`` (stripped of its indent) closes the block it sits in:
    a bracket, or ``end`` as a whole word, not ``endpoint``."""
    return line.startswith((b"}", b")", b"]")) or re.match(rb"end(?![A-Za-z0-9_])", line) is not None

#: The target of a declaration or assignment of one plain name, up to its
#: ``=``: keywords and a type before the name (``const``, ``final bool``,
#: ``var``) or after it (``: boolean``, Go's ``var on bool``), and ``=`` or
#: ``:=``. A member (``this.on``, ``settings.on``) is not one. Go's form is
#: its own alternative, tried first: a type after the name without a ``:``
#: would otherwise read ``const on =`` as a ``const`` of type ``on``.
_TARGET = (
    r"(?:var\s+(?P<go>[A-Za-z_]\w*)\s+[\w.\[\]*]+\s*=(?![=>])"
    r"|(?:[\w$.<>\[\]?,]+\s+)*?(?P<name>\$?[A-Za-z_]\w*)\s*(?::\s*[\w$.<>\[\]?]+\s*)?:?=(?![=>]))"
)
#: What may stand before the read's callee for the read to be the statement's
#: whole value: nothing, or the target, then ``await``/``try`` and a paren.
_BEFORE_READ = re.compile(r"(?:" + _TARGET + r")?\s*(?:await\s+|try[?!]?\s+)?\(?\s*", re.DOTALL)
#: A callee, read backwards from the argument list: a chain of names
#: (``client.boolVariation``, ``$this->client->read``, ``Client::read``).
_CALLEE = re.compile(r"[\w$.?!:<>-]+$")
#: What may follow the read's argument list.
_AFTER_READ = re.compile(r"\s*\)?\s*;?\s*")
#: A declaration of one name and its value.
_DECLARATION = re.compile(_TARGET + r"\s*(?P<value>.+?)\s*;?\s*", re.DOTALL)
#: A value that is already a boolean literal: the engine inlines such a local
#: too, but it was never a read.
_LITERAL = re.compile(r"\(?\s*(?:true|false)\s*\)?", re.IGNORECASE)


def _normalised(text: str) -> str:
    """An entry's text with its whitespace collapsed and its separator dropped."""
    return " ".join(text.split()).strip(",; ")


def leading_comments(
    before: str,
    after: str,
    grammar: str,
    flag_key: str,
    bound: Iterable[str] = (),
    entries: Iterable[str] = (),
) -> list[LeadingComment]:
    """Each own-line comment of ``before`` that sat directly above statements
    or entries the run deleted whole, as it stands in ``after``.

    Directly above is no blank line between. Whole is a run of complete
    statements of ``before`` (a declaration the run inlined, a guard of the
    removed branch), never part of one: a deleted ``if`` header whose body
    stayed is not a deleted statement. A doc comment is left out unless what
    it documented was the flag's own (below), and a comment naming the key is
    :func:`rewrite`'s.

    A statement's comment is found only when nothing else claims it: the
    deleted statements were followed by a blank line, the end of their block
    or the end of the file; otherwise the comment may describe the next
    statement too. It is the flag's own (:attr:`LeadingComment.own`) when
    every deleted statement is the flag's read or a binding of one (see
    :func:`_own_statement`; ``bound`` holds the locals the engine inlined as
    the flag's value): the read is gone, so the comment explained nothing
    that is left.

    An entry is one of ``entries``, the flag's entries the run deleted from
    a literal (``'k': { default: false },``). Entries sit on adjacent lines,
    so its comment is found whatever follows; it is the entry's own when the
    deleted lines are followed by a blank line, a closer, the end of the
    file or the next entry's own comment. Followed by another entry, the
    comment may be about both, and is reported rather than deleted.
    """
    if before == after:
        return []
    old = before.encode("utf-8")
    data = after.encode("utf-8")
    try:
        old_root = _parse(old, grammar)
        after_root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has no leading comments
        return []
    names = names_pattern(flag_key)
    bound = frozenset(bound)
    read = _key_first(flag_key)
    own_entries = {_normalised(text) for text in entries}
    old_lines = before.split("\n")
    new_lines = after.split("\n")
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    old_starts = _line_starts(old)
    old_ends = [*(s for s in old_starts[1:]), len(old)]
    old_row_of = _row_finder(old_starts)
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]
    # Read off ``before``: once an entry between two comments goes, the
    # comments are adjacent in ``after`` and would read as one.
    by_last = {}
    for group in _comment_groups(old, old_root, old_row_of):
        first, last = old_row_of(group[0].start_byte), old_row_of(group[-1].end_byte)
        if not old[old_starts[first] : group[0].start_byte].strip():
            by_last[last] = (group, first)
    comment_rows = {first for _group, first in by_last.values()}
    found: list[LeadingComment] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "delete" or j1 != j2 or i1 == 0 or j1 == 0:
            continue
        # Only the paragraph directly below the comment: a deletion that runs
        # on past a blank line (a binding and the guard the fold removed)
        # holds a paragraph break, and what follows it is not the comment's.
        i2 = next((i for i in range(i1, i2) if not old_lines[i].strip()), i2)
        if i2 == i1:
            continue
        following = old_lines[i2].lstrip().encode("utf-8") if i2 < len(old_lines) else b""
        closed = not following or _closes(following) or (grammar == "python" and _dedents(old_lines[i2], old_lines[i1]))
        entry = _normalised("\n".join(old_lines[i1:i2])) in own_entries
        if entry:
            shared = not closed and i2 not in comment_rows
            own = not shared
        else:
            if not closed:
                continue
            covered = _whole_statements(old_root, old, old_starts, i1, i2)
            if covered is None:
                continue
            shared = False
            own = all(_own_statement(c, old, read, bound) for c in covered)
        candidate = by_last.get(i1 - 1)
        if candidate is None:
            continue
        group, first = candidate
        top = j1 - (i1 - first)
        # The comment must stand in ``after`` as it did, line for line.
        if top < 0 or old_lines[first:i1] != new_lines[top:j1]:
            continue
        texts, joined, _offsets = _group_texts(old, old_starts, old_ends, group, first, i1 - 1)
        raw = old[old_starts[first] : old_ends[i1 - 1]]
        # A doc comment documents the declaration below it, so it is kept
        # unless that declaration was the flag's own and is gone.
        if (
            (not own and any(t.encode("utf-8").startswith(_DOC_MARKERS) for t in texts))
            or names.search(raw)
            or _DIRECTIVE.match(joined)
            or first <= (1 if grammar in ("python", "ruby") else 0)
            or (grammar in ("python", "ruby") and not _plain_prose(texts))
        ):
            continue
        found.append(
            LeadingComment(
                Removal(starts[top], ends[j1 - 1], top + 1, tuple(range(top, j1)), " ".join(texts)),
                frozenset(range(top + 1, j1 + 1)),
                texts[0],
                not shared and bool(FLAG_STATE.search(joined)),
                own,
                _fills_block(data, starts, ends, top, j1 - 1, grammar, group[0].parent.type if group[0].parent else ""),
                not entry
                and not shared
                # Below the deleted rows, in ``before``: a blank line, the
                # block's closer or the end of the file, or the comment may
                # describe what follows too (checked above for a statement;
                # stated again, since it is what makes the comment the
                # deleted code's alone).
                and closed
                and _stands_alone(old, old_starts, old_ends, first, grammar)
                and not any(t.encode("utf-8").startswith(_DOC_MARKERS) for t in texts)
                and not any(
                    is_directive_line(t.encode("utf-8"), _content(t.encode("utf-8")).decode("utf-8", "replace"))
                    for t in texts
                )
                and not old[group[-1].end_byte : old_ends[i1 - 1]].strip()
                and not _documents_declaration(after_root, data, starts, ends, j1 - 1),
            )
        )
    return found


def _stands_alone(data: bytes, starts: list[int], ends: list[int], first: int, grammar: str) -> bool:
    """Whether the line above row ``first`` begins a paragraph: a blank line,
    a block opener, or the start of the member (its header's line ends the
    same way, ``{`` or Python's ``:``)."""
    if first == 0:
        return False
    above = data[starts[first - 1] : ends[first - 1]].rstrip()
    if not above.strip():
        return True
    if grammar == "python":
        return above.endswith(b":")
    if grammar == "ruby":
        return _opens_block(above.lstrip(), grammar) or above.endswith((b"{", b"|", b" do"))
    return above.endswith(b"{")


def _own_statement(node: Node, data: bytes, read: re.Pattern[bytes], bound: frozenset[str]) -> bool:
    """Whether a deleted statement was the flag's read or a binding of one.

    Judged by shape, around the argument list the parse finds:

    * the read itself, a call whose first argument is the key
      (``client.boolVariation('k', false);``), alone or as the whole value of
      a declaration or assignment of one plain name (``const on =
      useFlag('k');``, ``on := await read("k")``);
    * or the declaration of a local in ``bound``, one the engine inlined as
      the flag's value (``var on = _gate.IsEnabled;``), unless its value was
      already a literal.

    So not a statement that holds the read inside something else (an
    assertion, an argument, an array or object, an operand), a member
    (``this.on = …``), an assignment of a bound name, or a compound statement
    (a dead ``if`` assigning it)."""
    text = data[node.start_byte : node.end_byte]
    for arguments in _descendants(node):
        if "argument" not in arguments.type or not read.match(data[arguments.start_byte : arguments.end_byte]):
            continue
        head = data[node.start_byte : arguments.start_byte].decode("utf-8", "replace")
        callee = _CALLEE.search(head)
        if (
            callee is not None
            and _BEFORE_READ.fullmatch(head[: callee.start()])
            and _AFTER_READ.fullmatch(data[arguments.end_byte : node.end_byte].decode("utf-8", "replace"))
        ):
            return True
    if not bound or "declaration" not in node.type:
        return False
    declared = _DECLARATION.fullmatch(text.decode("utf-8", "replace").strip())
    return (
        declared is not None
        and (declared.group("go") or declared.group("name")) in bound
        and not _LITERAL.fullmatch(declared.group("value"))
    )


def _descendants(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def _key_first(flag_key: str) -> re.Pattern[bytes]:
    """An argument list whose first argument is ``flag_key``, quoted."""
    return re.compile(rb"\(\s*(['\"`])" + re.escape(flag_key.encode()) + rb"\1\s*[,)]")


def _whole_statements(root: Node, data: bytes, starts: list[int], first: int, end: int) -> list[Node] | None:
    """The statements lines ``first`` to ``end`` (exclusive) of ``data`` hold,
    when they hold exactly one or more complete statements and nothing else."""
    ends = [*(s - 1 for s in starts[1:]), len(data)]
    begin = starts[first] + (len(data[starts[first] : ends[first]]) - len(data[starts[first] : ends[first]].lstrip()))
    finish = ends[end - 1]
    while finish > begin and data[finish - 1 : finish] in (b" ", b"\t", b"\r"):
        finish -= 1
    node = root
    while True:
        # Python wraps a bare call or assignment in an ``expression_statement``
        # of the same span: that is the statement, not the node inside it.
        if node.type == "expression_statement" and node.start_byte == begin and node.end_byte == finish:
            break
        inner = next(
            (c for c in node.children if c.start_byte <= begin and c.end_byte >= finish),
            None,
        )
        if inner is None:
            break
        node = inner
    if node.start_byte == begin and node.end_byte == finish:
        covered = [node]
    else:
        covered = [c for c in node.named_children if c.start_byte >= begin and c.end_byte <= finish]
        if not covered or covered[0].start_byte != begin or covered[-1].end_byte != finish:
            return None
    return covered if all(_is_statement(c) for c in covered) else None


#: Ruby has no statement node: a statement is whatever sits directly in one
#: of these, an assignment or a call among them.
_RUBY_BODIES = frozenset({"program", "body_statement", "block_body", "then", "else", "do", "begin", "ensure"})
_RUBY_STATEMENTS = frozenset({"assignment", "call", "method_call"})


def _is_statement(node: Node) -> bool:
    if any(word in node.type for word in ("statement", "declaration", "definition")):
        return True
    return node.type in _RUBY_STATEMENTS and node.parent is not None and node.parent.type in _RUBY_BODIES


def remove_leading(after: str, grammar: str, comments: list[LeadingComment]) -> str | None:
    """``after`` without ``comments``, or ``None`` when that would change a
    code token."""
    if not comments:
        return after
    data = after.encode("utf-8")
    return (
        cut.decode("utf-8")
        if (cut := _cut(data, _parse(data, grammar), [c.removal for c in comments], grammar)) is not None
        else None
    )


# --- A tool directive for the line below it, above code the run removed ------
#
# Every other pass here leaves a directive alone, which is right while the code
# it instructs a tool about stays. A directive that applies only to the line or
# statement directly below it is different: once that statement is gone it
# suppresses nothing, and a linter that checks for unused suppressions
# (golangci-lint's nolintlint, TypeScript's own check on `@ts-expect-error`)
# then fails on the line the run left.
#
# Sound by construction, not by shape: a directive is deleted only when NOTHING
# the run wrote is left under it. The statements it sat above were deleted
# outright, and what now follows it is a line that already followed them,
# byte for byte, or the end of the file. Then whatever the directive covered
# is gone, and what follows was never under it (a next-line directive covers
# the line or node that starts directly below it; tsc's `@ts-expect-error`
# and `@ts-ignore`, the first line below that is neither blank nor a `//`
# comment, so blank lines and comments may stand between). Everything else the run
# changed below a directive (a statement rewritten, an argument folded to a
# literal, a call hoisted out of the read, an `if` replaced by its branch) puts
# code the run wrote under it, which a type checker or linter may still need
# it for: reported, never deleted.

_BOM = "\ufeff"

#: The kind of row naming a directive kept above a line this run changed.
KEPT_DIRECTIVE_KIND = "kept tool directive"

#: Per grammar, the exact spellings of the directives that apply to the line or
#: node directly below their own line and to nothing else, matched against the
#: whole comment, marker included. A whitelist of full forms, never a prefix:
#: ``biome-ignore-all`` / ``-start`` / ``-end`` (a file or a range), ``eslint-disable``,
#: ``deno-lint-ignore-file``, ``# pylint: disable=`` (the rest of the block),
#: ``//lint:file-ignore``, ``phpcs:ignoreFile`` and Python's own-line ``# noqa``
#: (flake8 and Ruff read it for its own line only) never match, and nor does
#: prose that starts like one (``// ignore: legacy path``).
_RULES = r"[\w./@-]+(?:\s*,\s*[\w./@-]+)*"
_TS_NEXT_LINE = (
    r"//\s*eslint-disable-next-line(?:\s.*)?"
    r"|/\*\s*eslint-disable-next-line(?:\s(?:(?!\*/).)*)?\*/"
    r"|///?\s*@ts-(?:expect-error|ignore)(?:\s.*)?"
    r"|/\*\*?\s*@ts-(?:expect-error|ignore)(?:\s(?:(?!\*/).)*)?\*/"
    r"|//\s*biome-ignore (?:lint|format|assist|syntax)(?:/[\w/]+)?(?:\([^)]*\))?:.*"
    r"|//\s*deno-lint-ignore(?: [\w-]+)*"
)
_PHP_NEXT_LINE = (
    r"(?://|/\*\*?)\s*@phpstan-ignore-next-line(?:\s(?:(?!\*/).)*)?(?:\*/)?"
    rf"|//\s*@phpstan-ignore {_RULES}(?:\s*\(.*\))?"
    rf"|//\s*phpcs:ignore(?:\s+{_RULES})?(?:\s+--\s.*)?"
)
_NEXT_LINE_FORMS: dict[str, re.Pattern[str]] = {
    grammar: re.compile(pattern)
    for grammars, pattern in (
        (("go",), r"//nolint(?::[\w-]+(?:,[\w-]+)*)?(?:\s+//.*)?|//lint:ignore [\w*]+(?:,[\w*]+)* \S.*"),
        (("ts", "tsx", "js"), _TS_NEXT_LINE),
        (("python",), r"#\s*pylint:\s*disable-next=[\w-]+(?:\s*,\s*[\w-]+)*(?:\s.*)?"),
        (("swift",), r"//\s*swiftlint:disable:next(?: [\w-]+)+(?:\s.*)?"),
        (("dart",), r"//\s*ignore:\s*[a-z_][a-z0-9_]*(?:\s*,\s*[a-z_][a-z0-9_]*)*"),
        (("php", "blade"), _PHP_NEXT_LINE),
        (("csharp",), rf"//\s*ReSharper disable once {_RULES}(?:\s.*)?"),
    )
    for grammar in grammars
}


#: The grammars whose type checker is tsc, which applies a ``@ts-expect-error``
#: or ``@ts-ignore`` across blank lines and ``//`` comment lines.
_TSC_GRAMMARS = frozenset({"ts", "tsx", "js"})


def _covered_row(lines: list[bytes], row: int, grammar: str, gapped: bool) -> int:
    """The row the directive (or stack) ending on row ``row`` of ``lines``
    applies to. A linter's next-line directive covers the very next line. A
    stack holding a tsc directive (``gapped``) covers the first line below it
    that is neither blank nor a ``//`` comment: tsc looks up from an error
    past those lines, and stops at another tsc directive, which takes the
    line. ``len(lines)`` when there is none."""
    row += 1
    if not gapped or grammar not in _TSC_GRAMMARS:
        return row
    while row < len(lines):
        line = lines[row].strip()
        if line and (not line.startswith(b"//") or type_checker_directive(line.decode("utf-8", "replace"), grammar)):
            break
        row += 1
    return row


def _gap(line: bytes) -> bool:
    """Whether tsc looks past ``line`` for the directive above it."""
    line = line.strip()
    return not line or line.startswith(b"//")


def _still_under(lines: list[bytes], directive: int, row: int, gapped: bool) -> bool:
    """Whether row ``row`` of ``lines`` is what the directive on row
    ``directive`` applies to: the next row, or for tsc (``gapped``) the first
    below it past blank lines and ``//`` comments."""
    if not gapped:
        return row == directive + 1
    return row > directive and all(_gap(lines[j]) for j in range(directive + 1, row))


def next_line_directive(text: str, grammar: str) -> bool:
    """Whether ``text``, one whole comment, is a directive for the line below
    it in ``grammar`` (:data:`_NEXT_LINE_FORMS`)."""
    form = _NEXT_LINE_FORMS.get(grammar)
    return form is not None and form.fullmatch(text.strip()) is not None


@dataclass(frozen=True)
class LeadingDirective:
    """A next-line directive directly above code this run changed, as it
    stands in ``after``."""

    #: Its line, as a removal from ``after``.
    removal: Removal
    #: Its text, for the pull request.
    text: str
    #: Whether nothing is left under it (see the section comment): it goes.
    #: Otherwise it is reported.
    goes: bool
    #: Why it stays, for the report: :data:`CODE_CHANGED` (the code under it
    #: is not what it was, or its own line moved with a rewrite) or
    #: :data:`FILLS_BLOCK` (what it covered went, and deleting it would leave
    #: its block empty). Empty when it goes.
    why: str = ""
    #: Its line in ``before``, for a row naming one this run deleted.
    before_line: int = 0


#: :attr:`LeadingDirective.why` values.
CODE_CHANGED = "code changed"
FILLS_BLOCK = "fills block"

#: The kind of row naming a directive kept only because deleting it would
#: leave its block empty.
KEPT_DIRECTIVE_EMPTY_BLOCK_KIND = "kept tool directive, block"


def leading_directives(before: str, after: str, grammar: str) -> list[LeadingDirective]:
    """Each next-line directive of ``before`` whose line below the run changed,
    as it stands, unchanged, in ``after``.

    A directive is a comment alone on its line in one of the forms of
    :data:`_NEXT_LINE_FORMS`. Consecutive ones are one stack, judged together:
    they go or stay as one. The line a stack covers is the one below it, or
    for a stack holding a tsc directive the first below it that is neither
    blank nor a ``//`` comment (:func:`_covered_row`). A stack goes when the
    line it covers in ``before`` starts whole statements that one deletion
    removed, and the line it covers in ``after`` is the line that followed that
    deletion in ``before``, unchanged, or there is none. It stays, reported, when deleting it would leave its
    block empty, and for any other change below it.

    A byte order mark is not part of the first line: it is set aside before
    matching, and each :attr:`LeadingDirective.removal` is an offset into
    ``after`` without it (:func:`remove_directives` puts it back).
    """
    form = _NEXT_LINE_FORMS.get(grammar)
    before, after = before.removeprefix(_BOM), after.removeprefix(_BOM)
    if before == after or form is None:
        return []
    old = before.encode("utf-8")
    data = after.encode("utf-8")
    try:
        old_root = _parse(old, grammar)
        after_root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has no directives to judge
        return []
    old_lines = old.split(b"\n")
    new_lines = data.split(b"\n")
    old_starts = _line_starts(old)
    old_row_of = _row_finder(old_starts)
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]
    opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()
    to_after: dict[int, int] = {}
    for tag, i1, i2, j1, _j2 in opcodes:
        if tag == "equal":
            to_after.update({i: j1 + (i - i1) for i in range(i1, i2)})
    rows: dict[int, str] = {}
    for comment in _comments(old_root):
        row = old_row_of(comment.start_byte)
        text = old[comment.start_byte : comment.end_byte].decode("utf-8", "replace")
        if old_row_of(max(comment.end_byte - 1, comment.start_byte)) != row:
            continue
        if old_lines[row].strip() != text.strip().encode("utf-8") or not form.fullmatch(text.strip()):
            continue
        rows[row] = text.strip()
    found: list[LeadingDirective] = []
    for top in sorted(r for r in rows if r - 1 not in rows):
        stack = list(range(top, next(r for r in range(top, len(old_lines) + 1) if r not in rows)))
        # The stack stands in `after` as it was, line for line. One that does
        # not was moved with a rewrite (re-indented as its block unwrapped):
        # never deleted, and reported when the code now under it differs.
        if any(r not in to_after or to_after[r] != to_after[top] + (r - top) for r in stack):
            found.extend(_moved(stack, rows, old_lines, new_lines, opcodes, to_after, starts, ends, grammar))
            continue
        # The line it applies to, which for tsc may lie below blank lines and
        # `//` comments.
        gapped = grammar in _TSC_GRAMMARS and any(type_checker_directive(rows[r], grammar) for r in stack)
        covered = _covered_row(old_lines, stack[-1], grammar, gapped)
        at = to_after[stack[-1]]
        if covered in to_after and _still_under(new_lines, at, to_after[covered], gapped):
            continue  # the line it applies to is as it was
        gone = _nothing_left_under(
            old_root, old, old_lines, old_starts, opcodes, to_after, covered, at, new_lines, gapped
        )
        first = to_after[top]
        why = "" if gone else CODE_CHANGED
        if gone and _fills_block(data, starts, ends, first, at, grammar, _container_of(after_root, starts[first])):
            gone, why = False, FILLS_BLOCK
        found.extend(
            LeadingDirective(
                Removal(starts[to_after[r]], ends[to_after[r]], to_after[r] + 1, (to_after[r],), rows[r]),
                rows[r],
                gone,
                why,
                r + 1,
            )
            for r in stack
        )
    return sorted(found, key=lambda d: d.removal.start)


def _moved(stack, rows, old_lines, new_lines, opcodes, to_after, starts, ends, grammar) -> list[LeadingDirective]:
    """The directives of ``stack`` a rewrite moved, as reports. Each is found in
    ``after`` by its text, alone on its line inside the rewritten region that
    replaced it; a stack is reported when the line under its last directive
    is not the line that was under it, whitespace aside."""
    placed: dict[int, int] = {}
    for r in stack:
        if r in to_after:
            placed[r] = to_after[r]
            continue
        _tag, _i1, _i2, j1, j2 = next(o for o in opcodes if o[1] <= r < o[2])
        hits = [j for j in range(j1, j2) if new_lines[j].strip() == old_lines[r].strip() and j not in placed.values()]
        if not hits:
            return []
        placed[r] = hits[0]
    gapped = grammar in _TSC_GRAMMARS and any(type_checker_directive(rows[r], grammar) for r in stack)
    below = _covered_row(old_lines, stack[-1], grammar, gapped)
    at = _covered_row(new_lines, placed[stack[-1]], grammar, gapped)
    was = old_lines[below].strip() if below < len(old_lines) else b""
    now = new_lines[at].strip() if at < len(new_lines) else b""
    if was == now:
        return []
    return [
        LeadingDirective(Removal(starts[j], ends[j], j + 1, (j,), rows[r]), rows[r], False, CODE_CHANGED)
        for r, j in placed.items()
    ]


def _nothing_left_under(
    root: Node, data: bytes, lines: list[bytes], starts: list[int], opcodes, to_after: dict[int, int],
    covered: int, at: int, new_lines: list[bytes], gapped: bool,
) -> bool:
    """Whether the statements starting on row ``covered`` of ``before`` (the
    row the directive on row ``at`` of ``after`` applied to) went in one
    deletion, and what follows the directive in ``after`` is the row that
    followed that deletion in ``before``, unchanged, or nothing. For tsc
    (``gapped``) blank lines and ``//`` comments may stand between, on either
    side, kept or deleted."""
    if covered >= len(lines) or not lines[covered].strip():
        return False
    deletion = next((o for o in opcodes if o[1] <= covered < o[2]), None)
    if deletion is None or deletion[0] != "delete" or not _still_under(new_lines, at, deletion[3], gapped):
        return False
    _tag, _i1, i2, j1, _j2 = deletion
    end = i2
    while end > covered and not lines[end - 1].strip():
        end -= 1
    if _whole_statements(root, data, starts, covered, end) is None:
        return False
    return j1 >= len(new_lines) or to_after.get(i2) == j1


def _container_of(root: Node, offset: int) -> str:
    node = root.named_descendant_for_byte_range(offset, offset)
    return node.parent.type if node is not None and node.parent is not None else ""


def remove_directives(after: str, grammar: str, directives: list[LeadingDirective]) -> str | None:
    """``after`` without ``directives``, or ``None`` when that would change a
    code token. A byte order mark stays at the start of the file, whatever
    line went from under it."""
    if not directives:
        return after
    bom = _BOM if after.startswith(_BOM) else ""
    data = after.removeprefix(_BOM).encode("utf-8")
    cut = _cut(data, _parse(data, grammar), [d.removal for d in directives], grammar)
    return bom + cut.decode("utf-8") if cut is not None else None


# --- A type-checker directive over code the run rewrote ----------------------
#
# A type-checker directive is the one kind a rewrite under it can break either
# way. The fold replaced the read the directive covered (or moved other code
# under it), and the type error it silenced may now be gone, still there, or on
# a line it does not cover. Which of the three only the type checker can say:
# keeping the directive breaks the build when the error went (TypeScript's
# unused `@ts-expect-error`, mypy's `warn_unused_ignores`), and deleting it
# breaks it when the error stayed. So it is never deleted for that, and never
# refused either (most rewrites under one leave a file that type-checks):
# it is reported, as a warning of its own rather than with the linter
# directives.

#: The kind of row naming a type-checker directive kept over code this run
#: rewrote.
KEPT_TYPE_CHECKER_DIRECTIVE_KIND = "kept type-checker directive"
#: The kind of row naming one kept above nothing, because deleting it would
#: leave its block empty. An unused ``@ts-expect-error`` fails TypeScript, so it
#: is warned about with the others rather than with the linter directives.
KEPT_TYPE_CHECKER_DIRECTIVE_EMPTY_BLOCK_KIND = "kept type-checker directive, block"
#: The kind of row naming one this run deleted with the statements below it
#: (:func:`leading_directives`): deleting code can change the types of the code
#: after it (a narrowing the deleted code made), so an error may now appear
#: there. Its line is ``before``'s.
DELETED_TYPE_CHECKER_DIRECTIVE_KIND = "deleted type-checker directive"
#: The kind of row naming one the engine removed with the declaration it
#: trailed, when it inlined the declared value into its uses: the error it
#: silenced may now be where the value is used. Its line is ``before``'s.
REMOVED_TYPE_CHECKER_DIRECTIVE_KIND = "removed type-checker directive"

#: Per grammar, the exact spellings of a directive that tells the TYPE CHECKER
#: to accept the line it covers, matched against the whole comment. TypeScript's
#: apply to the line below their own (:data:`_NEXT_LINE_FORMS` holds them too);
#: Python's trail the line they cover. ``@ts-nocheck`` (the whole file) and a
#: ``# type: ignore`` alone on a line (the whole module, at its top) are not
#: about a line, and never match.
_TYPE_CHECKER_FORMS: dict[str, re.Pattern[str]] = {
    grammar: re.compile(pattern)
    for grammars, pattern in (
        (
            ("ts", "tsx", "js"),
            r"///?\s*@ts-(?:expect-error|ignore)(?:\s.*)?|/\*\*?\s*@ts-(?:expect-error|ignore)(?:\s(?:(?!\*/).)*)?\*/",
        ),
        (("python",), r"#\s*(?:type|pyright):\s*ignore(?:\[[^\]#]*\])?\s*(?:#.*)?"),
    )
    for grammar in grammars
}


def type_checker_directive(text: str, grammar: str) -> bool:
    """Whether ``text``, one whole comment, tells ``grammar``'s type checker to
    accept the line it covers (:data:`_TYPE_CHECKER_FORMS`)."""
    form = _TYPE_CHECKER_FORMS.get(grammar)
    return form is not None and form.fullmatch(text.strip()) is not None


def trailing_type_ignores(before: str, after: str, grammar: str) -> list[tuple[int, str]]:
    """``(line, text)`` of each Python type-checker directive trailing a line of
    ``after`` whose code the run rewrote: the line is not one of ``before``'s,
    unchanged, nor one of them only re-indented (moved with its block).

    The run writes no such comment, so each was already on that line in
    ``before``, after the code it covered."""
    form = _TYPE_CHECKER_FORMS.get(grammar)
    before, after = before.removeprefix(_BOM), after.removeprefix(_BOM)
    if grammar != "python" or form is None or before == after:
        return []
    old = before.encode("utf-8")
    data = after.encode("utf-8")
    try:
        root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has no directives to judge
        return []
    old_lines = old.split(b"\n")
    new_lines = data.split(b"\n")
    starts = _line_starts(data)
    row_of = _row_finder(starts)
    opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()
    found: list[tuple[int, str]] = []
    for comment in _comments(root):
        row = row_of(comment.start_byte)
        text = data[comment.start_byte : comment.end_byte].decode("utf-8", "replace").strip()
        if not data[starts[row] : comment.start_byte].strip() or not form.fullmatch(text):
            continue
        tag, i1, i2, _j1, _j2 = next(o for o in opcodes if o[3] <= row < o[4])
        if tag == "equal" or new_lines[row].strip() in {line.strip() for line in old_lines[i1:i2]}:
            continue
        found.append((row + 1, text))
    return found


#: The nodes that open a scope a local is declared in, for
#: :func:`removed_type_ignores`; a declaration outside all of them is the
#: module's.
_SCOPES = frozenset(
    {
        "function_definition", "lambda",
        "function_declaration", "function_expression", "arrow_function", "method_definition",
        "generator_function_declaration", "generator_function", "class_static_block",
    }
)
_TS_DECLARATIONS = frozenset({"lexical_declaration", "variable_declaration"})


def removed_type_ignores(before: str, after: str, grammar: str, bound: Iterable[str]) -> list[tuple[int, str]]:
    """``(line of before, text)`` of each type-checker directive that covered
    the declaration of a name in ``bound`` (a local the engine inlined as the
    flag's value) and is no longer in ``after``: it went with the declaration,
    and the value now sits where the name was used, which no directive covers.

    The declaration is a ``name [: T] = value`` statement with the directive
    trailing one of its lines (Python: mypy reads an ignore for an error
    reported on its own line, and an assignment's error spans the value's
    lines, so one on the first line covers it, and one on another line may),
    or a
    ``const``/``let``/``var`` of that one name on the line the directive
    covers, the first under it that is neither blank nor a ``//`` comment
    (TypeScript and JavaScript). The value went to a use when a line of the
    declaration's own scope (its function, or the module) that read the name
    was rewritten rather than deleted: a declaration that went with a dead branch, its uses with it, is
    not one. The directive is gone when its line is not one of ``after``'s,
    unchanged, and no line of ``after`` that replaced it carries it."""
    form = _TYPE_CHECKER_FORMS.get(grammar)
    names = frozenset(bound)
    before, after = before.removeprefix(_BOM), after.removeprefix(_BOM)
    if form is None or not names or before == after:
        return []
    old = before.encode("utf-8")
    data = after.encode("utf-8")
    try:
        root = _parse(old, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has no directives to judge
        return []
    old_lines = old.split(b"\n")
    new_lines = data.split(b"\n")
    starts = _line_starts(old)
    row_of = _row_finder(starts)
    opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()

    def opcode(row: int):
        return next(o for o in opcodes if o[1] <= row < o[2])

    def statement_at(row: int, types: frozenset[str]) -> Node | None:
        line = old_lines[row] if row < len(old_lines) else b""
        first = starts[row] + len(line) - len(line.lstrip())
        node = root.named_descendant_for_byte_range(first, first) if line.strip() else None
        while node is not None and node.type not in types:
            node = node.parent
        return node if node is not None and row_of(node.start_byte) == row else None

    def enclosing_statement(row: int) -> Node | None:
        """The Python ``expression_statement`` holding the code on ``row``,
        whichever of its lines that is."""
        line = old_lines[row]
        first = starts[row] + len(line) - len(line.lstrip())
        node = root.named_descendant_for_byte_range(first, first)
        while node is not None and node.type not in ("expression_statement", "block", "module"):
            node = node.parent
        return node if node is not None and node.type == "expression_statement" else None

    found: list[tuple[int, str]] = []
    for comment in _comments(root):
        row = row_of(comment.start_byte)
        text = old[comment.start_byte : comment.end_byte].decode("utf-8", "replace").strip()
        code = old[starts[row] : comment.start_byte]
        if not form.fullmatch(text):
            continue
        if grammar == "python":
            # Any line of a multi-line declaration: mypy confirms the first
            # (the assignment's error spans the value); another line is
            # reported too, since saying so costs a line and missing one
            # costs a failing build.
            node = enclosing_statement(row) if code.strip() else None
            if node is None or node.named_child_count != 1:
                continue
            target = node.named_children[0]
            name = target.child_by_field_name("left") if target.type == "assignment" else None
        else:
            if code.strip() or old_lines[row].strip() != text.encode("utf-8"):
                continue
            node = statement_at(_covered_row(old_lines, row, grammar, True), _TS_DECLARATIONS)
            declarators = [c for c in node.named_children if c.type == "variable_declarator"] if node else []
            name = declarators[0].child_by_field_name("name") if len(declarators) == 1 else None
        if name is None or name.type != "identifier" or name.text.decode("utf-8") not in names:
            continue
        tag, _i1, _i2, j1, j2 = opcode(row)
        if tag == "equal" or any(text.encode("utf-8") in line for line in new_lines[j1:j2]):
            continue
        if not _used_where_rewritten(name, node, row_of, opcode, old, starts, new_lines, opcodes):
            continue
        found.append((row + 1, text))
    return found


#: A Python type-checker directive anywhere in a text, so a file with none is
#: not parsed for :func:`cut_type_ignores`.
_PY_IGNORE = re.compile(r"#\s*(?:type|pyright):\s*ignore")


def cut_type_ignores(before: str, after: str, grammar: str) -> list[tuple[int, str]]:
    """``(line of before, text)`` of each Python type-checker directive that
    trailed a line of a statement the run kept but rewrote, and is not on what
    is left of it: the engine's boolean simplification deleted the line
    (``(<read>  # type: ignore\\n or legacy())`` served false is ``legacy()``)
    or rewrote it without the comment. mypy reads an ignore for an error
    spanning its line, so the error it silenced, if it is still there, now is
    not silenced.

    The statement is the one holding the directive (:func:`_statement`). It
    stayed when a statement of the same type, on the lines of ``after`` the
    diff pairs with its own, is its rewrite rather than another statement's:
    it keeps this one's first token or last two (:func:`_kept_ends`), keeps no
    fewer of its ends than of any other statement's of that type on the paired
    lines of ``before``, and is not one of those left whole. One deleted whole
    (a dead branch, a declaration the engine inlined) has no rewrite, and one
    left whole beside it (the kept branch) is another statement's."""
    form = _TYPE_CHECKER_FORMS.get(grammar)
    before, after = before.removeprefix(_BOM), after.removeprefix(_BOM)
    if grammar != "python" or form is None or before == after or _PY_IGNORE.search(before) is None:
        return []
    old = before.encode("utf-8")
    data = after.encode("utf-8")
    try:
        root = _parse(old, grammar)
        new_root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has no directives to judge
        return []
    old_lines = old.split(b"\n")
    new_lines = data.split(b"\n")
    starts = _line_starts(old)
    row_of = _row_finder(starts)
    new_row_of = _row_finder(_line_starts(data))
    opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()

    def statements(node: Node) -> list[Node]:
        found, stack = [], [node]
        while stack:
            current = stack.pop()
            if _statement(current):
                found.append(current)
            stack.extend(current.children)
        return found

    old_statements = statements(root)
    new_statements = statements(new_root)

    def tokens(node: Node) -> list[bytes]:
        return [text for _type, text in _code_tokens(node)]

    found: list[tuple[int, str]] = []
    for comment in _comments(root):
        row = row_of(comment.start_byte)
        text = old[comment.start_byte : comment.end_byte].decode("utf-8", "replace").strip()
        if not old[starts[row] : comment.start_byte].strip() or not form.fullmatch(text):
            continue
        statement = comment.parent
        while statement is not None and not _statement(statement):
            statement = statement.parent
        if statement is None:
            continue
        first, last = row_of(statement.start_byte), row_of(max(statement.end_byte - 1, statement.start_byte))
        paired = [o for o in opcodes if o[1] <= last and first < o[2] or o[1] == o[2] == first]
        if all(tag == "equal" for tag, *_ in paired):
            continue
        i1, i2 = min(o[1] for o in paired), max(o[2] for o in paired)
        j1, j2 = min(o[3] for o in paired), max(o[4] for o in paired)
        own = tokens(statement)
        rivals = [
            (s, tokens(s))
            for s in old_statements
            if s.type == statement.type and s != statement and i1 <= row_of(s.start_byte) < i2
        ]
        for rewrite in new_statements:
            if rewrite.type != statement.type or not j1 <= new_row_of(rewrite.start_byte) < j2:
                continue
            left = tokens(rewrite)
            head, tail = _kept_ends(own, left)
            if not (head or tail >= 2):
                continue
            if any(theirs == left or sum(_kept_ends(theirs, left)) > head + tail for _s, theirs in rivals):
                continue
            if text.encode("utf-8") not in rewrite.text:
                found.append((row + 1, text))
            break
    return found


def _statement(node: Node) -> bool:
    """Whether ``node`` is a Python statement, for :func:`cut_type_ignores`:
    what a ``block`` or the module holds, or an ``elif`` clause, whose
    condition goes with it when the fold turns it into ``else``."""
    if node.type == "elif_clause":
        return True
    parent = node.parent
    return parent is not None and parent.type in ("block", "module") and node.is_named and "comment" not in node.type


def _kept_ends(old: list[bytes], new: list[bytes]) -> tuple[int, int]:
    """How many tokens ``new`` keeps of ``old``'s start and of its end, not
    overlapping: a rewrite that replaced one piece of a statement keeps the
    rest on either side of it."""
    most = min(len(old), len(new))
    head = 0
    while head < most and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < most - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    return head, tail


#: Scopes nested inside a declaration's own, for :func:`_used_where_rewritten`:
#: one that binds the name again holds another variable.
_NESTED_SCOPES = _SCOPES | {
    "list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression",
    "class_definition", "class_declaration", "class",
}
#: Per node type, the fields whose identifier (or pattern) BINDS a name.
_BINDING_FIELDS: dict[str, tuple[str, ...]] = {
    "assignment": ("left",), "augmented_assignment": ("left",), "for_statement": ("left",),
    "for_in_clause": ("left",), "named_expression": ("name",), "default_parameter": ("name",),
    "typed_default_parameter": ("name",), "as_pattern": ("alias",),
    "variable_declarator": ("name",), "assignment_expression": ("left",),
    "augmented_assignment_expression": ("left",), "for_in_statement": ("left",),
    "required_parameter": ("pattern",), "optional_parameter": ("pattern",), "arrow_function": ("parameter",),
    "catch_clause": ("parameter",), "function_declaration": ("name",), "function_definition": ("name",),
    "class_declaration": ("name",), "class_definition": ("name",),
}
#: What may wrap a bound identifier between it and the binding field.
_PATTERNS = frozenset(
    {
        "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "expression_list", "tuple",
        "array_pattern", "object_pattern", "pair_pattern", "rest_pattern", "assignment_pattern", "as_pattern_target",
    }
)
_PARAMETER_LISTS = frozenset({"parameters", "lambda_parameters", "formal_parameters"})


def _binds(identifier: Node) -> bool:
    """Whether ``identifier`` is where a name is bound (assigned, declared, a
    parameter, a loop or comprehension target) rather than read."""
    if identifier.type == "shorthand_property_identifier_pattern":
        return True
    child, parent = identifier, identifier.parent
    while parent is not None and parent.type in _PATTERNS:
        child, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type in _PARAMETER_LISTS:
        return True
    if parent.type == "typed_parameter":
        return parent.named_child_count > 0 and parent.named_children[0] == child
    return any(parent.child_by_field_name(field) == child for field in _BINDING_FIELDS.get(parent.type, ()))


def _bound_in(node: Node, spelled: bytes) -> bool:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in ("identifier", "shorthand_property_identifier_pattern") and current.text == spelled:
            if _binds(current):
                return True
        stack.extend(current.children)
    return False


def _used_where_rewritten(
    name: Node, declaration: Node, row_of, opcode, old: bytes, starts, new_lines, opcodes
) -> bool:
    """Whether a read of the binding ``declaration`` made of ``name``, in its
    own scope (outside the declaration), is on a line the run rewrote rather
    than deleted: the line's opcode replaced it, or a line ``after`` rewrote
    holds it with that read spelled as a boolean literal (a line diff can pair
    blank lines across a deletion and call the rewritten line deleted).

    A read counts only when it can be that binding: a nested scope that binds
    the name again is skipped, and a scope that binds it anywhere else (a
    second assignment, a loop target) counts no read at all, since which
    binding a read sees would take flow analysis."""
    scope = declaration
    while scope.parent is not None and scope.type not in _SCOPES:
        scope = scope.parent
    spelled = name.text
    rewritten = {line.strip() for tag, _i1, _i2, j1, j2 in opcodes if tag != "equal" for line in new_lines[j1:j2]}
    reads: list[Node] = []
    stack = list(scope.children) if scope.type in _SCOPES else [scope]
    while stack:
        node = stack.pop()
        if node.start_byte >= declaration.start_byte and node.end_byte <= declaration.end_byte:
            continue
        if node.type in _NESTED_SCOPES and node != scope:
            if _bound_in(node, spelled):
                continue
        if node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            if node.text == spelled:
                if _binds(node):
                    return False
                reads.append(node)
            continue
        stack.extend(node.children)
    for node in reads:
        row = row_of(node.start_byte)
        if opcode(row)[0] == "replace":
            return True
        end = starts[row + 1] - 1 if row + 1 < len(starts) else len(old)
        head, tail = old[starts[row] : node.start_byte], old[node.end_byte : end]
        if any((head + literal + tail).strip() in rewritten for literal in (b"True", b"False", b"true", b"false")):
            return True
    return False


# --- Comments that describe only the removed branch, on code the run changed -
#
# The one place a comment that does not name a removed name is DELETED for
# what it says. Never rewritten: a comment goes whole or stays as it is.

#: The rows of a comment this run deleted because every sentence of it
#: described the branch it removed.
DELETED_REMOVED_BRANCH_KIND = "deleted removed-branch comment"

#: Punctuation that starts a second clause, a list or an aside.
_CLAUSE_BREAK = re.compile(r"[,;:()\[\]{}—–/]|\s-\s|--")
#: Words that bring in a second condition, a contrast or a consequence: the
#: sentence then says something that may still hold.
_OTHER_CONDITION = re.compile(
    r"\b(?:and|or|nor|but|unless|until|before|after|once|except|otherwise|else|instead|also|both"
    r"|either|whether|whereas|plus|then|so|because|since|though|although|still|even)\b",
    re.IGNORECASE,
)
#: Negation, which a state phrase's two in-between words can hide ("the flag
#: isn't off", "if the flag can't be confirmed").
_NEGATION = re.compile(r"\b(?:not|never|no|none|nothing)\b|n['’]t\b", re.IGNORECASE)
#: A negation in front of the clause holding the state phrase ("Shown, not
#: while the flag is off"). One elsewhere ("Nothing is sent while the flag is
#: off") is part of what the removed branch did, and does not turn it round.
_NEGATED_CLAUSE = re.compile(r"(?:\b(?:not|never)|n['\u2019]t)\s+(?:\w+\s+){0,2}$", re.IGNORECASE)
#: What may stand in front of a state phrase that opens its sentence ("While
#: the flag is off, …"): then one separator may follow the phrase.
_SUBORDINATORS = frozenset("while when whenever if with the a this".split())
_LEAD_SEPARATOR = re.compile(r"^\s*(?:[,:—–]|-{1,2})")
#: A name in the code under a comment that could be another flag's read: the
#: comment's "the flag" may be about that one.
_FLAGGISH = re.compile(r"flag|gate|toggle|feature", re.IGNORECASE)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def wholly_removed(
    text: str, flag_key: str, treatment: bool, other_keys: Iterable[str] = ()
) -> bool:
    """Whether every sentence of ``text`` (a comment's words) describes the
    flag in the state whose branch a removal serving ``treatment`` deletes,
    and nothing else.

    A sentence qualifies when :func:`describes_removed` holds for it, it does
    not also describe the kept state or name another flag key, and the rest of
    it is one plain clause: no second condition, contrast or consequence
    (:data:`_OTHER_CONDITION`), no list, aside or second clause
    (:data:`_CLAUSE_BREAK`; one separator is allowed after a state phrase that
    opens the sentence, "While the flag is off, …"), and no negation of the
    state or of the clause holding it, which would turn the state around. "Hidden while the flag is off." qualifies;
    "Don't poll while the flag is off or the list is empty." does not, since
    "the list is empty" still holds. Narrow on purpose: a comment that fails
    is only reported.
    """
    untreated = "false" if treatment else "true"
    pattern = _removed_state_pattern(flag_key, untreated)
    state = re.compile(rf"\b(?:{_STATES[untreated]})\b", re.IGNORECASE)
    others = [
        re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(key)}(?![A-Za-z0-9_-])")
        for key in other_keys
        if key != flag_key
    ]
    sentences = _sentences(text)
    if not sentences:
        return False
    for sentence in sentences:
        body = re.sub(r"[\s.!?\"'`*_]+$", "", sentence)
        if not describes_removed(body, flag_key, treatment) or describes_kept(body, flag_key, treatment):
            return False
        if any(other.search(body) for other in others):
            return False
        match = pattern.search(body)
        if match is None or _NEGATION.search(state.sub(" ", match.group(0))):
            return False
        prefix, suffix = body[: match.start()], body[match.end() :]
        if all(word.lower() in _SUBORDINATORS for word in _WORD.findall(prefix)):
            suffix = _LEAD_SEPARATOR.sub(" ", suffix, count=1)
        rest = f"{prefix} {suffix}"
        if _CLAUSE_BREAK.search(rest) or _OTHER_CONDITION.search(rest) or _NEGATED_CLAUSE.search(prefix):
            return False
    return True


def _after_to_before(before: str, after: str) -> dict[int, int]:
    """0-based rows of ``after`` to their rows in ``before``: a row the run
    left as it was to itself, a row it rewrote to the row it replaced (the
    last one, past the end of a shorter block)."""
    matcher = difflib.SequenceMatcher(None, before.split("\n"), after.split("\n"), autojunk=False)
    rows: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("equal", "replace"):
            rows.update({j1 + k: min(i1 + k, i2 - 1) for k in range(j2 - j1)})
    return rows


def _flaggish_code(root: Node, data: bytes, start: int, end: int, others: list[re.Pattern[bytes]]) -> bool:
    """Whether the code between byte ``start`` and ``end`` holds a name that
    could read another flag, or a string naming another flag key."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.end_byte <= start or node.start_byte >= end or "comment" in node.type:
            continue
        if node.child_count == 0:
            text = data[node.start_byte : node.end_byte]
            if _FLAGGISH.search(text.decode("utf-8", "replace")) or any(o.search(text) for o in others):
                return True
            continue
        stack.extend(node.children)
    return False



#: Declarations a plain comment directly above documents: Go's doc comments,
#: YARD, Python, Kotlin and Swift write them with the ordinary marker, and a
#: linter that requires one (revive ``exported``, RuboCop
#: ``Style/Documentation``) rejects the declaration once it goes.
_DOCUMENTED = frozenset({
    "function_declaration", "generator_function_declaration", "function_definition",
    "method_declaration", "method_definition", "method", "singleton_method",
    "class", "class_declaration", "class_definition", "abstract_class_declaration",
    "module", "interface_declaration", "struct_declaration", "enum_declaration",
    "type_declaration", "type_alias_declaration", "protocol_declaration",
    "object_declaration", "trait_declaration", "record_declaration",
    "constructor_declaration", "decorated_definition",
    "event_declaration", "delegate_declaration",
    "public_field_definition", "function_signature", "abstract_method_signature",
})
#: Declarations of a value, documented only outside a function body (a
#: package-level ``var``, a module's ``export const``, a member); a local is
#: not (Kotlin and Swift spell a local ``val``/``let`` with the same node).
_DOCUMENTED_VALUES = frozenset({
    "var_declaration", "const_declaration", "lexical_declaration", "variable_declaration",
    "property_declaration", "field_declaration",
})
#: Words in the type of a node that is a function body or holds one.
_FUNCTION_LIKE = ("function", "method", "lambda", "arrow", "constructor", "closure", "func_literal", "accessor")


def _next_code_row(data: bytes, starts: list[int], ends: list[int], row: int, step: int) -> int | None:
    """The first non-blank row from ``row`` on, walking by ``step``."""
    while 0 <= row < len(starts):
        if data[starts[row] : ends[row]].strip():
            return row
        row += step
    return None


def _documents_declaration(root: Node, data: bytes, starts: list[int], ends: list[int], last: int) -> bool:
    """Whether the next code below a comment ending on row ``last`` is a
    declaration the comment documents (see :data:`_DOCUMENTED`)."""
    row = _next_code_row(data, starts, ends, last + 1, 1)
    if row is None:
        return False
    line = data[starts[row] : ends[row]]
    offset = starts[row] + len(line) - len(line.lstrip())
    node = root.descendant_for_byte_range(offset, offset)
    chain = []
    while node is not None and node.parent is not None and node.start_byte == offset:
        chain.append(node)
        # What an ``export`` (or a decorator) wraps starts after it.
        declared = node.child_by_field_name("declaration")
        if declared is not None:
            chain.append(declared)
        node = node.parent
    for node in chain:
        if node.type in _DOCUMENTED:
            return True
        if node.type in _DOCUMENTED_VALUES:
            ancestor = node.parent
            while ancestor is not None and not any(w in ancestor.type for w in _FUNCTION_LIKE):
                ancestor = ancestor.parent
            if ancestor is None:
                return True
    return False


#: A line that closes a Ruby block, or continues it with another clause.
_RUBY_CLOSER = re.compile(rb"(?:end|else|elsif|rescue|ensure|when|in)(?![A-Za-z0-9_?!])|\}")


#: Containers that are values, not blocks: emptied, ``{}`` or ``[]`` is fine.
_VALUE_CONTAINERS = ("object", "array", "dictionary", "initializer", "literal", "map", "list", "hash", "argument", "parameter", "pair")


def _fills_block(
    data: bytes, starts: list[int], ends: list[int], first: int, last: int, grammar: str, container: str = ""
) -> bool:
    """Whether the comment on rows ``first`` to ``last`` is all that stands
    in its block: the code above opens the block and the code below closes
    it. Deleting it would leave an empty block (``if (x) {}``, an empty
    ``catch``), which ESLint ``no-empty`` and staticcheck reject; with the
    comment in it they do not. ``container`` is the type of the node holding
    the comment: an object, array or argument list is a value, and empty is
    fine there."""
    if any(word in container for word in _VALUE_CONTAINERS):
        return False
    above = _next_code_row(data, starts, ends, first - 1, -1)
    below = _next_code_row(data, starts, ends, last + 1, 1)
    opener = data[starts[above] : ends[above]].rstrip() if above is not None else b""
    closer = data[starts[below] : ends[below]].lstrip() if below is not None else b""
    if grammar == "python":
        indent = _indent(data[starts[first] : ends[first]])
        return opener.endswith(b":") and (below is None or _indent(data[starts[below] : ends[below]]) < indent)
    if grammar == "ruby":
        return (_opens_block(opener, grammar) or opener.endswith((b"{", b"|"))) and _RUBY_CLOSER.match(closer) is not None
    return opener.endswith(b"{") and closer.startswith(b"}")


def removed_branch_comments(
    before: str,
    after: str,
    grammar: str,
    flag_key: str,
    treatment: bool,
    skip: frozenset[int] = frozenset(),
    other_keys: Iterable[str] = (),
) -> list[tuple[Removal, int]]:
    """The comments of ``after`` to delete because every sentence of them
    describes the branch the run removed (see :func:`wholly_removed`), each
    with its 1-based line in ``before`` (``0`` when it has none there).

    Only a comment ON code the run changed: a comment after code on a line
    the run wrote, or an own-line comment directly above a line the run wrote
    or above where it deleted lines. Never a doc comment (it documents a
    declaration that survives, and some builds require one), a plain comment
    directly above a declaration (Go, Ruby, Python, Kotlin and Swift write
    doc comments that way), one that is all that would be left in its block
    (an empty block fails lint), a tool directive, a comment whose code below could read another flag (its "the
    flag" may be that one), or a comment holding a 1-based line of ``after``
    in ``skip``. A comment is deleted whole or not at all.
    """
    if before == after:
        return []
    data = after.encode("utf-8")
    try:
        root = _parse(data, grammar)
    except Exception:  # noqa: BLE001 - an unparsable file has nothing deleted
        return []
    others = [
        re.compile(rb"(?<![A-Za-z0-9_-])" + re.escape(key.encode()) + rb"(?![A-Za-z0-9_-])")
        for key in other_keys
        if key != flag_key
    ]
    written, below_deletion = _changed_rows(before, after)
    starts = _line_starts(data)
    ends = [*(s for s in starts[1:]), len(data)]
    row_of = _row_finder(starts)
    to_before = _after_to_before(before, after)
    found: list[tuple[Removal, int]] = []
    for group in _comment_groups(data, root, row_of):
        first, last = row_of(group[0].start_byte), row_of(group[-1].end_byte)
        rows = range(first, last + 1)
        if any(r + 1 in skip for r in rows):
            continue
        if any(node.text.lstrip().startswith(_DOC_MARKERS) for node in group):
            continue
        own_line = not data[starts[first] : group[0].start_byte].strip()
        tail = data[group[-1].end_byte : ends[last]]
        if tail.strip():
            continue
        if own_line:
            if any(r in written for r in rows) or not (last + 1 in written or last + 1 in below_deletion):
                continue
        elif len(group) != 1 or first != last or first not in written:
            continue
        texts, joined, _offsets = _group_texts(data, starts, ends, group, first, last)
        if any(
            is_directive_line(text.encode("utf-8"), _content(text.encode("utf-8")).decode("utf-8", "replace"))
            for text in texts
        ):
            continue
        if not wholly_removed(joined, flag_key, treatment, other_keys):
            continue
        if own_line and (
            _documents_declaration(root, data, starts, ends, last)
            or _fills_block(data, starts, ends, first, last, grammar, group[0].parent.type if group[0].parent else "")
        ):
            continue
        if own_line:
            # The code the comment sits on: down to a blank line or the end
            # of its block.
            indent = _indent(data[starts[first] : ends[first]])
            row = last + 1
            while row < len(starts):
                line = data[starts[row] : ends[row]]
                if not line.strip() or (row > last + 1 and _indent(line) < indent):
                    break
                row += 1
            begin = starts[last + 1] if last + 1 < len(starts) else len(data)
            code = (begin, ends[row - 1] if row > last + 1 else begin)
        else:
            code = (starts[first], group[0].start_byte)
        if _flaggish_code(root, data, *code, others):
            continue
        if own_line:
            removal = _whole_lines(list(rows), data, starts, ends)
        else:
            node = group[0]
            end = node.end_byte - (1 if data[node.end_byte - 1 : node.end_byte] == b"\r" else 0)
            start = node.start_byte
            while start > starts[first] and data[start - 1 : start] in (b" ", b"\t"):
                start -= 1
            removal = Removal(start, end, first + 1, (), node.text.decode("utf-8", "replace").strip())
        origin = to_before.get(first)
        found.append((removal, origin + 1 if origin is not None else 0))
    return found


def remove_removed_branch(after: str, grammar: str, removals: list[Removal]) -> str | None:
    """``after`` without ``removals``, or ``None`` when that would change a
    code token."""
    if not removals:
        return after
    data = after.encode("utf-8")
    cut = _cut(data, _parse(data, grammar), removals, grammar)
    return cut.decode("utf-8") if cut is not None else None
