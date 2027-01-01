"""What a Ruby or ERB removal leaves for a person, reported and never edited.

* A condition a literal operand now decides (``x && false``, ``x || true``)
  that the engine keeps because ``x`` is a method call: folding it would drop
  the call, and the branch it guards stays in the file, dead.
* Specs that rely on Flipper's unset answer. Flipper answers ``false`` for a
  feature a test never enabled, so when ``true`` is the kept value those specs
  now run the other branch. Which specs reach a read cannot be told from the
  code, so the pull request says so, and names the leftover tests whose titles
  say the flag is off.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Iterable

from tree_sitter import Node

from flag_cleanup import mock_stubs, source_index, syntax, ts_tests

#: ``bindings`` kinds. A constant condition's text is the expression; the
#: unset-default row names a file that read the flag through Flipper; a titled
#: test's text is its title.
CONSTANT_CONDITION = "constant condition"
UNSET_DEFAULT = "flipper unset default"
TITLED_OFF_TEST = "test titled for the removed state"
#: A ``before`` pin of the removed value left in a spec, and a test under one.
LEFT_PIN = "removed-value pin left in place"
RED_TEST = "test still running the removed value"
RED_TESTS = "tests still running the removed value"
#: A definition that may make a test under a name put together at run time.
UNREAD_TEST = "may be a test that runs with the removed value"
#: What :func:`left_pin_rows` reports.
LEFT_PINS = (LEFT_PIN, RED_TEST, RED_TESTS, UNREAD_TEST)

_SPEC_NAME = re.compile(r"(?:_spec|_test)\.rb$")


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _decided(node: Node) -> bool | None:
    """The value a literal operand gives ``node``, whatever the other is."""
    found: dict[int, bool | None] = {}
    stack = [(node, False)]
    while stack:
        current, seen = stack.pop()
        if current.type in ("true", "false"):
            found[current.id] = current.type == "true"
            continue
        if current.type == "parenthesized_statements" and current.named_child_count == 1:
            sides = [current.named_children[0]]
            absorbing = None
        elif current.type == "binary":
            operator = current.child_by_field_name("operator")
            absorbing = {"&&": False, "and": False, "||": True, "or": True}.get(operator.type if operator else "")
            if absorbing is None:
                continue
            sides = [s for s in (current.child_by_field_name("left"), current.child_by_field_name("right")) if s]
        else:
            continue
        if not seen:
            stack.append((current, True))
            stack.extend((side, False) for side in sides)
        elif current.type == "binary":
            found[current.id] = absorbing if any(found.get(s.id) == absorbing for s in sides) else None
        else:
            found[current.id] = found.get(sides[0].id)
    return found.get(node.id)


def _tested(node: Node) -> bool:
    """Whether only the truth of ``node`` is read, as a condition."""
    while node.parent is not None:
        parent = node.parent
        condition = parent.child_by_field_name("condition")
        if condition is not None and condition.id == node.id:
            return True
        operator = parent.child_by_field_name("operator")
        passes = parent.type == "parenthesized_statements" or (
            parent.type in ("binary", "unary")
            and operator is not None
            and operator.type in ("&&", "and", "||", "or", "!", "not")
        )
        if not passes:
            return False
        node = parent
    return False


def _decided_conditions(source: str, language: str) -> Counter[str]:
    """``x && false`` anywhere (it is always falsy), ``x || true`` only where
    it is a condition: as a value it is ``x`` itself when ``x`` is truthy."""
    code = syntax._code_view(source, "erb") if language == "erb" else source
    found: Counter[str] = Counter()
    stack = [syntax._parse(code, "ruby")]
    while stack:
        node = stack.pop()
        if node.type == "binary":
            value = _decided(node)
            if value is False or (value is True and _tested(node)):
                found[" ".join(node.text.decode("utf-8").split())] += 1
                continue  # the outermost says it
        stack.extend(reversed(node.children))
    return found


#: A title word that makes "off" not the state the test runs in.
_RUBY_TITLE_HEDGE = re.compile(r"\b(?:unless|until|except|and|or|even|regardless|whether|either|irrespective)\b", re.IGNORECASE)
_RUBY_OFF = r"(?:off|disabled|turned[\s_-]+off|not[\s_-]+enabled)"
_RUBY_FLAG_NOUN = r"(?:feature[\s_-]+flag|flag|feature|toggle)"
#: The off phrase ends its clause: "the new ui disabled button" is a button.
_RUBY_CLAUSE_END = r"(?=\s*(?:$|[,;:.)]))"


def ruby_off_title_patterns(flag_key: str, generic: bool = True) -> list[re.Pattern[str]]:
    """Titles saying the test runs with the flag off: by its key, or (with
    ``generic``) as "the flag" or "the feature". A key of one plain word is a
    noun a title may use for anything, so it needs a flag noun beside it."""
    words = ts_tests._key_words(flag_key)
    found: list[str] = []
    if words:
        key = r"(?<![\w-])" + r"[\s_-]*".join(map(re.escape, words)) + r"(?![\w-])"
        noun = rf"[\s_-]+{_RUBY_FLAG_NOUN}\b"
        if len(words) > 1:
            noun = rf"(?:{noun})?"
            found.append(rf"\bwithout\s+(?:the\s+)?{key}(?:\s+{_RUBY_FLAG_NOUN})?")
        else:
            found.append(rf"\bwithout\s+(?:the\s+)?{key}{noun}")
        found.append(rf"{key}{noun}\s+(?:(?:is|being)\s+)?{_RUBY_OFF}\b")
    if generic:
        found.append(rf"\b(?:the|this)\s+(?:feature[\s_-]+flag|flag|feature)\s+(?:(?:is|being)\s+)?{_RUBY_OFF}\b")
        found.append(r"\bwithout\s+the\s+(?:feature[\s_-]+)?flag\b")
    return [re.compile(p + _RUBY_CLAUSE_END, re.IGNORECASE) for p in found]


def ruby_off_title(title: str, patterns: list[re.Pattern[str]]) -> bool:
    return not _RUBY_TITLE_HEDGE.search(title) and any(p.search(title) for p in patterns)


def left_pin_rows(
    originals: dict[str, str], current: dict[str, str], repo_dir: str, flag_key: str, treatment: bool,
    accessors: tuple[str, ...], spellings: tuple[str, ...], refused: dict[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """Rows naming the hook pins the run left in a spec, and the tests under
    them that run the removed value (:func:`mock_stubs.ruby_left_pins`). Into ``refused`` goes, by
    path, why a test the file makes at run time refuses the flag."""
    rows: list[tuple[str, str, str]] = []
    before = {os.path.realpath(path): text for path, text in originals.items()}
    after = {os.path.realpath(path): text for path, text in current.items()}
    for spec in source_index.files(repo_dir, {".rb"}):
        if not _SPEC_NAME.search(spec.path.name):
            continue
        path = os.path.realpath(spec.path)
        try:
            text = before[path] if path in before else spec.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not any(spelling in text for spelling in (flag_key, *spellings)):
            continue
        pins, tests, groups = mock_stubs.ruby_left_pins(
            text, flag_key, treatment, accessors, spellings, after.get(path, text)
        )
        relative = os.path.relpath(spec.path, repo_dir)
        rows += [(relative, LEFT_PIN, pin) for pin in pins]
        rows += [(relative, RED_TEST, test) for test in tests]
        rows += [(relative, RED_TESTS, group) for group in groups]
        reason, unread = mock_stubs.ruby_run_time_tests(text, after.get(path, text), flag_key, treatment, accessors, spellings)
        if reason is not None and refused is not None:
            refused[str(spec.path)] = reason
        rows += [(relative, UNREAD_TEST, one) for one in unread]
    return rows


def constant_conditions(before: str, after: str, language: str) -> list[str]:
    """The conditions ``after`` holds, more than ``before`` did, that a literal
    operand decides."""
    return sorted((_decided_conditions(after, language) - _decided_conditions(before, language)).elements())


def unset_default_rows(
    originals: dict[str, str], current: dict[str, str], repo_dir: str, flag_key: str, spellings: Iterable[str]
) -> list[tuple[str, str, str]]:
    """Rows for a run keeping ``true``, when a changed file of the application
    read the flag through Flipper and the checkout has specs. ``originals`` is
    each changed file's text as the customer had it, ``current`` as the run
    leaves it."""
    key = mock_stubs._ruby_key(flag_key, spellings)
    read = re.compile(rf"\bFlipper\s*(?:\.\s*enabled\?\s*\(?\s*{key}|\[\s*{key}\s*\]\s*\.\s*enabled\?)")
    readers = sorted(
        os.path.relpath(path, repo_dir)
        for path, text in originals.items()
        if not _SPEC_NAME.search(path) and read.search(text)
    )
    if not readers:
        return []
    specs = [f for f in source_index.files(repo_dir, {".rb"}) if _SPEC_NAME.search(f.path.name)]
    if not specs:
        return []
    rows = [(readers[0], UNSET_DEFAULT, readers[0])]
    patterns = ruby_off_title_patterns(flag_key)
    before = {os.path.realpath(path): text for path, text in originals.items()}
    after = {os.path.realpath(path): text for path, text in current.items()}
    for spec in specs:
        path = os.path.realpath(spec.path)
        try:
            text = after[path] if path in after else spec.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if flag_key not in before.get(path, text):
            continue
        data = text.encode("utf-8")
        for node in _walk(syntax._parse(text, "ruby")):
            title = mock_stubs._ruby_test(node, data) if node.type in ("call", "method") else None
            if title is None:
                continue
            words = title.replace("_", " ") if node.type == "method" else title
            if ruby_off_title(title, patterns) or ruby_off_title(words, patterns):
                rows.append((os.path.relpath(spec.path, repo_dir), TITLED_OFF_TEST, title))
    return rows
