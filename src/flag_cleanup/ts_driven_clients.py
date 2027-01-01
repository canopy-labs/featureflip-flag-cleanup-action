"""A test that drives the in-repo client, or the key, a TS/JS read goes through.

The fold replaces a read with the flag's value, whatever the client would have
answered. A test that chooses that answer itself, through the client's own
module, then asserts what the read used to return and goes red:

* ``vi.spyOn(client, "isEnabled").mockReturnValue(false)``, ``Object.assign(client, …)``;
* ``holder.c = fake`` under a getter that returns ``holder.c``;
* ``client.override("key", true)``, ``setClient(fake)``, ``const F = Flags; F.impl = fake``;
* ``vi.mock("./client", () => ({ client: fake }))``, with or without a factory.

So the rule is by MODULE, not by shape. For each read of the flag (production
code and keyless wrappers alike), every in-repo module the receiver chain
touches is on its route: the module declaring the receiver, each barrel it is
imported through, and every module a getter, a returned function or an
initialiser on the way reads (:func:`wrapper_ts.module_receiver`, recording).
Any module re-exporting one of those joins them. Then, in every test, support
or setup file (``wrapper_ts._stubs``, a runner's setup files, a module only
test code loads):

* a module mock of a route module refuses the flag (the mock API is resolved
  by what it is, through ``import { vi as v }``, ``const { mock } = vi`` and
  ``vitest.mock``, and a runner config that maps a route module to another
  file, or aliases a specifier to one, counts too);
* a load of one (``import``, ``require``, ``import()``, ``requireActual``)
  binds names, and ANY use of them other than calling a read on them
  (``client.isEnabled(...)``), calling a declaration that holds the read
  (``handler()``), or ``typeof`` refuses it: a write, an alias, a cast, a
  spread, an argument, a spy, a call of any other function the module exports.

The module declaring the flag's KEY constant (and every barrel forwarding it)
is on the route too: a module mock of it, a spy on it, a write through it or
the module object handed on refuses the flag. Reading a constant from it does
not, whatever the test does with the string.

Two more routes have no module to load:

* a global the route reads (an ``env`` member of the process object behind a
  ternary, ``globalThis.__flags``): a test or setup file writing it (an
  assignment, ``delete``, ``Object.assign``, a spy, ``vi.stubEnv``/``vi.stubGlobal``);
* an npm package the route ends in, which a SETUP file drives for every test
  (or a module only test code loads, reached from one): a module mock of it or
  any use but a read. A single test file (or a module only tests load) driving
  it the same way refuses too, scoped like a module mock: when the runner
  isolates test files, only a file whose imports may reach the read counts.

Over-approximate by design: a test that imports a helper from the client's
module refuses the flag even when the helper cannot touch the client.
"""

from __future__ import annotations

import json
import bisect
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import (
    cross_file_keys, cross_file_ts, mock_stubs, resolver_configs, rule_synthesis, source_bytes, ts_key_mocks, ts_mock_config,
    ts_other_keys, ts_scope, ts_syntax, ts_test_packages,
)
from flag_cleanup import wrapper_ts as wt
from flag_cleanup.ts_scope import text as _text

logger = logging.getLogger(__name__)

#: Reads the base rules fold whatever ``accessors`` says.
_BUILT_IN_READS = frozenset({*wt._READ_CALLEES, "getBooleanValue"})

_FUNCTIONS = frozenset(
    {
        "function_declaration", "arrow_function", "function_expression", "function", "method_definition",
        "generator_function_declaration", "generator_function",
    }
)

#: Spelled calls that load a module and hand back its exports.
_LOADERS = frozenset({"require", "jest.requireActual", "vi.importActual", "jest.requireMock", "vi.importMock"})

#: What the test runners' mock objects (``vi``, ``jest``, ``vitest``, Node's
#: and Bun's ``mock``) do, by method name.
_MODULE_MOCKS = frozenset(
    {"mock", "doMock", "unstable_mockModule", "setMock", "createMockFromModule", "module", "enableAutomock"}
)
_MOCK_LOADERS = frozenset({"requireActual", "importActual", "requireMock", "importMock"})
_SPIES = frozenset({"spyOn", "replaceProperty", "stubGlobal", "stubEnv", "method", "getter", "setter"})
#: Where the mock objects come from.
_RUNNER_MODULES = {
    "vitest": frozenset({"vi", "vitest"}),
    "@jest/globals": frozenset({"jest"}),
    "node:test": frozenset({"mock"}),
    "bun:test": frozenset({"mock", "jest", "vi"}),
}
_RUNNER_GLOBALS = frozenset({"vi", "jest", "vitest"})
_RUNNER_WORDS = {g: re.compile(rb"(?<![\w$])" + g.encode() + rb"(?![\w$])") for g in _RUNNER_GLOBALS}
#: Spelled calls that write members of the object handed to them.
_WRITERS = wt._MEMBER_STUBS - {"vi.mocked", "jest.mocked"}


def _read(path: str) -> str | None:
    """A regular file's text; ``None`` for anything else (a FIFO would block)."""
    try:
        if not os.path.isfile(path):
            return None
    except OSError:
        return None
    return wt._read(path)


#: Files outside the script listing whose text the pass's answers read: the
#: runner configs, every ``package.json``, compiler configs (``paths``,
#: ``baseUrl``, ``references``), Babel configs, lockfiles, and the patches and
#: config-named JSON files :func:`cross_file_ts.package_outside` scans.
_CONFIG_LISTING = (*wt._CONFIG_SUFFIXES, ".yml", ".yaml", ".jsonc", ".toml", ".patch", ".lock", ".lockb", "")
#: Run memos of other passes that are derived from those files: emptied when
#: one of them changed, since they are kept for the run on the promise that
#: the run writes none.
_CONFIG_MEMOS = ("ts_manifests", "ts_aliases", "ts_workspace", "mock_config")

#: ``(size, mtime_ns, inode)`` of a regular file, ``None`` for anything else.
_Stamp = tuple[int, int, int] | None


def _stamp(path: str) -> _Stamp:
    import stat as stat_mode

    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat_mode.S_ISREG(info.st_mode):
        return None  # a FIFO would block
    return (info.st_size, info.st_mtime_ns, info.st_ino)


class _Checkout:
    """What the pass reads of one checkout that does not depend on the flag,
    kept for a whole run (``source_index.run_memo``) so only the route walk
    and the judging are repeated per flag: parsed files, file texts, the
    loaders of each module, what each file loads, specifier resolution,
    :func:`cross_file_ts.package_outside`'s answers, the runner configs, their
    aliases, the setup files and whether test files are isolated.

    All of it is derived from the text of the WATCHED files (every script of
    the listing, every config file, every file the parsed set holds), so
    :meth:`refresh` stats them on every call: when a stamp differs it re-reads
    that file, and when any text differs, or a file came or went, every
    derived answer is dropped and rebuilt. Only parse trees survive, keyed by
    text. A file whose stamp moved and whose text did not (the run's undo
    writes the same bytes back) changes nothing. Outside a run (a single
    transform, a test) each call builds its own."""

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        #: Parse trees by ``(path, text)``: the one thing kept across a rebuild.
        self.trees: dict[tuple[str, str], Node] = {}
        #: Every watched file's stamp and text when the derived state was built.
        self.stamps: dict[str, _Stamp] = {}
        self.watched: dict[str, str | None] = {}
        self.listed: frozenset[str] = frozenset()
        self.built = False
        self._drop()

    def _drop(self) -> None:
        """Forget every derived answer."""
        self.files = ts_scope.Files(self.repo_dir, self.trees)
        #: Script texts of the listing, by resolved path.
        self.texts: dict[str, str] = {}
        self.listing: list[str] = []
        self.loaders: dict[str, set[str]] = {}
        #: :func:`_spec_index`'s answer.
        self.spec_index: "_SpecIndex | None" = None
        self.loads: dict[str, tuple[str, tuple[str | None, ...]]] = {}
        self.reexports: dict[str, tuple[str, frozenset[str]]] = {}
        self.resolved: dict[tuple[str, str], str | None] = {}
        #: :func:`cross_file_ts.package_outside`'s answers (see :func:`refusals`).
        self.packages: dict = {}
        self.configs: list[Path] | None = None
        self.inputs: list[str] = []
        self.aliases: dict[str, tuple[list["_Alias"], bool] | None] = {}
        self.setups: frozenset[str] | None | bool = False  # False: not read yet
        self.isolated: bool | None = None
        #: :func:`config_closure`'s answers, by the configs it started from.
        self.config_closures: dict = {}
        #: :func:`product_imported`'s answer.
        self.product_imports: frozenset[Path] | None = None
        #: :func:`_manual_mocks`' answer, and :func:`_configs_load_local`'s.
        self.manual_mocks: dict[str, list[str]] | None = None
        self.configs_load_local: bool | None = None

    def configs_list(self) -> list[Path]:
        """Every ``package.json`` and runner config of the checkout (listed once per build)."""
        if self.configs is None:
            self._list_configs()
        assert self.configs is not None
        return self.configs

    def _list_configs(self) -> None:
        from flag_cleanup.piranha_runner import _SKIP_DIRS, source_files
        from flag_cleanup.source_index import checkout_root

        configs: list[Path] = []
        inputs: list[str] = []
        for p in source_files(Path(checkout_root(self.repo_dir)), _CONFIG_LISTING, _SKIP_DIRS):
            name = p.name
            lowered = name.lower()
            if (
                name in ("package.json", "bunfig.toml") or wt._CONFIG_NAME.match(name)
                or ts_mock_config._CONFIG_NAME.match(name) or ts_mock_config._VITE_NAME.match(name)
                or wt._MOCHARC.match(name)
            ) and p.suffix in (*wt._CONFIG_SUFFIXES, ".yml", ".yaml", ".jsonc", ".toml", ""):
                configs.append(p)
                inputs.append(str(p))
            elif (
                cross_file_ts._ANY_CONFIG.match(name) or name in wt._LOCKFILES
                or lowered.startswith((".babelrc", "babel.config")) or p.suffix == ".patch"
                or (p.suffix in (".json", "") and ("config" in lowered or "workspace" in lowered))
            ):
                inputs.append(str(p))
        self.configs = sorted(configs)
        self.inputs = sorted(set(inputs))

    def refresh(self) -> None:
        """Make the derived state the one the files on disk give (see the class)."""
        from flag_cleanup import source_index

        listing = [src.resolved for src in source_index.files(self.repo_dir, frozenset(_LOADER_SUFFIXES))]
        if self.built and not self._changed(listing):
            self._per_flag()
            return
        was_built, old_inputs, old_watched = self.built, self.inputs, self.watched
        self._drop()
        self._list_configs()
        stamps: dict[str, _Stamp] = {}
        watched: dict[str, str | None] = {}
        for path in dict.fromkeys([*listing, *self.inputs]):
            stamp = stamps[path] = _stamp(path)
            text = wt._read(path) if stamp is not None else None
            watched[path] = text
            if text is not None:
                self.texts[path] = text
        self.texts = {p: self.texts[p] for p in listing if p in self.texts}
        self.listing = list(self.texts)
        # Trees whose text is no file's now are never asked for again.
        self.trees = {k: v for k, v in self.trees.items() if watched.get(k[0]) == k[1]}
        self.files = ts_scope.Files(self.repo_dir, self.trees)
        self.stamps, self.watched, self.listed, self.built = stamps, watched, frozenset(listing), True
        if was_built and (
            set(self.inputs) != set(old_inputs) or any(watched[p] != old_watched.get(p) for p in self.inputs)
        ):
            self._forget_config_memos()
        self._per_flag()

    def _changed(self, listing: list[str]) -> bool:
        """Whether a file came or went, or any watched file's text differs
        from the build's. A moved stamp over the same text is the new stamp."""
        if frozenset(listing) != self.listed:
            return True
        for path, kept in self.stamps.items():
            stamp = _stamp(path)
            if stamp == kept:
                continue
            text = wt._read(path) if stamp is not None else None
            if text != self.watched.get(path):
                return True
            self.stamps[path] = stamp
        # A file the walk parsed from outside the listing (an ignored module
        # a route reaches) is watched by the text it was parsed from.
        for key, file in list(self.files._cache.items()):
            if key not in self.stamps and wt._read(key) != file.source:
                return True
        return False

    def _forget_config_memos(self) -> None:
        from flag_cleanup import source_index
        from flag_cleanup.source_index import checkout_root

        for name in _CONFIG_MEMOS:
            memo = source_index.run_memo(name)
            if memo is not None:
                memo.clear()
        entries = source_index.transform_memo("ts_workspace_entries")
        if entries is not None:
            entries.clear()
        wt._INSTALLABLE.pop(str(Path(checkout_root(self.repo_dir)).resolve()), None)

    def _per_flag(self) -> None:
        """Forget what the walk keeps per flag on the parsed files."""
        wt.recording(self.files, None)
        for name in ("_test_only", "_members_written", "_package_driven", "_test_support", "_loader_index"):
            self.files.__dict__.pop(name, None)


#: The checkouts this process is asking about right now, by ``repo_dir``.
_CURRENT: dict[str, _Checkout] = {}


def _checkout(repo_dir: str) -> _Checkout:
    """The run's :class:`_Checkout` for ``repo_dir`` (a new one outside a run)."""
    from flag_cleanup import source_index

    memo = source_index.run_memo("ts_driven_checkout")
    found = memo.get(repo_dir) if memo is not None else None
    if found is None:
        found = _Checkout(repo_dir)
        if memo is not None:
            memo[repo_dir] = found
    _CURRENT[repo_dir] = found
    return found


def reset_cache() -> None:
    """Forget every checkout (tests that rewrite a tree inside one run)."""
    from flag_cleanup import source_index

    memo = source_index.run_memo("ts_driven_checkout")
    if memo is not None:
        memo.clear()
    _CURRENT.clear()


def _state(repo_dir: str) -> _Checkout:
    """The checkout being asked about (made on demand, for a direct caller)."""
    found = _CURRENT.get(repo_dir)
    if found is None:
        found = _CURRENT[repo_dir] = _Checkout(repo_dir)
    return found


def _files(repo_dir: str) -> ts_scope.Files:
    """The parsed files of :func:`_state` for ``repo_dir``."""
    return _state(repo_dir).files


@dataclass
class _Site:
    path: str
    line: int


@dataclass
class Plan:
    """The route of every read of the flag, and where one was read."""

    route: wt.Route = field(default_factory=wt.Route)
    #: Unresolved in-repo specifiers on the route, by last path segment.
    #: In-repo specifiers on the route no resolver reads, and the kind of the
    #: route they are on (``client`` or ``hook``).
    stems: dict[str, str] = field(default_factory=dict)
    site: _Site | None = None
    #: ``(module, name)`` of each top-level declaration holding a read: calling
    #: it runs the read, and cannot choose what the client answers.
    readers: set[tuple[str, str]] = field(default_factory=set)
    #: The files holding a read: production code under test, not test support.
    read_files: set[str] = field(default_factory=set)
    #: Each read's file and callee.
    reads: list[tuple[str, Node]] = field(default_factory=list)
    #: Route modules that only re-export.
    barrels: set[str] = field(default_factory=set)
    #: Modules on the route or a hook's route only because they re-export one
    #: of its modules (:func:`_reexporters`), never on a read's own import
    #: chain: a test reaches the client's objects through one, but a module
    #: mock replaces one by its resolved id alone (:func:`_mock_misses_reads`).
    reexported: set[str] = field(default_factory=set)
    #: Modules a read reaches only through a React hook (``useFlag(...)``,
    #: ``useFlags().isEnabled(...)``): the provider a test renders chooses
    #: what the hook returns, and the key it spells is the pin passes'. A mock
    #: of one, a spy on it or a write through it still refuses.
    hooks: set[str] = field(default_factory=set)
    #: Modules declaring a key constant of the flag, and barrels forwarding one,
    #: with the names each declares.
    keys: dict[str, set[str]] = field(default_factory=dict)
    #: The modules declaring a key of the flag (no barrels), with every name a
    #: read may take the key through: a constant's own name, or the object,
    #: enum or class holding it (``FeatureFlagKey`` for ``FeatureFlagKey.X``).
    carriers: dict[str, set[str]] = field(default_factory=dict)


def _top_declaration(node: Node) -> str | None:
    """The name of the top-level declaration holding ``node``: a function,
    a class, or a one-declarator ``const``/``let``."""
    current = node
    while current.parent is not None and current.parent.type != "program":
        current = current.parent
    if current.type == "export_statement":
        current = next((c for c in current.named_children if c.type not in ("comment", "decorator")), current)
    if current.type in (
        "function_declaration", "class_declaration", "generator_function_declaration", "abstract_class_declaration"
    ):
        name = current.child_by_field_name("name")
        return _text(name) if name is not None else None
    if current.type in ("lexical_declaration", "variable_declaration"):
        declarators = [c for c in current.named_children if c.type == "variable_declarator"]
        name = declarators[0].child_by_field_name("name") if len(declarators) == 1 else None
        return _text(name) if name is not None and name.type == "identifier" else None
    return None


def _key_names(path: str, file: ts_scope.File, flag_key: str, resolution: cross_file_keys.Resolution) -> set[str]:
    """The names a read's key argument may spell to mean ``flag_key``: a
    constant the cross-file resolution proved here, or one this file binds
    with ``const`` to the key's literal."""
    names = {r.member for r in resolution.readers.get(str(Path(path).resolve()), ())}
    for node in cross_file_keys.walk(file.root):
        if node.type != "variable_declarator":
            continue
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is not None and name.type == "identifier" and value is not None:
            if ts_mock_config.plain_string(value) == flag_key:
                names.add(_text(name))
    return names


def _names_key(node: Node | None, flag_key: str, names: set[str]) -> bool:
    if node is None:
        return False
    if ts_mock_config.plain_string(node) == flag_key:
        return True
    if node.type == "identifier":
        return _text(node) in names
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return prop is not None and _text(prop) in names
    return False


def _key_argument(call: Node, position: int | str) -> Node | None:
    arguments = mock_stubs.ts_arguments(call)
    if isinstance(position, int):
        return arguments[position] if position < len(arguments) else None
    first = arguments[0] if arguments else None
    if first is None or first.type != "object":
        return None
    for pair in first.named_children:
        key = pair.child_by_field_name("key") if pair.type == "pair" else None
        if key is not None and _text(key) == position:
            return pair.child_by_field_name("value")
    return None


def _scope(call: Node) -> tuple[set[str], dict[str, Node]]:
    """The parameters and body ``const``/``let`` values of every function
    around ``call``: names a caller (or the body) chooses, not the module."""
    params: set[str] = set()
    locals_: dict[str, Node] = {}
    node = call.parent
    while node is not None:
        if node.type in _FUNCTIONS:
            params |= wt._parameter_names(node)
            body = node.child_by_field_name("body")
            for d in cross_file_keys.walk(body) if body is not None else ():
                if d.type != "variable_declarator":
                    continue
                name, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                if name is not None and name.type == "identifier" and value is not None:
                    locals_.setdefault(_text(name), value)
        node = node.parent
    return params, locals_


def plan(
    repo_dir: str,
    paths: list[str],
    flag_key: str,
    accessors: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
) -> Plan:
    """Walk the receiver of every read of ``flag_key`` in ``paths``."""
    positions: dict[str, int | str] = {
        rule_synthesis.plain_name(a): 0 for a in accessors
    } | rule_synthesis.positions_of(accessors)
    for name in _BUILT_IN_READS:
        positions.setdefault(name, 0)
    plain = tuple(sorted(positions))
    state = _state(repo_dir)
    if not state.built:
        state.refresh()
    files = state.files
    found = Plan()
    wt.recording(files, found.route)
    try:
        for path in dict.fromkeys(paths):
            if not path.endswith(ts_scope.FAMILY_EXTENSIONS):
                continue
            file = files.file(path, state.texts.get(str(Path(path).resolve())))
            if file is None or not any(n in file.source for n in plain):
                continue
            names = _key_names(path, file, flag_key, resolution)
            for node in cross_file_keys.walk(file.root):
                if node.type != "call_expression":
                    continue
                callee = node.child_by_field_name("function")
                if callee is None:
                    continue
                last = callee.child_by_field_name("property") if callee.type == "member_expression" else callee
                if last is None or _text(last) not in positions:
                    continue
                if not _names_key(_key_argument(node, positions[_text(last)]), flag_key, names):
                    continue
                params, locals_ = _scope(node)
                route = wt.Route()
                wt.recording(files, route)
                wt.module_receiver(callee, file, params, locals_, files, plain, flag_key)
                _walk_unresolved(route, files, plain, flag_key)
                modules = {m for m in route.modules if not m.startswith("?")}
                for marker in (m for m in route.modules if m.startswith("?")):
                    _reader, spec, name = marker[1:].split("\0")
                    if name and name != "=":
                        found.route.names.add(name)  # what a factory mock of it must leave alone
                    if found.stems.get(spec) != "client":
                        found.stems[spec] = "hook" if _through_hook(callee) else "client"
                if _through_hook(callee):
                    found.hooks |= modules
                else:
                    found.route.modules |= modules
                found.route.globals |= route.globals
                found.route.packages |= route.packages
                found.route.names |= route.names
                if found.site is None and (route.modules or route.globals or route.packages):
                    found.site = _Site(path, node.start_point[0] + 1)
                found.read_files.add(file.path)
                found.reads.append((file.path, callee))
                holder = _top_declaration(node)
                if holder is not None:
                    found.readers.add((file.path, holder))
    finally:
        wt.recording(files, None)
    chains = found.route.modules | found.hooks  # what the reads themselves import through
    found.barrels = _reexporters(found.route.modules, repo_dir, files)
    found.route.modules |= found.barrels
    found.hooks -= found.route.modules
    hook_barrels = _reexporters(found.hooks, repo_dir, files) - found.route.modules
    found.hooks |= hook_barrels
    declared: dict[str, set[str]] = {}
    for d in resolution.declarations:
        names = declared.setdefault(str(Path(d.module or d.path).resolve()), set())
        if d.owner is None and d.kind == cross_file_keys.CONSTANT:
            names.add(d.name)  # a string constant: handing it on hands on a string
        found.carriers.setdefault(str(Path(d.module or d.path).resolve()), set()).add(d.owner or d.name)
    for barrel in _reexporters(set(declared), repo_dir, files):
        declared.setdefault(barrel, set()).update(n for names in declared.values() for n in names)
    found.keys = declared
    # A key's barrels stay: no walk records which one a read imports its key through.
    found.reexported = (found.barrels | hook_barrels) - chains - set(declared)
    return found


#: Extensions of files a load reads as data, never as code that imports:
#: JSON, styles, images (an SVG a plugin turns into a component imports only
#: the plugin's runtime), fonts, media and plain text. Not ``.wasm``, ``.md``,
#: ``.html`` or ``.graphql``, which a loader can turn into code that imports.
_DATA_SUFFIXES = frozenset(
    {
        ".json", ".css", ".scss", ".sass", ".less", ".styl", ".pcss", ".svg", ".png", ".jpg", ".jpeg", ".gif",
        ".webp", ".avif", ".ico", ".bmp", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm",
        ".wav", ".ogg", ".txt", ".csv",
    }
)


def _data_file(reader: str, spec: str) -> bool:
    """A RELATIVE specifier naming an existing data FILE by its extension (a
    query such as ``?url`` or ``?raw`` aside): what it loads is that file's
    content. A directory of that name loads its index, which is code, and a
    name that is not on disk loads whatever produces it."""
    if not spec.startswith(("./", "../")):
        return False
    written = spec.split("?", 1)[0].split("#", 1)[0]
    if Path(written).suffix.lower() not in _DATA_SUFFIXES:
        return False
    try:
        return (Path(reader).parent / written).is_file()
    except OSError:
        return False


def _is_package(spec: str, reader: str, repo_dir: str) -> bool:
    """Whether a bare specifier no resolver read names an npm package that
    cannot be a file of the checkout (:func:`cross_file_ts.package_outside`:
    no ``paths``/``baseUrl`` reads it, no workspace package or link is it, no
    bundler, Babel or Jest config aliases it, and it is declared by a version
    or installed). The runner's own aliases were tried first (:func:`_apply`).
    Kept per reader and specifier for the run by :func:`refusals`."""
    if spec.startswith((".", "/")):
        return False
    return cross_file_ts.package_outside(reader, spec, repo_dir, runner_scoped=True)


def _resolve(reader: str, spec: str, repo_dir: str) -> str | None:
    """:func:`ts_scope.resolve`, and through a solution-style ``tsconfig.json``
    whose ``references`` hold the ``paths`` (a Vite app's ``@/*``). An answer
    depends on the reader's directory only, so it is kept per directory."""
    cache = _state(repo_dir).resolved
    asked = (os.path.dirname(reader), spec)
    if asked in cache:
        return cache[asked]
    found = ts_scope.resolve(reader, spec, repo_dir)
    if found is None and not spec.startswith("."):
        found = cross_file_ts.resolve_specifier(
            reader, spec, repo_dir, beside_declarations=True, solution=True, workspace=True
        )
    cache[asked] = found
    return found


#: The files whose loads can load a TypeScript or JavaScript module.
_LOADER_SUFFIXES = (*ts_scope.FAMILY_EXTENSIONS, *sorted(wt.source_index_suffixes()))


def _through_hook(callee: Node) -> bool:
    """Whether a read's callee is a hook or reaches the client through a
    hook call (``useFlag``, ``useFlags().isEnabled``)."""
    return wt._calls_a_hook(callee) or any(
        n.type == "call_expression" and wt._calls_a_hook(n.child_by_field_name("function"))
        for n in cross_file_keys.walk(callee)
    )


def _walk_unresolved(route: wt.Route, files: ts_scope.Files, accessors: tuple[str, ...], key: str) -> None:
    """Resolve each specifier the walk could not (``?<reader>\\0<spec>\\0<name>``)
    through :func:`_resolve`, and walk on from what it names, to a fixed point."""
    done: set[str] = set()
    while True:
        pending = [m for m in route.modules if m.startswith("?") and m not in done]
        if not pending:
            return
        for marker in pending:
            done.add(marker)
            reader, spec, name = marker[1:].split("\0")
            target = _resolve(reader, spec, files.repo_dir)
            if target is None:
                continue
            route.modules.discard(marker)
            route.modules.add(str(Path(target).resolve()))
            if name and name not in ("default", "="):
                wt._stable_export(str(Path(target).resolve()), name, files, 1, accessors, key=key)

def _segment(spec: str) -> str:
    """A specifier's or module's last path segment, its directory's for an ``index``."""
    parts = spec.replace("\\", "/").rstrip("/").split("/")
    stem = re.sub(r"(?:\.d)?\.[cm]?[jt]sx?$", "", parts[-1])
    return parts[-2] if stem == "index" and len(parts) > 1 else stem


#: ``export … from "<spec>"``, ``export * from``, ``export * as ns from``.
_REEXPORT = re.compile(r"""\bexport\b(?:\s+type\b)?[^;'"]*?\bfrom\s*(['"])([^'"\n]+)\1""")


def _reexporters(modules: set[str], repo_dir: str, files: ts_scope.Files) -> set[str]:
    """Every module that re-exports from one of ``modules`` or from another
    such module (``export … from``, renamed or ``*``, a CommonJS barrel), to
    a fixed point."""
    if not modules:
        return set()
    state = _state(repo_dir)
    candidates = []
    for path, text in state.texts.items():
        if not path.endswith(ts_scope.FAMILY_EXTENSIONS) or not (
            "module.exports" in text or ("export" in text and "from" in text)
        ):
            continue
        kept = state.reexports.get(path)
        if kept is None or kept[0] != text:
            targets: set[str] = set()
            # By text (a re-export spelled in a comment only adds a barrel);
            # the CommonJS forms need the parse.
            specs: list[str | None] = [m.group(2) for m in _REEXPORT.finditer(text)]
            if "module.exports" in text:
                file = files.file(path, text)
                specs += wt._commonjs_barrel_sources(file) if file is not None else []
            for spec in specs:
                target = _resolve(path, spec, repo_dir) if spec is not None else None
                if target is not None:
                    targets.add(str(Path(target).resolve()))
            kept = state.reexports[path] = (text, frozenset(targets))
        if kept[1]:
            candidates.append((path, kept[1]))
    found: set[str] = set()
    grew = True
    while grew:
        grew = False
        for path, targets in candidates:
            if path not in modules and path not in found and targets & (modules | found):
                found.add(path)
                grew = True
    return found


# --- runner configuration: aliases and module maps --------------------------------


@dataclass
class _Alias:
    """One ``moduleNameMapper`` or ``resolve.alias`` entry."""

    config: Path
    key: str
    #: The key is a regular expression (a mapper's, or a vite ``find`` regex).
    regex: bool
    #: The target as written, ``None`` when it is code this cannot read.
    value: str | None
    #: The config's directory, resolved: the project the alias is for.
    home: str = ""
    #: The bytes of the config's text the entry was read from (``(start,
    #: end)``), for a JavaScript or TypeScript config; ``None`` for JSON.
    span: tuple[int, int] | None = None
    #: A regular-expression key's flags (``/…/i``): ``i`` is applied, any
    #: other makes the key one this cannot evaluate.
    flags: str = ""

    def __post_init__(self) -> None:
        if not self.home:
            self.home = str(self.config.parent.resolve())


_ALIAS_KEYS = frozenset({"moduleNameMapper", "alias"})
_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".d.ts")


def _configs_load_local(repo_dir: str) -> bool:
    """Whether a runner config of the checkout loads, directly or through
    other modules of the checkout, a module that spells a setup option
    (``setupFiles``, ``globalSetup``…) or cannot be parsed: a shared base
    (``import base from "./tooling/base"``, a workspace package's preset)
    may name setup files, and :func:`wrapper_ts.setup_files` reads only the
    configs themselves. A module of app data the config imports spells none."""
    state = _state(repo_dir)
    if state.configs_load_local is not None:
        return state.configs_load_local
    pending = [str(c) for c in _runner_configs(repo_dir) if c.suffix != ".json"]
    seen = set(pending)
    configs = set(pending)
    answer = False
    while pending and not answer:
        path = pending.pop()
        text = _read(path)
        root = ts_syntax._parse(text, cross_file_ts._language(path)) if text is not None else None
        if root is None or root.has_error:
            answer = True
            break
        if path not in configs and wt._SETUP_OPTION.search(text):
            answer = True
            break
        for spec in wt._loaded_specifiers(root, path):
            target = _resolve(path, spec, repo_dir)
            if target is None:
                if spec.startswith((".", "/")):
                    answer = True  # a module of the checkout this cannot find
                    break
                continue
            resolved = str(Path(target).resolve())
            if f"{os.sep}node_modules{os.sep}" in resolved or resolved in seen:
                continue
            seen.add(resolved)
            pending.append(resolved)
    state.configs_load_local = answer
    return answer


def _runner_configs(repo_dir: str) -> list[Path]:
    found = {
        p for p in _state(repo_dir).configs_list()
        if p.suffix in wt._CONFIG_SUFFIXES and (
            p.name == "package.json" or wt._CONFIG_NAME.match(p.name)
            or ts_mock_config._CONFIG_NAME.match(p.name) or ts_mock_config._VITE_NAME.match(p.name)
        )
    }
    for manifest in [p for p in found if p.name == "package.json"]:
        named = wt._script_setups(manifest)
        if named is not None:
            found |= {p for p, runner in named[0] if runner != "mocha" and p.is_file()}
    return sorted(found)


#: The calls a config builds a path with, called bare (imported from
#: ``path``/``url``) or on ``path`` itself: ``resolve``, ``join``,
#: ``normalize``, ``fileURLToPath`` and ``new URL``. Not ``require.resolve``,
#: ``import.meta.resolve`` (which resolve a module) nor an array's ``join``.
_PATH_CALLS = frozenset({"resolve", "join", "normalize", "fileURLToPath", "URL"})
_PATH_MEMBER = re.compile(
    r"^(?:(?:path|nodePath|posix|win32|path\.posix|path\.win32)\.(?:resolve|join|normalize)|url\.fileURLToPath)$"
)


