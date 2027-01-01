"""Every source file in a checkout, listed once per run.

The cross-file key-constant passes all ask the same question of the whole
checkout -- which files could name this constant? -- and each used to answer
it with its own walk: the candidate scan, Gate 2's text index, the resolution's
mention scan, and the Java, Kotlin and Groovy/Scala type indexes, several of
them more than once per flag. This module lists the checkout once and every one
of them filters that listing by suffix.

The listing is the same set of files a walk finds -- ``node_modules`` and a Go
vendor tree pruned, a symlinked directory not followed -- but it comes from
git, and git can say which of them are IGNORED: build output nobody committed
(``dist/``, ``build/generated/``). Such a file is rewritten by the next build
and is never part of a removal commit, so its own mention of a constant must
not keep the declaration alive, and :func:`files` leaves it out unless asked.

It is still listed, because a file's mention is not the only thing it
contributes. A tracked reader can reach a constant through a supertype that
only generated code declares, or meet a competing declaration there, and a
type index or competing-declaration check that could not see it would prove
a read that the build resolves elsewhere. Dropping ignored files there would
let a tracked mention's deletion through. Those callers pass
``with_ignored=True``.

Not ignored, and so counted like any tracked file:

* a tracked file under an ignored directory (``git add -f``);
* an untracked file nothing ignores;
* a file of another repository inside the checkout (a submodule, or an
  unregistered nested clone). It is not this repository's, yet it can still
  read a constant this one declares.

Outside a git checkout, or if git cannot list it, the directory is walked and
nothing is called ignored.

A listing is reused only inside :func:`run_scope`. A run never adds or removes
a file between candidates -- each flag's changes are undone before the next
starts -- so a listing taken at the start holds for the whole run. Outside a
scope every call lists afresh. The one removal a transform makes, deleting a
file it proved empty of anything worth keeping
(:mod:`flag_cleanup.file_deletion`), is announced with :func:`forget`, and
lasts until the innermost :func:`forgetting` scope (one transform) ends. File CONTENTS are never cached here: they
change mid-flag, and each pass reads the text it needs.
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SourceFile:
    #: Spelled under the checkout root, as a walk of it would spell it.
    path: Path
    #: ``str(path.resolve())``, worked out once per listing.
    resolved: str
    #: Untracked and matched by an ignore rule: build output, not source.
    ignored: bool = False


#: Per-run caches, or ``None`` outside :func:`run_scope`.
_listings: dict[str, tuple[SourceFile, ...]] | None = None
#: Resolved paths of the files the running transform deleted, or ``None``
#: outside :func:`forgetting`; see :func:`forget`.
_forgotten: set[str] | None = None
_roots: dict[str, str] | None = None
#: What git answered :func:`toplevel`, by absolute directory.
_tops: dict[str, str | None] | None = None
_links: dict[str, tuple[Path, ...]] | None = None
#: Named per-run memos another module keeps (:func:`run_memo`), or ``None``
#: outside :func:`run_scope`.
_memos: dict[str, dict] | None = None
#: Named memos that last as long as the innermost :func:`forgetting` scope
#: and are dropped whenever it forgets a file (:func:`transform_memo`).
_transform_memos: dict[str, dict] | None = None

#: Single-file components: Vue, Svelte and Astro files, and MDX documents,
#: script inside markup that no profile parses. Listed, but only for a caller
#: that asks for them by suffix, so no other scan sees them.
COMPONENT_SUFFIXES = frozenset({".vue", ".svelte", ".astro", ".mdx"})
#: HTML pages, whose inline ``<script>`` can construct a class no parse here
#: reads. ``.html`` is in :func:`all_suffixes` already, for Play templates;
#: ``.htm`` is listed only for a caller that asks for it, as above.
PAGE_SUFFIXES = frozenset({".html", ".htm"})
#: Ruby under a suffix neither the ruby nor the erb language claims: views
#: (``.jbuilder``, ``.jb``, ``.builder``, ``.rabl``, ``.arb``, ``.axlsx``,
#: ``.prawn`` and ``.ruby`` are Ruby; ``.haml``, ``.slim`` and ``.rhtml`` hold it inside a
#: template) and project files (``config.ru``, a ``.gemspec``, ``.podspec`` or
#: Appraisal ``.gemfile``, a ``.thor``, ``.rbw`` or Capistrano ``.cap`` script)
#: and type signatures (Sorbet ``.rbi``, RBS ``.rbs``). Listed only for a
#: caller that asks for them by suffix, as above: the Ruby key-constant checks.
RUBY_SUFFIXES = frozenset(
    {
        ".jbuilder", ".jb", ".builder", ".rabl", ".arb", ".axlsx", ".prawn",
        ".haml", ".slim", ".rhtml",
        ".gemspec", ".podspec", ".gemfile", ".ru", ".thor", ".rbw", ".cap",
        ".rbi", ".rbs",
        # Rails' `.ruby` template handler: a view that is plain Ruby.
        ".ruby",
    }
)
#: Files with no suffix at all: a ``Rakefile``, a ``Gemfile``, a script under
#: ``bin/``, and also every ``Makefile`` and ``LICENSE``. Listed only for a
#: caller that asks, as above, which judges each by its name or first line.
NO_SUFFIX = frozenset({""})
#: VB and F# project files, a program a C# project is built into when one
#: references it, and the items projects share. Listed only for a caller that asks, as above.
PROJECT_SUFFIXES = frozenset({".vbproj", ".fsproj", ".projitems"})
#: .NET resource files, whose build generates a type named after the file.
#: Listed only for a caller that asks, as above.
RESOURCE_SUFFIXES = frozenset({".resx"})


@contextmanager
def run_scope() -> Iterator[None]:
    """Reuse one listing per checkout until the outermost scope exits."""
    global _listings, _roots, _tops, _links, _memos
    if _listings is not None:
        yield
        return
    _listings, _roots, _tops, _links, _memos = {}, {}, {}, {}, {}
    try:
        yield
    finally:
        _listings, _roots, _tops, _links, _memos = None, None, None, None, None


def run_memo(name: str) -> dict | None:
    """A dictionary that lives as long as the outermost :func:`run_scope`,
    one per ``name``; ``None`` outside a scope, where the caller computes
    afresh. File contents change mid-flag, so whatever is kept in it must be
    checked against the text it was derived from before it is reused."""
    if _memos is None:
        return None
    return _memos.setdefault(name, {})


@contextmanager
def forgetting() -> Iterator[None]:
    """Scope :func:`forget` to one transform: when it ends the files are
    back on disk (the transform's undo, or the commit's branch switch), so
    every listing holds them again."""
    global _forgotten, _transform_memos
    saved, saved_memos = _forgotten, _transform_memos
    _forgotten = set(saved or ())
    _transform_memos = {}
    try:
        yield
    finally:
        _forgotten, _transform_memos = saved, saved_memos


def transform_memo(name: str) -> dict | None:
    """A dictionary for what depends on which files EXIST: it lasts as long as
    the innermost :func:`forgetting` scope (one transform), is emptied when
    that scope forgets a file, and outside one is :func:`run_memo`'s. The run
    removes files only through :func:`forget` and adds none, so an answer
    kept here is the one the files on disk would give."""
    if _transform_memos is None:
        return run_memo(name)
    return _transform_memos.setdefault(name, {})


def within_transform(name: str) -> dict | None:
    """:func:`transform_memo` inside a :func:`forgetting` scope, ``None``
    outside one: for what also depends on configs. Nobody edits those while a
    transform runs, but they may differ by the next flag of the run."""
    return None if _transform_memos is None else transform_memo(name)


def forget(paths: Iterable[str]) -> None:
    """Leave the files at ``paths`` out of every listing until the enclosing
    :func:`forgetting` scope ends: the transform deleted them, and a scan
    that met a listed file it cannot read would refuse over it.

    Outside a scope there is nothing to forget: a listing taken there is
    fresh, and git does not list a file that is gone from disk."""
    if _forgotten is not None:
        _forgotten.update(str(Path(p).resolve()) for p in paths)
    if _transform_memos is not None:
        _transform_memos.clear()


def remember(paths: Iterable[str]) -> None:
    """List the files at ``paths`` again: the transform put back what it had
    deleted, and may run a second time in the same :func:`forgetting` scope."""
    if _forgotten is not None:
        _forgotten.difference_update(str(Path(p).resolve()) for p in paths)
    if _transform_memos is not None:
        _transform_memos.clear()


#: ``(listing, forgotten, filtered)`` for each listing :func:`_present` has
#: filtered, so a caller keying its work on the listing's identity sees one
#: object for as long as the set of forgotten files stays the same.
_filtered: dict[int, tuple[tuple[SourceFile, ...], frozenset[str], tuple[SourceFile, ...]]] = {}


def _present(listing: tuple[SourceFile, ...]) -> tuple[SourceFile, ...]:
    if not _forgotten:
        return listing
    forgotten = frozenset(_forgotten)
    cached = _filtered.get(id(listing))
    if cached is not None and cached[0] is listing and cached[1] == forgotten:  # identity: cache keyed by the listing object
        return cached[2]
    kept = tuple(f for f in listing if f.resolved not in forgotten)
    _filtered.clear()
    _filtered[id(listing)] = (listing, forgotten, kept)
    return kept


def all_suffixes() -> frozenset[str]:
    """Every suffix the listing keeps: each language's, the guests' included.

    The cross-file resolution's language table (which holds the guests) plus
    every extension the tool knows. By last suffix, as a walk compares
    ``Path.suffix``: ``x.scala.html`` is kept as ``.html``, and the caller
    filters the full extension after.
    """
    from flag_cleanup import cross_file_keys
    from flag_cleanup.cross_file_jvm_guest import walk_suffixes
    from flag_cleanup.piranha_runner import KNOWN_EXTENSIONS

    cross_file_keys._extensions("")  # populate the language table unless already set
    suffixes = set(KNOWN_EXTENSIONS)
    for extensions in cross_file_keys._EXTENSIONS_BY_LANGUAGE.values():
        suffixes |= walk_suffixes(extensions)
    return frozenset(suffixes)


def toplevel(directory: str) -> str | None:
    """The root of the checkout holding ``directory``, an absolute path that
    exists, or ``None`` outside one: git's own answer, asked once per run.

    ``None`` too when git could not answer. That is not remembered: one
    failed call must not make the rest of the run look for other readers of a
    declaration in ``directory`` alone."""
    if _tops is not None and directory in _tops:
        return _tops[directory]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=directory,
            capture_output=True,
            text=True,
            # For the one message read below, whatever the job's language is.
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError:
        return None
    top = result.stdout.strip() or None if result.returncode == 0 else None
    outside = result.returncode == 128 and "not a git repository" in result.stderr
    if _tops is not None and (top is not None or outside):
        _tops[directory] = top
        if top is not None:
            _tops[top] = top
    return top


def checkout_root(repo_dir: str) -> str:
    """:func:`piranha_runner.checkout_root`, asked of git once per run."""
    from flag_cleanup import piranha_runner

    if _roots is None:
        return piranha_runner.checkout_root(repo_dir)
    root = _roots.get(repo_dir)
    if root is None:
        root = piranha_runner.checkout_root(repo_dir)
        # ``repo_dir`` itself is also the answer when git could not say.
        if root != repo_dir or _answered(repo_dir):
            _roots[repo_dir] = root
    return root


def _answered(directory: str) -> bool:
    """Whether git has said in this run which checkout holds ``directory``, if any."""
    return _tops is not None and os.path.realpath(directory) in _tops


def files(
    repo_dir: str,
    suffixes: Iterable[str] | None = None,
    *,
    with_ignored: bool = False,
) -> list[SourceFile]:
    """The source files of ``repo_dir``'s whole checkout, sorted by path.

    ``suffixes`` narrows it by last suffix; ``None`` keeps every one in
    :func:`all_suffixes`. :data:`COMPONENT_SUFFIXES` are listed only when
    asked for, :data:`PAGE_SUFFIXES`, :data:`RUBY_SUFFIXES`, :data:`NO_SUFFIX` and
    :data:`PROJECT_SUFFIXES` and :data:`RESOURCE_SUFFIXES` likewise, and asking for any other raises
    ``ValueError``, since the listing cannot hold it. Ignored files are left
    out unless ``with_ignored`` -- see the module docstring for which callers
    need them.
    """
    root = checkout_root(repo_dir)
    listing = _listings.get(root) if _listings is not None else None
    if listing is None:
        listing = _list(root)
        if _listings is not None:
            _listings[root] = listing
    known = _listed_suffixes()
    wanted = all_suffixes() if suffixes is None else frozenset(suffixes)
    if not wanted <= known:
        raise ValueError(f"not in the source listing: {sorted(wanted - known)}")
    return [
        f
        for f in _present(listing)
        if f.path.suffix in wanted and (with_ignored or not f.ignored)
    ]


def _listed_suffixes() -> frozenset[str]:
    """Every suffix the listing holds, the ones listed only on request included."""
    return all_suffixes() | COMPONENT_SUFFIXES | PAGE_SUFFIXES | RUBY_SUFFIXES | NO_SUFFIX | PROJECT_SUFFIXES | RESOURCE_SUFFIXES


def run_listing(repo_dir: str) -> tuple[SourceFile, ...] | None:
    """The run's whole listing of ``repo_dir``'s checkout, every suffix and
    ignored files included, inside :func:`run_scope`; None outside one.

    The same object for the whole run and a new one for the next, so a
    caller can key what it works out from the listing on its identity. A
    transform that deletes a file (:func:`forget`) gets another object until
    it ends, without the file.
    """
    if _listings is None:
        return None
    root = checkout_root(repo_dir)
    listing = _listings.get(root)
    if listing is None:
        listing = _listings[root] = _list(root)
    return _present(listing)


def _list(root: str) -> tuple[SourceFile, ...]:
    from flag_cleanup.piranha_runner import _SKIP_DIRS, _is_go_vendor_tree, source_files

    suffixes = _listed_suffixes()
    base = Path(root)
    resolved_base = base.resolve()
    try:
        staged, others, ignored = _listed(root)
    except (OSError, subprocess.CalledProcessError):
        return tuple(_walked(source_files(base, suffixes, _SKIP_DIRS), base, resolved_base))

    # `True` for an ignored entry. A directory -- a submodule's gitlink, an
    # unregistered repository (`dir/`), or a wholly ignored one -- is walked.
    entries: dict[str, bool] = {}
    directories: dict[str, bool] = {}
    for entry in staged:
        meta, _, rel = entry.partition("\t")
        (directories if meta.startswith("160000 ") else entries)[rel] = False
    for rel in others:
        (directories if rel.endswith("/") else entries)[rel.rstrip("/")] = False
    for rel in ignored:
        target = directories if rel.endswith("/") else entries
        target.setdefault(rel.rstrip("/"), True)

    vendor: dict[Path, bool] = {}

    def pruned(rel: Path) -> bool:
        """Whether a walk would have skipped ``rel``, a directory below the root.

        The root itself is never a candidate: a walk only prunes what it
        finds inside the directory it starts from.
        """
        if not rel.parts:
            return False
        if any(part in _SKIP_DIRS for part in rel.parts):
            return True
        for parent in (rel, *rel.parents[:-1]):
            if parent not in vendor:
                vendor[parent] = _is_go_vendor_tree(base / parent)
            if vendor[parent]:
                return True
        return False

    found: dict[Path, SourceFile] = {}
    for rel, is_ignored in entries.items():
        relative = Path(rel)
        if relative.suffix not in suffixes or pruned(relative.parent):
            continue
        path = base / relative
        try:
            mode = os.lstat(path).st_mode
        except OSError:
            continue  # tracked, but no longer on disk
        if stat.S_ISREG(mode):
            # Nothing git lists sits below a symlink, so only the file itself
            # can be one, and a plain file needs no resolving.
            found[path] = SourceFile(path, str(resolved_base / relative), is_ignored)
        elif stat.S_ISLNK(mode) and not path.is_dir() and (resolved := _resolved(path)) is not None:
            found[path] = SourceFile(path, resolved, is_ignored)
    for rel, is_ignored in directories.items():
        relative = Path(rel)
        if pruned(relative):
            continue
        walked = source_files(base / relative, suffixes, _SKIP_DIRS)
        for source in _walked(walked, base, resolved_base, is_ignored):
            # A file git listed on its own -- tracked inside an ignored
            # directory -- keeps what git said about it.
            found.setdefault(source.path, source)
    return tuple(found[path] for path in sorted(found))


def symlinks(repo_dir: str) -> tuple[Path, ...]:
    """Every symlink in ``repo_dir``'s checkout, a directory's included.

    :func:`files` keeps only source suffixes and never follows a symlinked
    directory, so a link to a directory (``lnk -> flags``) is listed only
    here: tracked ones by their index mode, untracked ones by what they are
    on disk, ignored ones included (a link a setup script creates and
    ignores). A directory git names whole -- a wholly ignored one, a
    submodule, an unregistered nested repository -- is walked for links, as
    :func:`files` walks it for source, since a link a setup script makes
    INSIDE an ignored directory is otherwise never seen. The walk skips what
    :func:`files` skips and follows no link. Outside a git checkout there
    are none.
    """
    from flag_cleanup.piranha_runner import _SKIP_DIRS

    root = checkout_root(repo_dir)
    cached = _links.get(root) if _links is not None else None
    if cached is not None:
        return cached
    base = Path(root)
    try:
        staged, others, ignored = _listed(root)
    except (OSError, subprocess.CalledProcessError):
        return ()
    found: list[str] = []
    directories: list[str] = []
    for meta, _, rel in (e.partition("\t") for e in staged):
        if meta.startswith("120000 "):
            found.append(rel)
        elif meta.startswith("160000 "):
            directories.append(rel)
    for rel in (*others, *ignored):
        if (base / rel.rstrip("/")).is_symlink():
            found.append(rel)
        elif rel.endswith("/"):
            directories.append(rel)
    for rel in directories:
        if not any(part in _SKIP_DIRS for part in Path(rel).parts):
            found += [str(link.relative_to(base)) for link in _links_below(base / rel.rstrip("/"), _SKIP_DIRS)]
    links = tuple(
        base / rel.rstrip("/")
        for rel in sorted(set(found))
        if not any(part in _SKIP_DIRS for part in Path(rel).parts)
    )
    if _links is not None:
        _links[root] = links
    return links


def _links_below(directory: Path, skip_dirs: frozenset[str]) -> list[Path]:
    """Every symlink under ``directory``, ``skip_dirs`` pruned, none followed.

    ``os.scandir`` rather than ``os.walk``: its entries already know whether
    they are links, so only the directories cost a call.
    """
    found: list[Path] = []
    pending = [directory]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        found.append(Path(entry.path))
                    elif entry.is_dir(follow_symlinks=False) and entry.name not in skip_dirs:
                        pending.append(Path(entry.path))
        except OSError:
            continue
    return found


def _listed(root: str) -> tuple[list[str], list[str], list[str]]:
    """What git lists below ``root``: the index's entries (``mode object stage``,
    a tab, the path), the untracked files, and what it ignores, a directory
    ignored whole as one entry.

    The first two come from ONE call, told apart by ``-t``'s tag: ``?`` is an
    untracked path, every other tag an entry of the index.
    """
    if _answered(root) and toplevel(os.path.realpath(root)) is None:
        raise FileNotFoundError(f"not a git checkout: {root}")  # git said so earlier in this run
    staged: list[str] = []
    others: list[str] = []
    for entry in _ls_files(root, "-t", "--cached", "--stage", "--others", "--exclude-standard"):
        tag, _, rest = entry.partition(" ")
        (others if tag == "?" else staged).append(rest)
    return staged, others, _ls_files(root, "--others", "--ignored", "--exclude-standard", "--directory")


def _ls_files(root: str, *args: str) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", *args],
        cwd=root,
        capture_output=True,
        check=True,
    )
    return [os.fsdecode(entry) for entry in result.stdout.split(b"\0") if entry]


def _walked(
    paths: Iterable[Path], base: Path, resolved_base: Path, ignored: bool = False
) -> list[SourceFile]:
    """``paths`` from a walk of ``base``, resolved.

    A walk never follows a symlinked directory, so only a file that is itself
    a link needs resolving through the filesystem; any other is ``base``'s
    resolution plus the rest of its path. Spliced as strings, because
    ``Path.relative_to`` cost most of a large checkout's listing.
    """
    prefix, resolved_prefix = str(base), str(resolved_base)
    found: list[SourceFile] = []
    for path in paths:
        text = str(path)
        if path.is_symlink() or not text.startswith(prefix):
            resolved = _resolved(path)
            if resolved is None:
                continue
        else:
            resolved = resolved_prefix + text[len(prefix):]
        found.append(SourceFile(path, resolved, ignored))
    return found


def _resolved(path: Path) -> str | None:
    """``path`` resolved, or None for a symlink that loops: it names no file,
    so nothing can read it, and resolving it raises."""
    try:
        return str(path.resolve())
    except (RuntimeError, OSError):
        return None
