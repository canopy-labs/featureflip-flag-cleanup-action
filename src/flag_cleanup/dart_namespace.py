"""The names a Dart import brings into scope, when they can be known.

``import 'package:app/legacy.dart';`` spells none of the names it binds, so
the stranded-binding pass cannot ask the file whether the import is still
needed. It can when the imported library is a file in the same checkout:
that library's public top-level declarations, plus whatever it exports, ARE
the import's namespace, and the differential then runs over that set — the
import was referenced before the fold if any of its names was, and is
stranded only if none is referenced after.

Even ``as legacy`` and ``show LegacyFlow`` need the library, for one reason:
an EXTENSION. Dart applies every extension an import brings in, through a
prefix and whatever a ``show`` lists, wherever its member is called — and
that call spells the member, never the import's prefix or shown names. So
every import's bindings include the extension members of its library, kept
apart in :attr:`Namespace.members` because no combinator filters them out of
the safe set: a ``show`` or ``hide`` beside an export or an import narrows
the TOP-LEVEL names, and keeping a member it may also have removed is only
the superset again.

Soundness rests on the set being complete, never on it being exact. A name
missing from it is one the pass cannot see being used, which deletes an
import the file still needs. A name the set holds that the library does not
really export only makes the import look used — a missed tidy. So every
choice below errs toward MORE names, and every shape whose names cannot all
be enumerated makes the whole library unresolvable (``None``) rather than
smaller:

* the top level is a closed world. Each node type is either a declaration
  whose names are read, or a piece of syntax known to bind nothing; any
  other type refuses, so a grammar construct nobody listed cannot silently
  drop out of the set;
* an ``extension`` contributes its MEMBER names as well as its own. Code
  that relies on one calls a member on a receiver (``context.l10n``,
  ``'s'.shout()``) and never spells the extension, but it does spell the
  member — and a member spelled in a property position counts as a use of
  an import, since only a variable's count excludes those. Two ways of
  invoking a member spell nothing, an operator (``a + b``) and ``call``
  (``x()``), so an extension declaring either refuses;
* a ``dart:`` library, a package outside the checkout (or one of the
  checkout that pub is not proven to resolve there, see
  :func:`path_package`), a conditional IMPORT and anything outside the
  checkout refuse, because the declarations are not in hand (a ``show`` of a
  :data:`SDK_EXTENSIONS` library is judged by the names it spells). A
  conditional EXPORT brings the union of its alternatives' names;
  The one exception is the Featureflip Dart SDK itself (see
  :func:`audited_sdk`), whose namespace was read off every published
  version and is carried here as a table;
* an ``export`` recurses, honouring ``show`` and ``hide`` for top-level
  names only, and inherits the refusal of anything it cannot resolve.
  ``part`` files are read as part of the library they belong to.

Library-private names (a leading ``_``) are dropped: they cannot be imported.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import tree_sitter_dart
import yaml
from tree_sitter import Language, Node, Parser

from flag_cleanup import source_index

#: Bounds the export chain. Real libraries re-export a level or two; a chain
#: this long is far more likely a cycle the ``seen`` set has not caught, and
#: giving up costs only a missed tidy.
_MAX_DEPTH = 16

#: Top-level node types that bind no importable name: directives, comments,
#: a function's body (its name is on the signature beside it), and the
#: pieces a top-level variable declaration is FLATTENED into in this grammar
#: — ``int top = 1;`` arrives as ``type_identifier``,
#: ``initialized_identifier_list`` and ``;`` side by side under the program.
_BINDS_NOTHING = frozenset({
    "comment", "documentation_comment", "library_name", "part_of_directive",
    "function_body", "annotation", "marker_annotation", "type_identifier",
    "nullable_type", "type_arguments", "function_type", "void_type",
    "inferred_type", "final_builtin", "const_builtin", "late", "external",
    "static", "covariant",
})

#: Declarations whose single name is the node's ``name`` field.
_NAMED_BY_FIELD = frozenset({
    "class_definition", "enum_declaration", "extension_type_declaration",
    "function_signature", "getter_signature", "setter_signature",
})

#: The flattened variable lists, and the child type each name sits in.
_VARIABLE_LISTS = {
    "initialized_identifier_list": "initialized_identifier",
    "static_final_declaration_list": "static_final_declaration",
}

_PUBSPEC_NAME = re.compile(r"^name:\s*['\"]?([A-Za-z_]\w*)['\"]?\s*$", re.MULTILINE)
_QUOTED = re.compile(r"""^(['"])([^'"$\\]*)\1$""")

#: The pub.dev package of the Featureflip Dart SDK.
AUDITED_SDK_PACKAGE = "featureflip"

#: Every public library of that package, mapped to every top-level name it
#: exports in ANY version of :data:`AUDITED_SDK_VERSIONS`. Read off each
#: version's published archive with :func:`library_names`, exports followed:
#: no version exports another package or a ``dart:`` library, and none
#: declares an extension or an extension type anywhere under ``lib/``, so no
#: call can depend on the import without spelling one of these names. A
#: union across versions is a superset of any one version's namespace, which
#: is the safe direction (see the module docstring).
AUDITED_SDK: dict[str, frozenset[str]] = {
    "package:featureflip/featureflip.dart": frozenset({
        "EvaluateResponse", "EvaluationEvent", "EvaluationInspector",
        "FeatureflipClient", "FeatureflipConfig", "FeatureflipProvider",
        "FlagValue", "SdkEvent",
    }),
}

#: The published versions that table was read from. A later release may
#: export a name the table lacks, so the table applies only to a package
#: whose ``pubspec.lock`` resolves the SDK to one of these.
AUDITED_SDK_VERSIONS = frozenset({
    "0.1.0", "1.0.3", "1.0.4", "2.0.0", "2.1.0", "2.2.0", "2.3.0", "2.4.0",
    "2.4.1", "2.5.0", "2.6.0", "2.6.1", "2.6.2", "2.6.3", "2.7.0", "2.8.0",
    "2.8.1", "2.8.2",
})

#: The hosts a lock entry may name for the SDK: pub.dev and its old name. Any
#: other server may publish a different package under the same name.
_PUB_DEV = frozenset({"https://pub.dev", "https://pub.dartlang.org"})
_MENTIONS_SDK = re.compile(rf"\b{AUDITED_SDK_PACKAGE}\b")
_LOCK_FIELD = re.compile(r"^\s+(source|version|url):\s*['\"]?([^'\"\s]*)['\"]?\s*$")


#: The ``dart:`` libraries a ``show`` import of which can be judged, mapped to
#: the EXTENSIONS each exports (read off the Dart 3.11 and Flutter SDK sources).
#: Such an import spells every name it binds, and a use of one spells it too,
#: except an extension's: a call spells only the member. ``dart:ffi``,
#: ``dart:js_interop`` and the like are mostly extensions and are left out, as
#: is any library not read.
SDK_EXTENSIONS: dict[str, frozenset[str]] = {
    "dart:async": frozenset({
        "FutureExtensions", "FutureIterable", *(f"FutureRecord{n}" for n in range(2, 10)),
    }),
    "dart:collection": frozenset({"IterableExtensions", "NullableIterableExtensions"}),
    **dict.fromkeys(
        (
            "dart:convert", "dart:developer", "dart:io", "dart:isolate", "dart:math",
            "dart:typed_data", "dart:ui",
        ),
        frozenset(),
    ),
}


@dataclass(frozen=True)
class Namespace:
    """What one library makes available to a file that imports it."""

    #: Public top-level names, after every export's ``show``/``hide``.
    names: frozenset[str]
    #: Every extension member name, which no combinator removes; see the
    #: module docstring.
    members: frozenset[str]

    def __or__(self, other: Namespace) -> Namespace:
        return Namespace(self.names | other.names, self.members | other.members)


_EMPTY = Namespace(frozenset(), frozenset())


@lru_cache(maxsize=None)
def _parser() -> Parser:
    return Parser(Language(tree_sitter_dart.language()))


def parse(source: bytes) -> Node:
    """``source`` parsed with this module's grammar, errors and all."""
    return _parser().parse(source).root_node


def library_names(path: Path, root: Path) -> Namespace | None:
    """Everything the library at ``path`` exports, or ``None`` if any of it
    cannot be known; see the module docstring."""
    return _library_names(path, root, set(), 0)


def uri_text(node: Node) -> str | None:
    """The text of a ``uri`` node's plain quoted string; ``None`` for a raw,
    multi-line or interpolated one."""
    match = _QUOTED.match(node.text.decode("utf-8", "replace"))
    return match.group(2) if match else None


def resolver(importer: str, root: str) -> Callable[[str], Namespace | None]:
    """A memoised ``uri -> Namespace`` lookup for imports written in ``importer``.

    ``root`` bounds every file read: a URI that resolves outside it is
    treated as unresolvable rather than followed, since the checkout is the
    only tree this Action was handed.
    """
    importer_path = Path(importer).resolve()
    root_path = Path(root).resolve()
    cache: dict[str, Namespace | None] = {}

    def resolve(uri: str) -> Namespace | None:
        if uri not in cache:
            target = locate(uri, importer_path, root_path)
            cache[uri] = (
                audited_sdk(uri, importer_path, root_path)
                if target is None
                else _remembered_library_names(target, root_path)
            )
        return cache[uri]

    return resolve


#: One list per :func:`_remembered_library_names` in progress, collecting
#: every file :func:`read` was asked for and the bytes it found.
_recording: list[list[tuple[Path, bytes | None]]] = []


def _remembered_library_names(path: Path, root: Path) -> Namespace | None:
    """:func:`_library_names`, kept for the run and reused while every file
    it read still holds the same bytes.

    Each file that imports a library resolves it again, and a widely
    imported one (the app's configuration, its localisations, the
    re-exports in front of them) is resolved dozens of times per flag:
    parsing it and everything it exports each time was most of a run's
    time. A run edits files as it goes, so a remembered answer is checked
    against the text of every file it was read from, and recomputed when one
    differs or has gone.
    """
    memo = source_index.run_memo("dart_namespace.library_names")
    if memo is None:
        return _library_names(path, root, set(), 0)
    key = (path, root)
    remembered = memo.get(key)
    if remembered is not None and all(
        _bytes_of(file) == contents for file, contents in remembered[0]
    ):
        return remembered[1]
    reads: list[tuple[Path, bytes | None]] = []
    _recording.append(reads)
    try:
        names = _library_names(path, root, set(), 0)
    finally:
        _recording.pop()
    memo[key] = (tuple(reads), names)
    return names


def _bytes_of(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def audited_sdk(uri: str, importer: Path, root: Path) -> Namespace | None:
    """What an import of a Featureflip Dart SDK library brings into a file at
    ``importer``, from :data:`AUDITED_SDK`; ``None`` when ``uri`` is not one
    of its libraries, or the name ``featureflip`` may not mean the audited
    package there.

    It does when the importer's package (the nearest ``pubspec.yaml``) is not
    itself named ``featureflip``, overrides nothing of that name (in
    ``dependency_overrides`` or a ``pubspec_overrides.yaml``), is not a pub
    workspace member (whose lock lives elsewhere), and has a
    ``pubspec.lock`` beside it that resolves ``featureflip`` to an audited
    version hosted on pub.dev. A path, git or other-server source, a version
    the table was not read from, or a lock that cannot be read leaves the
    import unknown, as any other package's is.

    The namespace has no extension members: no audited version declares an
    extension.
    """
    names = AUDITED_SDK.get(uri)
    if names is None:
        return None
    home = package_root(importer, root)
    if home is None or package_name(home) == AUDITED_SDK_PACKAGE:
        return None
    pubspec = _read_text(home / "pubspec.yaml", root)
    lock = _read_text(home / "pubspec.lock", root)
    if pubspec is None or lock is None or _substitutes_sdk(pubspec):
        return None
    overrides = home / "pubspec_overrides.yaml"
    if overrides.exists() or overrides.is_symlink():
        text = _read_text(overrides, root)
        if text is None or _MENTIONS_SDK.search(text):
            return None
    if _locked_sdk_version(lock) not in AUDITED_SDK_VERSIONS:
        return None
    return Namespace(names, frozenset())


def _read_text(path: Path, root: Path) -> str | None:
    """``path``'s text, if it is a file inside ``root`` (a symlink out of the
    checkout is not followed)."""
    try:
        if not path.is_file() or not path.resolve().is_relative_to(root):
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _substitutes_sdk(pubspec: str) -> bool:
    """Whether ``pubspec`` may resolve ``featureflip`` other than through its
    lock: it is that package however its ``name:`` is written, a
    ``dependency_overrides`` section mentions it, or it is a
    ``resolution: workspace`` member (its lock is the workspace's)."""
    section = None
    for line in pubspec.splitlines():
        if line[:1] not in ("", " ", "\t", "#"):
            section = line
            key = line.split(":", 1)[0].strip(" '\"")
            if key == "resolution" and "workspace" in line:
                return True
            if key == "name" and _MENTIONS_SDK.search(line):
                return True
        if section is not None and "dependency_overrides" in section and _MENTIONS_SDK.search(line):
            return True
    return False


def _locked_sdk_version(lock: str) -> str | None:
    """The version ``lock`` resolves ``featureflip`` to, when it is the one
    entry of that name and is hosted on pub.dev; otherwise ``None``."""
    lines = lock.splitlines()
    if "packages:" not in lines:
        return None
    entries = [i for i, line in enumerate(lines) if line.rstrip() == f"  {AUDITED_SDK_PACKAGE}:"]
    if len(entries) != 1 or entries[0] < lines.index("packages:"):
        return None
    fields: dict[str, str] = {}
    for line in lines[entries[0] + 1 :]:
        if line.strip() and not line.startswith("   "):
            break
        match = _LOCK_FIELD.match(line)
        if match is not None:
            if match.group(1) in fields:
                return None
            fields[match.group(1)] = match.group(2)
    if fields.get("source") != "hosted" or fields.get("url") not in _PUB_DEV:
        return None
    return fields.get("version")


def locate(uri: str, importer: Path, root: Path) -> Path | None:
    """The file ``uri`` names, relative to ``importer``, if it is in ``root``.

    A relative URI resolves against the importer's directory. A ``package:``
    URI resolves for the importer's OWN package — the nearest
    ``pubspec.yaml`` above it, within ``root``, whose ``name`` matches —
    to that package's ``lib/``, and for a package of the checkout that pub
    provably resolves it to (:func:`path_package`). Every other scheme,
    ``dart:`` included, is out of reach.
    """
    if uri.startswith("package:"):
        package, _, rest = uri[len("package:"):].partition("/")
        home = package_root(importer, root)
        if home is None or not rest:
            return None
        if package_name(home) != package:
            home = path_package(package, home, root)
            if home is None:
                return None
        target = home / "lib" / rest
    elif ":" in uri.split("/", 1)[0]:
        return None
    else:
        target = importer.parent / uri
    target = target.resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


#: A pub workspace list entry spelled as a pattern: its members cannot be
#: listed without pub's own glob rules.
_GLOB = re.compile(r"[*?\[\]{}]")
#: The dependency sections a package may name another package in.
_DEPENDENCY_SECTIONS = ("dependencies", "dev_dependencies", "dependency_overrides")


def path_package(name: str, home: Path, root: Path) -> Path | None:
    """The directory of the checkout's package ``name`` that pub resolves
    ``package:name/`` to for the package at ``home``; ``None`` unless that is
    proven from the pubspecs alone.

    ``home``'s pubspec must name ``name`` among its dependencies,
    dev_dependencies or dependency_overrides. Then, when ``home`` is a pub
    workspace (it lists ``workspace:``) or a ``resolution: workspace`` member
    of the workspace whose root is the nearest pubspec above it and lists it,
    the package is the workspace member named ``name``, since pub resolves a
    dependency on a workspace package to that package whatever its source.
    Otherwise, or when no member has that name, it is the directory of a
    literal ``path:`` that ``home`` declares for ``name``. Either way the
    directory must be inside ``root`` and its pubspec must say ``name:
    name``.

    Anything that may resolve it elsewhere leaves it unproven: an override
    of ``name`` in ANY ``pubspec.yaml`` or ``pubspec_overrides.yaml`` of the
    checkout, whatever its value (:func:`_contested`), ``name`` declared
    with a ``path:`` in one pubspec of the checkout and any other source
    in another, a ``pubspec_overrides.yaml`` beside any pubspec involved, a
    nested workspace, a workspace entry written as a pattern, two members of
    the name, or a pubspec that does not parse as a mapping.
    """
    memo = source_index.run_memo("dart_namespace.path_package")
    key = (name, home, root)
    if memo is not None and key in memo:
        return memo[key]
    found = _path_package(name, home, root.resolve())
    if memo is not None:
        memo[key] = found
    return found


def _path_package(name: str, home: Path, root: Path) -> Path | None:
    if _contested(name, root):
        return None
    own = _pubspec(home, root)
    if own is None or _has_overrides_file(home) or not any(
        isinstance(own.get(section), dict) and name in own[section]
        for section in _DEPENDENCY_SECTIONS
    ):
        return None
    workspace = _workspace(home, own, root)
    if workspace is _NOT_PROVEN:
        return None
    if workspace is not None:
        members = workspace
        named = _named_members(members, name)
        if len(named) > 1:
            return None
        if named:
            return named[0]
    declared = _declared_path(own, name)
    if declared is None:
        return None
    directory = (home / declared).resolve()
    if not directory.is_relative_to(root) or directory == home.resolve():
        return None
    pubspec = _pubspec(directory, root)
    if pubspec is None or pubspec.get("name") != name:
        return None
    return directory


def _declared_path(pubspec: dict, name: str) -> str | None:
    """The literal ``path:`` ``pubspec`` declares ``name`` from (no override
    of it is left by then: :func:`_contested`)."""
    sources = [
        pubspec[section][name]
        for section in ("dependencies", "dev_dependencies")
        if isinstance(pubspec.get(section), dict) and name in pubspec[section]
    ]
    paths = {
        source["path"]
        for source in sources
        if isinstance(source, dict) and set(source) == {"path"} and isinstance(source["path"], str)
    }
    if len(paths) != 1 or len(sources) != len([s for s in sources if isinstance(s, dict)]):
        return None
    return paths.pop()


_NOT_PROVEN = object()

#: Directories a census of the checkout's pubspecs does not enter.
_CENSUS_SKIP = frozenset({".git"})


def _contested(name: str, root: Path) -> bool:
    """Whether a pubspec of the checkout may send ``package:name`` somewhere
    other than the one place the rules here find: some ``pubspec.yaml`` or
    ``pubspec_overrides.yaml`` anywhere in it (ignored files included, as a
    ``pubspec_overrides.yaml`` usually is) overrides ``name``, whatever the
    value; or ``name`` is declared from any source other than a literal
    ``path:`` (hosted, git, sdk) by a package outside a workspace that holds
    it: a package that depends on the importer's by ``path:`` resolves the
    importer's ``package:name`` with its own declaration, and a ``path:``
    declaration elsewhere makes a mixed one ambiguous. A file that does not
    parse contests every name it spells.

    The one other source not counted is a declaration by the root of a pub
    workspace, or by a package the root's ``workspace:`` list names that
    says ``resolution: workspace`` (:func:`_workspace`), when exactly one
    member, itself saying ``resolution: workspace``, is named ``name``
    (:func:`_named_members`), since pub resolves a dependency on a workspace
    package to that member whatever its source."""
    census = _census(root)
    overridden, _, otherwise, opaque = census
    if name in overridden:
        return True
    if any(not _in_own_workspace(name, home, root) for home in otherwise.get(name, ())):
        return True
    word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    return any(text is _EVERY_NAME or word.search(text) for text in opaque)


def _in_own_workspace(name: str, home: Path, root: Path) -> bool:
    """Whether the package at ``home`` is in a pub workspace that has
    exactly one member named ``name``, so pub resolves ``name`` there."""
    own = _pubspec(home, root)
    if own is None or _has_overrides_file(home):
        return False
    members = _workspace(home, own, root)
    if members is None or members is _NOT_PROVEN:
        return False
    return len(_named_members(members, name)) == 1


def _named_members(members, name: str) -> list[Path]:
    """The directories of the workspace ``members`` whose package is
    ``name`` (every member but the root says ``resolution: workspace``:
    :func:`_workspace`)."""
    return [directory for directory, pubspec in members if pubspec.get("name") == name]


def _census(root: Path) -> tuple[frozenset[str], frozenset[str], dict[str, tuple[Path, ...]], tuple[str, ...]]:
    """``(overridden, declared by path, {name: the package directories
    declaring it from another source}, unparsable texts)`` over every pubspec
    of the checkout, once per run."""
    memo = source_index.run_memo("dart_namespace.census")
    if memo is not None and root in memo:
        return memo[root]
    overridden: set[str] = set()
    by_path: set[str] = set()
    otherwise: dict[str, list[Path]] = {}
    opaque: list[str] = []
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if d not in _CENSUS_SKIP)
        for file_name in ("pubspec.yaml", "pubspec_overrides.yaml"):
            if file_name not in names:
                continue
            path = Path(directory) / file_name
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                opaque.append(_raw(path))
                continue
            try:
                loaded = yaml.safe_load(text)
            except yaml.YAMLError:
                loaded = None
            sections = ("dependency_overrides",) if file_name == "pubspec_overrides.yaml" else (
                "dependencies", "dev_dependencies", "dependency_overrides"
            )
            if loaded is None and text.strip() and not text.lstrip().startswith("#"):
                opaque.append(text)
                continue
            if loaded is not None and not isinstance(loaded, dict):
                opaque.append(text)
                continue
            for section in sections:
                entries = (loaded or {}).get(section)
                if entries is None:
                    continue
                if not isinstance(entries, dict):
                    opaque.append(text)
                    break
                for dependency, source in entries.items():
                    dependency = str(dependency)
                    if section == "dependency_overrides":
                        overridden.add(dependency)
                    elif isinstance(source, dict) and set(source) == {"path"}:
                        by_path.add(dependency)
                    else:
                        otherwise.setdefault(dependency, []).append(Path(directory))
    census = (
        frozenset(overridden),
        frozenset(by_path),
        {name: tuple(homes) for name, homes in otherwise.items()},
        tuple(opaque),
    )
    if memo is not None:
        memo[root] = census
    return census


def _raw(path: Path) -> str:
    """A pubspec that is not UTF-8 text, as text a name can still be found
    in; a file that cannot be read at all contests every name."""
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return _EVERY_NAME


#: Stands for an unreadable pubspec: :func:`_contested` must find every
#: name in it.
_EVERY_NAME = "\0"


def _workspace(home: Path, own: dict, root: Path):
    """``None`` when ``home`` is in no pub workspace; else every package of
    its workspace, root included, as ``(directory, pubspec)`` pairs; or
    :data:`_NOT_PROVEN`."""
    if "workspace" in own:
        if own.get("resolution") is not None:
            return _NOT_PROVEN  # a nested workspace
        workspace_root, pubspec = home.resolve(), own
    elif own.get("resolution") == "workspace":
        workspace_root = None
        directory = home.resolve().parent
        while directory.is_relative_to(root):
            if (directory / "pubspec.yaml").exists():
                workspace_root = directory
                break
            if directory == root:
                break
            directory = directory.parent
        if workspace_root is None:
            return _NOT_PROVEN
        pubspec = _pubspec(workspace_root, root)
        if pubspec is None or pubspec.get("resolution") is not None or _has_overrides_file(workspace_root):
            return _NOT_PROVEN
    elif own.get("resolution") is not None:
        return _NOT_PROVEN
    else:
        return None
    entries = pubspec.get("workspace")
    if not isinstance(entries, list):
        return _NOT_PROVEN
    members = [(workspace_root, pubspec)]
    for entry in entries:
        if not isinstance(entry, str) or _GLOB.search(entry):
            return _NOT_PROVEN
        directory = (workspace_root / entry).resolve()
        member = _pubspec(directory, root) if directory.is_relative_to(root) else None
        if (
            member is None
            or "workspace" in member
            or member.get("resolution") != "workspace"
            or _has_overrides_file(directory)
        ):
            return _NOT_PROVEN  # pub refuses a member without `resolution: workspace`
        members.append((directory, member))
    if home.resolve() not in {directory for directory, _ in members}:
        return _NOT_PROVEN
    return members


def _has_overrides_file(directory: Path) -> bool:
    overrides = directory / "pubspec_overrides.yaml"
    return overrides.exists() or overrides.is_symlink()


def _pubspec(directory: Path, root: Path) -> dict | None:
    text = _read_text(directory / "pubspec.yaml", root)
    if text is None:
        return None
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return loaded if isinstance(loaded, dict) else None


def package_root(importer: Path, root: Path) -> Path | None:
    """The nearest directory above ``importer`` holding a ``pubspec.yaml``
    that is itself inside ``root`` — resolved, so a symlink out of the
    checkout is not followed."""
    directory = importer.parent
    while directory.is_relative_to(root):
        pubspec = directory / "pubspec.yaml"
        if pubspec.is_file():
            return directory if pubspec.resolve().is_relative_to(root) else None
        if directory == root:
            break
        directory = directory.parent
    return None


def package_name(home: Path) -> str | None:
    try:
        text = (home / "pubspec.yaml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _PUBSPEC_NAME.search(text)
    return match.group(1) if match else None


def uri_of(directive: Node) -> str | None:
    """The plain URI of an import or export directive, or ``None`` when it is
    conditional or not a simple quoted string.

    A ``configurable_uri`` holding anything but its ``uri`` is a conditional
    import (``if (dart.library.io) 'io.dart'``), whose target depends on the
    platform it is compiled for. A ``deferred`` import holds a bare ``uri``
    instead, since it cannot be conditional. This grammar exposes no string content, so
    the URI is read off the literal's text; a raw, multi-line or
    interpolated string is declined rather than unescaped.
    """
    configurable = next(
        (c for c in directive.children if c.type in {"configurable_uri", "uri"}),
        None,
    )
    if configurable is None or configurable.named_child_count != 1:
        return None
    match = _QUOTED.match(configurable.text.decode("utf-8", "replace"))
    return match.group(2) if match else None


def _library_names(
    path: Path, root: Path, seen: set[Path], depth: int
) -> Namespace | None:
    """Everything the library at ``path`` exports; ``None`` if any of it
    cannot be known (see the module docstring)."""
    if depth > _MAX_DEPTH:
        return None
    if path in seen:
        # Already being collected further up the chain; its names arrive
        # there. Only an export cycle reaches this.
        return _EMPTY
    seen = seen | {path}
    program = read(path)
    if program is None:
        return None
    if any(c.type == "part_of_directive" for c in program.named_children):
        # A part cannot be imported; whatever this is, it is not a library.
        return None
    collected = declared_names(program)
    if collected is None:
        return None
    for child in program.named_children:
        if child.type == "part_directive":
            part = _part_names(child, path, root)
            if part is None:
                return None
            collected |= part
            continue
        if child.type != "import_or_export":
            continue
        export = next((c for c in child.named_children if c.type == "library_export"), None)
        if export is None:
            continue
        exported = _exported_names(export, path, root, seen, depth)
        if exported is None:
            return None
        collected |= exported
    return Namespace(
        frozenset(n for n in collected.names if not n.startswith("_")),
        frozenset(n for n in collected.members if not n.startswith("_")),
    )


def may_export(path: Path, root: Path, name: str, holder: Path | None = None) -> bool | None:
    """Whether the library at ``path`` may export the top-level ``name``:
    ``False`` only when it provably does not, ``None`` when that cannot be
    known.

    Narrower than :func:`library_names`, and answerable more often: an
    export whose ``show`` leaves ``name`` out (or whose ``hide`` names it)
    cannot bring it, whatever library it names, even one outside the
    checkout. Extension members are not names here; a type is asked about.
    With ``holder``, only the ``name`` which that library declares counts.
    """
    return _may_export(path, root, name, holder, set(), 0)


def _may_export(path: Path, root: Path, name: str, holder: Path | None, seen: set[Path], depth: int) -> bool | None:
    if depth > _MAX_DEPTH:
        return None
    if path in seen:
        return False  # an export cycle: its names arrive further up
    seen = seen | {path}
    program = read(path)
    if program is None or any(c.type == "part_of_directive" for c in program.named_children):
        return None
    declared = declared_names(program)
    if declared is None:
        return None
    if name in declared.names:
        return holder in (None, path)  # its own declaration, before any it exports
    unknown = False
    for child in program.named_children:
        if child.type == "part_directive":
            part = _part_names(child, path, root)
            if part is None:
                return None
            if name in part.names:
                return holder in (None, path)
            continue
        if child.type != "import_or_export":
            continue
        export = next((c for c in child.named_children if c.type == "library_export"), None)
        if export is None:
            continue
        excluded = False
        for combinator in (c for c in export.named_children if c.type == "combinator"):
            listed = {
                c.text.decode("utf-8", "replace") for c in combinator.named_children if c.type == "identifier"
            }
            keyword = combinator.children[0].type if combinator.children else ""
            if keyword == "show":
                excluded = excluded or name not in listed
            elif keyword == "hide":
                excluded = excluded or name in listed
            else:
                return None
        if excluded:
            continue
        uris = _export_uris(export)
        if uris is None:
            return None
        for uri in uris:
            target = locate(uri, path, root)
            answer = None if target is None else _may_export(target, root, name, holder, seen, depth + 1)
            if answer:
                return True
            unknown = unknown or answer is None
    return None if unknown else False


def read(path: Path) -> Node | None:
    try:
        source = path.read_bytes()
    except OSError:
        for reads in _recording:
            reads.append((path, None))
        return None
    for reads in _recording:
        reads.append((path, source))
    program = parse(source)
    return None if program.has_error else program


def _part_names(directive: Node, library: Path, root: Path) -> Namespace | None:
    uri_node = next((c for c in directive.named_children if c.type == "uri"), None)
    if uri_node is None:
        return None
    uri = uri_text(uri_node)
    if uri is None:
        return None
    target = locate(uri, library, root)
    if target is None:
        return None
    program = read(target)
    return None if program is None else declared_names(program)


def _exported_names(
    export: Node, library: Path, root: Path, seen: set[Path], depth: int
) -> Namespace | None:
    uris = _export_uris(export)
    if uris is None:
        return None
    names: frozenset[str] = frozenset()
    members: frozenset[str] = frozenset()
    for uri in uris:
        target = locate(uri, library, root)
        if target is None:
            return None
        namespace = _library_names(target, root, seen, depth + 1)
        if namespace is None:
            return None
        names |= namespace.names
        members |= namespace.members
    for combinator in (c for c in export.named_children if c.type == "combinator"):
        listed = {
            c.text.decode("utf-8", "replace")
            for c in combinator.named_children
            if c.type == "identifier"
        }
        keyword = combinator.children[0].type if combinator.children else ""
        if keyword == "show":
            names = names & listed
        elif keyword == "hide":
            names = names - listed
        else:
            return None
    return Namespace(names, members)


def _export_uris(export: Node) -> list[str] | None:
    """Every URI an export may name: its one plain URI, or for a conditional
    export (``export 'stub.dart' if (dart.library.io) 'io.dart';``) the
    default and each alternative. Which one a build picks depends on the
    platform, so the export is taken to bring the UNION of their names: a
    superset of every platform's, which is the safe side (see the module
    docstring)."""
    plain = uri_of(export)
    if plain is not None:
        return [plain]
    configurable = next((c for c in export.children if c.type == "configurable_uri"), None)
    if configurable is None:
        return None
    nodes = []
    for child in configurable.named_children:
        if child.type == "uri" and not nodes:
            nodes.append(child)
        elif child.type == "configuration_uri" and nodes:
            uris = [c for c in child.named_children if c.type == "uri"]
            if len(uris) != 1:
                return None
            nodes.append(uris[0])
        else:
            return None
    found = []
    for node in nodes:
        match = _QUOTED.match(node.text.decode("utf-8", "replace"))
        if match is None:
            return None
        found.append(match.group(2))
    return found if len(found) > 1 else None


#: What an extension body holds besides its members' bodies.
_EXTENSION_BODY_NOISE = frozenset({
    "function_body", "annotation", "marker_annotation", "comment",
    "documentation_comment",
})

#: Where a member's name sits inside a ``method_signature`` or
#: ``declaration``: a signature's ``name`` field, or the first identifier of
#: an entry in a static field list.
_MEMBER_SIGNATURES = frozenset({
    "function_signature", "getter_signature", "setter_signature",
})
_MEMBER_FIELD_ENTRIES = frozenset({"static_final_declaration", "initialized_identifier"})


def _extension_member_names(extension: Node) -> frozenset[str] | None:
    """Every member name an extension declares; ``None`` when one of them
    can be invoked without being spelled, or cannot be read.

    Each member must yield at least one name: a member this function finds
    no name in is one it does not understand, and an unseen member is
    exactly how a use goes uncounted.
    """
    body = extension.child_by_field_name("body")
    if body is None:
        return None
    names: set[str] = set()
    for member in body.named_children:
        if member.type in _EXTENSION_BODY_NOISE:
            continue
        if member.type not in {"method_signature", "declaration"}:
            return None
        found = False
        stack = [member]
        while stack:
            node = stack.pop()
            if node.type == "operator_signature":
                return None
            if node.type in _MEMBER_SIGNATURES:
                name = node.child_by_field_name("name")
                if name is None:
                    return None
                names.add(name.text.decode("utf-8", "replace"))
                found = True
                continue
            if node.type in _MEMBER_FIELD_ENTRIES:
                name = next(
                    (c for c in node.named_children if c.type == "identifier"), None
                )
                if name is None:
                    return None
                names.add(name.text.decode("utf-8", "replace"))
                found = True
                continue
            stack.extend(node.named_children)
        if not found:
            return None
    if "call" in names:
        return None
    return frozenset(names)


#: Code in a doc comment: a fenced block, then an inline span. No link there.
_DOC_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)
#: ``[Name]``, ``[Name.member]`` or ``[prefix.Name.member]``, but not the text of
#: a Markdown link (``[Name](url)``, ``[Name][ref]``) or its definition.
_DOC_LINK = re.compile(r"(?<![\]\\])\[(?:new\s+)?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*){0,2})\](?![(\[:])")


_DOC_COMMENTS = ("comment", "documentation_comment")


def doc_links(program: Node) -> frozenset[str]:
    """Every name a doc comment of ``program`` links to, as written, except one
    the file declares itself, or the type the comment is in or above has as a
    member. A ``///`` line inside a block documents nothing."""
    own = declared_names(program)
    mine = own.names if own is not None else frozenset()
    found: set[str] = set()
    stack = [program]
    while stack:
        node = stack.pop()
        if node.type not in _DOC_COMMENTS:
            stack.extend(node.children)
            continue
        above = node.prev_sibling
        if node.parent.type == "block" or above is not None and above.type in _DOC_COMMENTS:
            continue
        # Consecutive ``///`` lines are one comment, or a fence would never close.
        lines: list[str] = []
        after: Node | None = node
        while after is not None and after.type in (*_DOC_COMMENTS, "annotation", "marker_annotation"):
            text = after.text.decode("utf-8", "replace")
            if text.startswith(("///", "/**")):
                lines.append(text)
            after = after.next_sibling
        names = set(_DOC_LINK.findall(_DOC_CODE.sub(" ", "\n".join(lines))))
        if names:
            body = node.parent if node.parent.type.endswith("_body") else None
            if body is None and after is not None:
                body = next((c for c in after.named_children if c.type.endswith("_body")), None)
            hidden = mine if body is None else mine | member_names(body)
            found |= {name for name in names if name.split(".")[0] not in hidden}
    return frozenset(found)


def member_names(body: Node) -> set[str]:
    """The names of the members a type's body declares itself."""
    found: set[str] = set()
    stack = [c for c in body.named_children if c.type in ("method_signature", "declaration", "enum_constant")]
    while stack:
        node = stack.pop()
        if node.type in (*_MEMBER_SIGNATURES, "enum_constant"):
            name = node.child_by_field_name("name")
            if name is not None:
                found.add(name.text.decode("utf-8", "replace"))
        elif node.type in _MEMBER_FIELD_ENTRIES:
            found |= {c.text.decode("utf-8", "replace") for c in node.named_children[:1]}
        else:
            stack.extend(node.named_children)
    return found


def linked_through(links: frozenset[str], names, prefix: str | None = None) -> bool:
    """Whether a link in ``links`` reaches one of ``names``, which an import
    binds bare, or behind ``prefix``."""
    for link in links:
        parts = link.split(".")
        if prefix is not None:
            if parts[0] != prefix or len(parts) == 1:
                continue
            del parts[0]
        if parts[0] in names:
            return True
    return False


def declared_names(program: Node) -> Namespace | None:
    """The names declared directly in ``program``, private ones included;
    ``None`` when the top level holds anything this function cannot read."""
    names: set[str] = set()
    members: set[str] = set()
    for child in program.named_children:
        kind = child.type
        if kind in _BINDS_NOTHING or kind in {"import_or_export", "part_directive"}:
            continue
        if kind == "extension_declaration":
            extension_members = _extension_member_names(child)
            if extension_members is None:
                return None
            members |= extension_members
            name = child.child_by_field_name("name")
            if name is not None:
                names.add(name.text.decode("utf-8", "replace"))
        elif kind in _NAMED_BY_FIELD:
            name = child.child_by_field_name("name")
            if name is None:
                return None
            names.add(name.text.decode("utf-8", "replace"))
        elif kind == "mixin_declaration":
            name = next((c for c in child.named_children if c.type == "identifier"), None)
            if name is None:
                return None
            names.add(name.text.decode("utf-8", "replace"))
        elif kind == "type_alias":
            # Every type name in the alias's head, not just the one being
            # declared: `typedef Foo Bar(int x)` puts the return type beside
            # the name, and an extra name is the safe direction.
            head = [c for c in child.named_children if c.type == "type_identifier"]
            if not head:
                return None
            names.update(c.text.decode("utf-8", "replace") for c in head)
        elif kind in _VARIABLE_LISTS:
            entry = _VARIABLE_LISTS[kind]
            for declaration in child.named_children:
                if declaration.type != entry:
                    return None
                name = next(
                    (c for c in declaration.named_children if c.type == "identifier"),
                    None,
                )
                if name is None:
                    return None
                names.add(name.text.decode("utf-8", "replace"))
        else:
            return None
    return Namespace(frozenset(names), frozenset(members))