def _path_value(node: Node | None, depth: int = 0) -> str | None:
    """A config path as written: a string, or ``path.resolve``/``join`` (and
    ``fileURLToPath(new URL(...))``) of strings, ``__dirname`` and
    ``import.meta.url`` dropped (the config's own directory), or a name bound
    once, by a top-level ``const``, to one of those (``const sdkRoot =
    resolve(__dirname, '../sdk')``). ``None`` for anything else, a call of any
    other function above all."""
    if node is None or depth > 8:
        return None
    plain = ts_mock_config.plain_string(node)
    if plain is not None:
        return plain
    if node.type == "identifier":
        bound = _top_const(node)
        return _path_value(bound, depth + 1) if bound is not None else None
    if node.type in ("call_expression", "new_expression"):
        callee = node.child_by_field_name("function" if node.type == "call_expression" else "constructor")
        if callee is None:
            return None
        if callee.type == "identifier":
            if _text(callee) not in _PATH_CALLS:
                return None
        elif callee.type != "member_expression" or not _PATH_MEMBER.match(_text(callee)):
            return None
        parts: list[str] = []
        arguments = node.child_by_field_name("arguments")
        for argument in arguments.named_children if arguments is not None else ():
            if argument.type == "comment":
                continue
            text = _text(argument)
            if text in ("__dirname", "import.meta.url", "import.meta.dirname"):
                continue  # the config's own directory; `process.cwd()` is wherever the runner starts
            inner = _path_value(argument, depth + 1)
            if inner is None:
                return None
            parts.append(inner)
        return "/".join(p.strip("/") if i else p.rstrip("/") for i, p in enumerate(parts)) if parts else "."
    return None


def _top_const(name: Node) -> Node | None:
    """The value of the top-level ``const`` that alone binds ``name``'s text
    in its file, else ``None``."""
    root = name
    while root.parent is not None:
        root = root.parent
    wanted = _text(name)
    values = []
    for binding in ts_syntax.binding_nodes(root):
        if _text(binding) != wanted:
            continue
        declarator = binding.parent
        lexical = declarator.parent if declarator is not None else None
        statement = lexical.parent if lexical is not None else None
        if statement is not None and statement.type == "export_statement":
            statement = statement.parent
        if (
            declarator is None or declarator.type != "variable_declarator"
            or declarator.child_by_field_name("name") != binding
            or lexical is None or lexical.type != "lexical_declaration"
            or not any(c.type == "const" for c in lexical.children)
            or statement is None or statement.type != "program"
        ):
            return None
        values.append(declarator.child_by_field_name("value"))
    return values[0] if len(values) == 1 else None


def _span(node: Node) -> tuple[int, int]:
    return node.start_byte, node.end_byte


#: ``\\1``, ``\\012``: an octal escape, or an error in strict code.
_OCTAL_ESCAPE = re.compile(r"\\(?:[1-9]|0[0-9])")


def _spelled_key(label: Node | None) -> str | None:
    """The name an alias entry's key spells, a string's escapes decoded
    (``'\\\\.svg$'`` is the pattern ``\\.svg$``), or ``None`` when it cannot be
    read: a computed key, an octal escape."""
    from flag_cleanup import ts_mock_env

    if label is None:
        return None
    if label.type == "property_identifier":
        return _text(label)
    if label.type != "string" or any(
        c.type == "escape_sequence" and _OCTAL_ESCAPE.match(_text(c)) for c in label.named_children
    ):
        return None
    return ts_mock_env.js_string(label)


def _aliases_in(config: Path) -> tuple[list[_Alias], bool] | None:
    """``(the alias entries, whether it turns automock on)`` of one runner
    config, or ``None`` when it cannot be read."""
    text = _read(str(config))
    if text is None:
        return None
    found: list[_Alias] = []
    if config.suffix == ".json":
        try:
            data = json.loads(text)
        except ValueError:
            return [], False  # no runner reads a config that is not JSON, so it maps nothing
        automock = False
        pending = [data]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key == "automock" and value is True:
                        automock = True
                    if key in _ALIAS_KEYS and isinstance(value, dict):
                        found += [
                            _Alias(config, k, key == "moduleNameMapper", v if isinstance(v, str) else None)
                            for k, v in value.items()
                        ]
                    else:
                        pending.append(value)
            elif isinstance(item, list):
                pending += item
        return found, automock
    if not re.search(r"\b(?:moduleNameMapper|alias|automock)\b", text):
        return [], False
    root = ts_scope.parse(text, str(config))
    automock = False
    for node in cross_file_keys.walk(root):
        if node.type != "pair":
            continue
        key = node.child_by_field_name("key")
        name = ts_mock_config.plain_string(key) if key is not None and key.type == "string" else (
            _text(key) if key is not None else ""
        )
        value = node.child_by_field_name("value")
        if name == "automock" and value is not None and value.type == "true":
            automock = True
        if name not in _ALIAS_KEYS or value is None:
            continue
        mapper = name == "moduleNameMapper"
        if value.type == "object":
            for entry in value.named_children:
                if entry.type != "pair":
                    if entry.type != "comment":
                        found.append(_Alias(config, "", True, None, span=_span(entry)))  # a spread: anything
                    continue
                label = entry.child_by_field_name("key")
                spelled = _spelled_key(label)
                if spelled is None:
                    found.append(_Alias(config, "", True, None, span=_span(entry)))
                    continue
                found.append(_Alias(
                    config, spelled, mapper, _path_value(entry.child_by_field_name("value")), span=_span(entry)
                ))
        elif value.type == "array":
            for entry in value.named_children:
                if entry.type != "object":
                    continue
                pairs = {
                    _text(p.child_by_field_name("key")): p.child_by_field_name("value")
                    for p in entry.named_children
                    if p.type == "pair" and p.child_by_field_name("key") is not None
                }
                find = pairs.get("find")
                if find is None:
                    continue
                if find.type == "regex":
                    pattern = find.child_by_field_name("pattern")
                    flags = find.child_by_field_name("flags")
                    found.append(_Alias(config, _text(pattern) if pattern is not None else "", True,
                                        _path_value(pairs.get("replacement")), span=_span(entry),
                                        flags=_text(flags) if flags is not None else ""))
                else:
                    spelled = ts_mock_config.plain_string(find)
                    found.append(_Alias(config, spelled or "", spelled is None,
                                        _path_value(pairs.get("replacement")) if spelled is not None else None,
                                        span=_span(entry)))
        else:
            found.append(_Alias(config, "", True, None, span=_span(value)))  # an alias table this cannot read
    return found, automock


def _target_file(base: Path, value: str) -> str | None:
    """The source file a config path names, by the resolver's extension rules."""
    rooted = "<rootDir>" in value
    value = value.replace("<rootDir>", str(base))
    # `/src/x` is root-relative to a bundler and absolute to Node: both are tried.
    bases = [Path(value)] if rooted else [
        *([Path(value)] if Path(value).is_absolute() else []), base / value.lstrip("/")
    ]
    for path in bases:
        for candidate in (path, *(Path(str(path) + s) for s in _SOURCE_SUFFIXES), *(path / f"index{s}" for s in _SOURCE_SUFFIXES)):
            if candidate.is_file():
                return str(candidate.resolve())
    return None


def _apply(alias: _Alias, spec: str) -> str | None | bool:
    """What ``spec`` becomes under ``alias``: the target file, ``None`` when
    the alias does not match it, ``True`` when it matches and the target
    cannot be read or found."""
    value = _mapped(alias, spec)
    if not isinstance(value, str):
        return value
    target = _target_file(alias.config.parent, value)
    return target if target is not None else True


def _mapped(alias: _Alias, spec: str) -> str | None | bool:
    """The path ``spec`` becomes under ``alias`` as written, ``None`` when the
    alias does not match it, ``True`` when it matches and the target is code
    this cannot read."""
    if alias.regex:
        if not alias.key:
            return True  # one this could not read, or the empty pattern: both match every name
        if set(alias.flags) - {"i"}:
            return True  # a flag this does not evaluate (`u`, `v`, `s`, `y`, ...): it may match
        # The key is the checkout's: run only when Python reads it as
        # JavaScript does and the search is provably cheap; else it may match.
        compiled = resolver_configs.js_regex_runnable(alias.key, spec, re.IGNORECASE if "i" in alias.flags else 0)
        if compiled is None:
            return True
        match = compiled.search(spec)
        if match is None:
            return None
        if alias.value is None:
            return True
        value = re.sub(r"\$(\d+)", lambda m: match.group(int(m.group(1))) or "", alias.value)
        value = re.sub(r"\\(\d+)", lambda m: match.group(int(m.group(1))) or "", value)
    else:
        if spec == alias.key:
            rest = ""
        elif spec.startswith(alias.key.rstrip("/") + "/"):
            rest = spec[len(alias.key.rstrip("/")) + 1:]
        else:
            return None
        if alias.value is None:
            return True
        value = alias.value.rstrip("/") + ("/" + rest if rest else "")
    return value


def _edges(alias: _Alias, spec: str, listing: list[str]) -> list[str] | None:
    """The files ``spec`` may load under ``alias``, for the reach walk: ``[]``
    when the alias does not match it, the target file, or, for a target that
    is a package's directory (``resolve(__dirname, "../sdk")``), every script
    of the listing under it, since its manifest's entry is that package's
    build, made from its files. ``None`` when the target is code this cannot
    read, or names nothing."""
    value = _mapped(alias, spec)
    if value is None:
        return []
    if value is True:
        return None
    assert isinstance(value, str)
    target = _target_file(alias.config.parent, value)
    if target is not None:
        return [target]
    base = alias.config.parent
    rooted = "<rootDir>" in value
    value = value.replace("<rootDir>", str(base))
    for directory in [Path(value)] if rooted or Path(value).is_absolute() else [base / value.lstrip("/")]:
        if directory.is_dir() and (directory / "package.json").is_file():
            held = str(directory.resolve()).rstrip(os.sep) + os.sep
            scripts = [p for p in listing if p.startswith(held) and f"{os.sep}node_modules{os.sep}" not in p[len(held) - 1:]]
            return scripts or None  # a package with no script listed: its entry is nothing read here
    return None


def every_alias(repo_dir: str) -> list[_Alias] | None:
    """Every alias entry of every runner config of the checkout
    (:func:`_runner_configs`), whatever project it is for; ``None`` when a
    config cannot be read. The reach walk applies all of them."""
    state = _state(repo_dir)
    found: list[_Alias] = []
    for config in _runner_configs(repo_dir):
        key = str(config)
        if key not in state.aliases:
            state.aliases[key] = _aliases_in(config)
        read = state.aliases[key]
        if read is None:
            return None
        found += read[0]
    return found


_SCRIPTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


#: ``import.meta`` members that load nothing (``resolve`` answers a URL, as
#: ``require.resolve`` answers a path).
_INERT_META = frozenset({"url", "dirname", "filename", "env", "hot", "resolve"})
#: Names of loaders other than a direct ``require``/``import()``
#: (``__non_webpack_require__``: webpack's escape to Node's own ``require``).
_LOADER_NAMES = frozenset({"require", "createRequire", "createJiti", "jiti", "_load", "__non_webpack_require__"})
#: The runners' loaders, by method name, on whatever receiver.
_RUNNER_LOADERS = frozenset({"importActual", "requireActual", "importMock", "requireMock"})
#: The modules whose exports carry those loaders, and which exports do.
_LOADER_RUNNERS = {
    "vitest": frozenset({"vi", "vitest"}),
    "@jest/globals": frozenset({"jest"}),
    "bun:test": frozenset({"jest", "vi"}),
}
#: The global object under its names.
_GLOBAL_ROOTS = frozenset({"globalThis", "window", "self", "global", "top", "parent", "frames"})
#: Globals that load or run code, read as a global object's member.
_GLOBAL_LOADERS = frozenset({"vi", "jest", "vitest", "System", "eval", "Function", "require", "__non_webpack_require__"})
#: The node kinds :func:`_loader_doubt` reads, and the identifier names it
#: can doubt (besides a file's runner objects): every other node it answers
#: False for, so :func:`_known_loads` does not ask.
_DOUBTED_MEMBERS = frozenset({"member_expression", "subscript_expression"})
_DOUBTED_IDENTIFIERS = frozenset({
    "identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "property_identifier",
})
_DOUBTED_NAMES = _RUNNER_LOADERS | _GLOBAL_ROOTS | frozenset({"System", "eval", "Function"})
#: Where a runner object's name is no use of the object.
_RUNNER_NAME_HOLDERS = frozenset(
    {"import_specifier", "namespace_import", "import_clause", "nested_type_identifier", "type_query"}
)


def _known_loads(
    root: Node, doubts: list[Node] | None = None, path: str | None = None, made: list[Node] | None = None
) -> tuple[list[str], bool]:
    """The specifiers a parsed script loads, read by WHITELIST: ``import …
    from "x"``, ``export … from "x"``, ``import x = require("x")``,
    ``import("x")`` and a direct call of the global ``require("x")``, ``x`` a
    string or a substitution-free template. There may be others when the
    script holds anything else that can load: a computed specifier, ``require`` anywhere but as that
    direct callee (``const r = require``, ``require.resolve``,
    ``module.require``), ``createRequire``, ``createJiti``/``jiti``,
    ``Module._load``, or an ``import.meta`` member other than ``url``,
    ``dirname``, ``filename``, ``env`` and ``hot`` (``import.meta.glob``,
    ``import.meta.resolve``). Parsed, so a comment or a string saying
    ``require()`` loads nothing. ``(the literal loads, whether there may be
    others)``. ``doubts``, when given, collects each node that leaves that
    doubt. A specifier built only from literals (:func:`_folded`; ``path``
    gives ``__dirname``) is read as the literal it builds. ``made``, when
    given, collects each call of a ``require`` ``createRequire`` made whose
    literal is read (:func:`_made_loader_doubts`)."""
    found: list[str] = []
    unknown = False
    runners = _runner_objects(root)
    system: list[bool] = []  # whether the file binds `System`, once asked
    scopes: dict[str, list[Node]] = {}  # the scopes declaring each global name, once asked
    # The names :func:`_loader_doubt` can doubt an identifier by; any other
    # one (and any node kind it does not read) it answers False for, untouched.
    doubted_names = _DOUBTED_NAMES | runners
    for node in cross_file_keys.walk(root):
        kind = node.type
        if kind in _DOUBTED_MEMBERS:
            doubt = _loader_doubt(node, runners, root, system, found, scopes, path)
        elif kind == "pair_pattern" or (kind == "shorthand_property_identifier_pattern" and _text(node) == "constructor"):
            doubt = _constructor_taken(node, root, path)
        elif kind in _DOUBTED_IDENTIFIERS:
            doubt = _text(node) in doubted_names and _loader_doubt(node, runners, root, system, found, scopes, path)
        else:
            doubt = False
        if doubt:
            unknown = _doubted(doubts, node)
            continue
        if kind in ("import_statement", "export_statement"):
            if any(c.type == "type" for c in node.children):
                continue  # `import type`: elided
            source = node.child_by_field_name("source")
            if source is not None:
                spec = ts_mock_config.plain_string(source)
                if spec is None or (kind == "export_statement" and spec in _LOADER_RUNNERS):
                    unknown = _doubted(doubts, node)  # a runner's objects handed on carry its loaders
                    continue
                found.append(spec)
            clause = next((c for c in node.named_children if c.type == "import_require_clause"), None)
            if clause is not None:  # `import x = require("x")`
                string = next((c for c in clause.named_children if c.type == "string"), None)
                spec = ts_mock_config.plain_string(string) if string is not None else None
                if spec is None:
                    unknown = _doubted(doubts, node)
                    continue
                found.append(spec)
        elif kind == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "import":
                arguments = mock_stubs.ts_arguments(node)
                specs = _folded_specs(arguments[0], root, path) if arguments else None
                if specs is None or any(spec in _LOADER_RUNNERS for spec in specs):
                    unknown = _doubted(doubts, node)  # `(await import("vitest")).vi`: a runner object no import names
                    continue
                found.extend(specs)
        elif kind in (
            "identifier", "property_identifier", "shorthand_property_identifier",
            "shorthand_property_identifier_pattern",
        ):
            name = _text(node)
            if name not in _LOADER_NAMES:
                continue
            parent = node.parent
            if name == "createRequire":
                for held in _create_require_doubts(node, root, path, found, made):
                    unknown = _doubted(doubts, held)
                continue
            if name == "require" and kind == "identifier" and parent is not None:
                if _resolves_only(node):
                    continue  # `require.resolve(…)`: a path, nothing loaded
                if (
                    parent.type == "variable_declarator" and parent.child_by_field_name("name") == node
                    and _made_here(parent.child_by_field_name("value"), root)
                ):
                    continue  # `const require = createRequire(import.meta.url)`: each use is judged as `require`'s
                if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                    arguments = mock_stubs.ts_arguments(parent)
                    specs = _folded_specs(arguments[0], root, path) if arguments else None
                    if specs is None or any(spec in _LOADER_RUNNERS for spec in specs):
                        unknown = _doubted(doubts, node)
                        continue
                    found.extend(specs)
                    continue
                if parent.type == "import_require_clause":
                    string = next((c for c in parent.named_children if c.type == "string"), None)
                    spec = ts_mock_config.plain_string(string) if string is not None else None
                    if spec is None or spec in _LOADER_RUNNERS:
                        unknown = _doubted(doubts, node)
                        continue
                    found.append(spec)
                    continue
                if _require_spelled_only(node, root):
                    continue
            elif name == "require" and kind == "property_identifier" and _require_property_spelled_only(node):
                continue
            unknown = _doubted(doubts, node)
            continue
        elif kind == "member_expression":
            obj = _stripped(node.child_by_field_name("object"))
            prop = node.child_by_field_name("property")
            if _import_meta(obj) and (prop is None or _text(prop) not in _INERT_META):
                unknown = _doubted(doubts, node)  # `import.meta.glob`, `(import.meta as any).glob`
                continue
    return found, unknown


def _import_meta(node: Node | None) -> bool:
    """Whether ``node`` is ``import.meta`` (``new.target`` is the other meta
    property, and its members load nothing)."""
    return node is not None and node.type == "meta_property" and any(c.type == "import" for c in node.children)


#: Members of a loader that load, hand it on or reach a module's registry:
#: ``require.cache``/``main``/``extensions``, ``Function.prototype``'s
#: ``call``/``apply``/``bind`` and ``constructor`` (``Function`` itself).
_LOADER_MEMBERS = frozenset({"call", "apply", "bind", "cache", "main", "extensions", "constructor", "require", "_load"})
#: Declarations whose ``name`` is a property name: no value is read there.
_NAMED_MEMBERS = frozenset(
    {
        "property_signature", "method_signature", "abstract_method_signature", "public_field_definition",
        "method_definition", "field_definition",
    }
)


def _require_spelled_only(node: Node, root: Node) -> bool:
    """Whether an identifier ``require`` (not called, not ``.resolve``d)
    reads no loader: in a type (``(exports, require: NodeRequire) => void``),
    under ``typeof``, as ``require.main`` compared (``require.main ===
    module``), or a parameter of a class or object method with every use of
    it (``setApproval(require = true)``): a loader reaches that parameter
    only through a caller handing one on, which is a doubt where it is
    written. A callback's parameter (``define(["require"], function
    (require) {…})``) is the loader its caller passes, and stays a doubt."""
    from flag_cleanup import ts_table_reads

    if ts_table_reads.type_only(node) or cross_file_ts._in_type(node):
        return True
    parent = node.parent
    if parent is not None and parent.type == "unary_expression":
        operator = parent.child_by_field_name("operator")
        if operator is not None and _text(operator) == "typeof":
            return True
    if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == node:
        prop = parent.child_by_field_name("property")
        compared = _outermost(parent).parent
        if (
            prop is not None and _text(prop) == "main" and compared is not None and compared.type == "binary_expression"
            and _text(compared.child_by_field_name("operator") or compared) in ("===", "!==", "==", "!=")
        ):
            return True  # `require.main === module`: is this file the entry point
    binding = _binding_in_scope(node, ts_scope.bindings(root, "require"))
    holder = binding.parent if binding is not None else None
    if holder is None or holder.type not in ("required_parameter", "optional_parameter") or holder.child_by_field_name("pattern") != binding:
        return False
    function = holder.parent.parent if holder.parent is not None and holder.parent.type == "formal_parameters" else None
    return function is not None and function.type == "method_definition"


def _require_property_spelled_only(node: Node) -> bool:
    """Whether a property named ``require`` reads no loader: a property's
    or a method's name in a declaration, a type or an object literal's key
    (``{ require: ["a"] }``), or a member ``x.require`` whose value is
    neither called nor handed on (:func:`_member_value_inert`:
    ``p.require?.length``, ``p.require?.includes(k)``), or a call of a method
    of the class's or object's own (``this.require(id)`` beside ``private
    require(id)``). Called, written (``Module.prototype.require = …``), read
    for a loader's own members (``.cache``, ``.call``) or handed on, it may
    be ``module.require`` and stays a doubt."""
    from flag_cleanup import ts_table_reads

    parent = node.parent
    if parent is None:
        return False
    if ts_table_reads.type_only(node) or cross_file_ts._in_type(node):
        return True
    if parent.type in _NAMED_MEMBERS and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "pair" and parent.child_by_field_name("key") == node:
        return True  # its value is judged on its own
    if parent.type != "member_expression" or parent.child_by_field_name("property") != node:
        return False
    return _member_value_inert(parent) or _own_method_call(parent, _text(node))


def _member_value_inert(member: Node) -> bool:
    """Whether the value of ``member`` is only looked at: the object of a
    named member access other than a loader's own (:data:`_LOADER_MEMBERS`),
    the operand of ``typeof``/``void``/``!`` or of a comparison, or a
    condition, or the left of ``??``/``||`` with an array or object literal
    default whose result is itself only looked at. Anything else (a call, a
    write, a computed member, an argument, a binding) may run or hand on
    what it holds."""
    outer = _outermost(member)
    parent = outer.parent
    if parent is None:
        return False
    if parent.type == "member_expression" and parent.child_by_field_name("object") == outer:
        prop = parent.child_by_field_name("property")
        return prop is not None and prop.type == "property_identifier" and _text(prop) not in _LOADER_MEMBERS
    if parent.type == "unary_expression":
        operator = parent.child_by_field_name("operator")
        return operator is not None and _text(operator) in ("typeof", "void", "!")
    if parent.type == "binary_expression":
        operator = parent.child_by_field_name("operator")
        if operator is not None and _text(operator) in ("??", "||") and parent.child_by_field_name("left") == outer:
            # `(p.require ?? []).every(…)`: a list with a list default, read
            # by a named member like the value itself
            fallback = _stripped(parent.child_by_field_name("right"))
            return fallback is not None and fallback.type in ("array", "object") and _member_value_inert(parent)
        return operator is not None and _text(operator) in _COMPARISONS
    if parent.type in ("if_statement", "while_statement", "do_statement", "ternary_expression"):
        return parent.child_by_field_name("condition") == outer
    return False


#: What gives ``this`` a value of its own.
_THIS_BINDERS = frozenset(
    {
        "method_definition", "function_declaration", "function_expression", "function", "generator_function",
        "generator_function_declaration", "class_body", "class_static_block", "program",
    }
)


def _own_method_call(member: Node, name: str) -> bool:
    """Whether ``member`` is ``this.<name>(…)`` called directly inside a
    method of a class (or object literal) that declares ``<name>`` itself:
    the call reaches that declaration, not ``module.require``."""
    obj = _stripped(member.child_by_field_name("object"))
    call = _outermost(member).parent
    if obj is None or obj.type != "this" or call is None or call.type != "call_expression":
        return False
    if call.child_by_field_name("function") != _outermost(member):
        return False
    scope = member.parent
    while scope is not None and scope.type not in _THIS_BINDERS:
        scope = scope.parent  # an arrow function keeps the method's `this`
    if scope is None or scope.type != "method_definition" or scope.parent is None:
        return False
    owner = scope.parent
    for declared in owner.named_children:
        key = declared.child_by_field_name("key" if declared.type == "pair" else "name")
        if declared.type in (*_NAMED_MEMBERS, "pair") and key is not None and key.type == "property_identifier" and _text(key) == name:
            return True
    return False


def _doubted(doubts: list[Node] | None, node: Node) -> bool:
    if doubts is not None:
        doubts.append(node)
    return True


#: Node's own module system, the only place ``createRequire`` is taken from.
_MODULE_BUILTINS = frozenset({"module", "node:module"})


def _module_builtin_load(node: Node | None) -> bool:
    """Whether ``node`` (casts and ``await`` aside) is ``require("module")``,
    ``require("node:module")`` or ``import()`` of either, with a literal."""
    while node is not None and (node.type in wt._TRANSPARENT or node.type == "await_expression"):
        node = node.named_children[-1] if node.named_children else None
    if node is None or node.type != "call_expression":
        return False
    function = node.child_by_field_name("function")
    if function is None or not (function.type == "import" or (function.type == "identifier" and _text(function) == "require")):
        return False
    arguments = mock_stubs.ts_arguments(node)
    return len(arguments) == 1 and ts_mock_config.plain_string(arguments[0]) in _MODULE_BUILTINS


def _takes_create_require(binding: Node) -> bool:
    """Whether ``binding`` (an identifier ``createRequire`` the file binds)
    takes Node's own ``createRequire``: an unaliased import of it from
    ``module``/``node:module``, or a shorthand destructuring of it from
    ``require()``/``import()`` of either."""
    parent = binding.parent
    if parent is not None and parent.type == "import_specifier":
        if parent.child_by_field_name("name") != binding or parent.child_by_field_name("alias") is not None:
            return False
        statement = parent
        while statement is not None and statement.type != "import_statement":
            statement = statement.parent
        source = statement.child_by_field_name("source") if statement is not None else None
        return source is not None and ts_mock_config.plain_string(source) in _MODULE_BUILTINS
    if binding.type == "shorthand_property_identifier_pattern" and parent is not None and parent.type == "object_pattern":
        declarator = parent.parent
        return (
            declarator is not None and declarator.type == "variable_declarator"
            and declarator.child_by_field_name("name") == parent
            and _module_builtin_load(declarator.child_by_field_name("value"))
        )
    return False


def _create_require_callee(function: Node | None, root: Node) -> bool:
    """Whether ``function`` names Node's ``createRequire``: the name the file
    binds once, by :func:`_takes_create_require`, or the member taken off
    ``require("module")`` (``require("node:module").createRequire``)."""
    if function is None:
        return False
    if function.type == "member_expression":
        prop = function.child_by_field_name("property")
        return (
            prop is not None and _text(prop) == "createRequire"
            and _module_builtin_load(function.child_by_field_name("object"))
        )
    if function.type != "identifier" or _text(function) != "createRequire":
        return False
    bound = [b for b in ts_syntax.all_binding_nodes(root) if _text(b) == "createRequire"]
    return len(bound) == 1 and _takes_create_require(bound[0])


def _create_require_doubts(
    node: Node, root: Node, path: str | None, found: list[str], made: list[Node] | None = None
) -> list[Node]:
    """``createRequire`` spelled at ``node``: the nodes that leave a load the
    walk cannot read, each literal it does read added to ``found``, and each
    call of a ``require`` it made that loads one added to ``made``.

    Its binding (:func:`_takes_create_require`) loads nothing; a type
    position neither. A call of Node's ``createRequire``
    (:func:`_create_require_callee`) from a base naming this file itself
    (:func:`_names_this_file`) makes a ``require`` that resolves as this
    file's own does, judged by :func:`_made_loader_doubts`. Any other
    spelling (renamed, handed on, taken off a namespace, called from another
    base, a ``createRequire`` the file declares or imports from elsewhere)
    makes a loader this does not follow."""
    from flag_cleanup import ts_table_reads

    parent = node.parent
    if parent is None or ts_table_reads.type_only(node) or cross_file_ts._in_type(node):
        return []
    if node.type == "shorthand_property_identifier_pattern" or (
        parent.type == "import_specifier" and parent.child_by_field_name("name") == node
    ):
        return [] if _takes_create_require(node) else [node]
    reference = node
    if node.type == "property_identifier" and parent.type == "member_expression" and parent.child_by_field_name("property") == node:
        reference = parent
    elif node.type != "identifier":
        return [node]
    call = reference.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != reference:
        return [node]
    if not _create_require_callee(reference, root):
        return [call]
    arguments = mock_stubs.ts_arguments(call)
    if len(arguments) != 1 or not _names_this_file(arguments[0], root):
        return [call]
    return _made_loader_doubts(call, root, path, found, set(), made)


def _made_loader_doubts(
    made_by: Node, root: Node, path: str | None, found: list[str], followed: set[str], made: list[Node] | None = None
) -> list[Node]:
    """``made_by`` evaluates to a ``require`` that ``createRequire`` made from
    this file. Called at once with one literal, it loads that literal, as
    ``require`` would (the call goes to ``made``, so every consumer of loads
    reads it as one); asked to ``resolve``, it loads nothing. Bound by a
    ``const`` (not exported) to a name the file binds once, each use of the
    name is judged the same way; bound as ``require``, each use is judged
    where :func:`_known_loads` meets ``require``. Anything else (a computed
    argument, ``.cache``, handed on, exported) can load any module."""
    from flag_cleanup import ts_table_reads

    parent = made_by.parent
    if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == made_by:
        arguments = mock_stubs.ts_arguments(parent)
        spec = _folded_spec(arguments[0], root, path) if len(arguments) == 1 else None
        if spec is None or spec in _LOADER_RUNNERS:
            return [parent]
        found.append(spec)
        if made is not None:
            made.append(parent)
        return []
    if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == made_by:
        prop = parent.child_by_field_name("property")
        if prop is not None and _text(prop) == "resolve":
            return []  # a path, nothing loaded
        return [made_by]
    declaration = parent.parent if parent is not None else None
    if (
        parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != made_by
        or declaration is None or declaration.type != "lexical_declaration"
        or not any(c.type == "const" for c in declaration.children)
        or (declaration.parent is not None and declaration.parent.type == "export_statement")
    ):
        return [made_by]
    target = parent.child_by_field_name("name")
    if target is None or target.type != "identifier":
        return [made_by]
    local = _text(target)
    if local == "require" or local in followed:
        return []  # `require`: judged wherever it is spelled
    if [_text(b) for b in ts_syntax.all_binding_nodes(root)].count(local) != 1:
        return [made_by]  # shadowed somewhere: a use may be another binding's
    followed.add(local)
    held: list[Node] = []
    for use in cross_file_keys.walk(root):
        if use.type not in ("identifier", "shorthand_property_identifier") or _text(use) != local or use.id == target.id:
            continue
        if use.type == "shorthand_property_identifier":
            held.append(use)  # `{ req }`: handed on
            continue
        if ts_table_reads.type_only(use):
            continue
        held += _made_loader_doubts(use, root, path, found, followed, made)
    return held


def _made_here(value: Node | None, root: Node) -> bool:
    """Whether ``value`` is Node's ``createRequire(<this file>)`` (casts aside)."""
    value = _stripped(value)
    if value is None or value.type != "call_expression":
        return False
    if not _create_require_callee(value.child_by_field_name("function"), root):
        return False
    arguments = mock_stubs.ts_arguments(value)
    return len(arguments) == 1 and _names_this_file(arguments[0], root)


def made_load_ids(root: Node) -> frozenset[int]:
    """:func:`_made_loads` for a bare tree (no ``File`` to keep it on)."""
    made: list[Node] = []
    _known_loads(root, made=made)
    return frozenset(n.id for n in made)


def _made_loads(file: ts_scope.File) -> frozenset[int]:
    """The ids of the calls in ``file`` that load a literal through a
    ``require`` ``createRequire`` made: loads like ``require("…")`` for
    every consumer that binds or follows a load."""
    kept = file.__dict__.get("_made_loads")
    if kept is None:
        made: list[Node] = []
        _known_loads(file.root, path=file.path, made=made)
        kept = file.__dict__["_made_loads"] = frozenset(n.id for n in made)
    return kept


def _names_this_file(node: Node, root: Node, depth: int = 0) -> bool:
    """Whether ``node`` names this file's own location, as a base
    ``createRequire`` resolves from: ``import.meta.url`` where nothing writes
    through ``import.meta`` or hands it on, ``__filename`` where the file
    neither binds nor writes that name, a conditional choosing between two
    such bases (``typeof __filename === "string" ? __filename :
    import.meta.url``), or a name a single ``const`` binds to one. A file
    holding ``with`` names nothing for sure."""
    node = _stripped(node)
    if node is None or depth > 1:
        return False
    if node.type == "ternary_expression":
        consequence, alternative = node.child_by_field_name("consequence"), node.child_by_field_name("alternative")
        return (
            consequence is not None and alternative is not None
            and _names_this_file(consequence, root, depth) and _names_this_file(alternative, root, depth)
        )
    if node.type == "member_expression":
        obj, prop = _stripped(node.child_by_field_name("object")), node.child_by_field_name("property")
        return (
            _import_meta(obj) and prop is not None and _text(prop) == "url"
            and _meta_untouched(root)
        )
    if node.type != "identifier":
        return False
    name = _text(node)
    bound = [b for b in ts_syntax.all_binding_nodes(root) if _text(b) == name]
    if name == "__filename":
        return not bound and _name_unwritten(root, name)
    if len(bound) != 1:
        return False
    declarator = bound[0].parent
    declaration = declarator.parent if declarator is not None else None
    if (
        declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != bound[0]
        or declaration is None or declaration.type != "lexical_declaration"
        or not any(c.type == "const" for c in declaration.children)
    ):
        return False
    value = declarator.child_by_field_name("value")
    return value is not None and _names_this_file(value, root, depth + 1)


