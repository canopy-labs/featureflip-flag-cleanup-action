"""Flag keys hoisted to a constant in ANOTHER file.

The seed rules anchor on the key, and the key-const rules resolve a hoisted
name only inside the file that declares it. A reader that imports the
constant from elsewhere names no key at all, so no rule reaches it, and the
declaring file's delete guard cannot see it either.

This module answers, per flag, three questions the engine cannot: which
declarations hold the key, which other files mention their names, and for
each such file whether every mention is a read the reader rules will remove.
It edits nothing. The runner turns its answer into a third engine invocation
for the proven readers and into Gate 2's verdict on the declaring files.

The shared loop lives here once. What differs per language -- what counts as
an exported constant, how an import or package makes a name visible, which
call shapes are reads -- lives in a small profile, and a profile never
decides whether a declaration may be deleted. That decision is this module's,
and it is the same everywhere: only when every mention in the repository that
can reach the declaration is a proven read. Which mentions can reach it is the
profiles' question -- the declaring language's, or, for a file in another
language that can name its constants, that language's own: Java and Kotlin
judge each other, and Groovy and Scala, which this tool never transforms, are
judged by a profile that proves nothing and only refuses; so are Razor, XAML,
VB and F# for C#. A file in any other language is never asked.
"""

from __future__ import annotations

import hashlib
import logging
import re
import stat
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from tree_sitter import Node

    from flag_cleanup.source_index import SourceFile

NAME_NOT_UNIQUE = "name-not-unique"
IMPORT_UNRESOLVED = "import-unresolved"
NOT_A_READ = "not-a-read"
REBOUND = "rebound"
#: An import of the key constant through a re-export whose target file is
#: gitignored and absent from the checkout: a generated barrel that has not been
#: generated. Nothing can be proven through it until it exists.
GENERATED_BARREL = "generated-barrel"
#: A script takes the whole of a module the run cannot place (an alias no
#: config of the checkout spells, a name built at run time), which may be the
#: file declaring the key.
UNKNOWN_MODULE = "unknown-module"
OTHER_LANGUAGE = "other-language"
UNSUPPORTED_FORM = "unsupported-form"
#: A PHP file spells the name and declares one built at run time
#: (``define($name, 1)``, ``class_alias(A::class, $name)``), which may be it.
COMPUTED_NAME = "computed-name"
#: A PHP file spells the name and does not parse whole, so it may declare it.
UNPARSED_FILE = "unparsed-file"
#: A proven reader left unfolded because a declaration it reads is kept by
#: another refusal (:attr:`Profile.readers_need_deletable`). Its own form is
#: fine; the refusal that keeps the declaration is listed beside it.
DECLARATION_KEPT = "declaration-kept"
#: A read the profile proves, in a file a refusal keeps from folding anything
#: (:attr:`Profile.held_reads`): the read stays as it is, unfolded.
HELD_READ = "held-read"

#: The one row standing for every plain ``X::class`` of a class that holds a
#: key constant (:func:`listed`), at the constant's own declaration.
CLASS_NAMED = "class-named"

#: PHP: a route middleware that names the flag and stays, by whatever it names
#: it (:mod:`flag_cleanup.php_route_gates`). Reported apart from the constants.
ROUTE_GATE = "route-gate"
#: PHP: a mention of that middleware which may ask for the flag, and so kept
#: the flag's feature class.
ROUTE_GATE_UNREAD = "route-gate-unread"

#: What a declaration is. A constant can be deleted once every mention of it is
#: a proven read; an enum entry never is (see :func:`enum_findings`).
CONSTANT = "constant"
ENUM_ENTRY = "enum-entry"
#: A class whose feature NAME is the key (a Laravel Pennant class-based
#: feature), read as ``Owner::class``. Its ``name`` is the class's short name
#: as written and its ``owner`` that name lowercased. Like a constant, it goes
#: once every mention in the repository is a proven read, but the profile's
#: runner deletes its whole file rather than an engine rule deleting a line.
FEATURE_CLASS = "feature-class"
#: A module's DEFAULT export holding the key (TypeScript/JavaScript). An
#: importer binds it under a name of its own, so the declaration's ``name`` is
#: never spelled by a reader: each reader's local name is the member of its
#: read. Never removable, and found through :attr:`Profile.default_importers`
#: rather than by spelling its name.
DEFAULT_EXPORT = "default-export"
#: The kinds a declaring file can lose once every mention is a proven read.
REMOVABLE = frozenset({CONSTANT, FEATURE_CLASS})

#: An enum entry holds the key, but its accessor cannot be proven to return it.
ENUM_UNPROVEN = "enum-unproven"
#: A use of the whole enum (iteration, a name lookup, a class literal) that can
#: reach an entry without spelling it. Reported, never a reason to refuse.
ENUM_DYNAMIC = "enum-dynamic"
#: Code of this repository writes the REMOVED value for the entry, into a map
#: an accessor may read it from: its reads are not the flag's value alone.
ENTRY_WRITTEN = "entry-written"
#: Not a refusal: an entry whose every read was folded, left in place.
KEPT = "kept"
#: Not a refusal either: an entry some refusal names, reported at its own
#: declaration. It stays, and so do the reads the refusals list.
LEFT = "left"
#: Like ``left``, for an entry whose only refusals are ``name-not-unique``:
#: another declaration can stand in for it, so no read through it was judged
#: and none is listed.
LEFT_COMPETING = "left-competing"
#: A test's provider override of a removed flag, carried with the enum findings.
TEST_OVERRIDE = "test-override"
#: The same, dropped by the run: it set the kept value and nothing reads it.
TEST_OVERRIDE_DROPPED = "test-override-dropped"


@dataclass(frozen=True)
class KeyDeclaration:
    path: str
    name: str
    owner: str | None
    module: str
    #: The name of the Kotlin companion object holding the constant
    #: (``Companion`` when it has none of its own), whose class is ``owner``.
    #: A member import has to spell it; ``Owner.NAME`` does not.
    companion: str | None = None
    kind: str = CONSTANT
    #: For an enum entry, every accessor spelling proven to return the key:
    #: ``"key()"`` for a method, ``"key"`` for a field or Kotlin property, and
    #: ``""`` for a TypeScript member, which is the key itself.
    accessors: frozenset[str] = frozenset()
    #: How an enum entry is written in its own language, for reports, when
    #: ``Owner.NAME`` would not be: a PHP owner is stored lowercased (class
    #: names fold case there), and PHP spells a case ``Owner::NAME``. Empty
    #: for every other language.
    entry_text: str = ""
    #: Declared in third-party code the run never rewrites (PHP's Composer
    #: ``vendor/``). Its reads still fold, but the pull request never lists it
    #: as safe to delete: it is not the reviewer's code.
    third_party: bool = False
    #: A read in the declaring file itself is judged and folded like any other
    #: (Python's plain class: ``Flags.X`` is the key whichever file spells it).
    #: Every other kind is read from other files only; its own file is the
    #: in-file check's business.
    same_file_reads: bool = False
    #: A constant holding the key in a constructed object rather than as its
    #: value (TypeScript's ``new Feature("key", false)``): only a configured
    #: accessor reads it, never an SDK call, which takes the key itself.
    holder: bool = False
    #: The key the declaration holds, as the code spells it (TypeScript only):
    #: a reader spelling it as a property (``flags.IS_X``) or a destructured
    #: name may read the key off a flag map, which no rule rewrites. Not part
    #: of a declaration's identity: every declaration of a run holds one key.
    key: str = field(default="", compare=False)
    #: Only code inside certain classes can read it, which
    #: :attr:`Profile.enclosed_readers` finds (PHP's private constant of a trait).
    enclosed: bool = field(default=False, compare=False)
    #: The owner is a class or an object a file can rewrite at run time
    #: (`static readonly` is TypeScript only): an escape that is not provably
    #: read-only voids every read of the entry.
    mutable_owner: bool = field(default=False, compare=False)
    #: A Java or Kotlin enum entry whose key an accessor taking the entry WHOLE
    #: (`isFeatureEnabled(Flags.X)`) can be trusted to read: the key is its
    #: first constructor argument, or the argument of a property named `key`
    #: or `flagName`. Whether the accessor takes the enum is asked per read.
    whole_key: bool = field(default=False, compare=False)

    @property
    def entry(self) -> str:
        """``Owner.NAME`` for an enum entry, the name a finding is reported under."""
        if self.kind != ENUM_ENTRY:
            return ""
        return self.entry_text or f"{self.owner}.{self.name}"


#: The property names that make an enum entry's key readable WHOLE even when
#: it is not the first constructor argument (:attr:`KeyDeclaration.whole_key`).
WHOLE_KEY_PROPERTIES = frozenset({"key", "flagName"})


@dataclass(frozen=True)
class KeyReference:
    path: str
    owner: str | None
    member: str
    #: The accessor spelling used at an enum read (``"key()"``, ``"key"``), or
    #: ``""``. Part of what a reader rule has to match.
    accessor: str = ""
    #: The enum entry the read was proven against; None for a constant.
    declaration: KeyDeclaration | None = None
    #: A Dart read through a generated riverpod family provider
    #: (``ref.watch(provider(Owner.X))``): the provider's name, which the
    #: reader rule matches as the callee inside the ``watch``/``read`` call.
    provider: str = ""
    #: The library declaring that provider, whose import the fold may strand.
    provider_library: str = ""


@dataclass(frozen=True)
class Refusal:
    path: str
    line: int
    reason: str
    text: str
    #: ``Owner.NAME`` when the refusal is about an enum entry. Reported apart
    #: from constant refusals, whose wording ("the declaration is kept") is
    #: false for an entry, which is always kept.
    entry: str = ""
    #: An escape of an entry's owner that provably only reads it (an
    #: enumeration, a spread into a new object, ``typeof``): it names the use
    #: and voids nothing. Every other escape of a mutable owner may rewrite
    #: the entry, and voids its reads (:attr:`KeyDeclaration.mutable_owner`).
    #: Likewise a Dart doc comment linking to an enum entry, which stays, and
    #: a constant's module in a package that may be published, which keeps the
    #: declaration and changes nothing the checkout reads.
    harmless: bool = field(default=False, compare=False)
    #: TypeScript/JavaScript: an escape of an ``enum`` that says nothing of a
    #: write (a load of a file whose name only the run knows). It voids the
    #: entry's reads only when some file shows a write of the entry
    #: (:attr:`Profile.enum_written`).
    unread: bool = field(default=False, compare=False)
    #: C#: the key's text, when the mention is the key of a call DESCRIBED to a
    #: mock (``Setup(x => x.IsEnabled(Keys.X))``), an expression tree no reader
    #: rule folds. The test-double pass resolves the line by this text.
    described: str = field(default="", compare=False)
    #: The byte span of the node refused, when one was: what a judged take
    #: is matched by (:attr:`Profile.enum_relays`), never the line.
    span: tuple[int, int] = field(default=(-1, -1), compare=False)
    #: PHP: the file declaring the constant whose class is only named here
    #: (``X::class``, outside any call that could read a constant by name).
    #: Judged like any refusal, and counted rather than listed (:func:`listed`).
    names_class_of: str = ""

    @property
    def weight(self) -> int:
        """How much an escape says against the entry: of two on one line, the
        heavier is kept."""
        return 0 if self.harmless else 1 if self.unread else 2


