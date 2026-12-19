"""A test that replaces the module declaring a TypeScript/JavaScript key constant.

``vi.mock("./keys", () => ({ K: "other" }))`` hands every read of ``K`` under
that test another value, so a read the run folds as this flag's is not the
read the test exercises: after the removal the test may run another path.
The flag is removed anyway and every such mock is listed for review
(:data:`KEY_MODULE_MOCK` rows, one per mocking file and mocked module); the
mock itself is left as it is, even when its factory names the removed member.

A module mock counts when it can change the module's exports: a factory or
object (``vi.mock``/``vi.doMock``/``jest.mock``/``jest.doMock``/
``jest.unstable_mockModule`` with a second argument, ``jest.setMock``), or a
mock with none that loads a manual mock (a ``__mocks__`` file beside the
module). An automock keeps a string export's value. The module is the one
declaring a key constant of the run, or any module re-exporting from one
(``export … from``, ``export *``), to a fixed point; a specifier the resolver
cannot read counts when its last segment names one of them, and one that is
not a literal always counts.

Under ``isolated-test-mocks`` (:func:`isolating`) the customer declares that
each test file runs in a module registry of its own and that no setup file
loads application code under a test's mocks. A mock then counts only when its
file may act on a read: :func:`ts_driven_clients.confined` sets aside a test
file, named as one, that nothing loads, outside every ``__mocks__`` directory
and every setup file's closure, whose loads (followed statically, an
unresolvable one reaching everything) reach no file holding a read of the
run's key constants, while no setup file's loads do either. Such a mock is
not listed; everything else is.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys, cross_file_ts, mock_stubs, ts_scope, ts_syntax

KEY_MODULE_MOCK = mock_stubs.KEY_MODULE_MOCK

#: The calls that replace a module, by how they are spelled.
MOCK_CALLS = frozenset(
    {"vi.mock", "vi.doMock", "jest.mock", "jest.doMock", "jest.unstable_mockModule", "jest.setMock"}
)
_SPELLED = re.compile(r"\b(?:mock|doMock|unstable_mockModule|setMock)\s*\(")
_PLAIN_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

#: The run's ``isolated-test-mocks`` input, set by :func:`isolating`.
_declared_isolated = False
#: One-line single- and double-quoted string literals.
_STRINGS = re.compile(r"'(?:[^'\\\n]|\\.)*'" + r'|"(?:[^"\\\n]|\\.)*"')


@contextmanager
def isolating(enabled: bool) -> Iterator[None]:
    """The ``isolated-test-mocks`` input of this run, for the scope: whether a
    mock may be set aside when its test file cannot reach a read (see the
    module docstring). Off (the default) every mock that can change a key
    module's exports counts."""
    global _declared_isolated
    previous = _declared_isolated
    _declared_isolated = bool(enabled)
    try:
        yield
    finally:
        _declared_isolated = previous


def _stem(module: str) -> str:
    path = Path(module)
    stem = re.sub(r"(?:\.d)?\.[cm]?[jt]sx?$", "", path.name)
    return path.parent.name if stem == "index" else stem


def _reexporters(modules: set[str], repo_dir: str) -> set[str]:
    """Every module that re-exports from one of ``modules`` or from another
    such module, by any ``export … from``. Over-approximate by design."""
    stop = cross_file_ts._stop_for(repo_dir)
    candidates = [
        p for p in cross_file_keys.mention_files(repo_dir, (), exclude=(), also=re.compile(r"\bexport\b[^;]*\bfrom\b"))
        if p.endswith(_PLAIN_SUFFIXES)
    ]
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for candidate in candidates:
            resolved = str(Path(candidate).resolve())
            if resolved in modules or resolved in found:
                continue
            try:
                text = Path(candidate).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            root = ts_syntax._parse(text, cross_file_ts._language(candidate))
            for statement in root.named_children:
                if statement.type != "export_statement":
                    continue
                spec = cross_file_ts._string_value(statement.child_by_field_name("source"))
                target = cross_file_ts._resolve(candidate, spec, stop, workspace=True) if spec is not None else None
                if target is not None and str(Path(target).resolve()) in modules | found:
                    found.add(resolved)
                    changed = True
                    break
    return found


