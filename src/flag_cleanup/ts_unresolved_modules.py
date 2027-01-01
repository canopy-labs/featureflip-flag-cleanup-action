"""Scripts that take the whole of a module the run cannot follow.

The escape scan (:func:`flag_cleanup.cross_file_ts.enum_escapes`) judges what
a script does with the file declaring a flag's enum, holder or wrapper, once
an import resolves to that file. A script can hold the same file through a
specifier that does not: an alias only the bundler's config knows, a name
built at run time, a loader taken as a value. It can then change the key
under every read (``for (const e of Object.values(ns)) e.Old = "x"``).

Two questions decide, both answered from the harmful side:

* **Where may the specifier lead?** (:func:`place`) Nowhere that matters only
  when it is a Node builtin, a package a manifest declares or a lockfile
  lists, or an asset; to the files a relative path, a root-relative path, a
  ``paths`` pattern, a ``package.json`` ``imports`` entry, a local dependency
  (``file:``) or a runner's alias name; and to ANY file otherwise.
* **What is taken?** Names (``import { a }``, ``ns.a``) hand over those
  exports only, and the reading of the key's own name judges them. The whole
  module, or a loader (:func:`flag_cleanup.ts_driven_clients._known_loads`'
  doubt, a whitelist of what loads nothing else), hands over everything.

Left open: a bundler alias that contradicts what the checkout's configs say or
renames a declared package, code generated after the run, and a loader taken
off a copy of the global object in another file.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_ts as cft
from flag_cleanup import source_index, ts_syntax


@dataclass(frozen=True)
class Whole:
    """One place that takes the whole of a module, or a loader."""

    line: int
    text: str
    #: True for any file, else what answers ``reaches(module)``.
    reach: object
    #: Only the default export is taken.
    default: bool = False
    #: No name there says what is loaded (``require(path)``).
    nameless: bool = False


# --- where a specifier may lead ---------------------------------------------------

_SCRIPT_EXTENSION = re.compile(r"\.[cm]?[jt]sx?$")


#: What a file with one of these suffixes declares is no key the run folds.
_NO_SCRIPT = cft._ASSET_SUFFIXES | source_index.COMPONENT_SUFFIXES


def _names(module: str, target: str) -> bool:
    """Whether loading the path ``target`` can load ``module``: the file, with
    or without its extension or a platform's (``flags.web.ts``), or a file of
    the directory (its ``index``, or what its manifest names)."""
    stem = _SCRIPT_EXTENSION.sub("", target)
    return module == target or module.startswith(stem + ".") or os.path.dirname(module) == target


@dataclass(frozen=True)
class _Paths:
    paths: tuple[str, ...]

    def reaches(self, module: str) -> bool:
        real = str(Path(module).resolve())
        return any(_names(real, p) or _names(real, os.path.realpath(p)) for p in self.paths)


@dataclass(frozen=True)
class _Ending:
    """A root-relative path: the root may be any directory."""

    path: str

    def reaches(self, module: str) -> bool:
        real = str(Path(module).resolve())
        directory = os.path.dirname(real)
        while True:
            if _names(real, os.path.normpath(directory + "/" + self.path.lstrip("/"))):
                return True
            parent = os.path.dirname(directory)
            if parent == directory:
                return False
            directory = parent


@dataclass(frozen=True)
class _Under:
    directory: str

    def reaches(self, module: str) -> bool:
        return str(Path(module).resolve()).startswith(self.directory.rstrip("/") + "/")


@dataclass(frozen=True)
class _Any:
    parts: tuple

    def reaches(self, module: str) -> bool:
        return any(part.reaches(module) for part in self.parts)


@dataclass(frozen=True)
class _Configs:
    """What the checkout's configs say about names."""

    #: ``(pattern, targets)`` of every ``paths`` entry; None for a target
    #: that cannot be told.
    paths: tuple[tuple[str, tuple[str, ...] | None], ...]
    #: ``(directory, name, targets)`` of every ``package.json`` ``imports`` entry.
    imports: tuple[tuple[str, str, tuple[str, ...]], ...]
    #: Dependencies that are a directory of this machine, and the directory.
    local: tuple[tuple[str, str], ...]
    #: A relative path may start in another directory (``rootDirs``).
    root_dirs: bool


_LOCAL_VERSION = re.compile(r"^(?:file:|link:|portal:)|^(?:\.{1,2}|~)?/")
_DEPENDENCIES = (
    "dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "overrides", "resolutions", "pnpm",
)


def _leaves(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)


def _versions(value: object) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for name, item in value.items():
            if isinstance(item, str):
                yield name, item
            else:
                yield from _versions(item)


def _configs(repo_dir: str) -> _Configs:
    memo = source_index.run_memo("ts_name_configs")
    if memo is not None and repo_dir in memo:
        return memo[repo_dir]
    from flag_cleanup.piranha_runner import _SKIP_DIRS, source_files

    compilers: list[tuple[Path, dict]] = []
    imports: list[tuple[str, str, tuple[str, ...]]] = []
    local: list[tuple[str, str]] = []
    paths: list[tuple[str, tuple[str, ...] | None]] = []
    root_dirs = False
    for path in source_files(cft._stop_for(repo_dir), (".json", ".jsonc"), _SKIP_DIRS):
        compiler = cft._ANY_CONFIG.match(path.name) is not None
        if not compiler and path.name != "package.json":
            continue
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(cft._strip_jsonc(text) if compiler else text)
        except (OSError, UnicodeDecodeError, ValueError):
            continue  # its names stay unknown: any file
        if not isinstance(data, dict):
            continue
        if compiler:
            options = data.get("compilerOptions")
            if isinstance(options, dict):
                compilers.append((path.parent, options))
                root_dirs = root_dirs or "rootDirs" in options
            continue
        home = path.parent
        entries = data.get("imports")
        if isinstance(entries, dict):
            for name, value in entries.items():
                imports.append((str(home), name, tuple(_leaves(value))))
        for section in _DEPENDENCIES:
            for name, version in _versions(data.get(section)):
                if _LOCAL_VERSION.match(version):
                    where = re.sub(r"^(?:file:|link:|portal:)", "", version)
                    local.append((name, os.path.realpath(home / os.path.expanduser(where))))
        for section in ("alias", "_moduleAliases", "browser"):
            named = data.get(section)
            for name, target in named.items() if isinstance(named, dict) else ():
                if isinstance(target, str) and target.startswith("."):
                    where = os.path.normpath(home / target)
                    paths += [(name, (where,)), (name + "/*", (where + "/*",))]
    # A config inherits `paths` and `baseUrl` apart from each other, so a
    # target may start from any config's `baseUrl` or from its own directory.
    bases = {
        os.path.normpath(home / options["baseUrl"])
        for home, options in compilers
        if isinstance(options.get("baseUrl"), str)
    }
    for home, options in compilers:
        entries = options.get("paths")
        if not isinstance(entries, dict):
            continue
        for pattern, targets in entries.items():
            values = [t for t in targets if isinstance(t, str)] if isinstance(targets, list) else []
            if any("${" in t for t in values):
                paths.append((pattern, None))
                continue
            paths.append((pattern, tuple(
                os.path.normpath(os.path.join(base, value)) for base in sorted({str(home), *bases}) for value in values
            )))
    answer = _Configs(tuple(paths), tuple(imports), tuple(local), root_dirs)
    if memo is not None:
        memo[repo_dir] = answer
    return answer