@dataclass(frozen=True)
class Resolution:
    readers: dict[str, tuple[KeyReference, ...]]
    refusals: tuple[Refusal, ...]
    deletable: frozenset[str]
    #: The unique declarations the readers were proven against, kept so the
    #: rewritten readers can be checked against the same proof afterwards.
    declarations: tuple[KeyDeclaration, ...] = ()
    #: Declaring files some refusal stops from losing a declaration. The
    #: in-file gate cannot see why (a mention elsewhere it does not recognise
    #: as one -- a subclass reading the constant bare, say), so the runner
    #: withholds the const rules from each of these whatever that gate says.
    #: Every refusal is against a declaration in one of them, which is what
    #: makes "kept, because of this line" true of every refusal reported.
    blocked: frozenset[str] = frozenset()
    #: ``enum-dynamic`` findings. They never drop a reader: a dynamic use is
    #: about the whole enum, not this entry.
    notes: tuple[Refusal, ...] = ()
    #: Every enum entry the key files declare, the voided and duplicated ones
    #: included: each is reported at its own declaration (see
    #: :func:`enum_findings`), whatever happened to its reads.
    entries: tuple[KeyDeclaration, ...] = ()
    #: :attr:`Profile.readers_need_deletable` of the profile that resolved
    #: this, so :func:`report_uncovered` applies it to what it blocks.
    readers_need_deletable: bool = False
    #: Constant findings of :attr:`Profile.entry_findings` in a declaring
    #: file no other file names a constant of, and that only stop other files
    #: trusting its value (:attr:`Profile.home_constant_names`). They keep
    #: nothing: with no reader elsewhere the file is the in-file gate's alone,
    #: folded exactly as it would be with no cross-file pass. The runner reports them only where that gate withholds
    #: the file, as the reason it stays.
    home_findings: tuple[Refusal, ...] = ()
    #: Declaring files kept (in :attr:`blocked`) whose readers still fold,
    #: under :attr:`Profile.constant_writes`: every reason the declaration is
    #: kept is a mention spelling its name, and no file writes it. The runner
    #: folds the declaring file's own reads too, keeping the declaration.
    kept_reads_fold: frozenset[str] = frozenset()
    #: Readers proven although they mention a kept declaration beside the read,
    #: inside a branch the fold keeps (:attr:`Profile.reads_beside_mentions`).
    #: Their mentions stay, so :func:`still_mentions` asks only about reads.
    kept_mentions: frozenset[str] = frozenset()
    #: Readers proven although they also use an enum entry in a way that is no
    #: read (:attr:`Profile.reads_beside_entries`). Those uses stay.
    beside_entries: frozenset[str] = frozenset()
    #: Whether the only thing keeping a declaration is a setter no pass can
    #: decide (:attr:`Profile.reads_beside_setters`): every refusal is in such
    #: a file and every kept declaration is named there. The reads fold and the
    #: setters that were proven go, since nothing kept reads the value.
    kept_by_setters: bool = False
    #: :data:`HELD_READ` rows: each read of a declaration that this run leaves
    #: unfolded because a refusal in its file (or its file being outside the
    #: run) keeps the file from folding. Only a profile with
    #: :attr:`Profile.held_reads` names those in a refused file. A run that
    #: changes nothing while one stands is refused, never "nothing matched".
    held_reads: tuple[Refusal, ...] = ()


#: ``(module, owner, name)`` -- what a reader's import or qualifier names.
QualifiedName = tuple[str, "str | None", str]


@dataclass(frozen=True)
class Profile:
    language_family: frozenset[str]
    declarations: Callable[[str, str, str], list[KeyDeclaration]]
    references: Callable[
        [str, str, tuple[KeyDeclaration, ...], frozenset[str], str],
        tuple[list[KeyReference], list[Refusal]],
    ]
    #: Every constant a file declares, as ``(module, owner, name)``, WHATEVER
    #: its value. ``declarations`` answers only for the key; this is how a
    #: second declaration of the same qualified name holding another value
    #: (one per build variant or source set, say) is seen at all. Over-reporting
    #: is safe: it only keeps a declaration and its reads.
    declared_names: Callable[[str, str], set[QualifiedName]]
    #: Every top-level type-like name a file declares, as ``(module, name)``:
    #: a class, interface, object, enum, record or type alias. A second
    #: ``Owner`` of the same qualified name can supply ``Owner.NAME`` through
    #: inheritance or an alias without ever spelling ``NAME``, so for an
    #: owner-bearing declaration the OWNER is what has to be unique.
    #:
    #: Either callable raises :class:`DeclarationsUnreadable` for a file whose
    #: parse has errors, where a declaration may sit in the part the parser
    #: could not read. A profile whose modules are its files (TS/JS) never
    #: needs to: no other file can declare a name in its module.
    declared_classifiers: Callable[[str, str], set[tuple[str, str]]]
    #: Languages outside the family whose files can still name this
    #: language's constants: the other JVM languages. A file in any other
    #: language cannot mention the declaration at all, whatever it spells, and
    #: is skipped. One of these is judged by its OWN profile: only a mention
    #: that profile would read or refuse is one.
    reaches: frozenset[str] = frozenset()
    #: Refusals about the enum entries a declaring file holds the key in and
    #: cannot prove (``enum-unproven``), or reads it cannot hand to the reader
    #: invocation (a read inside the declaring file, a nested enum). None for a
    #: language with no enum support.
    entry_findings: Callable[[str, str, str], list[Refusal]] | None = None
    #: ``(path, source, entries, repo_dir)``: the ``enum-dynamic`` notes for
    #: one file. None for a language with no enum support.
    enum_dynamic_uses: (
        Callable[[str, str, tuple[KeyDeclaration, ...], str], list[Refusal]] | None
    ) = None
    #: ``(path, source, entries, repo_dir)``: for a language whose enum is a
    #: value a file can hand on (TypeScript's), a refusal of every entry at
    #: each use of the enum's file or of the enum in ``path`` that the run
    #: cannot follow. Asked of every file of the family
    #: :attr:`enum_module_pattern` or an entry's or enum's name finds, and a
    #: profile with it has a file judged by ``references`` when it spells
    #: only an enum's name, not just an entry's.
    enum_escapes: (
        Callable[[str, str, tuple[KeyDeclaration, ...], str], list[Refusal]] | None
    ) = None
    #: ``(entries, repo_dir)``: what a file's text holds when it can name the
    #: file declaring one of ``entries``, however it spells the specifier.
    enum_module_pattern: (
        Callable[[tuple[KeyDeclaration, ...], str], re.Pattern[str]] | None
    ) = None
    #: ``(path, source, constants, repo_dir)``: for a language whose module or
    #: owner is a value a file can hand on or reflect over (Python's module,
    #: a PHP, Java or Kotlin class), ``(declaring file, refusal)`` at each
    #: place in ``path`` that reaches the file declaring one of ``constants``
    #: as a whole, where a constant can be read without its name being
    #: spelled. Each keeps every declaration of that file. Asked of every file
    #: of the family the scan finds, including one that spells no constant's
    #: name, which is never asked :attr:`references` about it, and of every
    #: file a :attr:`reaches` language's profile judges, through that
    #: profile's own hook (a Kotlin file reflecting over a Java owner). The
    #: declaring file is asked too, about its own constants as well: an owner
    #: reflecting over itself (``self::class`` in the owner,
    #: ``Keys.class.getFields()`` inside ``Keys``) spells none of them.
    constant_escapes: (
        Callable[[str, str, tuple[KeyDeclaration, ...], str], list[tuple[str, Refusal]]] | None
    ) = None
    #: ``(constants, repo_dir)``: what a file's text holds when it can reach
    #: the file declaring one of ``constants`` as a whole, however it spells
    #: the import. Set with :attr:`constant_escapes`.
    constant_module_pattern: (
        Callable[[tuple[KeyDeclaration, ...], str], re.Pattern[str]] | None
    ) = None
    #: Whether a file :attr:`constant_module_pattern` does not match can hold
    #: no escape either, so only the others are asked: most files a common
    #: constant name finds spell some other class's.
    escapes_match_module_pattern: bool = False
    #: ``(enclosed constants, repo_dir)``: every file that can read one, or None
    #: when that cannot be told. Any other file spelling the name means another,
    #: so no other is searched.
    enclosed_readers: Callable[[tuple[KeyDeclaration, ...], str], frozenset[str] | None] | None = None
    #: ``(default exports, repo_dir)``: what a file's text holds when it can
    #: import one of the :data:`DEFAULT_EXPORT` declarations, directly or
    #: through a barrel, without spelling any name of ours. Those files are
    #: read as readers.
    default_importers: (
        Callable[[tuple[KeyDeclaration, ...], str], re.Pattern[str]] | None
    ) = None
    #: Suffixes of files that can use an enum's file or a constant but that
    #: no profile reads as a whole (TypeScript's: Vue, Svelte and Astro
    #: components and MDX documents), from
    #: :data:`~flag_cleanup.source_index.COMPONENT_SUFFIXES`. Listed for the
    #: escape scan alone and never transformed. Such a file whose text names
    #: an enum, or that :attr:`enum_module_pattern` finds for the enum's
    #: file, refuses every entry of that enum, unread, wherever
    #: :attr:`enum_unparsed_match` counts the text, and wherever
    #: :attr:`enum_unparsed_escapes` finds an escape in the code it can read.
    #: One whose text spells a constant's name anywhere keeps that
    #: constant's declaration, ``unsupported-form`` at the first such line.
    enum_unparsed_suffixes: frozenset[str] = frozenset()
    #: ``(path, source, constants, repo_dir)``: for a language whose files
    #: under :attr:`enum_unparsed_suffixes` are not all its own (Ruby's
    #: suffix-less scripts, which may be shell), or can spell a constant's
    #: name without reaching it, the refusals such a file gives the
    #: constants. Unset, any spelling of a constant's name is one.
    unparsed_constant_mentions: (
        Callable[[str, str, tuple[KeyDeclaration, ...], str], list[Refusal]] | None
    ) = None
    #: ``(path, source, patterns)``: the offset of the first place in such a
    #: file where one of ``patterns`` can mean a use, or None. Unset, any
    #: match anywhere in its text is one.
    enum_unparsed_match: (
        Callable[[str, str, tuple[re.Pattern[str], ...]], int | None] | None
    ) = None
    #: ``(path, source, entries, repo_dir)``: the escapes in the parts of
    #: such a file that :attr:`enum_unparsed_match` leaves to it, a
    #: component's scripts, with a read of an entry counted as one: the file
    #: is never rewritten.
    enum_unparsed_escapes: (
        Callable[[str, str, tuple[KeyDeclaration, ...], str], list[Refusal]] | None
    ) = None
    #: Whether a proven read folds only when every declaration its file
    #: spells is deletable. For a language whose constants are not constant
    #: (Python's: any module can assign one), a refusal that keeps a
    #: declaration may be a write of another value, which a fold would
    #: replace with the declared one; telling such a write from a harmless
    #: mention would take a list of hazards. So any refusal keeping a
    #: declaration voids every reader that spells it, each listed as
    #: :data:`DECLARATION_KEPT` at its first mention, and a voided reader keeps
    #: every other declaration it spells, which can void more (see
    #: :func:`_void_readers_of_kept`). A constant finding of
    #: :attr:`entry_findings` (one with no ``entry``) keeps its file too,
    #: unless no other file spells a constant of that file (see
    #: :attr:`home_constant_names`).
    #: Off, a kept declaration leaves its proven reads folding.
    readers_need_deletable: bool = False
    #: :attr:`references` with the ``not-a-read`` mentions set aside, for a
    #: language whose constant cannot change (Go). Used for a reader whose
    #: only such mentions sit in a branch the fold keeps: the declaration is
    #: kept with them and the read beside them folds.
    reads_beside_mentions: (
        Callable[
            [str, str, tuple[KeyDeclaration, ...], frozenset[str], str],
            tuple[list[KeyReference], list[Refusal]],
        ]
        | None
    ) = None
    #: :attr:`references` with only the mentions inside a call to a declared
    #: test setter set aside (Go): a test that pins the key from a variable
    #: keeps its setter and the declaration, and the reads and proven setters
    #: beside it still fold.
    reads_beside_setters: (
        Callable[
            [str, str, tuple[KeyDeclaration, ...], frozenset[str], str],
            tuple[list[KeyReference], list[Refusal]],
        ]
        | None
    ) = None
    #: :attr:`references` of a file whose only refused mentions are uses of an
    #: enum entry that are no flag read, with those set aside (TypeScript's
    #: ``enum``): the entry stays whatever the file does, so its proven reads
    #: fold beside them. They stay refusals, and are listed.
    reads_beside_entries: (
        Callable[
            [str, str, tuple[KeyDeclaration, ...], frozenset[str], str],
            tuple[list[KeyReference], list[Refusal]],
        ]
        | None
    ) = None
    #: Whether a mention in a block the fold keeps must itself be one
    #: :attr:`reads_beside_mentions` sets aside (C#: only a mention whose value
    #: cannot reach a read). Unset, every mention there is set aside.
    judges_kept_mentions: bool = False
    #: ``(path, source, declarations, accessors, repo_dir)``: a
    #: :data:`HELD_READ` row at each read :attr:`references` proves in a file
    #: it also refuses, and so hands on no read of (C#). Unset, such a file's
    #: reads are not named, and a run that leaves them changes nothing
    #: without saying why.
    held_reads: (
        Callable[[str, str, tuple[KeyDeclaration, ...], frozenset[str], str], list[Refusal]] | None
    ) = None
    #: ``(repo_dir, names)``: for a profile with :attr:`readers_need_deletable`,
    #: which of the constant ``names`` some file of the checkout may write.
    #: A constant no file writes holds its key wherever it is read, so a
    #: declaration kept only by mentions that spell its name (a test seeding a
    #: store with it, say) no longer keeps the reads of it: they fold and the
    #: declaration stays. One kept for anything else (a competing declaration,
    #: the module reached whole, an unreadable file) still voids its readers.
    constant_writes: Callable[[str, set[str]], set[str]] | None = None
    #: Whether an escape (:attr:`enum_escapes`) can change what an entry's
    #: accessor returns, not only hand the enum on. Python's can (a write of a
    #: member's ``_value_``, the class replaced in its module), so no read of
    #: an escaped entry folds: every reader of one is voided like a reader of
    #: a kept declaration, each listed as :data:`DECLARATION_KEPT`. Off, an
    #: escape leaves only its own file (TypeScript's).
    escapes_void_readers: bool = False
    #: ``(path, source, entries)``: the entries a file shows a write of,
    #: through any object. Asked only for a :attr:`Refusal.unread` escape.
    enum_written: Callable[[str, str, tuple["KeyDeclaration", ...]], set[str]] | None = None
    #: Whether :attr:`enum_escapes` takes a ``relays`` list and fills it with
    #: ``(module, exported name, entries, path, line)`` for each export of an entry's
    #: owner again (a barrel's ``export { Flags } from``, ``export default
    #: Flags``). Each is then followed: the files that may import that
    #: module are judged as an enum's importers, under the exported name, and
    #: a mutable owner's reads fold only if every one of them only reads it.
    #: A reader refusal of :data:`IMPORT_UNRESOLVED` (a take through a
    #: specifier the run cannot follow) then voids a mutable owner's reads
    #: too: what such a file does with the owner is not judged. An empty
    #: exported name records no export but a take the scan judged itself:
    #: the last item is then the byte span of a node it judged, and a refusal
    #: of exactly that node (:attr:`Refusal.span`) for those entries voids
    #: nothing. Never a line: another use sharing it is not judged by that.
    enum_relays: bool = False
    #: ``(path, source, flag_key)``: for a profile with
    #: :attr:`readers_need_deletable`, the name of every constant holding the
    #: key in the file when nothing there can give one another value, so its
    #: :attr:`entry_findings` only stop other files trusting it; empty
    #: otherwise. A file no other file spells one of these in has those
    #: findings set aside as :attr:`Resolution.home_findings` instead of
    #: keeping the file.
    home_constant_names: Callable[[str, str, str], set[str]] | None = None
    #: ``(path, repo_dir)``: for a language whose module is a value a file
    #: can hand on whole (TypeScript's), a refusal at each use, anywhere,
    #: that hands the module declaring a constant at ``path`` on as an
    #: object. That object reaches the constant by a name no scan sees
    #: (``Object.values(K)``, ``K[name]``), so each keeps every constant the
    #: file declares. Its readers still fold. None for a language whose
    #: constants are reached only by name. Unlike :attr:`constant_escapes`,
    #: which judges one file at a time, this walks the checkout itself, so it
    #: can follow a module through others that re-export it (a TS barrel).
    module_escapes: Callable[[str, str], list[Refusal]] | None = None
    #: ``(sources by path, names)``: the other names a re-export hands those
    #: names on under (TypeScript's ``export { X as Y } from``), so a file that
    #: spells only ``Y`` is scanned too. None for a language with no rename.
    reexport_aliases: Callable[[dict[str, str], set[str]], set[str]] | None = None
    #: ``(source, classifier)``: the 1-based line declaring one of a file's
    #: :attr:`declared_classifiers`. None for a language whose first mention of
    #: the name is close enough.
    classifier_line: Callable[[str, tuple[str, str]], int | None] | None = None