def listed(
    repo_dir: str,
    declaring: set[str],
    *,
    resolution: cross_file_keys.Resolution | None = None,
    accessors: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """The :data:`KEY_MODULE_MOCK` rows, ``(path relative to repo_dir, kind,
    mock_stubs.MockedModule)``, for each module mock that can replace one of
    ``declaring`` (resolved paths) or a module re-exporting from it: one per
    mocking file and mocked module, at the first call naming it.

    Under :func:`isolating`, ``resolution`` (the run's key constants and the
    files reading them) and ``accessors`` say which files hold a read, and a
    test file that cannot reach one is left out. Without ``resolution``
    nothing is left out."""
    found = _mocks(repo_dir, declaring)
    if found and _declared_isolated and resolution is not None:
        from flag_cleanup import ts_driven_clients

        modules = set(declaring) | _reexporters(set(declaring), repo_dir)
        targets = _read_files(repo_dir, modules, resolution, accessors)
        for path in ts_driven_clients.confined(repo_dir, sorted(found), targets):
            del found[path]
    return [
        (Path(os.path.relpath(path, repo_dir)).as_posix(), KEY_MODULE_MOCK, mock_stubs.MockedModule.of(module, line))
        for path in sorted(found)
        for module, line in found[path].items()
    ]


def _mocks(repo_dir: str, declaring: set[str]) -> dict[str, dict[str, int]]:
    """``{path: {module: line}}``: each module mock that can replace one of
    ``declaring`` or a module re-exporting from it, by the module as the call
    spells it, at its first line."""
    if not declaring:
        return {}
    modules = set(declaring) | _reexporters(set(declaring), repo_dir)
    stems = {_stem(m) for m in modules}
    found: dict[str, dict[str, int]] = {}
    for path in cross_file_keys.mention_files(repo_dir, (), exclude=(), also=_SPELLED):
        if not path.endswith(ts_scope.FAMILY_EXTENSIONS):
            continue
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        root = ts_syntax._parse(source, cross_file_ts._language(path))
        for node in cross_file_keys.walk(root):
            if node.type != "call_expression" or mock_stubs.ts_callee(node) not in MOCK_CALLS:
                continue
            module = _replaces(node, path, repo_dir, modules, stems)
            if module is not None:
                found.setdefault(path, {}).setdefault(module, node.start_point[0] + 1)
    return found


def _read_files(
    repo_dir: str, modules: set[str], resolution: cross_file_keys.Resolution, accessors: Iterable[str]
) -> set[str]:
    """Every file that may hold a read of one of the run's key constants, by
    resolved path, over-approximate: each file ``resolution`` proved a
    reader; each other file spelling a constant's name as a word (and its
    owner's, for a member such as ``FLAGS.X`` or an enum entry); and each
    module of ``modules`` (a declaring module or a barrel, which a key mock
    replaces) spelling a read's callee, a flag map, or a constant's name more
    than once outside a one-line string literal. Literal reads are left out:
    replacing a key module changes what a constant holds, not what a string
    literal does."""
    from flag_cleanup import rule_synthesis, ts_flag_maps
    from flag_cleanup import wrapper_ts as wt

    found = {str(Path(p).resolve()) for p in resolution.readers}
    pairs = {(d.name, d.owner) for d in resolution.declarations}
    if not pairs:
        return found
    words = {n for pair in pairs for n in pair if n}
    reads = {rule_synthesis.plain_name(a) for a in accessors} | set(wt._READ_CALLEES) | {"getBooleanValue"}
    reads |= set(ts_flag_maps.names())
    read_word = re.compile(r"(?<![\w$])(?:" + "|".join(re.escape(r) for r in sorted(reads)) + r")(?![\w$])")

    def spelled(name: str, text: str) -> int:
        return len(re.findall(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", text))

    # Any file type: a component (`.vue`, `.svelte`, `.astro`) a test loads reads constants too.
    for path in cross_file_keys.mention_files(repo_dir, sorted(words), exclude=()):
        resolved = str(Path(path).resolve())
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            found.add(resolved)
            continue
        if resolved in modules:
            # The declaration spells the name once; a key string (`"team-budgets"`) does not count.
            code = _STRINGS.sub('""', text)
            if read_word.search(text) or any(spelled(name, code) > 1 for name, _owner in pairs):
                found.add(resolved)
        elif any(spelled(name, text) and (owner is None or spelled(owner, text)) for name, owner in pairs):
            found.add(resolved)
    return found


def _replaces(call: Node, path: str, repo_dir: str, modules: set[str], stems: set[str]) -> str | None:
    """The module ``call`` replaces, as it spells it (a manual mock and a
    computed specifier say so), when that can be one of ``modules``; else
    None."""
    arguments = mock_stubs.ts_arguments(call)
    if not arguments:
        return None
    first = arguments[0]
    if first.type == "call_expression" and (first.child_by_field_name("function") or first).type == "import":
        inner = mock_stubs.ts_arguments(first)
        first = inner[0] if inner else first
    spec = cross_file_ts._string_value(first) if first.type in ("string", "template_string") else None
    if spec is None:
        # A specifier this cannot read may name a module declaring the key.
        return f"the module named by {(first.text or b'').decode('utf-8', 'replace')}"
    target = cross_file_ts.resolve_specifier(path, spec, repo_dir)
    if target is None:
        segment = re.sub(r"\.[cm]?[jt]sx?$", "", spec.rstrip("/").rsplit("/", 1)[-1])
        if segment not in stems:
            return None
        module = None
    else:
        module = str(Path(target).resolve())
        if module not in modules:
            return None
    supplies = len(arguments) >= 2 or mock_stubs.ts_callee(call) == "jest.setMock"
    if not supplies:
        if module is None or not _manual_mock(module):
            return None
        return f"{spec} (by its manual mock)"
    return spec


def _manual_mock(module: str) -> bool:
    """Whether a ``__mocks__`` file beside ``module`` mocks it."""
    path = Path(module)
    stem = re.sub(r"(?:\.d)?\.[cm]?[jt]sx?$", "", path.name)
    folder = path.parent / "__mocks__"
    return folder.is_dir() and any(re.sub(r"\.[cm]?[jt]sx?$", "", p.name) == stem for p in folder.iterdir())
