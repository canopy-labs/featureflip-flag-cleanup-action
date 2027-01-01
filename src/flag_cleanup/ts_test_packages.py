"""What a specifier loads under a test runner, where the strict resolvers stop.

:func:`cross_file_ts.package_outside` gives no answer for any package in a
checkout whose Babel config is a function or whose bundler config is code, and
:func:`ts_scope.resolve` none for a module with a file per platform
(``env/index.ts`` beside ``env/index.web.ts``). :mod:`flag_cleanup.ts_other_keys`
needs less than either proves: that a declared package is not redirected into
the checkout by anything a test runs through, and which files such a module
may be. The caller applies the runner's own aliases (``moduleNameMapper``, a
Vite ``alias``) before it asks."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys, cross_file_ts, resolver_configs, source_index, ts_mock_config, ts_other_keys, ts_scope

_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_ROOTED = "<rootDir>/node_modules/"


def _name(spec: str) -> str:
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


def is_package(reader: str, spec: str, repo_dir: str) -> bool:
    """Whether bare ``spec`` is an npm package: a ``package.json`` above
    ``reader`` declares it by a version, and it is :func:`outside`."""
    return (
        outside(reader, spec, repo_dir)
        and cross_file_ts.names_package(reader, spec, repo_dir, every_reading=True)
        and _declared(Path(reader).resolve().parent, _name(spec), Path(source_index.checkout_root(repo_dir)).resolve())
    )


def outside(reader: str, spec: str, repo_dir: str) -> bool:
    """Whether bare ``spec`` names no file of the checkout, declared or not:
    no TypeScript path reads it outside ``node_modules``, no package of the checkout or linked override
    takes its name, and no Babel config (the one other way a runner's
    transform redirects a load) maps it, judged by :func:`_babel_leaves` where
    the config is code."""
    if not spec or spec.startswith((".", "/", "#")) or ".." in spec.split("/"):
        return False
    package = _name(spec)
    if not cross_file_ts.names_package(reader, spec, repo_dir, every_reading=True) and not _typed_there(
        reader, spec, repo_dir
    ):
        return False
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    try:
        babel, manifests = cross_file_ts._manifests(root)
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    for data in manifests:
        if not isinstance(data, dict) or data.get("name") == package or cross_file_ts._linked_override(data, package):
            return False
        if "babel" in data and resolver_configs.babel_maps(None, spec, data["babel"]):
            return False
    if _pnpm_links(root, package):
        return False
    return not any(resolver_configs.babel_maps(config, spec) and not _babel_leaves(config, spec) for config in babel)


def _typed_there(reader: str, spec: str, repo_dir: str) -> bool:
    """Whether every TypeScript config above ``reader`` that reads ``spec`` as
    a file reads it inside the checkout's ``node_modules`` (the types of a
    package whose ``exports`` hide them), and nothing beside answers it."""
    stop = cross_file_ts._stop_for(repo_dir)
    installs = os.path.join(Path(source_index.checkout_root(repo_dir)).resolve(), "node_modules", "")
    directory = Path(reader).parent
    following = cross_file_ts._PACKAGE_EXTENDS.set(True)
    suffixing = cross_file_ts._SUFFIXED_READ.set(True)
    try:
        suffixes = cross_file_ts._every_suffix(directory, stop)
        while True:
            if cross_file_ts._candidates(os.path.normpath(directory / spec), suffixes=suffixes):
                return False
            for config in sorted(directory.iterdir()):
                if not cross_file_ts._ANY_CONFIG.match(config.name) or not config.is_file():
                    continue
                if not cross_file_ts._answers(config, spec, stop, Path(reader), True):
                    continue
                targets = cross_file_ts._options(config, stop).targets(spec)
                if not targets or not all(os.path.realpath(t).startswith(installs) for t in targets):
                    return False
            if directory == stop or directory.parent == directory:
                return True
            directory = directory.parent
    except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError):
        return False
    finally:
        cross_file_ts._PACKAGE_EXTENDS.reset(following)
        cross_file_ts._SUFFIXED_READ.reset(suffixing)


def _targets(reader: str, spec: str, repo_dir: str) -> list[str]:
    try:
        options = cross_file_ts._config(
            Path(reader).parent, cross_file_ts._stop_for(repo_dir), reader=Path(reader), suffixed=True
        )
    except cross_file_ts._Unknown:
        return []
    return [str(t) for t in (options.targets(spec) if options is not None else None) or []]


def _pnpm_workspaces(root: Path, package: str) -> list[dict] | None:
    """Every ``pnpm-workspace.yaml`` of the checkout that spells ``package``;
    ``None`` when one cannot be read."""
    import yaml

    if not cross_file_ts._pnpm_names(root, package):
        return []
    memo = source_index.run_memo("ts_pnpm_workspaces")
    found = []
    for text in (memo if memo is not None else cross_file_ts._PNPM_WORKSPACES).get(root, [None]):
        if text is None:
            return None
        if package not in text:
            continue
        try:
            data = yaml.safe_load(text)
        except (yaml.YAMLError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        found.append(data)
    return found


def _pnpm_links(root: Path, package: str) -> bool:
    """Whether a pnpm workspace may link ``package`` to the checkout: an
    override or catalog entry for it that is no plain version."""
    workspaces = _pnpm_workspaces(root, package)
    if workspaces is None:
        return True
    for data in workspaces:
        catalogs = data.get("catalogs")
        named = catalogs.values() if isinstance(catalogs, dict) else ()
        for entry in (data.get("overrides"), data.get("catalog"), *named):
            for key, value in entry.items() if isinstance(entry, dict) else ():
                if package in str(key) and not re.fullmatch(r"[\^~]?\d[\w.+-]*", str(value)):
                    return True
    return False


def patched(package: str, repo_dir: str) -> bool:
    """Whether the checkout may change ``package`` as it installs it, or link
    it to a copy of its own."""
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    if _pnpm_links(root, package):
        return True
    workspaces = _pnpm_workspaces(root, package)
    if workspaces is None or any(package in str(data.get("patchedDependencies") or "") for data in workspaces):
        return True
    if any(root.glob(".pnpmfile*")) or (root / "pnpmfile.js").exists():
        return True
    name = package.rsplit("/", 1)[-1]
    try:
        return any(name in p.name for folder in ("patches", ".yarn/patches") for p in (root / folder).rglob("*"))
    except OSError:
        return True


def _declared(directory: Path, package: str, root: Path) -> bool:
    while directory.is_relative_to(root):
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return False
            for section in _SECTIONS:
                wanted = data.get(section) if isinstance(data, dict) else None
                if isinstance(wanted, dict) and package in wanted:
                    return isinstance(wanted[package], str) and not wanted[package].startswith(cross_file_ts._LINKED_SPECS)
        if directory == root:
            break
        directory = directory.parent
    return False


def _babel_leaves(config: Path, spec: str) -> bool:
    """Whether a Babel config that is code leaves ``spec`` alone, as far as it
    is written: it loads no file of the checkout (a plugin or a preset of its
    own there could redirect anything), it does not spell the package, and
    every ``module-resolver`` ``alias`` is written out and none matches."""
    try:
        source = config.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    root = ts_scope.parse(source, "babel.config.js" if config.suffix not in (".ts", ".mts", ".cts") else str(config))
    if root.has_error:
        return False
    for node in cross_file_keys.walk(root):
        if node.type == "template_string":
            return False
        if node.type == "string":
            written = ts_mock_config.plain_string(node)
            if written is None or written == _name(spec) or written.startswith(_name(spec) + "/"):
                return False
            # `require("./plugin")`, `plugins: ["./plugin", ["./plugin", {}]]`
            if written.startswith((".", "/")) and node.parent is not None and node.parent.type in (
                "array", "arguments", "import_statement"
            ):
                return False
        elif node.type == "pair":
            key = node.child_by_field_name("key")
            name = ts_scope.text(key).strip("'\"") if key is not None else ""
            if name in ("root", "resolvePath", "extends", "overrides"):
                return False
            if name == "alias" and not _aliases_leave(node.child_by_field_name("value"), spec):
                return False
        elif node.type == "shorthand_property_identifier" and ts_scope.text(node) in (
            "alias", "root", "resolvePath", "extends", "overrides"
        ):
            return False
    return True


def _aliases_leave(aliases: Node | None, spec: str) -> bool:
    if aliases is None or aliases.type != "object":
        return False
    for entry in aliases.named_children:
        if entry.type == "comment":
            continue
        key = entry.child_by_field_name("key") if entry.type == "pair" else None
        if key is None or key.type == "computed_property_name":
            return False
        name = ts_mock_config.plain_string(key) if key.type == "string" else ts_scope.text(key)
        if name is None or name.startswith("^") or name.endswith("$"):
            return False  # a pattern
        if spec == name or spec.startswith(name + "/"):
            return False
    return True


def tails(listing: Iterable[str]) -> frozenset[str]:
    """Every bare name the end of a code file's path spells, without its
    extension, a platform or ``/index``: ``a/b/client.ts`` gives ``client``,
    ``b/client`` and so on."""
    found: set[str] = set()
    for path in listing:
        parts = path.split("/")
        stem = re.sub(rf"(?:\.(?:{'|'.join(cross_file_ts._PLATFORMS)}))?\.[cm]?[jt]sx?\Z", "", parts[-1])
        if stem == parts[-1] or "__mocks__" in parts:  # a stand-in, judged as one
            continue
        for whole in ([*parts[:-1], stem], parts[:-1] if stem == "index" else []):
            found.update("/".join(whole[at:]) for at in range(1, len(whole)))
    return frozenset(found)


def installed(target: str | bool | None, spec: str) -> bool:
    """Whether ``target``, what a runner alias is read to make of ``spec``,
    lies in the root's ``node_modules``, for the SDK among its own files."""
    if not isinstance(target, str) or not target.startswith(_ROOTED) or ".." in target.split("/"):
        return False
    return spec not in ts_other_keys.SDK or target.startswith(f"{_ROOTED}{spec}/")


def variants(reader: str, spec: str, repo_dir: str) -> list[str]:
    """Every file a relative specifier, or one a TypeScript path reads, may
    load where each platform has its own; empty when that cannot be told."""
    if spec.startswith("."):
        bases = [os.path.normpath(Path(reader).parent / spec)]
    else:
        bases = _targets(reader, spec, repo_dir)
    platforms = "|".join(cross_file_ts._PLATFORMS)
    found: list[str] = []
    for base in bases:
        path = Path(base)
        for directory, stem in ((path.parent, path.name), (path, "index")):
            if not directory.is_dir():
                continue
            wanted = re.compile(rf"{re.escape(stem)}(?:\.(?:{platforms}))?\.[cm]?[jt]sx?\Z")
            found += [str(f.resolve()) for f in sorted(directory.iterdir()) if wanted.match(f.name) and f.is_file()]
    return found