def _star(pattern: str, spec: str) -> str | None:
    """What ``*`` stands for when ``pattern`` fits ``spec``; ``""`` for an
    exact name, None when it does not fit."""
    head, star, tail = pattern.partition("*")
    if not star:
        return "" if pattern == spec else None
    if spec.startswith(head) and spec.endswith(tail) and len(spec) >= len(head) + len(tail):
        return spec[len(head): len(spec) - len(tail)]
    return None


def place(path: str, spec: str, repo_dir: str) -> object:
    """Where ``spec``, loaded at ``path``, may lead past the run's resolver:
    False when that cannot be a script of the checkout, or is the file the
    resolver finds (the escape scan judges it there); True for any file; else
    what answers ``reaches(module)``."""
    memo = source_index.run_memo("ts_unresolved_place")
    key = (os.path.dirname(path), spec)
    if memo is not None and key in memo:
        return memo[key]
    answer = _place(path, spec, repo_dir)
    if memo is not None:
        memo[key] = answer
    return answer


def _place(path: str, spec: str, repo_dir: str) -> object:
    bare = spec.split("?", 1)[0]
    if not spec:
        return False
    if spec in ("module", "node:module"):
        return True  # Node's loader: its whole object loads by any name
    if Path(bare.rstrip("/")).suffix.lower() in _NO_SCRIPT and "!" not in bare:
        return False
    configs = _configs(repo_dir)
    stop = cft._stop_for(repo_dir)
    if bare in (".", "..") or bare.startswith(("./", "../")):
        if bare == spec and cft._resolve(path, spec, stop) is not None:
            return False
        if configs.root_dirs:
            return True
        return _Paths((os.path.normpath(os.path.join(os.path.dirname(path), bare)),))
    parts: list = []
    for pattern, targets in configs.paths:
        star = _star(pattern, bare)
        if star is None:
            continue
        if targets is None:
            return True
        found = tuple(os.path.normpath(t.replace("*", star, 1)) for t in targets)
        # A pattern that fits every name says nothing of one it does not find.
        if pattern != "*" or any(_held(t, repo_dir) for t in found):
            parts.append(_Paths(found))
    if bare.startswith("/"):
        if bare.startswith("/@"):
            return True  # a dev server's own paths (`/@fs/...`)
        return _Any((_Ending(bare), *parts))
    if bare.startswith("#"):
        for home, name, targets in configs.imports:
            star = _star(name, bare)
            if star is None or not path.startswith(home + "/"):
                continue
            for target in targets:
                target = target.replace("*", star)
                if target.startswith("."):
                    parts.append(_Paths((os.path.normpath(os.path.join(home, target)),)))
                    continue
                led = place(path, target, repo_dir)
                if led is True:
                    return True
                parts.append(led or _Paths(()))
        return _Any(tuple(parts)) if parts else True
    from flag_cleanup import ts_workspace, wrapper_ts

    spelled = len(parts)
    reach = cft._bare_reach(bare, repo_dir)
    if reach and reach is not True:
        parts.append(reach)
        parts += _entries_outside(reach, stop)
    parts += [_Under(where) for name, where in configs.local if bare == name or bare.startswith(name + "/")]
    package = not parts and not reach and wrapper_ts._is_package(bare, lambda: wrapper_ts.installable_packages(repo_dir))
    if package:
        return False
    if bare == spec and cft._resolve(path, bare, stop, strict=False, base_url=lambda _r, _s: True) is not None:
        return _Any(tuple(parts)) if spelled > 1 else False
    if reach is True:
        return True
    if parts:
        return _Any(tuple(parts))
    if ts_workspace.reach(bare, repo_dir) is not None:
        return False  # its proven entry: judged as an import of it
    if _BARE.fullmatch(bare) and not _aliased(bare, repo_dir):
        return _Ending("/" + bare)
    return True


def _entries_outside(reach: object, stop: Path) -> list[_Paths]:
    """The files a reached package's manifest names outside its own directory
    (``"main": "../../src/flags.ts"``)."""
    from flag_cleanup import ts_workspace

    manifests = ts_workspace._checkout(stop).manifests
    outside: list[_Paths] = []
    for directory in {d for part in getattr(reach, "parts", ()) for d in getattr(part, "directories", ())}:
        manifest = manifests.get(directory)
        if not isinstance(manifest, dict):
            continue
        for field in ("main", "module", "browser", "exports", "source", "types"):
            for target in _leaves(manifest.get(field)):
                place = os.path.normpath(directory / target)
                if ".." in target.split("/") and not place.startswith(f"{directory}/"):
                    outside.append(_Paths((place,)))
    return outside


#: A name shaped like nothing but a package's (``react``, ``d3-color``): an
#: undeclared one is a package too, unless a config makes it an alias or the
#: key's own file goes by it. A registry takes no capital, so a name with one
#: is an alias, wherever it is set.
_BARE = re.compile(r"[a-z][a-z0-9._-]*")
_BUNDLER_CONFIG = re.compile(
    r"(?:^|/)(?:[\w-]+[.-])?(?:webpack|vite|vitest|rollup|rspack|rsbuild|rslib|esbuild|metro|craco|babel|jest|tsup|next|nuxt|vue|astro"
    r"|svelte|config|main)[\w.-]*\.[cm]?[jt]s$"
)


