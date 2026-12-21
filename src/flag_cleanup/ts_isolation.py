"""Whether a TEST FILE runs in a module registry of its own, so that another test file's mock,
spy or write cannot reach it. Those uses are set aside exactly when the file holding the test is
isolated.

Nothing about a test runner is inferred. Jest, vitest, mocha, bun and the rest can each run test
files without a registry of their own (a ``runner`` option, ``isolate``, ``singleFork``,
``--no-threads``, ``node --test`` flags, a command only the CI workflow runs, a runner behind a
meta-package or a configuration at any name), and none of that can be ruled out by reading the
checkout. So a test file is isolated only when:

1. the customer declared ``isolated-test-mocks`` (every file), or
2. the customer named the file in ``isolated-test-files`` (a path glob relative to the repository
   root; only the files it matches).

Anything else keeps the test and lists it.

The caller adds: a test file any other file imports runs in the importer's registry and is never
exempt. Neither is a test file that any other file of the checkout (any extension,
configuration included; ``node_modules`` and ``.git`` apart) names by path or file name, since
a configuration that names a file can make it a setup file of the others. A file that cannot be read
makes every test file non-exempt.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import Iterable, Iterator
from contextvars import ContextVar

class _Unsupported(Exception):
    pass


_NOT_DOT = r"(?!\.)"
_LITERAL = re.compile(r"[A-Za-z0-9._@+\-]+")


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """The regular expression of ``pattern`` over a ``/``-separated path. The grammar is closed:
    literal characters ``[A-Za-z0-9._@+-]`` and ``/``; ``*`` and ``?`` inside a segment; ``**`` as a
    whole segment; ``{a,b}`` of non-empty literal alternatives. A wildcard never matches ``/`` or a
    leading ``.`` unless the glob's own segment starts with ``.``. Anything else raises."""
    if pattern.startswith("./"):
        pattern = pattern[2:]
    if not pattern or pattern.startswith(("/", "!")):
        raise _Unsupported(pattern)
    segments = pattern.split("/")
    out: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment in ("", ".", ".."):
            raise _Unsupported(pattern)
        if segment == "**":
            out.append("(?:" + _NOT_DOT + "[^/]+/)*" + (_NOT_DOT + "[^/]+" if last else ""))
            continue
        out.append(_segment(segment, pattern) + ("" if last else "/"))
    return re.compile("".join(out))


def _segment(segment: str, pattern: str) -> str:
    if "**" in segment:
        raise _Unsupported(pattern)
    out: list[str] = []
    i, n = 0, len(segment)
    while i < n:
        ch = segment[i]
        if ch in "*?":
            out.append((_NOT_DOT if i == 0 else "") + ("[^/]*" if ch == "*" else "[^/]"))
            i += 1
        elif ch == "{":
            close = segment.find("}", i + 1)
            if close < 0:
                raise _Unsupported(pattern)
            alternatives = segment[i + 1 : close].split(",")
            if len(alternatives) < 2 or not all(_LITERAL.fullmatch(a) for a in alternatives) or any(".." in a for a in alternatives):
                raise _Unsupported(pattern)
            dotted = [a.startswith(".") for a in alternatives]
            if i == 0 and any(dotted) and not all(dotted):
                raise _Unsupported(pattern)
            out.append("(?:" + "|".join(re.escape(a) for a in alternatives) + ")")
            i = close + 1
        elif _LITERAL.fullmatch(ch):
            out.append(re.escape(ch))
            i += 1
        else:
            raise _Unsupported(pattern)
    return "".join(out)


def _closing(pattern: str, start: int, opener: str, closer: str) -> int:
    depth = 0
    for index in range(start, len(pattern)):
        if pattern[index] == opener:
            depth += 1
        elif pattern[index] == closer:
            depth -= 1
            if depth == 0:
                return index
    raise _Unsupported(pattern)


def _split_top(body: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for ch in body:
        if ch in "{(":
            depth += 1
        elif ch in "})":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current)
    return parts


