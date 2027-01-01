"""C# mentions of a key constant whose value cannot reach a flag read.

A guard's kept branch may name the key constant beside the read it folds
(``_logger.LogInformation("{Flag} is off", Keys.Migration)``). The fold keeps
the constant for it, and the read folds. That is sound only when the
mention's value goes nowhere a flag read can take it: handed to a helper
(``Report(Keys.Migration)``), held in a local (``var k = Keys.Migration``) or
computed with (``Keys.Migration + ""``), it may still be read through the
accessor, and the run would leave a live read of the flag it removed.

So a mention is set aside only when all three hold:

1. It is directly (or as a hole of an interpolated string, when the checkout
   declares no interpolated string handler, or as an argument of
   ``string.Format``, whose value then must be such an argument) one of:

   * (a) an argument of a logger call (``Log``, ``LogTrace`` … ``LogCritical``,
     ``BeginScope``) made on a receiver, when no C# file of the checkout
     declares a method of that name, or the receiver is a name declared
     ``ILogger``/``ILogger<T>`` (in its file or a base class's) and the
     checkout declares neither a type ``ILogger`` nor an extension method of
     that name; an argument of an exception's construction thrown on the spot
     (``throw new XException(…)``) of a type the checkout does not declare;
     ``nameof(…)``; a ``case`` label; an attribute argument;
   * (b') an argument of a method called on a receiver that is a name declared
     with a type the checkout does not declare, nor derives from or
     implements; that is not ``ILogger`` (only the logger calls above are
     its), ``dynamic``, ``object``, a type parameter or a delegate type; that
     is none of the accessors' types; and whose namespace (its qualifier, or,
     unqualified, every namespace the file imports or is inside) is not, does
     not hold and is not held by an accessor's namespace or the SDK's. The
     method is not one a delegate runs (``Invoke``, ``DynamicInvoke``,
     ``BeginInvoke``) nor an extension method the checkout declares. A type
     that may hold the value and hand it back (a generic of
     ``string``/``object``, a non-generic collection, ``StringBuilder``,
     ``Lazy``, ``Task``) is no such receiver either. No method of the
     checkout is ever followed.

2. No call of an accessor or SDK read in the checkout's C# and Razor takes a
   key argument that may be a value handed to it
   (:func:`variable_key_reads`): whatever a library does with the mention, it
   cannot come back into a read. A parameter of a private method every call
   fixes to keys other than the mention's is no such value
   (:func:`_parameter_keys`). An SDK's reads all count when the checkout
   may bring the SDK's namespace into scope (:func:`_scoped_reads`): a
   ``using``/``global using`` (an ``extern alias`` qualifier stripped), an
   MSBuild ``<Using>`` item read as XML (a project file that does not parse
   brings every SDK in), a qualified name or a namespace declaration related
   to it. Otherwise a call named like one of its reads still counts unless
   its receiver is proven of a type no SDK read belongs to
   (:func:`cs_receiver_types.proven`), so a client handed over by another
   package's API or held as ``dynamic`` counts. A call through ``?.`` is a
   call like any other. Where such a read exists, a logger call on a receiver
   declared ``ILogger`` still counts while none can run in one process with
   it (:func:`_logs_closed`).

3. The call's value is not kept: it is a statement of its own, the ``=>``
   body of a ``void`` member, or only a condition (a logger scope may also be
   held by a ``using``); a thrown exception is thrown.

Anything else is a mention as before.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_stub_receivers, source_index

#: Every spelling of the flag the run removes (its key and its ``key-aliases``
#: code spelling), set per candidate by :func:`orchestrate.piranha_transform`.
#: A mention :func:`is_sink` is asked about is a proven mention of the key
#: constant, so its value is one of these. ``None``: no candidate, and a read
#: of a private helper's parameter counts as before.
FLAG_SPELLINGS: ContextVar[frozenset[str] | None] = ContextVar("flag_spellings", default=None)

_LOGGER_CALLS = frozenset(
    {"Log", "LogTrace", "LogDebug", "LogInformation", "LogWarning", "LogError", "LogCritical", "BeginScope"}
)
_NOT_A_TYPE = frozenset(
    {"return", "await", "new", "throw", "yield", "else", "case", "in", "is", "as", "out", "ref", "using", "await"}
)


def is_sink(node: Node, repo_dir: str, accessors: Iterable[str] = (), beside_a_read: bool = True,
            path: str | None = None) -> bool:
    """Whether the mention ``node`` (the constant's identifier, qualified or
    not) is set aside by the rule the module states. ``accessors``: the
    run's configured accessors (the SDK reads always count).
    ``beside_a_read``: the mention stands in the branch a folded read keeps.
    Elsewhere an attribute argument may be a gate or a test's row and a
    ``case`` may lead to a read, so neither counts. ``path``: the file
    holding the mention; without it no read is proven apart from it."""
    reads = _read_names(accessors)
    expression = node
    while (
        expression.parent is not None
        and expression.parent.type == "member_access_expression"
        and expression.parent.child_by_field_name("name") is not None
        and expression.parent.child_by_field_name("name").id == expression.id
    ):
        expression = expression.parent
    parent = expression.parent
    if parent is None:
        return False
    if parent.type == "attribute_argument":
        return beside_a_read
    if parent.type == "constant_pattern":
        return beside_a_read and parent.parent is not None and parent.parent.type == "switch_section"
    if parent.type == "interpolation":
        string = parent.parent
        if string is None or string.type != "interpolated_string_expression" or _custom_handlers(repo_dir):
            return False
        return _settled(string.parent, repo_dir, reads, path) and _into_sink(string, repo_dir, reads)
    if parent.type != "argument":
        return False
    call = _call_of(parent)
    if call is None:
        return False
    if call.type == "invocation_expression":
        function = call.child_by_field_name("function")
        if function is not None and function.type == "identifier" and _text(function) == "nameof":
            return True
        if _is_format(function):
            return _settled(call.parent, repo_dir, accessors, path) and _into_sink(call, repo_dir, reads)
    return _settled(parent, repo_dir, accessors, path) and _sink_call(call, repo_dir, reads)


def _settled(argument: Node | None, repo_dir: str, accessors: Iterable[str], path: str | None) -> bool:
    """Condition 2 for the value handed over as ``argument``: no read in the
    checkout takes a value handed to it, or the value goes to a logger and no
    such read can run in one process with it."""
    if _closed(repo_dir, accessors):
        return True
    call = _call_of(argument) if argument is not None and argument.type == "argument" else None
    if call is None or call.type != "invocation_expression":
        return False
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return False
    name = function.child_by_field_name("name")
    spelled = _method_name(name) if name is not None else ""
    return (
        spelled in _LOGGER_CALLS
        and _ilogger_receiver(function, spelled, repo_dir)
        and path is not None
        and _logs_closed(path, accessors)
    )


#: What :func:`one_question` has worked out, ``None`` outside one.
_ANSWERS: ContextVar[dict | None] = ContextVar("cs_mention_answers", default=None)


@contextmanager
def one_question() -> Iterator[None]:
    """Judge every mention of one file against one state of the checkout: what
    condition 2 finds is kept until it ends. No file changes meanwhile."""
    token = _ANSWERS.set({})
    try:
        yield
    finally:
        _ANSWERS.reset(token)


def _once(key: tuple, work: Callable[[], "bool"]) -> bool:
    """``work()``, asked once per ``key`` in a :func:`one_question`."""
    answers = _ANSWERS.get()
    if answers is None:
        return work()
    if key not in answers:
        answers[key] = work()
    return answers[key]


def _logs_closed(path: str, accessors: Iterable[str]) -> bool:
    """Whether no read taking a value handed to it can run in one process with
    the file ``path``: a log record then has no such read to come back into.
    Only the accessors and the reads of an SDK in scope count. Two files run
    together when some project references both of theirs (itself included), or
    a file-based app does. A package is taken as published, whatever source
    of it the checkout holds. Anything the project graph cannot tell counts as
    together: an untrusted graph, a mention outside every project, and what
    :func:`_programs` reports. A read outside every project is compiled by
    none, so it runs in no program (a sample, a test's fixture)."""
    repo_dir = str(Path(path).parent)
    spellings = FLAG_SPELLINGS.get()
    return _once(
        ("logs", path, frozenset(accessors), spellings),
        lambda: _reads_apart(path, _scoped_reads(repo_dir, accessors), spellings),
    )


def _reads_apart(path: str, scoped: frozenset[str], key: "frozenset[str] | None") -> bool:
    """:func:`_logs_closed`, unmemoized."""
    from flag_cleanup import cross_file_csharp, csharp_family

    repo_dir = str(Path(path).parent)
    root = source_index.checkout_root(repo_dir)
    graph = csharp_family.project_graph(root)
    if graph is None:
        return False
    projects = cross_file_csharp._project_dirs(root)

    def homes(file: str) -> set[Path]:
        return set(csharp_family._enclosing(str(Path(file).resolve()), projects, root))

    def reached(start: Iterable[Path]) -> set[Path]:
        seen: set[Path] = set()
        pending = list(start)
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                pending.extend(graph.get(current, ()))
        return seen

    here = homes(path)
    if not here:
        return False
    sites = {re.sub(r":\d+$", "", site) for site in variable_key_reads(repo_dir, scoped, key=key)}
    if not sites:
        return True
    known, apps = _programs(root)
    if not known:
        return False
    built = [reached((project,)) for project in {*projects, *graph}]
    for app in apps:
        modelled = csharp_family.file_app(root, app)
        if modelled is None or modelled.refusal is not None or app in sites:
            return False
        built.append(reached(modelled.refs))
    together = set().union(*(b for b in built if b & here))
    return not any(homes(site) & together for site in sites)


#: Files holding code a program may load an assembly from.
_CODE = (".cs", ".razor", ".cshtml", ".fs", ".vb")
#: Programs the project graph does not read: a C++/CLI project, a script.
_UNREAD_PROGRAMS = (".vcxproj", ".csx", ".fsx")
_MSBUILD_FILES = (".csproj", ".vbproj", ".fsproj", ".props", ".targets")
#: Loads :data:`csharp_family._RUNTIME_LOAD` leaves out: one handed over as a
#: method group, a type created by its assembly's name, a plugin library's.
_OTHER_LOADS = re.compile(
    r"\b(?:UnsafeLoadFrom|LoadFrom|LoadFile|LoadFromAssemblyPath|LoadFromAssemblyName|LoadFromStream|LoadWithPartialName)\b"
    r"|\bAssembly\s*\.\s*Load\b(?!\s*\()|\bType\s*\.\s*GetType\b(?!\s*\()"
    r"|\busing\s+\w+\s*=\s*(?:global::)?System\s*\.\s*Reflection\s*\.\s*Assembly\s*;"
    r"|\b\w*[dD]omain\s*\.\s*Load\b|\bAppDomain\b[\s\S]*?\.\s*Load\s*\("
    r"|\bActivator\s*\.\s*CreateInstance\s*\(\s*[@$]*\""
    r"|HostingStartupAssemblies|HOSTINGSTARTUPASSEMBLIES"
    r"|\b(?:DirectoryCatalog|AssemblyCatalog|ApplicationCatalog|PluginLoader|AssemblyDependencyResolver)\b"
    r"|\b(?:CSharpScript|CSharpCodeProvider)\b"  # compiles and runs C#; a Roslyn compilation needs a load to run
)
#: A PowerShell script loading an assembly.
_SCRIPT_LOAD = re.compile(r"\bAdd-Type\b|\.dll\b", re.IGNORECASE)
#: A solution's website project, whose directory is compiled with no project file.
_WEBSITE = re.compile(
    r"""E24C65DC-7377-472B-9ABA-BC803B73C61A|\bType\s*=\s*["']Website["']""", re.IGNORECASE
)
#: A Razor file a project compiles from outside its directory.
_OUTSIDE_RAZOR = re.compile(r"""\bInclude\s*=\s*["'][^"']*(?:\.\.|\$\()[^"']*(?:\.(?:razor|cshtml)\b|\*\s*["';])""", re.IGNORECASE)


def _razor_link(path: Path) -> bool:
    """Whether ``path`` is a symbolic link to a Razor file or a directory
    holding one; one that cannot be followed counts."""
    if not path.is_symlink():
        return False
    try:
        target = path.resolve()
        found = [target] if target.is_file() else target.rglob("*") if target.is_dir() else ()
        return any(f.suffix.lower() in (".razor", ".cshtml") for f in found)
    except (OSError, RuntimeError):
        return True


def _programs(root: str) -> tuple[bool, list[str]]:
    """Whether the project graph shows every program of the checkout, and the
    C# files holding a ``#:`` directive, each a program of its own
    (:func:`csharp_family.file_app`). It does not when code loads an assembly
    at run time, a C# or Razor file is reached through a symbolic link, a project is
    of a kind the graph does not read (a website a solution lists among them)
    or its name is spelled in another case, or a project compiles a Razor file from outside its directory. Ignored
    files included."""
    from flag_cleanup import csharp_family

    known, apps = not csharp_family._symlinked_source(root), []
    for here, dirs, files in os.walk(root):
        if not known:
            break
        dirs[:] = [d for d in dirs if d not in csharp_family._WALK_SKIPS]
        if any(_razor_link(Path(here, name)) for name in (*dirs, *files)):
            known = False
        for name in files:
            suffix = Path(name).suffix
            lowered = suffix.lower()
            if lowered in _UNREAD_PROGRAMS or (lowered in _MSBUILD_FILES and suffix != lowered) or (
                name.lower() in ("directory.build.props", "directory.build.targets") and not name.startswith("Directory.Build.")
            ):
                known = False
            elif lowered in _CODE or lowered in _MSBUILD_FILES or lowered in (".sln", ".slnx", ".ps1") or (
                name == "launchSettings.json"
            ):
                file = Path(here, name)
                try:
                    text = file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    known = False
                    continue
                if lowered in (".ps1", ".json"):
                    known = known and (_SCRIPT_LOAD if lowered == ".ps1" else _OTHER_LOADS).search(text) is None
                    continue
                if lowered not in _CODE:
                    known = known and _OUTSIDE_RAZOR.search(text) is None and _WEBSITE.search(text) is None
                    continue
                if csharp_family._RUNTIME_LOAD.search(text) or _OTHER_LOADS.search(text):
                    known = False
                if lowered == ".cs" and re.search(r"^\ufeff?\s*#:", text, re.M):
                    apps.append(str(file))
    return known, apps


def _closed(repo_dir: str, accessors: Iterable[str]) -> bool:
    """Condition 2: no read in the checkout takes a value handed to it. A
    read whose SDK the checkout never brings into scope counts unless its
    receiver is proven of another type (:mod:`cs_receiver_types`). A read of
    a private method's parameter every call fixes to values none of which is
    a spelling of the flag (:data:`FLAG_SPELLINGS`, :func:`_parameter_keys`)
    takes no value handed to it."""
    key = FLAG_SPELLINGS.get()

    def judged() -> bool:
        scoped = _scoped_reads(repo_dir, accessors)
        return not variable_key_reads(repo_dir, _read_names(accessors) | scoped, _read_names(accessors) - scoped, key)

    return _once(("closed", repo_dir, frozenset(accessors), key), judged)


def _scoped_reads(repo_dir: str, accessors: Iterable[str]) -> frozenset[str]:
    """The reads condition 2 counts: the configured accessors, and the reads
    of each C# SDK whose origin namespace the checkout may bring into scope
    (:func:`_spelled_namespaces`, related as :func:`_related` relates), with
    OpenFeature's when the checkout uses OpenFeature. A project file that
    cannot be read as XML brings every SDK into scope."""
    from flag_cleanup import cs_receiver_types, openfeature_use, rule_synthesis, sdk_signatures

    names = {rule_synthesis.plain_name(a).rsplit(".", 1)[-1] for a in accessors if a}
    spelled, qualified = _spelled_namespaces(repo_dir)
    items, readable = cs_receiver_types.msbuild_usings(repo_dir)
    spelled |= items

    def in_scope(origin: str) -> bool:
        return not readable or any(_related(n, origin) for n in spelled) or re.search(
            rf"(?<![\w.]){re.escape(origin)}\s*\.", qualified
        ) is not None

    for read in sdk_signatures.CSHARP:
        if any(in_scope(origin) for origin in read.origins):
            names |= set(read.reads)
    if in_scope("OpenFeature") or openfeature_use.repository_extends(repo_dir, "csharp"):
        names |= set(sdk_signatures.OPENFEATURE_READS["csharp"])
    names.discard("")
    return frozenset(names)


_USING = re.compile(
    r"(?<![\w.])(?:global\s+)?using\s+(?:static\s+)?(?:@?\w+\s*=\s*)?(?:global::|@?\w+::)?([\w.]+)"
    r"|(?<![\w.])namespace\s+([\w.]+)"
)


def _spelled_namespaces(repo_dir: str) -> tuple[frozenset[str], str]:
    """The namespaces the checkout's C# and Razor files bring in or declare
    (``using``, ``global using``, ``@using``, ``namespace``; an ``extern
    alias`` qualifier stripped), and its C# and Razor text, where a qualified
    name may spell one. A file that cannot be read is skipped: it cannot
    compile. MSBuild ``<Using>`` items are :func:`cs_receiver_types.msbuild_usings`."""
    memo = source_index.run_memo("cs_mention_sinks.spelled_namespaces")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    spelled: set[str] = set()
    code: list[str] = []
    for source in source_index.files(repo_dir, (".cs", ".razor", ".cshtml"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _USING.finditer(text):
            spelled.add(next(g for g in match.groups() if g))
        code.append(re.sub(r"global::|(?<![\w:])@?\w+::", "", text))
    result = (frozenset(spelled), "\n".join(code))
    if memo is not None:
        memo[key] = result
    return result


def _call_of(argument: Node) -> Node | None:
    """The invocation or construction ``argument`` is an argument of."""
    arguments = argument.parent
    if arguments is None or arguments.type != "argument_list":
        return None
    return arguments.parent


def _into_sink(value: Node, repo_dir: str, reads: frozenset[str]) -> bool:
    """Whether ``value`` is directly an argument of a call :func:`_sink_call`
    accepts."""
    parent = value.parent
    if parent is None or parent.type != "argument":
        return False
    call = _call_of(parent)
    return call is not None and _sink_call(call, repo_dir, reads)


def _sink_call(call: Node, repo_dir: str, reads: frozenset[str]) -> bool:
    if call.type == "invocation_expression":
        function = call.child_by_field_name("function")
        if function is None or function.type != "member_access_expression":
            return False
        name = function.child_by_field_name("name")
        spelled = _method_name(name) if name is not None else ""
        if not spelled or spelled in reads:
            return False
        if spelled in _LOGGER_CALLS and (
            spelled not in _declared_methods(repo_dir) or _ilogger_receiver(function, spelled, repo_dir)
        ):
            return _value_unused(call, scope_ok=spelled == "BeginScope")
        return _value_unused(call) and _external_call(call, function, spelled, repo_dir, reads)
    if call.type == "object_creation_expression":
        thrown = call.parent
        if thrown is None or thrown.type not in ("throw_statement", "throw_expression"):
            return False
        written = call.child_by_field_name("type")
        simple = re.sub(r"<.*", "", _text(written) if written is not None else "", flags=re.S).rsplit(".", 1)[-1]
        return simple.endswith("Exception") and simple not in _declared_types(repo_dir)
    return False


def _is_format(function: Node | None) -> bool:
    if function is None or function.type != "member_access_expression":
        return False
    receiver = function.child_by_field_name("expression")
    name = function.child_by_field_name("name")
    return (
        receiver is not None
        and name is not None
        and _text(name) == "Format"
        and re.sub(r"\s+", "", _text(receiver)) in ("string", "String", "System.String", "global::System.String")
    )


def _declared_methods(repo_dir: str) -> frozenset[str]:
    """Which of the logger call names some ``.cs`` file of the checkout
    declares as a method or local function, read off the text: a type
    written before the name, then a parenthesis. A file that cannot be read
    declares all of them."""
    memo = source_index.run_memo("cs_mention_sinks.declared_methods")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    names = "|".join(sorted(_LOGGER_CALLS))
    declared = re.compile(rf"(?<![\w.])([\w<>\[\],?.]+)\s+({names})\s*(?:<[^<>()]*>)?\s*\(")
    found: set[str] = set()
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found = set(_LOGGER_CALLS)
            break
        for match in declared.finditer(text):
            if match.group(1) not in _NOT_A_TYPE:
                found.add(match.group(2))
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


def _ilogger_receiver(function: Node, spelled: str, repo_dir: str) -> bool:
    """Whether the call's receiver is a name (``_logger``, ``this._logger``)
    whose one declaration, in its file or a base class's file, is typed
    ``ILogger`` or ``ILogger<T>``: then a method of the checkout named like
    the call binds only if it is an extension method (none of that name may
    exist) or ``ILogger`` is the checkout's own type (it may not be)."""
    receiver = function.child_by_field_name("expression")
    if receiver is None:
        return False
    named = re.fullmatch(r"(?:(?:this|base)\.)?([A-Za-z_]\w*)", re.sub(r"\s+", "", _text(receiver)))
    if named is None:
        return False
    declares_ilogger, extensions = _logger_shadows(repo_dir)
    if declares_ilogger or spelled in extensions:
        return False
    root = function
    while root.parent is not None:
        root = root.parent
    source = cs_stub_receivers.with_bases(_text(root), repo_dir)
    declared = cs_stub_receivers._declared_type(named.group(1), source)
    return declared is not None and cs_stub_receivers._simple(declared) == "ILogger"


def _logger_shadows(repo_dir: str) -> tuple[bool, frozenset[str]]:
    """Whether some ``.cs`` file of the checkout declares a type named
    ``ILogger``, and which logger call names it declares as an extension
    method (a ``static`` method whose first parameter is ``this``). A file
    that cannot be read declares both."""
    memo = source_index.run_memo("cs_mention_sinks.logger_shadows")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    names = "|".join(sorted(_LOGGER_CALLS))
    extension = re.compile(rf"\bstatic\b[^;{{}}()=]*?\b({names})\s*(?:<[^<>()]*>)?\s*\(\s*this\b")
    own_type = re.compile(
        r"\b(?:(?:class|interface|struct|enum|record)\s+ILogger\b|delegate\s[^;{}()=]*?\bILogger\s*[<(])"
    )
    declares = False
    found: set[str] = set()
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            declares, found = True, set(_LOGGER_CALLS)
            break
        found.update(extension.findall(text))
        declares = declares or own_type.search(text) is not None
    result = (declares, frozenset(found))
    if memo is not None:
        memo[key] = result
    return result


def _declared_types(repo_dir: str) -> frozenset[str]:
    """The names of every type some ``.cs`` file of the checkout declares
    ending in ``Exception``."""
    memo = source_index.run_memo("cs_mention_sinks.declared_types")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    declared = re.compile(r"\b(?:class|record|struct)\s+(\w*Exception)\b")
    found: set[str] = set()
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.update(declared.findall(text))
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


# --- library calls (b') and the checkout-wide condition --------------------------

#: Types whose call runs code the checkout handed them.
_DELEGATES = frozenset({"Action", "Func", "Predicate", "Delegate", "MulticastDelegate", "EventHandler"})
#: Types that may hold a string and hand it back.
_RETAINERS = frozenset(
    {
        "Lazy", "Task", "ArrayList", "Hashtable", "Queue", "Stack", "SortedList", "StringCollection",
        "StringDictionary", "NameValueCollection", "ListDictionary", "HybridDictionary", "OrderedDictionary",
        "StringBuilder", "IList", "ICollection", "IDictionary", "IEnumerable", "IEnumerator",
    }
)
_HOLDS_A_STRING = frozenset({"string", "String", "System.String", "object", "Object", "System.Object", "dynamic"})
#: Methods that run a delegate.
_RUNS_A_DELEGATE = frozenset({"Invoke", "DynamicInvoke", "BeginInvoke"})
#: Types whose value is never a string.
_NOT_A_STRING = frozenset(
    {
        "bool", "Boolean", "byte", "Byte", "sbyte", "SByte", "char", "Char", "decimal", "Decimal", "double",
        "Double", "float", "Single", "int", "Int32", "uint", "UInt32", "long", "Int64", "ulong", "UInt64",
        "short", "Int16", "ushort", "UInt16", "nint", "nuint", "Guid", "DateTime", "DateTimeOffset",
        "TimeSpan", "DateOnly", "TimeOnly",
    }
)
_MOCK_ANSWERS = frozenset(
    {"Returns", "ReturnsAsync", "ReturnsForAnyArgs", "ReturnsNull", "ReturnsNullForAnyArgs", "Throws",
     "ThrowsAsync", "ThrowsForAnyArgs", "AndDoes", "ReturnsLazily"}
)
_MOCK_CHECKS = frozenset({"Received", "DidNotReceive", "ReceivedWithAnyArgs", "DidNotReceiveWithAnyArgs"})
_MOCK_LAMBDA_TAKERS = frozenset(
    {"Setup", "SetupGet", "SetupSequence", "SetupProperty", "Verify", "VerifyGet", "CallTo", "When"}
)
_MATCHERS = re.compile(
    r"(?:Arg\s*\.\s*(?:Any|Is|Do|Compat\s*\.\s*\w+)|It\s*\.\s*(?:IsAny|Is|IsNotNull|IsRegex|IsIn|IsNotIn)"
    r")\s*<[^<>()]*>\s*\(.*\)|A\s*<[^<>()]*>\s*\.\s*(?:_|Ignored|That\b.*)",
    re.S,
)


def _read_names(accessors: Iterable[str]) -> frozenset[str]:
    """The method names that read a flag: the configured accessors and every
    SDK's boolean read."""
    from flag_cleanup import rule_synthesis, sdk_signatures

    names = {rule_synthesis.plain_name(a).rsplit(".", 1)[-1] for a in accessors if a}
    names |= {method for read in sdk_signatures.CSHARP for method in read.reads}
    names |= sdk_signatures.OPENFEATURE_READS["csharp"]
    names.discard("")
    return frozenset(names)


def _method_name(node: Node) -> str:
    if node.type == "generic_name":
        node = next((c for c in node.named_children if c.type == "identifier"), node)
    return _text(node) if node.type == "identifier" else ""


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _value_unused(call: Node, scope_ok: bool = False) -> bool:
    """Whether the call's value goes nowhere but a condition: a statement of
    its own (through ``await``), the ``=>`` body of a ``void`` member, or a
    test (``if``, ``while``, ``do``, ``?:``, through ``!``, ``&&``, ``||`` and
    parentheses). ``scope_ok``: a ``using`` may also hold it (a logger scope)."""
    value = call
    if value.parent is not None and value.parent.type == "await_expression":
        value = value.parent
    parent = value.parent
    if parent is None:
        return False
    if parent.type == "expression_statement":
        return True
    if parent.type == "arrow_expression_clause":
        member = parent.parent
        if member is None or member.type not in ("method_declaration", "local_function_statement"):
            return False
        written = member.child_by_field_name("returns" if member.type == "method_declaration" else "type")
        return written is not None and _text(written) == "void"
    if scope_ok and parent.type == "using_statement":
        return True
    if scope_ok and parent.type == "equals_value_clause":
        declarator = parent.parent
        declaration = declarator.parent if declarator is not None else None
        statement = declaration.parent if declaration is not None else None
        if statement is not None and statement.type == "local_declaration_statement" and any(
            c.type == "using" or _text(c) == "using" for c in statement.children
        ):
            return True
    while parent is not None and (
        parent.type == "parenthesized_expression"
        or parent.type == "prefix_unary_expression" and _text(parent).lstrip().startswith("!")
        or parent.type == "binary_expression"
        and _text(parent.child_by_field_name("operator") or parent) in ("&&", "||")
    ):
        value, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type in ("if_statement", "while_statement", "do_statement", "conditional_expression"):
        condition = parent.child_by_field_name("condition")
        return condition is not None and condition.id == value.id
    return False


def _rebound(name: str, text: str) -> bool:
    """Whether the file binds ``name`` somewhere its declared type does not
    say: a ``var`` or a lambda parameter."""
    spelled = re.escape(name)
    return (
        re.search(rf"\bvar\s+@?{spelled}\b", text) is not None
        or re.search(rf"(?<![\w.])@?{spelled}\s*=>", text) is not None
        or re.search(rf"\(\s*(?:[^()]*,\s*)?@?{spelled}\s*(?:,[^()]*)?\)\s*=>", text) is not None
    )


def _external_call(call: Node, function: Node, method: str, repo_dir: str, reads: frozenset[str]) -> bool:
    """(b') ``receiver.method(…)`` where ``receiver`` is a name declared with
    a type the checkout does not declare, derive from or implement, outside
    every accessor's namespace, and ``method`` is neither a delegate's run
    nor an extension method the checkout declares."""
    if method in _RUNS_A_DELEGATE or method in _extension_methods(repo_dir):
        return False
    receiver = function.child_by_field_name("expression")
    if receiver is None:
        return False
    named = re.fullmatch(r"(?:this\.)?@?([A-Za-z_]\w*)", re.sub(r"\s+", "", _text(receiver)))
    if named is None:
        return False
    text = _text(_root(function))
    if _rebound(named.group(1), text):
        return False
    written = cs_stub_receivers._declared_type(named.group(1), cs_stub_receivers.with_bases(text, repo_dir))
    if written is None:
        return False
    simple = cs_stub_receivers._simple(written)
    if simple in ("dynamic", "object", "Object", "var", "ILogger") or simple in _DELEGATES | _RETAINERS:
        return False
    arguments = re.search(r"<(.*)>", written, re.S)
    if arguments is not None and any(
        re.sub(r"\s+", "", a).rstrip("?") in _HOLDS_A_STRING | _type_parameters(text)
        for a in re.split(r"[<>,]", arguments.group(1))
    ):
        return False
    if simple in _type_parameters(text):
        return False
    index = cs_stub_receivers._type_index(repo_dir)
    if simple in index or any(simple in bases for entries in index.values() for _path, bases in entries):
        return False
    owned, namespaces = _accessor_types(repo_dir, reads)
    if simple in owned:
        return False
    plain = re.sub(r"<.*", "", written, flags=re.S).replace("global::", "")
    if "." in plain:
        candidates = {plain.rsplit(".", 1)[0]}
    else:
        candidates = set(re.findall(r"^\s*(?:global\s+)?using\s+(?:static\s+)?([\w.]+)\s*;", text, re.M))
        for space in re.findall(r"^\s*namespace\s+([\w.]+)", text, re.M):
            parts = space.split(".")
            candidates |= {".".join(parts[:i]) for i in range(1, len(parts) + 1)}
    return not any(_related(c, n) for c in candidates for n in namespaces)


def _related(a: str, b: str) -> bool:
    """``a`` and ``b`` are the same namespace, or one holds the other (also
    when ``a`` is spelled from inside a parent of ``b``)."""
    return a == b or a.startswith(b + ".") or b.startswith(a + ".") or a.endswith("." + b) or b.endswith("." + a)


def _type_parameters(text: str) -> frozenset[str]:
    found: set[str] = set()
    for match in re.finditer(r"\b\w+\s*<([^<>(){};=]*)>\s*(?:\(|\bwhere\b|:|\{)", text):
        for part in match.group(1).split(","):
            part = re.sub(r"^\s*(?:in|out)\s+", "", part).strip()
            if re.fullmatch(r"[A-Za-z_]\w*", part):
                found.add(part)
    return frozenset(found)


def _accessor_types(repo_dir: str, reads: frozenset[str]) -> tuple[frozenset[str], frozenset[str]]:
    """``(types, namespaces)`` an accessor may live in: the SDKs' read types
    and namespaces, the checkout's types declaring a read (and their bases),
    with their files' namespaces and the qualifiers their bases are spelled
    with, and the declared type of every receiver a read is called on, with
    its namespace (its qualifier, or every namespace its file imports)."""
    from flag_cleanup import sdk_signatures

    memo = source_index.run_memo("cs_mention_sinks.accessor_types")
    key = (source_index.checkout_root(repo_dir), reads)
    if memo is not None and key in memo:
        return memo[key]
    types: set[str] = {r.type_name for r in sdk_signatures.CSHARP}
    namespaces: set[str] = {o for r in sdk_signatures.CSHARP for o in r.origins}
    declaring = cs_stub_receivers.declaring_types(repo_dir, tuple(sorted(reads)))
    types |= declaring
    names = "|".join(re.escape(r) for r in sorted(reads, key=len, reverse=True))
    declared = re.compile(rf"\b(?:{names})\s*(?:<[^<>()]*>)?\s*\(")
    called = re.compile(rf"(?:(?<![\w.])(?:this\s*\.\s*)?@?([A-Za-z_]\w*))\s*\??\.\s*(?:{names})\s*(?:<[^<>()]*>)?\s*\(")
    index = cs_stub_receivers._type_index(repo_dir)
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not declared.search(text):
            continue
        if any(re.search(rf"\b(?:class|interface|struct|record)\s+{re.escape(h)}\b", text) for h in declaring):
            namespaces.update(re.findall(r"^\s*namespace\s+([\w.]+)", text, re.M))
            for match in cs_stub_receivers._TYPE_HEAD.finditer(text):
                for base in cs_stub_receivers._split_bases(match.group(2) or ""):
                    plain = re.sub(r"<.*", "", base, flags=re.S).replace("global::", "").strip()
                    if "." in plain:
                        namespaces.add(plain.rsplit(".", 1)[0])
        receivers = {m.group(1) for m in called.finditer(text)}
        if receivers:
            context = cs_stub_receivers.with_bases(text, repo_dir)
            for receiver in receivers:
                written = cs_stub_receivers._declared_type(receiver, context)
                if written is None:
                    continue
                simple = cs_stub_receivers._simple(written)
                if simple == "ILogger":
                    continue
                types.add(simple)
                plain = re.sub(r"<.*", "", written, flags=re.S).replace("global::", "")
                if "." in plain:
                    namespaces.add(plain.rsplit(".", 1)[0])
                elif simple not in index:
                    namespaces.update(re.findall(r"^\s*(?:global\s+)?using\s+([\w.]+)\s*;", text, re.M))
    namespaces.discard("")
    result = (frozenset(types), frozenset(namespaces))
    if memo is not None:
        memo[key] = result
    return result


def _extension_methods(repo_dir: str) -> frozenset[str]:
    """Every method name the checkout declares as an extension method."""
    memo = source_index.run_memo("cs_mention_sinks.extension_methods")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    extension = re.compile(r"\bstatic\b[^;{}()=]*?\b([A-Za-z_]\w*)\s*(?:<[^<>()]*>)?\s*\(\s*this\b")
    found: set[str] = set()
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.update(extension.findall(text))
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


def _custom_handlers(repo_dir: str) -> bool:
    """Whether the checkout declares an interpolated string handler (a hole
    passed to one runs its code)."""
    memo = source_index.run_memo("cs_mention_sinks.custom_handlers")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    found = False
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found = True
            break
        if "InterpolatedStringHandler" in text:
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def variable_key_reads(
    repo_dir: str, reads: frozenset[str], typed: frozenset[str] = frozenset(), key: frozenset[str] | None = None
) -> list[str]:
    """``path:line`` of every call of a read in the checkout's C# and Razor
    whose key argument may be a value handed to it (a parameter, local,
    field, property, interpolation, concatenation, anything but a string
    literal, ``null``/``default``, a string constant, or a name or member
    typed with a type that is never a string), outside a type that itself
    declares a read (the accessor's own implementation), a test double's
    setup or verification, and a call on a receiver declared ``ILogger``.
    A read named in ``typed`` is skipped where its receiver is proven of a
    type holding no SDK read (:func:`cs_receiver_types.proven`), and never
    counts as declaring the type it is called in an accessor's
    implementation. A read whose name the checkout declares as an extension
    method (:func:`_extension_names`) may be that extension on any receiver,
    handing it the key: neither the receiver proof nor the ``ILogger`` test
    skips it, and its receiver is one more key argument, so it is skipped
    only when the receiver and every argument are fixed. A file that cannot
    be read or parsed is listed whole.

    A key argument that is a parameter of the private method the read is
    directly in, which every call of the method fixes (:func:`_parameter_keys`),
    is skipped when ``key`` (the values the flag's key may be) is given and
    none of those values is in it."""
    return [site for site, fixed in _key_sites(repo_dir, reads, typed)
            if fixed is None or key is None or fixed & key]


def _key_sites(repo_dir: str, reads: frozenset[str], typed: frozenset[str]) -> list[tuple[str, frozenset[str] | None]]:
    """Each site :func:`variable_key_reads` may list, with the keys its
    argument is fixed to by :func:`_parameter_keys` (``None``: any value)."""
    from flag_cleanup import cs_receiver_types, wrapper_csharp

    memo = source_index.run_memo("cs_mention_sinks.key_sites")
    key = (source_index.checkout_root(repo_dir), reads, typed)
    implementing = reads - typed
    if memo is not None and key in memo:
        return memo[key]
    extended = _extension_names(repo_dir, reads)
    names = "|".join(re.escape(r) for r in sorted(reads, key=len, reverse=True))
    call = re.compile(rf"(?<![\w$])(?:{names})\s*(?:<[^<>()]*>)?\s*\(")
    found: list[tuple[str, frozenset[str] | None]] = []
    for source in source_index.files(repo_dir, (".cs", ".razor", ".cshtml"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found.append((str(source.path), None))
            continue
        if not call.search(text):
            continue
        if not str(source.path).endswith(".cs"):
            for match in call.finditer(text):
                argument = _first_argument_text(text, match.end() - 1)
                if re.match(r"\w+", match.group()).group() in extended or (
                    argument is not None and not _fixed_text(argument, repo_dir)
                ):
                    found.append((f"{source.path}:{text.count(chr(10), 0, match.start()) + 1}", None))
            continue
        root = wrapper_csharp.parse(text)
        if root.has_error:
            found.append((str(source.path), None))
            continue
        context: str | None = None
        for node in _walk(root):
            if node.type != "invocation_expression":
                continue
            function = node.child_by_field_name("function")
            if function is None:
                continue
            receiver, named = cs_receiver_types.call_parts(node)
            if named is None:
                named = function
            name = _method_name(named)
            if name not in reads:
                continue
            if _in_reading_type(node, implementing) or _in_mock(node):
                continue
            if receiver is not None and name not in extended:
                flat = re.sub(r"\s+", "", _text(receiver)) if receiver is not None else ""
                plain = re.fullmatch(r"(?:this\.)?@?([A-Za-z_]\w*)", flat)
                if plain is not None:
                    if context is None:
                        context = cs_stub_receivers.with_bases(text, repo_dir)
                    written = cs_stub_receivers._declared_type(plain.group(1), context)
                    if written is not None and cs_stub_receivers._simple(written) == "ILogger":
                        continue
            arguments = node.child_by_field_name("arguments")
            given = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "argument"]
            if context is None:
                context = cs_stub_receivers.with_bases(text, repo_dir)
            if name in extended:
                values = [a.named_children[-1] if a.named_children else None for a in given]
                if receiver is not None:
                    values.append(receiver)
                if values and all(v is not None and _fixed(v, context, repo_dir) for v in values):
                    continue
                found.append((f"{source.path}:{node.start_point[0] + 1}", None))
                continue
            if not given:
                continue
            value = given[0].named_children[-1] if given[0].named_children else None
            if value is not None and _fixed(value, context, repo_dir):
                continue
            if name in typed and cs_receiver_types.proven(receiver, str(source.path), repo_dir):
                continue
            found.append((f"{source.path}:{node.start_point[0] + 1}",
                          _parameter_keys(value, repo_dir) if value is not None else None))
    if memo is not None:
        memo[key] = found
    return found


def _text_of(node: Node | None) -> str:
    return _text(node) if node is not None else ""


#: Nodes a parameter's name may be bound by instead of the method's.
_FUNCTIONS = frozenset({
    "method_declaration", "local_function_statement", "lambda_expression", "anonymous_method_expression",
    "constructor_declaration", "destructor_declaration", "operator_declaration", "conversion_operator_declaration",
    "accessor_declaration", "property_declaration", "indexer_declaration", "event_declaration",
})
_TYPE_DECLARATIONS = frozenset({"class_declaration", "struct_declaration", "record_declaration",
                                "record_struct_declaration", "interface_declaration"})
#: A ``null``/``default`` key: never a flag's.
_NO_KEY = "\x00"


def _parameter_keys(value: Node, repo_dir: str) -> frozenset[str] | None:
    """The keys a read's argument ``value`` may hold when it is a parameter
    ``p`` of the method ``M`` the read is directly in, or ``None`` when it may
    hold any. Closed: ``M`` is ``private`` (not ``private protected``), not
    ``partial``/``extern``/``abstract``, in a type no enclosing declaration
    of which is ``partial`` (every call is then in that type's text, nested
    types included); ``p`` has no modifier (``this``, ``ref``, ``out``,
    ``in``, ``params``) and is never written (:func:`cs_gate_tests._reassigned`,
    lambdas included), and no parameter of ``M`` is ``params``; the type's
    text spells ``M`` only as a declaration of that name, inside ``nameof``,
    or as the method of a call (never a method group, delegate or
    conditional access); no C# string or ``nameof`` of the checkout spells
    ``M``, and no ``typeof`` names the type (no reflection reaches it); and
    every call ``M`` may bind by arity and argument names passes at ``p``'s
    position, positionally or by name, or leaves to ``p``'s default, a value
    :func:`_key_values` reads."""
    from flag_cleanup.cs_gate_tests import _reassigned
    from flag_cleanup.method_param_csharp import _string_spells

    if value.type != "identifier":
        return None
    name = _text(value).lstrip("@")
    method = value.parent
    while method is not None and method.type not in _FUNCTIONS:
        method = method.parent
    if method is None or method.type != "method_declaration":
        return None
    modifiers = {_text(m) for m in method.children if m.type == "modifier"}
    if "private" not in modifiers or modifiers & {"protected", "partial", "extern", "abstract", "virtual", "override"}:
        return None
    listed = method.child_by_field_name("parameters")
    if listed is None or any(c.type not in ("parameter", "comment") for c in listed.named_children) or any(
            not c.is_named and _text(c) in ("params", "__arglist") for c in listed.children):
        return None  # a ``params`` array binds any number of arguments
    parameters = [p for p in listed.named_children if p.type == "parameter"]
    if any(c.type == "attribute_list" for p in parameters for c in p.children):
        return None  # ``[Optional]`` and the like change which calls bind
    names = [_text_of(p.child_by_field_name("name")).lstrip("@") for p in parameters]
    if name not in names:
        return None
    index = names.index(name)
    if _parameter_modifiers(parameters[index]) or _reassigned(method, name):
        return None
    owner = method.parent
    while owner is not None and owner.type not in _TYPE_DECLARATIONS:
        owner = owner.parent
    if owner is None or owner.type == "interface_declaration":
        return None
    enclosing = owner
    while enclosing is not None:
        if enclosing.type in _TYPE_DECLARATIONS and any(
                _text(m) == "partial" for m in enclosing.children if m.type == "modifier"):
            return None
        enclosing = enclosing.parent
    method_name = _text_of(method.child_by_field_name("name")).lstrip("@")
    owner_name = _text_of(owner.child_by_field_name("name")).lstrip("@")
    calls = _private_method_calls(owner, method_name)
    if calls is None or _string_spells(repo_dir, method_name) or _reflected(repo_dir, method_name, owner_name):
        return None
    extension = bool(parameters) and "this" in _parameter_modifiers(parameters[0])
    keys: set[str] = set()
    for call, receiver in calls:
        forms = [parameters] if not (extension and receiver is not None) else [parameters[1:]] + (
            [parameters] if re.fullmatch(rf"(?:@?\w+\.)*@?{re.escape(owner_name)}",
                                         re.sub(r"\s+", "", _text(receiver))) else [])
        for form in forms:
            bound = _bind_arguments(call, form)
            if bound is _NOT_APPLICABLE:
                continue
            if bound is None or parameters[index] not in form:
                return None
            given = bound[form.index(parameters[index])]
            if given is None:
                given = _default(parameters[index])
            found = _key_values(given, repo_dir) if given is not None else None
            if found is None:
                return None
            keys |= found
    return frozenset(keys)


_NOT_APPLICABLE = object()


def _default(parameter: Node) -> Node | None:
    """A parameter's default value (the expression after its ``=``)."""
    after = False
    for child in parameter.children:
        if after and child.is_named:
            return child
        after = after or (not child.is_named and _text(child) == "=")
    return None


def _parameter_modifiers(parameter: Node) -> set[str]:
    return {_text(c) for c in parameter.children if c.type in ("modifier", "parameter_modifier")} | {
        _text(c) for c in parameter.children if not c.is_named and _text(c) in ("this", "ref", "out", "in", "params")}


def _bind_arguments(call: Node, form: list[Node]):
    """The argument expression bound to each parameter of ``form`` (``None``
    for one left to its default), :data:`_NOT_APPLICABLE` when the call
    cannot bind a method of that parameter list, or ``None`` when its
    binding is unclear."""
    arguments = call.child_by_field_name("arguments")
    given = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "argument"]
    names = [_text_of(p.child_by_field_name("name")).lstrip("@") for p in form]
    bound: list[Node | None] = [None] * len(form)
    for position, argument in enumerate(given):
        label = argument.child_by_field_name("name") or next(
            (c for c in argument.named_children if c.type == "name_colon"), None)
        value = argument.named_children[-1] if argument.named_children else None
        if label is not None:
            spelled = re.sub(r"[\s:@]", "", _text(label))
            if spelled not in names:
                return _NOT_APPLICABLE
            slot = names.index(spelled)
        else:
            if position >= len(form):
                return _NOT_APPLICABLE
            slot = position
        if bound[slot] is not None:
            return None
        bound[slot] = value
    for parameter, value in zip(form, bound):
        if value is None and _default(parameter) is None:
            return _NOT_APPLICABLE
    return bound


def _private_method_calls(owner: Node, name: str) -> list[tuple[Node, Node | None]] | None:
    """Every call in ``owner``'s text that may be of its private method
    ``name``, with its receiver; ``None`` when ``name`` is spelled there
    otherwise (a method group, a delegate, a conditional access)."""
    calls: list[tuple[Node, Node | None]] = []
    for node in _walk(owner):
        if node.type != "identifier" or _text(node).lstrip("@") != name:
            continue
        parent = node.parent
        if parent is None:
            return None
        if parent.type == "method_declaration" and parent.child_by_field_name("name") == node:
            continue
        holder = node
        if parent.type == "generic_name":
            holder, parent = parent, parent.parent
            if parent is None:
                return None
        if _inside_nameof(holder):
            continue
        receiver = None
        if parent.type == "member_access_expression" and parent.child_by_field_name("name") == holder:
            receiver = parent.child_by_field_name("expression")
            holder, parent = parent, parent.parent
        if parent is None or parent.type != "invocation_expression" or parent.child_by_field_name("function") != holder:
            return None
        calls.append((parent, receiver))
    return calls


def _inside_nameof(node: Node) -> bool:
    current = node.parent
    while current is not None and current.type in ("argument", "argument_list", "member_access_expression",
                                                    "qualified_name", "generic_name"):
        if current.type == "argument_list":
            call = current.parent
            function = call.child_by_field_name("function") if call is not None else None
            return call is not None and call.type == "invocation_expression" and function is not None \
                and _text(function) == "nameof"
        current = current.parent
    return False


def _reflected(repo_dir: str, method: str, owner: str) -> bool:
    """Whether reflection may reach a method by name: a ``nameof`` spelling
    ``method``, or a ``typeof`` naming ``owner``, in any C# file of the
    checkout (comments included), or a file that cannot be read."""
    named = re.compile(rf"\bnameof\s*\([^()]*(?<![\w@])@?{re.escape(method)}(?!\w)")
    typed = re.compile(rf"\btypeof\s*\(\s*(?:global::)?(?:@?\w+\s*\.\s*)*@?{re.escape(owner)}\s*[)<]")
    for source in source_index.files(repo_dir, (".cs", ".razor", ".cshtml"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        if (method in text and named.search(text)) or (owner in text and typed.search(text)):
            return True
    return False


def _key_values(value: Node | None, repo_dir: str) -> frozenset[str] | None:
    """The one string a key expression is, as a set, or ``None`` when it may
    be anything else. Closed: a regular string literal (no ``@``, ``$``,
    raw or ``u8`` form; standard escapes decoded); ``null``/``default``
    (:data:`_NO_KEY`); ``nameof(X)`` (X's last name); ``T.N`` or
    ``Outer.T.N`` where ``T`` is the one type of its name the checkout
    declares and declares ``N`` once, as a ``const string``/``string?`` set
    to a regular literal (:func:`_qualified_const`); or a bare ``N`` that
    nothing in its member binds and the enclosing types, or a ``using
    static`` type, declare so (:func:`_bare_const`)."""
    while value is not None and value.type == "parenthesized_expression" and len(value.named_children) == 1:
        value = value.named_children[0]
    if value is None:
        return None
    flat = re.sub(r"\s+", "", _text(value))
    if value.type == "null_literal" or (value.type == "default_expression" and flat == "default"):
        return frozenset({_NO_KEY})
    if value.type == "string_literal":
        decoded = _regular_literal(_text(value))
        return frozenset({decoded}) if decoded is not None else None
    if value.type == "invocation_expression":
        function = value.child_by_field_name("function")
        inside = re.fullmatch(r"nameof\((?:@?\w+(?:<[^()]*>)?\.)*@?(\w+)(?:<[^()]*>)?\)", flat)
        if function is not None and function.type == "identifier" and _text(function) == "nameof" and inside:
            return frozenset({inside.group(1)})
        return None
    if value.type == "member_access_expression" and re.fullmatch(r"(?:global::)?@?\w+(?:\.@?\w+)+", flat):
        return _qualified_const(value, flat, repo_dir)
    if value.type == "identifier":
        return _bare_const(value, flat.lstrip("@"), repo_dir)
    return None


_ESCAPES = {"'": "'", '"': '"', "\\": "\\", "0": "\0", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n",
            "r": "\r", "t": "\t", "v": "\v"}


def _regular_literal(spelled: str) -> str | None:
    """The value of a regular C# string literal ``"…"``, or ``None`` for any
    other form or an escape it cannot read."""
    if not re.fullmatch(r'"(?:[^"\\\n]|\\.)*"', spelled):
        return None
    body, out, i = spelled[1:-1], [], 0
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        code = body[i + 1]
        if code in _ESCAPES:
            out.append(_ESCAPES[code])
            i += 2
        elif code in "uU":
            width = 4 if code == "u" else 8
            digits = body[i + 2:i + 2 + width]
            if not re.fullmatch(rf"[0-9A-Fa-f]{{{width}}}", digits) or int(digits, 16) > 0x10FFFF:
                return None
            out.append(chr(int(digits, 16)))
            i += 2 + width
        elif code == "x":
            digits = re.match(r"[0-9A-Fa-f]{1,4}", body[i + 2:])
            if digits is None:
                return None
            out.append(chr(int(digits.group(), 16)))
            i += 2 + len(digits.group())
        else:
            return None
    return "".join(out)


#: Node types under which an identifier names something a member binds.
_BINDERS = frozenset({
    "variable_declarator", "parameter", "catch_declaration", "local_function_statement", "from_clause",
    "let_clause", "join_clause", "join_into_clause", "query_continuation", "declaration_pattern",
    "declaration_expression", "foreach_statement", "tuple_element", "type_parameter", "labeled_statement",
})


def _bound_in_member(value: Node, name: str) -> bool | None:
    """Whether the member around ``value`` binds ``name`` (a parameter,
    local, lambda parameter, pattern, range or ``foreach`` variable, local
    function or type parameter); ``None`` outside any member of a type."""
    member = value
    while member.parent is not None and member.parent.type != "declaration_list":
        if member.parent.type == "compilation_unit":
            return None
        member = member.parent
    if member.parent is None:
        return None
    for node in _walk(member):
        if node.type in ("implicit_parameter", "single_variable_designation") and _text(node).lstrip("@") == name:
            return True
        if node.type != "identifier" or _text(node).lstrip("@") != name or node.parent is None:
            continue
        parent = node.parent
        if parent.type in ("type_parameter", "labeled_statement"):
            return True
        if parent.type in _BINDERS:
            named = parent.child_by_field_name("left" if parent.type == "foreach_statement" else "name")
            if named is None or named == node:
                return True  # a query clause, or the name declared
    return False


def _owners(node: Node) -> list[Node]:
    """The type declarations around ``node``, innermost first."""
    found, current = [], node.parent
    while current is not None:
        if current.type in _TYPE_DECLARATIONS or current.type == "enum_declaration":
            found.append(current)
        current = current.parent
    return found


def _members_named(owner: Node, name: str) -> list[Node]:
    """Every member of the type declaration ``owner`` named ``name``: a field
    or event declarator, a property, method, event, nested type, enum member."""
    body = owner.child_by_field_name("body")
    found = []
    for member in body.named_children if body is not None else ():
        if member.type in ("field_declaration", "event_field_declaration"):
            declaration = next((c for c in member.named_children if c.type == "variable_declaration"), None)
            for declarator in declaration.named_children if declaration is not None else ():
                if declarator.type == "variable_declarator" and \
                        _text_of(declarator.child_by_field_name("name")).lstrip("@") == name:
                    found.append(declarator)
        elif _text_of(member.child_by_field_name("name")).lstrip("@") == name:
            found.append(member)
    parameters = owner.child_by_field_name("parameters") or next(
        (c for c in owner.children if c.type == "parameter_list"), None)
    for parameter in parameters.named_children if parameters is not None else ():
        if parameter.type == "parameter" and _text_of(parameter.child_by_field_name("name")).lstrip("@") == name:
            found.append(parameter)
    return found


def _const_literal(declarator: Node) -> str | None:
    """The value of a ``const string``/``string?`` declarator set to one
    regular string literal, or ``None``."""
    declaration = declarator.parent
    field = declaration.parent if declaration is not None else None
    if declarator.type != "variable_declarator" or field is None or field.type != "field_declaration":
        return None
    if not any(m.type == "modifier" and _text(m) == "const" for m in field.children):
        return None
    if re.sub(r"\s+", "", _text_of(declaration.child_by_field_name("type"))) not in ("string", "string?"):
        return None
    values = [c for c in declarator.named_children if c != declarator.child_by_field_name("name")]
    if len(values) != 1 or values[0].type != "string_literal":
        return None
    return _regular_literal(_text(values[0]))


def _checkout_type(name: str, repo_dir: str) -> Node | None:
    """The one declaration of a type named ``name`` in the checkout's C#, or
    ``None`` when there are none or several (or a file may hide one)."""
    from flag_cleanup import wrapper_csharp

    memo = source_index.run_memo("cs_mention_sinks.checkout_type")
    key = (source_index.checkout_root(repo_dir), name)
    if memo is not None and key in memo:
        return memo[key]
    head = re.compile(rf"\b(?:class|struct|interface|record|enum|delegate)\b[^;{{}}()]*?(?<![\w@])@?{re.escape(name)}(?!\w)")
    found: list[Node] = []
    broken = False
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            broken = True
            break
        if name not in text or not head.search(text):
            continue
        root = wrapper_csharp.parse(text)
        if root.has_error:
            broken = True
            break
        found.extend(n for n in _walk(root) if n.type in _TYPE_DECLARATIONS | {"enum_declaration", "delegate_declaration"}
                     and _text_of(n.child_by_field_name("name")).lstrip("@") == name)
    result = found[0] if not broken and len(found) == 1 else None
    if memo is not None:
        memo[key] = result
    return result


def _qualified_const(value: Node, flat: str, repo_dir: str) -> frozenset[str] | None:
    """``T.N``, ``Outer.T.N`` or ``Ns.….T.N`` (``global::`` allowed): the
    value of ``N`` when, closed by construction, the leading segments spell
    exactly the enclosing types (outermost first) of the one declaration of
    ``T`` in the checkout, optionally after its exact namespace; ``T``
    declares ``N`` once, as a regular ``const string`` literal; no segment
    but ``N`` is declared anywhere in the checkout as a member, local or
    parameter (:func:`_declared_as_value`: no ``Color Color`` binding, no
    inherited member hiding the type); no type around the read has a base
    list; and no ``using`` alias in any C# file nor MSBuild ``<Using Alias>``
    spells the head (:func:`_aliased`); and no file whose build generates a
    type named after it is named like a segment (:func:`_generated_type_stems`:
    a ``Names.razor`` component is a type ``Names`` the C# parse never sees);
    and nothing in the checkout generates a type named by metadata rather
    than by its file (:func:`_types_named_by_metadata`)."""
    spelled = flat[len("global::"):] if flat.startswith("global::") else flat
    if "::" in spelled or not re.fullmatch(r"@?\w+(?:\.@?\w+)+", spelled):
        return None
    parts = [p.lstrip("@") for p in spelled.split(".")]
    if parts[0] in ("this", "base"):
        return None
    *path, member = parts
    if any(any(c.type == "base_list" for c in o.children) for o in _owners(value)):
        return None
    if any(_declared_as_value(segment, repo_dir) for segment in path) or _aliased(parts[0], repo_dir):
        return None
    if _generated_type_stems(repo_dir) & set(path) or _types_named_by_metadata(repo_dir):
        return None
    owner = _checkout_type(path[-1], repo_dir)
    if owner is None:
        return None
    outer = [_text_of(o.child_by_field_name("name")).lstrip("@") for o in reversed(_owners(owner))]
    namespace = _namespace_of(owner)
    leading = path[:-1]
    if leading != outer and (namespace is None or leading != namespace + outer):
        return None
    declared = _members_named(owner, member)
    if len(declared) != 1:
        return None
    literal = _const_literal(declared[0])
    return frozenset({literal}) if literal is not None else None


def _namespace_of(declaration: Node) -> list[str] | None:
    """The namespace a type is declared in, as segments (``[]`` for the
    global one), or ``None`` when it cannot be read."""
    segments: list[str] = []
    current = declaration.parent
    while current is not None:
        if current.type in ("namespace_declaration", "file_scoped_namespace_declaration"):
            name = current.child_by_field_name("name")
            if name is None:
                return None
            segments = [p.lstrip("@") for p in re.sub(r"\s+", "", _text(name)).split(".")] + segments
        current = current.parent
    if declaration.parent is not None:
        root = declaration
        while root.parent is not None:
            root = root.parent
        scoped = [n for n in root.children if n.type == "file_scoped_namespace_declaration"]
        if scoped and not any(n == s for s in scoped for n in _ancestors(declaration)):
            name = scoped[0].child_by_field_name("name")
            if name is None:
                return None
            segments = [p.lstrip("@") for p in re.sub(r"\s+", "", _text(name)).split(".")] + segments
    return segments


def _ancestors(node: Node) -> list[Node]:
    found, current = [], node.parent
    while current is not None:
        found.append(current)
        current = current.parent
    return found


#: Node types whose ``name`` declares a value or member of that name.
_VALUE_NAMES = frozenset({
    "variable_declarator", "parameter", "property_declaration", "event_declaration", "method_declaration",
    "local_function_statement", "catch_declaration", "declaration_pattern", "declaration_expression",
    "enum_member_declaration", "tuple_element",
})


def _declared_as_value(name: str, repo_dir: str) -> bool:
    """Whether any C# file of the checkout may declare ``name`` as a field,
    property, event, method, local, parameter (a primary constructor's
    included), lambda, pattern, range or ``foreach`` variable. A file that
    cannot be read may; a Razor file, or a C# file that does not parse, may
    unless every spelling of ``name`` in it is followed by ``.``, which no
    declared name ever is (a ``@code`` member is in scope in the component's
    ``.razor.cs`` half)."""
    from flag_cleanup import wrapper_csharp

    memo = source_index.run_memo("cs_mention_sinks.declared_as_value")
    key = (source_index.checkout_root(repo_dir), name)
    if memo is not None and key in memo:
        return memo[key]
    word = re.compile(rf"(?<![\w@])@?{re.escape(name)}(?!\w)")
    undotted = re.compile(rf"(?<![\w@])@?{re.escape(name)}(?!\w)(?!\s*\.)")
    found = False
    for source in source_index.files(repo_dir, (".cs", ".razor", ".cshtml"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found = True
            break
        if name not in text or not word.search(text):
            continue
        if not str(source.path).endswith(".cs"):
            if undotted.search(text):
                found = True
                break
            continue
        root = wrapper_csharp.parse(text)
        if root.has_error:
            if undotted.search(text):
                found = True
                break
            continue
        for node in _walk(root):
            if node.type in ("implicit_parameter", "single_variable_designation") and _text(node).lstrip("@") == name:
                found = True
                break
            if node.type != "identifier" or _text(node).lstrip("@") != name or node.parent is None:
                continue
            parent = node.parent
            if parent.type in _VALUE_NAMES and parent.child_by_field_name("name") == node:
                found = True
                break
            if parent.type in ("from_clause", "let_clause", "join_clause", "join_into_clause", "query_continuation"):
                found = True
                break
            if parent.type == "foreach_statement" and parent.child_by_field_name("left") == node:
                found = True
                break
        if found:
            break
    if memo is not None:
        memo[key] = found
    return found


#: Suffixes of files whose build generates a type named after the file:
#: Razor components and pages, resources. (Any XAML file refuses outright:
#: :func:`_types_named_by_metadata`.)
_GENERATING = (".razor", ".cshtml", ".resx")


def _generated_type_stems(repo_dir: str) -> frozenset[str]:
    """The stems (the file name up to its first ``.``, case kept) of every
    file in the checkout, ignored ones included, whose build generates a
    type named after it, and of every ``.Designer.cs`` file."""
    memo = source_index.run_memo("cs_mention_sinks.generated_type_stems")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    stems = frozenset(
        Path(source.path).name.split(".", 1)[0]
        for source in source_index.files(repo_dir, (*_GENERATING, ".cs"), with_ignored=True)
        if not str(source.path).endswith(".cs") or Path(source.path).name.lower().endswith(".designer.cs")
    )
    if memo is not None:
        memo[key] = stems
    return stems


#: Project metadata naming a type a build generates: a resource's
#: ``StronglyTypedClassName`` / ``StronglyTypedNamespace``, any item's
#: ``ClassName``, and the ResX code generators (attribute or child element).
_TYPE_METADATA = re.compile(r"ClassName|StronglyTypedNamespace|ResXFileCodeGenerator", re.I)


def _types_named_by_metadata(repo_dir: str) -> bool:
    """Whether the checkout may generate a type named by metadata rather
    than by its file name: any ``.xaml`` or ``.axaml`` file (``x:Class``
    names it), or a project, props or targets file carrying
    :data:`_TYPE_METADATA`; an unreadable project file may."""
    memo = source_index.run_memo("cs_mention_sinks.types_named_by_metadata")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    found = bool(source_index.files(repo_dir, (".xaml", ".axaml"), with_ignored=True))
    if not found:
        for source in source_index.files(repo_dir, (".csproj", ".props", ".targets"), with_ignored=True):
            try:
                text = Path(source.path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                found = True
                break
            if _TYPE_METADATA.search(text):
                found = True
                break
    if memo is not None:
        memo[key] = found
    return found


def _aliased(head: str, repo_dir: str) -> bool:
    """Whether a ``using <head> =`` alias (global or not) in any C# file, or
    an MSBuild ``<Using … Alias="<head>">`` in a project, props or targets
    file of the checkout may rename ``head``; an unreadable file may."""
    memo = source_index.run_memo("cs_mention_sinks.aliased")
    key = (source_index.checkout_root(repo_dir), head)
    if memo is not None and key in memo:
        return memo[key]
    alias = re.compile(rf"\busing\s+(?:static\s+)?@?{re.escape(head)}\s*=")
    item = re.compile(rf"<Using\b[^>]*\bAlias\s*=\s*[\"']\s*@?{re.escape(head)}\s*[\"']", re.I)
    found = False
    for source in source_index.files(repo_dir, (".cs", ".razor", ".cshtml", ".csproj", ".props", ".targets"),
                                     with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found = True
            break
        if head in text and (alias.search(text) or item.search(text)):
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def _bare_const(value: Node, name: str, repo_dir: str) -> frozenset[str] | None:
    if _bound_in_member(value, name) is not False:
        return None
    owners = _owners(value)
    for depth, owner in enumerate(owners):
        declared = _members_named(owner, name)
        if not declared:
            continue
        if len(declared) != 1 or any(any(c.type == "base_list" for c in inner.children) for inner in owners[:depth]):
            return None
        literal = _const_literal(declared[0])
        return frozenset({literal}) if literal is not None else None
    if any(any(c.type == "base_list" for c in o.children) for o in owners) or _global_static_imports(repo_dir):
        return None
    root = value
    while root.parent is not None:
        root = root.parent
    found: list[Node] = []
    for imported in re.findall(r"^\s*using\s+static\s+(?:global::)?([\w.]+)\s*;", _text(root), re.M):
        owner = _checkout_type(imported.rsplit(".", 1)[-1], repo_dir)
        if owner is None:
            return None
        found.extend(_members_named(owner, name))
    if len(found) != 1:
        return None
    literal = _const_literal(found[0])
    return frozenset({literal}) if literal is not None else None


def _global_static_imports(repo_dir: str) -> bool:
    """Whether a C# file of the checkout may hold a ``global using static``,
    or a project an MSBuild ``<Using … Static="true">`` (or is unreadable)."""
    memo = source_index.run_memo("cs_mention_sinks.global_static_imports")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    found = False
    for source in source_index.files(repo_dir, (".cs", ".csproj", ".props", ".targets"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found = True
            break
        if re.search(r"\bglobal\s+using\s+static\b", text) or re.search(r"<Using\b[^>]*\bStatic\s*=", text):
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def _extension_names(repo_dir: str, reads: frozenset[str]) -> frozenset[str]:
    """The names in ``reads`` some C# file of the checkout (ignored ones
    included) declares as an extension method (a static method whose first
    parameter is ``this``, or a method in a C# 14 ``extension(…)`` block)
    whose body is not proven flag-free (:class:`_FlagFree`). Such an
    extension may be an accessor's own implementation, whose read of a key
    handed to it is never counted. A file that cannot be read or parsed may
    declare every one."""
    from flag_cleanup import wrapper_csharp

    memo = source_index.run_memo("cs_mention_sinks.extension_names")
    key = (source_index.checkout_root(repo_dir), reads)
    if memo is not None and key in memo:
        return memo[key]
    found: set[str] = set()
    block = re.compile(r"(?<![\w.@])extension\s*(?:<[^<>]*>)?\s*\(")
    proof: _FlagFree | None = None
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        if found >= reads:
            break
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found |= reads
            break
        candidates: set[str] = set()
        for name in reads - found:
            if name not in text:
                continue
            word = re.escape(name)
            if re.search(rf"\bstatic\b[^;{{}}()=]*?(?<![\w@])@?{word}\s*(?:<[^<>()]*>)?\s*\(\s*(?:\[[^\]]*\]\s*)*"
                         rf"(?:(?:scoped|ref|in|readonly)\s+)*this\b", text) or (
                block.search(text) and re.search(rf"(?<![\w@.])@?{word}\s*(?:<[^<>()]*>)?\s*\(", text)
            ):
                candidates.add(name)
        if not candidates:
            continue
        root = wrapper_csharp.parse(text)
        if root.has_error:
            found |= candidates
            continue
        if proof is None:
            proof = _FlagFree(repo_dir, reads)
        for node in _walk(root):
            if node.type == "method_declaration" and _text(node.child_by_field_name("name")) in candidates \
                    and _extension_method(node) and not proof.method(node, str(source.path)):
                found.add(_text(node.child_by_field_name("name")))
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


def _extension_method(method: Node) -> bool:
    """Whether ``method`` is an extension: its first parameter is ``this``,
    or it is a member of a C# 14 ``extension(…)`` block."""
    owner = method.parent
    while owner is not None and owner.type not in ("class_declaration", "struct_declaration", "record_declaration",
                                                   "interface_declaration", "compilation_unit"):
        if owner.type == "extension_declaration":
            return True
        owner = owner.parent
    parameters = method.child_by_field_name("parameters")
    first = next((c for c in (parameters.named_children if parameters is not None else ()) if c.type == "parameter"), None)
    return first is not None and re.match(
        r"(?:\[[^\]]*\]\s*)*(?:(?:scoped|ref|in|readonly)\s+)*this\b", _text(first)) is not None


#: Invoking a delegate: its target is not known.
_DELEGATE_CALLS = frozenset({"Invoke", "DynamicInvoke", "BeginInvoke", "EndInvoke"})
_TYPES = ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")


class _FlagFree:
    """Whether a method of the checkout is proven never to read a flag.

    Its body (parameters, attributes and local functions included) is
    proven when it mentions no ``dynamic`` and every call in it is one of:

    * a member call ``r.M(…)`` whose receiver the receiver typing
      (:mod:`cs_receiver_types`) proves of a type holding no SDK read, or
      ``r`` names such a type (``Guid.TryParse``, ``int.Parse``), never
      ``Invoke``/``DynamicInvoke`` (a delegate's unknown target) and never
      on ``this`` or ``base``; and every method of the checkout ``M`` may
      bind to is proven too: for a platform type's value, each extension
      method or ``override`` named ``M`` and each member of an
      ``extension(…)`` block of that name; for a platform type's name, each
      such block member; for a type of the checkout, every method named
      ``M`` (none at all is not proven: ``M`` may be a delegate member);
    * an unqualified call ``M(…)`` of a local function of the method, or of
      the methods named ``M`` that the enclosing types declare, each proven,
      where nothing else of that name is in scope (no parameter, local,
      field or property of the name, no base type, no ``using static``, no
      ``partial`` part);
    * ``nameof(…)``, while no C# file may declare anything of that name.

    Code no call spells is closed lexically (:meth:`_lexical`): an element
    access, a cast (but to ``object`` or an unconstrained type parameter),
    a unary or binary operator, an assignment, a declared local's
    initializer, a condition and a returned value must each work on values
    proven of platform types with platform type arguments (:meth:`_clean`),
    so no indexer, operator or user-defined conversion of the checkout
    runs; a member read without a call is a field or constant, or a member
    of a platform type no checkout ``override``, extension or extension
    block answers; a bare name is never a property or event of the
    enclosing types. A ``new`` of a type of the checkout or of a type not
    written out is not proven, nor is a property pattern, a ``switch``, a
    query or ``this``/``base``; an interpolation, ``foreach``, ``using``,
    ``await`` or ``lock`` only while the checkout overrides or extends none
    of the members they call (:data:`_IMPLICIT_MEMBERS`). A method being
    proven when it is reached again is not proven (a cycle is no proof).
    Any file that cannot be read or parsed leaves the methods it might
    declare unproven.

    Residual risk: a delegate member of a platform type invoked like a
    method.
    """

    def __init__(self, repo_dir: str, reads: frozenset[str]) -> None:
        from flag_cleanup import cs_receiver_types

        self.repo_dir = repo_dir
        self.reads = reads
        self.checkout = cs_receiver_types._checkout(repo_dir)
        self.done: dict[tuple[str, int], bool] = {}
        self.active: set[tuple[str, int]] = set()
        self.named: dict[str, list[tuple[Node, str]] | None] = {}
        self.roots: dict[str, Node | None] = {}
        self.static_imports: bool | None = None
        self.implicit: bool | None = None
        self.extended: dict[tuple[str, bool], bool] = {}
        self.texts: list[tuple[str, str | None]] | None = None
        self.member_index: dict[str, list[tuple[Node, str]] | None] = {}
        self.nameof: bool | None = None

    def method(self, method: Node, path: str) -> bool:
        key = (path, method.start_byte)
        if key in self.done:
            return self.done[key]
        if key in self.active:
            return False
        self.active.add(key)
        try:
            proven = self._body(method, path)
        finally:
            self.active.discard(key)
        self.done[key] = proven
        return proven

    def _body(self, method: Node, path: str) -> bool:
        if self.checkout.unreadable:
            return False
        if any(_text(m) == "extern" for m in method.children if m.type == "modifier"):
            return False
        whole = _text(method)
        if re.search(r"(?<![\w@.])dynamic(?!\w)", whole):
            return False
        for node in _walk(method):
            kind = node.type
            if kind in _UNPROVEN_NODES:
                return False
            if kind in _IMPLICIT_NODES and not self._implicit_free():
                return False
            if kind == "object_creation_expression" and not self._platform_type(
                node.child_by_field_name("type"), path
            ):
                return False
            if kind == "invocation_expression" and not self._call(node, method, path):
                return False
            if not self._lexical(node, method, path):
                return False
        return True

    def _lexical(self, node: Node, method: Node, path: str) -> bool:
        """Whether ``node`` runs no code of the checkout a call does not
        spell: an indexer, a property or event accessor, an operator or a
        user-defined conversion."""
        kind = node.type
        clean = lambda n: self._clean(n, method, path, 0)  # noqa: E731
        if kind == "element_access_expression":
            subscript = node.child_by_field_name("subscript")
            return clean(node.child_by_field_name("expression")) and all(
                clean(_argument_value(a)) for a in (subscript.named_children if subscript is not None else ())
                if a.type == "argument")
        if kind == "cast_expression":
            target = node.child_by_field_name("type")
            if target is not None and (_text(target).strip() == "object" or _free_type_parameter(_text(target).strip(), node)):
                return True
            return self._platform_type(target, path) and clean(node.child_by_field_name("value"))
        if kind == "binary_expression":
            return clean(node.child_by_field_name("left")) and clean(node.child_by_field_name("right"))
        if kind in ("prefix_unary_expression", "postfix_unary_expression"):
            return bool(node.named_children) and clean(node.named_children[0])
        if kind == "assignment_expression":
            left = node.child_by_field_name("left")
            if _text(node.child_by_field_name("operator")) != "=" and not clean(left):
                return False
            if left is not None and left.type == "identifier" and not self._plain_target(left, method, path):
                return False
            return left is not None and left.type in ("identifier", "member_access_expression") \
                and clean(node.child_by_field_name("right"))
        if kind == "variable_declarator":
            values = [c for c in node.named_children if c != node.child_by_field_name("name")]
            if not values:
                return True
            declaration = node.parent
            typed = declaration.child_by_field_name("type") if declaration is not None else None
            if typed is None or typed.type == "implicit_type" or _free_type_parameter(_text(typed), node):
                return True
            return self._platform_type(typed, path) and clean(values[-1])
        if kind in ("if_statement", "while_statement", "do_statement", "for_statement", "conditional_expression"):
            condition = node.child_by_field_name("condition")
            return condition is None or clean(condition)
        if kind == "lambda_expression":
            body = node.child_by_field_name("body")
            return body is None or body.type == "block" or clean(body) or (
                body.type == "invocation_expression" and self._call(body, method, path))
        if kind in ("return_statement", "arrow_expression_clause"):
            value = node.named_children[0] if node.named_children else None
            return value is None or self._returned(node, value, method, path)
        if kind == "member_access_expression":
            parent = node.parent
            if parent is not None and parent.type == "invocation_expression" and parent.child_by_field_name("function") == node:
                return True
            return self._member_read(node, method, path)
        if kind == "identifier":
            return self._identifier(node, method, path)
        return True

    def _returned(self, statement: Node, value: Node, method: Node, path: str) -> bool:
        """A value handed back needs no user-defined conversion: it is
        clean, or the function returns ``void`` or a type parameter."""
        owner = statement.parent
        while owner is not None and owner.type not in ("method_declaration", "local_function_statement",
                                                       "lambda_expression", "anonymous_method_expression"):
            owner = owner.parent
        if owner is not None and owner.type in ("method_declaration", "local_function_statement"):
            returns = owner.child_by_field_name("returns") or owner.child_by_field_name("type")
            spelled = _text(returns).strip() if returns is not None else ""
            if spelled == "void" or _free_type_parameter(spelled, owner.child_by_field_name("name") or owner):
                return True
        return self._clean(value, method, path, 0)

    def _plain_target(self, left: Node, method: Node, path: str) -> bool:
        """Assigning to the identifier ``left`` converts to no type of the
        checkout: it is a local or parameter of a platform type (or
        ``var``), or a field of one."""
        bound = _bind(left, method)
        if bound is None:
            return False
        if bound[0] in ("local", "param", "field"):
            typed = bound[1]
            return typed is None or (self._platform_written(typed, left, path) and not _free_type_parameter(typed, left))
        return False

    def _platform_written(self, written: str, at: Node, path: str) -> bool:
        return self._platform_spelled(written, at, path)

    def _member_read(self, node: Node, method: Node, path: str) -> bool:
        """A member access that is not a call reads a field or a constant,
        or a member of a platform type no checkout code overrides or extends."""
        name = _text(node.child_by_field_name("name"))
        receiver = node.child_by_field_name("expression")
        if self._platform_type(node, path) and re.fullmatch(r"[\w.]+", _text(node)):
            return True  # a qualified platform type name
        if receiver is None:
            return False
        if receiver.type == "predefined_type" or (
            self._type_name(receiver, method, path) and not self._checkout_written(_text(receiver))
        ):
            return not self._extended_member(name, override=False)
        if self._clean(receiver, method, path, 0):
            return not self._extended_member(name, override=True)
        if self._type_name(receiver, method, path) or self._checkout_value(receiver, method, path):
            return self._only_field(name)
        return False

    def _identifier(self, node: Node, method: Node, path: str) -> bool:
        """A bare name is no property or event of the enclosing types."""
        parent = node.parent
        if parent is None:
            return True
        index = next((i for i, c in enumerate(parent.children) if c == node), None)
        field = parent.field_name_for_child(index) if index is not None else None
        if field in ("type", "returns", "name", "function") or parent.type in _TYPE_CONTEXTS:
            return True
        if parent.type in _VALUE_DECLARATIONS:
            declared = _VALUE_DECLARATIONS[parent.type]
            if declared is None or parent.child_by_field_name(declared) == node:
                return True
        name = _text(node).lstrip("@")
        if name in ("nameof", "var", "value", "_"):
            return True
        if _declares_value(method, name):
            return True
        owner = method.parent
        while owner is not None and owner.type != "compilation_unit":
            if owner.type in _TYPES:
                body = owner.child_by_field_name("body")
                for member in body.named_children if body is not None else ():
                    if member.type in ("property_declaration", "event_declaration", "indexer_declaration") \
                            and _text_of(member.child_by_field_name("name")) == name:
                        return False
                    if member.type in ("field_declaration", "event_field_declaration") and any(
                        _text(d.child_by_field_name("name")) == name
                        for d in _walk(member) if d.type == "variable_declarator"
                    ):
                        return not member.type == "event_field_declaration"
                if any(c.type == "base_list" for c in owner.children):
                    return False
            owner = owner.parent
        if owner is not None and re.search(r"\busing\s+static\b", _text(owner)):
            return False
        return not self._static_imports_anywhere()

    def _clean(self, node: Node | None, method: Node, path: str, depth: int) -> bool:
        """Whether the static type of ``node`` is proven a platform type with
        platform type arguments, its evaluation running only code this
        proof checks elsewhere."""
        if node is None or depth > 16:
            return False
        kind = node.type
        again = lambda n: self._clean(n, method, path, depth + 1)  # noqa: E731
        if kind in _LITERALS:
            return True
        if kind == "parenthesized_expression":
            return len(node.named_children) == 1 and again(node.named_children[0])
        if kind == "interpolated_string_expression":
            return self._implicit_free() and all(
                again(i.named_children[0]) for i in _walk(node) if i.type == "interpolation" and i.named_children)
        if kind == "is_pattern_expression":
            return True
        if kind == "binary_expression":
            return again(node.child_by_field_name("left")) and again(node.child_by_field_name("right"))
        if kind in ("prefix_unary_expression", "postfix_unary_expression"):
            return bool(node.named_children) and again(node.named_children[0])
        if kind == "conditional_expression":
            return again(node.child_by_field_name("consequence")) and again(node.child_by_field_name("alternative"))
        if kind == "cast_expression":
            target = node.child_by_field_name("type")
            return self._platform_type(target, path) and not _free_type_parameter(_text(target).strip(), node) \
                and again(node.child_by_field_name("value"))
        if kind == "object_creation_expression":
            arguments = node.child_by_field_name("arguments")
            return self._platform_type(node.child_by_field_name("type"), path) and all(
                again(_argument_value(a)) for a in (arguments.named_children if arguments is not None else ())
                if a.type == "argument") and node.child_by_field_name("initializer") is None
        if kind == "invocation_expression":
            return self._clean_call(node, method, path, depth)
        if kind == "member_access_expression":
            receiver = node.child_by_field_name("expression")
            name = _text(node.child_by_field_name("name"))
            if receiver is None:
                return False
            if receiver.type == "predefined_type" or (
                self._type_name(receiver, method, path) and not self._checkout_written(_text(receiver))
            ):
                return not self._extended_member(name, override=False)
            return again(receiver) and not self._extended_member(name, override=True)
        if kind == "element_access_expression":
            subscript = node.child_by_field_name("subscript")
            return again(node.child_by_field_name("expression")) and all(
                again(_argument_value(a)) for a in (subscript.named_children if subscript is not None else ())
                if a.type == "argument")
        if kind == "identifier":
            bound = _bind(node, method)
            if bound is None:
                return False
            if bound[0] in ("param", "field"):
                return bound[1] is not None and self._platform_written(bound[1], node, path)
            if bound[0] == "local":
                if bound[1] is not None:
                    return self._platform_written(bound[1], node, path)
                return bound[2] is not None and again(bound[2])
            if bound[0] == "out":
                call = bound[1]
                return call is not None and self._clean_receiver(call, method, path, depth)
            return False
        return False

    def _clean_call(self, call: Node, method: Node, path: str, depth: int) -> bool:
        """A call's result is clean when it is made on a clean receiver or a
        platform type's name with clean arguments and platform type
        arguments (so no generic parameter binds a type of the checkout)."""
        from flag_cleanup import cs_receiver_types

        if not self._clean_receiver(call, method, path, depth):
            return False
        _receiver, named = cs_receiver_types.call_parts(call)
        if named is not None and named.type == "generic_name":
            for argument in (n for n in _walk(named) if n.type == "type_argument_list"):
                for typed in argument.named_children:
                    if not self._platform_type(typed, path) or _free_type_parameter(_text(typed), call):
                        return False
        arguments = call.child_by_field_name("arguments")
        for argument in (arguments.named_children if arguments is not None else ()):
            if argument.type != "argument":
                continue
            value = _argument_value(argument)
            if value is not None and value.type == "declaration_expression":
                continue
            if not self._clean(value, method, path, depth + 1):
                return False
        return True

    def _clean_receiver(self, call: Node, method: Node, path: str, depth: int) -> bool:
        from flag_cleanup import cs_receiver_types

        receiver, named = cs_receiver_types.call_parts(call)
        if receiver is None or named is None:
            return False
        if receiver.type == "predefined_type":
            return True
        if self._type_name(receiver, method, path):
            return not self._checkout_written(_text(receiver))
        return self._clean(receiver, method, path, depth + 1)

    def _checkout_value(self, receiver: Node, method: Node, path: str) -> bool:
        if receiver.type != "identifier":
            return False
        bound = _bind(receiver, method)
        return bound is not None and bound[0] in ("param", "field", "local") and bound[1] is not None \
            and self._checkout_written(bound[1])

    def _only_field(self, name: str) -> bool:
        """``name`` is declared in the checkout only as a field or constant."""
        members = self._members(name)
        return members is not None and bool(members) and all(m.type == "variable_declarator" for m, _p in members)

    def _extended_member(self, name: str, *, override: bool) -> bool:
        """Whether checkout code may answer a platform member ``name``: a C#
        file declares an extension method of the name, holds an
        ``extension(…)`` block and spells the name, or (for a value whose
        runtime type may be the checkout's, ``override``) declares an
        ``override`` of the name. Read from the text, so a match in a
        comment counts too; an unreadable file counts."""
        key = (name, override)
        if key not in self.extended:
            word = re.escape(name)
            patterns = [
                re.compile(rf"\bstatic\b[^;{{}}=]*?(?<![\w@.])@?{word}\s*(?:<[^<>()]*>)?\s*\(\s*"
                           rf"(?:\[[^\]]*\]\s*)*(?:(?:scoped|ref|in|readonly)\s+)*this\b"),
            ]
            if override:
                patterns.append(re.compile(rf"\boverride\b[^;{{}}=]*?(?<![\w@.])@?{word}(?!\w)"))
            block = re.compile(r"(?<![\w.@])extension\s*(?:<[^<>]*>)?\s*\(")
            spelled = re.compile(rf"(?<![\w@])@?{word}(?!\w)")
            found = False
            for path, text in self._texts():
                if text is None:
                    found = True
                    break
                if name not in text:
                    continue
                if any(p.search(text) for p in patterns) or (
                        block.search(text) and spelled.search(text) and self._block_member(path, text, name)):
                    found = True
                    break
            self.extended[key] = found
        return self.extended[key]

    def _block_member(self, path: str, text: str, name: str) -> bool:
        """Whether the file declares a member ``name`` inside an
        ``extension(…)`` block; a file that does not parse may."""
        from flag_cleanup import wrapper_csharp

        if path not in self.roots:
            root = wrapper_csharp.parse(text)
            self.roots[path] = None if root.has_error else root
        root = self.roots[path]
        if root is None:
            return True
        return any(
            n.type in ("method_declaration", "property_declaration", "event_declaration", "indexer_declaration",
                       "operator_declaration", "conversion_operator_declaration")
            and (_text_of(n.child_by_field_name("name")) == name or n.type in (
                "indexer_declaration", "operator_declaration", "conversion_operator_declaration"))
            and _in_extension_block(n)
            for n in _walk(root))

    def _texts(self) -> list[tuple[str, str | None]]:
        if self.texts is None:
            self.texts = []
            for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
                try:
                    self.texts.append((str(source.path), Path(source.path).read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    self.texts.append((str(source.path), None))
        return self.texts

    def _implicit_free(self) -> bool:
        """No member a construct calls without spelling it (``ToString`` for
        an interpolation, ``GetEnumerator`` for a ``foreach`` …) has an
        override, extension or extension-block member in the checkout."""
        if self.implicit is None:
            self.implicit = not any(self._extended_member(n, override=True) for n in _IMPLICIT_MEMBERS)
        return self.implicit

    def _members(self, name: str) -> list[tuple[Node, str]] | None:
        """Every method, property, indexer, event or field declaration of the
        checkout named ``name`` (a field as its declarator), or ``None``
        when a file that may declare one cannot be read or parsed."""
        from flag_cleanup import wrapper_csharp

        if name not in self.member_index:
            found: list[tuple[Node, str]] | None = []
            word = re.compile(rf"(?<![\w@])@?{re.escape(name)}(?!\w)")
            for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
                path = str(source.path)
                try:
                    text = Path(source.path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    found = None
                    break
                if name not in text or not word.search(text):
                    continue
                if path not in self.roots:
                    root = wrapper_csharp.parse(text)
                    self.roots[path] = None if root.has_error else root
                root = self.roots[path]
                if root is None:
                    found = None
                    break
                for n in _walk(root):
                    if n.type in ("method_declaration", "property_declaration", "event_declaration") \
                            and _text(n.child_by_field_name("name")) == name:
                        found.append((n, path))
                    elif n.type == "variable_declarator" and _text(n.child_by_field_name("name")) == name \
                            and n.parent is not None and n.parent.parent is not None \
                            and n.parent.parent.type in ("field_declaration", "event_field_declaration"):
                        found.append((n if n.parent.parent.type == "field_declaration" else n.parent.parent, path))
            self.member_index[name] = found
        return self.member_index[name]

    def _platform_type(self, typed: Node | None, path: str) -> bool:
        """Whether ``typed`` names a type of no checkout code."""
        return typed is not None and self._platform_spelled(_text(typed), typed, path)

    def _platform_spelled(self, spelled: str, at: Node, path: str) -> bool:
        """Whether the type written ``spelled`` at ``at`` is the platform's,
        and so is each of its type arguments and its element type; never a
        type parameter."""
        from flag_cleanup import cs_receiver_types

        spelled = re.sub(r"\s+", "", spelled).replace("global::", "")
        while True:
            stripped = re.sub(r"(?:\?|\[,*\])$", "", spelled)
            if stripped == spelled:
                break
            spelled = stripped
        if spelled in cs_receiver_types._PREDEFINED or spelled in ("object", "string"):
            return True
        found = re.fullmatch(r"(@?\w+(?:\.@?\w+)*)(?:<(.*)>)?", spelled)
        if found is None:
            return False
        plain, arguments = found.groups()
        if "." not in plain and cs_receiver_types._type_parameter(plain.lstrip("@"), at):
            return False
        qualifier, _, name = plain.rpartition(".")
        if name.lstrip("@") in self.checkout.bases:
            return False
        if qualifier:
            if not cs_receiver_types._foundation(qualifier) or self.checkout.alias(qualifier.split(".")[0], path) is not None:
                return False
        elif not cs_receiver_types._written_proven(plain, at, path, self.checkout, frozenset()):
            return False
        if arguments:
            depth, start, parts = 0, 0, []
            for index, ch in enumerate(arguments):
                depth += {"<": 1, ">": -1}.get(ch, 0)
                if ch == "," and depth == 0:
                    parts.append(arguments[start:index])
                    start = index + 1
            parts.append(arguments[start:])
            return all(self._platform_spelled(part, at, path) for part in parts)
        return True

    def _call(self, call: Node, method: Node, path: str) -> bool:
        from flag_cleanup import cs_receiver_types

        function = call.child_by_field_name("function")
        if function is None:
            return False
        receiver, named = cs_receiver_types.call_parts(call)
        if receiver is None:
            if function.type not in ("identifier", "generic_name"):
                return False
            name = _method_name(function)
            if name == "nameof" and function.type == "identifier":
                return self._nameof_free()
            return self._unqualified(call, name, method, path)
        name = _method_name(named) if named is not None else ""
        if not name or name in _DELEGATE_CALLS or receiver.type in ("this_expression", "base_expression") \
                or _text(receiver) in ("this", "base"):
            return False
        if receiver.type == "predefined_type":
            return self._declared(name, "static")
        if cs_receiver_types.proven(receiver, path, self.repo_dir):
            typed = cs_receiver_types._infer(receiver, path, self.checkout, 0)
            if typed is not None and typed[0] == "written" and self._checkout_written(typed[1]):
                return self._declared(name, "checkout")
            return self._declared(name, "platform")
        if self._type_name(receiver, method, path):
            if self._checkout_written(_text(receiver)):
                return self._declared(name, "checkout")
            return self._declared(name, "static")
        return False

    def _checkout_written(self, written: str) -> bool:
        spelled = re.sub(r"\s+", "", written).replace("global::", "").rstrip("?").split("<", 1)[0]
        return spelled.rpartition(".")[2] in self.checkout.bases

    def _type_name(self, receiver: Node, method: Node, path: str) -> bool:
        """Whether ``receiver`` can only be a type's name: written as a
        dotted name that nothing in scope declares as a value."""
        spelled = _text(receiver)
        if receiver.type not in ("identifier", "qualified_name", "member_access_expression", "generic_name") \
                or not re.fullmatch(r"@?[A-Za-z_]\w*(?:\s*\.\s*@?[A-Za-z_]\w*)*(?:<[^<>()]*>)?", spelled):
            return False
        head = re.match(r"@?(\w+)", spelled).group(1)
        if not self._nothing_else(head, method, path):
            return False
        return self._platform_type(receiver, path) or self._checkout_written(spelled)

    def _nothing_else(self, name: str, method: Node, path: str) -> bool:
        """Whether only a type or a method can be ``name`` inside ``method``:
        the method declares no value of the name (parameter, local, pattern,
        range or loop variable, local function), no enclosing type declares a
        field, property or event of the name or has a base, none is
        ``partial``, and no ``using static`` reaches the file."""
        if _declares_value(method, name):
            return False
        owner = method.parent
        while owner is not None and owner.type != "compilation_unit":
            if owner.type in _TYPES:
                if any(_text(m) == "partial" for m in owner.children if m.type == "modifier"):
                    return False
                if any(c.type == "base_list" for c in owner.children):
                    return False
                if next((c for c in owner.named_children if c.type == "parameter_list"), None) is not None:
                    return False
                body = owner.child_by_field_name("body")
                for member in body.named_children if body is not None else ():
                    if member.type in ("property_declaration", "event_declaration", "delegate_declaration") \
                            and _text(member.child_by_field_name("name")) == name:
                        return False
                    if member.type in ("field_declaration", "event_field_declaration") and any(
                        _text(d.child_by_field_name("name")) == name
                        for d in _walk(member) if d.type == "variable_declarator"
                    ):
                        return False
            owner = owner.parent
        if owner is not None and re.search(r"\busing\s+static\b", _text(owner)):
            return False
        return not self._static_imports_anywhere()

    def _nameof_free(self) -> bool:
        """``nameof(…)`` is the operator only when no C# file of the checkout
        may declare something named ``nameof`` (a method, field, local,
        parameter or alias): every mention of the word is ``nameof(``
        after an operator, a bracket or an expression keyword."""
        if self.nameof is None:
            free = True
            for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
                try:
                    text = Path(source.path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    free = False
                    break
                for use in re.finditer(r"(?<![\w.])@?nameof(?!\w)", text):
                    before = text[max(0, use.start() - 40):use.start()]
                    if text[use.start()] == "@" or not re.match(r"\s*\(", text[use.end():]) or re.search(
                            r"(?:[\w>\]?)]|\*)\s*$", before) and not re.search(
                            r"(?<![\w@])(?:return|await|case|when|throw|in|is|as|else|yield|out|ref|not|and|or|"
                            r"new|=>)\s*$", before):
                        free = False
                        break
                if not free:
                    break
            self.nameof = free
        return self.nameof

    def _static_imports_anywhere(self) -> bool:
        if self.static_imports is None:
            found = False
            for source in source_index.files(self.repo_dir, (".cs", ".csproj", ".props", ".targets"), with_ignored=True):
                try:
                    text = Path(source.path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    found = True
                    break
                if re.search(r"\bglobal\s+using\s+static\b", text) or re.search(
                        r"<Using\b[^>]*\bStatic\s*=\s*[\"']true", text, re.I):
                    found = True
                    break
            self.static_imports = found
        return self.static_imports

    def _unqualified(self, call: Node, name: str, method: Node, path: str) -> bool:
        local = [n for n in _walk(method) if n.type == "local_function_statement"
                 and _text(n.child_by_field_name("name")) == name]
        if local:
            return not _declares_value(method, name, but=local)
        if not self._nothing_else(name, method, path):
            return False
        declared: list[Node] = []
        owner = method.parent
        while owner is not None:
            if owner.type in _TYPES:
                body = owner.child_by_field_name("body")
                declared += [m for m in (body.named_children if body is not None else ())
                             if m.type == "method_declaration" and _text(m.child_by_field_name("name")) == name]
            owner = owner.parent
        return bool(declared) and all(self.method(m, path) for m in declared)

    def _declared(self, name: str, receiver: str) -> bool:
        """Whether every method of the checkout a call ``M`` on a receiver
        of that kind (``platform`` value, ``static`` platform type name,
        ``checkout`` type) may bind to is proven."""
        methods = self._methods(name)
        if methods is None:
            return False
        bound = []
        for method, path in methods:
            in_block = _in_extension_block(method)
            if receiver == "checkout":
                bound.append((method, path))
            elif in_block:
                bound.append((method, path))
            elif receiver == "platform" and (_extension_method(method) or any(
                    _text(m) == "override" for m in method.children if m.type == "modifier")):
                bound.append((method, path))
        if receiver == "checkout" and not bound:
            return False
        return all(self.method(m, p) for m, p in bound)

    def _methods(self, name: str) -> list[tuple[Node, str]] | None:
        """Every method declaration of the checkout named ``name``, or
        ``None`` when a file that may declare one cannot be read or parsed."""
        from flag_cleanup import wrapper_csharp

        if name not in self.named:
            found: list[tuple[Node, str]] | None = []
            word = re.compile(rf"(?<![\w@.])@?{re.escape(name)}\s*(?:<[^<>()]*>)?\s*\(")
            for source in source_index.files(self.repo_dir, (".cs",), with_ignored=True):
                path = str(source.path)
                try:
                    text = Path(source.path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    found = None
                    break
                if name not in text or not word.search(text):
                    continue
                if path not in self.roots:
                    root = wrapper_csharp.parse(text)
                    self.roots[path] = None if root.has_error else root
                root = self.roots[path]
                if root is None:
                    found = None
                    break
                found += [(n, path) for n in _walk(root) if n.type == "method_declaration"
                          and _text(n.child_by_field_name("name")) == name]
            self.named[name] = found
        return self.named[name]


#: Declarations of a value: the field holding its name, or ``None`` where
#: any identifier under the node is one.
_VALUE_DECLARATIONS = {
    "parameter": "name", "variable_declarator": "name", "declaration_expression": "name",
    "catch_declaration": "name", "foreach_statement": "left", "declaration_pattern": "name",
    "local_function_statement": "name", "from_clause": "name", "let_clause": "name", "join_clause": "name",
    "join_into_clause": None, "query_continuation": None, "single_variable_designation": None,
    "parenthesized_variable_designation": None, "tuple_pattern": None, "implicit_parameter": None,
    "type_parameter": None,
}


def _declares_value(method: Node, name: str, but: list[Node] = ()) -> bool:
    """Whether ``method`` declares something named ``name`` that is not one
    of ``but``."""
    skip = {n.start_byte for n in but}
    for node in _walk(method):
        if node.type not in ("identifier", "implicit_parameter") or _text(node).lstrip("@") != name:
            continue
        holder = node.parent
        if node.type == "implicit_parameter":
            return True
        if holder is None or holder.type not in _VALUE_DECLARATIONS:
            continue
        if holder.start_byte in skip:
            continue
        field = _VALUE_DECLARATIONS[holder.type]
        if field is None or holder.child_by_field_name(field) == node:
            return True
    return False


#: Nodes whose code is never proven: implicit ``new()``, a conditional
#: element access, a pattern reading properties or deconstructing, a
#: switch, a query, a ``this``/``base`` value.
_UNPROVEN_NODES = frozenset({
    "implicit_object_creation_expression", "element_binding_expression", "recursive_pattern",
    "positional_pattern_clause", "property_pattern_clause", "switch_expression", "switch_statement",
    "query_expression", "this_expression", "base_expression", "with_expression", "range_expression",
    "checked_expression", "pointer_type", "stackalloc_array_creation_expression", "makeref_expression",
    "ref_expression", "sizeof_expression", "tuple_expression", "anonymous_method_expression",
})
#: Constructs calling a member they do not spell (:data:`_IMPLICIT_MEMBERS`).
_IMPLICIT_NODES = frozenset({"interpolation", "foreach_statement", "using_statement", "await_expression",
                             "lock_statement"})
_IMPLICIT_MEMBERS = ("ToString", "Equals", "GetHashCode", "GetEnumerator", "GetAsyncEnumerator", "MoveNext",
                     "MoveNextAsync", "Current", "Dispose", "DisposeAsync", "GetAwaiter", "GetResult",
                     "IsCompleted", "OnCompleted", "UnsafeOnCompleted", "Deconstruct")
_LITERALS = frozenset({
    "string_literal", "verbatim_string_literal", "raw_string_literal", "integer_literal", "real_literal",
    "character_literal", "boolean_literal", "null_literal", "typeof_expression", "default_expression",
    "is_expression",
})
#: Parents under which an identifier names a type, a namespace or a label.
_TYPE_CONTEXTS = frozenset({
    "qualified_name", "generic_name", "type_argument_list", "nullable_type", "array_type", "pointer_type",
    "ref_type", "alias_qualified_name", "type_parameter", "type_parameter_constraints_clause",
    "type_parameter_constraint", "type_constraint", "attribute", "name_colon", "name_equals",
    "explicit_interface_specifier", "base_list", "using_directive", "namespace_declaration",
    "file_scoped_namespace_declaration", "typeof_expression", "labeled_statement", "goto_statement",
    "declaration_pattern", "type_pattern", "default_expression", "tuple_element",
})


def _argument_value(argument: Node) -> Node | None:
    return argument.named_children[-1] if argument.named_children else None


def _free_type_parameter(spelled: str, at: Node) -> bool:
    """Whether ``spelled`` is a type parameter of an enclosing method or
    local function that no ``where`` clause constrains: no user-defined
    conversion or operator can apply to it."""
    name = spelled.strip().rstrip("?")
    if not re.fullmatch(r"[A-Za-z_]\w*", name):
        return False
    node = at
    while node is not None:
        if node.type in ("method_declaration", "local_function_statement"):
            parameters = node.child_by_field_name("type_parameters")
            if parameters is not None and any(_text(p).strip() == name for p in parameters.named_children):
                return not any(
                    c.type == "type_parameter_constraints_clause" and re.match(rf"\s*where\s+{name}\b", _text(c))
                    for c in node.children)
        if node.type in _TYPES:
            parameters = node.child_by_field_name("type_parameters")
            if parameters is not None and any(_text(p).strip() == name for p in parameters.named_children):
                return False
        node = node.parent
    return False


def _bind(identifier: Node, method: Node) -> tuple | None:
    """What the bare name ``identifier`` inside ``method`` binds to:
    ``("local", written or None, initializer)``, ``("param", written)``,
    ``("out", call)`` for an ``out var`` of a call, ``("field", written)``
    of an enclosing type, or ``("other",)``; ``None`` when unknown."""
    from flag_cleanup import cs_receiver_types

    name = _text(identifier).lstrip("@")
    previous, node = identifier, identifier.parent
    while node is not None:
        kind = node.type
        if kind == "lambda_expression":
            parameters = node.child_by_field_name("parameters")
            if parameters is not None and (
                (parameters.type == "implicit_parameter" and _text(parameters) == name)
                or any(_text(p.child_by_field_name("name")) == name for p in parameters.named_children
                       if p.type == "parameter")):
                return ("other",)
        elif kind in ("block", "switch_section"):
            local = cs_receiver_types._local(node, name)
            if local is not None:
                typed, value, _statement = local
                return ("local", typed, value)
            for found in _walk(node):
                if found.type == "declaration_expression" and _text(found.child_by_field_name("name")) == name:
                    holder = found.parent
                    while holder is not None and holder.type != "invocation_expression":
                        if holder.type not in ("argument", "argument_list"):
                            return ("other",)
                        holder = holder.parent
                    return ("out", holder)
            if cs_receiver_types._binds_otherwise(node, name):
                return ("other",)
        elif kind in ("method_declaration", "local_function_statement", "constructor_declaration",
                      "operator_declaration", "conversion_operator_declaration"):
            parameters = node.child_by_field_name("parameters")
            for parameter in (parameters.named_children if parameters is not None else ()):
                if parameter.type == "parameter" and _text(parameter.child_by_field_name("name")) == name:
                    typed = parameter.child_by_field_name("type")
                    return ("param", _text(typed)) if typed is not None else ("other",)
        elif kind in _TYPES:
            body = node.child_by_field_name("body")
            for member in body.named_children if body is not None else ():
                if member.type == "field_declaration":
                    declaration = next((c for c in member.named_children if c.type == "variable_declaration"), None)
                    if declaration is not None and any(
                            _text(d.child_by_field_name("name")) == name
                            for d in declaration.named_children if d.type == "variable_declarator"):
                        return ("field", _text(declaration.child_by_field_name("type")))
            return None
        previous, node = node, node.parent
    return None


def _in_extension_block(method: Node) -> bool:
    owner = method.parent
    while owner is not None and owner.type not in _TYPES and owner.type != "compilation_unit":
        if owner.type == "extension_declaration":
            return True
        owner = owner.parent
    return False


def _first_argument_text(text: str, opened: int) -> str | None:
    depth, at, part = 0, opened, ""
    while at < len(text):
        ch = text[at]
        if ch in "([{":
            depth += 1
            if depth == 1:
                at += 1
                continue
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return part.strip() or None
        if ch == "," and depth == 1:
            return part.strip()
        part += ch
        at += 1
    return part.strip()


def _fixed_text(argument: str, repo_dir: str) -> bool:
    argument = re.sub(r"\s+", "", argument)
    if re.fullmatch(r'@?"[^"\\]*"', argument) or argument in ("null", "default"):
        return True
    dotted = re.fullmatch(r"(?:@?\w+\.)*@?(\w+)", argument)
    return dotted is not None and _checkout_const(argument, repo_dir)


def _checkout_const(spelled: str, repo_dir: str) -> bool:
    """Whether ``spelled`` (``Name`` or ``…Owner.Name``) is a string constant
    the checkout declares: in a type ``Owner`` when qualified."""
    parts = [p.lstrip("@") for p in spelled.split(".")]
    name = parts[-1]
    const = re.compile(rf"\bconst\s+(?:string|String|System\.String)\s+@?{re.escape(name)}\s*=")
    index = cs_stub_receivers._type_index(repo_dir)
    if len(parts) >= 2:
        paths = {path for path, _bases in index.get(parts[-2], ())}
        if not paths:
            return False
    else:
        paths = None
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        if paths is not None and str(source.path) not in paths:
            continue
        try:
            if const.search(Path(source.path).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            return False
    return False


def _fixed(value: Node, context: str, repo_dir: str) -> bool:
    """Whether a read's key argument is no value handed to it (see
    :func:`variable_key_reads`)."""
    while value.type in ("parenthesized_expression", "postfix_unary_expression") and value.named_children:
        if value.type == "postfix_unary_expression" and not _text(value).rstrip().endswith("!"):
            return False
        value = value.named_children[0]
    flat = re.sub(r"\s+", "", _text(value))
    if value.type in ("string_literal", "verbatim_string_literal", "raw_string_literal", "null_literal"):
        return True
    if value.type == "default_expression" or flat == "default":
        return True
    if value.type == "interpolated_string_expression":
        return not any(c.type == "interpolation" for c in value.named_children)
    if _MATCHERS.fullmatch(flat):
        return True
    if value.type == "invocation_expression":
        function = value.child_by_field_name("function")
        return function is not None and _text(function) == "nameof"
    if value.type == "identifier":
        name = flat.lstrip("@")
        if re.search(rf"\bconst\s+(?:string|String|System\.String)\s+@?{re.escape(name)}\s*=", context):
            return True
        if cs_stub_receivers._declared_type(name, context) is None and any(
            _checkout_const(f"{imported}.{name}", repo_dir)
            for imported in re.findall(r"^\s*(?:global\s+)?using\s+static\s+([\w.]+)\s*;", context, re.M)
        ):
            return True
        written = cs_stub_receivers._declared_type(name, context)
        return written is not None and _never_a_string(written, repo_dir)
    if value.type == "member_access_expression":
        if re.fullmatch(r"(?:@?\w+\.)+@?\w+", flat) is None:
            return False
        if _checkout_const(flat, repo_dir):
            return True
        owner, member = flat.rsplit(".", 1)
        plain = re.fullmatch(r"(?:this\.)?@?([A-Za-z_]\w*)", owner)
        if plain is None:
            return False
        written = cs_stub_receivers._declared_type(plain.group(1), context)
        if written is None:
            return False
        index = cs_stub_receivers._type_index(repo_dir)
        paths = sorted({path for path, _bases in index.get(cs_stub_receivers._simple(written), ())})
        if not paths:
            return False
        texts = []
        for path in paths:
            try:
                texts.append(Path(path).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                return False
        holder = cs_stub_receivers.with_bases("\n".join(texts), repo_dir)
        member_type = cs_stub_receivers._declared_type(member.lstrip("@"), holder)
        return member_type is not None and _never_a_string(member_type, repo_dir)
    return False


def _never_a_string(written: str, repo_dir: str) -> bool:
    """Whether a value of the type ``written`` is never a string: a numeric,
    ``bool``, ``Guid``, time type, or an ``enum`` the checkout declares."""
    flat = re.sub(r"\s+", "", written).rstrip("?").replace("System.", "").replace("global::", "")
    if flat in _NOT_A_STRING:
        return True
    if not re.fullmatch(r"[A-Za-z_]\w*", flat):
        return False
    enum = re.compile(rf"\benum\s+{re.escape(flat)}\b")
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            if enum.search(Path(source.path).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            return False
    return False


def _in_reading_type(node: Node, reads: frozenset[str]) -> bool:
    """Whether ``node`` is inside a type that itself declares a read taking
    a string first (the accessor's implementation, which hands its own key
    parameter on). A namesake taking anything else (``ILogger.IsEnabled(LogLevel)``)
    is no accessor's implementation."""
    owner = node.parent
    while owner is not None:
        if owner.type in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration"):
            body = owner.child_by_field_name("body")
            for member in body.named_children if body is not None else ():
                if member.type == "method_declaration" and _text(member.child_by_field_name("name")) in reads:
                    parameters = member.child_by_field_name("parameters")
                    first = next(
                        (c for c in (parameters.named_children if parameters is not None else ()) if c.type == "parameter"),
                        None,
                    )
                    written = first.child_by_field_name("type") if first is not None else None
                    if written is not None and re.sub(r"\s+", "", _text(written)).rstrip("?") in (
                        "string", "String", "System.String", "global::System.String"
                    ):
                        return True
        owner = owner.parent
    return False


def _in_mock(call: Node) -> bool:
    """Whether the call configures or checks a test double: its value is
    answered (``.Returns(…)``), it is made on ``Received(…)``, or it is in a
    lambda handed to ``Setup``/``Verify``/``A.CallTo``/``When``."""
    parent = call.parent
    if parent is not None and parent.type == "member_access_expression":
        name = parent.child_by_field_name("name")
        if name is not None and _method_name(name) in _MOCK_ANSWERS:
            return True
    function = call.child_by_field_name("function")
    receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
    if receiver is not None and re.search(
        r"\.\s*(?:" + "|".join(sorted(_MOCK_CHECKS)) + r")\s*\(", _text(receiver)
    ):
        return True
    node = call.parent
    while node is not None and node.type not in ("method_declaration", "class_declaration"):
        if node.type == "lambda_expression":
            argument = node.parent
            arguments = argument.parent if argument is not None and argument.type == "argument" else None
            taker = arguments.parent if arguments is not None and arguments.type == "argument_list" else None
            if taker is not None and taker.type == "invocation_expression":
                takes = taker.child_by_field_name("function")
                named = takes.child_by_field_name("name") if takes is not None and takes.type == "member_access_expression" else takes
                if named is not None and _method_name(named) in _MOCK_LAMBDA_TAKERS:
                    return True
        node = node.parent
    return False


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))