def _aliased(name: str, repo_dir: str) -> bool:
    """Whether a bundler's config of the checkout that sets aliases has
    ``name`` as a key (``alias: { name: ... }``, ``alias.name = ...``, ``find: "name"``)."""
    memo = source_index.run_memo("ts_unresolved_alias_configs")
    texts = memo.get(repo_dir) if memo is not None else None
    if texts is None:
        texts = []
        for source in source_index.files(repo_dir, {".js", ".cjs", ".mjs", ".ts", ".cts", ".mts"}):
            if _BUNDLER_CONFIG.search(str(source.path)):
                try:
                    text = source.path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if re.search(r"alias", text, re.IGNORECASE):
                    texts.append(text)
        if memo is not None:
            memo[repo_dir] = texts
    word = re.escape(name)
    key = re.compile(rf"\balias\s*\)?\s*\.\s*{word}\s*(?:\?\?|\|\|)?=(?!=)|(?<![\w$.-]){word}\$?['\"`]?\s*[\]:]|\bfind\s*:\s*['\"`/^]*{word}(?![\w-])|[\[(]\s*['\"`]{word}\$?['\"`]\s*,")
    return any(key.search(text) for text in texts)


def _held(target: str, repo_dir: str) -> bool:
    """Whether a script of the checkout sits at ``target`` or under it."""
    places = cft._script_places(repo_dir)
    return target in places or _SCRIPT_EXTENSION.sub("", target) in places


# --- what a script takes -------------------------------------------------------------

#: A plain load, or a module mock: with :data:`_MAY_DOUBT` and
#: :data:`_REGISTRY`, what a script that loads anything spells.
_LOADS = re.compile(r"\b(?:import|require|from)\b|[mM]ock")
_PLAIN = r"""(?:"[^"\\\n]*"|'[^'\\\n]*')"""
_LOADER = r"(?:requireActual|requireMock|importActual|importMock)"
_RUNNER = r"(?:vi|jest|vitest)"
_MOCK = r"(?:mock|doMock|unstable_mockModule|setMock|createMockFromModule|module|enableAutomock)"
_INERT_META = r"(?:url|dirname|filename|env|hot|resolve)"
#: What a script must spell to load past a plain ``import``, ``import("x")``
#: or ``require("x")``: only then is the whole walk of
#: ``ts_driven_clients._known_loads`` worth its time. Each pattern names what
#: is NOT harmless by excluding the harmless form, so a spelling this does
#: not know is walked. With each, the words without one of which it cannot
#: match (none: always asked).
_MAY_DOUBT: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = tuple(
    (words, re.compile(pattern))
    for words, pattern in (
        (
            ("import",),
            rf"\bimport\b(?!\s*\(\s*{_PLAIN}\s*,?\s*\)|\s*\.\s*meta\s*\.\s*{_INERT_META}\b|\s*[\w${{*\"'])",
        ),
        (("require",), rf"\brequire\b(?!\s*\(\s*{_PLAIN}\s*,?\s*\))|[.\]]\s*require\b|__non_webpack_require__"),
        (
            ("createRequire", "iti", "_load", "eval", "Function", "System"),
            r"\b(?:createRequire|createJiti|jiti|_load|eval|Function|System)\b",
        ),
        (("Actual", "Mock"), rf"\b{_LOADER}\b"),
        # A runner object other than as `jest.fn(`: copied, or a loader of it.
        (("vi", "jest"), rf"\b{_RUNNER}\b(?!\s*\.\s*(?!{_LOADER}\b|{_MOCK}\b(?!\s*[(<]))\w)"),
        # A function's `constructor`, or a member no name says, called.
        (
            ("constructor",),
            r"""[.\[{,?]\s*['"`]?constructor\b(?!\s*\()|['"`]constructor\b|\.\s*constructor\b(?!\s*(?:\.\s*name\b|[=!]==))""",
        ),
        ((), r"\]\s*(?:\?\.\s*)?\("),
        # A member's name put together with `+`. Each part stops at the first
        # of what it looks for, or at a bracket: one pass over a long line.
        (
            ("+",),
            r"""\[[^\[\]\n'"`]*['"`][^\[\]\n+]*\+"""
            r"""|\[[^\[\]\n+]*\+[^\[\]\n'"`]*['"`]""",
        ),
        (("\\u", "\\x"), r"""\\[ux][^'"`\n]{0,90}['"`]\s*[\]:]"""),
    )
)


def _doubts_in(text: str) -> Iterator[re.Match[str]]:
    for words, pattern in _MAY_DOUBT:
        if not words or any(word in text for word in words):
            yield from pattern.finditer(text)


#: Text that names nothing, and the places where a string is no member's key.
_PROSE = frozenset({"comment", "jsx_text", "regex_pattern", "type_identifier"})
_PROSE_STRINGS = frozenset({"string_fragment", "template_string", "string", "'", '"'})
_NO_KEY = frozenset({"arguments", "jsx_attribute", "expression_statement", "literal_type", "import_statement", "export_statement"})


def _spelled_in_code(root: Node, text: str, matches: Iterator[re.Match[str]]) -> bool:
    """Whether one of ``matches`` stands in code: not in a comment, a type's
    name, or a string handed to a call (a test's title), which
    ``_known_loads`` reads nothing from."""
    plain = text.isascii()
    for match in matches:
        start, end = match.span()
        if not plain:
            start = len(text[:start].encode("utf-8"))
            end = start + len(match.group().encode("utf-8"))
        node = root.descendant_for_byte_range(start, max(start, end - 1))
        if node is None:
            return True
        if node.type in _PROSE:
            continue
        if node.type in _PROSE_STRINGS:
            string = node if node.type in ("string", "template_string") else node.parent
            if string is not None and string.type in ("string", "template_string") and not any(
                c.type == "template_substitution" for c in string.named_children
            ) and string.parent is not None and string.parent.type in _NO_KEY:
                continue
        return True
    return False