def _expansions(pattern: str) -> list[str]:
    """The patterns ``pattern`` stands for once its (unnested) ``{a,b}`` sets are spelled out."""
    open_at = pattern.find("{")
    if open_at < 0:
        return [pattern]
    close = pattern.find("}", open_at)
    if close < 0:
        raise _Unsupported(pattern)
    out: list[str] = []
    for alternative in pattern[open_at + 1 : close].split(","):
        out.extend(_expansions(pattern[:open_at] + alternative + pattern[close + 1 :]))
        if len(out) > 512:
            raise _Unsupported(pattern)
    return out


_DECLARED: ContextVar[tuple[str, ...]] = ContextVar("isolated_test_files", default=())


def pattern_problem(entry: str) -> str | None:
    """Why ``entry`` cannot be an ``isolated-test-files`` glob, or ``None``. A glob is relative to
    the repository root, can name no path outside it (no ``..`` segment, also after its ``{a,b}``
    sets are spelled out) and uses only the glob subset this module understands."""
    if not entry or entry.startswith(("/", "!")) or ".." in entry.split("/") or "\\" in entry:
        return "must be a path glob relative to the repository root"
    try:
        for spelled in _expansions(entry):
            if ".." in spelled.split("/") or spelled.startswith("/"):
                return "must be a path glob relative to the repository root"
        _glob_regex(entry)
    except (_Unsupported, re.error):
        return (
            "uses glob syntax outside literal characters (letters, digits, `._@+-`), `*`, `?`, `**` as a whole "
            "path segment and `{a,b}` of non-empty literal alternatives"
        )
    return None


def split_patterns(value: str) -> list[str]:
    """The entries of an ``isolated-test-files`` value: one per line or comma-separated, a comma
    inside ``{}`` or ``()`` belonging to its glob."""
    entries: list[str] = []
    for line in value.splitlines():
        entries.extend(part.strip() for part in _split_top(line) if part.strip())
    return entries


@contextlib.contextmanager
def declaring(patterns: Iterable[str]) -> Iterator[None]:
    """The run's ``isolated-test-files`` input: globs of the test files the customer declares run
    in a module registry of their own."""
    token = _DECLARED.set(tuple(patterns))
    try:
        yield
    finally:
        _DECLARED.reset(token)


_INDEPENDENT: ContextVar[tuple[str, ...]] = ContextVar("independent_test_files", default=())


@contextlib.contextmanager
def declaring_independent(patterns: Iterable[str]) -> Iterator[None]:
    """The run's ``independent-test-files`` input: globs (the grammar of ``isolated-test-files``)
    of the test files whose tests the customer declares each pass whatever other tests of the file
    ran before them, and leave no stored snapshot behind when removed."""
    token = _INDEPENDENT.set(tuple(patterns))
    try:
        yield
    finally:
        _INDEPENDENT.reset(token)


def independent(path: str, repo_dir: str) -> bool:
    """Whether the customer named the test file ``path`` in ``independent-test-files``: a glob,
    relative to the checkout root of ``repo_dir``, matches it. A path outside the checkout never
    matches, and neither does a file with stored snapshots at the runner's default place
    (``__snapshots__/<file>.snap`` beside it): removing one of its tests could leave a snapshot
    obsolete, which fails a CI run (a snapshot stored elsewhere is the declaration's promise)."""
    patterns = [p for p in _INDEPENDENT.get() if pattern_problem(p) is None]
    if not patterns:
        return False
    here = os.path.realpath(path)
    if os.path.lexists(os.path.join(os.path.dirname(here), "__snapshots__", os.path.basename(here) + ".snap")):
        return False
    from flag_cleanup import source_index

    base = os.path.realpath(source_index.checkout_root(repo_dir))
    relative = os.path.relpath(os.path.realpath(path), base).replace(os.sep, "/")
    if relative == ".." or relative.startswith("../"):
        return False
    return any(_glob_regex(pattern).fullmatch(relative) for pattern in patterns)