class DeclarationsUnreadable(Exception):
    """A file's declarations cannot all be read, so it might declare anything.

    ``reason`` and ``line`` (1-based) say what stands in the way, for a
    language that knows; without a line the refusal is put at the first
    mention of the name."""

    def __init__(self, what: object = None, reason: str = UNSUPPORTED_FORM, line: int | None = None) -> None:
        super().__init__(what)
        self.reason = reason
        self.line = line


_PROFILES: dict[str, Profile] = {}

# Filled lazily from the runner's language table, so this module does not
# import the runner at import time (the runner imports this module).
_EXTENSIONS_BY_LANGUAGE: dict[str, tuple[str, ...]] = {}


logger = logging.getLogger(__name__)

#: Files already reported by :func:`note_incomplete_index` in this process.
_REPORTED_INCOMPLETE: set[str] = set()


def note_incomplete_index(path: str, language: str) -> None:
    """Say, once per file, that a type index could not see all of ``path``.

    The index is how a profile tells whether a type's members, a supertype or
    an implicit receiver can claim a constant's name. A file it cannot read or
    fully parse might declare such a member, so every read that question
    applies to is refused rather than proven, and the constant's declaration
    is kept. A Kotlin file that does parse, only not whole, narrows that to
    the reads it could affect: those whose supertypes it names or whose name
    it spells. Logged because nothing else would tell the reader why.
    """
    if path in _REPORTED_INCOMPLETE:
        return
    _REPORTED_INCOMPLETE.add(path)
    logger.info(
        "%s could not be read or fully parsed as %s, so a key constant read "
        "inside a type body or a receiver scope (a lambda, an extension, a "
        "subclass) that this file could affect is not resolved across files "
        "while it stays that way; those reads and their declarations are left "
        "in place",
        path,
        language,
    )


_Contribution = TypeVar("_Contribution")
_Index = TypeVar("_Index")


@dataclass(frozen=True)
class _Parsed(Generic[_Contribution]):
    stamp: tuple[int, int]
    digest: bytes
    contribution: _Contribution
    #: False when the parse had errors: the file might declare anything.
    complete: bool


#: ``{(index, checkout root): what it holds}`` inside :func:`steady_indexes`.
_STEADY: ContextVar[dict[tuple[int, str], object] | None] = ContextVar("steady_indexes", default=None)


@contextmanager
def steady_indexes(language: str) -> Iterator[None]:
    """A pass over the checkout that writes no file: each index is brought up
    to date once and then handed out as it is.

    Asking an index costs a ``stat`` of every file, and a pass over a common
    constant name asks for each of a thousand files. A block that rewrites
    anything must not be one of these: its later questions would be answered
    from the files as they were. PHP only, whose judges ask per file."""
    if language != "php" or _STEADY.get() is not None:
        yield
        return
    token = _STEADY.set({})
    try:
        yield
    finally:
        _STEADY.reset(token)


class CheckoutIndex(Generic[_Contribution, _Index]):
    """One language's index over the whole checkout, for a profile to consult.

    The Java, Kotlin and Groovy/Scala profiles each need one -- which types
    the checkout declares, what they inherit, which names stand for an
    object -- and each used to carry its own copy of the same walk, stamp,
    cache and fail-closed loop. What differs is two functions: ``parse``
    turns one file's text into its share of the index (and whether it parsed
    cleanly), ``combine`` folds the shares, in path order, into the index.

    A file is re-read only when its ``(mtime, size)`` moved, and re-parsed
    only when the text read back DIFFERS from what was parsed before. The
    post-flag restore rewrites every file a flag touched with the content it
    already had: a stamp alone calls that a change, and re-parsed the
    checkout's touched files for every flag of the run.

    A file that cannot be read, or whose parse has errors, makes the index
    incomplete, since it might declare anything; each is reported once (see
    :func:`note_incomplete_index`). ``combine`` is told both, and separately
    whether any file could not be READ: one that parsed with errors still
    contributes a share, from which a profile can narrow what it may declare.
    """

    def __init__(
        self,
        language: str,
        extensions: tuple[str, ...],
        parse: Callable[[str], tuple[_Contribution, bool]],
        combine: Callable[[list[tuple[str, _Contribution]], bool, bool], _Index],
        exclude: Callable[[Path], bool] | None = None,
        legacy_encodings: bool = False,
    ) -> None:
        self._language = language
        self._extensions = extensions
        self._parse = parse
        self._combine = combine
        #: Whether a file that is not UTF-8 is still a source file here (the
        #: C# compiler reads the system's code page). Otherwise it is
        #: unreadable, and may declare anything.
        self._legacy_encodings = legacy_encodings
        #: Files the index never reads, by resolved path: a language's
        #: third-party tree (PHP's Composer ``vendor/``) that cannot declare
        #: the checkout's own types and would dominate the cost.
        self._exclude = exclude
        self._files: dict[str, _Parsed[_Contribution]] = {}
        self._built: dict[str, tuple[tuple, _Index]] = {}

    def __call__(self, repo_dir: str) -> _Index:
        steady = _STEADY.get()
        if steady is None:
            return self._current(repo_dir)
        from flag_cleanup import source_index

        key = (id(self), source_index.checkout_root(repo_dir))
        if key not in steady:
            steady[key] = self._current(repo_dir)
        return steady[key]

    def _current(self, repo_dir: str) -> _Index:
        from flag_cleanup import source_index
        from flag_cleanup.cross_file_jvm_guest import walk_suffixes

        key: list[tuple[str, bytes | None]] = []
        shares: list[tuple[str, _Contribution]] = []
        incomplete = unreadable = False
        # Ignored files included: a type only generated code declares can still
        # be the path from a tracked reader to the owner.
        for source in source_index.files(
            repo_dir, walk_suffixes(self._extensions), with_ignored=True
        ):
            if not source.path.name.endswith(self._extensions):
                continue
            if self._exclude is not None and self._exclude(Path(source.resolved)):
                continue
            parsed = self._parsed(source)
            if parsed is None or not parsed.complete:
                incomplete = True
                note_incomplete_index(str(source.path), self._language)
            if parsed is None:
                unreadable = True
                key.append((source.resolved, None))
                continue
            key.append((source.resolved, parsed.digest))
            shares.append((source.resolved, parsed.contribution))
        root = source_index.checkout_root(repo_dir)
        built = self._built.get(root)
        if built is not None and built[0] == tuple(key):
            return built[1]
        index = self._combine(shares, incomplete, unreadable)
        self._built[root] = (tuple(key), index)
        return index

    def _parsed(self, source: SourceFile) -> _Parsed[_Contribution] | None:
        try:
            info = source.path.stat()
        except OSError:
            return None
        stamp = (info.st_mtime_ns, info.st_size)
        cached = self._files.get(source.resolved)
        if cached is not None and cached.stamp == stamp:
            return cached
        try:
            text = source.path.read_text(encoding="utf-8")
        except OSError:
            return None
        except UnicodeDecodeError:
            text = self._legacy_text(source.path)
            if text is None:
                return None
        digest = hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()
        if cached is not None and cached.digest == digest:
            cached = replace(cached, stamp=stamp)
        else:
            contribution, complete = self._parse(text)
            cached = _Parsed(stamp, digest, contribution, complete)
        self._files[source.resolved] = cached
        return cached


    def _legacy_text(self, path: Path) -> str | None:
        """A file that is not UTF-8, for a language that allows that.

        Single-byte encodings agree on ASCII, which is what names are spelled
        in, so ``latin-1`` reads them whatever the file's own encoding is. A
        NUL byte means UTF-16 or UTF-32, whose names it would hide.
        """
        if not self._legacy_encodings:
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        return None if b"\0" in data else data.decode("latin-1")


def walk(node: Node) -> Iterator[Node]:
    """``node`` and every named node below it."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.named_children)


def refusal(path: str, node: Node, reason: str, source: str, entry: str = "") -> Refusal:
    """A refusal of ``path`` at ``node``'s line, quoting that line."""
    line = node.start_point[0]
    lines = source.splitlines()
    return Refusal(
        path,
        line + 1,
        reason,
        lines[line].strip() if line < len(lines) else "",
        entry,
        span=(node.start_byte, node.end_byte),
    )