#: ``jest.requireActual("x")``: the one runner's loader form read as it
#: stands. Typed (``<typeof import("x")>``) the grammar may read it as two
#: comparisons, which is what it is in a JavaScript file: that loads nothing.
_LOAD_HEAD = r"\b(?:jest\s*\.\s*require|vi\s*\.\s*import)(?:Actual|Mock)\s*"
_LOAD_TYPE = rf"(?:<(?:[^()'\"]|\(\s*{_PLAIN}\s*\)|{_PLAIN}){{0,300}}>\s*)?"
_LOAD_TAIL = r"\(\s*(['\"])([^'\"\n\\]*)\1\s*,?\s*\)"
_RUNNER_LOAD = re.compile(_LOAD_HEAD + _LOAD_TYPE + _LOAD_TAIL)
#: The runner's own import, whose names are judged where they are used.
_RUNNER_IMPORT = re.compile(
    r"^import\s*\{(?:(?!\bas\b)[\w\s,$])*\}\s*from\s*(['\"])(?:vitest|@jest/globals|bun:test)\1", re.MULTILINE
)
_ESCAPABLE = frozenset({"identifier", "property_identifier", "shorthand_property_identifier"})
#: Node's registry of loaded modules, reached off ``module`` or ``process``.
_REGISTRY_MEMBERS = frozenset({"children", "parent", "mainModule", "getBuiltinModule"})
_REGISTRY = re.compile(r"\b(?:module|require\s*\.\s*main)\s*(?:\?\.|\.)\s*(?:children|parent)\b|\b(?:mainModule|getBuiltinModule)\b")
#: ``module`` other than as ``module.exports``: handed on, or read by a
#: computed name, it gives its ``require`` and the registry.
_MODULE_OBJECT = re.compile(r"(?<![\w$.'\"/@-])module\b(?!\s*(?:\?\.\s*|\.\s*|:\s*)[A-Za-z_]|\s*\[\s*['\"]exports['\"]\s*\]|['\"/-])")
#: Its class, taken by name from Node's package: the same loader.
_MODULE_CLASS = re.compile(
    r"\{[^{}]*\b(?:Module|default)\b[^{}]*\}\s*(?:from\b|=)[^\n;]*['\"](?:node:)?module['\"]"
    r"|['\"](?:node:)?module['\"]\s*\)+\s*(?:\?\.|\.)\s*(?:Module|default)\b"
)
#: A loader read off something other than the global object's own name.
_COPY_TAKES = re.compile(r"\.\s*(?:eval|Function|jest|vi|vitest|System)\b")
_GLOB = re.compile(cft._GLOB_LOADERS)


def whole_uses(path: str, text: str, repo_dir: str) -> tuple[Whole, ...]:
    """Every :class:`Whole` in the file at ``path`` the escape scan does not
    judge, with where it may lead. Of a component or an MDX document its code
    is read as one script, and its markup by its words: a load there, or a
    name its code binds to such a module, takes the whole of it."""
    if Path(path).suffix not in source_index.COMPONENT_SUFFIXES:
        return _script_uses(path, text, repo_dir, cft._language(path), "")
    if not _LOADS.search(text) and next(_doubts_in(text), None) is None:
        return ()
    parted = _component_parts(path, text)
    if parted is None:
        return tuple(
            Whole(row + 1, "", reach)
            for row, spec in _unread(text)
            if (reach := True if spec is None else place(path, spec, repo_dir))
        )
    code, markup, language = parted
    return _script_uses(path, code, repo_dir, language, markup)


def _component_parts(path: str, text: str) -> tuple[str, str, str] | None:
    """``(its code, its markup, the code's grammar)`` of a component, each
    with the other blanked out so lines stay; None when the two cannot be
    told apart."""
    if path.endswith(".mdx"):
        spans = [(start, end) for start, end, kind in cft._mdx_layout(text) if kind == "code"]
        language = "tsx"
    else:
        regions = cft._script_regions(path, text)
        if regions is None:
            return None
        spans = [(start, end) for _tag, start, end in regions]
        langs = {m.group(1).lower() for tag, start, _ in regions if (m := cft._LANG.search(text, tag, start))}
        language = "tsx" if langs & {"tsx", "jsx"} else "ts"
    view = cft._component_view(path, text)
    code: list[str] = []
    markup: list[str] = []
    done = 0
    for start, end in [*spans, (len(text), len(text))]:
        code += [re.sub(r"[^\n]", " ", text[done:start]), text[start:end]]
        markup += [view[done:start], re.sub(r"[^\n]", " ", text[start:end])]
        done = end
    return "".join(code), "".join(markup), language


#: A load in markup, with the one plain string it takes, if it does.
_MARKUP_LOAD = re.compile(r"(?<![\w$.])(?:import|require)\s*\(\s*(?:(['\"])([^'\"\n\\]*)\1\s*\))?")


def _markup_names(name: str) -> re.Pattern[str]:
    """``name`` as markup spells it, hyphenated too (Vue's ``:feature-flags``
    binds ``featureFlags``), other than read by member or as a tag."""
    hyphenated = "".join(f"(?:{c}|-{c.lower()})" if c.isupper() else re.escape(c) for c in name)
    return re.compile(rf"(?<![A-Za-z0-9_</])(?<!(?<!\.\.)\.){hyphenated}(?![A-Za-z0-9_])(?!\s*\.\s*[A-Za-z_])")


def _spaces(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group())


def _byte(text: str, index: int) -> int:
    return index if text.isascii() else len(text[:index].encode("utf-8"))


