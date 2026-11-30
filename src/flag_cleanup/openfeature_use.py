"""Whether a repository uses OpenFeature in any way beyond reading flags through a vendor's
provider: if it does, any OpenFeature read may answer from the repository's own code (a
provider, a hook, an in-memory or environment provider, a context it rewrites), so no
OpenFeature read folds.

The check is a WHITELIST. Every file that imports or names the OpenFeature SDK (any
spelling of its package) may use only:

- getting the API or a client (``OpenFeatureAPI.getInstance().getClient(…)``,
  ``openfeature.NewClient``, ``api.get_client``, ``Api.Instance.GetClient``);
- reads (``getBooleanValue``…, ``BooleanValue``…, ``get_boolean_value``…,
  ``GetBooleanValueAsync``…, and the other typed reads and their details);
- evaluation-context builders (``EvaluationContext``, ``MutableContext``,
  ``ImmutableContext``, ``NewEvaluationContext``…);
- anything imported from a vendor's provider package (its options, its builders);
- a provider registration whose single argument is a direct construction of a class (or a
  Go constructor) imported from a vendor's provider package, with no class body, and of a
  name the repository declares no type of (``setProvider(new FlagdProvider())``).

Every file of the language, naming the SDK or not, must also call none of the SDK's other
API (``addHooks``, ``setEvaluationContext``, a ``.provider =`` set, …) and register no
provider but a vendor's: a client handed out by a helper reaches files that never import
the SDK. Anything else, or a declaration anywhere named like a provider or hook SPI method,
makes the repository an extender.
"""

from __future__ import annotations

import re
from pathlib import Path

from flag_cleanup import source_index

#: Package paths (prefixes) of vendors' OpenFeature providers: what they hold is a vendor's code.
VENDOR_PACKAGES = {
    "jvm": ("dev.openfeature.contrib.providers", "io.featureflip.openfeature", "dev.featureflip.android.openfeature",
            "com.launchdarkly.openfeature"),
    "go": ("github.com/open-feature/go-sdk-contrib/providers", "github.com/canopy-labs/featureflip-go-openfeature",
           "github.com/launchdarkly/openfeature-go-server"),
    "python": ("openfeature.contrib.provider", "featureflip_openfeature", "ld_openfeature"),
    "csharp": ("OpenFeature.Contrib.Providers", "Featureflip.OpenFeature", "LaunchDarkly.OpenFeature"),
}
_SEPARATOR = {"jvm": ".", "go": "/", "python": ".", "csharp": "."}

#: Provider and hook SPI method names, per family: a declaration of one anywhere extends.
_SPI = {
    "jvm": re.compile(r"\bget(?:Boolean|String|Integer|Double|Object)Evaluation\b"),
    "go": re.compile(r"\)\s*(?:Boolean|String|Int|Float|Object)Evaluation\s*\("),
    "csharp": re.compile(r"\bResolve(?:Boolean|String|Integer|Double|Structure)ValueAsync\b"),
    "python": re.compile(r"\bresolve_(?:boolean|string|integer|float|object)_details\b"),
}

#: The SDK's non-read API, called anywhere: in every file of the language.
_FORBIDDEN = {
    "jvm": re.compile(
        r"\.\s*(?:addHooks|clearHooks|getHooks|setEvaluationContext|setTransactionContext|setTransactionContextPropagator"
        r"|onProviderReady|onProviderConfigurationChanged|onProviderError|onProviderStale|removeHandler"
        r"|getProvider|shutdown|track)\s*\(|\.\s*(?:provider|evaluationContext)\s*=(?!=)"
    ),
    "go": re.compile(r"\.\s*(?:AddHooks|AddHandler|RemoveHandler|SetEvaluationContext|Track|WithHooks|SetNamedProvider\w*)\s*\("),
    "python": re.compile(
        r"\.\s*(?:add_hooks|clear_hooks|get_hooks|set_evaluation_context|set_transaction_context|add_handler|remove_handler"
        r"|shutdown|clear_providers|track)\s*\(|(?<![\w.])(?:add_hooks|set_evaluation_context|add_handler)\s*\("
    ),
    "csharp": re.compile(
        r"\.\s*(?:AddHooks|ClearHooks|GetHooks|SetContext|AddHandler|RemoveHandler|ShutdownAsync|SetTransactionContext\w*|Track)\s*\("
    ),
}