def register(language: str, profile: Profile) -> None:
    _PROFILES[language] = profile


def supported(language: str) -> bool:
    _load_profiles()
    return language in _PROFILES


def family(language: str) -> frozenset[str]:
    """The languages whose files ``language``'s constants are proven across.

    Just ``language`` for one without a profile, and for every profile but the
    TypeScript family's, whose members (``ts``, ``tsx``, ``js``) import each
    other's modules freely.
    """
    _load_profiles()
    profile = _PROFILES.get(language)
    return profile.language_family if profile is not None else frozenset({language})


def _load_profiles() -> None:
    # Imported for their registration side effect. Kept here rather than at
    # module top so a profile can import this module's dataclasses freely.
    from flag_cleanup import (  # noqa: F401
        cross_file_csharp,
        cross_file_dart,
        cross_file_dotnet_guest,
        cross_file_go,
        cross_file_java,
        cross_file_jvm_guest,
        cross_file_kotlin,
        cross_file_php,
        cross_file_php_guest,
        cross_file_python,
        cross_file_ruby,
        cross_file_swift,
        cross_file_ts,
    )


def _extensions(language: str) -> tuple[str, ...]:
    if not _EXTENSIONS_BY_LANGUAGE:
        from flag_cleanup.cross_file_jvm_guest import GUEST_EXTENSIONS
        from flag_cleanup.piranha_runner import _LANGUAGES

        _EXTENSIONS_BY_LANGUAGE.update(
            {name: spec.extensions for name, spec in _LANGUAGES.items()}
        )
        # Languages this tool never transforms but whose files can read a
        # constant it may delete, so the mention scan has to see them.
        _EXTENSIONS_BY_LANGUAGE.update(GUEST_EXTENSIONS)
        from flag_cleanup.cross_file_dotnet_guest import DOTNET_GUEST_EXTENSIONS

        # Razor, XAML, VB and F# can read a C# constant; MSBuild files hold
        # project-wide `<Using>` items. Both have to be in the listing.
        _EXTENSIONS_BY_LANGUAGE.update(DOTNET_GUEST_EXTENSIONS)
        from flag_cleanup.cross_file_php_guest import PHP_GUEST_EXTENSIONS

        # Twig, Latte and Smarty templates and Symfony configuration can
        # read a PHP constant.
        _EXTENSIONS_BY_LANGUAGE.update(PHP_GUEST_EXTENSIONS)
    return _EXTENSIONS_BY_LANGUAGE.get(language, ())


def mention_pattern(names: Iterable[str]) -> re.Pattern[str]:
    """A token match for any of ``names``, as wide as a mention scan needs.

    Only a letter, digit or underscore on either side makes a hit part of a
    longer identifier. A ``$`` does NOT: in Kotlin, Dart and Groovy
    ``"flag=$NAME"`` is a string template reading ``NAME``, and ``"$NAME$x"``
    reads it too, so ``$`` must not hide a hit on either side. The cost is a
    JavaScript identifier such as ``$NAME`` or ``NAME$`` counting as a mention
    of ``NAME``, and an over-counted mention only keeps a declaration. Every
    scan asking "could this file name the constant?" builds its pattern here.

    No names gives a pattern that never matches: an empty alternation would
    match everywhere.
    """
    alternatives = sorted(set(names))
    if not alternatives:
        return re.compile(r"(?!)")
    return re.compile(
        r"(?<![A-Za-z0-9_])(?:%s)(?![A-Za-z0-9_])" % "|".join(map(re.escape, alternatives))
    )


def default_importer_files(
    repo_dir: str, language: str, key_paths: Iterable[str], flag_key: str
) -> list[str]:
    """The files that can import the default export of one of ``key_paths``
    holding the key (:data:`DEFAULT_EXPORT`), which spell no name of ours."""
    _load_profiles()
    profile = _PROFILES.get(language)
    if profile is None or profile.default_importers is None:
        return []
    defaults: list[KeyDeclaration] = []
    for path in key_paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        defaults.extend(
            d
            for d in profile.declarations(str(Path(path).resolve()), source, flag_key)
            if d.kind == DEFAULT_EXPORT
        )
    if not defaults:
        return []
    return mention_files(
        repo_dir, [], exclude=key_paths, also=profile.default_importers(tuple(defaults), repo_dir)
    )


def key_token(flag_key: str) -> re.Pattern[str]:
    """``flag_key`` as a whole token in source text, as the residue scan reads it.

    Whether an enum entry's arguments HOLD the key: ``"old-checkout-v2"``
    is another flag's, while ``PREFIX + "old-checkout"`` or a template
    around the exact key still holds it (and is refused as unproven).
    """
    return re.compile(rf"(?<![\w.-]){re.escape(flag_key)}(?![\w.-])")


def with_aliases(repo_dir: str, language: str, names: set[str]) -> set[str]:
    """``names`` and every name a re-export hands them on under (see
    :attr:`Profile.reexport_aliases`), so a file that spells only the new name
    is scanned too. ``names`` itself for a language with no rename."""
    _load_profiles()
    profile = _PROFILES.get(language)
    if profile is None or profile.reexport_aliases is None or not names:
        return names
    known = set(names)
    texts: dict[str, str] = {}
    while True:
        for path in mention_files(repo_dir, known, exclude=()):
            if path in texts:
                continue
            try:
                texts[path] = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        fresh = profile.reexport_aliases(texts, known) - known
        if not fresh:
            return known
        known |= fresh


def mention_files(
    repo_dir: str,
    names: Iterable[str],
    exclude: Iterable[str],
    *,
    with_ignored: bool = False,
    also: re.Pattern[str] | None = None,
    extra_suffixes: frozenset[str] = frozenset(),
) -> list[str]:
    """Every source file (any language) that mentions one of ``names`` as a token.

    Or whose text ``also`` finds, when given: a file that can name a
    declaration's module without spelling the declaration.

    Searched across ``repo_dir``'s whole git checkout, not just ``repo_dir``:
    the configured directory can be narrower than the repository, and a reader
    outside it still reads the constant. Which files that is, and why ignored
    build output is left out unless ``with_ignored``, is
    :mod:`~flag_cleanup.source_index`'s answer. Every suffix it lists is
    scanned: a ``.html`` file with no profile is skipped by the caller, which
    is how ``x.scala.html`` is found at all. ``extra_suffixes`` adds ones the
    listing keeps only on request.
    """
    from flag_cleanup import source_index

    names = sorted(set(names))
    if not names and also is None:
        return []
    pattern = mention_pattern(names)
    folded = re.compile(pattern.pattern, re.IGNORECASE)
    excluded = {str(Path(p).resolve()) for p in exclude}
    found: list[str] = []
    suffixes = source_index.all_suffixes() | extra_suffixes if extra_suffixes else None
    for source in source_index.files(repo_dir, suffixes, with_ignored=with_ignored):
        if source.resolved in excluded:
            continue
        text = _searchable_text(source.path, names)
        if text is None:
            # Cannot tell whether it mentions a name, so it counts as a mention
            # and the caller refuses it rather than letting it vanish.
            found.append(source.resolved)
            continue
        spells = (folded if _case_insensitive(source.resolved) else pattern).search(text)
        if spells or (also is not None and also.search(text)):
            found.append(source.resolved)
    return found


def _searchable_text(path: Path, names: list[str]) -> str | None:
    """``path``'s text to search for ``names``, or ``None`` when it cannot be
    told whether it spells one. A file in a legacy encoding (a Latin-1 data
    fixture) spells an ASCII name as UTF-8 would. A wide encoding does not, and
    every other character of one is a NUL."""
    try:
        mode = path.stat().st_mode
    except OSError:
        mode = None
    if mode is not None and not stat.S_ISREG(mode):
        return ""  # a FIFO, socket or device: opening one may block, and it holds no source
    try:
        data = path.read_bytes()
    except OSError:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if b"\0" in data or not all(name.isascii() for name in names):
            return None
        return data.decode("utf-8", "replace")


def _case_insensitive(path: str) -> bool:
    """Whether ``path`` is in a language whose names ignore case: VB, and
    PHP for class and namespace names."""
    from flag_cleanup.cross_file_dotnet_guest import CASE_INSENSITIVE_SUFFIXES
    from flag_cleanup.cross_file_php import PHP_EXTENSIONS

    return path.lower().endswith(CASE_INSENSITIVE_SUFFIXES + PHP_EXTENSIONS)


def within(path: Path, scope: Path) -> bool:
    """Whether ``path`` is ``scope`` or lies under it (both already resolved)."""
    return path == scope or scope in path.parents


def _line_of(path: str, needle: str) -> tuple[int, str]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 1, ""
    # A case-insensitive language's declarations are recorded lowercased
    # (PHP's owners), so `keys` has to find `class Keys`.
    fold = _case_insensitive(path)
    wanted = needle.lower() if fold else needle
    for number, line in enumerate(lines, start=1):
        if wanted in (line.lower() if fold else line):
            return number, line.strip()
    return 1, ""


def _line_text(source: str, line: int) -> str:
    lines = source.split("\n")
    return lines[line - 1].strip() if line <= len(lines) else ""


#: ``(repo_dir, accessors)`` of the :func:`resolve` call in progress, for a
#: profile's :attr:`Profile.entry_findings` that has to look past its file
#: (Dart's entry NAMED like the key). Unset outside one, where such a profile
#: reports what it cannot judge.
RESOLVING: ContextVar[tuple[str, frozenset[str]] | None] = ContextVar("resolving", default=None)
#: The value the flag is being removed as while :func:`resolve` runs; None when
#: its caller did not say.
REMOVED_AS: ContextVar[bool | None] = ContextVar("removed_as", default=None)


def resolve(
    repo_dir: str,
    language: str,
    flag_key: str,
    key_files: list[str],
    accessors: Iterable[str],
    *,
    treatment: bool | None = None,
) -> Resolution:
    """Which files read the declarations ``key_files`` hold, and which
    declarations may go: :func:`_resolve`, with :data:`RESOLVING` and
    :data:`REMOVED_AS` set."""
    accessors = tuple(accessors)
    token = RESOLVING.set((repo_dir, frozenset(accessors)))
    removed_as = REMOVED_AS.set(treatment)
    try:
        with steady_indexes(language):
            return _resolve(repo_dir, language, flag_key, key_files, accessors, treatment=treatment)
    finally:
        REMOVED_AS.reset(removed_as)
        RESOLVING.reset(token)