def _script_uses(path: str, text: str, repo_dir: str, language: str, markup: str) -> tuple[Whole, ...]:
    actual: list[tuple[int, str]] = []
    judged: list[tuple[int, int]] = []
    blanked = text
    if "Actual" in text or "Mock" in text:
        actual = [(text.count("\n", 0, m.start()), m.group(2)) for m in _RUNNER_LOAD.finditer(text)]
        judged = [(_byte(text, m.start()), _byte(text, m.end())) for m in _RUNNER_LOAD.finditer(text)]
        blanked = _RUNNER_LOAD.sub(_spaces, blanked)
    if "test" in text or "@jest/globals" in text:
        blanked = _RUNNER_IMPORT.sub(_spaces, blanked)
    doubtful = next(_doubts_in(blanked), None)
    if doubtful is None and not actual and "\\u" not in text and not _LOADS.search(text) and not _REGISTRY.search(text) and not _MODULE_OBJECT.search(text) and not _LOADS.search(markup):
        return ()
    try:
        root = ts_syntax._parse(text, language)
    except Exception:  # noqa: BLE001 - an unparsable file may do anything
        return (Whole(1, "", True),)
    lines = text.split("\n")
    marked = markup.split("\n")
    found: dict[tuple[int, bool], Whole] = {}

    def add(row: int, reach: object, default: bool = False, nameless: bool = False) -> None:
        if not reach:
            return
        kept = found.get((row, default))
        if kept is not None:
            reach = True if True in (kept.reach, reach) else _Any((kept.reach, reach))
            nameless = nameless and kept.nameless
        shown = next((part[row].strip() for part in (lines, marked) if row < len(part) and part[row].strip()), "")
        found[(row, default)] = Whole(row + 1, shown, reach, default, nameless)

    for load in _MARKUP_LOAD.finditer(markup):
        spec = load.group(2)
        before = markup[: load.start()]
        if path.endswith(".mdx") and before.count("{") <= before.count("}"):
            continue  # prose: MDX runs only what stands in braces
        reach = True if spec is None else place(path, spec, repo_dir)
        add(markup.count("\n", 0, load.start()), reach, nameless=spec is None)
    # Only an Astro frontmatter can be cut short, its imports left in the markup.
    for load in cft._MARKUP_SPECIFIER.finditer(markup if path.endswith(".astro") else ""):
        spec = load.group().rstrip(load.group(1)).rpartition(load.group(1))[2]
        add(markup.count("\n", 0, load.start()), place(path, spec, repo_dir))
    if root.has_error:
        doubtful = next((m for m in _doubts_in(blanked) if _loads_by_its_text(blanked, m)), None)
        if doubtful is not None:
            add(text.count("\n", 0, doubtful.start()), True)
        for row, spec in _unread(text):
            add(row, True if spec is None else place(path, spec, repo_dir))
        return tuple(found.values())
    for (row, spec), (start, end) in zip(actual, judged):
        node = root.descendant_for_byte_range(start, end - 1)
        if node is None or node.type != "comment":
            add(row, place(path, spec, repo_dir))
    nodes = cft._load_nodes(root, language)
    specs: Counter[str] = Counter()
    for node in nodes:
        spec, whole = _taken(node)
        if spec is None:
            continue  # no load, or a computed one, which the walk below doubts
        specs[spec] += 1
        if whole:
            add(node.start_point[0], place(path, spec, repo_dir))
    uses: dict[str, list[Node]] | None = None
    for name, spec, default in cft._module_bindings(root, nodes):
        reach = place(path, spec, repo_dir)
        if not reach:
            continue
        if uses is None:
            uses = {}
            for node in cft._walk(root):
                if node.type in cft._USE_LEAVES:
                    uses.setdefault(cft._text(node), []).append(node)
        if _exported(name):
            add(name.start_point[0], reach, default)
        if markup:
            if any(cft._SRC.search(tag.group()) for tag in cft._TEMPLATE_TAG.finditer(markup)):
                add(name.start_point[0], reach, default)  # Vue's markup, in another file
            for mention in _markup_names(cft._text(name)).finditer(markup):
                add(markup.count("\n", 0, mention.start()), reach, default)
        for node in uses.get(cft._text(name), ()):
            if (
                node.id != name.id
                and cft._within(node, ("import_statement",)) is None
                and not cft._whole_module_kept(node)
            ):
                add(node.start_point[0], reach, default)
    for row, spec in _originals(root, language, text):
        add(row, True if spec is None else place(path, spec, repo_dir))
    if doubtful is not None and _spelled_in_code(root, text, _doubts_in(blanked)):
        from flag_cleanup import ts_driven_clients, ts_scope

        doubts: list[Node] = []
        scopes: dict[str, list[Node]] = {}
        with ts_scope.indexed(root):
            loaded, _unknown = ts_driven_clients._known_loads(root, doubts, path)
            doubts = [
                n
                for n in doubts
                if not any(start <= n.start_byte and n.end_byte <= end for start, end in judged)
                and not _judged_elsewhere(n, text, root, scopes)
            ]
        # What it reads past the plain loads above (a runner's loader, a made
        # `require`, a specifier built of literals): taken whole, unasked how.
        for spec in (Counter(loaded) - specs).elements():
            add(next((i for i, line in enumerate(lines) if spec in line), 0), place(path, spec, repo_dir))
        for node in doubts:
            listed = _listed(node)
            for spec in listed or ():
                add(node.start_point[0], place(path, spec, repo_dir))
            if listed is None:
                add(node.start_point[0], True, nameless=_nameless(node))
    for taken in _MODULE_CLASS.finditer(text) if "module" in text and ("Module" in text or "default" in text) else ():
        add(text.count("\n", 0, taken.end()), True)
    for taken in _META_COMPUTED.finditer(text):
        node = root.descendant_for_byte_range(_byte(text, taken.start()), _byte(text, taken.start()))
        if node is None or node.type not in _PROSE | _PROSE_STRINGS:
            add(text.count("\n", 0, taken.start()), True)
    for node in _module_objects(root, text):
        add(node.start_point[0], True)
    escaped = "\\u" in text
    if escaped or _REGISTRY.search(text):
        for node in cft._walk(root):
            if node.type == "member_expression" and _registry_taken(node):
                add(node.start_point[0], True)
            elif escaped and node.type in _ESCAPABLE and "\\" in cft._text(node):
                add(node.start_point[0], True)  # `r\u0065quire`: a name no word search reads
    return tuple(found[k] for k in sorted(found))


_FILE_LOADER = re.compile(
    r"(?:await\s+)?(?:import|(?:[\w$]+\s*\.\s*)?(?:require|(?:require|import)(?:Actual|Mock)|(createRequire)))\b"
)


def _nameless(doubt: Node) -> bool:
    """Whether ``doubt`` loads a file by a name only the run knows, or takes
    or makes a loader: not one given a plain string, not the registry of
    loaded modules, and not code run from a string."""
    if doubt.type == "property_identifier" and doubt.parent is not None and doubt.parent.type == "member_expression":
        doubt = doubt.parent  # `module.require`
    loader = _FILE_LOADER.match(cft._text(doubt))
    if loader is None:
        return False
    parent = doubt.parent
    if parent is not None and parent.type in ("member_expression", "subscript_expression") and (
        parent.child_by_field_name("object") == doubt
    ):
        return cft._text(parent.child_by_field_name("property")) == "createRequire"
    if loader.group(1):
        return True
    call = doubt if doubt.type == "call_expression" else parent
    if call is None or call.type != "call_expression":
        return True
    arguments = call.child_by_field_name("arguments")
    items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    return not items or cft._literal(items[0]) is None