#: Provider registrations, anywhere: the argument must be a vendor's construction.
_REGISTRATIONS = {
    "jvm": re.compile(r"\bsetProvider(?:AndWait)?\s*\("),
    "go": re.compile(r"\bSetProvider(?:AndWait)?\s*\("),
    "python": re.compile(r"\bset_provider\s*\("),
    "csharp": re.compile(r"\bSetProvider(?:Async)?\s*\("),
}

_MARKERS = {
    "jvm": re.compile(r"\bdev\.openfeature\b"),
    "go": re.compile(r"github\.com/open-feature/"),
    "python": re.compile(r"^\s*(?:from|import)\s+openfeature\b", re.M),
    "csharp": re.compile(r"\bOpenFeature\b"),
}
_SUFFIXES = {"jvm": (".kt", ".kts", ".java"), "go": (".go",), "csharp": (".cs",), "python": (".py",)}


def _vendor(family: str, path: str, repo_dir: str | None = None) -> bool:
    """Whether a package or module path is a vendor's: one of :data:`VENDOR_PACKAGES` or
    below it, on a module boundary (``featureflip_openfeature_local`` is not
    ``featureflip_openfeature``); in Go, not one any ``go.mod`` of the checkout replaces."""
    separator = _SEPARATOR[family]
    path = path.rstrip(separator)
    if not any(path == p or path.startswith(p + separator) for p in VENDOR_PACKAGES[family]):
        return False
    if family == "go" and repo_dir is not None and _go_replaced(repo_dir, path):
        return False
    return True


def _go_replaced(repo_dir: str, path: str) -> bool:
    """Whether a ``replace`` directive of any ``go.mod`` in the checkout covers ``path`` (to a
    local directory or another module): the code built is not the vendor's."""
    memo = source_index.run_memo("openfeature_use.go_replaces")
    key = source_index.checkout_root(repo_dir)
    replaced = memo.get(key) if memo is not None else None
    if replaced is None:
        replaced = []
        for mod in Path(key).rglob("go.mod"):
            if any(part in ("node_modules", ".git") for part in mod.parts):
                continue
            try:
                text = mod.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for block in re.findall(r"^\s*replace\s*\((.*?)^\s*\)", text, re.M | re.S):
                replaced.extend(re.findall(r"^\s*([^\s=]+)(?:\s+\S+)?\s*=>", block, re.M))
            replaced.extend(re.findall(r"^\s*replace\s+([^\s(=]+)(?:\s+\S+)?\s*=>", text, re.M))
        if memo is not None:
            memo[key] = replaced
    return any(path == module or path.startswith(module + "/") for module in replaced)


def _python_shadowed(repo_dir: str, module: str) -> bool:
    """Whether the repository holds the vendor's top-level package or module itself (a
    ``<pkg>/`` directory or a ``<pkg>.py``): an import may load that copy instead."""
    top = module.split(".", 1)[0]
    for source in source_index.files(repo_dir, (".py",), with_ignored=True):
        parts = Path(source.path).parts
        if top in parts[:-1] or parts[-1] == f"{top}.py":
            return True
    return False


def _balanced_end(text: str, start: int) -> int:
    """The index just after the `)` that closes the `(` before ``start``."""
    depth, i = 1, start
    while i < len(text) and depth:
        if text[i] == '"':
            close = re.compile(r'(?<!\\)"').search(text, i + 1)
            i = close.end() if close else len(text)
            continue
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
    return i


# --- per-file vendor constructions ---------------------------------------------------------------


