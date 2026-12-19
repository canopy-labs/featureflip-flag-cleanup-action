"""Published TypeScript base configs a project ``extends`` by package name,
as their own tarballs state them.

A checkout rarely holds ``node_modules`` when the Action runs, so an
``extends`` of a package (``"extends": "@react-native/typescript-config"``)
names a file the run cannot read, and every option the project inherits
through it is unknown. An entry here is that config read off the package's
published tarball (``npm pack <package>@<version>``, never run), with the
tarball's ``sha512`` integrity as the evidence of which bytes were read. It
is used only for the exact version the checkout's lockfile pins, and only
when the lockfiles pin one version of the package and record no other bytes
for it (:func:`locked_audit`).

Each entry maps the ``extends`` subpath (``""`` for the package named alone)
to the config file the package's ``exports`` give it, and each config file to
its ``compilerOptions`` and its own ``extends``, both verbatim. A config that
sets an option holding a path (``baseUrl``, ``paths``, ``rootDir``,
``rootDirs``, ``outDir``, ``declarationDir``, ``typeRoots``) is not listed:
such a value resolves from the installed file's directory, which the run
does not have.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ConfigAudit:
    package: str
    version: str
    #: The tarball's ``sha512`` integrity, as the registry and lockfiles spell it.
    integrity: str
    #: ``extends`` subpath -> config file in the package.
    subpaths: dict[str, str] = field(default_factory=dict)
    #: config file -> ``{"compilerOptions": {...}, "extends": [...]}``.
    configs: dict[str, dict] = field(default_factory=dict)


#: Options whose value is a path resolved from the config's own directory.
PATH_OPTIONS = frozenset({"baseUrl", "paths", "rootDir", "rootDirs", "outDir", "declarationDir", "typeRoots"})


CONFIG_AUDITS: tuple[ConfigAudit, ...] = (
    # `exports: {".": "./tsconfig.json"}`; tsconfig.json has no `extends`.
    ConfigAudit(
        package="@react-native/typescript-config",
        version="0.88.1",
        integrity="sha512-kbTN2YsGw/sb1tkv5VE42az7qZct425+FM7nvE+wki10ek37PS5lDXXz60lB+UOX+gK9ffPl+s8sG9Nh2+q5+Q==",
        subpaths={"": "tsconfig.json"},
        configs={
            "tsconfig.json": {
                "extends": [],
                "compilerOptions": {
                    "target": "esnext",
                    "module": "esnext",
                    "types": ["jest"],
                    "lib": [
                        "es2019",
                        "es2020.bigint",
                        "es2020.date",
                        "es2020.number",
                        "es2020.promise",
                        "es2020.string",
                        "es2020.symbol.wellknown",
                        "es2021.promise",
                        "es2021.string",
                        "es2021.weakref",
                        "es2022.array",
                        "es2022.error",
                        "es2022.object",
                        "es2022.string",
                        "es2024.promise",
                        "esnext.promise",
                    ],
                    "allowJs": True,
                    "jsx": "react-native",
                    "noEmit": True,
                    "isolatedModules": True,
                    "strict": True,
                    "moduleResolution": "bundler",
                    "customConditions": ["react-native"],
                    "allowImportingTsExtensions": True,
                    "allowArbitraryExtensions": True,
                    "resolveJsonModule": True,
                    "resolvePackageJsonImports": False,
                    "allowSyntheticDefaultImports": True,
                    "esModuleInterop": True,
                    "skipLibCheck": True,
                    "forceConsistentCasingInFileNames": False,
                },
            },
        },
    ),
)


def audited(package: str, version: str) -> ConfigAudit | None:
    """The entry for exactly ``package`` at ``version``, if any."""
    for entry in CONFIG_AUDITS:
        if entry.package == package and entry.version == version:
            return entry
    return None


#: The lockfiles read, as text. Any one of them names what an install puts in
#: ``node_modules``; a binary ``bun.lockb`` cannot be read, so its presence
#: refuses.
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock")
_UNREADABLE_LOCKFILES = ("bun.lockb",)
_PLAIN_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")


#: :func:`locked_audit` by package, directories and the state of every file
#: it reads there: a lockfile is read once per run, not once per resolution.
_LOCKED: dict[tuple, ConfigAudit | None] = {}


def locked_audit(package: str, directories: list[Path]) -> ConfigAudit | None:
    """The audited config of ``package`` at the one version the lockfiles in
    ``directories`` (the config's own directory up to the checkout root) pin.

    None, and the ``extends`` stays unknown, when no lockfile is there, when
    one cannot be read, when together they pin no version or more than one,
    when that version is not in :data:`CONFIG_AUDITS`, when an entry is an
    alias, a link, a git or file dependency, or patched (by the package
    manager or a ``patches`` directory), and when an integrity a lockfile
    records for it is not the audited tarball's.
    """
    state = []
    for directory in directories:
        for name in (*LOCKFILES, *_UNREADABLE_LOCKFILES, "patches"):
            try:
                stat = (directory / name).stat()
            except OSError:
                continue
            state.append((str(directory / name), stat.st_mtime_ns, stat.st_size))
    key = (package, tuple(map(str, directories)), tuple(state))
    if key not in _LOCKED:
        _LOCKED[key] = _locked_audit(package, directories)
    return _LOCKED[key]


def _locked_audit(package: str, directories: list[Path]) -> ConfigAudit | None:
    versions: set[str] = set()
    sums: set[str] = set()
    seen = False
    for directory in directories:
        if any((directory / name).exists() for name in _UNREADABLE_LOCKFILES) or _patched(directory, package):
            return None
        for name in LOCKFILES:
            lockfile = directory / name
            if not lockfile.is_file():
                continue
            seen = True
            try:
                text = lockfile.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            found = _READERS[name](text, package)
            if found is None:
                return None
            versions |= found[0]
            sums |= found[1]
    if not seen or len(versions) != 1:
        return None
    entry = audited(package, next(iter(versions)))
    if entry is None or any(entry.integrity not in recorded.split() for recorded in sums):
        return None
    return entry


def _patched(directory: Path, package: str) -> bool:
    """Whether a ``patches`` directory holds a patch for ``package``, as
    pnpm (``@scope__name@1.0.0.patch``) or patch-package
    (``@scope+name+1.0.0.patch``) names it."""
    patches = directory / "patches"
    if not patches.is_dir():
        return False
    prefixes = (package.replace("/", "__") + "@", package.replace("/", "+") + "+")
    try:
        return any(child.name.startswith(prefixes) for child in patches.iterdir())
    except OSError:
        return True


def _plain(version: object) -> str | None:
    return version if isinstance(version, str) and _PLAIN_VERSION.match(version) else None


def _mentions(text: str, package: str) -> list[str]:
    """The lines of ``text`` naming ``package`` exactly, not as a prefix of a
    longer name."""
    name = re.compile(r"(?<![\w@./-])" + re.escape(package) + r"(?![\w.-])")
    return [line for line in text.splitlines() if name.search(line)]


def _npm(text: str, package: str) -> tuple[set[str], set[str]] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    versions: set[str] = set()
    sums: set[str] = set()

    def take(entry: object) -> bool:
        if not isinstance(entry, dict) or entry.get("link") or entry.get("name", package) != package:
            return False
        version = _plain(entry.get("version"))
        if version is None:
            return False  # an alias (`npm:other@1`), a git or file dependency
        resolved = entry.get("resolved")
        tarball = f"/{package.rsplit('/', 1)[-1]}-{version}.tgz"
        if resolved is not None and not (
            isinstance(resolved, str) and resolved.startswith(("https://", "http://")) and resolved.endswith(tarball)
        ):
            return False
        integrity = entry.get("integrity")
        if integrity is not None:
            if not isinstance(integrity, str):
                return False
            sums.add(integrity)
        versions.add(version)
        return True

    packages = data.get("packages")
    if isinstance(packages, dict):
        for key, entry in packages.items():
            if (key == f"node_modules/{package}" or key.endswith(f"/node_modules/{package}")) and not take(entry):
                return None

    def tree(dependencies: object) -> bool:
        if not isinstance(dependencies, dict):
            return True
        for name, entry in dependencies.items():
            if name == package and not take(entry):
                return False
            if isinstance(entry, dict) and not tree(entry.get("dependencies")):
                return False
        return True

    return (versions, sums) if tree(data.get("dependencies")) else None


def _yarn(text: str, package: str) -> tuple[set[str], set[str]] | None:
    """yarn v1 and Berry: each block's header lists the ranges it resolves."""
    versions: set[str] = set()
    sums: set[str] = set()
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [line for line in block.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        if not lines or lines[0][:1].isspace():
            continue
        ranges = []
        for spec in lines[0].rstrip().rstrip(":").split(","):
            spec = spec.strip().strip('"')
            at = spec.find("@", 1)
            if at > 0 and spec[:at] == package:
                ranges.append(spec[at + 1 :])
        if not ranges:
            continue
        for written in ranges:
            rest = written[4:] if written.startswith("npm:") else written
            if "@" in rest or ":" in rest or "/" in rest:
                return None  # an alias, a link, a patch, a git or file dependency
        fields = {}
        for line in lines[1:]:
            match = re.match(r"\s+(\w+):?\s+\"?([^\"]*)\"?\s*$", line)
            if match:
                fields.setdefault(match.group(1), match.group(2))
        version = _plain(fields.get("version"))
        if version is None or fields.get("linkType", "hard") != "hard":
            return None
        resolution = fields.get("resolution")
        if resolution is not None and resolution != f"{package}@npm:{version}":
            return None
        if "integrity" in fields:
            sums.add(fields["integrity"])
        versions.add(version)
    return versions, sums


def _pnpm(text: str, package: str) -> tuple[set[str], set[str]] | None:
    versions: set[str] = set()
    sums: set[str] = set()
    lines = text.splitlines()
    section = ""
    escaped = re.escape(package)
    occurrence = re.compile(r"(?<![\w@./-])/?" + escaped + r"[@/]([^'\"():\s,]+)((?:\([^)]*\))*)")
    keyed = re.compile(r"^(\s*)'?/?" + escaped + r"[@/][^'\s]+'?:\s*(\{\})?\s*$")
    bare = re.compile(r"^(\s*)'?" + escaped + r"'?:\s*(.*?)\s*$")
    name = re.compile(r"(?<![\w@./-])" + escaped + r"(?![\w.-])")
    for index, line in enumerate(lines):
        if line and not line[0].isspace():
            section = line.rstrip(":").strip()
        if not name.search(line):
            continue
        if "patch" in line or section == "patchedDependencies":
            return None
        for version, peers in occurrence.findall(line):
            if _plain(version) is None or "patch" in peers:
                return None
            versions.add(version)
        block = _deeper(lines, index)
        if keyed.match(line) and section == "packages":
            resolution = next((b for b in block if b.strip().startswith("resolution:")), None)
            match = re.search(r"integrity:\s*([^,}\s]+)", resolution or "")
            if match is None:
                return None  # a tarball, git or directory resolution
            sums.add(match.group(1))
            continue
        match = bare.match(line)
        if match is None:
            if not occurrence.search(line):
                return None
            continue
        value = match.group(2)
        if not value:
            value = next(
                (b.split(":", 1)[1] for b in block if b.strip().startswith("version:")), ""
            )
        value = re.sub(r"\(.*\)$", "", value.strip().strip("'\""))
        if _plain(value) is None:
            return None  # `link:`, `file:`, an alias's `other@1.0.0`
        versions.add(value)
    return versions, sums


def _deeper(lines: list[str], index: int) -> list[str]:
    """The lines indented under ``lines[index]``."""
    indent = len(lines[index]) - len(lines[index].lstrip())
    block = []
    for line in lines[index + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line)
    return block


def _bun(text: str, package: str) -> tuple[set[str], set[str]] | None:
    versions: set[str] = set()
    sums: set[str] = set()
    escaped = re.escape(package)
    entry = re.compile(r'"(?:[^"]*/)?' + escaped + r'"\s*:\s*\[\s*"([^"]*)"')
    occurrence = re.compile(r"(?<![\w@./-])" + escaped + r"@([^\"'\s,]+)")
    for line in _mentions(text, package):
        if "patch" in line:
            return None
        match = entry.search(line)
        if match is not None:
            resolved = match.group(1)
            version = _plain(resolved[len(package) + 1 :]) if resolved.startswith(package + "@") else None
            if version is None:
                return None  # an alias, a workspace, git or file package
            found = re.search(r'"(sha512-[A-Za-z0-9+/=]+)"', line)
            if found is not None:
                sums.add(found.group(1))
            versions.add(version)
            continue
        for version in occurrence.findall(line):
            if _plain(version) is None:
                return None
            versions.add(version)
    return versions, sums


_READERS = {
    "package-lock.json": _npm,
    "npm-shrinkwrap.json": _npm,
    "yarn.lock": _yarn,
    "pnpm-lock.yaml": _pnpm,
    "bun.lock": _bun,
}