def _taken(node: Node) -> tuple[str | None, bool]:
    """``(the specifier, whether the whole module is taken on the spot)`` of a
    load (``cross_file_ts._load_nodes``); a name bound to the module is asked
    about its uses instead."""
    if node.type == "import_statement":
        if cft._type_only(node):
            return None, False
        clause = next((c for c in node.named_children if c.type == "import_require_clause"), None)
        return cft._literal((clause or node).child_by_field_name("source")), False
    if node.type == "export_statement":
        source = node.child_by_field_name("source")
        if source is None or cft._type_only(node):
            return None, False
        return cft._literal(source), not any(c.type == "export_clause" for c in node.named_children)
    arguments = node.child_by_field_name("arguments")
    items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    spec = cft._literal(items[0]) if items else None
    return spec, spec is not None and bool(cft._unbound_loads(node, [node]))


def _exported(name: Node) -> bool:
    """``export const ns = require("x")``: every importer holds it."""
    declaration = name.parent.parent if name.parent is not None else None
    return declaration is not None and declaration.parent is not None and declaration.parent.type == "export_statement"


_ANY_LOAD = re.compile(
    rf"\b(?:from|import|require|{_LOADER})\b(?:\s|\(|/\*[\s\S]*?\*/|//[^\n]*\n)*(?:(['\"`])([^'\"`\n$\\]*)\1)?"
)


def _unread(text: str) -> Iterator[tuple[int, str | None]]:
    """The loads of a file the parser could not read, by its text: the string
    after each word that loads, or None for a load by no plain string."""
    for match in _ANY_LOAD.finditer(text):
        row = text.count("\n", 0, match.start())
        if match.group(2) is not None:
            if re.search(r"\w", match.group(2)):  # `(from","to)`: no name
                yield row, match.group(2)
        elif not match.group(0).startswith("from") and ("(" in match.group(0) or not match.group(0).startswith("import")):
            yield row, None


_LOADER_OBJECT = re.compile(r"\b(?:jest|vi|vitest|module|require|window|self|global|globalThis)\s*(?:\?\.\s*)?\[[^\[\]\n]*$")


def _calls_what_it_makes(text: str, start: int) -> bool:
    """:func:`_made_is_called` by the text after ``start``; True too for an
    argument list this does not see the end of."""
    depth = 0
    opened = False
    for at in range(start, min(len(text), start + 400)):
        char = text[at]
        if char == "(":
            if opened and depth == 0:
                return True
            depth += 1
            opened = True
        elif char == ")":
            depth = max(depth - 1, 0)
        elif not opened and char in ",;}":
            return False  # `new x.constructor`
        elif opened and depth == 0 and not char.isspace():
            if char in ".?":
                return re.match(r"\??\.\s*(?:[(\[]|(?:call|apply|bind)\b)", text[at: at + 40]) is not None
            return char in "[`"
    return True


def _loads_by_its_text(text: str, match: re.Match[str]) -> bool:
    """:func:`_only_in_theory` for a file the parser could not read."""
    word = match.group()
    after = text[match.end(): match.end() + 80]
    before = text[max(0, match.start() - 200): match.start()]
    if word.startswith("]") and word.endswith("("):
        return _LOADER_OBJECT.search(before) is not None
    if word.startswith("[") and "+" in word:
        # An index is written after a value; anything else opens an array.
        return re.search(r"(?:[\w$)\]]|\?\.)\s*$", before) is not None and not re.search(r"\b(?:return|case|typeof|of|in)\s*$", before)
    if "constructor" in word and "+" not in word:
        if re.search(r"\bthis\s*$", before) and not re.match(r"\s*\.\s*constructor", after):
            return False
        if re.search(r"\bnew\s*\(*\s*[\w$.]+(?:\([\w$.]*\))?\s*$", before):
            # `new x.constructor(value)`, one more of x's class: code only
            # when what it makes is called.
            return _calls_what_it_makes(text, match.end())
        return re.match(r"""\s*['"`]?\s*\]?\s*(?:\)\s*)*(?:\(|\.\s*(?:constructor|call|apply|bind)\b)""", after) is not None
    if word == "import":
        return re.match(r"\s*\.\s*meta\s*\.\s*(?!glob)[A-Za-z_]", after) is None
    if word in ("jest", "vi", "vitest"):
        return re.match(r"\s*(?:\?\.\s*)?(?:\[|\.)", after) is not None
    if word == "Function" and re.match(r"""\s*\(\s*(?:"return this;?"|'return this;?')\s*\)""", after):
        return False  # the global object
    if word == "Function":
        return re.match(r"\s*(?:\(|\[|\.\s*(?:constructor|call|apply|bind)\b)", after) is not None
    if word == "System":
        return re.match(r"\s*(?:\[|\.\s*(?:import|constructor)\b)", after) is not None
    return True


_MOCK_QUERIES: dict[str, object] = {}
_MOCK_CALL = re.compile(r"\.\s*(?:mock|doMock|unstable_mockModule)\s*[(<]")


def _originals(root: Node, language: str, text: str) -> Iterator[tuple[int, str | None]]:
    """A module mock whose factory takes a parameter is handed the original
    module's loader (``vi.mock("x", async (importOriginal) => ...)``)."""
    if not _MOCK_CALL.search(text):
        return
    from tree_sitter import Query, QueryCursor

    query = _MOCK_QUERIES.get(language)
    if query is None:
        query = _MOCK_QUERIES[language] = Query(
            ts_syntax._parser(language).language,
            "((call_expression function: (member_expression property: (property_identifier) @p)) @n"
            ' (#any-of? @p "mock" "doMock" "unstable_mockModule"))',
        )
    for call in QueryCursor(query).captures(root).get("n", []):
        arguments = call.child_by_field_name("arguments")
        items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
        if len(items) < 2 or items[1].type not in ("function_expression", "function", "arrow_function"):
            continue
        if cft._inert_value(items[1]):
            continue
        first = items[0]
        if first.type == "call_expression":  # `vi.mock(import("x"), ...)`
            inner = first.child_by_field_name("arguments")
            first = next((c for c in inner.named_children if c.type != "comment"), first) if inner is not None else first
        yield call.start_point[0], cft._literal(first)