def _meta_untouched(root: Node) -> bool:
    """Whether every ``import.meta`` in the file is read only as the object
    of a member access that is not written (``import.meta.url``), and the
    file holds no ``with``."""
    from flag_cleanup.ts_table_importers import _written

    for node in cross_file_keys.walk(root):
        if node.type == "with_statement":
            return False
        if node.type != "meta_property":
            continue
        child, parent = node, node.parent
        while parent is not None and parent.type in wt._TRANSPARENT:
            child, parent = parent, parent.parent
        if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != child:
            return False
        if _written(parent):
            return False
    return True


def _name_unwritten(root: Node, name: str) -> bool:
    """Whether the file never writes ``name``, never spells it as a member
    or a string (``globalThis.__filename = …``, ``defineProperty(g,
    "__filename", …)``: a free name in an ES module is the global's), and
    holds no ``with``."""
    from flag_cleanup.ts_table_importers import _written

    for node in cross_file_keys.walk(root):
        if node.type == "with_statement":
            return False
        if node.type == "property_identifier" and _text(node) == name:
            return False
        if node.type in ("string", "template_string") and name in _text(node):
            return False
        if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) == name and (
            node.type != "identifier" or _written(node)
        ):
            return False
    return True


def _resolves_only(require: Node) -> bool:
    """``require`` as the object of ``require.resolve`` (or
    ``require.resolve.paths``): it answers a path and loads nothing. Loading
    that path takes another call, read on its own."""
    member = require.parent
    if member is None or member.type != "member_expression" or member.child_by_field_name("object") != require:
        return False
    prop = member.child_by_field_name("property")
    return prop is not None and _text(prop) == "resolve"


#: The modules whose `join`/`resolve` the folder evaluates.
_PATH_MODULES = frozenset({"path", "node:path"})


def _path_bindings(root: Node) -> tuple[frozenset[str], frozenset[str]]:
    """``(objects, functions)``: the names a top-level import or ``require``
    binds Node's ``path`` module to (``import path from "path"``, ``import *
    as p``, ``const path = require("node:path")``), and its ``join``/
    ``resolve`` taken by name (``import { join } from "path"``)."""
    objects: set[str] = set()
    functions: set[str] = set()
    for statement in root.named_children:
        if statement.type == "import_statement":
            source = statement.child_by_field_name("source")
            if ts_mock_config.plain_string(source) not in _PATH_MODULES:
                continue
            clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
            for part in clause.named_children if clause is not None else ():
                if part.type == "identifier":
                    objects.add(_text(part))
                elif part.type == "namespace_import":
                    objects.update(_text(c) for c in part.named_children if c.type == "identifier")
                elif part.type == "named_imports":
                    for spec in part.named_children:
                        name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                        if spec.type == "import_specifier" and name is not None and _text(name) in ("join", "resolve"):
                            functions.add(_text(alias if alias is not None else name) + "\0" + _text(name))
        elif statement.type == "lexical_declaration":
            for declarator in statement.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name, value = declarator.child_by_field_name("name"), declarator.child_by_field_name("value")
                if (
                    name is not None and name.type == "identifier" and value is not None and value.type == "call_expression"
                    and _text(value.child_by_field_name("function") or value) == "require"
                ):
                    arguments = mock_stubs.ts_arguments(value)
                    if arguments and ts_mock_config.plain_string(arguments[0]) in _PATH_MODULES:
                        objects.add(_text(name))
    return frozenset(objects), frozenset(functions)


def _folded(node: Node | None, root: Node, path: str | None, depth: int = 0) -> str | None:
    """The string ``node`` builds when it is built only from literals, else
    ``None``: a string, ``+`` of folded strings, a template whose holes fold,
    ``[…].join(sep)`` of folded strings, ``path.join``/``path.resolve`` (Node's
    ``path``, bound by an import or ``require``) of folded strings,
    ``__dirname`` and ``import.meta.dirname`` (the file's own directory, only
    when ``path`` is known and the name is not bound in the file), and a
    ``const`` the file declares once whose value folds. Anything else (a
    variable, any other call) is dynamic."""
    node = _stripped(node)
    if node is None or depth > 8:
        return None
    kind = node.type
    if kind == "string":
        return ts_mock_config.plain_string(node)
    if kind == "template_string":
        parts: list[str] = []
        for child in node.named_children:
            if child.type == "string_fragment":
                parts.append(_text(child))
            elif child.type == "template_substitution":
                inner = next((c for c in child.named_children if c.type != "comment"), None)
                value = _folded(inner, root, path, depth + 1)
                if value is None:
                    return None
                parts.append(value)
            else:
                return None  # an escape sequence: not the text it shows
        return "".join(parts)
    if kind == "binary_expression":
        operator = node.child_by_field_name("operator")
        if operator is None or _text(operator) != "+":
            return None
        left = _folded(node.child_by_field_name("left"), root, path, depth + 1)
        right = _folded(node.child_by_field_name("right"), root, path, depth + 1) if left is not None else None
        return left + right if right is not None else None
    if kind == "identifier":
        name = _text(node)
        bound = ts_scope.bindings(root, name)
        if name == "__dirname" and not bound:
            return os.path.dirname(os.path.abspath(path)) if path else None
        binding = _binding_in_scope(node, bound)
        declarator = binding.parent if binding is not None else None
        if (
            declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != binding
            or declarator.parent is None or declarator.parent.type != "lexical_declaration"
            or not _text(declarator.parent).startswith("const")
        ):
            return None
        return _folded(declarator.child_by_field_name("value"), root, path, depth + 1)
    if kind == "member_expression":
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        if _import_meta(_stripped(obj)) and prop is not None and _text(prop) == "dirname":
            return os.path.dirname(os.path.abspath(path)) if path else None
        return None
    if kind != "call_expression":
        return None
    function = _stripped(node.child_by_field_name("function"))
    arguments = mock_stubs.ts_arguments(node)
    if function is None:
        return None
    if function.type == "member_expression":
        receiver, prop = _stripped(function.child_by_field_name("object")), function.child_by_field_name("property")
        method = _text(prop) if prop is not None else ""
        if receiver is not None and receiver.type == "array" and method == "join" and len(arguments) <= 1:
            items = [_folded(c, root, path, depth + 1) for c in receiver.named_children if c.type != "comment"]
            separator = _folded(arguments[0], root, path, depth + 1) if arguments else ","
            if separator is None or any(i is None for i in items):
                return None
            return separator.join(items)  # type: ignore[arg-type]
        objects, _functions = _path_bindings(root)
        if (
            receiver is not None and receiver.type == "identifier" and _text(receiver) in objects and method in ("join", "resolve")
            and _top_binding_in_scope(receiver, root)
        ):
            return _path_call(method, arguments, root, path, depth)
        return None
    if function.type == "identifier":
        _objects, functions = _path_bindings(root)
        for entry in functions:
            local, imported = entry.split("\0")
            if local == _text(function) and _top_binding_in_scope(function, root):
                return _path_call(imported, arguments, root, path, depth)
    return None


def _binding_in_scope(use: Node, bound: list[Node]) -> Node | None:
    """The one declaration of ``use``'s name whose scope holds ``use``: of
    those, the innermost, and ``None`` when two share it, none holds it, or
    an assignment also binds the name (a ``let`` written later)."""
    holding: list[tuple[Node, Node]] = []
    for binding in bound:
        parent = binding.parent
        if parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression"):
            return None
        scope = parent
        while scope is not None and scope.type not in _BINDING_SCOPES:
            scope = scope.parent
        if scope is not None and scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte:
            holding.append((scope, binding))
    if not holding:
        return None
    innermost = max(scope.start_byte for scope, _b in holding)
    picked = [b for scope, b in holding if scope.start_byte == innermost]
    return picked[0] if len(picked) == 1 else None


def _top_binding_in_scope(use: Node, root: Node) -> bool:
    """Whether the binding in scope at ``use`` is the file's top-level one
    (the import or ``require`` of Node's ``path``), not a local shadowing it."""
    binding = _binding_in_scope(use, ts_scope.bindings(root, _text(use)))
    if binding is None:
        return False
    node = binding.parent
    while node is not None and node.type not in _BINDING_SCOPES:
        node = node.parent
    return node is not None and node.type == "program"


def _folded_spec(node: Node | None, root: Node, path: str | None) -> str | None:
    """:func:`_folded` as a specifier: an absolute path it builds
    (``path.join(__dirname, "x")``) is spelled relative to the file, which is
    the same file to Node and the form the resolvers read."""
    value = _folded(node, root, path)
    if value is None or not path or not os.path.isabs(value):
        return value
    relative = os.path.relpath(value, os.path.dirname(os.path.abspath(path)))
    return relative if relative.startswith("..") else "./" + relative


def _folded_specs(node: Node | None, root: Node, path: str | None, depth: int = 0) -> list[str] | None:
    """The specifiers a load's argument may name: :func:`_folded_spec`'s one,
    or each branch of a conditional whose every branch is a string literal
    (a substitution-free template included) or such a conditional itself
    (``native ? "./a.ts" : web ? "./a.web.ts" : "./a"``). A conditional with
    any other branch is ``None``: computed."""
    stripped = _stripped(node)
    if stripped is None or stripped.type != "ternary_expression":
        spec = _folded_spec(node, root, path)
        return None if spec is None else [spec]
    if depth > 8:
        return None
    specs: list[str] = []
    for field in ("consequence", "alternative"):
        branch = _stripped(stripped.child_by_field_name(field))
        if branch is None:
            return None
        if branch.type == "ternary_expression":
            inner = _folded_specs(branch, root, path, depth + 1)
        elif branch.type == "string" or (
            branch.type == "template_string" and all(c.type == "string_fragment" for c in branch.named_children)
        ):
            spec = _folded_spec(branch, root, path)
            inner = None if spec is None else [spec]
        else:
            inner = None
        if inner is None:
            return None
        specs += inner
    return specs


def _path_call(method: str, arguments: list[Node], root: Node, path: str | None, depth: int) -> str | None:
    values = [_folded(a, root, path, depth + 1) for a in arguments]
    if not values or any(v is None for v in values):
        return None
    if method == "join":
        return os.path.normpath(os.path.join(*values))  # type: ignore[arg-type]
    absolute = next((i for i in range(len(values) - 1, -1, -1) if os.path.isabs(values[i])), None)  # type: ignore[arg-type]
    if absolute is None:
        return None  # `path.resolve` of relative parts starts at the process's directory
    return os.path.normpath(os.path.join(*values[absolute:]))  # type: ignore[arg-type]


def _unfollowed_load(root: Node) -> bool:
    """Whether a parsed script may load a module its literal specifiers do
    not name (:func:`_known_loads`' doubt). A string, template or comment
    that only spells ``import(x)`` is no load."""
    return _known_loads(root)[1]


def _runner_objects(root: Node) -> frozenset[str]:
    """The names ``root`` reaches a runner object carrying the loaders by,
    as the judgment (:class:`_MockApi`) tracks them: the globals ``vi``,
    ``jest`` and ``vitest`` the file does not bind, and what a top-level
    ``import`` binds from a runner module (``vi as v``, a namespace, a
    default)."""
    spelled = root.text or b""  # root-text-ok: a word search, no offsets
    # A binding of `vi` is an identifier token spelled `vi`, so the name as a
    # whole word: `view` or `provider` binds none.
    spelled_globals = [g for g in _RUNNER_GLOBALS if _RUNNER_WORDS[g].search(spelled)]
    bound = ts_scope.bindings_of(root, spelled_globals) if spelled_globals else {}
    names = {g for g in _RUNNER_GLOBALS if g not in bound or not bound[g]}
    for statement in root.named_children:
        if statement.type != "import_statement" or any(c.type == "type" for c in statement.children):
            continue
        source = statement.child_by_field_name("source")
        exports = _LOADER_RUNNERS.get(ts_mock_config.plain_string(source) or "") if source is not None else None
        if exports is None:
            continue
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        for part in clause.named_children if clause is not None else ():
            if part.type == "identifier":
                names.add(_text(part))  # a default import
            elif part.type == "namespace_import":
                names.update(_text(c) for c in part.named_children if c.type == "identifier")
            elif part.type == "named_imports":
                for spec in part.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                    if name is not None and _text(name) in exports:
                        names.add(_text(alias if alias is not None else name))
    return frozenset(names)


def _stripped(node: Node | None) -> Node | None:
    while node is not None and node.type in wt._TRANSPARENT:
        node = wt._operand(node)
    return node


def _member_name(node: Node) -> tuple[bool, str | None]:
    """``(whether node is a member access, the member's name)``: a
    ``member_expression``'s property, a ``subscript_expression``'s literal
    index; ``None`` for a computed index."""
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return True, _text(prop) if prop is not None else None
    if node.type == "subscript_expression":
        index = node.child_by_field_name("index")
        return True, ts_mock_config.plain_string(index) if index is not None else None
    return False, None


def _member_root(node: Node) -> Node | None:
    """The expression a member chain starts from (``vi`` in ``(vi as any).a[b]``)."""
    current = _stripped(node)
    while current is not None and current.type in ("member_expression", "subscript_expression"):
        current = _stripped(current.child_by_field_name("object"))
    return current


def _direct_call_arguments(member: Node, reparse: bool = False) -> list[Node] | None:
    """The arguments ``member`` is called with directly, under an ``await``
    or through the two parses of a generic call (``await v.importActual<T>("x")``
    is a call whose function is ``await v.importActual``, and
    ``v.importActual<typeof import("x")>("x")`` two comparisons). With
    ``reparse``, also the comparisons a member follows
    (``v.importActual<…>("x").m``, :func:`_reparsed_generic_call`)."""
    callee = member
    if callee.parent is not None and callee.parent.type == "await_expression":
        callee = callee.parent
    parent = callee.parent
    if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == callee:
        return mock_stubs.ts_arguments(parent)
    outer = parent.parent if parent is not None else None
    if (
        parent is not None and outer is not None and parent.type == outer.type == "binary_expression"
        and parent.child_by_field_name("left") == callee and outer.child_by_field_name("left") == parent
        and _text(parent.child_by_field_name("operator") or parent) == "<"
        and _text(outer.child_by_field_name("operator") or outer) == ">"
    ):
        right = outer.child_by_field_name("right")
        inner = next((c for c in right.named_children if c.type != "comment"), None) if right is not None else None
        if right is not None and right.type in ("member_expression", "call_expression") and reparse:
            return _reparsed_generic_call(callee, right)
        if right is None or right.type != "parenthesized_expression" or inner is None:
            return None
        return [c for c in inner.named_children if c.type != "comment"] if inner.type == "sequence_expression" else [inner]
    return None


def _reparsed_generic_call(callee: Node, right: Node) -> list[Node] | None:
    """The arguments of a generic call the grammar split into two
    comparisons with a member or call after it: as an object property's
    value, ``{ g: jest.requireActual<typeof import("x")>("x").g }`` reads as
    ``(… < typeof import("x")) > ("x").g`` in ``.ts`` and ``.tsx`` alike
    (engine 0.75.0's grammars). The exact bytes from ``callee`` to the
    parenthesized group that starts ``right`` are parsed again, alone, as
    ``.ts``, where a statement of one call parses as one. Only a parse with no
    error that is one call of ``callee``'s text with type arguments,
    covering every byte, whose first argument is a string, a
    substitution-free template or a conditional of those, counts; its
    arguments (nodes of that parse) are returned. Anything else is None."""
    group = right
    while group.type in ("member_expression", "call_expression", "subscript_expression"):
        nxt = group.child_by_field_name("object") if group.type != "call_expression" else group.child_by_field_name("function")
        if nxt is None:
            return None
        group = nxt
    if group.type != "parenthesized_expression":
        return None
    span = source_bytes.of(callee)[callee.start_byte : group.end_byte]
    try:
        reparsed = ts_syntax._parse(span.decode("utf-8"), "ts")
    except (UnicodeDecodeError, ValueError):
        return None
    if reparsed.has_error:
        return None
    statements = [c for c in reparsed.named_children if c.type != "comment"]
    if len(statements) != 1 or statements[0].type != "expression_statement":
        return None
    expressions = [c for c in statements[0].named_children if c.type != "comment"]
    if len(expressions) != 1 or expressions[0].type != "call_expression":
        return None
    call = expressions[0]
    function = call.child_by_field_name("function")
    if (
        call.start_byte != 0 or call.end_byte != len(span) or function is None
        or _text(function) != _text(callee) or call.child_by_field_name("type_arguments") is None
    ):
        return None
    arguments = mock_stubs.ts_arguments(call)
    if not arguments or not _literal_specifiers(arguments[0]):
        return None
    return arguments


def _literal_specifiers(node: Node | None, depth: int = 0) -> bool:
    """Whether ``node`` is a string, a substitution-free template, or a
    conditional every branch of which is one (no name, so nothing a
    reparsed node would look up in another tree)."""
    node = _stripped(node)
    if node is None or depth > 8:
        return False
    if node.type == "string":
        return True
    if node.type == "template_string":
        return all(c.type == "string_fragment" for c in node.named_children)
    if node.type == "ternary_expression":
        return all(_literal_specifiers(node.child_by_field_name(f), depth + 1) for f in ("consequence", "alternative"))
    return False


def _outermost(node: Node) -> Node:
    """``node`` with the ``as``/``satisfies``/``!``/parentheses around it."""
    while node.parent is not None and node.parent.type in wt._TRANSPARENT:
        node = node.parent
    return node


def _is_global(node: Node, root: Node, scopes: dict[str, list[Node]]) -> bool:
    """Whether ``node`` is the global object: ``globalThis``, ``window``,
    ``self``, ``global``, ``top``, ``parent`` or ``frames`` where no
    declaration around binds the name, or such a member of one
    (``window.window``, ``globalThis.self``, ``window["top"]``), casts stripped."""
    node = _stripped(node)
    if node is None:
        return False
    if node.type == "identifier":
        if _text(node) in _GLOBAL_ROOTS and not _bound_around(root, node, scopes):
            return True
        return _global_copy(node, root, scopes) is not None
    if node.type in ("member_expression", "subscript_expression"):
        name = _member_name(node)[1]
        obj = node.child_by_field_name("object")
        return name in _GLOBAL_ROOTS and obj is not None and _is_global(obj, root, scopes)
    return False


#: Binary operators whose value may be either operand.
_EITHER = frozenset({"??", "||", "&&"})


def _called(member: Node) -> bool:
    """Whether a member access is called, or its value reaches a call through
    a member chain (``window[k].call(…)``), a sequence's last operand
    (``(0, window[k])()``), ``??``/``||``/``&&``, a ternary's branch, or
    parentheses and casts (``new window[k]()``, ``(c ? window[k] : f)[n]()``)."""
    current = member
    while True:
        current = _outermost(current)
        parent = current.parent
        if parent is None:
            return False
        if parent.type in ("call_expression", "new_expression") and parent.child_by_field_name(
            "function" if parent.type == "call_expression" else "constructor"
        ) == current:
            return True
        if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == current:
            current = parent
            continue
        if parent.type == "sequence_expression":
            operands = [c for c in parent.named_children if c.type != "comment"]
            if operands and operands[-1] == current:
                current = parent
                continue
            return False
        if parent.type == "binary_expression":
            operator = parent.child_by_field_name("operator")
            if operator is not None and _text(operator) in _EITHER:
                current = parent
                continue
            return False
        if parent.type == "ternary_expression" and parent.child_by_field_name("condition") != current:
            current = parent
            continue
        return False


def _copy_declarator(declarator: Node, root: Node) -> bool:
    """Whether ``declarator`` binds one name by a ``const`` that is not
    exported, and nothing assigns that name anywhere in the file, so each
    identifier whose declaration in scope (:func:`_binding_in_scope`) it is
    reads this value."""
    declaration = declarator.parent
    target = declarator.child_by_field_name("name")
    if (
        target is None or target.type != "identifier" or declaration is None or declaration.type != "lexical_declaration"
        or not any(c.type == "const" for c in declaration.children)
        or (declaration.parent is not None and declaration.parent.type == "export_statement")
    ):
        return False
    return not any(
        b.parent is not None and b.parent.type in ("assignment_expression", "augmented_assignment_expression")
        for b in ts_scope.bindings(root, _text(target))
    )


def _copy_uses(target: Node, root: Node) -> list[Node]:
    """Every use of the name ``target`` declares (:func:`_copy_declarator`):
    each identifier whose declaration in scope it is, and each shorthand
    property spelling the name (``{ g }``, read as a use wherever it is),
    types aside."""
    from flag_cleanup import ts_table_reads

    name = _text(target)
    bound = ts_scope.bindings(root, name)
    uses: list[Node] = []
    for n in cross_file_keys.walk(root):
        if n.type not in ("identifier", "shorthand_property_identifier") or n.id == target.id or _text(n) != name:
            continue
        if n.type == "shorthand_property_identifier":
            uses.append(n)
        elif not (ts_table_reads.type_only(n) or wt._in_type(n)):
            binding = _binding_in_scope(n, bound)
            if binding.id == target.id if binding is not None else _holds(_declaration_scope(target), n):
                uses.append(n)  # two declarations in one scope: may be this one
    return uses


def _declaration_scope(binding: Node) -> Node | None:
    scope = binding.parent
    while scope is not None and scope.type not in _BINDING_SCOPES:
        scope = scope.parent
    return scope


def _holds(scope: Node | None, node: Node) -> bool:
    return scope is not None and scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte


def _global_copy(node: Node, root: Node, scopes: dict[str, list[Node]]) -> Node | None:
    """The declarator when ``node`` reads a copy of the global object: a
    ``const`` (:func:`_copy_declarator`), the declaration in scope at
    ``node``, whose value is the global object (``const holder = globalThis
    as { X?: unknown }``, or another copy). Each use is then judged as the
    global object is, by the walk."""
    if "\0copies" not in scopes:
        # One pass, by name: a `const` whose value is a global object's name,
        # a member chain from one, or another such name. Every member's
        # object is asked, so the rest is never looked up.
        found: dict[str, list[Node]] = {}
        for d in cross_file_keys.walk(root):
            target = d.child_by_field_name("name") if d.type == "variable_declarator" else None
            value = _stripped(d.child_by_field_name("value")) if target is not None else None
            if target is not None and target.type == "identifier" and value is not None:
                start = _member_root(value)
                if start is not None and start.type == "identifier":
                    found.setdefault(_text(start), []).append(d)
        names = set(_GLOBAL_ROOTS)
        pending = list(names)
        while pending:
            for d in found.get(pending.pop(), ()):
                name = _text(d.child_by_field_name("name") or d)
                if name not in names:
                    names.add(name)
                    pending.append(name)
        copies: dict[str, list[Node]] = {}
        for ds in found.values():
            for d in ds:
                held = _text(d.child_by_field_name("name") or d)
                if held in names:
                    copies.setdefault(held, []).append(d)
        scopes["\0copies"] = copies  # by the name each declares, in file order within a name
    name = _text(node)
    candidates = scopes["\0copies"].get(name, [])
    if not candidates:
        return None
    key = "\0bound:" + name
    if key not in scopes:
        # Every copy's name at once: one pass over the file, not one a name.
        for held, bound in ts_scope.bindings_of(root, scopes["\0copies"]).items():
            scopes.setdefault("\0bound:" + held, bound)
    if any(d.child_by_field_name("name") == node for d in candidates):
        return None  # the declaration itself
    binding = _binding_in_scope(node, scopes[key])
    if binding is not None:
        declarators = [d for d in candidates if d.child_by_field_name("name") == binding]
    else:  # two declarations share the scope at `node`: any copy among them may be the one
        declarators = [d for d in candidates if _holds(_declaration_scope(d.child_by_field_name("name") or d), node)]
    for declarator in declarators:
        memo = f"\0copy:{declarator.id}"
        if memo not in scopes:
            scopes[memo] = []  # a copy of itself is none
            if _is_global(declarator.child_by_field_name("value") or declarator, root, scopes) and _copy_declarator(declarator, root):
                scopes[memo] = [declarator]
        if scopes[memo]:
            return declarator
    return None


#: Names a destructuring of the global object may not take: a loader, the
#: global object again, or a way to a window.
_UNTAKEN = _GLOBAL_LOADERS | _GLOBAL_ROOTS | frozenset({"defaultView", "contentWindow", "opener", "content"})


def _named_destructuring(pattern: Node) -> bool:
    """Whether ``const {…} = globalThis`` takes only named members into plain
    names (``{ setTimeout: later, clearTimeout }``): each is a member read the
    walk judges by its name. A computed key, a rest, a nested pattern or a
    loader's or the global object's name (:data:`_UNTAKEN`) is a copy."""
    for entry in pattern.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "shorthand_property_identifier_pattern":
            key, value = entry, entry
        elif entry.type == "object_assignment_pattern":
            key = value = entry.child_by_field_name("left")
        elif entry.type == "pair_pattern":
            key, value = entry.child_by_field_name("key"), entry.child_by_field_name("value")
            if value is not None and value.type == "assignment_pattern":
                value = value.child_by_field_name("left")
        else:
            return False
        if key is None or key.type not in ("property_identifier", "shorthand_property_identifier_pattern"):
            return False
        if value is None or value.type not in ("identifier", "shorthand_property_identifier_pattern"):
            return False
        if _text(key) in _UNTAKEN:
            return False
    return True


#: Calls that read or write one member of their target by a key, and whose
#: result is not the target: a boolean, the member (``get``) or its
#: descriptor (``getOwnPropertyDescriptor``).
_KEYED_ACCESS = frozenset(
    {("Reflect", m) for m in ("get", "set", "has", "deleteProperty", "defineProperty", "getOwnPropertyDescriptor")}
    | {("Object", "getOwnPropertyDescriptor")}
)
#: Modules exporting a ``spyOn`` that replaces one member of its target.
_SPY_MODULES = frozenset({"@storybook/test", "storybook/test", "@vitest/spy", "tinyspy", "jest-mock"})


def _taken_without_handing_on(
    outer: Node, arguments: Node, root: Node, scopes: dict[str, list[Node]], path: str | None
) -> bool | None:
    """For the global object passed as an argument: ``False`` when the call
    only reads or writes one of its members or binds it as ``this`` to its
    own method, ``True`` when it reads a loader (``Reflect.get(globalThis,
    "vi")``) or calls a computed member (``Reflect.get(globalThis, k)(…)``),
    ``None`` when this does not know the call."""
    named = [c for c in arguments.named_children if c.type != "comment"]
    call = arguments.parent
    if not named or named[0] != outer or call is None or call.type != "call_expression":
        return None
    function = _stripped(call.child_by_field_name("function"))
    if function is None:
        return None
    if function.type == "identifier" and _text(function) == "spyOn":
        return False if _imported_from(function, root, _SPY_MODULES) else None  # `spyOn(window, "open")`
    if function.type != "member_expression":
        return None
    receiver = _stripped(function.child_by_field_name("object"))
    method = function.child_by_field_name("property")
    if receiver is None or method is None:
        return None
    if receiver.type == "identifier" and (_text(receiver), _text(method)) in _KEYED_ACCESS:
        if _bound_around(root, receiver, scopes):
            return None
        key = _folded(named[1], root, path) if len(named) > 1 else None
        if key is not None:
            return key in _UNTAKEN  # `Reflect.get(globalThis, "vi")` is `globalThis.vi`
        # `globalThis[k]`: a doubt only when called (`.value(…)` for a descriptor)
        return _text(method) in ("get", "getOwnPropertyDescriptor") and _called(call)
    if _text(method) in ("bind", "call", "apply") and receiver.type == "member_expression":
        own = receiver.child_by_field_name("property")
        if (
            own is not None and own.type == "property_identifier" and _text(own) not in _UNTAKEN
            and _is_global(receiver.child_by_field_name("object") or receiver, root, scopes)
        ):
            return False  # `globalThis.fetch.bind(globalThis)`: its own method's `this`
    if _text(method) in ("bind", "call", "apply") and receiver.type == "identifier" and _text(receiver) not in _UNTAKEN:
        if not _bound_around(root, receiver, scopes):
            return False  # `fetch.bind(globalThis)`: a global function is the global object's own method
        if _copied_global_method(receiver, root, scopes):
            return False  # `const originalFetch = globalThis.fetch; originalFetch.call(globalThis, …)`
    if _text(method) == "method" and (
        (receiver.type == "member_expression" and _member_name(receiver)[1] == "mock")
        or (receiver.type == "identifier" and _text(receiver) == "mock" and _imported_from(receiver, root, _NODE_TEST))
    ):
        return False  # `t.mock.method(globalThis, "fetch", …)`: Node's test runner replacing one member
    return None


_NODE_TEST = frozenset({"node:test"})


def _copied_global_method(name: Node, root: Node, scopes: dict[str, list[Node]]) -> bool:
    """Whether ``name`` reads a ``const`` (:func:`_copy_declarator`) whose
    value is a plain named member of the global object other than a loader
    (``const originalFetch = globalThis.fetch``): handing it the global
    object as ``this`` gives the method its own receiver back."""
    binding = _binding_in_scope(name, ts_scope.bindings(root, _text(name)))
    declarator = binding.parent if binding is not None else None
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != binding:
        return False
    value = _stripped(declarator.child_by_field_name("value"))
    if value is None or value.type != "member_expression":
        return False
    own = value.child_by_field_name("property")
    return (
        own is not None and own.type == "property_identifier" and _text(own) not in _UNTAKEN
        and _is_global(value.child_by_field_name("object") or value, root, scopes) and _copy_declarator(declarator, root)
    )


def _imported_from(name: Node, root: Node, modules: frozenset[str]) -> bool:
    """Whether the binding of ``name`` in scope is an unaliased import of that
    name from one of ``modules``."""
    binding = _binding_in_scope(name, ts_scope.bindings(root, _text(name)))
    specifier = binding.parent if binding is not None else None
    if specifier is None or specifier.type != "import_specifier" or specifier.child_by_field_name("alias") is not None:
        return False
    statement = specifier
    while statement is not None and statement.type != "import_statement":
        statement = statement.parent
    source = statement.child_by_field_name("source") if statement is not None else None
    return source is not None and ts_mock_config.plain_string(source) in modules


#: Test-library calls that read the global object they are handed and call
#: nothing on it by a computed name (``fireEvent.resize(window)``, ``expect(window)``).
_TEST_LIBRARIES = frozenset({"fireEvent", "expect", "screen", "within", "userEvent", "render"})


#: Calls that take the global object without handing it to code: a write
#: through it (``Object.defineProperty(window, "matchMedia", …)``).
_GLOBAL_TARGETS = frozenset({"Object.defineProperty", "Object.defineProperties", "Object.assign"})
_COMPARISONS = frozenset({"===", "!==", "==", "!=", "in", "instanceof"})