def _resolve(
    repo_dir: str,
    language: str,
    flag_key: str,
    key_files: list[str],
    accessors: Iterable[str],
    *,
    treatment: bool | None = None,
) -> Resolution:
    """Which files read the declarations ``key_files`` hold, and which
    declarations may go.

    ``treatment``, when given, lets a reader's mention inside a block that
    the fold of its own read deletes go with that block (see
    :func:`without_dead_blocks`). The runner's post-transform check
    (:func:`still_mentions`) refuses the flag if one survives.
    """
    _load_profiles()
    profile = _PROFILES.get(language)
    if profile is None:
        return Resolution({}, (), frozenset())
    accessor_set = frozenset(accessors)

    declarations: list[KeyDeclaration] = []
    entry_refusals: list[Refusal] = []
    # Per file, the names of its constants, when it has a constant finding.
    findings_in: dict[str, set[str]] = {}
    for path in key_files:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        resolved = str(Path(path).resolve())
        declarations.extend(profile.declarations(resolved, source, flag_key))
        if profile.entry_findings is not None:
            found = profile.entry_findings(resolved, source, flag_key)
            entry_refusals.extend(found)
            if profile.home_constant_names is not None and any(not r.entry for r in found):
                findings_in[resolved] = profile.home_constant_names(resolved, source, flag_key)
    home = _unnamed_elsewhere(repo_dir, findings_in, profile)
    home_findings = tuple(r for r in entry_refusals if r.path in home and not r.entry)
    entry_refusals = [r for r in entry_refusals if r not in home_findings]
    # A constant finding at its own declaration keeps that file, when kept
    # declarations decide what folds.
    kept_at_home = (
        {r.path for r in entry_refusals if not r.entry}
        if profile.readers_need_deletable
        else set()
    )
    if not declarations:
        return Resolution(
            {}, tuple(entry_refusals), frozenset(), blocked=frozenset(kept_at_home),
            readers_need_deletable=profile.readers_need_deletable,
            home_findings=home_findings,
        )

    refusals: list[Refusal] = list(entry_refusals)
    entries_found = tuple(d for d in declarations if d.kind == ENUM_ENTRY)
    by_qualified: dict[tuple[str, str | None, str], list[KeyDeclaration]] = defaultdict(list)
    for decl in declarations:
        by_qualified[(decl.module, decl.owner, decl.name)].append(decl)
    unique = [group[0] for group in by_qualified.values() if len(group) == 1]
    duplicated: set[str] = set()
    for group in by_qualified.values():
        if len(group) > 1:
            for decl in group:
                if decl.kind in REMOVABLE:
                    duplicated.add(decl.path)
                line, text = _line_of(decl.path, decl.name)
                refusals.append(Refusal(decl.path, line, NAME_NOT_UNIQUE, text, decl.entry))
    if not unique:
        return Resolution(
            {}, tuple(refusals), frozenset(), blocked=frozenset(duplicated | kept_at_home),
            entries=entries_found, readers_need_deletable=profile.readers_need_deletable,
            home_findings=home_findings,
        )

    declaring = {decl.path for decl in unique if decl.kind in REMOVABLE}

    alias_of: dict[str, set[str]] = {}

    def spelled_in(source: str, path: str) -> set[str]:
        """The declaring files whose constant ``source`` spells by name.

        A refusal in a file keeps exactly these: the file's mentions of any
        other declaration's name do not exist, and its reads of these are
        dropped with the rest of the file's. A VB file spells a name in any
        case.
        """
        flags = re.IGNORECASE if _case_insensitive(path) else 0
        found = {
            d.path
            for d in unique
            if d.kind in REMOVABLE
            and re.compile(mention_pattern([d.name]).pattern, flags).search(source)
        }
        for alias, held in alias_of.items():
            if mention_pattern([alias]).search(source):
                found |= held
        return found

    family_extensions = tuple(
        ext for lang in profile.language_family for ext in _extensions(lang)
    )
    readers: dict[str, tuple[KeyReference, ...]] = {}
    kept_mentions: set[str] = set()
    kept_setters: set[str] = set()
    beside_entries: set[str] = set()
    held: list[Refusal] = []
    # declaring files some mention stops from being deleted
    blocked: set[str] = set(kept_at_home)
    names = {decl.name for decl in unique if decl.kind != DEFAULT_EXPORT}
    # Every segment of a nested owner (`Outer.Inner`): a file declaring only
    # `Outer` can still supply it, and has to be read to be seen competing.
    owners = {
        part for decl in unique if decl.owner is not None for part in decl.owner.split(".")
    }
    scope = Path(repo_dir).resolve()
    sources: dict[str, str | None] = {}
    # A file can use an enum's module without spelling a name: `use(m)` after
    # `import * as m from "./flags"`, or `export * from "./flags"`.
    escapes_of = tuple(d for d in unique if d.kind == ENUM_ENTRY) if profile.enum_escapes else ()
    also = (
        profile.enum_module_pattern(escapes_of, repo_dir)
        if escapes_of and profile.enum_module_pattern is not None
        else None
    )
    # Or a constant's module, without spelling the constant: `use(keys)`.
    constants_of = tuple(d for d in unique if d.kind == CONSTANT) if profile.constant_escapes else ()
    whole = None
    if constants_of and profile.constant_module_pattern is not None:
        whole = profile.constant_module_pattern(constants_of, repo_dir)
        also = whole if also is None else re.compile(f"(?:{also.pattern})|(?:{whole.pattern})")
    # A module's default export is imported under any local name: its
    # importers are found by the module they name, and read as readers.
    defaults_of = tuple(d for d in unique if d.kind == DEFAULT_EXPORT)
    default_pattern = (
        profile.default_importers(defaults_of, repo_dir)
        if defaults_of and profile.default_importers is not None
        else None
    )
    if default_pattern is not None:
        also = default_pattern if also is None else re.compile(f"(?:{also.pattern})|(?:{default_pattern.pattern})")
    unparsed = profile.enum_unparsed_suffixes
    # Ignored build output included: a competing declaration there still
    # decides which constant a tracked reader gets. Its own mentions are
    # skipped below.
    enclosing = (
        profile.enclosed_readers(tuple(declarations), repo_dir)
        if profile.enclosed_readers is not None and all(d.enclosed for d in declarations)
        else None
    )
    for path in sorted(enclosing) if enclosing is not None else mention_files(
        repo_dir, names | owners, exclude=(), with_ignored=True, also=also, extra_suffixes=unparsed
    ):
        try:
            sources[path] = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            sources[path] = None
    if profile.reexport_aliases is not None:
        # A constant re-exported under another name is imported by that name,
        # which a scan for the constant's own never finds. The aliases come
        # from the files that spell the constant; the files spelling an alias
        # are scanned next, and any of those may rename it again.
        known = set(names)
        while True:
            texts = {p: t for p, t in sources.items() if t is not None}
            fresh = profile.reexport_aliases(texts, known) - known
            if not fresh:
                break
            known |= fresh
            for path in mention_files(
                repo_dir, fresh, exclude=(), with_ignored=True, also=also, extra_suffixes=unparsed
            ):
                if path in sources:
                    continue
                try:
                    sources[path] = Path(path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    sources[path] = None
        aliases = known - names
        # Which declaring files each alias leads back to: a refusal in a file
        # that spells only the alias keeps these.
        texts = {p: t for p, t in sources.items() if t is not None}
        for decl in unique:
            if decl.kind not in REMOVABLE:
                continue
            reached = {decl.name}
            while True:
                fresh = profile.reexport_aliases(texts, reached) - reached
                if not fresh:
                    break
                reached |= fresh
            for alias in reached - {decl.name}:
                alias_of.setdefault(alias, set()).add(decl.path)
    else:
        aliases = set()
    ignored = _ignored(repo_dir, unparsed)

    voided = _competing(unique, sources, refusals)
    blocked |= {decl.path for decl in voided if decl.kind in REMOVABLE}
    # Declaring files kept for something other than a parsed mention that
    # spells the name: their readers are voided whatever `constant_writes`
    # says (see `Profile.constant_writes`).
    kept_whole: set[str] = {decl.path for decl in voided if decl.kind in REMOVABLE}
    live = [decl for decl in unique if decl not in voided]

    # Only a file that spells a constant's NAME can read it. One that names
    # just an owner was read above for the competing-declaration question,
    # unless the owner is an enum a file can take as a value: then a file
    # spelling only the enum's name can still hand it on.
    judged_owners = (
        {d.owner for d in live if d.kind == ENUM_ENTRY and d.owner is not None}
        if profile.enum_escapes is not None
        else set()
    )
    spells_a_name = mention_pattern(names | judged_owners | aliases)
    if default_pattern is not None:
        spells_a_name = re.compile(f"(?:{spells_a_name.pattern})|(?:{default_pattern.pattern})")
    spells_a_name_folded = re.compile(spells_a_name.pattern, re.IGNORECASE)
    live_constants = [d for d in live if d.kind in REMOVABLE]
    spells_a_constant = mention_pattern({d.name for d in live_constants} | aliases)
    for path, source in sources.items():
        if unparsed and Path(path).suffix in unparsed:
            # Never rewritten, and never read by `references`: a constant it
            # spells, in its code or its markup (an auto-import binds one
            # unwritten), is a read no fold reaches. The escape scan below
            # refuses an enum's.
            if live_constants and path not in ignored:
                hit = spells_a_constant.search(source) if source is not None else None
                if source is None:
                    refusals.append(Refusal(path, 1, UNSUPPORTED_FORM, ""))
                    blocked |= {d.path for d in live_constants}
                    kept_whole |= {d.path for d in live_constants}
                elif profile.unparsed_constant_mentions is not None:
                    found = profile.unparsed_constant_mentions(path, source, tuple(live_constants), repo_dir)
                    if found:
                        refusals.extend(found)
                        blocked |= spelled_in(source, path)
                        kept_whole |= spelled_in(source, path)
                elif hit is not None:
                    line = source.count("\n", 0, hit.start()) + 1
                    refusals.append(Refusal(path, line, UNSUPPORTED_FORM, source.split("\n")[line - 1].strip()))
                    blocked |= spelled_in(source, path)
                    kept_whole |= spelled_in(source, path)
            if defaults_of and path not in ignored:
                # A component importing a module's default export under its own
                # name: never read, so the take is named and the file is left.
                found_at = default_pattern.search(source) if source is not None and default_pattern else None
                if source is None or found_at is not None:
                    line = 1 if found_at is None else source.count("\n", 0, found_at.start()) + 1
                    text = "" if source is None else source.split("\n")[line - 1].strip()
                    if not any(r.path == path and r.line == line for r in refusals):
                        refusals.append(Refusal(path, line, UNSUPPORTED_FORM, text))
            continue
        spells = spells_a_name_folded if _case_insensitive(path) else spells_a_name
        if source is not None and not spells.search(source):
            continue
        # Build output: the next build rewrites it, a commit never carries it.
        # Not so for C#: a generated `.cs` file (a source generator's, one under
        # `obj/`) can be compiled as it stands, and a declaration it reads must
        # stay. Such a file is never handed to the run, so it is judged as one
        # the run does not rewrite.
        unrewritten = path in ignored
        if unrewritten and not path.endswith(_IGNORED_READERS):
            continue
        in_family = path.endswith(family_extensions)
        judge = profile if in_family else _reaching_profile(profile, path)
        if judge is None:
            # A language that cannot name this one's constants: whatever it
            # spells is its own (a frontend's `FLAG_KEY`, a script's).
            continue
        if source is None:
            entries = sorted({d.entry for d in live if d.kind == ENUM_ENTRY})
            kinds = ([""] if any(d.kind in REMOVABLE for d in live) else []) + entries
            refusals.extend(Refusal(path, 1, UNSUPPORTED_FORM, "", e) for e in kinds)
            blocked |= declaring
            kept_whole |= declaring
            continue
        in_scope = within(Path(path), scope) and not unrewritten
        if not (in_family and in_scope):
            # Never rewritten by this run: outside the directory it
            # transforms, or in another JVM language. It keeps every
            # declaration whose name it spells alive -- but only if a mention
            # in it can reach one, as its own language's profile judges.
            visible = tuple(d for d in live if d.path != path)
            reads, refused = judge.references(path, source, visible, accessor_set, repo_dir)
            if not (reads or refused):
                continue
            # One refusal per entry it reads or refuses (and one for the
            # constants), at its first refusal or read: an entry named by
            # none would be reported kept while its read stays here.
            sites: dict[str, tuple[int, str]] = {}
            for refusal in refused:
                sites.setdefault(refusal.entry, (refusal.line, refusal.text))
            for ref in reads:
                entry = ref.declaration.entry if ref.declaration is not None else ""
                if entry not in sites:
                    sites[entry] = _line_of(path, ref.member)
                line, text = _line_of(path, ref.member)
                held.append(Refusal(path, line, HELD_READ, text, entry))
            if refused and judge.held_reads is not None:
                held.extend(judge.held_reads(path, source, visible, accessor_set, repo_dir))
            reason = UNSUPPORTED_FORM if not in_scope else OTHER_LANGUAGE
            refusals.extend(Refusal(path, line, reason, text, entry) for entry, (line, text) in sites.items())
            blocked |= spelled_in(source, path)
            continue
        # A declaring file is still a reader of the OTHER declarations; its
        # mentions of its own are the in-file check's business.
        visible = tuple(d for d in live if d.path != path or d.same_file_reads)
        if not visible:
            continue
        reads, refused = profile.references(path, source, visible, accessor_set, repo_dir)
        if refused and treatment is not None:
            # Judged again without the blocks a fold deletes, and taken only
            # when that leaves the file a PROVEN reader: `still_mentions`
            # re-judges every proven reader's rewritten text, which is what
            # catches a block that was not deleted. A file left with no read
            # would never be asked again (its condition may read another
            # constant of the same name), so it keeps its first verdict.
            judged = without_dead_blocks(path, source, visible, treatment)
            if judged != source:
                dead_reads, dead_refused = profile.references(
                    path, judged, visible, accessor_set, repo_dir
                )
                if dead_reads:
                    reads, refused = dead_reads, dead_refused
            if refused and profile.reads_beside_mentions is not None:
                # What the fold KEEPS may name the constant too ("turn on X"
                # in a branch it leaves). Those mentions stay and keep the
                # declaration, which is why they remain refusals; the reads
                # beside them are reads like any other, since a Go constant
                # cannot change. Only a file whose every other mention is a
                # read or inside a block qualifies.
                kept = without_dead_blocks(path, source, visible, treatment, keep=True)
                if kept != source:
                    kept_reads, kept_refused = profile.references(path, kept, visible, accessor_set, repo_dir)
                    if kept_reads and not kept_refused and profile.judges_kept_mentions:
                        # Each mention in a kept block must itself be one the
                        # profile sets aside: judged with only the deleted
                        # blocks blanked, the lenient judge refuses the rest.
                        _, kept_refused = profile.reads_beside_mentions(
                            path, without_dead_blocks(path, source, visible, treatment), visible,
                            accessor_set, repo_dir,
                        )
                    if kept_reads and not kept_refused:
                        reads = kept_reads
                        kept_mentions.add(path)
            if refused and path not in kept_mentions and profile.reads_beside_setters is not None:
                # A setter this cannot decide keeps its own mention and the
                # declaration; it says nothing of the reads and the proven
                # setters beside it (a helper pinning the kept value).
                setter_reads, setter_refused = profile.reads_beside_setters(
                    path, source, visible, accessor_set, repo_dir
                )
                if setter_reads and not setter_refused:
                    reads = setter_reads
                    kept_mentions.add(path)
                    kept_setters.add(path)
            if refused and not reads and path not in kept_mentions and profile.reads_beside_entries is not None:
                entry_reads, entry_refused = profile.reads_beside_entries(path, source, visible, accessor_set, repo_dir)
                if entry_reads and not entry_refused:
                    reads = entry_reads
                    beside_entries.add(path)
        if reads:
            readers[path] = tuple(reads)
        elif refused and profile.held_reads is not None:
            held.extend(profile.held_reads(path, source, visible, accessor_set, repo_dir))
        if refused:
            refusals.extend(refused)
            blocked |= spelled_in(source, path)
    constants = tuple(d for d in live if d.kind == CONSTANT)
    if constants and profile.constant_escapes is not None:
        for path, source in sorted(sources.items()):
            escapes = _escape_hook(profile, path, family_extensions)
            if source is None or path in ignored or escapes is None:
                continue
            if profile.escapes_match_module_pattern and whole is not None and whole.search(source) is None:
                continue
            # The declaring file included: an owner that reflects over itself
            # (`self::class`, `Keys.class.getFields()`) spells no constant's
            # name, so the in-file check never sees it.
            for holder, escape in escapes(path, source, constants, repo_dir):
                blocked.add(holder)
                kept_whole.add(holder)
                if escape not in refusals:
                    refusals.append(escape)
    # Kept for importers outside the checkout alone: no reason to void a read.
    published: set[str] = set()
    if (constants or defaults_of) and profile.module_escapes is not None:
        # A refusal a reader already gave on the same line is this escape.
        refused_at = {(r.path, r.line) for r in refusals if not r.entry}
        for path in sorted({d.path for d in constants} | {d.path for d in defaults_of if d in live}):
            for escape in profile.module_escapes(path, repo_dir):
                if escape.harmless:
                    published.add(path)
                else:
                    blocked.add(path)
                    kept_whole.add(path)
                if (escape.path, escape.line) not in refused_at:
                    refused_at.add((escape.path, escape.line))
                    refusals.append(escape)
    notes: list[Refusal] = []
    entries = tuple(d for d in live if d.kind == ENUM_ENTRY)
    mutated: set[str] = set()
    if entries and profile.enum_escapes is not None:
        # An escape on a line a reader's refusal already names for the same
        # entry is that refusal: its reason is the constant's for the spelling.
        refused_at = {(r.path, r.line, r.entry) for r in refusals if r.entry}
        escaped: set[str] = set()
        # A list: refusals equal but for their span are distinct takes.
        taken_unresolved = [r for r in refusals if r.entry and r.reason == IMPORT_UNRESOLVED]
        judged_takes: set[tuple[str, tuple[int, int], str]] = set()
        relayed: dict[tuple[str, str, str], KeyDeclaration] = {}
        found_escapes: list[Refusal] = []
        for _round in range(_RELAY_ROUNDS):
            judged_entries = entries + tuple(relayed.values())
            relays: list[tuple[str, str, tuple[KeyDeclaration, ...], str, int]] | None = (
                [] if profile.enum_relays else None
            )
            found_escapes = []
            unread = _UnparsedUses(profile, judged_entries, repo_dir)
            for path, source in sorted(sources.items()):
                if path in ignored:
                    continue
                if unparsed and Path(path).suffix in unparsed:
                    escapes = unread(path, source)
                    if source is not None and profile.enum_unparsed_escapes is not None:
                        escapes += profile.enum_unparsed_escapes(path, source, judged_entries, repo_dir)
                elif source is None or not path.endswith(family_extensions):
                    continue
                elif relays is not None:
                    escapes = profile.enum_escapes(path, source, judged_entries, repo_dir, relays=relays)
                else:
                    escapes = profile.enum_escapes(path, source, judged_entries, repo_dir)
                found_escapes.extend(escapes)
            fresh: dict[tuple[str, str, str], KeyDeclaration] = {}
            judged_takes = {(at, span, d.entry) for _m, e, ds, at, span in relays or () if not e for d in ds}
            for module, exported, decls, _at, _line in relays or ():
                if not exported:
                    continue  # a take the scan judged, not an export
                for decl in decls:
                    key = (module, exported, decl.entry)
                    if key not in relayed and key not in fresh:
                        fresh[key] = replace(decl, module=module, owner=exported, entry_text=decl.entry)
            if not fresh:
                break
            relayed.update(fresh)
            # The files that may import a module exporting the owner again.
            pattern = profile.enum_module_pattern(tuple(fresh.values()), repo_dir) if profile.enum_module_pattern else None
            for path in mention_files(
                # `default` is never spelled by its importers, which the
                # pattern finds by the module's name.
                repo_dir, {k[1] for k in fresh} - {"default"}, exclude=(), with_ignored=True, also=pattern,
                extra_suffixes=unparsed,
            ):
                if path not in sources:
                    try:
                        sources[path] = Path(path).read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        sources[path] = None
        else:
            # Re-exported deeper than this follows: what the last ones reach
            # is not judged.
            mutated |= {d.entry for d in relayed.values()}
        unread_entries = {e.entry for e in found_escapes if e.unread}
        written: set[str] = set()
        if unread_entries and profile.enum_written is not None:
            asked = tuple(d for d in judged_entries if d.entry in unread_entries)
            for path, source in sources.items():
                if source is None or path in ignored:
                    continue
                if path.endswith(family_extensions) or Path(path).suffix in (unparsed or ()):
                    written |= profile.enum_written(path, source, asked)
        for escape in found_escapes:
            escaped.add(escape.entry)
            if not escape.harmless and (not escape.unread or escape.entry in written):
                mutated.add(escape.entry)
            if (escape.path, escape.line, escape.entry) not in refused_at:
                refused_at.add((escape.path, escape.line, escape.entry))
                refusals.append(escape)
        if profile.enum_relays:
            # A take through a specifier the run cannot follow: that file's
            # uses of the owner were never judged.
            mutated |= {r.entry for r in taken_unresolved if (r.path, r.span, r.entry) not in judged_takes}
        if profile.escapes_void_readers and escaped:
            # The entry's accessor may not return its key: no read of it folds.
            for path in sorted(readers):
                hit = [
                    ref for ref in readers[path]
                    if ref.declaration is not None and ref.declaration.entry in escaped
                ]
                if not hit:
                    continue
                del readers[path]
                blocked |= spelled_in(sources.get(path) or "", path)
                line, text = _line_of(path, hit[0].member)
                for entry in sorted({ref.declaration.entry for ref in hit}):
                    refusals.append(Refusal(path, line, DECLARATION_KEPT, text, entry))
    held_entries = {d.entry for d in entries if d.holder}
    mutable_entries = {d.entry for d in entries if d.mutable_owner and not d.holder}
    if held_entries or mutable_entries:
        # A constructed holder is an object: a mention of it that is not a
        # proven read of its key (`Flags.X.key = "other"`, `const h = Flags.X`,
        # `Object.values(Flags)`) can change what EVERY read of it gets, so
        # whatever refuses one voids all of them.
        touched = {r.entry for r in refusals if r.entry in held_entries}
        # A string entry's class or object is rewritable too (`(Flags as any).X
        # = "y"`, `Object.defineProperty(Flags, ...)`, `Object.assign`, `delete`):
        # an escape that is not provably read-only voids its reads.
        touched |= mutable_entries & mutated
        for path in sorted(readers):
            hit = [
                ref for ref in readers[path]
                if ref.declaration is not None and ref.declaration.entry in touched
            ]
            if not hit:
                continue
            del readers[path]
            blocked |= spelled_in(sources.get(path) or "", path)
            line, text = _line_of(path, hit[0].member)
            for entry in sorted({ref.declaration.entry for ref in hit}):
                refusals.append(Refusal(path, line, DECLARATION_KEPT, text, entry))
    if entries and profile.enum_dynamic_uses is not None:
        for path, source in sorted(sources.items()):
            if source is None or path in ignored or not path.endswith(family_extensions):
                continue
            notes.extend(profile.enum_dynamic_uses(path, source, entries, repo_dir))
    if profile.readers_need_deletable:
        voiding = blocked | duplicated
        if profile.constant_writes is not None:
            # A declaration kept only by mentions that spell its name, of a
            # constant no file writes, leaves its readers folding.
            names = {d.name for d in unique if d.kind == CONSTANT and d.path in blocked}
            written = profile.constant_writes(repo_dir, names) if names else set()
            voiding = (
                kept_whole | duplicated | kept_at_home
                | {d.path for d in unique if d.kind == CONSTANT and d.path in blocked and d.name in written}
            )
        readers, refusals, voided_by = _void_readers_of_kept(
            readers, refusals, voiding, unique, lambda path: sources.get(path)
        )
        kept_reads_fold = frozenset(
            d.path for d in unique if d.kind == CONSTANT and d.path in blocked and d.path not in voided_by
        ) if profile.constant_writes is not None else frozenset()
        blocked |= voided_by
    else:
        kept_reads_fold = frozenset()
    holders = [d for d in unique if d.holder and d.kind == CONSTANT and d.path in (blocked | duplicated)]
    if holders:
        # A holder is an object, which any file naming it may change
        # (`Object.assign(featureX, …)`), so whatever keeps one -- a mention
        # that is not a read, the module handed on whole -- keeps every read
        # of it too, as a declaration does under `readers_need_deletable`.
        readers, refusals, voided_by = _void_readers_of_kept(
            readers, refusals, {d.path for d in holders}, holders, lambda path: sources.get(path)
        )
        blocked |= voided_by
    blocked |= published
    setter_blocked: set[str] = set()
    for path in kept_setters:
        setter_blocked |= spelled_in(sources.get(path) or "", path)
    return Resolution(
        readers,
        tuple(refusals),
        frozenset(declaring - blocked),
        tuple(live),
        frozenset(blocked | duplicated),
        tuple(notes),
        entries_found,
        readers_need_deletable=profile.readers_need_deletable,
        home_findings=home_findings,
        kept_reads_fold=kept_reads_fold,
        kept_mentions=frozenset(kept_mentions),
        beside_entries=frozenset(beside_entries),
        kept_by_setters=bool(kept_setters)
        and not home_findings
        and all(r.path in kept_setters for r in refusals)
        and blocked | duplicated <= setter_blocked,
        held_reads=tuple(dict.fromkeys(held)),
    )


def listed(resolution: Resolution) -> tuple[Refusal, ...]:
    """The refusals as they are shown: those that only name a constant's class
    (:attr:`Refusal.names_class_of`) as one row for each constant, with the
    number of files. Presentation alone: every decision reads ``refusals``."""
    naming: dict[str, set[str]] = defaultdict(set)
    for refusal in resolution.refusals:
        if refusal.names_class_of:
            naming[refusal.names_class_of].add(refusal.path)
    rows = [r for r in resolution.refusals if not r.names_class_of]
    for decl in resolution.declarations:
        files = len(naming.get(decl.path, ())) if decl.kind == CONSTANT else 0
        if files:
            line, text = _line_of(decl.path, decl.name)
            count = "1 file names" if files == 1 else f"{files} files name"
            rows.append(
                Refusal(decl.path, line, CLASS_NAMED, f"{text} (its text is the key; {count} a class holding it)")
            )
    return tuple(rows)


def _unnamed_elsewhere(
    repo_dir: str, names_by_file: dict[str, set[str]], profile: Profile | None = None
) -> set[str]:
    """The files of ``names_by_file`` whose names no other file spells, and
    that no other file reaches whole (:attr:`Profile.constant_escapes`).

    Any other file in the checkout counts, in any language, ignored ones
    included, and so does one that cannot be read: a file counted here when
    it reads nothing only keeps a declaration, as the check it skips would.
    """
    if not names_by_file:
        return set()
    every = set().union(*names_by_file.values())
    spelled: dict[str, str | None] = {}
    for hit in mention_files(repo_dir, every, exclude=(), with_ignored=True):
        try:
            spelled[hit] = Path(hit).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            spelled[hit] = None
    home: set[str] = set()
    for path, names in names_by_file.items():
        token = mention_pattern(names)
        if names and not any(
            hit != path and (text is None or token.search(text)) for hit, text in spelled.items()
        ):
            home.add(path)
    if home and profile is not None and profile.constant_escapes is not None:
        # `use(keys)` reads every constant of `keys` spelling none. A profile
        # with constant escapes keys a module by its file.
        held = tuple(
            KeyDeclaration(path, name, None, path) for path in sorted(home) for name in sorted(names_by_file[path])
        )
        family = tuple(ext for lang in profile.language_family for ext in _extensions(lang))
        whole = profile.constant_module_pattern(held, repo_dir) if profile.constant_module_pattern else None
        for hit in mention_files(repo_dir, (), exclude=(), with_ignored=True, also=whole) if whole else ():
            visible = tuple(d for d in held if d.path != hit and d.path in home)
            escapes = _escape_hook(profile, hit, family)
            if escapes is None or not visible:
                continue
            text = spelled.get(hit)
            if text is None:
                try:
                    text = Path(hit).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue  # unreadable: the name scan above already found it
            home -= {holder for holder, _ in escapes(hit, text, visible, repo_dir)}
    return home


def _void_readers_of_kept(
    readers: dict[str, tuple[KeyReference, ...]],
    refusals: Iterable[Refusal],
    blocked: Iterable[str],
    declarations: Iterable[KeyDeclaration],
    source_of: Callable[[str], str | None],
) -> tuple[dict[str, tuple[KeyReference, ...]], list[Refusal], set[str]]:
    """``readers`` without each one that spells a kept declaration, for
    :attr:`Profile.readers_need_deletable`.

    A voided reader keeps all its reads, so every declaration it spells is
    kept as well, which can void another reader in turn: repeated until
    nothing changes. Each voided reader is listed at the first line that
    spells a kept declaration, as :data:`DECLARATION_KEPT`.
    """
    readers = dict(readers)
    refusals = list(refusals)
    blocked = set(blocked)
    constants = [d for d in declarations if d.kind == CONSTANT]
    changed = True
    while changed:
        changed = False
        for path in sorted(readers):
            source = source_of(path)
            spelled = [
                d for d in constants if source is None or mention_pattern([d.name]).search(source)
            ]
            kept = [d for d in spelled if d.path in blocked]
            if not kept:
                continue
            # Its reads of enum entries stay too: each entry is left, never
            # reported as safe to delete.
            entry_reads = [ref for ref in readers[path] if ref.declaration is not None]
            del readers[path]
            blocked |= {d.path for d in spelled}
            changed = True
            line, text = 1, ""
            if source is not None:
                token = mention_pattern(sorted({d.name for d in kept}))
                lines = source.splitlines()
                number = next((i for i, each in enumerate(lines) if token.search(each)), 0)
                line, text = number + 1, lines[number].strip() if lines else ""
            refusals.append(
                Refusal(path, line, DECLARATION_KEPT, text)
            )
            if entry_reads:
                at, quoted = _line_of(path, entry_reads[0].member)
                refusals.extend(
                    Refusal(path, at, DECLARATION_KEPT, quoted, entry)
                    for entry in sorted({ref.declaration.entry for ref in entry_reads})
                )
    return readers, refusals, blocked


#: How many times :attr:`Profile.enum_relays` follows an owner exported again
#: (a barrel of a barrel); past that, its reads do not fold.
_RELAY_ROUNDS = 8


class _UnparsedUses:
    """The escapes of a file no profile parses: a component file.

    It is never read as code, so whatever it does with an enum cannot be
    followed. If its text names the enum, or holds what
    :attr:`Profile.enum_module_pattern` finds for the enum's file, every entry
    of that enum is refused at the first line that does; an unreadable one
    refuses every entry. :attr:`Profile.enum_unparsed_match` says which parts
    of the text count. Each enum's pattern is built once per resolution.
    """

    def __init__(self, profile: Profile, entries: tuple[KeyDeclaration, ...], repo_dir: str) -> None:
        self._profile = profile
        self._repo_dir = repo_dir
        self._by_module: dict[str, list[KeyDeclaration]] = {}
        for decl in entries:
            self._by_module.setdefault(decl.module, []).append(decl)
        self._patterns: dict[str, tuple[re.Pattern[str], ...]] = {}

    def _patterns_of(self, module: str) -> tuple[re.Pattern[str], ...]:
        if module not in self._patterns:
            decls = self._by_module[module]
            found = [mention_pattern({d.owner for d in decls if d.owner is not None})]
            if self._profile.enum_module_pattern is not None:
                found.append(self._profile.enum_module_pattern(tuple(decls), self._repo_dir))
            self._patterns[module] = tuple(found)
        return self._patterns[module]

    def _match(self, path: str, source: str, patterns: tuple[re.Pattern[str], ...]) -> int | None:
        if self._profile.enum_unparsed_match is not None:
            return self._profile.enum_unparsed_match(path, source, patterns)
        return min((m.start() for p in patterns if (m := p.search(source))), default=None)

    def __call__(self, path: str, source: str | None) -> list[Refusal]:
        refusals: list[Refusal] = []
        for module, decls in sorted(self._by_module.items()):
            line, text = 1, ""
            if source is not None:
                hit = self._match(path, source, self._patterns_of(module))
                if hit is None:
                    continue
                line = source.count("\n", 0, hit) + 1
                text = source.split("\n")[line - 1].strip()
            refusals.extend(Refusal(path, line, UNSUPPORTED_FORM, text, d.entry) for d in decls)
        return refusals


#: Ignored files that still read the checkout's constants: a compiler may
#: take them as they are.
_IGNORED_READERS = (".cs",)


def ignored_reads(resolution: "Resolution", repo_dir: str) -> list[tuple[str, int, str]]:
    """``(path, line, text)`` of each refusal :func:`resolve` made in an
    ignored file it still counts as a reader (:data:`_IGNORED_READERS`)."""
    ignored = _ignored(repo_dir)
    return [
        (r.path, r.line, r.text)
        for r in resolution.refusals
        if r.path.endswith(_IGNORED_READERS) and str(Path(r.path).resolve()) in ignored
    ]


def _ignored(repo_dir: str, extra_suffixes: frozenset[str] = frozenset()) -> frozenset[str]:
    """The resolved paths that ONLY ignored source files lead to.

    Resolved, because that is how ``resolve`` keys a file, so a path some
    entry that is not ignored also resolves to is never in it: a link in an
    ignored symlink tree points at the tracked file whose mentions still count.
    ``extra_suffixes`` as for :func:`mention_files`.
    """
    from flag_cleanup import source_index

    suffixes = source_index.all_suffixes() | extra_suffixes if extra_suffixes else None
    listing = source_index.files(repo_dir, suffixes, with_ignored=True)
    kept = {f.resolved for f in listing if not f.ignored}
    return frozenset(f.resolved for f in listing if f.ignored) - kept


def report_uncovered(
    resolution: Resolution, covered: Iterable[str], extensions: tuple[str, ...]
) -> Resolution:
    """``resolution`` with a refusal for every proven reader the run will not rewrite.

    A reader is proven across the whole language family, and a run rewrites
    the readers it was handed, a sibling file type's included. One it was not
    handed -- a ``.tsx`` component when ``tsx`` is not a configured language,
    or one that another run of the family also rewrites -- keeps its read, so
    the declarations whose names it spells stay too, and the pull request has
    to say which file is why. A reader of the run's own language that was not
    handed to it is ``unsupported-form``; one of another file type in the
    family is ``other-language``.
    """
    rewritten = {str(Path(p).resolve()) for p in covered}
    refusals: list[Refusal] = []
    blocked = set(resolution.blocked)
    for path, refs in sorted(resolution.readers.items()):
        if path in rewritten:
            continue
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            source = ""
        token = mention_pattern(sorted({ref.member for ref in refs}))
        lines = source.splitlines()
        number = next((i for i, line in enumerate(lines) if token.search(line)), 0)
        text = lines[number].strip() if lines else ""
        reason = UNSUPPORTED_FORM if path.endswith(extensions) else OTHER_LANGUAGE
        entries = sorted({r.declaration.entry for r in refs if r.declaration is not None})
        kinds = ([""] if any(r.declaration is None for r in refs) else []) + entries
        refusals.extend(Refusal(path, number + 1, reason, text, e) for e in kinds)
        blocked |= {
            d.path
            for d in resolution.declarations
            if d.kind in REMOVABLE
            and (
                not source
                or (
                    _spells(source, path, d.name)
                    if d.kind == FEATURE_CLASS
                    else mention_pattern([d.name]).search(source)
                )
            )
        }
    if not refusals:
        return resolution
    readers = resolution.readers
    refusals = list(resolution.refusals) + refusals
    kept_reads_fold = resolution.kept_reads_fold
    if resolution.readers_need_deletable:
        # Each uncovered reader is listed above; the rest fold only if
        # what they read is still deletable.
        readers = {path: refs for path, refs in readers.items() if path in rewritten}

        def source_of(path: str) -> str | None:
            try:
                return Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None

        # What `resolve` let fold stays folding; what an uncovered reader
        # keeps voids as before.
        readers, refusals, voided_by = _void_readers_of_kept(
            readers, refusals, blocked - resolution.kept_reads_fold, resolution.declarations, source_of
        )
        blocked |= voided_by
        kept_reads_fold = kept_reads_fold - voided_by
    return replace(
        resolution,
        readers=readers,
        refusals=tuple(refusals),
        deletable=resolution.deletable - blocked,
        blocked=frozenset(blocked),
        kept_reads_fold=kept_reads_fold,
    )


def _spells(source: str, path: str, name: str) -> bool:
    """Whether ``source`` spells ``name`` as a token, in any case where the
    language ignores it (see :func:`_case_insensitive`)."""
    flags = re.IGNORECASE if _case_insensitive(path) else 0
    return re.compile(mention_pattern([name]).pattern, flags).search(source) is not None


def _escape_hook(profile: Profile, path: str, family: tuple[str, ...]):
    """The :attr:`Profile.constant_escapes` that judges ``path`` for
    ``profile``'s constants: its own for a file of its family, else that of the
    guest profile reaching ``path`` (a Razor view or a VB file for C#, a Twig
    template for PHP), if any."""
    if path.endswith(family):
        return profile.constant_escapes
    guest = _reaching_profile(profile, path)
    return guest.constant_escapes if guest is not None else None


def _reaching_profile(profile: Profile, path: str) -> Profile | None:
    """The profile that judges ``path`` for ``profile``'s constants, if any can."""
    _extensions("")  # populate the language table unless already set
    for language in profile.reaches:
        if path.endswith(_EXTENSIONS_BY_LANGUAGE.get(language, ())) and language in _PROFILES:
            return _PROFILES[language]
    return None


def _profile_for(path: str) -> Profile | None:
    """The registered profile of the language ``path`` is written in, if any."""
    _extensions("")  # populate the language table unless already set
    for language, extensions in _EXTENSIONS_BY_LANGUAGE.items():
        if path.endswith(extensions) and language in _PROFILES:
            return _PROFILES[language]
    return None


def _competing(
    unique: list[KeyDeclaration],
    sources: dict[str, str | None],
    refusals: list[Refusal],
) -> set[KeyDeclaration]:
    """The declarations another file can stand in for, refusals recorded.

    A second declaration of the same qualified name in another file -- an
    Android flavor, a per-platform source set, a second module -- may hold a
    different value, and which one a reader gets is decided by the build, not
    by anything in the source. For an owner-bearing declaration a second OWNER
    of the same qualified name is enough: it can supply ``Owner.NAME`` by
    inheritance or as an alias without spelling ``NAME`` at all. A nested
    owner's enclosing types count as owners of it too. Such a
    declaration is VOID: none of its reads is proven, and its file is never
    deletable.

    Every file is asked in its OWN language's terms, so a Java variant of a
    Kotlin owner (or the reverse) counts -- the two share one namespace on the
    JVM. Any file counts, inside the configured directory or not. A language
    with no profile cannot be asked, and its mentions are refused elsewhere.

    An owner can also be a top-level PROPERTY of that name (a Kotlin
    ``val RuntimeKeys = PaidKeys`` makes ``RuntimeKeys.NAME`` read
    ``PaidKeys``), so an owner-less declared name counts against owners too.
    A file whose declarations cannot all be read fails closed: every
    declaration whose name or owner it spells is void.
    """
    by_name = {(d.module, d.owner, d.name): d for d in unique}
    by_owner: dict[tuple[str, str], list[KeyDeclaration]] = defaultdict(list)
    # A nested owner (`Outer.Inner`) is also supplied by any type of one of
    # its enclosing names: a second `Outer` can hand out `Outer.Inner`
    # through a base class's nested type without declaring `Inner` at all.
    by_owner_prefix: dict[tuple[str, str], list[KeyDeclaration]] = defaultdict(list)
    for decl in unique:
        if decl.owner is not None:
            by_owner[(decl.module, decl.owner)].append(decl)
            parts = decl.owner.split(".")
            for end in range(1, len(parts)):
                by_owner_prefix[(decl.module, ".".join(parts[:end]))].append(decl)
    voided: set[KeyDeclaration] = set()
    for path, source in sources.items():
        if source is None:
            continue
        profile = _profile_for(path)
        if profile is None:
            continue
        found: list[tuple[KeyDeclaration, str, str, int | None]] = []
        try:
            names = profile.declared_names(path, source)
            classifiers = profile.declared_classifiers(path, source)
        except DeclarationsUnreadable as unreadable:
            for decl in unique:
                spelled = [w for w in (decl.name, decl.owner) if w is not None]
                flags = re.IGNORECASE if _case_insensitive(path) else 0
                needle = next(
                    (
                        w
                        for w in spelled
                        if re.compile(mention_pattern([w]).pattern, flags).search(source)
                    ),
                    None,
                )
                if needle is not None:
                    found.append((decl, needle, unreadable.reason, unreadable.line))
        else:
            for qualified in names:
                decl = by_name.get(qualified)
                if decl is not None:
                    found.append((decl, decl.name, NAME_NOT_UNIQUE, None))
                module, owner, name = qualified
                if owner is None:
                    found.extend(
                        (d, name, NAME_NOT_UNIQUE, None) for d in by_owner.get((module, name), ())
                    )
            for classifier in classifiers:
                competing = (*by_owner.get(classifier, ()), *by_owner_prefix.get(classifier, ()))
                if competing:
                    at = profile.classifier_line(source, classifier) if profile.classifier_line else None
                    found.extend((d, classifier[1], NAME_NOT_UNIQUE, at) for d in competing)
        here: set[KeyDeclaration] = set()  # one refusal per declaration per file
        for decl, needle, reason, at in found:
            if decl.path == path or decl in here:
                continue
            here.add(decl)
            voided.add(decl)
            line, text = _line_of(path, needle) if at is None else (at, _line_text(source, at))
            refusals.append(Refusal(path, line, reason, text, decl.entry))
    return voided


#: The grammar each suffix whose dead blocks are predicted is read with.
_DEAD_BLOCK_GRAMMARS = {
    ".cs": "csharp", ".java": "java", ".go": "go", ".py": "python",
    ".ts": "ts", ".mts": "ts", ".cts": "ts", ".tsx": "tsx",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
}


def without_dead_blocks(
    path: str,
    source: str,
    visible: tuple[KeyDeclaration, ...],
    treatment: bool,
    keep: bool = False,
) -> str:
    """``source`` with the inside of each block blanked that the fold of a
    call naming one of ``visible``'s constants deletes, when that call is an
    ``if``'s whole condition (see :mod:`flag_cleanup.dead_branches`).

    Whether that call is a read the run folds is the profile's to say, asked
    of the blanked text: a call it refuses refuses the file as before. A
    mention blanked here is never judged, so it neither keeps the declaration
    nor drops the reader. That is only safe because :func:`resolve` takes the
    blanked verdict only for a file it leaves a proven reader, and every
    proven reader is asked again, unblanked, by :func:`still_mentions`.
    """
    from flag_cleanup import dead_branches, syntax, ts_syntax

    language = _DEAD_BLOCK_GRAMMARS.get(Path(path).suffix)
    names = {d.name for d in visible if d.kind == CONSTANT}
    if language is None or not names or not any(name in source for name in names):
        return source
    root = (ts_syntax._parse if language in ("ts", "tsx", "js") else syntax._parse)(source, language)

    negated = NEGATED_READS.get()

    def reads(polarity: bool):
        def is_read(call: Node) -> bool:
            # A negated read returns the served value's opposite, so it
            # deletes the block a positive read deletes under the OTHER
            # treatment: each polarity is asked with its own value.
            if (bool(negated) and _callee_name(call) in negated) != polarity:
                return False
            stack = [call]
            while stack:
                node = stack.pop()
                # Go spells a package's constant `q.NAME`: a field_identifier.
                # TypeScript's `Keys.NAME` is a property_identifier.
                if node.type in ("identifier", "field_identifier", "property_identifier") and node.text.decode("utf-8", "replace") in names:
                    owner = dead_branches.nearest_call(node, language)
                    if owner is not None and owner.id == call.id:
                        return True
                stack.extend(node.children)
            return False

        return is_read

    blocks = dead_branches.dead_blocks(root, language, treatment, reads(False))
    if negated:
        blocks += dead_branches.dead_blocks(root, language, not treatment, reads(True))
    if keep:
        # `keep`: the blocks the fold keeps as well. The block deleted under
        # the opposite treatment is the one this treatment leaves.
        blocks += dead_branches.dead_blocks(root, language, not treatment, reads(False))
        if negated:
            blocks += dead_branches.dead_blocks(root, language, treatment, reads(True))
    return dead_branches.blank(source, blocks) if blocks else source


#: The NEGATED accessors of the run (``!isDisabled``): their reads are proven
#: like any accessor's, but return the opposite of the served value, so
#: :func:`without_dead_blocks` gives each one the blocks the OTHER treatment
#: deletes. Set by the runner around the resolution.
NEGATED_READS: ContextVar[frozenset[str]] = ContextVar("negated_reads", default=frozenset())


#: A callee spelled through a receiver, per grammar of `_DEAD_BLOCK_GRAMMARS`,
#: and the field holding the called name: TypeScript, Go, C#, Python.
_CALLEE_MEMBERS = {
    "member_expression": "property",
    "selector_expression": "field",
    "field_expression": "field",
    "member_access_expression": "name",
    "member_binding_expression": "name",
    "attribute": "attribute",
}


def _callee_name(call: Node) -> str | None:
    """The name a call calls: ``f`` for ``f(...)`` and ``a.b.f(...)``, in each
    grammar :func:`without_dead_blocks` reads (Java's ``method_invocation``
    holds it as ``name``; a C# generic name is its identifier)."""
    function = call.child_by_field_name("function") or call.child_by_field_name("name")
    while function is not None and function.type in (*_CALLEE_MEMBERS, "conditional_access_expression"):
        if function.type == "conditional_access_expression":
            # C#'s `a?.F(...)`: the member is bound after the `?`.
            function = function.named_children[-1] if function.named_children else None
            continue
        function = function.child_by_field_name(_CALLEE_MEMBERS[function.type])
    if function is not None and function.type == "generic_name":
        function = next((c for c in function.named_children if c.type == "identifier"), function)
    return function.text.decode("utf-8", "replace") if function is not None else None


def still_mentions(
    path: str,
    source: str,
    language: str,
    resolution: Resolution,
    accessors: Iterable[str],
    repo_dir: str,
) -> bool:
    """Whether a rewritten reader still names one of the resolved declarations.

    Asked of every proven reader after the engine ran. A proven read the reader
    rules did not remove -- or an import they left naming the constant --
    would point at a declaration the same run may delete, and only this
    profile can tell such a mention from an unrelated word.
    """
    _load_profiles()
    profile = _PROFILES.get(language)
    if profile is None:
        return False
    resolved = str(Path(path).resolve())
    visible = tuple(d for d in resolution.declarations if d.path != resolved)
    if not visible:
        return False
    judge = profile.references
    if resolved in resolution.kept_mentions and profile.reads_beside_mentions is not None:
        # Its mentions stay with the kept declaration; only a read left unfolded counts.
        judge = profile.reads_beside_mentions
    if resolved in resolution.beside_entries and profile.reads_beside_entries is not None:
        judge = profile.reads_beside_entries
    reads, refused = judge(resolved, source, visible, frozenset(accessors), repo_dir)
    return bool(reads or any(not r.harmless for r in refused))


def enum_findings(resolution: Resolution) -> tuple[Refusal, ...]:
    """Everything a pull request says about enum entries, in report order.

    The refusals about an entry, then the dynamic uses of its enum, then one
    finding at each entry's own declaration: ``left`` for an entry some
    refusal names (its unresolved reads are the refusals),
    ``left-competing`` for one only a competing declaration names (its reads
    were never judged, so none is listed), and ``kept`` for one a proven read
    was folded through and nothing refused. Either way the entry stays,
    because deleting an enum entry can change stored values (ordinals,
    backing values) and break lookups by name or value, and no build catches
    either.
    """
    refused = tuple(r for r in resolution.refusals if r.entry)
    against = {r.entry for r in refused}
    unresolved = {r.entry for r in refused if r.reason != NAME_NOT_UNIQUE}
    folded = {
        ref.declaration
        for refs in resolution.readers.values()
        for ref in refs
        if ref.declaration is not None
    }
    left: list[Refusal] = []
    kept: list[Refusal] = []
    reported = set(resolution.entries) | folded
    for decl in sorted(reported, key=lambda d: (d.path, d.owner or "", d.name)):
        if decl.entry in unresolved:
            reason, found = LEFT, left
        elif decl.entry in against:
            reason, found = LEFT_COMPETING, left
        elif decl in folded and not decl.third_party:
            reason, found = KEPT, kept
        else:
            continue
        line, _text = _line_of(decl.path, decl.name)
        found.append(Refusal(decl.path, line, reason, decl.entry, decl.entry))
    return refused + resolution.notes + tuple(left) + tuple(kept)


def entry_names(path: str, source: str, language: str, flag_key: str) -> set[str]:
    """The names of the enum entries ``path`` holds ``flag_key`` in, and of
    the feature classes it names, for the mention scan."""
    _load_profiles()
    profile = _PROFILES.get(language)
    if profile is None:
        return set()
    resolved = str(Path(path).resolve())
    return {
        d.name
        for d in profile.declarations(resolved, source, flag_key)
        if d.kind in (ENUM_ENTRY, FEATURE_CLASS)
    }