def _made(node: Node, root: Node) -> bool:
    """Whether a ``require`` the script binds may load: a parameter (AMD
    hands one in), an import, or a variable whose value spells a loader. One
    made in another file is a doubt there."""
    from flag_cleanup import ts_scope

    for bound in ts_scope.bindings(root, "require"):
        holder = bound.parent
        value = holder.child_by_field_name("value") if holder is not None and holder.type == "variable_declarator" else None
        if value is None or re.search(r"[rR]equire\b|\bjiti\b|\bmodule\b|_load\b", re.sub(r"\w*__requires\b", "", cft._text(value))):
            return True
    return False


def _judged_elsewhere(node: Node, text: str, root: Node, scopes: dict[str, list[Node]]) -> bool:
    """Whether a doubt of ``_known_loads`` is judged by the escape scan or
    loads nothing here."""
    from flag_cleanup import ts_driven_clients as tdc

    parent = node.parent
    if cft._in_type(node) or _only_in_theory(node, root):
        return True
    if node.type == "member_expression" and node.child_by_field_name("object").type in ("as_expression", "satisfies_expression"):
        return True  # the grammar's reading of `x as A.B.Function`: no parentheses, so all of it is the type
    if node.type == "member_expression" and tdc._member_name(node)[1] == "constructor":
        # `x.constructor && ...`, `!x.constructor`: only looked at.
        outer = cft._outer(node)
        above = outer.parent
        if above is not None and above.type == "binary_expression" and above.child_by_field_name("left") == outer:
            return cft._text(above.child_by_field_name("operator")) == "&&" or tdc._member_value_inert(node)
        return tdc._member_value_inert(node)
    if node.type == "identifier" and cft._text(node) in ("Function", "System") and _imported(node):
        return True
    if node.type != "import_statement" and cft._within(node, ("import_statement",)) is not None:
        return True  # `import { Function } from "x"` binds a name of its own
    if parent is not None and parent.type == "nested_identifier" and parent.named_children[0] == node:
        # `import clear = jest.clearAllMocks`: a member that loads nothing.
        return cft._text(parent.named_children[-1]) not in tdc._LOADER_MEMBERS | tdc._RUNNER_LOADERS | tdc._MODULE_MOCKS
    name = cft._text(node) if node.child_count == 0 else (tdc._member_name(node)[1] or "")
    if name in tdc._GLOBAL_ROOTS:
        # The global object handed on: a loader read off the copy is a doubt
        # where it is spelled, in this file.
        return not _COPY_TAKES.search(text)
    if node.type == "member_expression" and _GLOB.match(cft._text(node)):
        return True  # judged by its pattern
    call = node
    if node.type != "call_expression":
        called = parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node
        call = parent if called else None
    function = call.child_by_field_name("function") if call is not None else None
    if function is not None and (function.type == "import" or cft._text(function) == "require"):
        arguments = call.child_by_field_name("arguments")
        items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
        if items and _ends_as_data(items[0]):
            return True
        # `import(`./pages/${p}`)`: judged by the directory it starts in.
        return bool(items) and (cft._computed_pattern(items[0]) or "").startswith(("./", "../"))
    if name == "require" and node.type == "identifier" and tdc._bound_around(root, node, scopes) and not _made(node, root):
        return True  # a local of that name
    if name == "require" and parent is not None and parent.type == "member_expression":
        prop = cft._text(parent.child_by_field_name("property"))
        if prop == "context":
            return True  # judged by its directory
        entry = parent.parent
        if prop == "cache" and entry is not None and entry.type == "subscript_expression" and entry.parent is not None:
            return entry.parent.type == "unary_expression" and cft._text(entry.parent).startswith("delete")
    return False


def _ends_as_data(node: Node | None) -> bool:
    """Whether a specifier built at run time ends in the literal suffix of a
    file that is no script (``@/messages/${l}.json``)."""
    node = cft._unwrap(node)
    if node is None:
        return False
    if node.type == "binary_expression" and cft._text(node.child_by_field_name("operator")) == "+":
        return _ends_as_data(node.child_by_field_name("right"))
    if node.type == "call_expression":
        if not re.search(r"(?:^|\.)(?:join|resolve)$", cft._text(node.child_by_field_name("function"))):
            return False
        arguments = node.child_by_field_name("arguments")
        return bool(arguments and arguments.named_children) and _ends_as_data(arguments.named_children[-1])
    if node.type == "template_string":
        last = node.named_children[-1] if node.named_children else None
        end = cft._text(last) if last is not None and last.type == "string_fragment" else ""
    else:
        end = cft._literal(node) or ""
    return Path("x" + end.split("?", 1)[0]).suffix.lower() in cft._ASSET_SUFFIXES


#: What ``import.meta`` holds that loads by a name the run cannot see.
_META_LOADERS = frozenset({"glob", "globEager"})
_META_COMPUTED = re.compile(r"\bimport\.meta\s*(?:as\s+\w+\s*)?\)?\s*\[(?!\s*['\"])")
_CALLERS = frozenset({"call", "apply", "bind"})
_RUNNER_LOADERS = frozenset({"requireActual", "requireMock", "importActual", "importMock"})


def _made_is_called(new: Node) -> bool:
    """Whether what ``new x.constructor(...)`` makes is called on the spot, or
    is made of code that spells a load."""
    from flag_cleanup import ts_driven_clients as tdc

    arguments = new.child_by_field_name("arguments")
    if arguments is not None and re.search(r"\b(?:import|require)\b", cft._text(arguments)):
        return True
    outer = tdc._outermost(new)
    parent = outer.parent
    if parent is None:
        return False
    if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == outer:
        name = tdc._member_name(parent)[1]
        return name is None or name in _CALLERS
    return parent.child_by_field_name("function") == outer


