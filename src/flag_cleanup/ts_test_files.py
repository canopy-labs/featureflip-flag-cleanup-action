"""Which files are only tests, and what a ``package.json`` says of a name.

A path that looks like a test's is not enough to leave a file out of a proof:
a helper under ``tests/`` that the application loads is part of it. So a test
counts as one only when no other file loads it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from flag_cleanup import source_index, ts_scope

SUFFIXES = frozenset("." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS)
_LISTED = SUFFIXES | source_index.COMPONENT_SUFFIXES | source_index.PAGE_SUFFIXES | source_index.NO_SUFFIX
_EXTENSION = re.compile(r"\.(?:d\.)?[cm]?[jt]sx?\Z")
_STRING = re.compile(r"""['"`]([^'"`\s]+)['"`]""")
#: A test runner's own configuration, which loads test support and no product code.
_RUNNER_CONFIG = re.compile(r"\A(?:\.mocharc|(?:vitest|jest|playwright|cypress|karma|wdio)\b)[\w.-]*\Z")
#: A file named for a test runner to collect.
RUNNER_NAME = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?\Z")
#: A load whose name is not one literal.
_COMPUTED = re.compile(r"\b(?:require|import)\s*(?:\.\s*\w+\s*)?\(\s*(?!(['\"])[^'\"]*\1\s*\))|\bcreateRequire\b")


def only_a_test(path: str, root: str, kept: dict[str, bool]) -> bool:
    """Whether ``path`` is a test by its path, and no file that is not one
    loads it, directly or through other tests."""
    from flag_cleanup.ts_trusted_reads import _test_file

    if path in kept:
        return kept[path]
    kept[path] = answer = _test_file(path, root) and not _loaded_outside_tests(path, root, _test_file)
    return answer


def _loaded_outside_tests(path: str, root: str, is_test) -> bool:
    reached, pending = {path}, [path]
    listed = source_index.files(root, _LISTED)
    while pending:
        target = pending.pop()
        stem = _EXTENSION.sub("", Path(target).name)
        ends = {Path(target).parent.name, ".", "..", "index"} if stem == "index" else {stem}
        for source in listed:
            if source.resolved in reached or _RUNNER_CONFIG.match(source.path.name):
                continue
            try:
                text = source.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return True
            if stem != "index" and stem not in text:
                continue
            if any(_may_load(source.resolved, text, spec, target, ends, root) for spec in set(_STRING.findall(text))):
                if not is_test(source.resolved, root):
                    return True
                reached.add(source.resolved)
                pending.append(source.resolved)
    return False


def _may_load(reader: str, text: str, spec: str, target: str, ends: set[str], root: str) -> bool:
    last = _EXTENSION.sub("", spec.rstrip("/").rsplit("/", 1)[-1])
    if last not in ends:
        return False
    found = ts_scope.resolve(reader, spec, root)
    if found is not None:
        return str(Path(found).resolve()) == target
    if spec.startswith("."):
        return False  # a path of this checkout that is not it
    if RUNNER_NAME.search(target):
        # Named for the runner to collect: only a load can mean it, where any
        # other file's name can also be a part of a name put together.
        return re.search(r"(?:\bfrom|\bimport|\brequire\s*\(|\bimport\s*\()\s*['\"`]" + re.escape(spec), text) is not None
    # A package's subpath, an alias, or a part of a computed name.
    return "/" in spec and not declared_by_version(reader, spec, root) or _COMPUTED.search(text) is not None


def _manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_of(path: str, root: str) -> tuple[Path, dict] | None:
    """The nearest directory above ``path`` with a ``package.json``, and it."""
    for directory in Path(path).parents:
        if (directory / "package.json").is_file():
            return directory, _manifest(directory / "package.json")
        if directory == Path(root):
            break
    return None


def package_name(path: str, root: str) -> str | None:
    """The name of the package of the checkout ``path`` belongs to."""
    held = _manifest_of(path, root)
    name = held[1].get("name") if held is not None else None
    return name if isinstance(name, str) and name else None


def declared_by_version(reader: str, specifier: str, root: str) -> bool:
    """Whether the nearest ``package.json`` declares ``specifier``'s package
    by a version: no path, link or workspace."""
    parts = specifier.split("/")
    package = "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
    data = (_manifest_of(reader, root) or (None, {}))[1]
    wanted = [
        section[package]
        for name in ("dependencies", "devDependencies", "peerDependencies")
        if isinstance(section := data.get(name), dict) and package in section
    ]
    return bool(wanted) and all(isinstance(w, str) and re.match(r"[\^~<>=*v\d]|catalog:", w) for w in wanted)