class Isolation:
    """The verdict of :func:`read` for one checkout."""

    def __init__(self, everywhere: bool = False) -> None:
        self.everywhere = everywhere  # declared isolated-test-mocks
        self.reasons: list[str] = []  # why a declared file is not known to be isolated
        self.base = ""  # the checkout root the declared globs are relative to
        self.declared: list[re.Pattern[str]] = []  # ``isolated-test-files``, compiled
        self.named: set[str] = set()  # listed files another file of the checkout names
        self.opaque = False  # a file of the checkout could not be read

    def declares(self, path: str) -> bool:
        """Whether the customer named the test file ``path`` in ``isolated-test-files``."""
        if not self.declared or not self.base:
            return False
        relative = os.path.relpath(os.path.realpath(path), self.base).replace(os.sep, "/")
        if relative == ".." or relative.startswith("../"):
            return False
        return any(pattern.fullmatch(relative) for pattern in self.declared)

    def of(self, path: str) -> bool:
        """Whether the test file ``path`` has a module registry of its own."""
        return self.everywhere or self.declares(path)

    def not_exempt(self, real: str) -> bool:
        """A test file another file of the checkout names may be a setup file of the others, whatever
        it holds."""
        return self.opaque or os.path.realpath(real) in self.named


_SKIPPED_DIRS = frozenset({"node_modules", ".git"})
_TOKEN = re.compile(rb"[A-Za-z0-9_.@$\-]+")
_CODE_EXTENSION = re.compile(r"\.[cm]?[jt]sx?$")


_CHUNK = 1 << 20
_LONGEST_NAME = 4096


def _tokens(handle) -> Iterator[bytes]:
    """The identifier-like runs of a file, read in chunks; a run cut by a chunk boundary is joined."""
    carry = b""
    while True:
        chunk = handle.read(_CHUNK)
        data = carry + chunk
        if not chunk:
            yield from _TOKEN.findall(data)
            return
        cut = len(data)
        while cut > 0 and _TOKEN.fullmatch(data[cut - 1 : cut]):
            cut -= 1
        carry = data[cut:][-_LONGEST_NAME:]
        yield from _TOKEN.findall(data[:cut])


def _scan(listed: list[str], base: str, result: Isolation) -> None:
    """Mark every listed file that another file of the checkout names, by its path or file name
    (with or without its extension, as a module specifier would write it). Only regular files
    are read: a pipe, socket or device is skipped."""
    by_stem: dict[bytes, list[str]] = {}
    for real in listed:
        stem = _CODE_EXTENSION.sub("", os.path.basename(real)).encode("utf-8")
        by_stem.setdefault(stem, []).append(real)
    for directory, subdirectories, files in os.walk(base):
        subdirectories[:] = [d for d in subdirectories if d not in _SKIPPED_DIRS]
        for name in files:
            full = os.path.join(directory, name)
            try:
                if not stat.S_ISREG(os.lstat(full).st_mode):
                    continue
                handle = open(full, "rb")
            except OSError:
                result.opaque = True
                result.reasons.append(
                    f"{os.path.relpath(full, base)} cannot be read, so no test file is known to be set up by no other file"
                )
                return
            real = os.path.realpath(full)
            with handle:
                try:
                    for token in set(_tokens(handle)):
                        for key in (token, token.rsplit(b".", 1)[0]):
                            for path in by_stem.get(key, ()):
                                if path != real:
                                    result.named.add(path)
                except OSError:
                    result.opaque = True
                    result.reasons.append(
                        f"{os.path.relpath(full, base)} cannot be read, so no test file is known to be set up by no other file"
                    )
                    return


def read(listed: list[str], base: str) -> Isolation:
    """The isolation of the checkout's test files, with the reasons for a refusal attached."""
    from flag_cleanup import ts_key_mocks

    result = Isolation(everywhere=bool(ts_key_mocks._declared_isolated))
    result.base = os.path.realpath(base)
    result.declared = [_glob_regex(entry) for entry in _DECLARED.get() if pattern_problem(entry) is None]
    if result.everywhere or result.declared:
        _scan([os.path.realpath(p) for p in listed], result.base, result)
    else:
        result.reasons.append(
            "test isolation is never inferred, so only files named in isolated-test-files (or isolated-test-mocks) are known to be isolated"
        )
    return result