def _jvm_imports(text: str) -> dict[str, str]:
    """Simple name -> qualified name, for a file's single-type imports."""
    found: dict[str, str] = {}
    for path, alias in re.findall(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;?\s*(?:as\s+(\w+))?\s*$", text, re.M):
        found[alias or path.rsplit(".", 1)[-1]] = path
    return found


def _vendor_construction(family: str, text: str, rest: str, declares, repo_dir: str | None = None) -> bool:
    """Whether a registration's argument list (``rest`` starts just after its ``(``) is one
    direct construction of a vendor's provider class or constructor, with no class body,
    and nothing else."""
    if family == "jvm":
        match = re.match(r"\s*(?:new\s+)?([\w.]+)\s*(?:<[^>]*>)?\s*\(", rest)
        if match is None:
            return False
        spelled = match.group(1)
        if "." in spelled:
            qualified = spelled
        else:
            qualified = _jvm_imports(text).get(spelled, "")
            if declares(spelled):
                return False  # a repository type of that name may be what the file means
        if not qualified or not _vendor(family, qualified.rsplit(".", 1)[0]):
            return False
    elif family == "go":
        match = re.match(r"\s*(\w+)\.(\w+)\s*\(", rest)
        if match is None:
            return False
        imports = _go_imports(text)
        if not _vendor(family, imports.get(match.group(1), ""), repo_dir):
            return False
    elif family == "python":
        match = re.match(r"\s*([\w.]+)\s*\(", rest)
        if match is None:
            return False
        spelled = match.group(1)
        origin = _py_origin(text, spelled.split(".")[0])
        if origin is None or not _vendor(family, origin) or (repo_dir is not None and _python_shadowed(repo_dir, origin)):
            return False
    else:  # csharp
        match = re.match(r"\s*new\s+([\w.]+)\s*\(", rest)
        if match is None:
            return False
        spelled = match.group(1)
        if "." in spelled:
            if not _vendor(family, spelled.rsplit(".", 1)[0]):
                return False
        elif declares(spelled) or not any(
            _vendor(family, ns) for ns in re.findall(r"^\s*using\s+([\w.]+)\s*;", text, re.M)
        ):
            return False
    after = rest[_balanced_end(rest, match.end()):].lstrip()
    return after.startswith(")")  # the registration closes right after: no class body, no second argument


def _go_imports(text: str) -> dict[str, str]:
    """Local name -> import path, for a Go file's imports (an unaliased path binds its last element)."""
    found: dict[str, str] = {}
    for alias, path in re.findall(r'(?:^|\n)\s*(?:import\s+)?(\w+|_|\.)?\s*"([^"\n]+)"', text):
        if alias in ("_", "."):
            continue
        found[alias or path.rstrip("/").rsplit("/", 1)[-1]] = path
    return found


def _py_origin(text: str, name: str) -> str | None:
    """The module a Python file imports ``name`` from (``from m import name``), or the module
    ``name`` is (``import m``)."""
    for module, names in re.findall(r"^\s*from\s+([\w.]+)\s+import\s+([^\n]+)", text, re.M):
        for item in re.split(r"\s*,\s*", names.strip("() \\")):
            real, _, alias = item.partition(" as ")
            if (alias.strip() or real.strip()) == name:
                return module
    for module, alias in re.findall(r"^\s*import\s+([\w.]+)(?:\s+as\s+(\w+))?", text, re.M):
        if (alias or module.split(".")[0]) == name:
            return module
    return None


# --- files naming the SDK ------------------------------------------------------------------------

_JVM_TYPES = frozenset({"OpenFeatureAPI", "Client", "EvaluationContext", "MutableContext", "ImmutableContext", "Value"})
_JVM_API_CALLS = frozenset({"getClient", "setProvider", "setProviderAndWait"})


def _jvm_file(text: str) -> bool:
    for path, alias in re.findall(r"^\s*import\s+(?:static\s+)?(dev\.openfeature\.[\w.]+(?:\.\*)?)\s*;?\s*(?:as\s+(\w+))?", text, re.M):
        if _vendor("jvm", path.rsplit(".", 1)[0]):
            continue  # a vendor's provider package: its options, builders and classes
        if path.endswith(".*") or alias or path.rsplit(".", 1)[-1] not in _JVM_TYPES:
            return False
    body = re.sub(r"^\s*(?:import|package)\b[^\n]*", "", text, flags=re.M)
    for match in re.finditer(r"\bdev\.openfeature\.[\w.]*?\.([A-Z]\w*)", body):
        if not _vendor("jvm", match.group(0).rsplit(".", 1)[0]) and match.group(1) not in _JVM_TYPES:
            return False
    for match in re.finditer(r"\bOpenFeatureAPI\b", body):
        # Java's `OpenFeatureAPI.getInstance().…`; the Kotlin SDK's `OpenFeatureAPI` is an object.
        chain = re.match(r"(?:\s*\.\s*getInstance\s*\(\s*\))?\s*\.\s*(\w+)\s*(\(|=)?", body[match.end():])
        if chain is None or chain.group(1) not in _JVM_API_CALLS or chain.group(2) != "(":
            return False  # held in a variable, a property set, any other call
    return True


_GO_ALLOWED = frozenset(
    {"NewClient", "NewDefaultClient", "NewEvaluationContext", "NewTargetlessEvaluationContext", "EvaluationContext",
     "Client", "IClient", "SetProvider", "SetProviderAndWait"}
)


def _go_file(text: str) -> bool:
    for alias, path in _go_imports(text).items():
        if not path.startswith("github.com/open-feature/") or _vendor("go", path):
            continue
        if not re.fullmatch(r"github\.com/open-feature/go-sdk(?:/v\d+)?/openfeature", path):
            return False  # memprovider, hooks, testing, …
        for match in re.finditer(rf"(?<![\w.]){re.escape(alias)}\.(\w+)", text):
            if match.group(1) not in _GO_ALLOWED:
                return False
    if re.search(r'(?:^|\n)\s*(?:import\s+)?[_.]\s*"github\.com/open-feature/', text):
        return False
    return True


_PY_NAMES = frozenset({"api", "get_client", "EvaluationContext", "OpenFeatureClient", "set_provider"})


def _python_file(text: str) -> bool:
    for module, names in re.findall(r"^\s*from\s+(openfeature[\w.]*)\s+import\s+([^\n]+)", text, re.M):
        if _vendor("python", module):
            continue
        for item in re.split(r"\s*,\s*", names.strip("() \\")):
            if not item:
                continue
            name, _, alias = item.partition(" as ")
            if name.strip() not in _PY_NAMES or alias.strip():
                return False
    for module, alias in re.findall(r"^\s*import\s+(openfeature[\w.]*)(?:\s+as\s+(\w+))?", text, re.M):
        if _vendor("python", module):
            continue
        if module not in ("openfeature", "openfeature.api") or (alias and alias != "api"):
            return False
    for spelled in ("api", "openfeature.api"):
        for match in re.finditer(rf"(?<![\w.]){re.escape(spelled)}\.(\w+)", text):
            if match.group(1) not in ("get_client", "set_provider"):
                return False
    return True


def _csharp_file(text: str) -> bool:
    if re.search(r":\s*(?:[\w.]*\.)?(?:FeatureProvider|Hook)\b|\bInMemoryProvider\b", text):
        return False
    for match in re.finditer(r"\bApi\s*\.\s*Instance\s*\.\s*(\w+)\s*(\(|=)?", text):
        if match.group(1) not in ("GetClient", "SetProviderAsync", "SetProvider") or match.group(2) != "(":
            return False
    return True


_FILES = {"jvm": _jvm_file, "go": _go_file, "python": _python_file, "csharp": _csharp_file}


def _declares(repo_dir: str, family: str):
    if family == "jvm":
        from flag_cleanup.jvm_entry_accessors import _declared_type

        return lambda name: _declared_type(repo_dir, name)
    if family == "csharp":
        from flag_cleanup import key_proof

        return lambda name: key_proof.repository_declares_type(
            repo_dir, (".cs",), name, r"\b(?:class|interface|struct|record)\s+@?{name}\b"
        )
    return lambda name: False


def repository_extends(repo_dir: str, family: str) -> bool:
    """Whether the repository uses OpenFeature beyond the whitelist (see the module docstring)."""
    memo = source_index.run_memo("openfeature_use.repository_extends")
    key = (source_index.checkout_root(repo_dir), family)
    if memo is not None and key in memo:
        return memo[key]
    declares = _declares(repo_dir, family)
    found = False
    for source in source_index.files(repo_dir, _SUFFIXES[family], with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _SPI[family].search(text) or _FORBIDDEN[family].search(text):
            found = True
        elif any(not _vendor_construction(family, text, text[m.end():], declares, repo_dir) for m in _REGISTRATIONS[family].finditer(text)):
            found = True
        elif _MARKERS[family].search(text) and not _FILES[family](text):
            found = True
        if found:
            break
    if memo is not None:
        memo[key] = found
    return found