def _handed_on(
    node: Node, runners: frozenset[str], root: Node | None = None, scopes: dict[str, list[Node]] | None = None,
    path: str | None = None, depth: int = 0,
) -> bool:
    """Whether the global object (``node``: ``globalThis``, ``window``,
    ``self``, ``global``, or ``window.self``) is used other than as the
    object of a member access, ``typeof``, a type, a comparison, the target
    of ``Object.defineProperty``/``defineProperties``/``assign`` or a
    runner's ``spyOn``: a copy (``const g = globalThis``) reads members no
    walk sees, by computed names too.

    With ``root``, also none: a ``const`` copy every use of which is none
    either (:func:`_global_copy` makes the walk judge its members as the
    global object's), a destructuring of named members
    (:func:`_named_destructuring`), ``Reflect.get``/``set``/``has``/
    ``deleteProperty``/``defineProperty`` with it as the target
    (:func:`_reflected`), the ``this`` of its own named method
    (``globalThis.fetch.bind(globalThis)``, ``fetch.bind(globalThis)``), the target of an imported
    ``spyOn`` (:data:`_SPY_MODULES`), and a call of the name (a global
    object is not callable: ``frames(…)`` is some other ``frames``)."""
    if node.type == "identifier" and wt._in_type(node):
        return False
    outer = _outermost(node)
    parent = outer.parent
    if parent is None:
        return False
    if root is not None:
        scopes = {} if scopes is None else scopes
        if parent.type == "call_expression" and parent.child_by_field_name("function") == outer:
            return False
        if parent.type == "variable_declarator" and parent.child_by_field_name("value") == outer:
            target = parent.child_by_field_name("name")
            if target is not None and target.type == "object_pattern" and _named_destructuring(target):
                return False
            if target is not None and target.type == "identifier" and _copy_declarator(parent, root):
                return depth > 3 or any(
                    _handed_on(use, runners, root, scopes, path, depth + 1) for use in _copy_uses(target, root)
                )
        if parent.type == "arguments":
            verdict = _taken_without_handing_on(outer, parent, root, scopes, path)
            if verdict is not None:
                return verdict
            if _handed_to_a_dispatcher(outer, parent, root):
                return False
        if parent.type == "required_parameter" and parent.child_by_field_name("value") == outer:
            formal = parent.parent
            function = formal.parent if formal is not None and formal.type == "formal_parameters" else None
            if function is not None and _dispatches_only(function, parent.child_by_field_name("pattern")):
                return False  # `function send(t: EventTarget = window) { t.dispatchEvent(e) }`
    if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == outer:
        return False
    if parent.type == "unary_expression" and _text(parent).startswith(("typeof", "void")):
        return False
    if parent.type == "binary_expression":
        operator = parent.child_by_field_name("operator")
        if operator is not None and _text(operator) in _COMPARISONS:
            return False
    if parent.type == "arguments":
        call = parent.parent
        function = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        library = _member_root(function) if function is not None else None
        if library is not None and library.type == "identifier" and _text(library) in _TEST_LIBRARIES:
            return False
    if parent.type == "arguments" and parent.named_children and parent.named_children[0] == outer:
        call = parent.parent
        function = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        if function is not None:
            callee = "".join(_text(function).split())
            if callee in _GLOBAL_TARGETS and _outermost(call).parent is not None and _outermost(call).parent.type == "expression_statement":
                return False  # its value (the global object again) discarded
            receiver = function.child_by_field_name("object") if function.type == "member_expression" else None
            method = function.child_by_field_name("property") if function.type == "member_expression" else None
            if (
                receiver is not None and receiver.type == "identifier" and _text(receiver) in runners
                and method is not None and _text(method) == "spyOn"
            ):
                return False
    return True


#: Methods the global object may be the receiver of in a function it is
#: handed to (user ruling 2026-12-18). An ALLOW-list: each only fires or
#: registers event listeners (functions the checkout writes, which the walk
#: reads where they are written) and loads nothing itself. A name joins it
#: only with a reason it cannot run or load code: ``setTimeout`` (a string),
#: ``open``, ``postMessage``, ``importScripts`` can.
_DISPATCHERS = frozenset({"dispatchEvent", "addEventListener", "removeEventListener"})


def _dispatches_only(function: Node, param: Node | None) -> bool:
    """Whether ``param``, a plain-name parameter of ``function``, is only
    ever the receiver of a direct, non-optional call of a fixed-name method
    in :data:`_DISPATCHERS`: every mention of its name in the function (a
    shadowing one included), in its body and in the defaults of its other
    parameters (``g = target``), is that, so it is never read bare, bound
    again, written, spread, returned or handed on; and the function never
    mentions ``arguments``, which would hand it on by position."""
    if param is None or param.type != "identifier":
        return False
    name = _text(param)
    body = function.child_by_field_name("body")
    if body is None:
        return False
    mentions = []
    params = function.child_by_field_name("parameters")
    nodes = [*(cross_file_keys.walk(params) if params is not None else ()), *cross_file_keys.walk(body)]
    for node in nodes:
        if node == param:
            continue
        if node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            if _text(node) == "arguments":
                return False
            if _text(node) == name:
                mentions.append(node)
    for mention in mentions:
        member = mention.parent
        if mention.type != "identifier" or member is None or member.type != "member_expression":
            return False
        if member.child_by_field_name("object") != mention or any(c.type in ("optional_chain", "?.") for c in member.children):
            return False
        prop = member.child_by_field_name("property")
        call = member.parent
        if prop is None or prop.type != "property_identifier" or _text(prop) not in _DISPATCHERS:
            return False
        if call is None or call.type != "call_expression" or call.child_by_field_name("function") != member:
            return False
        if any(c.type in ("optional_chain", "?.") for c in call.children):
            return False
    return True


def _handed_to_a_dispatcher(outer: Node, arguments: Node, root: Node) -> bool:
    """Whether the global object is a plain argument (no spread) of a call,
    by its name, of the one function declaration of the file so named (never
    written, every mention of its name a direct call of it), whose parameter
    at that position only dispatches events (:func:`_dispatches_only`)."""
    call = arguments.parent
    if call is None or call.type != "call_expression" or any(c.type in ("optional_chain", "?.") for c in call.children):
        return False
    callee = call.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False
    named = [c for c in arguments.named_children if c.type != "comment"]
    if outer not in named or any(c.type == "spread_element" for c in named):
        return False
    index = named.index(outer)
    name = _text(callee)
    declarations: list[Node] = []
    for node in cross_file_keys.walk(root):
        if node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern") and _text(node) == name:
            parent = node.parent
            if parent is not None and parent.type == "function_declaration" and parent.child_by_field_name("name") == node:
                declarations.append(parent)
            elif not (parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node):
                return False  # written, read bare, handed on, or bound some other way
    if len(declarations) != 1:
        return False
    params = declarations[0].child_by_field_name("parameters")
    listed = [c for c in params.named_children if c.type != "comment"] if params is not None else []
    if index >= len(listed) or listed[index].type != "required_parameter":
        return False
    return _dispatches_only(declarations[0], listed[index].child_by_field_name("pattern"))


def _bound_around(root: Node, node: Node, scopes: dict[str, list[Node]]) -> bool:
    """Whether a declaration whose scope holds ``node`` binds its name (a
    local ``self`` or a ``window`` parameter is not the global). A ``var``
    is read as living in its block, which only makes fewer names bound."""
    name = _text(node)
    if name not in scopes:
        if "\0roots" not in scopes:  # the global object's names, all from one pass
            scopes["\0roots"] = ts_scope.bindings_of(root, _GLOBAL_ROOTS)  # type: ignore[assignment]
        roots: dict[str, list[Node]] = scopes["\0roots"]  # type: ignore[assignment]
        found = roots[name] if name in roots else ts_scope.bindings(root, name)
        scopes[name] = []
        sites = scopes.setdefault("\0sites", [])
        for bound in found:
            parent = bound.parent
            if parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression"):
                continue
            sites.append(bound)
            if _ambient(bound):
                continue
            scope = parent
            if parent is not None and parent.type in _NAMED_FUNCTIONS and parent.child_by_field_name("name") == bound:
                scope = parent.parent  # `function frames() {}` binds `frames` where it is declared
            while scope is not None and scope.type not in _BINDING_SCOPES:
                scope = scope.parent
            if scope is not None:
                scopes[name].append(scope)
    if any(site.id == node.id for site in scopes.get("\0sites", ())):
        return True  # the declaration itself (`const self = this`, a `window` parameter)
    return any(s.start_byte <= node.start_byte and node.end_byte <= s.end_byte for s in scopes[name])


#: Declarations binding their name in the scope around them, not their own.
_NAMED_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})

_BINDING_SCOPES = frozenset(
    {
        "program", "statement_block", "arrow_function", "function_declaration", "function_expression", "function",
        "method_definition", "generator_function", "generator_function_declaration", "for_statement",
        "for_in_statement", "catch_clause", "class_body", "switch_body",
    }
)


def _loader_doubt(
    node: Node, runners: frozenset[str], root: Node, system: list[bool], found: list[str],
    scopes: dict[str, list[Node]] | None = None, path: str | None = None,
) -> bool:
    """Whether ``node`` may load a module no literal names, read so that
    every spelling is covered by construction:

    * a runner loader's NAME (``importActual``, ``requireActual``,
      ``importMock``, ``requireMock``) anywhere but as the ``.member`` of a
      runner binding the judgment tracks (:func:`_runner_objects`) that a
      direct call with a literal first argument calls (then that literal is a
      load, added to ``found``): ``vi.importActual.call(vi, n)``,
      ``const { importActual } = vi``, ``vi["importActual"](n)``;
    * a runner object's module mock (``mock``, ``doMock``, …) other than
      called directly as its member (``vi["mock"](…)``, ``(0, vi.mock)(…)``);
    * a runner object (:func:`_runner_objects`) used other than as the
      object of a member access, an import or a type, or read by a computed
      member (``vi[k]``): a copy (``const v = vi``) carries the loaders
      under any name;
    * the global object's member ``vi``/``jest``/``vitest``/``System``/
      ``eval``/``Function``/``require``, a computed one that is called
      (``globalThis[k](…)``, ``window[k].importActual(…)``), and the global
      object handed on or copied (:func:`_handed_on`: ``const g = globalThis``);
    * ``System`` the file does not bind (SystemJS's ``System.import``);
    * code built from a string (:func:`_evaluates_code`), a function's
      ``constructor`` (``Function``) put to use included
      (:func:`_constructor_used`; a destructured one is
      :func:`_constructor_taken`, asked by :func:`_known_loads`)."""
    kind = node.type
    scopes = {} if scopes is None else scopes
    if _evaluates_code(node):
        # `eval("require(n)")`, `new Function("n", "return import(n)")`; but
        # `new Function(code)` over fixed text that loads nothing loads nothing.
        from flag_cleanup import ts_evaluated_code

        code = ts_evaluated_code.evaluated_code(node, root, path)
        return code is None or not ts_evaluated_code.loads_nothing(code)
    if kind in ("member_expression", "subscript_expression") and _constructor_used(node, root, path):
        return True  # `(() => {}).constructor(src)`: every function's constructor is `Function`
    if kind in ("member_expression", "subscript_expression"):
        is_member, name = _member_name(node)
        obj = _stripped(node.child_by_field_name("object"))
        if obj is not None and _is_global(obj, root, scopes):
            if name in _GLOBAL_LOADERS:
                return True
            if name is None and _called(node):
                return True  # `window[k](…)`, `globalThis[k].importActual(…)`; a plain read or write is none
            if name in _GLOBAL_ROOTS and _handed_on(node, runners, root, scopes, path):
                return True  # `const g = window.self`: a copy of the global object
        if kind == "subscript_expression" and name is None:
            root_node = _member_root(node)
            if root_node is not None and root_node.type == "identifier" and _text(root_node) in runners:
                return True
        if is_member and name in _RUNNER_LOADERS:
            # Known only on a receiver the judgment binds the result of
            # (`vi.importActual("./x")`, `v.importActual` for `vi as v`);
            # `V.vi.importActual`, `g.vi.importActual`, `(vi as any).importActual` are not.
            receiver = node.child_by_field_name("object")
            tracked = receiver is not None and receiver.type == "identifier" and _text(receiver) in runners
            arguments = _direct_call_arguments(node, reparse=True) if kind == "member_expression" and tracked else None
            specs = _folded_specs(arguments[0], root, path) if arguments else None
            if specs is None:
                return True
            found.extend(specs)  # a conditional of literals loads one of them: each counts
        elif is_member and name in _MODULE_MOCKS and obj is not None and obj.type == "identifier" and _text(obj) in runners:
            # `vi["mock"](…)`, `(0, vi.mock)(…)`, `const m = vi.mock`: a
            # module mock the mock walk does not see as one.
            return kind != "member_expression" or _direct_call_arguments(node) is None
        return False
    if kind in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "property_identifier"):
        name = _text(node)
        parent = node.parent
        if name in _RUNNER_LOADERS:
            # Only the member of a direct call with a literal, which the
            # member access itself answers.
            if kind == "identifier" and _factory_parameter(node, root, runners):
                return False  # `vi.mock("./m", async (importActual) => …)`: `importOriginal` by another name
            return not (kind == "property_identifier" and parent is not None and parent.type == "member_expression"
                        and parent.child_by_field_name("property") == node)
        if kind == "property_identifier":
            return False
        if name in _GLOBAL_ROOTS and kind != "shorthand_property_identifier_pattern":
            return _handed_on(node, runners, root, scopes, path) and not _bound_around(root, node, scopes)
        if name in runners:
            if parent is None or parent.type in _RUNNER_NAME_HOLDERS:
                return False
            outer = _outermost(node)
            if outer != node and outer.parent is not None and outer.parent.type in ("member_expression", "subscript_expression"):
                return _stripped(outer.parent.child_by_field_name("object")) != node  # `(vi as any).useFakeTimers()`
            if parent.type == "variable_declarator" and parent.child_by_field_name("name") == node and _ambient(parent):
                return False  # `declare const jest: …` names the global
            if parent.type == "variable_declarator" and parent.child_by_field_name("value") == node and _plain_keys(
                parent.child_by_field_name("name")
            ):
                return False  # `const { mock: m } = vi`: each key is read on its own
            if kind == "identifier" and parent.type in ("member_expression", "subscript_expression"):
                return _stripped(parent.child_by_field_name("object")) != node
            if parent.type == "unary_expression" and _text(parent).startswith(("typeof", "void")):
                return False  # `void vi`: read and discarded
            return True
        if name == "System" and kind != "shorthand_property_identifier_pattern":
            if not system:
                system.append(_binds_system(root))
            return not system[0]
    return False


def _constructor_used(member: Node, root: Node, path: str | None) -> bool:
    """Whether ``member`` reads ``constructor`` (a literal key, one built
    from literals, or one spelled with an escape) and puts it to a use that
    may run it: ``ts_async_reads.constructor_runs``, shared with the
    exact-member walk. A constructor read for ``.name``, compared, under
    ``typeof`` or switched on runs nothing."""
    from flag_cleanup import ts_async_reads

    return ts_async_reads.names_constructor(member, lambda index: _folded(index, root, path)) and ts_async_reads.constructor_runs(member)


def _constructor_taken(node: Node, root: Node, path: str | None) -> bool:
    """Whether a destructuring takes a value's ``constructor`` under a name
    (``const { constructor: make } = f``, ``({ constructor }) => …``): a
    ``Function`` the name may hold, by a key a literal names or builds."""
    if node.type == "shorthand_property_identifier_pattern":
        return _text(node) == "constructor"
    key = node.child_by_field_name("key")
    if key is None:
        return False
    if key.type == "computed_property_name":
        inner = next((c for c in key.named_children if c.type != "comment"), None)
        if inner is not None and inner.type in ("string", "template_string") and any(
            c.type == "escape_sequence" for c in inner.named_children
        ):
            return True
        return _folded(inner, root, path) == "constructor"
    if key.type == "string" and any(c.type == "escape_sequence" for c in key.named_children):
        return True
    return (ts_mock_config.plain_string(key) if key.type == "string" else _text(key)) == "constructor"


def _factory_parameter(node: Node, root: Node, runners: frozenset[str]) -> bool:
    """Whether the identifier ``node`` is, or names, a parameter of a module
    mock's factory (``vi.mock("./m", async (importActual) => …)``, on a
    runner object the judgment tracks): the runner passes it the loader of
    the mocked module itself (Vitest's ``importOriginal``), which the mock's
    own literal names. Spelled like a runner loader, it is no other one."""
    binding = _binding_in_scope(node, ts_scope.bindings(root, _text(node)))
    holder = binding.parent if binding is not None else None
    if holder is None or holder.type not in ("required_parameter", "optional_parameter") or holder.child_by_field_name("pattern") != binding:
        if binding is None or binding.parent is None or binding.parent.type not in ("arrow_function",):
            return False
        holder = binding  # `async importActual => …`
    params = holder.parent if holder.parent is not None and holder.parent.type == "formal_parameters" else holder
    factory = params.parent
    if factory is None or factory.type not in ("arrow_function", "function_expression", "function"):
        return False
    arguments = _outermost(factory).parent
    call = arguments.parent if arguments is not None and arguments.type == "arguments" else None
    if call is None or call.type != "call_expression":
        return False
    named = [c for c in arguments.named_children if c.type != "comment"]
    function = call.child_by_field_name("function")
    receiver = function.child_by_field_name("object") if function is not None and function.type == "member_expression" else None
    method = function.child_by_field_name("property") if function is not None and function.type == "member_expression" else None
    return (
        receiver is not None and receiver.type == "identifier" and _text(receiver) in runners
        and method is not None and _text(method) in ("mock", "doMock", "unstable_mockModule")
        and len(named) >= 2 and named[1] == _outermost(factory) and _folded(named[0], root, None) is not None
    )


def _plain_keys(pattern: Node | None) -> bool:
    """Whether a destructuring of a runner object takes only named keys that
    neither load nor mock a module (``{ fn, spyOn: spy }``; no computed key,
    no rest): each is then a member the walk reads by its name. A module
    mock taken off (``{ mock: m }``) could be called as ``m.call(…)``."""
    if pattern is None or pattern.type != "object_pattern":
        return False
    for entry in pattern.named_children:
        if entry.type == "comment":
            continue
        key = entry
        if entry.type == "pair_pattern":
            key = entry.child_by_field_name("key")
        elif entry.type == "object_assignment_pattern":
            key = entry.child_by_field_name("left")
        if key is None or key.type not in ("property_identifier", "shorthand_property_identifier_pattern"):
            return False
        if _text(key) in _MODULE_MOCKS or _text(key) in _RUNNER_LOADERS:
            return False
    return True


def _ambient(node: Node) -> bool:
    ancestor = node.parent
    while ancestor is not None and ancestor.type != "ambient_declaration":
        ancestor = ancestor.parent
    return ancestor is not None


def _binds_system(root: Node) -> bool:
    """Whether ``root`` binds ``System`` itself: an import or a declaration,
    not a ``declare`` (that names the global) nor an assignment to it."""
    for bound in ts_scope.bindings(root, "System"):
        parent = bound.parent
        if parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression"):
            continue
        if not _ambient(bound):
            return True
    return False


def _evaluates_code(node: Node) -> bool:
    """``eval`` or ``Function`` named anywhere but as a property key, the
    right side of ``instanceof``, a type matcher's argument or (``Function``)
    ``Function.prototype`` held or read for a named member other than its
    ``constructor`` (``ts_async_reads.function_prototype_inert``), or a
    ``.eval`` member (``globalThis.eval``):
    code built from a string, which can load anything (a direct ``eval`` in
    a CommonJS module or under Jest sees ``require``)."""
    if node.type == "identifier" and node.child_count == 0 and _text(node) in ("eval", "Function"):
        parent = node.parent
        if parent is not None and parent.type == "binary_expression" and parent.child_by_field_name("right") == node:
            operator = parent.child_by_field_name("operator")
            if operator is not None and _text(operator) == "instanceof":
                return False
        if _matcher_argument(node):
            return False  # `expect.any(Function)`: a type to compare against, never called
        if _text(node) == "Function":
            from flag_cleanup import ts_async_reads

            # `Function.prototype` held, `Function.prototype.toString`: a function's
            # prototype like any other, whose `.constructor` is judged where it is used
            return not ts_async_reads.function_prototype_inert(node)
        return True
    if node.type in ("member_expression", "subscript_expression"):
        return _member_name(node)[1] in ("eval", "Function") and _may_be_a_window(node.child_by_field_name("object"))
    return False


#: Members that hold a window (a global object): the global object's own
#: names, a document's ``defaultView``, a frame's ``contentWindow``, an
#: event's ``view``, a window's ``opener``.
_WINDOW_MEMBERS = _GLOBAL_ROOTS | frozenset({"defaultView", "contentWindow", "view", "opener", "content"})


def _may_be_a_window(receiver: Node | None) -> bool:
    """Whether the receiver of an ``eval``/``Function`` member may be a
    global object, whose ``eval`` runs code that can load: unless its chain
    starts at a name the file binds itself (``redis.eval(…)``,
    ``signals.eval.suiteId``) and passes no member that holds a window
    (:data:`_WINDOW_MEMBERS`). A global object reaches such a name only by
    being handed on, which is a doubt where it is (a copy of it is the global
    object: :func:`_global_copy`). ``this``, a call's result or a name the
    file does not bind may be one."""
    current = _stripped(receiver)
    while current is not None and current.type in ("member_expression", "subscript_expression"):
        if _member_name(current)[1] in _WINDOW_MEMBERS or _member_name(current)[1] is None:
            return True
        current = _stripped(current.child_by_field_name("object"))
    if current is None or current.type != "identifier":
        return True
    root = current
    while root.parent is not None:
        root = root.parent
    scopes: dict[str, list[Node]] = {}
    return _text(current) in _WINDOW_MEMBERS or not _bound_around(root, current, scopes) or _is_global(current, root, scopes)


#: Test matchers that take a constructor to compare a value's type with and
#: never call it: `expect.any(Function)`, `jasmine.any(Function)`,
#: `expect(x).toBeInstanceOf(Function)`, `sinon.match.instanceOf(Function)`.
_TYPE_MATCHERS = frozenset({"any", "instanceOf", "toBeInstanceOf", "toBeTypeOf"})
_MATCHER_ROOTS = frozenset({"expect", "jasmine", "sinon"})


def _matcher_argument(node: Node) -> bool:
    """Whether ``node`` is the sole argument of a type matcher of a test
    library (:data:`_TYPE_MATCHERS` on a chain rooted at ``expect``,
    ``jasmine`` or ``sinon``)."""
    outer = _outermost(node)
    arguments = outer.parent
    if arguments is None or arguments.type != "arguments" or len([c for c in arguments.named_children if c.type != "comment"]) != 1:
        return False
    call = arguments.parent
    function = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if function is None or function.type != "member_expression":
        return False
    prop = function.child_by_field_name("property")
    if prop is None or _text(prop) not in _TYPE_MATCHERS:
        return False
    chain = function.child_by_field_name("object")
    while chain is not None and chain.type in ("member_expression", "call_expression"):
        chain = chain.child_by_field_name("object" if chain.type == "member_expression" else "function")
    return chain is not None and chain.type == "identifier" and _text(chain) in _MATCHER_ROOTS


def _closure_loads(root: Node) -> list[str] | None:
    """:func:`_known_loads`, or ``None`` when the script may load others."""
    found, unknown = _known_loads(root)
    return None if unknown else found


#: What a component file (`.astro`, `.vue`, …) may load by besides a literal
#: ``import``/``require``, read by text.
_TEXT_LOADERS = re.compile(
    r"\bcreateRequire\b|\bcreateJiti\b|\bjiti\b|\b_load\b|\bimport\.meta\.(?!(?:url|dirname|filename|env|hot)\b)"
    r"|\brequire\b(?!\s*\(\s*['\"][^'\"\n]+['\"]\s*\))"
)


#: A specifier that is a URL: a file anywhere, inline code or the network.
_URL_LOAD = re.compile(r"^(?:file|data|https?):", re.IGNORECASE)
#: A specifier with a scheme a bundler plugin answers (``astro:content``,
#: ``virtual:icons``, ``bun:test``, ``cloudflare:workers``).
_VIRTUAL_MODULE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def _subpath_import(reader: Path, spec: str, stop: Path) -> list[str] | None:
    """The targets Node's ``imports`` map of the package ``reader`` belongs
    to gives ``#spec`` (exact keys, and patterns with one ``*``, every
    matching one), as paths; ``None`` when there is no map, no key matches,
    or a target is not a ``./`` string (a condition object, a package name)."""
    directory = reader.parent
    while True:
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return None
            imports = data.get("imports") if isinstance(data, dict) else None
            if not isinstance(imports, dict):
                return None
            targets: list[str] = []
            for key, value in imports.items():
                if not isinstance(key, str):
                    return None
                if key == spec:
                    rest = None
                elif key.count("*") == 1:
                    head, tail = key.split("*")
                    if not (spec.startswith(head) and spec.endswith(tail) and len(spec) >= len(head) + len(tail)):
                        continue
                    rest = spec[len(head) : len(spec) - len(tail)]
                else:
                    continue
                if not isinstance(value, str) or not value.startswith("./"):
                    return None
                targets.append(str(directory / (value if rest is None else value.replace("*", rest))))
            return targets or None
        if directory == stop or directory.parent == directory or not directory.is_relative_to(stop):
            return None
        directory = directory.parent


def _linked_elsewhere(reader: Path, package: str, stop: Path) -> bool:
    """Whether a ``package.json`` from ``reader``'s directory up to the
    checkout root installs ``package`` from a path (``file:``, ``link:``,
    ``portal:``, ``workspace:``, ``./…``), or a ``node_modules/<package>``
    there is a link into the checkout."""
    directory = reader.parent
    while True:
        linked = directory / "node_modules" / package
        if linked.is_symlink():
            target = linked.resolve()
            if not target.is_relative_to(stop) or "node_modules" not in target.relative_to(stop).parts:
                return True
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return True
            for field_name in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                wanted = data.get(field_name) if isinstance(data, dict) else None
                value = wanted.get(package) if isinstance(wanted, dict) else None
                if isinstance(value, str) and value.startswith(
                    ("file:", "link:", "portal:", "workspace:", ".", "/", "~")
                ):
                    return True
        if directory == stop or directory.parent == directory or not directory.is_relative_to(stop):
            return False
        directory = directory.parent


def config_closure(repo_dir: str, starts: list[Path]) -> tuple[frozenset[Path], bool]:
    """``(every file, resolved, the scripts in ``starts`` load, transitively,
    whatever their names, whether some load could not be followed)``.

    Loads are read by whitelist (:func:`_closure_loads`): anything that may
    load a module by other means is a load this cannot follow. A relative
    specifier resolves by the runtime's extension rules; ``#x`` through the
    package's ``imports`` map (:func:`_subpath_import`); a bare one through
    ``paths`` or a workspace package (:func:`_resolve`, then every file a
    checkout package of that name may lead to,
    :func:`flag_cleanup.ts_workspace.reach`). A bare one none of those reads
    is an npm package and is not followed, unless a manifest installs it from
    a path or a ``node_modules`` link points into the checkout
    (:func:`_linked_elsewhere`), which is a load this cannot follow, as are a
    relative or ``#`` specifier naming no file and a file that cannot be
    read. Non-script files (JSON, CSS) are leaves; ``.vue``/``.svelte``/
    ``.astro``/``.mdx`` files are read by text, any loader but a literal
    ``import``/``require`` counting as one this cannot follow. Kept for the
    run with the checkout's other answers."""
    from flag_cleanup import ts_workspace
    from flag_cleanup.source_index import checkout_root

    state = _state(repo_dir)
    key = tuple(sorted(str(p) for p in starts))
    kept = state.__dict__.setdefault("config_closures", {}).get(key)
    if kept is not None:
        return kept
    stop = Path(checkout_root(repo_dir)).resolve()
    seen: set[Path] = {p.resolve() for p in starts}
    pending = list(seen)
    unknown = False

    def relative(base: Path) -> Path | None:
        options = [base, *(Path(str(base) + x) for x in _SCRIPTS), *(base / f"index{x}" for x in _SCRIPTS)]
        if base.suffix in (".js", ".jsx", ".mjs", ".cjs"):  # `./x.js` written for `./x.ts`
            options += [Path(str(base.with_suffix("")) + x) for x in _SCRIPTS]
        return next((o.resolve() for o in options if o.is_file()), None)

    while pending:
        path = pending.pop()
        text = _read(str(path))
        if text is None:
            unknown = True
            continue
        if path.suffix in _SCRIPTS or path.name.endswith(".d.ts"):
            specs = _closure_loads(ts_scope.parse(text, str(path)))
            if specs is None:
                unknown = True
                continue
        elif path.suffix in wt.source_index_suffixes():
            if _GLOB_LOADS.search(text) or _COMPUTED_LOAD.search(text) or _TEXT_LOADERS.search(text) or _SPELLED_LOADERS.search(text):
                unknown = True
            specs = [m.group(2) for m in wt._LOADS.finditer(text) if not re.search(r"\s", m.group(2))]
        else:
            continue  # JSON, CSS, an image: loads nothing
        for spec in specs:
            targets: list[Path] = []
            if spec.startswith((".", "/")):
                found = relative(path.parent / re.split(r"[?#]", spec, maxsplit=1)[0])
                if found is None:
                    unknown = True
                    continue
                targets = [found]
            elif spec.startswith("#"):
                mapped = _subpath_import(path, spec, stop)
                read = [relative(Path(t)) for t in mapped] if mapped is not None else [None]
                if None in read:
                    unknown = True
                    continue
                targets = [t for t in read if t is not None]
            elif spec.startswith("node:") or spec in wt._NODE_BUILTINS:
                continue
            elif _URL_LOAD.match(spec):
                unknown = True  # `file:///…`, `data:`, `https:`: may be anything
                continue
            elif _VIRTUAL_MODULE.match(spec):
                continue  # `astro:content`, `virtual:x`: a plugin's module, as a package's is not followed
            else:
                resolved = _resolve(str(path), spec, repo_dir)
                reach = ts_workspace.reach(spec, repo_dir) if resolved is None else None
                if resolved is not None:
                    targets = [Path(resolved).resolve()]
                elif reach is not None:
                    if reach.entry is not None:
                        targets = [Path(reach.entry).resolve()]
                    else:
                        held = [str(d.resolve()).rstrip(os.sep) + os.sep for d in reach.directories]
                        listed = [p for p in state.listing if any(p.startswith(h) for h in held)]
                        if reach.files is not None:
                            listed = [p for p in listed if p in reach.files]
                        if not listed:
                            unknown = True
                        targets = [Path(p) for p in listed]
                else:
                    package = ts_workspace.package_part(spec)
                    if package is None or _linked_elsewhere(path, package, stop):
                        unknown = True
                        continue
            for target in targets:
                if target not in seen:
                    seen.add(target)
                    pending.append(target)
    kept = state.__dict__["config_closures"][key] = (frozenset(seen), unknown)
    return kept


def _test_like(path: Path, text: str) -> bool:
    from flag_cleanup.ts_tests import is_test_file

    name = path.name.lower()
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name) or "__tests__" in path.parts:
        return True
    return is_test_file(text, "tsx" if path.suffix in (".tsx", ".jsx", ".js", ".mjs", ".cjs") else "ts")


def product_imported(repo_dir: str) -> frozenset[Path]:
    """The scripts, resolved, whose lowercased name contains ``config`` that
    product code loads by a static load (:func:`_known_loads`:
    ``import``/``export … from``, a literal ``require``/``import()``),
    relative or through :func:`_resolve`. Product code is a module whose name
    has no ``config`` or ``workspace`` in it and that is no test file: a
    test importing a config helper (its own unit test) proves nothing. One
    pass over the listing, kept for the run with the checkout's other
    answers; a load it misses only leaves a file to be read as a config."""
    state = _state(repo_dir)
    kept = state.__dict__.get("product_imports")
    if kept is not None:
        return kept
    found: set[Path] = set()
    for listed in state.listing:
        if not listed.endswith(_SCRIPTS):
            continue
        text = state.texts.get(listed)
        if text is None or "config" not in text.lower():
            continue
        path = Path(listed)
        lowered = path.name.lower()
        if "config" in lowered or "workspace" in lowered or _test_like(path, text):
            continue  # a config's or a test's loads do not make a module product code
        # The tree alone: resolving every import of the file (a File) is
        # work this pass never reads.
        specs, _unknown = _known_loads(state.files.tree(listed, text))
        for spec in specs:
            if "config" not in spec.lower():
                continue
            if spec.startswith((".", "/")):
                base = path.parent / re.split(r"[?#]", spec, maxsplit=1)[0]
                options = [base, *(Path(str(base) + x) for x in _SCRIPTS), *(base / f"index{x}" for x in _SCRIPTS)]
                if base.suffix in (".js", ".jsx", ".mjs", ".cjs"):
                    options += [Path(str(base.with_suffix("")) + x) for x in _SCRIPTS]
                target = next((o.resolve() for o in options if o.is_file()), None)
            else:
                resolved = _resolve(listed, spec, repo_dir)
                target = Path(resolved).resolve() if resolved is not None else None
            if target is not None and "config" in target.name.lower():
                found.add(target)
    kept = state.__dict__["product_imports"] = frozenset(found)
    return kept


def applied_spans(repo_dir: str) -> dict[str, tuple[str, list[tuple[int, int]]]]:
    """``{config path, resolved: (its text, [the bytes of each alias entry])}``
    for every JavaScript or TypeScript runner config whose alias entries the
    reach walk applies as edges (:func:`every_alias`), so the alias scan
    behind ``package_outside(runner_scoped=True)`` need not count them."""
    out: dict[str, tuple[str, list[tuple[int, int]]]] = {}
    if every_alias(repo_dir) is None:
        return out
    state = _state(repo_dir)
    for config in _runner_configs(repo_dir):
        read = state.aliases.get(str(config))
        text = _read(str(config))
        if read is None or text is None:
            continue
        spans = [a.span for a in read[0] if a.span is not None]
        if spans:
            out[str(config.resolve())] = (text, spans)
    return out