def _only_in_theory(node: Node, root: Node) -> bool:
    """Whether a doubt of ``_known_loads`` is ordinary code that could load
    only through a second step the run does not look for: README's limits."""
    from flag_cleanup import ts_driven_clients as tdc

    outer = tdc._outermost(node)
    parent = outer.parent
    if parent is None:
        return False
    taken = cft._text(parent.child_by_field_name("property")) if (
        parent.type == "member_expression" and parent.child_by_field_name("object") == outer
    ) else None
    if node.type == "member_expression" and tdc._import_meta(tdc._stripped(node.child_by_field_name("object"))):
        return cft._text(node.child_by_field_name("property")) not in _META_LOADERS
    if node.type in ("member_expression", "subscript_expression"):
        name = tdc._member_name(node)[1]
        if name in tdc._RUNNER_GLOBALS:
            # `globalThis.jest = vi`, as the test API below.
            return parent.type != "subscript_expression" and taken not in _RUNNER_LOADERS
        if name != "constructor":
            return False
        # `x.constructor`: a class, unless it is called or is a function's.
        # `this.constructor(...)` makes one more of the object's own class.
        called = parent.child_by_field_name("function") or parent.child_by_field_name("constructor")
        inner = tdc._stripped(node.child_by_field_name("object"))
        twice = inner is not None and inner.type in ("member_expression", "subscript_expression") and tdc._member_name(inner)[1] == "constructor"
        own = inner is not None and inner.type == "this" or parent.type == "new_expression" and not _made_is_called(parent)
        return (own or called != outer) and not twice and taken not in {"constructor", *_CALLERS}
    if node.type in ("pair_pattern", "shorthand_property_identifier_pattern") and "constructor" in cft._text(node):
        return True
    if node.type not in ("identifier", "shorthand_property_identifier"):
        return False
    name = cft._text(node)
    if name in ("Function", "System") and taken is not None:
        return taken not in {"constructor", "import", *_CALLERS}  # `Function.prototype`, `System.register`
    if name in tdc._runner_objects(root):
        # `globalThis.jest = vi`: the test API, whose loaders are doubts where they are spelled.
        return taken is None and parent.type != "subscript_expression"
    if name != "require":
        return False
    if taken == "config":
        return True  # RequireJS's settings
    if parent.type in ("formal_parameters", "required_parameter"):
        return True  # each use of the parameter is asked on its own
    if parent.type == "binary_expression" and parent.child_by_field_name("right") == outer:
        # `typeof require == "function" && require`: a bundle's own lookup.
        left = parent.child_by_field_name("left")
        return cft._text(parent.child_by_field_name("operator")) == "&&" and "typeof require" in cft._text(left)
    return False


def _listed(node: Node) -> list[str] | None:
    """The modules of an AMD ``require(["a", "b"], callback)``."""
    call = node.parent
    if cft._text(node) != "require" or call is None or call.type != "call_expression" or call.child_by_field_name("function") != node:
        return None
    arguments = call.child_by_field_name("arguments")
    first = next((c for c in arguments.named_children if c.type != "comment"), None) if arguments is not None else None
    if first is None or first.type != "array":
        return None
    specs = [cft._literal(c) for c in first.named_children if c.type != "comment"]
    return None if None in specs else specs


def _imported(node: Node) -> bool:
    """Whether the script imports the name ``node`` spells, as a value, from
    a module: then no use of it is the global."""
    root = node
    while root.parent is not None:
        root = root.parent
    for statement in root.named_children:
        if statement.type != "import_statement" or cft._type_only(statement):
            continue
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        named = next((c for c in clause.named_children if c.type == "named_imports"), None) if clause else None
        for part in named.named_children if named is not None else ():
            if part.type != "import_specifier" or cft._type_only(part):
                continue
            if cft._text(part.child_by_field_name("alias") or part.child_by_field_name("name")) == cft._text(node):
                return True
    return False


def _module_objects(root: Node, text: str) -> Iterator[Node]:
    """Node's own ``module`` where more than a named member is taken of it."""
    from flag_cleanup import ts_driven_clients as tdc

    scopes: dict[str, list[Node]] = {}
    for match in _MODULE_OBJECT.finditer(text):
        start = _byte(text, match.start())
        node = root.descendant_for_byte_range(start, start + len("module") - 1)
        if node is None or node.type not in ("identifier", "shorthand_property_identifier"):
            continue
        parent = node.parent
        if parent.type == "binary_expression" and parent.child_by_field_name("left") == node:
            if cft._text(parent.child_by_field_name("operator")) == "&&":
                continue  # `module && module.hot`
        if not tdc._member_value_inert(node) and not cft._in_type(node) and not tdc._bound_around(root, node, scopes):
            yield node


def _registry_taken(member: Node) -> bool:
    """Whether ``module.parent``, ``module.children``, ``process.mainModule``
    or ``getBuiltinModule`` is more than looked at."""
    from flag_cleanup import ts_driven_clients as tdc

    prop = cft._text(member.child_by_field_name("property"))
    if prop not in _REGISTRY_MEMBERS:
        return False
    if prop in ("children", "parent") and not re.search(
        r"^module$|\bmainModule$|\brequire\s*\.\s*main$", cft._text(member.child_by_field_name("object"))
    ):
        return False
    return not tdc._member_value_inert(member)


# --- the checkout -----------------------------------------------------------------------

def _scan(repo_dir: str) -> tuple[tuple[str, Whole], ...]:
    """Every :class:`Whole` of the checkout's scripts, ignored build output
    included: once per run, shared by every flag. A flag's own edits only
    take code away, so an answer kept from before them can only say more is
    taken. Each file's answer is also kept by its size and time."""
    memo = source_index.run_memo("ts_unresolved_scan")
    if memo is not None and repo_dir in memo:
        return memo[repo_dir]
    files = source_index.run_memo("ts_unresolved_files")
    suffixes = ((cft._MODULE_EXTENSIONS - {""}) & source_index.all_suffixes()) | source_index.COMPONENT_SUFFIXES
    every: list[tuple[str, Whole]] = []
    for source in source_index.files(repo_dir, suffixes, with_ignored=True):
        name = str(source.path)
        if name.endswith((".d.ts", ".d.mts", ".d.cts")):
            continue  # never runs
        try:
            stat = source.path.stat()
            key = (source.resolved, stat.st_mtime_ns, stat.st_size)
            if files is not None and key in files:
                uses = files[key]
            else:
                uses = whole_uses(name, source.path.read_text(encoding="utf-8", errors="replace"), repo_dir)
                if files is not None:
                    files[key] = uses
        except OSError:
            uses = (Whole(1, "", True),)
        every += [(name, use) for use in uses]
    answer = tuple(every)
    if memo is not None:
        memo[repo_dir] = answer
    return answer


def takers(repo_dir: str, module: str, has_default: bool) -> list[tuple[str, int, str, bool]]:
    """``(path, line, text, nameless)`` of each place that may take the whole
    of ``module`` through a specifier the run cannot follow; a default import
    only when ``has_default``."""
    return [
        (path, use.line, use.text, use.nameless)
        for path, use in _scan(repo_dir)
        if (has_default or not use.default) and (use.reach is True or use.reach.reaches(module))
    ]