def _aliases_for(aliases: list[_Alias], reader: str) -> list[_Alias]:
    """The aliases of the configs whose directory holds ``reader``, nearest
    config first: a runner reads its own project's aliases only."""
    held = [a for a in aliases if reader == a.home or reader.startswith(a.home.rstrip(os.sep) + os.sep)]
    return sorted(held, key=lambda a: len(a.home), reverse=True)


def _literal_segment(alias: _Alias) -> str | None:
    """The last path segment an alias key spells literally (``keys`` for
    ``^./keys$``, ``@flags`` for ``@flags``), or ``None`` (``^@/(.*)$``)."""
    key = alias.key
    if alias.regex:
        key = re.sub(r"\\(.)", r"\1", key).strip("^$")
        if re.search(r"[()*+?\[\]{}|]", key.rsplit("/", 1)[-1]):
            return None
    segment = _segment(key) if key else ""
    return segment or None


# --- the test side ---------------------------------------------------------------


@dataclass
class _Context:
    repo_dir: str
    #: Client route modules (receivers, holders, getters, their barrels).
    modules: set[str]
    stems: dict[str, str]
    #: Key modules, with the constant names each declares.
    keys: dict[str, set[str]]
    aliases: list[_Alias]
    accessors: frozenset[str]
    readers: set[tuple[str, str]]
    barrels: set[str]
    hooks: set[str] = field(default_factory=set)
    #: Every name the route takes from a module of the repository.
    names: set[str] = field(default_factory=set)
    #: The literal the removal keeps (``true``/``false``), when known.
    kept: str | None = None
    #: :attr:`Plan.carriers`.
    carriers: dict[str, set[str]] = field(default_factory=dict)
    #: :attr:`Plan.reexported`.
    reexported: set[str] = field(default_factory=set)
    #: :attr:`Plan.read_files`.
    read_files: set[str] = field(default_factory=set)
    #: :func:`_read_closure` per run environment, and (``"imports"``) whether
    #: a manifest declares subpath imports (:func:`_may_name_a_file`).
    closures: dict = field(default_factory=dict)

    def kind(self, module: str) -> str:
        """``client`` (any use but a read drives it), ``hook`` or ``key`` (only
        a mock, a spy or a write through it does)."""
        if module.startswith("?hook:"):
            return "hook"
        if module in self.modules or module.startswith("?"):
            return "client"
        return "hook" if module in self.hooks else "key"

    def stem(self, spec: str, resolved: str | None = None) -> str | None:
        """The marker of a route specifier no resolver read that ``spec`` may
        name: the same bare specifier (or a subpath of it), or for a relative
        one, the same last segment."""
        for stem, kind in self.stems.items():
            if stem.startswith("."):
                hit = _segment(resolved or spec) == _segment(stem)
            else:
                hit = spec == stem or spec.startswith(stem.rstrip("/") + "/")
            if hit:
                return f"?{'hook:' if kind == 'hook' else ''}{spec}"
        return None

    def on_route(self, module: str) -> bool:
        return module in self.modules or module in self.keys or module in self.hooks

    def segments(self) -> set[str]:
        return {_segment(m) for m in (*self.modules, *self.keys, *self.hooks)}

    def plainly(self, spec: str | None, path: str, module: str) -> bool:
        """Whether the literal ``spec`` loads ``module`` from ``path`` by the
        resolver alone: it resolves there, and every runner alias that matches
        it (a ``moduleNameMapper`` entry, a ``resolve.alias``) sends it to that
        same file. A computed specifier, one no resolver reads, or one an alias
        sends elsewhere (or somewhere this cannot read) is not plain."""
        if spec is None:
            return False
        target = _resolve(path, spec, self.repo_dir)
        if target is None or str(Path(target).resolve()) != module:
            return False
        for alias in self.aliases:
            applied = _apply(alias, spec)
            if applied is None:
                continue
            if not isinstance(applied, str) or str(Path(applied).resolve()) != module:
                return False
        return True

    def module(self, spec: str | None, path: str) -> str | None:
        """The route module ``spec`` loads from ``path``, else None. An alias
        a runner config maps it through counts; a specifier this cannot
        resolve counts when it is no package and its last segment is a route
        module's; a computed one always counts."""
        if spec is None:
            return "?a module this cannot read"
        target = _resolve(path, spec, self.repo_dir)
        if target is not None:
            resolved = str(Path(target).resolve())
            if self.on_route(resolved):
                return resolved
            return self.stem(spec, resolved)
        # The reader's own project's aliases first, then every other runner
        # config's: a runner applies its aliases to its whole module graph.
        own = _aliases_for(self.aliases, path)
        for alias in [*own, *(a for a in self.aliases if a not in own)]:
            applied = _apply(alias, spec)
            if isinstance(applied, str) and self.on_route(applied):
                return applied
        marker = self.stem(spec)
        if marker is not None:
            return marker
        if _is_package(spec, path, self.repo_dir):
            return None
        # A path-like specifier no resolver or alias reads (`@/lib/flags`,
        # `~/flags`) may be a bundler alias of the route module it is named
        # after. A single bare word is a package name.
        if "/" in spec and _segment(spec) in self.segments():
            return f"?{spec}"
        return None


def _line(node: Node, source: str) -> tuple[int, str]:
    line = node.start_point[0] + 1
    lines = source.splitlines()
    return line, (lines[line - 1].strip() if line - 1 < len(lines) else "")


class _MockApi:
    """The test runners' mock objects as ``file`` binds them: ``vi``,
    ``jest`` and ``vitest`` as globals or imports (``import { vi as v }``),
    Node's and Bun's ``mock``, an alias (``const v = vi``) and a method taken
    off one (``const { mock, spyOn: spy } = vi``)."""

    def __init__(self, file: ts_scope.File) -> None:
        #: Calls of a ``require`` that ``createRequire`` made: loads, like ``require``'s.
        self.made: frozenset[int] = _made_loads(file)
        spelled = file.root.text or b""  # root-text-ok: a word search, no offsets
        named = [n for n in _RUNNER_GLOBALS if _RUNNER_WORDS[n].search(spelled)]
        bound = ts_scope.bindings_of(file.root, named) if named else {}
        self.objects: set[str] = {n for n in _RUNNER_GLOBALS if not bound.get(n)}
        self.functions: dict[str, str] = {}
        for imported in file.imports:
            runner = _RUNNER_MODULES.get(imported.specifier or "")
            if runner is None:
                continue
            if imported.imported in runner or imported.imported in (None, "default"):
                self.objects.add(imported.local)
            elif imported.imported:
                self.functions[imported.local] = imported.imported
        grew = True
        declarators = [n for n in cross_file_keys.walk(file.root) if n.type == "variable_declarator"]
        while grew:
            grew = False
            for d in declarators:
                name, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                if name is None or value is None:
                    continue
                while value.type in wt._TRANSPARENT:
                    value = wt._operand(value) or value
                    if value.type not in wt._TRANSPARENT:
                        break
                source = _text(value) if value.type == "identifier" else None
                if source not in self.objects:
                    continue
                if name.type == "identifier" and _text(name) not in self.objects:
                    self.objects.add(_text(name))
                    grew = True
                elif name.type == "object_pattern":
                    for entry in name.named_children:
                        if entry.type == "shorthand_property_identifier_pattern":
                            local, method = _text(entry), _text(entry)
                        elif entry.type == "pair_pattern":
                            label, bound = entry.child_by_field_name("key"), entry.child_by_field_name("value")
                            if label is None or bound is None or bound.type != "identifier":
                                continue
                            local, method = _text(bound), _text(label)
                        else:
                            continue
                        if self.functions.get(local) != method:
                            self.functions[local] = method
                            grew = True

    def method(self, call: Node) -> str | None:
        """The mock API method ``call`` calls (``mock`` for ``v.mock(...)``), else None."""
        return self.method_of(call.child_by_field_name("function"))

    def method_of(self, function: Node | None) -> str | None:
        """:meth:`method` of a call's function."""
        while function is not None and function.type in wt._TRANSPARENT:
            function = wt._operand(function)
        if function is None:
            return None
        if function.type == "identifier":
            return self.functions.get(_text(function))
        if function.type != "member_expression":
            return None
        prop = function.child_by_field_name("property")
        receiver = function.child_by_field_name("object")
        # `(vi as any).mock(…)`, `vi!.mock(…)`: the runner's own mock all the same.
        while receiver is not None and receiver.type in wt._TRANSPARENT:
            receiver = wt._operand(receiver)
        while receiver is not None and receiver.type == "member_expression":
            tail = receiver.child_by_field_name("property")
            if tail is not None and _text(tail) == "mock":  # `t.mock.module(...)`
                return _text(prop) if prop is not None else None
            receiver = None
        if receiver is None or receiver.type != "identifier" or prop is None:
            return None
        return _text(prop) if _text(receiver) in self.objects else None


def _accessor_root(node: Node, accessors: frozenset[str]) -> bool:
    """Whether a use of a bound name is only the root of a read
    (``client.isEnabled(...)``, ``Flags.client.isEnabled(...)``,
    ``getClient().variation(...)``) or ``typeof``: nothing else it may be
    handed to can choose what a read answers."""
    parent = node.parent
    if parent is not None and parent.type == "unary_expression" and any(c.type == "typeof" for c in parent.children):
        return True
    if parent is not None and parent.type == "type_query":
        return True
    chain = node
    seen = 0
    while seen < 64:
        seen += 1
        up = chain.parent
        if up is None:
            return False
        if up.type in wt._TRANSPARENT:
            chain = up
        elif up.type == "member_expression" and up.child_by_field_name("object") == chain:
            chain = up
        elif up.type == "subscript_expression" and up.child_by_field_name("object") == chain:
            index = up.child_by_field_name("index")
            if index is None or not wt._literal_operand(index):
                return False
            chain = up
        elif up.type == "call_expression" and up.child_by_field_name("function") == chain:
            last = chain.child_by_field_name("property") if chain.type == "member_expression" else chain
            if last is not None and _text(last) in accessors:
                return True
            if not all(wt._literal_operand(a) for a in mock_stubs.ts_arguments(up)):
                return False
            chain = up  # a call on the way to a read: `getClient().isEnabled(...)`
        else:
            return False
    return False


def _runs_a_reader(node: Node, imported: str | None, module: str, ctx: _Context) -> bool:
    """Whether a use calls (or constructs) a top-level declaration holding a
    read (``handler()``, ``ns.handler()``, ``new Service()``): that runs the
    read, it does not choose what the client answers."""
    names = {n for m, n in ctx.readers if m == module or module in ctx.barrels or module.startswith("?")}
    target = node
    name = imported
    if imported is None:  # a namespace: `ns.handler()`
        parent = node.parent
        if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != node:
            return False
        prop = parent.child_by_field_name("property")
        name = _text(prop) if prop is not None else None
        target = parent
    if name not in names:
        return False
    parent = target.parent
    return parent is not None and (
        (parent.type == "call_expression" and parent.child_by_field_name("function") == target)
        or (parent.type == "new_expression" and parent.child_by_field_name("constructor") == target)
    )


def _declarator_of(node: Node) -> Node | None:
    """The declarator whose name (or pattern) ``node`` is in, else None."""
    current = node
    while current.parent is not None and current.parent.type in (
        "object_pattern", "array_pattern", "pair_pattern", "assignment_pattern", "rest_pattern",
    ):
        current = current.parent
    declarator = current.parent
    if declarator is not None and declarator.type == "variable_declarator" and (
        declarator.child_by_field_name("name") == current
    ):
        return declarator
    return None


def _is_binding_site(node: Node) -> bool:
    """Whether ``node`` is where its name is bound (an import or export
    specifier, a declarator's name or pattern), not a use of it."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in wt._NOT_A_USE or parent.type in ("import_require_clause", "export_specifier"):
        return True
    return _declarator_of(node) is not None


def _unwrapped(value: Node | None) -> Node | None:
    while value is not None and (value.type == "await_expression" or value.type in wt._TRANSPARENT):
        if value.type == "await_expression":
            value = next((c for c in value.named_children if c.type != "comment"), None)
        else:
            value = wt._operand(value)
    return value


def _load_call(call: Node, api: _MockApi) -> bool:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "import":
        return True
    return mock_stubs.ts_callee(call) in _LOADERS or api.method(call) in _MOCK_LOADERS or call.id in api.made


def _from_load(binding: Node, api: _MockApi) -> bool:
    """Whether a binding node is made by a load: an import, or a declarator
    whose value is a ``require``/``import()``/``requireActual`` call."""
    parent = binding.parent
    while parent is not None and parent.type not in ("program", "statement_block"):
        if parent.type in ("import_statement", "import_require_clause"):
            return True
        parent = parent.parent
    declarator = _declarator_of(binding)
    value = _unwrapped(declarator.child_by_field_name("value") if declarator is not None else None)
    return value is not None and value.type == "call_expression" and _load_call(value, api)


@dataclass
class _Bound:
    module: str
    #: The exported name; ``None`` for the module object (namespace, ``require``).
    imported: str | None


def _bound_from_loads(
    file: ts_scope.File, ctx: _Context, api: _MockApi
) -> tuple[dict[str, _Bound], list[tuple[Node, str]], list[Node]]:
    """``({local name: what it holds}, [(load node, route module)], [load
    node])``: the names ``file`` binds from route modules, each load it makes
    of one whose value no declaration binds whole
    (``(await import("./c")).client``), and each load of a conditional of
    literals two of whose branches are route modules (:func:`_folded_specs`),
    which is followed as neither."""
    bound: dict[str, _Bound] = {}
    ambiguous: list[Node] = []
    for imported in file.imports:
        if imported.type_only:
            continue
        if imported.module is not None:
            module = str(Path(imported.module).resolve())
            hit = module if ctx.on_route(module) else None
            if hit is None and imported.specifier:
                hit = ctx.module(imported.specifier, file.path) if not imported.specifier.startswith(".") else None
        else:
            hit = ctx.module(imported.specifier, file.path) if imported.specifier else None
        if hit is not None:
            bound[imported.local] = _Bound(hit, imported.imported if imported.imported not in ("=",) else None)
    loose: list[tuple[Node, str]] = []
    for node in cross_file_keys.walk(file.root):
        value = node  # the expression whose value is the loaded module
        if node.type == "member_expression" and _member_name(node)[1] in _RUNNER_LOADERS:
            direct = _direct_call_arguments(node)
            if direct is None:
                # A generic load the grammar split (`{ g: vi.importActual<…>("./c").g }`),
                # read again alone (:func:`_reparsed_generic_call`): its value is in no
                # declaration, so it is followed as a load no declaration binds whole.
                split = _direct_call_arguments(node, reparse=True)
                for spec in (_folded_specs(split[0], file.root, file.path) or []) if split else []:
                    module = ctx.module(spec, file.path)
                    if module is not None:
                        loose.append((node, module))
                continue
            parent = node.parent
            if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                continue  # a plain call, judged below
            # A generic call the grammar reads another way, whose value is the
            # module all the same: `await v.importActual<T>("x")` (a call of
            # `await v.importActual`) or `v.importActual<typeof import("x")>("x")`
            # (two comparisons). It is bound like any load
            # (`const real = jest.requireActual<…>("./c")`).
            value = parent.parent if parent is not None else None
            if value is None or not direct:
                continue
            arguments = direct
        elif node.type != "call_expression" or not _load_call(node, api):
            continue
        else:
            if node.parent is not None and node.parent.type == "unary_expression" and _text(node.parent).startswith("typeof"):
                continue  # `typeof import("./x")`, a type the grammar reads as a call
            arguments = mock_stubs.ts_arguments(node)
        if not arguments:
            continue
        specs = _folded_specs(arguments[0], file.root, file.path)
        if specs is None:
            continue  # a dynamic load (`import(pathToFileURL(p).href)`): not followed
        modules = list(dict.fromkeys(m for m in (ctx.module(spec, file.path) for spec in specs) if m is not None))
        if not modules:
            continue
        if len(modules) > 1:
            # `import(native ? "./a" : "./b")`, both route modules: the value is
            # one of them, and a name it binds is followed as neither.
            ambiguous.append(value)
            continue
        module = modules[0]
        node = value
        holder = node.parent
        while holder is not None and (holder.type == "await_expression" or holder.type in wt._TRANSPARENT):
            holder = holder.parent
        target = holder.child_by_field_name("name") if holder is not None and holder.type == "variable_declarator" else None
        if target is None:
            loose.append((node, module))
            continue
        if target.type == "identifier":
            bound[_text(target)] = _Bound(module, None)
            continue
        for n in cross_file_keys.walk(target):
            if n.type == "shorthand_property_identifier_pattern":
                bound[_text(n)] = _Bound(module, _text(n))
            elif n.type == "pair_pattern":
                label, value = n.child_by_field_name("key"), n.child_by_field_name("value")
                if value is not None and value.type == "identifier":
                    bound[_text(value)] = _Bound(module, _text(label) if label is not None else None)
            elif n.type == "identifier" and _text(n) not in bound:
                bound[_text(n)] = _Bound(module, None)
    return bound, loose, ambiguous


def _written_through(node: Node) -> bool:
    """Whether ``node`` is the root of what an assignment, update or
    ``delete`` writes (``keys.K = "x"``, ``ns.flags.client = fake``)."""
    chain = node
    while chain.parent is not None and (
        chain.parent.type in wt._TRANSPARENT
        or (chain.parent.type in ("member_expression", "subscript_expression")
            and chain.parent.child_by_field_name("object") == chain)
    ):
        chain = chain.parent
        target = wt._write_target(chain.parent) if chain.parent is not None else None
        if target is not None and target == chain:
            return True
    target = wt._write_target(chain.parent) if chain.parent is not None else None
    return target is not None and target == chain


def _handed_whole(node: Node) -> Node | None:
    """The call ``node`` itself (not a member of it) is an argument of, seen
    through :data:`wrapper_ts._TRANSPARENT`, else None."""
    current = node
    while current.parent is not None and current.parent.type in wt._TRANSPARENT:
        current = current.parent
    arguments = current.parent
    if arguments is None or arguments.type != "arguments":
        return None
    return arguments.parent


def _spied(node: Node, api: _MockApi) -> bool:
    """Whether ``node`` itself is handed to a spy or a writer
    (``vi.spyOn(require("./keys"), "K")``, ``Object.assign(...)``)."""
    call = _handed_whole(node)
    return call is not None and (api.method(call) in _SPIES or mock_stubs.ts_callee(call) in _WRITERS)

def _names_route(node: Node, bound: _Bound, ctx: _Context, api: _MockApi) -> bool:
    """Whether a use of a key's or a hook's module touches a name the route
    takes (``ctx.names``: the key constants, the hook and what it was followed
    through): the binding's own name, the member a namespace use names
    (``keys.K``), or the property a spy on the namespace names. A namespace
    handed on whole, or a member this cannot name, may touch any."""
    if bound.imported is not None:
        return bound.imported in ctx.names
    parent = node.parent
    if parent is not None and parent.type in ("member_expression", "subscript_expression") and (
        parent.child_by_field_name("object") == node
    ):
        member = parent.child_by_field_name("property") if parent.type == "member_expression" else None
        if member is None:
            index = parent.child_by_field_name("index")
            spelled = ts_mock_config.plain_string(index) if index is not None else None
            return spelled is None or spelled in ctx.names
        return _text(member) in ctx.names
    call = _handed_whole(node)
    if call is not None and (api.method(call) in _SPIES or mock_stubs.ts_callee(call) in _WRITERS):
        arguments = mock_stubs.ts_arguments(call)
        if len(arguments) > 1 and arguments[0] == node or (
            len(arguments) > 1 and _unwrapped(arguments[0]) == node
        ):
            spelled = ts_mock_config.plain_string(arguments[1])
            return spelled is None or spelled in ctx.names
    return True

def _key_use_drives(node: Node, bound: _Bound, ctx: _Context, api: _MockApi, leaf: bool = False) -> bool:
    """Whether a use of a name taken from a key module may change the key a
    read sees: a write through it, or the module object (or an object holding
    keys) handed on, spied on, aliased or spread. Reading a constant, or a
    member of one, does not."""
    if _written_through(node):
        return True
    leaf = leaf or (bound.imported is not None and bound.imported in ctx.keys.get(bound.module, set()))
    parent = node.parent
    member_read = parent is not None and parent.type in ("member_expression", "subscript_expression") and (
        parent.child_by_field_name("object") == node
    )
    if member_read:
        return False
    call = _handed_whole(node)
    if call is not None:
        method = api.method(call)
        callee = mock_stubs.ts_callee(call)
        if method in _SPIES or callee in _WRITERS:
            return True
        return not leaf
    if parent is not None and parent.type in ("spread_element", "variable_declarator", "assignment_expression", "pair"):
        return not leaf
    return False


def _module_uses(file: ts_scope.File, bound: dict[str, _Bound], ctx: _Context, api: _MockApi) -> list[tuple[Node, str]]:
    """Each use ``file`` makes of a name bound from a route module that may
    drive it, with that module."""
    found: list[tuple[Node, str]] = []
    if not bound:
        return found
    shadowed: dict[str, bool] = {}
    for node in cross_file_keys.walk(file.root):
        if node.type not in ("identifier", "shorthand_property_identifier") or _text(node) not in bound:
            continue
        if _is_binding_site(node) or wt._in_type(node):
            continue
        name = _text(node)
        if name not in shadowed:
            shadowed[name] = len(file.bindings(name)) > 1
        binding = file.binding_of(node) if shadowed[name] else None
        if binding is not None and not _from_load(binding, api):
            continue  # another binding of the same name: a local of the test's own
        held = bound[_text(node)]
        if ctx.kind(held.module) != "client":
            if _names_route(node, held, ctx, api) and _key_use_drives(
                node, held, ctx, api, leaf=ctx.kind(held.module) == "hook"
            ):
                found.append((node, held.module))
            continue
        if node.type == "identifier" and (
            _accessor_root(node, ctx.accessors) or _runs_a_reader(node, held.imported, held.module, ctx)
        ):
            continue
        found.append((node, held.module))
    return found


def _module_mocks(file: ts_scope.File, ctx: _Context, api: _MockApi) -> list[tuple[Node, str]]:
    """Each module mock (by what the call IS) of a route module, and each
    ``enableAutomock()``."""
    found: list[tuple[Node, str]] = []
    for node in cross_file_keys.walk(file.root):
        generic = _misparsed_generic_call(node)
        if generic is not None:
            function, arguments = generic
            method = api.method_of(function)
            spelled = "".join(_text(function).split()) in wt._PACKAGE_MOCKS
        elif node.type == "call_expression":
            method = api.method(node)
            spelled = mock_stubs.ts_callee(node) in wt._PACKAGE_MOCKS
            arguments = mock_stubs.ts_arguments(node)
        else:
            continue
        if method not in _MODULE_MOCKS and not spelled:
            continue
        if method == "enableAutomock":
            found.append((node, "every module"))
            continue
        spec = wt._mock_specifier(arguments[0]) if arguments else None
        if spec is None and arguments:
            spec = _folded_spec(arguments[0], file.root, file.path)  # `vi.mock("./cli" + "ent", f)`
        module = ctx.module(spec, file.path)
        if module is None:
            continue
        if _mock_misses_reads(module, spec, arguments, file, ctx):
            continue
        allowed = _keyless_exports(module, ctx) if ctx.kind(module) == "key" else None
        if (method in _FACTORY_MOCKS or spelled) and _factory_spares(
            arguments, ctx.names, api, ctx.accessors, ctx.kept, spec, file, ctx.repo_dir, ctx.aliases, allowed
        ):
            continue  # a partial mock that leaves the route's names alone
        if ctx.kind(module) == "key" and len(arguments) < 2 and method != "setMock" and not (
            module.startswith("?") or ts_key_mocks._manual_mock(module)
        ):
            continue  # an automock keeps a string export's value (`ts_key_mocks`)
        found.append((node, module))
    return found


#: The module mocks that put something in a module's place for the tests that
#: load it, which :func:`refusals` lists rather than refuses.
_LISTED_MOCKS = frozenset({"mock", "doMock", "unstable_mockModule", "setMock", "module"})


def _replaces(node: Node, api: "_MockApi") -> bool:
    """Whether the module mock ``node`` (from :func:`_module_mocks`) is a
    runner's own call that replaces the module, spelled through the runner's
    API: not ``createMockFromModule``, a loader, or a respelled one."""
    generic = _misparsed_generic_call(node)
    if generic is not None:
        method = api.method_of(generic[0])
    elif node.type == "call_expression":
        method = api.method(node)
    else:
        return False
    return method in _LISTED_MOCKS


def _mock_arguments(node: Node) -> list[Node]:
    generic = _misparsed_generic_call(node)
    if generic is not None:
        return generic[1]
    return mock_stubs.ts_arguments(node) if node.type == "call_expression" else []


def _mock_misses_reads(module: str, spec: str | None, arguments: list[Node], file: ts_scope.File, ctx: _Context) -> bool:
    """Whether a module mock of ``module`` cannot reach any read: ``module``
    only re-exports a route module, no read imports through it, and the mock
    never hands on the original.

    A runner mocks a module by its resolved id (vitest's ``vi.mock``, Jest's
    registry by path), so a mock of ``lib/index.ts`` replaces what a test
    loads from the barrel, never the ``./useFlag`` a reader imports directly.
    Sound only when both hold:

    * the mock makes its module out of nothing (:func:`_mock_from_nothing`):
      the original barrel holds the client's own objects, and a factory given
      it can spy on them or write through them;
    * no module the read runs loads the barrel (:func:`_read_closure`): a
      hook or client that imports from its own barrel, or a runner alias
      that sends a reader's specifier to it, gets the mock too.

    A runner alias can also make the mocked specifier name another file than
    the resolver read, so the mock's own specifier must load this barrel."""
    if module not in ctx.reexported or spec is None or not _mock_from_nothing(arguments, module):
        return False
    for alias in ctx.aliases:
        applied = _apply(alias, spec)
        if applied is None:
            continue
        if applied is True or str(Path(applied).resolve()) != module:
            return False
    from flag_cleanup import source_bytes, ts_mock_env

    text = source_bytes.of(file.root).decode("utf-8", "replace")
    runs = ts_mock_env.environment(ctx.repo_dir, bool(_VITEST_TEST.search(text)))
    if _UNKNOWN in runs.findings or _load_target(file.path, spec, ctx.repo_dir, runs) != module:
        return False
    key = id(runs)
    if key not in ctx.closures:
        ctx.closures[key] = _read_closure(ctx, runs)
    closure = ctx.closures[key]
    return closure is not None and module not in closure


#: A factory that spells one of these may load the module it replaces (or
#: any other): ``importOriginal``, the runners' loaders, ``require``,
#: ``import()``, or ``arguments`` (a parameter by another name).
_FACTORY_LOADS = re.compile(
    r"(?<![\w$])(?:importOriginal|importActual|requireActual|importMock|requireMock|require|arguments)(?![\w$])"
    r"|(?<![\w$.])import\s*\("
)


def _replaced_from_nothing(node: Node, api: "_MockApi", arguments: list[Node], module: str) -> bool:
    """:func:`_mock_from_nothing`, or ``setMock``'s object loading nothing
    (another call's object is its options: ``{ spy: true }``)."""
    generic = _misparsed_generic_call(node)
    method = api.method_of(generic[0]) if generic is not None else api.method(node) if node.type == "call_expression" else None
    if method == "setMock" and len(arguments) == 2:
        value = _stripped(arguments[1])
        if value is not None and value.type == "object":
            return not _FACTORY_LOADS.search(_text(value))
    return _mock_from_nothing(arguments, module)


def _mock_from_nothing(arguments: list[Node], module: str) -> bool:
    """Whether a module mock builds its module without the original: no
    factory and no ``__mocks__`` file beside the module (an automock replaces
    every export), or a factory taking no parameter that loads nothing. An
    options object (``{ spy: true }`` keeps the originals) does not."""
    if len(arguments) == 1:
        path = Path(module)
        return not any((path.parent / "__mocks__" / (path.stem + s)).is_file() for s in _CODE_SUFFIXES)
    if len(arguments) != 2:
        return False
    factory = _stripped(arguments[1])
    if factory is None or factory.type not in ("arrow_function", "function_expression", "function"):
        return False
    parameters = factory.child_by_field_name("parameters")
    if factory.child_by_field_name("parameter") is not None or (parameters is not None and parameters.named_child_count):
        return False
    return not _FACTORY_LOADS.search(_text(factory))


def _read_closure(ctx: _Context, runs) -> set[str] | None:
    """Every module of the checkout the reads may run: from each file holding
    a read and each client, hook and key module, transitively, every module
    one of :func:`_literal_loads` names. ``None`` when a file cannot be read,
    a load cannot be judged, or the walk passes :data:`_ANSWER_REACH`.

    Sound by construction rather than by syntax: every string a closure file
    spells that names a module counts as a load of it, whatever surrounds it,
    so no load form (``import x = require()``, ``module.require``, a lazy
    ``require`` in a function, a URL handed to a worker) can hide one."""
    files = ts_scope.Files(ctx.repo_dir)
    found: set[str] = set()
    starts = ctx.read_files | ((ctx.modules | ctx.hooks | set(ctx.keys)) - ctx.reexported)
    if any(m.startswith("?") for m in starts):
        return None
    queue = sorted(starts)
    seen: set[str] = set()
    while queue:
        target = queue.pop()
        if target in seen:
            continue
        seen.add(target)
        if len(seen) > _ANSWER_REACH:
            return None
        text = _read(target)
        loaded = files.file(target, text) if text is not None else None
        if loaded is None:
            return None
        loads = _literal_loads(loaded, ctx, runs)
        if loads is None:
            return None
        for load in loads:
            found.add(load)
            queue.append(load)
    return found


#: Loaders that, given anything but a plain literal, may load any module.
_COMPUTED_LOADERS = frozenset({"require", "importScripts", "createRequire"})
#: A specifier that may name a file: relative, absolute, or a common alias
#: prefix (``@/``, ``~/``, a ``#`` subpath import).
_PATH_LIKE = re.compile(r"^(?:\.|/|@/|~/|#)")
#: Strings that never name a module the barrel could match outside a load
#: position: a key path's separator, a parent marker, a root route.
_NOT_A_SPECIFIER = frozenset({".", "..", "/"})
#: The runners' loaders reached as a member call, whose literal argument loads.
_MEMBER_LOADERS = re.compile(r"\.\s*(?:importActual|requireActual|importMock|requireMock)\s*(?:<[\s\S]*>)?$")
_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|(\r\n|[\s\S]))")
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _unescape(raw: str) -> str:
    """The value of a JavaScript string's source text (escapes decoded)."""

    def one(match: re.Match[str]) -> str:
        hex2, braced, hex4, other = match.groups()
        code = hex2 or braced or hex4
        if code is not None:
            return chr(int(code, 16)) if int(code, 16) <= 0x10FFFF else ""
        if other in ("\n", "\r", "\r\n", "\u2028", "\u2029"):
            return ""  # a line continuation
        return _SIMPLE_ESCAPES.get(other, other)

    return _ESCAPE.sub(one, raw)


def _literal_value(node: Node) -> str | None:
    """The value of a string literal or a template without substitutions,
    else ``None``."""
    if node.type == "string":
        return _unescape(_text(node)[1:-1])
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children):
        return _unescape(_text(node)[1:-1])
    return None


def _plain_literal_call(call: Node | None) -> bool:
    """Whether ``call`` passes exactly one argument, a plain literal."""
    if call is None or call.type != "call_expression":
        return False
    arguments = mock_stubs.ts_arguments(call)
    return len(arguments) == 1 and _literal_value(arguments[0]) is not None


def _load_position(node: Node) -> bool:
    """Whether a literal is where a loader reads its specifier: the source of
    an import, export or ``import x = require()``, or the only argument of a
    direct ``require``/``import()``/``importScripts``/``createRequire`` call or
    a runner's ``importActual``-style member call. A loader reached any other
    way already makes the closure unknown (:func:`_literal_loads`)."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("import_statement", "export_statement", "import_require_clause"):
        return True
    if parent.type != "arguments" or parent.parent is None or parent.parent.type != "call_expression":
        return False
    function = parent.parent.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "import" or (function.type == "identifier" and _text(function) in _COMPUTED_LOADERS):
        return True
    return bool(_MEMBER_LOADERS.search(_text(function)))


def _built_path(node: Node) -> bool:
    """Whether ``node`` builds a string from a path-like piece: a ``+`` with a
    path-like literal operand, or a template with substitutions whose text
    opens like a path (``"./in" + "dex"``, `` `./in${x}` ``)."""
    if node.type == "binary_expression":
        operator = node.child_by_field_name("operator")
        if operator is None or _text(operator) != "+":
            return False
        for side in ("left", "right"):
            operand = node.child_by_field_name(side)
            value = _literal_value(operand) if operand is not None else None
            if value is not None and _PATH_LIKE.match(value):
                return True
        return False
    if node.type == "template_string" and any(c.type == "template_substitution" for c in node.named_children):
        return bool(_PATH_LIKE.match(_unescape(_text(node)[1:])))
    return False


def _alias_matches(spec: str, reader: str, ctx: _Context, runs) -> bool:
    """Whether a runner or config alias would map ``spec``."""
    if any(_apply(alias, spec) is not None for alias in ctx.aliases):
        return True
    from flag_cleanup import ts_mock_env

    return any(
        _runner_target(r, reader, spec, ctx.repo_dir, runs, ts_mock_env) is not _NO_MATCH
        for r in runs.runners_for(reader)
    )


def _bare_names_redirected(runs) -> bool:
    """Whether a bare name may resolve to a file of the checkout no resolver
    here reads (``NODE_PATH``, ``modulePaths``, ``nodePaths``,
    ``_moduleAliases`` ... anywhere in the checkout)."""
    return cross_file_ts._redirect_signal(Path(runs.root).resolve()) is not None


def _may_name_a_file(spec: str, reader: str, ctx: _Context, runs) -> bool:
    """Whether a path-like specifier no resolver reads may still load a file.

    A relative or absolute one loads nothing unless a file stands at that
    path, under a code or JSON suffix, or as a directory index, read from the
    reader's directory, the file system's root, or a root a runner reads
    ``/`` under (``"/profile"`` in a link names no module). A ``@/`` or ``~/``
    one may be an alias no config shows; a ``#`` one, a subpath import, when
    a ``package.json`` declares ``imports``."""
    if spec.startswith("#"):
        if "imports" not in ctx.closures:
            ctx.closures["imports"] = any('"imports"' in (_read(str(p)) or "") for p in _manifests(ctx.repo_dir))
        return ctx.closures["imports"]
    if not spec.startswith((".", "/")):
        return True
    path = spec.split("?", 1)[0].split("#", 1)[0]
    if spec.startswith("."):
        bases = [Path(reader).parent / path]
    else:
        roots = {Path("/"), runs.root, *(h for r in runs.runners for h in r.homes)}
        roots |= {a.root or a.base for r in runs.runners for a in r.aliases}
        bases = [root / path.lstrip("/") for root in roots]
    suffixes = ("", *_CODE_SUFFIXES, ".json", ".node")
    for base in bases:
        if any(Path(str(base) + s).is_file() for s in suffixes):
            return True
        if base.is_dir() and (any((base / f"index{s}").is_file() for s in suffixes[1:]) or (base / "package.json").is_file()):
            return True
    return False


def _manifests(repo_dir: str) -> list[Path]:
    """Every ``package.json`` of the checkout outside ``node_modules``."""
    root = Path(repo_dir)
    return [p for p in root.rglob("package.json") if "node_modules" not in p.parts]


def _literal_loads(file: ts_scope.File, ctx: _Context, runs) -> list[str] | None:
    """Every checkout module a string of ``file`` names, as a load: each
    string literal and substitution-free template whose value
    :func:`_load_target` (every runner's aliases first) resolves, with the
    other files that specifier may load (:func:`_alternatives`). A statement
    that only imports or exports types is erased, so its source is not one.

    ``None`` (cannot judge) for a load this cannot see through: ``require``,
    ``importScripts`` or ``createRequire`` anywhere but called with one plain
    literal (``module.require``, ``require.call``, an aliased ``require``),
    ``import()`` of anything else, ``import.meta.glob``, or a string that may
    name a file (path-like, or one an alias maps) and does not resolve."""
    erased: set[int] = set()
    found: list[str] = []
    values: set[str] = set()
    for node in cross_file_keys.walk(file.root):
        kind = node.type
        if kind in ("import_statement", "export_statement") and any(c.type == "type" for c in node.children):
            source = node.child_by_field_name("source")
            if source is not None:
                erased.add(source.id)
            continue
        if kind == "identifier" and _text(node) in _COMPUTED_LOADERS:
            parent = node.parent
            if not (parent is not None and parent.type == "call_expression"
                    and parent.child_by_field_name("function") == node and _plain_literal_call(parent)):
                return None
            continue
        if kind == "property_identifier" and _text(node) in _COMPUTED_LOADERS:
            return None
        if kind == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "import" and not _plain_literal_call(node):
                return None
            continue
        if kind == "member_expression" and "".join(_text(node).split()).startswith("import.meta.glob"):
            return None
        if _built_path(node):
            return None
        if node.id in erased:
            continue
        value = _literal_value(node)
        if value is None:
            continue
        if value in _COMPUTED_LOADERS:
            return None  # `module["require"](...)`: a loader this cannot follow
        if value in _NOT_A_SPECIFIER and not _load_position(node):
            continue
        if value in values or not value or "\n" in value:
            continue
        values.add(value)
        target = _load_target(file.path, value, ctx.repo_dir, runs)
        if target is None:
            if _alias_matches(value, file.path, ctx, runs) or (
                _PATH_LIKE.match(value) and _may_name_a_file(value, file.path, ctx, runs)
            ):
                return None
            if not _PATH_LIKE.match(value) and _bare_names_redirected(runs):
                return None  # `NODE_PATH=src`: a bare name may be a checkout file
            continue
        if target == "":
            found.extend(_package_mocks(value, file.path, runs))
            continue
        found.append(target)
        found.extend(_alternatives(target, value))
    return found


def _misparsed_generic_call(node: Node) -> tuple[Node, list[Node]] | None:
    """``(function, arguments)`` of a generic call the grammar reads as two
    comparisons: ``vi.mock<typeof import("./x")>("./x", f)`` parses as
    ``(vi.mock < typeof import("./x")) > ("./x", f)``."""
    if node.type != "binary_expression" or _text(node.child_by_field_name("operator") or node) != ">":
        return None
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None or left.type != "binary_expression" or right.type != "parenthesized_expression":
        return None
    if _text(left.child_by_field_name("operator") or left) != "<":
        return None
    function = left.child_by_field_name("left")
    if function is None or function.type not in ("member_expression", "identifier"):
        return None
    inner = next((c for c in right.named_children if c.type != "comment"), None)
    if inner is None:
        return None
    arguments = [c for c in inner.named_children if c.type != "comment"] if inner.type == "sequence_expression" else [inner]
    return function, arguments

#: The module mocks that take a factory as their second argument.
_FACTORY_MOCKS = frozenset({"mock", "doMock", "unstable_mockModule", "module"})
#: Calls that hand a factory the real module.
_ORIGINALS = frozenset({"vi.importActual", "jest.requireActual"})


def _factory_spares(
    arguments: list[Node],
    names: set[str],
    api: _MockApi,
    accessors: frozenset[str] = frozenset(),
    kept: str | None = None,
    spec: str | None = None,
    file: ts_scope.File | None = None,
    repo_dir: str | None = None,
    aliases: list[_Alias] | None = None,
    allowed: frozenset[str] | None = None,
) -> bool:
    """Whether a module mock's factory leaves every name the route takes
    alone: an object literal (returned by the factory, through ``async`` and a
    ``const`` holding the original) whose entries are spreads of the real
    module or plain keys no route name spells. A spread is the real module
    only when it is the factory's parameter (``importOriginal()``) or
    ``vi.importActual``/``jest.requireActual`` of the SAME specifier
    (:func:`_is_original`). An accessor entry proven to answer the literal
    the removal keeps (:func:`_answers`, ``useFlag: () => true`` for
    ``treatment: true``) answers what the fold does, so it is spared too,
    while nothing can change that answer (:func:`_answer_holds`). A mock with
    no factory, or anything this cannot read, replaces them. With ``allowed``
    (a key module's, :func:`_keyless_exports`), every plain key must be one
    of those names."""
    if len(arguments) < 2:
        return False
    factory = arguments[1]
    while factory.type in wt._TRANSPARENT:
        factory = wt._operand(factory) or factory
        if factory.type not in wt._TRANSPARENT:
            break
    if factory.type not in ("arrow_function", "function_expression", "function"):
        return False
    originals = {n for n in wt._parameter_names(factory)}
    body = factory.child_by_field_name("body")
    value: Node | None = body
    if body is not None and body.type == "statement_block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if not statements or statements[-1].type != "return_statement":
            return False
        for statement in statements[:-1]:
            declarators = [c for c in statement.named_children if c.type == "variable_declarator"]
            if statement.type != "lexical_declaration" or len(declarators) != 1:
                return False
            name = declarators[0].child_by_field_name("name")
            if name is None or name.type != "identifier" or not _is_original(
                declarators[0].child_by_field_name("value"), originals, api, spec
            ):
                return False
            originals.add(_text(name))
        value = next((c for c in statements[-1].named_children if c.type != "comment"), None)
    value = _unwrapped(value)
    if value is None or value.type != "object":
        return False
    answered: set[str] = set()
    plain = True  # every answering entry a plain function, which no reset touches
    for entry in value.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "spread_element":
            inner = next((c for c in entry.named_children if c.type != "comment"), None)
            if not _is_original(inner, originals, api, spec):
                return False
            continue
        if entry.type == "shorthand_property_identifier":
            label = _text(entry)
        elif entry.type in ("pair", "method_definition"):
            key = entry.child_by_field_name("key") if entry.type == "pair" else entry.child_by_field_name("name")
            if key is None or key.type == "computed_property_name":
                return False
            label = ts_mock_config.plain_string(key) if key.type == "string" else _text(key)
        else:
            return False
        if label is None or label == "default":
            return False
        if label in accessors and kept is not None and _answers(entry, kept):
            answered.add(label)
            held = _unwrapped(entry.child_by_field_name("value") if entry.type == "pair" else entry)
            plain = plain and held is not None and held.type in ("arrow_function", "function_expression", "function", "method_definition")
            continue
        if label in names or (allowed is not None and label not in allowed):
            return False
    if answered and (
        file is None or repo_dir is None or not _answer_holds(file, arguments[1], answered, api, repo_dir, aliases or [], plain)
    ):
        return False
    return True


#: Values an exported ``const`` may hold and still carry no key: data and code
#: written in place (a name, a member or a call may be the key's holder).
_KEYLESS_VALUES = frozenset(
    {
        "string", "number", "true", "false", "null", "undefined", "template_string", "regex",
        "arrow_function", "function_expression", "function", "class",
    }
)


def _keyless_exports(module: str, ctx: _Context) -> frozenset[str]:
    """The names ``module`` (a key module) exports that provably carry no key
    of the flag, so a factory may replace them: a function, generator or
    class declared there under its own name, or a ``const`` holding a literal
    or a function or class written in place, and none named like a carrier
    (:attr:`Plan.carriers`). A barrel, an export list (``export { E as F }``),
    a default export, a ``let`` or a ``const`` holding a name, a member or a
    call is not proven: it may hand on the enum or object a read takes the
    key from. An unreadable module proves nothing."""
    carriers = ctx.carriers.get(module)
    if carriers is None:
        return frozenset()  # a barrel, or a marker for a module this cannot read
    source = _read(module)
    file = _files(ctx.repo_dir).file(module, source) if source is not None else None
    if file is None or file.root.has_error:
        return frozenset()
    found: set[str] = set()
    for statement in file.root.named_children:
        if statement.type != "export_statement" or statement.child_by_field_name("source") is not None:
            continue
        declaration = statement.child_by_field_name("declaration")
        if declaration is None:
            continue
        if declaration.type in (
            "function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration"
        ):
            name = declaration.child_by_field_name("name")
            if name is not None:
                found.add(_text(name))
        elif declaration.type == "lexical_declaration" and _text(declaration).startswith("const"):
            for declarator in declaration.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name, value = declarator.child_by_field_name("name"), declarator.child_by_field_name("value")
                if name is not None and name.type == "identifier" and value is not None and value.type in _KEYLESS_VALUES:
                    found.add(_text(name))
    return frozenset(found - carriers)


def _answers(entry: Node, kept: str) -> bool:
    """Whether a factory entry is a function answering the literal ``kept``
    on every call, by a whitelist of shapes whose answer is read off the text:
    a non-``async``, non-generator arrow, function or method whose body is
    ``kept`` or ``return kept;`` (``() => true``,
    ``function () { return true }``); ``vi.fn``/``jest.fn`` of one; or a
    bare ``vi.fn()``/``jest.fn()`` with ONE ``mockReturnValue(kept)`` or
    ``mockImplementation(<such a function>)`` link. A ``*Once`` link answers
    otherwise at first, any other link may change it, and an ``async``
    function answers a Promise, which an un-awaited read takes as truthy."""
    value = entry.child_by_field_name("value") if entry.type == "pair" else entry
    value = _unwrapped(value)
    if value is None:
        return False
    if value.type == "call_expression":
        function = value.child_by_field_name("function")
        arguments = mock_stubs.ts_arguments(value)
        if function is None or len(arguments) != 1 or value.child_by_field_name("type_arguments") is not None:
            return False
        if _plain_fn(function):
            value = _unwrapped(arguments[0])  # `vi.fn(() => true)`
        elif function.type == "member_expression" and function.child_by_field_name("optional_chain") is None:
            link = function.child_by_field_name("property")
            start = _unwrapped(function.child_by_field_name("object"))
            if (
                link is None
                or start is None
                or start.type != "call_expression"
                or mock_stubs.ts_arguments(start)
                or not _plain_fn(start.child_by_field_name("function"))
            ):
                return False
            first = _unwrapped(arguments[0])
            if _text(link) == "mockReturnValue":
                return first is not None and first.type == kept
            if _text(link) != "mockImplementation":
                return False
            value = first
        else:
            return False
    if value is None or value.type not in ("arrow_function", "function_expression", "function", "method_definition"):
        return False
    if _has_modifier(value, ("async", "*", "get", "set")):
        return False
    body = value.child_by_field_name("body")
    if body is not None and body.type == "statement_block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if len(statements) != 1 or statements[0].type != "return_statement":
            return False
        body = next((c for c in statements[0].named_children if c.type != "comment"), None)
    body = _unwrapped(body)
    return body is not None and body.type == kept


def _plain_fn(function: Node | None) -> bool:
    """``vi.fn`` or ``jest.fn``, spelled plainly."""
    return function is not None and function.type == "member_expression" and "".join(_text(function).split()) in ("vi.fn", "jest.fn")


def _has_modifier(function: Node, tokens: tuple[str, ...]) -> bool:
    """Whether a function or method carries one of ``tokens`` before its body
    (``async``, a generator's ``*``, an accessor's ``get``/``set``)."""
    for child in function.children:
        if child.type in ("formal_parameters", "statement_block") or child == function.child_by_field_name("body"):
            return False
        if child.type in tokens:
            return True
    return False


def _is_original(node: Node | None, originals: set[str], api: _MockApi, spec: str | None = None) -> bool:
    """Whether ``node`` is the real module the mock replaces:
    ``importOriginal()`` (the factory's parameter), a name holding it, or
    ``vi.importActual(spec)`` / ``jest.requireActual(spec)`` of the mock's
    own specifier ``spec``, through ``await`` and parentheses. Any other
    specifier is another module, whatever it exports."""
    node = _unwrapped(node)
    if node is None:
        return False
    if node.type == "identifier":
        return _text(node) in originals
    if node.type != "call_expression":
        return False
    # `await orig<T>()` parses as a call whose function is `await orig`.
    function = _unwrapped(node.child_by_field_name("function"))
    if function is None:
        return False
    if function.type == "identifier" and _text(function) in originals:
        return True
    if not ("".join(_text(function).split()) in _ORIGINALS or api.method_of(function) in ("importActual", "requireActual")):
        return False
    arguments = mock_stubs.ts_arguments(node)
    return spec is not None and len(arguments) == 1 and wt._mock_specifier(arguments[0]) == spec


#: Calls and runner options that wipe a mock's answer: a reset or restore of
#: one mock, of every mock, or by the runner before each test. They touch mock
#: functions and spies only, never a plain function.
_RESETS = re.compile(r"(?<![\w$])(?:resetAllMocks|restoreAllMocks|mockReset|mockRestore|resetMocks|restoreMocks)(?![\w$])")
#: Calls that give a mock function another answer, reach it to do so, or put
#: the real module back.
_RESTUBS = re.compile(
    r"(?<![\w$])(?:mock(?:ReturnValue|Implementation|ResolvedValue|RejectedValue|Throw)(?:Once)?|mockReturnThis"
    r"|withImplementation|spyOn|mocked|importMock|requireMock|unmock|doUnmock|dontMock|deepUnmock)(?![\w$])"
)
#: A file the runner runs as a test: a mock in one acts in that file's module
#: registry only. A file under `__tests__/` without the suffix may be a helper.
_TEST_NAME = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$")
#: The runners' mock objects, whose computed members may be any call.
_MOCK_OBJECTS = frozenset({"vi", "jest", "vitest"})
#: Loads whose modules are chosen by a pattern this does not expand.
_PATTERN_LOADS = frozenset({"import.meta.glob", "import.meta.globEager", "require.context"})
#: Setup modules known to call no reset and stub nothing.
_HARMLESS_SETUP = re.compile(r"^@testing-library/jest-dom(?:/(?:vitest|extend-expect|jest-globals))?$")
#: A test written for vitest: it imports the runner, or uses its `vi` global.
_VITEST_TEST = re.compile(r"""from\s*["']vitest["']|(?<![\w$.])vi\.""")
#: How many modules the mocking file's loads are followed through.
_ANSWER_REACH = 400
#: What a scan finds: a reset (harmless to a plain function), a re-stub, or
#: something it cannot read (which may be either).
_RESET, _RESTUB, _UNKNOWN = "reset", "restub", "unknown"


def _answer_holds(
    file: ts_scope.File, factory: Node, answered: set[str], api: _MockApi, repo_dir: str,
    aliases: list[_Alias] | None = None, plain: bool = False,
) -> bool:
    """Whether nothing can change what the ``answered`` entries of a module
    mock's factory answer, for every test the mock acts in.

    The mock must be in a file the runner runs as a test (one in a setup file
    or a helper acts in every test that loads it). The test's whole run
    environment must be readable and inside the whitelist
    :mod:`ts_mock_env` reads (runner configs, plugins, transformers, JSX
    import sources, Babel, the package manager, aliases every runner agrees
    on). Then, in the test file, every module of the checkout it loads
    (:func:`_walk_loads`, by :func:`_load_target`, which fails closed) and
    every setup file the runners list, with what each loads:

    * no re-stub may appear (``mockReturnValue``, ``mockImplementation``,
      ``mockThrow``, a ``*Once`` call, ``spyOn``, ``vi.mocked``,
      ``importMock``, an ``unmock``), outside this factory and, in the test
      file, outside other module mocks whose text names no answered entry;
    * nothing may be unreadable: a computed member of ``vi``/``jest``, a
      ``@jsx*`` pragma, a load no resolver reads or chosen by a pattern, more
      than :data:`_ANSWER_REACH` modules;
    * and no reset may apply, unless every answering entry is a plain
      function, arrow or method (no ``vi.fn``): resets touch mocks only."""
    from flag_cleanup import source_bytes, ts_mock_env

    if not _TEST_NAME.search(file.path.replace("\\", "/")):
        return False
    text = source_bytes.of(file.root).decode("utf-8", "replace")
    # A test written for vitest makes a `vite.config.*` its runner's config,
    # whatever the manifests list.
    env = ts_mock_env.environment(repo_dir, bool(_VITEST_TEST.search(text)))
    found = set(env.findings)
    if _UNKNOWN in found:
        return False
    skip = [factory] + [
        node for node in cross_file_keys.walk(file.root)
        if node.type == "call_expression" and node != factory and api.method(node) in _MODULE_MOCKS
        and not any(re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", _text(node)) for name in answered)
    ]
    found |= _code_findings(file.root, skip)
    files = ts_scope.Files(repo_dir)
    seen = {file.path}
    found |= _walk_loads(file, files, repo_dir, env, seen)
    for entry in env.setup_files:
        if _UNKNOWN in found:
            break
        found |= _setup_findings(entry, files, repo_dir, env, seen)
    if _UNKNOWN in found or _RESTUB in found:
        return False
    return plain or _RESET not in found


def _setup_findings(entry: str, files: ts_scope.Files, repo_dir: str, env, seen: set[str]) -> set[str]:
    """What a setup file a runner lists, and every module it loads, hold
    (resets and re-stubs alike: a setup file runs in each test's module
    registry); a file that cannot be found, or a package other than
    :data:`_HARMLESS_SETUP`, is unknown."""
    if not os.path.isabs(entry):
        return set() if _HARMLESS_SETUP.match(entry) else {_UNKNOWN}
    target = _local_file(Path(entry).parent, "./" + Path(entry).name)
    if target is None:
        return {_UNKNOWN}
    if str(target) in seen:
        return set()
    seen.add(str(target))
    text = _read(str(target))
    loaded = files.file(str(target), text) if text is not None else None
    if loaded is None:
        return {_UNKNOWN}
    return _code_findings(loaded.root) | _walk_loads(loaded, files, repo_dir, env, seen)


#: A comment that chooses a JSX runtime or factory (`@jsxImportSource`,
#: `@jsxRuntime`, `@jsx`, `@jsxFrag`): JSX then loads a module nobody wrote.
_JSX_PRAGMA = re.compile(r"@jsx(?:ImportSource|Runtime|Frag)?\b")


def _code_findings(root: Node, restub_skip: list[Node] = ()) -> set[str]:
    """What one file's code holds, comments out: a reset token anywhere, a
    re-stub token outside ``restub_skip``, a computed member of a mock
    object, a JSX pragma comment."""
    from flag_cleanup import source_bytes

    data = bytearray(source_bytes.of(root))
    found: set[str] = set()
    for node in cross_file_keys.walk(root):
        if node.type == "comment":
            if _JSX_PRAGMA.search(_text(node)):
                found.add(_UNKNOWN)  # `/** @jsxImportSource @/jsx */`
            data[node.start_byte:node.end_byte] = b" " * (node.end_byte - node.start_byte)
        elif node.type == "subscript_expression":
            owner = node.child_by_field_name("object")
            while owner is not None and owner.type in wt._TRANSPARENT:
                owner = wt._operand(owner)
            index = node.child_by_field_name("index")
            if owner is not None and owner.type == "identifier" and _text(owner) in _MOCK_OBJECTS:
                if index is None or ts_mock_config.plain_string(index) is None:
                    found.add(_UNKNOWN)  # `vi[name]()`, `(vi as any)["reset" + "AllMocks"]()`
    if _RESETS.search(data.decode("utf-8", "replace")):
        found.add(_RESET)
    for node in restub_skip:
        data[node.start_byte:node.end_byte] = b" " * (node.end_byte - node.start_byte)
    if _RESTUBS.search(data.decode("utf-8", "replace")):
        found.add(_RESTUB)
    return found


def _walk_loads(start: ts_scope.File, files: ts_scope.Files, repo_dir: str, env, seen: set[str]) -> set[str]:
    """:func:`_code_findings` of every module of the checkout ``start``
    loads, transitively; a load that cannot be read, or a walk past
    :data:`_ANSWER_REACH`, is :data:`_UNKNOWN`."""
    found: set[str] = set()
    queue = list(_loads(start, repo_dir, env))
    while queue:
        target = queue.pop()
        if target is None:
            return found | {_UNKNOWN}
        if target in seen:
            continue
        seen.add(target)
        if len(seen) > _ANSWER_REACH:
            return found | {_UNKNOWN}
        text = _read(target)
        loaded = files.file(target, text) if text is not None else None
        if loaded is None:
            return found | {_UNKNOWN}
        found |= _code_findings(loaded.root)
        if _UNKNOWN in found:
            return found
        queue.extend(_loads(loaded, repo_dir, env))
    return found


#: Extensions a runner may pick for an extensionless specifier, in any order.
_CODE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


def _loads(file: ts_scope.File, repo_dir: str, env) -> list[str | None]:
    """The checkout modules ``file`` loads: each import, ``require``,
    ``import()``, ``vi.importActual``/``jest.requireActual`` and ``export …
    from``, resolved by :func:`_load_target`. ``None`` stands for a load this
    cannot read: a specifier that is not a plain string, one chosen by a
    pattern (``import.meta.glob``, ``require.context``), one no resolver
    reads. A package outside the checkout is left out, unless a root
    ``__mocks__`` file stands in for it. For a module of the checkout, every
    file the specifier may name under another runner's extension order, and
    a ``__mocks__`` file beside it, are loads too."""
    found: list[str | None] = []
    made = _made_loads(file)
    for node in cross_file_keys.walk(file.root):
        source = None
        if node.type in ("import_statement", "export_statement"):
            source = node.child_by_field_name("source")
            if source is None:
                continue
            if any(c.type == "type" for c in node.children):
                continue  # `import type`: nothing runs
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            spelled = "".join(_text(function).split()) if function is not None else ""
            if spelled in _PATTERN_LOADS:
                found.append(None)
                continue
            if node.id not in made and (
                function is None or not (function.type == "import" or spelled == "require" or spelled in _ORIGINALS)
            ):
                continue
            arguments = mock_stubs.ts_arguments(node)
            source = arguments[0] if len(arguments) == 1 else None
            if source is None:
                found.append(None)
                continue
        else:
            continue
        spec = cross_file_ts._string_value(source)
        target = None if spec is None else _load_target(file.path, spec, repo_dir, env)
        if target == "":
            found.extend(_package_mocks(spec, file.path, env))
            continue
        found.append(target)
        if target is not None:
            found.extend(_alternatives(target, spec))
    return found


def _alternatives(target: str, spec: str) -> list[str]:
    """Other files ``spec`` may name than ``target``: the same stem under
    another code extension (for a specifier without one), and the
    ``__mocks__`` file beside it, which a runner loads in its place."""
    path = Path(target)
    found: list[str] = []
    if path.suffix in _CODE_SUFFIXES and not spec.endswith(path.suffix) and path.stem != "index":
        found.extend(str(path.with_suffix(s)) for s in _CODE_SUFFIXES if s != path.suffix and path.with_suffix(s).is_file())
        # ... and a directory of that name, whose index another resolver may pick.
        found.extend(str(path.with_suffix("") / f"index{s}") for s in _CODE_SUFFIXES if (path.with_suffix("") / f"index{s}").is_file())
    for suffix in _CODE_SUFFIXES:
        mock = path.parent / "__mocks__" / (path.stem + suffix)
        if mock.is_file():
            found.append(str(mock.resolve()))
    return found


def _package_mocks(spec: str, reader: str, env) -> list[str]:
    """A root ``__mocks__`` file for a package (``__mocks__/react.ts``), which
    jest loads in the package's place for every test, beside any runner's
    home or the checkout's root."""
    found: list[str] = []
    homes = {env.root, *(h for r in env.runners_for(reader) for h in r.homes)}
    for home in homes:
        for suffix in _CODE_SUFFIXES:
            mock = home / "__mocks__" / (spec + suffix)
            if mock.is_file():
                found.append(str(mock.resolve()))
    return found


def _load_target(reader: str, spec: str, repo_dir: str, env) -> str | None:
    """The checkout file ``spec`` loads from ``reader``, ``""`` for a package
    proven to lie outside the checkout, else ``None``: what cannot be read
    may load anything.

    Every runner that may run the reader (``env.runners_for``) applies its
    own aliases first, in its order (a vite alias or ``find`` regex, a jest
    ``moduleNameMapper`` pattern); a runner none of whose aliases match
    resolves the specifier as written. All of them must agree, else the load
    is unknown. Resolution as written (:func:`_plain_target`) is the route
    walk's (:func:`_resolve`), then a relative data file (unless a jest
    transform makes data run code), then a package."""
    from flag_cleanup import ts_mock_env

    plain = _plain_target(reader, spec, repo_dir, env)
    runners = env.runners_for(reader)
    if not runners:
        return plain
    answers: set = set()
    for runner in runners:
        answer = _runner_target(runner, reader, spec, repo_dir, env, ts_mock_env)
        answers.add(plain if answer is _NO_MATCH else answer)
        if len(answers) > 1:
            return None  # two runners send the specifier to different places
    return answers.pop()


def _plain_target(reader: str, spec: str, repo_dir: str, env) -> str | None:
    target = _resolve(reader, spec, repo_dir)
    if target is not None:
        resolved = str(Path(target).resolve())
        if "node_modules" in Path(resolved).parts and not spec.startswith((".", "/")) and _runner_package(spec, reader, repo_dir):
            return ""
        return resolved
    if not env.data_code and _data_file(reader, spec):
        return ""  # a style, image or other data file: no code runs
    if spec.startswith((".", "/")):
        return None
    if spec in _RUNNER_MODULES or _HARMLESS_SETUP.match(spec) or spec in _NODE_BUILTINS:
        return ""
    return "" if _runner_package(spec, reader, repo_dir) else None


#: :func:`_runner_target`: no alias of the runner applies to the specifier.
_NO_MATCH = object()


def _runner_target(runner, reader: str, spec: str, repo_dir: str, env, ts_mock_env) -> object:
    """What one runner's first matching alias makes of ``spec``:
    :data:`_NO_MATCH`, a checkout file, ``""`` for a package proven outside
    the checkout, or ``None`` when the alias cannot be evaluated or its
    target cannot be read."""
    for alias in runner.aliases:
        find, replacement = alias.find, alias.replacement
        if alias.kind == "vite" and isinstance(find, str):
            if spec != find and not spec.startswith(find.rstrip("/") + "/"):
                continue
            mapped = replacement + spec[len(find):]
        else:
            pattern = find.pattern if isinstance(find, ts_mock_env.Regex) else find
            flags = find.flags if isinstance(find, ts_mock_env.Regex) else ""
            if not isinstance(pattern, str) or not ts_mock_env.js_regex_ok(pattern) or set(flags) - {"i"}:
                return None
            compiled = resolver_configs.js_regex_runnable(pattern, spec, re.IGNORECASE if "i" in flags else 0)
            if compiled is None:
                return None  # a key this may not run cheaply: the load is unknown
            match = compiled.search(spec)
            if match is None:
                continue
            filled = re.sub(r"\$(\d+)", lambda m: match.group(int(m.group(1))) or "", replacement)
            mapped = filled if alias.kind == "jest" else spec[:match.start()] + filled + spec[match.end():]
        mapped = mapped.replace("<rootDir>", str(alias.base))
        if alias.kind == "vite" and mapped.startswith("/"):
            # Vite reads a `/`-prefixed id under its `root` first, then as a
            # path of the file system: both may exist, and then which one
            # loads depends on the dev server's rules, so the load is unknown.
            under_root = _target_file(alias.root or alias.base, "." + mapped)
            absolute = _target_file(Path("/"), mapped)
            found = {str(Path(f).resolve()) for f in (under_root, absolute) if f is not None}
            return found.pop() if len(found) == 1 else None
        if os.path.isabs(mapped):
            found = _target_file(alias.base, mapped)
            return str(Path(found).resolve()) if found is not None else None
        if alias.kind == "jest" and mapped.startswith("."):
            found = _target_file(alias.base, mapped)
            return str(Path(found).resolve()) if found is not None else None
        return _plain_target(reader, mapped, repo_dir, env)
    return _NO_MATCH


#: `require("module").builtinModules` of Node 22, without the `_` internals:
#: a bare name a runner resolves to Node's own module.
_NODE_BUILTINS = frozenset({
    "assert", "assert/strict", "async_hooks", "buffer", "child_process", "cluster", "console", "constants",
    "crypto", "dgram", "diagnostics_channel", "dns", "dns/promises", "domain", "events", "fs", "fs/promises",
    "http", "http2", "https", "inspector", "inspector/promises", "module", "net", "os", "path", "path/posix",
    "path/win32", "perf_hooks", "process", "punycode", "querystring", "readline", "readline/promises", "repl",
    "stream", "stream/consumers", "stream/promises", "stream/web", "string_decoder", "sys", "timers",
    "timers/promises", "tls", "trace_events", "tty", "url", "util", "util/types", "v8", "vm", "wasi",
    "worker_threads", "zlib",
})
def _runner_package(spec: str, reader: str, repo_dir: str) -> bool:
    """Whether bare ``spec`` is a package a test runner loads from outside the
    checkout, once the runner's own aliases have been applied (the caller
    does that) and the configuration has been found readable
    (:func:`ts_mock_env.environment` rules out a Babel module resolver): no
    ``paths``/``baseUrl`` of any compiler config can read it
    (:func:`cross_file_ts.names_package`), no ``package.json`` of the
    checkout is named for it or links it (``overrides``, ``resolutions``),
    and it is declared above the reader by a version, or installed in a
    ``node_modules`` above it as a real directory."""
    if spec.startswith("node:"):
        return True
    if not spec or spec.startswith((".", "/", "#")):
        return False
    if not cross_file_ts.names_package(reader, spec, repo_dir, every_reading=True):
        return False
    from flag_cleanup import source_index

    parts = spec.split("/")
    package = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    try:
        _babel, manifests = cross_file_ts._manifests(root)
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    for data in manifests:
        if not isinstance(data, dict) or data.get("name") == package or cross_file_ts._linked_override(data, package):
            return False
    directory = Path(reader).resolve().parent
    while True:
        linked = directory / "node_modules" / package
        if linked.exists():
            resolved = linked.resolve()
            if resolved.is_relative_to(root) and "node_modules" not in resolved.relative_to(root).parts:
                return False  # a workspace link into the checkout
            return True
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return False
            if isinstance(data, dict):
                for kind in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                    wanted = data.get(kind)
                    if isinstance(wanted, dict) and package in wanted:
                        version = wanted[package]
                        return isinstance(version, str) and not version.startswith(
                            ("file:", "link:", "portal:", "workspace:", "npm:", "patch:", ".", "/", "~/")
                        )
        if directory == root or directory.parent == directory or not directory.is_relative_to(root):
            return False
        directory = directory.parent


def _local_file(base: Path, spec: str) -> Path | None:
    """The file a relative specifier names from ``base``, as a resolver tries it."""
    target = (base / spec).resolve()
    extensions = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".json")
    candidates = [target, *(target.with_name(target.name + e) for e in extensions), *(target / f"index{e}" for e in extensions)]
    return next((c for c in candidates if c.is_file()), None)


def _chain(node: Node | None) -> tuple[str, str | None] | None:
    """``(root, first member)`` of a member chain rooted at a plain name
    (``("globalThis", "posthog")`` for ``window.posthog.x``), through
    :data:`wrapper_ts._TRANSPARENT`; the member is ``None`` for the bare
    name, and ``"?"`` for a computed one."""
    steps: list[str] = []
    seen = 0
    while node is not None and seen < 64:
        seen += 1
        if node.type in wt._TRANSPARENT:
            node = wt._operand(node)
        elif node.type == "member_expression":
            prop = node.child_by_field_name("property")
            steps.append(_text(prop) if prop is not None else "?")
            node = node.child_by_field_name("object")
        elif node.type == "subscript_expression":
            index = node.child_by_field_name("index")
            steps.append((ts_mock_config.plain_string(index) or "?") if index is not None else "?")
            node = node.child_by_field_name("object")
        elif node.type == "identifier":
            return wt.global_root(_text(node)), (steps[-1] if steps else None)
        else:
            return None
    return None


def _matches(chain: tuple[str, str | None] | None, globals_: set[tuple[str, str | None]], second: str | None) -> bool:
    if chain is None:
        return False
    root, member = chain
    member = member if member is not None else second
    for g_root, g_member in globals_:
        if root != g_root:
            continue
        if g_member is None or member is None or member == "?" or member == g_member:
            return True
    return False


def _global_writes(file: ts_scope.File, globals_: set[tuple[str, str | None]], api: _MockApi) -> list[Node]:
    """Each write ``file`` makes to a global the route reads: an assignment,
    update or ``delete`` through it, a stub or ``Object.assign`` of it, or
    ``stubEnv``/``stubGlobal``. A name the file binds itself is not the global."""
    found: list[Node] = []
    local = {r for r, _ in globals_ if not wt._global_name(file, r)}
    live = {g for g in globals_ if g[0] not in local}
    if not live:
        return found
    for node in cross_file_keys.walk(file.root):
        target = wt._write_target(node)
        if target is not None:
            chain = _chain(target)
            if chain is not None and chain[1] is not None and _matches(chain, live, None):
                found.append(node)
            continue
        if node.type != "call_expression":
            continue
        method = api.method(node)
        arguments = mock_stubs.ts_arguments(node)
        if method == "stubEnv":
            if any(g[0] == "process" and g[1] in (None, "env") for g in live):
                found.append(node)
        elif method == "stubGlobal":
            name = ts_mock_config.plain_string(arguments[0]) if arguments else None
            if any(g[0] == "globalThis" and (g[1] is None or name is None or g[1] == name) for g in live):
                found.append(node)
        elif (method in _SPIES or mock_stubs.ts_callee(node) in _WRITERS) and arguments:
            second = ts_mock_config.plain_string(arguments[1]) if len(arguments) > 1 else None
            if len(arguments) > 1 and second is None:
                second = "?"
            if _matches(_chain(arguments[0]), live, second):
                found.append(node)
    return found


# --- loaders that replace a module's imports or variables ------------------------

#: Packages whose call loads a module with some of its imports replaced
#: (``proxyquire("./a", {"./keys": stub})``), or with its top-level variables
#: writable (``rewire("./a").__set__("K", v)``).
_PROXYQUIRE = frozenset({"proxyquire"})
_REWIRE = frozenset({"rewire"})
#: What ``rewire`` and ``babel-plugin-rewire`` add to a module to replace its variables.
_REWIRE_API = frozenset(
    {"__set__", "__get__", "__with__", "__Rewire__", "__ResetDependency__", "__RewireAPI__", "__GetDependency__"}
)


def _chain_root(node: Node | None, made: frozenset[int] = frozenset()) -> Node | None:
    """The leftmost operand of a chain of members and argument-less calls
    (``pq`` of ``pq.noCallThru().load``): the loader, configured. A call
    with arguments (``rewire("./a")``) is a loaded module, and ends it."""
    while node is not None:
        if node.type in wt._TRANSPARENT:
            node = wt._operand(node)
        elif node.type == "member_expression":
            node = node.child_by_field_name("object")
        elif node.type == "call_expression" and not _require_of(node, made):
            if mock_stubs.ts_arguments(node):
                return None
            node = node.child_by_field_name("function")
        else:
            return node
    return None


def _require_of(call: Node, made: frozenset[int] = frozenset()) -> str | None:
    """The specifier of ``require("x")``, or of a call in ``made`` (a
    ``require`` ``createRequire`` made, :func:`_made_loads`), else None."""
    function = call.child_by_field_name("function")
    if call.id not in made and (function is None or function.type != "identifier" or _text(function) != "require"):
        return None
    arguments = mock_stubs.ts_arguments(call)
    return cross_file_ts._string_value(arguments[0]) if arguments else None


def _loader_names(file: ts_scope.File, packages: frozenset[str]) -> set[str]:
    """The names ``file`` binds to one of ``packages`` (an import, a
    ``require``, an alias, a configured copy: ``const pq = proxyquire.noCallThru()``),
    to a fixed point."""
    names = {i.local for i in file.imports if (i.specifier or "") in packages and not i.type_only}
    made = _made_loads(file)
    declarators = [n for n in cross_file_keys.walk(file.root) if n.type == "variable_declarator"]
    grew = True
    while grew:
        grew = False
        for d in declarators:
            name, value = d.child_by_field_name("name"), d.child_by_field_name("value")
            if name is None or name.type != "identifier" or value is None or _text(name) in names:
                continue
            if _loads_from(value, names, packages, made):
                names.add(_text(name))
                grew = True
    return names


def _loads_from(node: Node | None, names: set[str], packages: frozenset[str], made: frozenset[int] = frozenset()) -> bool:
    root = _chain_root(node, made)
    if root is None:
        return False
    if root.type == "identifier":
        return _text(root) in names
    return root.type == "call_expression" and _require_of(root, made) in packages


def _substitutions(
    file: ts_scope.File, ctx: _Context, read_files: set[str], reach: "_Reach"
) -> list[tuple[Node, str]]:
    """Each load that replaces a route module or a variable of the code under
    test: a ``proxyquire`` stub keyed by a specifier that names a route module
    (read from the loaded module), a stub map this cannot read for a module
    that may reach the read, and ``rewire``'s ``__set__``/``__with__`` (or
    ``babel-plugin-rewire``'s ``__Rewire__``) on a file holding a read or a
    route module."""
    found: list[tuple[Node, str]] = []
    proxy = _loader_names(file, _PROXYQUIRE)
    rewire = _loader_names(file, _REWIRE)
    rewires = any(name in file.source for name in _REWIRE_API)
    made = _made_loads(file)
    for node in cross_file_keys.walk(file.root):
        if node.type != "call_expression":
            continue
        function = node.child_by_field_name("function")
        arguments = mock_stubs.ts_arguments(node)
        spec = cross_file_ts._string_value(arguments[0]) if arguments else None
        if proxy and len(arguments) >= 2 and _loads_from(function, proxy, _PROXYQUIRE, made):
            if spec is None:
                found.append((node, "?a module this cannot read"))
                continue
            target = _resolve(file.path, spec, ctx.repo_dir)
            base = str(Path(target).resolve()) if target is not None else file.path
            stubs = _unwrapped(arguments[1])
            if stubs is None or stubs.type != "object":
                if target is None or base in read_files or reach.reaches(base):
                    found.append((node, f"?{spec}"))
                continue
            for entry in stubs.named_children:
                if entry.type == "comment":
                    continue
                key = entry.child_by_field_name("key") if entry.type == "pair" else None
                named = cross_file_ts._string_value(key) if key is not None and key.type == "string" else None
                if named is None and key is not None and key.type == "property_identifier":
                    named = _text(key)
                module = ctx.module(named, base) if named is not None or entry.type != "pair" else None
                if named is None and (target is None or base in read_files or reach.reaches(base)):
                    module = module or f"?{spec}"
                if module is not None:
                    found.append((node, module))
                    break
        elif rewire and rewires and arguments and _loads_from(function, rewire, _REWIRE, made):
            target = _resolve(file.path, spec, ctx.repo_dir) if spec is not None else None
            resolved = str(Path(target).resolve()) if target is not None else None
            if spec is None or resolved is None or resolved in read_files or ctx.on_route(resolved):
                found.append((node, resolved or f"?{spec}"))
    # babel-plugin-rewire: the API is an export of the module itself.
    if rewires:
        for imported in file.imports:
            module = str(Path(imported.module).resolve()) if imported.module is not None else None
            if module is None or not (module in read_files or ctx.on_route(module)):
                continue
            uses = [
                n for n in cross_file_keys.walk(file.root)
                if n.type in ("identifier", "property_identifier") and _text(n) in _REWIRE_API
                and (imported.imported in _REWIRE_API and _text(n) == imported.local or n.type == "property_identifier"
                     and n.parent is not None and n.parent.type == "member_expression"
                     and _text(n.parent.child_by_field_name("object") or n) == imported.local)
            ]
            if uses:
                found.append((uses[0], module))
    return found


def _test_only(path: str, files: ts_scope.Files, setups: frozenset[str] | None) -> bool:
    """Whether only test code loads the module at ``path``: something loads
    it, and no production file does, where a production file is a non-test
    file that nothing loads (an entry point) or that a production file loads.
    So a cycle of production modules an entry point reaches is production
    code (``wrapper_ts._test_support`` caches a cycle as test code, which is
    right for its narrower question only), and a module nothing loads is an
    entry point. Loaders are found by the module's last path segment in the
    text of the checkout's files and resolved by :func:`_resolve`; a load that
    does not resolve is not a loader (it only makes more modules test code)."""
    memo: dict[str, bool] = files.__dict__.setdefault("_test_only", {})
    return _loaded(path, files, setups, memo) and not _production(path, files, setups, memo)


def _texts(files: ts_scope.Files) -> dict[str, str]:
    """Every file of the checkout whose loads can load a script, by resolved path."""
    return _state(files.repo_dir).texts


@dataclass
class _SpecIndex:
    """Every literal specifier of the checkout's files, by the two keys
    :func:`_loaders_of` matches a module on: the specifier's
    :func:`_segment`, and its last ``/``-separated part reversed (sorted, so
    the parts ending with a given segment are one run of the list)."""

    by_segment: dict[str, list[tuple[str, str]]]
    by_tail: dict[str, list[tuple[str, str]]]
    tails: list[str]
    every: list[tuple[str, str]]


def _spec_index(files: ts_scope.Files) -> _SpecIndex:
    state = _state(files.repo_dir)
    if state.spec_index is None:
        by_segment: dict[str, list[tuple[str, str]]] = {}
        by_tail: dict[str, list[tuple[str, str]]] = {}
        every: list[tuple[str, str]] = []
        for loader, text in _texts(files).items():
            for spec in _file_specs(loader, text, files):
                pair = (loader, spec)
                every.append(pair)
                by_segment.setdefault(_segment(spec), []).append(pair)
                by_tail.setdefault(spec.rstrip("/").rsplit("/", 1)[-1][::-1], []).append(pair)
        state.spec_index = _SpecIndex(by_segment, by_tail, sorted(by_tail), every)
    return state.spec_index


def _loaders_of(path: str, files: ts_scope.Files) -> set[str]:
    """Every file with a literal load that resolves to ``path``. A load is
    tried when its specifier's :func:`_segment` is the module's, or the
    specifier ends with that segment; both are looked up in
    :func:`_spec_index` (a segment holds no ``/``, so a specifier ends with
    it exactly when its last ``/``-separated part does)."""
    cache = _state(files.repo_dir).loaders
    if path in cache:
        return cache[path]
    segment = _segment(path)
    index = _spec_index(files)
    if not segment or "/" in segment:
        candidates = index.every
    else:
        candidates = list(index.by_segment.get(segment, ()))
        backwards = segment[::-1]
        at = bisect.bisect_left(index.tails, backwards)
        while at < len(index.tails) and index.tails[at].startswith(backwards):
            candidates.extend(index.by_tail[index.tails[at]])
            at += 1
    found: set[str] = set()
    for loader, spec in candidates:
        if loader == path or loader in found:
            continue
        target = _resolve(loader, spec, files.repo_dir)
        if target is not None and str(Path(target).resolve()) == path:
            found.add(loader)
    cache[path] = found
    return found


def _file_specs(path: str, text: str, files: ts_scope.Files) -> list[str]:
    """The literal specifiers a file loads, kept per text for the run: a
    parsed script's by :func:`wrapper_ts._loaded_specifiers` (the reader
    every load consumer shares), a component or a script that does not
    parse by text. A specifier built from literals need not spell the
    module's name, so no text filter runs first."""
    kept = _state(files.repo_dir).__dict__.setdefault("file_specs", {})
    hit = kept.get(path)
    if hit is not None and hit[0] == text:
        return hit[1]
    # The tree alone: a File would also resolve every import (a lookup on
    # disk each), which this reader does not need, for every file of the checkout.
    root = files.tree(path, text) if path.endswith(ts_scope.FAMILY_EXTENSIONS) else None
    if root is not None and not root.has_error:
        specs = wt._loaded_specifiers(root, path)
    else:
        specs = [m.group(2) for m in wt._LOADS.finditer(text)]
    kept[path] = (text, specs)
    return specs


def _is_test_code(path: str, setups: frozenset[str] | None) -> bool:
    if not path.endswith(ts_scope.FAMILY_EXTENSIONS):
        return False  # a component file: production code
    return wt._stubs(path, _read(path) or "") or setups is None or wt._setup_file(path, setups)


def _loaded(path: str, files: ts_scope.Files, setups: frozenset[str] | None, memo: dict) -> bool:
    return bool(_loaders_of(path, files))


def _production(path: str, files: ts_scope.Files, setups: frozenset[str] | None, memo: dict) -> bool:
    """Whether a production file reaches ``path`` (an entry point, through
    non-test files)."""
    return _reached(path, files, setups, memo, set())[0]


def _reached(
    path: str, files: ts_scope.Files, setups: frozenset[str] | None, memo: dict, walk: set[str]
) -> tuple[bool, bool]:
    """``(reached, final)``: ``final`` is False when the answer leaned on a
    module still on ``walk`` (a cycle), which is then not cached, so a module
    is never left marked test code because it was asked about mid-cycle."""
    if path in memo:
        return memo[path], True
    if path in walk:
        return False, False
    walk.add(path)
    loaders = _loaders_of(path, files)
    answer, final = (not loaders and not _is_test_code(path, setups)), True
    for loader in sorted(loaders):
        if answer:
            break
        if _is_test_code(loader, setups):
            continue
        reached, settled = _reached(loader, files, setups, memo, walk)
        answer, final = reached, final and settled
    walk.discard(path)
    if answer or final:
        memo[path] = answer
    return answer, answer or final

def _setup_closure(
    every: list[str], files: ts_scope.Files, setups: frozenset[str] | None, repo_dir: str
) -> set[str]:
    """The setup files among ``every`` (every test file when the setup list
    cannot be read), and every module only test code loads that one of them
    loads, to a fixed point."""
    found: set[str] = set()
    pending: list[str] = []
    for path in every:
        if not os.path.isfile(path):
            continue
        if setups is None:
            if wt._stubs(path, _read(path) or ""):
                pending.append(str(Path(path).resolve()))
        elif wt._setup_file(path, setups):
            pending.append(str(Path(path).resolve()))
    while pending:
        path = pending.pop()
        if path in found:
            continue
        found.add(path)
        file = files.file(path, _state(repo_dir).texts.get(path))
        if file is None:
            continue
        for spec in wt._loaded_specifiers(file.root, path):
            target = _resolve(path, spec, repo_dir)
            if target is None:
                continue
            resolved = str(Path(target).resolve())
            if resolved not in found and _test_only(resolved, files, setups):
                pending.append(resolved)
    return found


def _package_uses(
    file: ts_scope.File, packages: set[str], accessors: frozenset[str], api: _MockApi
) -> list[tuple[Node, str]]:
    """Every node of ``file`` that drives one of ``packages``: a module mock of
    it (any factory: what a factory answers, once, after a reset or from
    another module, is not judged), a use of a name bound from it other than
    calling a read, or a dynamic load of it."""
    found: list[tuple[Node, str]] = []
    for name in sorted(packages):
        for node in cross_file_keys.walk(file.root):
            if node.type == "call_expression" and (
                api.method(node) in _MODULE_MOCKS or mock_stubs.ts_callee(node) in wt._PACKAGE_MOCKS
            ):
                arguments = mock_stubs.ts_arguments(node)
                spec = wt._mock_specifier(arguments[0]) if arguments else None
                if spec is None or wt._names_package(spec, name):
                    found.append((node, name))
        bound = wt._package_bindings(file, name)
        if bound and wt._mentions_beyond_reads(file, bound, accessors):
            node = next(
                (n for n in cross_file_keys.walk(file.root)
                 if n.type == "identifier" and _text(n) in bound and not _is_binding_site(n)),
                file.root,
            )
            found.append((node, name))
        elif wt._loads_package(file, name, bound):
            found.append((_package_load(file, name) or file.root, name))
    return found


def _package_load(file: ts_scope.File, name: str) -> Node | None:
    """The first ``import(...)`` or ``require(...)`` of ``file`` that may load
    package ``name`` (its literal names it, or it is computed): the node a
    dynamic-load refusal names."""
    made = _made_loads(file)
    for node in cross_file_keys.walk(file.root):
        if node.type != "call_expression":
            continue
        function = node.child_by_field_name("function")
        if node.id not in made and (
            function is None or not (function.type == "import" or (function.type == "identifier" and _text(function) == "require"))
        ):
            continue
        arguments = mock_stubs.ts_arguments(node)
        spec = ts_mock_config.plain_string(arguments[0]) if arguments else None
        if spec is None or wt._names_package(spec, name):
            return node
    return None


def _manual_mock_of(path: str, packages: set[str]) -> str | None:
    """The package of ``packages`` a ``__mocks__`` file stands in for
    (``__mocks__/posthog-js.ts``, ``__mocks__/posthog-js/react.ts``,
    ``__mocks__/@scope/pkg/index.js``), else ``None``."""
    posix = Path(path).as_posix()
    if "/__mocks__/" not in posix:
        return None
    tail = posix.rsplit("/__mocks__/", 1)[1]
    stem = re.sub(r"(?:/index)?\.[cm]?[jt]sx?$", "", tail)
    return next((p for p in sorted(packages) if stem == p or stem.startswith(p + "/")), None)


def _config_refusals(ctx: _Context, configs: list[Path]) -> tuple[dict[str, str], list[_Alias]]:
    """``({config: reason}, every alias read)``: a config that turns automock
    on, or maps a specifier naming a route module to another file (a
    ``moduleNameMapper`` stub), refuses; one that cannot be read too."""
    out: dict[str, str] = {}
    aliases: list[_Alias] = []
    segments = ctx.segments()
    repo = ctx.repo_dir
    state = _state(ctx.repo_dir)
    for config in configs:
        key = str(config)
        if key not in state.aliases:
            state.aliases[key] = _aliases_in(config)
        read = state.aliases[key]
        rel = os.path.relpath(config, repo)
        if read is None:
            out[str(config)] = f"{rel} cannot be read, so it may map a module the flag's read goes through"
            continue
        entries, automock = read
        if any(a.key == "" and a.value is None for a in entries):
            # An entry `_aliases_in` could not read whole (a key with escapes,
            # `"\\.(css|less)$"`, or a package target): read the config's
            # mapper by evaluating it, and judge each entry as below.
            mapper = _evaluated_mapper(config)
            if mapper is not None:
                entries = [a for a in entries if not (a.key == "" and a.value is None)] + [
                    _Alias(config, pattern, True, target) for pattern, target in mapper
                ]
        aliases += entries
        if automock:
            out[str(config)] = f"{rel} turns on automock, which replaces the modules the flag's read goes through"
            continue
        for alias in entries:
            segment = _literal_segment(alias)
            if (alias.key == "" and alias.value is None) or set(alias.flags) - {"i"}:
                out.setdefault(str(config), f"{rel} has a module map this cannot read, which may replace a module the flag's read goes through")
                continue
            if segment is None:
                continue
            if "i" in alias.flags:  # `/^\.\/CLIENT$/i` names `./client` too
                if segment.lower() not in {s.lower() for s in segments}:
                    continue
            elif segment not in segments:
                continue
            target = _apply(alias, alias.key) if not alias.regex else (
                _target_file(alias.config.parent, alias.value) if alias.value is not None and "$" not in alias.value else True
            )
            if isinstance(target, str) and ctx.on_route(target):
                continue  # an alias for the module itself
            out.setdefault(
                str(config),
                f"{rel} maps `{alias.key}` to {alias.value or 'code this cannot read'}, so a test may load "
                "another file in place of a module the flag's read goes through",
            )
    return out, aliases


def _evaluated_mapper(config: Path) -> list[tuple[str, str | None]] | None:
    """The ``moduleNameMapper`` entries of a JS/TS jest config, evaluated by
    :mod:`ts_mock_env` (``None`` when it cannot be): ``(pattern, target)``,
    the target ``None`` when it is not one string."""
    from flag_cleanup import ts_mock_env

    text = _read(str(config))
    if text is None or config.suffix == ".json":
        return None
    try:
        value = ts_mock_env._Evaluator(config, text).config()
    except ts_mock_env._Unreadable:
        return None
    mapper = value.get("moduleNameMapper") if isinstance(value, dict) else None
    if not isinstance(mapper, dict):
        return None
    return [(pattern, target if isinstance(target, str) else None) for pattern, target in mapper.items()]


#: What a test-runner configuration spells when it runs test files in one shared module registry.
#: Any ``isolate`` option not spelled as a literal ``true`` counts: a computed
#: value (``isolate: !process.env.CI``), a shorthand property bound elsewhere
#: (``{ isolate }``), and the CLI's ``--isolate=false`` and
#: ``--poolOptions.<pool>.isolate=false``.
_SHARED_REGISTRY = re.compile(
    r"\bisolate\b[\"']?\s*:(?!\s*true\b)"
    r"|\bisolate\b[\"']?\s*[,}]"
    r"|--no-isolate\b|--(?:poolOptions\.[\w-]+\.)?isolate[=\s](?!\s*true\b)"
    r"|\bbun\s+test\b"
)


def _isolated(repo_dir: str) -> bool:
    """Whether every test file runs in a module registry of its own (Jest,
    and Vitest unless ``isolate: false``), so a mock or a spy in one cannot
    reach another's reads. Mocha and Bun's runner share one, and so does a
    configuration this cannot read."""
    state = _state(repo_dir)
    if state.isolated is not None:
        return state.isolated
    state.isolated = _reads_isolated(state.configs_list())
    return state.isolated


def _reads_isolated(configs: list[Path]) -> bool:
    for path in configs:
        if wt._MOCHARC.match(path.name) or path.name == "bunfig.toml":
            return False
        if path.name != "package.json" and not (
            wt._CONFIG_NAME.match(path.name) or ts_mock_config._CONFIG_NAME.match(path.name)
            or ts_mock_config._VITE_NAME.match(path.name)
        ):
            continue
        text = _read(str(path))
        if text is None or _SHARED_REGISTRY.search(text):
            return False
        if path.name == "package.json" and re.search(r'"mocha"\s*:|\bmocha\b', text):
            return False
    return True


#: Loads of more than one module, or of one this cannot name.
_GLOB_LOADS = re.compile(r"import\.meta\.glob|require\.context")
#: By text, the other loaders :func:`_known_loads` reads in a parse: code
#: built from a string, SystemJS, webpack's escape to ``require``, and a
#: runner loader not called with a literal.
_SPELLED_LOADERS = re.compile(
    r"(?<![\w$])(?:eval|__non_webpack_require__)(?![\w$])|(?<![\w$.])(?:Function\s*\(|System\s*[.\[])"
    r"|(?<![\w$])(?:import|require)(?:Actual|Mock)(?![\w$])(?!\s*\(\s*['\"`])"
)
def _folded_route_load(path: str, source: str, files: ts_scope.Files, ctx: "_Context") -> bool:
    """Whether a file loads a route module by a specifier built only from
    literals (:func:`_folded`: ``import("./cli" + "ent")``,
    ``require(path.join(__dirname, "cli" + "ent"))``), which the mention scan
    cannot see. A dynamic load (a variable, ``pathToFileURL(p).href``) is
    judged only where the file names the module, as before; a literal path
    to any other module is nothing."""
    if not _UNREAD_ARGUMENT.search(source) and "createRequire" not in source:
        return False
    file = files.file(path, source)
    if file is None:
        return False
    made = _made_loads(file)  # a `require` `createRequire` made, under any name
    for node in cross_file_keys.walk(file.root):
        if node.type != "call_expression":
            continue
        function = node.child_by_field_name("function")
        loader = node.id in made or function is not None and (
            function.type == "import" or _text(function) == "require"
            or (function.type == "member_expression" and _member_name(function)[1] in (_RUNNER_LOADERS | _MODULE_MOCKS))
        )
        arguments = mock_stubs.ts_arguments(node) if loader else []
        specs = _folded_specs(arguments[0], file.root, file.path) if arguments else None
        if specs is not None and any(ctx.module(spec, file.path) is not None for spec in specs):
            return True
    return False


#: A load whose argument is anything but one complete literal before `,` or `)`.
_UNREAD_ARGUMENT = re.compile(
    r"""(?:(?<![\w$.])(?:import|require)|(?<![\w$])(?:(?:import|require)(?:Actual|Mock)|mock|doMock|unstable_mockModule|setMock))\s*\("""
    r"""(?!\s*(?:'[^'\n]*'|"[^"\n]*"|`[^`$]*`)\s*[,)])"""
)


_COMPUTED_LOAD = re.compile(r"""(?<![\w$.])(?:import|require)\s*\(\s*(?![\s'"]|`[^`$]*`)""")


class _Reach:
    """Whether a file's imports may reach a file holding the read, through
    files of the repository: a load this cannot resolve (that is not an npm
    package), a computed one, ``import.meta.glob`` and ``require.context``
    count as reaching. Answers are shared across the test files of a run.

    A specifier no resolver reads goes through the reader's own project's
    aliases, nearest config first, and ALSO through every alias entry of
    every other runner config of the checkout (a runner applies its aliases
    to its whole module graph, and which runner loads a file is not known
    here): each entry that matches adds its target as a load, or a load of
    anything when the target cannot be read. The alias scan behind
    :func:`_is_package` leaves those entries to this walk."""

    def __init__(self, files: ts_scope.Files, repo_dir: str, targets: set[str]) -> None:
        self.files, self.repo_dir, self.targets = files, repo_dir, targets
        found = every_alias(repo_dir)
        #: ``None`` when a runner config cannot be read: every load no
        #: resolver reads may then be anything.
        self.every: list[_Alias] | None = found
        self.aliases: list[_Alias] = list(found or [])
        self.known: dict[str, bool] = {}

    def reaches(self, start: str) -> bool:
        if start in self.known:
            return self.known[start]
        seen = {start}
        pending = [start]
        answer = False
        while pending and not answer:
            path = pending.pop()
            if path in self.targets or self.known.get(path):
                answer = True
                break
            if len(seen) > 4000:
                answer = True  # too far to follow: assume it does
                break
            for target in self._loads(path):
                if target is None:
                    answer = True
                    break
                if target not in seen and not self.known.get(target) is False:
                    seen.add(target)
                    pending.append(target)
        for path in seen if not answer else (start,):
            self.known[path] = answer
        return answer

    def listing(self) -> list[str]:
        return _state(self.repo_dir).listing

    def _loads(self, path: str) -> list[str | None]:
        """What ``path`` loads, resolved (``None``: may load anything), kept
        per text for the run."""
        state = _state(self.repo_dir)
        text = state.texts.get(path)
        if text is None:
            text = _read(path)
        if text is None:
            return []
        kept = state.loads.get(path)
        if kept is not None and kept[0] == text:
            return list(kept[1])
        found = self._read_loads(path, text)
        state.loads[path] = (text, tuple(found))
        return found

    def _read_loads(self, path: str, text: str) -> list[str | None]:
        file = self.files.file(path, text) if path.endswith(ts_scope.FAMILY_EXTENSIONS) else None
        known: list[str] = []
        if file is not None and not file.root.has_error:
            known, unknown = _known_loads(file.root, path=path)
            if unknown:
                return [None]  # parsed: a string or comment spelling `import(x)` loads nothing
        elif _GLOB_LOADS.search(text) or _COMPUTED_LOAD.search(text) or _SPELLED_LOADERS.search(text):
            return [None]  # by text: one spelled in a comment only reaches more
        if file is not None:
            # prose saying `from "x"` loads nothing; `known` adds a runner
            # loader's literal on any receiver (`v.importActual("./x")`)
            specs: list[str | None] = list(dict.fromkeys([*wt._loaded_specifiers(file.root, path), *known]))
        else:
            specs = [m.group(2) for m in wt._LOADS.finditer(text) if not re.search(r"\s", m.group(2))]
        found: list[str | None] = []
        for spec in specs:
            if spec is None:
                found.append(None)
                continue
            target = _resolve(path, spec, self.repo_dir)
            if target is None:
                if self.every is None:
                    found.append(None)
                    continue
                # A runner's alias (`"@": path.resolve(__dirname, "./src")`)
                # reads it as a file. Every matching entry is a load: two
                # configs of one project (Vite's and Vitest's), a root and an
                # app config, or another project's config may each map it.
                own = _aliases_for(self.aliases, path)
                answered = False
                for alias in self.aliases:
                    edges = _edges(alias, spec, self.listing())
                    if edges == []:
                        continue
                    found.extend([None] if edges is None else [str(Path(e).resolve()) for e in edges])
                    answered = answered or alias in own
                if answered:
                    continue
                if _data_file(path, spec):
                    # `import swagger from "../swagger.json"`: data, no route
                    # (a runner alias that sends it to code was a load above).
                    continue
            if target is not None:
                found.append(str(Path(target).resolve()))
            elif not (
                spec.startswith("node:") or _is_package(spec, path, self.repo_dir)
                # `fs`, `path`: Node's own, unless a compiler config reads the name as a file.
                or (spec in wt._NODE_BUILTINS and cross_file_ts.names_package(path, spec, self.repo_dir))
            ):
                held = _workspace_files(spec, path, self.repo_dir)
                if held is None:
                    found.append(None)
                else:
                    # A package of the checkout whose entry is a build output
                    # that is not there: any of its files, followed on.
                    found.extend(held)
                    found.extend(_manual_mocks(self.repo_dir).get(_mock_key(spec), ()))
            else:
                found.extend(_manual_mocks(self.repo_dir).get(_mock_key(spec), ()))  # Jest's mock of a node module
        # A `__mocks__` file beside a module the walk loads replaces it under
        # `jest.mock("./m")` (or in every test, for a node module's): its own
        # loads are the test's then.
        index = _manual_mocks(self.repo_dir)
        for target in [t for t in found if t is not None]:
            found.extend(index.get(_mock_key(target), ()))
        return found


def _workspace_files(spec: str, reader: str, repo_dir: str) -> list[str] | None:
    """The files a bare ``spec`` naming a package of the checkout may load
    when no resolver could name one (its ``exports`` point at a build output
    that is not there): the entry :func:`ts_workspace.reach` proves, or else
    every listed script under the package's directory, each walked on. What
    a build makes of those files is made from them and from what they load,
    so following them over-attributes. ``None`` (may load anything) unless
    nothing but the package's own resolution can give the name a meaning
    (:func:`cross_file_ts.package_outside` ``workspace``: no ``paths``,
    alias, Babel config, mapper or linked override), or when no file is
    listed there."""
    from flag_cleanup import ts_workspace

    reach = ts_workspace.reach(spec, repo_dir)
    if reach is None or not cross_file_ts.package_outside(reader, spec, repo_dir, runner_scoped=True, workspace=True):
        return None
    if reach.entry is not None:
        return [str(Path(reach.entry).resolve())]
    held = tuple(str(d.resolve()).rstrip(os.sep) + os.sep for d in reach.directories)
    listed = [p for p in _state(repo_dir).listing if p.startswith(held)]
    if reach.files is not None:
        listed = [p for p in listed if p in reach.files]
    return listed or None


def _mock_key(module: str) -> str:
    """The key :func:`_manual_mocks` files a module or a package under: its
    path (or name) with no script extension and no trailing ``/index``."""
    key = re.sub(r"(?:\.d)?\.[cm]?[jt]sx?$", "", module.replace("\\", "/"))
    return key[: -len("/index")] if key.endswith("/index") else key


def _manual_mocks(repo_dir: str) -> dict[str, list[str]]:
    """Every listed file under a ``__mocks__`` directory, filed under the
    module it stands in for (``src/__mocks__/keys.ts`` under ``src/keys``)
    and under the package name it would replace (``__mocks__/posthog-js.ts``
    under ``posthog-js``). Over-approximate: Jest reads a package's manual
    mock only from a root's ``__mocks__``."""
    state = _state(repo_dir)
    if state.manual_mocks is not None:
        return state.manual_mocks
    index: dict[str, list[str]] = {}
    for path in state.listing:
        posix = Path(path).as_posix()
        if "/__mocks__/" not in posix:
            continue
        base, _, rest = posix.rpartition("/__mocks__/")
        index.setdefault(_mock_key(base + "/" + rest), []).append(path)
        index.setdefault(_mock_key(rest), []).append(path)
    state.manual_mocks = index
    return index

def _judged_because(scoped: bool, read: str, setup: bool, isolated: bool) -> str:
    """Why a file's own loads count against ``read``, for a refusal's text:
    its imports may reach the read, or it is judged for every test (a setup
    file or what one loads, a module only tests load, or every test file
    where the runner shares one module registry)."""
    if scoped:
        return f"and the read at {read} is within reach of its loads or a setup file's"
    if setup:
        return f"and it runs before every test, the one reaching the read at {read} too"
    if not isolated:
        return (
            f"and every test file counts here (one module registry for all, or a runner setup this cannot read), "
            f"so the read at {read} may be within reach"
        )
    return (
        f"and it is a module only tests load, judged for every test that may load it, "
        f"so the read at {read} may be within reach"
    )


def refusals(
    repo_dir: str,
    paths: list[str],
    flag_key: str,
    accessors: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
    wrappers: frozenset[str] = frozenset(),
    treatment: bool | None = None,
    listed: list[tuple[str, str, str]] | None = None,
) -> dict[str, str]:
    """``{path: reason}`` for each test, support, setup or runner config file
    that drives a client (or the key) a read of ``flag_key`` goes through
    (see the module docstring). ``wrappers`` is kept for callers; a wrapper is
    a declaration holding a read, and calling one is never a drive.

    Given ``listed``, a module mock of a module the flag's key is declared in
    (or forwarded through) is not a reason: it is appended there as a
    :data:`mock_stubs.KEY_MODULE_MOCK` row instead, for the pull request to
    name, even when the module also holds the client."""
    state = _checkout(repo_dir)
    state.refresh()
    # Every package question this asks, the route walk's included, is kept for
    # the run: the answers depend on files `refresh` watches, and it drops
    # them with the rest when one changes.
    with cross_file_ts.keeping_package_answers(state.packages):
        return _refusals(state, repo_dir, paths, flag_key, accessors, resolution, treatment, listed)


def _refusals(
    state: _Checkout,
    repo_dir: str,
    paths: list[str],
    flag_key: str,
    accessors: tuple[str, ...],
    resolution: cross_file_keys.Resolution,
    treatment: bool | None,
    listed: list[tuple[str, str, str]] | None = None,
) -> dict[str, str]:
    found = plan(repo_dir, paths, flag_key, accessors, resolution)
    route = found.route
    if not (route.modules or found.stems or route.globals or route.packages or found.keys or found.hooks):
        return {}
    read = (
        f"{os.path.relpath(found.site.path, repo_dir)}:{found.site.line}" if found.site is not None else "the flag's read"
    )
    ctx = _Context(
        repo_dir, route.modules, found.stems, found.keys, [],
        frozenset({rule_synthesis.plain_name(a) for a in accessors} | set(_BUILT_IN_READS)),
        found.readers, found.barrels, found.hooks,
        route.names | {n for names in found.keys.values() for n in names},
        None if treatment is None else ("true" if treatment else "false"),
        found.carriers,
        found.reexported,
        found.read_files,
    )
    out: dict[str, str] = {}
    judge: ts_other_keys.Judge | None = None
    if route.modules or found.stems or found.keys or found.hooks:
        configs, ctx.aliases = _config_refusals(ctx, _runner_configs(repo_dir))
        out.update(configs)
    if state.setups is False:
        state.setups = wt.setup_files(repo_dir)
    setups = state.setups
    if setups is not None and _configs_load_local(repo_dir):
        setups = None  # a config's own module (a shared base) may name setup files the scan never reads
    files = state.files
    from flag_cleanup import source_index

    # The checkout's listing (ignored files left out, as every other scan here).
    every = [p for p in state.listing if p.endswith(ts_scope.FAMILY_EXTENSIONS)]
    closure = _setup_closure(every, files, setups, repo_dir) if route.packages else set()
    # A module only test code loads is test support; one holding a read is the code under test.
    # Every static load of a route module spells its last segment (or an
    # alias key) at the end of a string, and every global write its root: a
    # file spelling none of them is not read further, test or not. A setup
    # file of the closure is.
    specs = ctx.segments() | {_segment(s) for s in found.stems} | {s for s in found.stems if not s.startswith(".")}
    specs |= {a.key for a in ctx.aliases if a.key and not a.regex}
    words = {g for g, _ in route.globals}
    if any(g == "globalThis" for g, _ in route.globals):
        words |= wt._GLOBAL_OBJECTS | {"stubGlobal"}
    if any(g == "process" for g, _ in route.globals):
        words.add("stubEnv")
    if found.keys or route.modules or found.hooks:
        words.add("enableAutomock")
        words |= _REWIRE_API  # `rewire("./route")` spells the file holding the read, not a route module
    if any(a.regex for a in ctx.aliases):
        words |= {_segment(m) for m in (*route.modules, *found.keys, *found.hooks)}  # a mapper may hide the path
    patterns = []
    if specs:
        names = "|".join(re.escape(t) for t in sorted(specs, key=len, reverse=True))
        patterns.append(rf"""[/'"`](?:{names})(?:\.[cm]?[jt]sx?)?(?:/index(?:\.[cm]?[jt]sx?)?)?/?['"`]""")
    if words:
        patterns.append(r"(?<![\w$])(?:" + "|".join(re.escape(t) for t in sorted(words)) + r")(?![\w$])")
    if route.packages:
        # A test loading (or mocking) a route package spells its name as a
        # whole specifier or the head of one (`"posthog-js"`, `"posthog-js/react"`).
        names = "|".join(re.escape(p) for p in sorted(route.packages, key=len, reverse=True))
        patterns.append(rf"""['"`](?:{names})(?:/[^'"`\s]*)?['"`]""")
    mentions = re.compile("|".join(patterns)) if patterns else None

    for path in every if route.packages else ():
        # Jest applies a manual mock of a node module (`__mocks__/posthog-js.ts`,
        # `__mocks__/@scope/pkg/index.js`) to every test without a `jest.mock`.
        package = _manual_mock_of(path, route.packages)
        if package is not None:
            out[path] = f"it is a manual mock of {package}, which replaces it in every test, and the read at {read} goes through it"
    isolated = setups is not None and _isolated(repo_dir)
    reach = _Reach(files, repo_dir, found.read_files)
    setup_reach: list[bool] = []

    def out_of_reach(resolved: str) -> bool:
        """Whether a scoped test file's own mocks, spies and uses cannot act
        on the read: neither its loads nor any setup file's reach it. A setup
        file runs in every test file's registry and can load a module after
        that file's mocks are in place (``beforeEach(() => import("./route"))``).
        Scoped files exist only when the setup list is known (``isolated``)."""
        if reach.reaches(resolved):
            return False
        if not setup_reach:
            assert setups is not None
            setup_reach.append(any(
                reach.reaches(str(Path(p).resolve())) for p in every if wt._setup_file(p, setups)
            ))
        return not setup_reach[0]

    def rel(module: str) -> str:
        if module.startswith("?"):
            return module[1:].removeprefix("hook:")
        return os.path.relpath(module, repo_dir) if os.path.isabs(module) else module

    for path in every:
        source = state.texts.get(path)
        if source is None:
            continue
        resolved = path
        if resolved not in closure and (mentions is None or not mentions.search(source)) and not _folded_route_load(
            path, source, files, ctx
        ):
            continue  # a load built from literals need not spell the module (`import("./cli" + "ent")`)
        test = wt._stubs(path, source) or setups is None or wt._setup_file(path, setups) or resolved in closure
        if not test and (resolved in found.read_files or not _test_only(resolved, files, setups)):
            continue
        file = files.file(path, source)
        if file is None:
            continue
        api = _MockApi(file)
        reasons: list[tuple[int, str]] = []
        #: Whether one of them stands whatever flags the file sets.
        stands = False
        # A module mock, a spy or a binding use in a test file acts in that
        # file's own module registry. When the runner isolates test files, it
        # matters only to a file whose imports may reach the read. A file
        # under `__mocks__` is none: it is loaded in place of a module, in
        # the registry of whatever test loads that.
        scoped = (
            isolated and wt._stubs(path, source) and not wt._setup_file(path, setups or frozenset())
            and resolved not in closure and not _test_only(resolved, files, setups)
            and "__mocks__" not in Path(resolved).parts
        )
        if (route.modules or found.stems or found.keys or found.hooks) and not (
            scoped and out_of_reach(resolved)
        ):
            for node, module in _module_mocks(file, ctx, api):
                line, text = _line(node, source)
                if listed is not None and module in ctx.keys:
                    # The module the flag's key lives in: removed anyway, and the test listed.
                    arguments = mock_stubs.ts_arguments(node) if node.type == "call_expression" else []
                    spelled = wt._mock_specifier(arguments[0]) if arguments else None
                    listed.append((
                        Path(os.path.relpath(path, repo_dir)).as_posix(),
                        mock_stubs.KEY_MODULE_MOCK,
                        mock_stubs.MockedModule.of(spelled or rel(module), line),
                    ))
                    continue
                arguments = _mock_arguments(node)
                spelled = wt._mock_specifier(arguments[0]) if arguments else None
                if (
                    listed is not None and not module.startswith("?") and ctx.on_route(module)
                    and _replaces(node, api) and ctx.plainly(spelled, path, module)
                    and _replaced_from_nothing(node, api, arguments, module)
                ):
                    # A module the read goes through (the accessor's, a
                    # client's, a hook's), replaced by a factory, an object or
                    # an automock under a specifier the resolver alone reads,
                    # built without the original: the flag is removed and the
                    # test listed. A specifier an alias or a mapper may send
                    # elsewhere, a factory handed or loading the original, a
                    # spying option and a manual mock still refuse.
                    listed.append((
                        Path(os.path.relpath(path, repo_dir)).as_posix(),
                        mock_stubs.ACCESSOR_MODULE_MOCK,
                        mock_stubs.MockedModule.of(spelled or rel(module), line),
                    ))
                    continue
                reasons.append((line, f"line {line} replaces {rel(module)} (`{text}`), a module the read at {read} goes through"))
            bound, loose, ambiguous = _bound_from_loads(file, ctx, api)
            for node in ambiguous:
                stands = True
                line, text = _line(node, source)
                reasons.append((
                    line,
                    f"line {line} loads one of several modules the read at {read} goes through (`{text}`), "
                    "and what it binds is followed as neither",
                ))
            for node, module in loose:
                if ctx.kind(module) != "client" and not _spied(node, api):
                    continue  # a key's or a hook's module, held or read: only a spy or a write changes it
                line, text = _line(node, source)
                reasons.append((
                    line,
                    f"line {line} loads {rel(module)} (`{text}`), a module the read at {read} goes through, "
                    "other than into a declaration",
                ))
            # A load the walk cannot read (a computed specifier, a respelled
            # runner loader, code built from a string) may bind a route
            # module under any name, and nothing above sees its uses.
            doubts: list[Node] = []
            _known_loads(file.root, doubts, file.path)
            lines: set[int] = set()
            for node in doubts:
                line, text = _line(node, source)
                if line in lines:
                    continue
                lines.add(line)
                stands = True
                reasons.append((
                    line,
                    f"line {line} may load a module by means the walk cannot read (`{text}`), "
                    + _judged_because(scoped, read, wt._setup_file(path, setups or frozenset()) or resolved in closure, isolated),
                ))
            for node, module in _module_uses(file, bound, ctx, api):
                line, text = _line(node, source)
                what = "the flag's key" if ctx.kind(module) == "key" else "what it answers"
                reasons.append((
                    line,
                    f"line {line} uses `{_text(node)}` from {rel(module)} other than by calling a read (`{text}`); "
                    f"the read at {read} goes through that module, so the test may choose {what}",
                ))
        if route.modules or found.stems or found.keys or found.hooks:
            # A load that substitutes acts on the module it loads, wherever the test's imports go.
            for node, module in _substitutions(file, ctx, found.read_files, reach):
                stands = True
                line, text = _line(node, source)
                reasons.append((
                    line,
                    f"line {line} loads code under test with {rel(module)} or its variables replaced (`{text}`), "
                    f"and the read at {read} goes through it",
                ))
        if route.globals:
            for node in _global_writes(file, route.globals, api):
                stands = True
                line, text = _line(node, source)
                reasons.append((line, f"line {line} writes a global the read at {read} goes through (`{text}`)"))
        if resolved in closure:
            for node, package in _package_uses(file, route.packages, ctx.accessors, api):
                line, text = _line(node, source)
                reasons.append((
                    line, f"line {line} drives {package} for every test (`{text}`), and the read at {read} goes through it"
                ))
        elif route.packages and not (scoped and out_of_reach(resolved)):
            # One test file (or a module only tests load) spying on, writing
            # to, mocking or handing on a route package's client acts in its
            # own module registry: it chooses what the read answers in every
            # test of a file whose imports may reach the read.
            for node, package in _package_uses(file, route.packages, ctx.accessors, api):
                line, text = _line(node, source)
                reasons.append((
                    line,
                    f"line {line} drives {package} other than by calling a read (`{text}`), in a test whose "
                    f"imports (or a setup file's) may reach the read at {read}, which goes through it",
                ))
        if reasons:
            reasons.sort()
            if listed is not None and not (stands or route.packages or route.globals or found.stems):
                if judge is None:
                    judge = _other_keys(state, repo_dir, flag_key, resolution, found, ctx, setups)
                # A helper is no test: those that load it are judged, and named, instead.
                rows, everywhere = _tests_loading(path, source, files, setups or frozenset())
                kept = next((why for p in (resolved, *(t for t, _ in rows)) if (why := judge.against(p))), None)
                if kept is None:
                    # The flag is removed, and the test listed: it sets other flags only.
                    named = [(test, line, "") for test, line in rows]
                    if everywhere or not rows:
                        named.append((path, reasons[0][0], mock_stubs.BEFORE_EVERY_TEST if everywhere else ""))
                    listed.extend(
                        (Path(os.path.relpath(p, repo_dir)).as_posix(), mock_stubs.OTHER_FLAGS_TEST, mock_stubs.MockedModule.of(when, line))
                        for p, line, when in named
                    )
                    continue
                logger.info("%s is not shown to set only other flags: %s", os.path.relpath(path, repo_dir), kept)
            out[path] = reasons[0][1] + (f" (and {len(reasons) - 1} more)" if len(reasons) > 1 else "")
    return out


def _tests_loading(
    path: str, source: str, files: ts_scope.Files, setups: frozenset[str]
) -> tuple[list[tuple[str, int]], bool]:
    """For a helper, the test files that load it, through other helpers too,
    each with the line of its load; nothing for a file with tests of its own.
    And whether a setup file is it or loads it: it then runs before every test."""
    from flag_cleanup import ts_test_files, ts_tests

    def is_test(file: str, text: str) -> bool:
        # By its name too: every title in it may be computed.
        return bool(ts_test_files.RUNNER_NAME.search(file)) or ts_tests.is_test_file(text, ts_scope.grammar(file))

    if wt._setup_file(path, setups):
        return [], True
    if is_test(path, source):
        return [], False
    texts = _texts(files)
    found: list[tuple[str, int]] = []
    everywhere = False
    seen, todo = {path}, [path]
    while todo:
        module = todo.pop()
        for loader in sorted(_loaders_of(module, files) - seen):
            seen.add(loader)
            text = texts.get(loader, "")
            if wt._setup_file(loader, setups):
                everywhere = True
                continue
            if not loader.endswith(ts_scope.FAMILY_EXTENSIONS) or not is_test(loader, text):
                todo.append(loader)
                continue
            specs = [s for s in _file_specs(loader, text, files) if (t := _resolve(loader, s, files.repo_dir)) and str(Path(t).resolve()) == module]
            lines = [n for n, line in enumerate(text.splitlines(), 1) if any(s in line for s in specs)]
            found.append((loader, lines[0] if lines else 1))
    return sorted(found), everywhere


def _other_keys(
    state: _Checkout,
    repo_dir: str,
    flag_key: str,
    resolution: cross_file_keys.Resolution,
    found: Plan,
    ctx: _Context,
    setups: frozenset[str] | None,
) -> ts_other_keys.Judge:
    """What decides which tests set other flags only, for this flag."""
    files = state.files
    under_test = found.read_files | found.route.modules | found.hooks

    loaded: dict[tuple[str, str], str | None] = {}

    def load(reader: str, spec: str) -> str | None:
        asked = (os.path.dirname(reader), spec)
        if asked not in loaded:
            loaded[asked] = loads(reader, spec)
        return loaded[asked]

    def loads(reader: str, spec: str) -> str | None:
        # The runner's own aliases first, as it applies them.
        mapped = False
        for alias in ctx.aliases:
            target = _apply(alias, spec)
            if isinstance(target, str):
                return str(Path(target).resolve())
            if target is not None and ts_test_packages.installed(_mapped(alias, spec), spec):
                mapped = True
                break
            if target is not None:
                return None
        else:
            target = _resolve(reader, spec, repo_dir)
            if target is not None:
                return str(Path(target).resolve())
        if spec in ts_other_keys.SDK and ts_test_packages.patched(spec, repo_dir):
            return None
        if mapped:
            return ""
        package = spec.startswith("node:") or _is_package(spec, reader, repo_dir)
        return "" if package or (ts_test_packages.is_package(reader, spec, repo_dir) and not named_here(spec)) else None

    tails = ts_test_packages.tails(state.listing)

    def named_here(spec: str) -> bool:
        """Whether a module of the checkout ends in ``spec``: a runner's module
        directories (``modulePaths``, ``moduleDirectories``) may read it there."""
        return spec in tails

    def unmapped(spec: str) -> bool:
        return all(_apply(alias, spec) is None for alias in ctx.aliases)

    def mocks(file: ts_scope.File, api: _MockApi) -> list[tuple[Node, list[Node], str]]:
        calls = []
        for node in cross_file_keys.walk(file.root):
            generic = _misparsed_generic_call(node)
            if generic is not None:
                function, arguments = generic
            elif node.type == "call_expression" and (called := node.child_by_field_name("function")) is not None:
                function, arguments = called, mock_stubs.ts_arguments(node)
            else:
                continue
            method = api.method_of(function)
            if method in _MODULE_MOCKS:
                calls.append((node, arguments, method or ""))
            elif "".join(_text(function).split()) in wt._PACKAGE_MOCKS:
                calls.append((node, arguments, "mock"))
        return calls

    reaches: list[_Reach] = []

    def reaching(path: str, modules: set[str]) -> bool:
        if not reaches or reaches[0].targets != modules:
            reaches[:] = [_Reach(files, repo_dir, set(modules))]
        return reaches[0].reaches(path)

    return ts_other_keys.Judge(
        files=files,
        texts=state.texts,
        every=[p for p in state.listing if p.endswith(ts_scope.FAMILY_EXTENSIONS)],
        key=flag_key,
        names=frozenset(d.name for d in resolution.declarations),
        holders=frozenset(d.owner for d in resolution.declarations if d.owner),
        accessors=ctx.accessors,
        route=frozenset(found.route.modules | found.hooks),
        reads=found.reads,
        setups=setups,
        load=load,
        outside=lambda reader, spec: unmapped(spec) and not named_here(spec) and ts_test_packages.outside(reader, spec, repo_dir),
        variants=lambda reader, spec: ts_test_packages.variants(reader, spec, repo_dir) if unmapped(spec) else [],
        # A module holding a read, or one it goes through, is the code under test.
        test_code=lambda path: path not in under_test and (
            _is_test_code(path, setups) or _test_only(path, files, setups)
        ),
        data=lambda reader, spec: _read(str(Path(reader).parent / spec.split("?", 1)[0])) if _data_file(reader, spec) else None,
        api=_MockApi,
        mocks=mocks,  # type: ignore[arg-type]
        unescape=_unescape,
        reaching=reaching,
        doubtful=lambda file: bool(_known_loads(file.root, path=file.path)[1]),
    )


def confined(repo_dir: str, paths: list[str], targets: set[str]) -> list[str]:
    """The files among ``paths`` whose module mocks cannot act on a file of
    ``targets`` (resolved paths), for a run whose customer declares that
    each test file runs in a module registry of its own (the
    ``isolated-test-mocks`` input, :func:`ts_key_mocks.isolating`).

    A file is confined when it is a test file by name, no file of the
    checkout may load it (:class:`_MayLoad`: a test file another one
    imports runs in that one's registry too), it is no setup file, nothing a setup file loads and no
    file under a ``__mocks__`` directory (loaded in place of a module, in
    whatever test loads that), and its own loads reach no target
    (:class:`_Reach`: an import this cannot resolve, a computed one or a
    glob counts as reaching). Setup files are not excused: none is confined
    when the setup files are not known (a config this cannot read, or one
    loading a module of the checkout that spells a setup option), when any
    setup file's loads reach a target (it runs in every test file's registry
    and can load the read after that file's mocks are in place), or when a
    runner config spells one shared registry (``isolate: false``, Mocha,
    ``bun test``), whatever the input says."""
    if not paths:
        return []
    state = _checkout(repo_dir)
    state.refresh()
    with cross_file_ts.keeping_package_answers(state.packages):
        if state.setups is False:
            state.setups = wt.setup_files(repo_dir)
        setups = state.setups
        if setups is None or _configs_load_local(repo_dir) or not _isolated(repo_dir):
            return []
        files = state.files
        every = [p for p in state.listing if p.endswith(ts_scope.FAMILY_EXTENSIONS)]
        reach = _Reach(files, repo_dir, set(targets))
        if any(reach.reaches(str(Path(p).resolve())) for p in every if wt._setup_file(p, setups)):
            return []
        closure = _setup_closure(every, files, setups, repo_dir)
        loads = _MayLoad(files, reach, setups)
        out: list[str] = []
        for path in paths:
            resolved = str(Path(path).resolve())
            if (
                not wt.is_test_path(resolved)
                or wt._setup_file(resolved, setups)
                or resolved in closure
                or "__mocks__" in Path(resolved).parts
                or resolved not in state.texts
                or loads.may_load(resolved)
                or reach.reaches(resolved)
            ):
                continue
            out.append(path)
        return out


#: Loads naming files by a pattern: Vite's glob and webpack's contexts.
_GLOB_CALL = re.compile(r"import\.meta\.glob(?:Eager)?\b")
_CONTEXT_CALL = re.compile(r"(?:require\.context|import\.meta\.webpackContext)\b")
_LITERAL = r"""(?:'([^'\\\n]*)'|"([^"\\\n]*)"|`([^`$\\]*)`)"""
_GLOB_ARGUMENT = re.compile(
    r"\s*(?:<[^<>()]*>)?\s*\(\s*(?:" + _LITERAL + r"|\[((?:\s*" + _LITERAL + r"\s*,?)*)\])\s*[,)]"
)
_CONTEXT_ARGUMENT = re.compile(r"\s*\(\s*" + _LITERAL + r"\s*[,)]")
#: A glob's options object, read only when it is plain: keys, and values that
#: are booleans, string literals or one flat object of those.
_GLOB_SCALAR = r"""(?:true|false|'[^'\\\n]*'|"[^"\\\n]*")"""
_GLOB_ENTRY = r"""\s*['"]?[\w$]+['"]?\s*:\s*"""
_GLOB_OPTIONS = re.compile(
    r"\s*\{(?:" + _GLOB_ENTRY + r"(?:" + _GLOB_SCALAR + r"|\{(?:" + _GLOB_ENTRY + _GLOB_SCALAR
    + r"\s*,?)*\s*\})\s*,?)*\s*\}\s*,?\s*\)"
)
_LITERALS = re.compile(_LITERAL)
_PLAIN_LITERAL = r"""(?:'[^'\n]*'|"[^"\n]*"|`[^`$]*`)"""
#: A type argument, one level of parentheses deep (``<typeof import('./m')>``).
_TYPE_ARGUMENT = r"(?:<[^<>()]*(?:\([^()]*\)[^<>()]*)*>)?"
#: A load whose specifier this cannot read: ``import``/``require`` (or a
#: runner's ``importActual``…, typed or not) not given one whole literal, code
#: built from a string, and the loaders a call cannot be read through.
_UNREAD_LOAD = re.compile(
    r"(?<![\w$.])(?:import|require)\s*\((?!\s*" + _PLAIN_LITERAL + r"\s*[,)])"
    r"|(?<![\w$])(?:import|require)(?:Actual|Mock)(?![\w$])(?!\s*" + _TYPE_ARGUMENT
    + r"\s*\(\s*" + _PLAIN_LITERAL + r"\s*[,)])"
    r"|(?<![\w$])(?:eval|__non_webpack_require__|createRequire)(?![\w$])"
    r"|(?<![\w$.])(?:Function\s*\(|System\s*[.\[])|\bmodule\s*\.\s*require\b"
)


class _MayLoad:
    """Which files of the checkout another file may load, failing closed,
    for :func:`confined`; built once per call from per-file facts kept per
    text for the run (:func:`_load_facts`). A file may be loaded when:

    * a literal load resolves to it, or names its last segment and no
      resolver reads it (a runner's alias may send it there);
    * a runner alias's target spells that segment, or a runner config cannot
      be read (every alias then may);
    * a glob or a context in another file may match it (:func:`_load_facts`);
    * test code (a file named as a test, a ``__mocks__`` file, a stub, or a
      module only test code loads) loads by a specifier this cannot read.

    A load this cannot read in application code is not followed: the
    customer's declaration covers it (no test file is loaded by another
    file), and following it would refuse every repository that loads its
    locales by a computed import."""

    def __init__(self, files: ts_scope.Files, reach: "_Reach", setups: frozenset[str]) -> None:
        self.files = files
        self.anything = reach.every is None
        self.alias_values = [a.value for a in reach.aliases if a.value is not None]
        self.globs: list[tuple[str, re.Pattern[str]]] = []
        self.contexts: list[tuple[str, str]] = []
        #: Each literal specifier, stripped, with the files spelling it.
        self.specs: dict[str, list[str]] = {}
        for loader, text in _texts(files).items():
            facts = _load_facts(loader, text, files.repo_dir)
            if facts is None:
                self.anything = True
                return
            globs, contexts, unread = facts
            self.globs += [(loader, g) for g in globs]
            self.contexts += [(loader, c) for c in contexts]
            if unread and _test_code(loader, text, files, setups):
                self.anything = True
                return
            for spec in _file_specs(loader, text, files):
                self.specs.setdefault(spec.rstrip("/"), []).append(loader)

    def may_load(self, path: str) -> bool:
        if self.anything:
            return True
        segment = _segment(path)
        if any(segment in value for value in self.alias_values):
            return True
        if any(loader != path and glob.fullmatch(path) for loader, glob in self.globs):
            return True
        if any(loader != path and path.startswith(base.rstrip("/") + "/") for loader, base in self.contexts):
            return True
        for spec, loaders in self.specs.items():
            if _segment(spec) != segment and not spec.endswith(segment):
                continue
            for loader in loaders:
                if loader == path:
                    continue
                target = _resolve(loader, spec, self.files.repo_dir)
                if target is None or str(Path(target).resolve()) == path:
                    return True
        return False


def _test_code(path: str, text: str, files: ts_scope.Files, setups: frozenset[str]) -> bool:
    return (
        wt.is_test_path(path)
        or "__mocks__" in Path(path).parts
        or wt._stubs(path, text)
        or _test_only(path, files, setups)
    )


def _load_facts(
    path: str, text: str, repo_dir: str
) -> tuple[list[re.Pattern[str]], list[str], bool] | None:
    """``(globs, contexts, unread)`` for one file, kept per text for the run:
    a pattern for each glob (``import.meta.glob``) matching what it may load,
    the directory of each context (``require.context``,
    ``import.meta.webpackContext``: everything under it, whatever its flags
    and filter say), and whether it loads by a specifier this cannot read
    (:data:`_UNREAD_LOAD`). ``None`` when a glob or a context may load any
    file: an argument not spelled as literals, a pattern or a directory not
    starting with ``.`` or ``/`` (an alias), a glob's ``base`` option or an
    options object that is not plain (:data:`_GLOB_OPTIONS`), or a pattern :func:`_glob_regex` does
    not read. A glob pattern is matched whole (``!`` patterns, which only
    exclude, are skipped); one rooted at ``/`` matches any directory's tail,
    as the project root is not known."""
    kept = _state(repo_dir).__dict__.setdefault("load_facts", {})
    hit = kept.get(path)
    if hit is not None and hit[0] == text:
        return hit[1]
    facts = _read_load_facts(path, text)
    kept[path] = (text, facts)
    return facts


def _read_load_facts(path: str, text: str) -> tuple[list[re.Pattern[str]], list[str], bool] | None:
    here = os.path.dirname(path)
    globs: list[re.Pattern[str]] = []
    for match in _GLOB_CALL.finditer(text):
        argument = _GLOB_ARGUMENT.match(text, match.end())
        if argument is None:
            return None
        if argument.group(0).endswith(","):
            options = _GLOB_OPTIONS.match(text, argument.end())
            if options is None or re.search(r"\bbase\b", options.group(0)):
                return None
        if argument.group(4) is not None:
            patterns = [next(g for g in m.groups() if g is not None) for m in _LITERALS.finditer(argument.group(4))]
        else:
            patterns = [next(g for g in argument.groups()[:3] if g is not None)]
        for pattern in patterns:
            if pattern.startswith("!"):
                continue
            if not pattern.startswith((".", "/")):
                return None
            rooted = pattern.startswith("/") and not pattern.startswith("//")
            regex = _glob_regex(pattern.lstrip("/") if rooted else os.path.normpath(os.path.join(here, pattern)))
            if regex is None:
                return None
            globs.append(re.compile(r"(?:.*/)?" + regex if rooted else regex))
    contexts: list[str] = []
    for match in _CONTEXT_CALL.finditer(text):
        argument = _CONTEXT_ARGUMENT.match(text, match.end())
        if argument is None:
            return None
        directory = next(g for g in argument.groups() if g is not None)
        if not directory.startswith((".", "/")):
            return None
        contexts.append(os.path.normpath(os.path.join(here, directory)))
    return globs, contexts, bool(_UNREAD_LOAD.search(text))


def _glob_regex(pattern: str) -> str | None:
    """A regular expression matching what a glob pattern matches, ``None``
    for one this does not read (a class, an extglob, a nested brace, a brace
    part climbing out with ``..``, which ``normpath`` cannot collapse)."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            end = pattern.find("}", i)
            parts = pattern[i + 1 : end].split(",") if end > i else None
            if parts is None or any(set(p) & set("*?[]{}()|!+@") or ".." in p for p in parts):
                return None
            out.append("(?:" + "|".join(re.escape(p) for p in parts) + ")")
            i = end + 1
            continue
        elif c in "[]{}()|":
            return None
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)
