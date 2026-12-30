"""Typed flag reads of known SDKs, by language: the receiver type, where it comes from, and
which argument of which method is the flag's key.

A repository accessor that hands its key to one of these, on a receiver whose declared
type the file provably imports from the SDK, reads the flag under that key: the SDK's own
signature types every other argument (an evaluation context, a default value, a user
key), and a statically typed language enforces those types at the call. So the other
arguments are not judged as a possible string the key is tested against. Python is
dynamic: there only a context the SDK's own constructor builds is added to what an
argument may be.

Each entry names the SDK's public reference for the signature. A read is listed only
when its key's position is documented and its value is a boolean: a string, number or
JSON variation answers a value the accessor may compare or transform, and a method that
returns a wrapper (a detail, an evaluation result) or the flag's negation (``isOff``) is
not a read of the value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Read:
    """One SDK type and its typed BOOLEAN reads (a string, number or JSON variation
    answers a value the accessor may compare or transform, so it is never listed)."""

    sdk: str
    #: The type's simple name as a declaration spells it.
    type_name: str
    #: Where the type comes from: JVM qualified names, C# namespaces, Go import paths
    #: (exact, a major-version suffix ``/vN`` allowed), Python modules.
    origins: tuple[str, ...]
    #: Method name -> the argument position of the flag's key.
    reads: dict[str, int]
    #: A generic read is boolean only when this argument says so: JVM the class
    #: literal at this position (``Boolean.class``), C# and Python the default value
    #: (a ``true``/``false`` literal) at this position.
    boolean_argument: int | None = None
    #: Method name -> the argument position of the default value the read is handed
    #: (what it returns when it cannot evaluate). Go only, and only where documented.
    defaults: dict[str, int] | None = None
    #: Methods of the type that answer whether the client can evaluate yet
    #: (LaunchDarkly's ``Initialized()``), taking nothing. Go only.
    ready: tuple[str, ...] = ()


def _same(position: int, *names: str) -> dict[str, int]:
    return {name: position for name in names}


#: Java and Kotlin. The origins are qualified type names, matched against the file's imports.
JVM: tuple[Read, ...] = (
    # LaunchDarkly server-side Java: LDClientInterface.boolVariation(String featureKey, LDContext context, boolean defaultValue)
    # https://launchdarkly.github.io/java-server-sdk/com/launchdarkly/sdk/server/interfaces/LDClientInterface.html
    Read("LaunchDarkly", "LDClientInterface", ("com.launchdarkly.sdk.server.interfaces.LDClientInterface", "com.launchdarkly.client.LDClientInterface"), _same(0, "boolVariation")),
    Read("LaunchDarkly", "LDClient", ("com.launchdarkly.sdk.server.LDClient", "com.launchdarkly.client.LDClient"), _same(0, "boolVariation")),
    # LaunchDarkly Android: LDClientInterface.boolVariation(String flagKey, boolean defaultValue)
    # https://launchdarkly.github.io/android-client-sdk/com/launchdarkly/sdk/android/LDClientInterface.html
    Read("LaunchDarkly", "LDClientInterface", ("com.launchdarkly.sdk.android.LDClientInterface",), _same(0, "boolVariation")),
    Read("LaunchDarkly", "LDClient", ("com.launchdarkly.sdk.android.LDClient",), _same(0, "boolVariation")),
    # OpenFeature Java: Features.getBooleanValue(String key, Boolean defaultValue[, EvaluationContext ctx])
    # https://javadoc.io/doc/dev.openfeature/sdk/latest/dev/openfeature/sdk/Features.html
    Read("OpenFeature", "Client", ("dev.openfeature.sdk.Client",), _same(0, "getBooleanValue")),
    Read("OpenFeature", "Features", ("dev.openfeature.sdk.Features",), _same(0, "getBooleanValue")),
    # OpenFeature Kotlin: Client.getBooleanValue(key: String, defaultValue: Boolean[, context])
    # https://github.com/open-feature/kotlin-sdk#usage
    Read("OpenFeature", "Client", ("dev.openfeature.kotlin.sdk.Client",), _same(0, "getBooleanValue")),
    Read("OpenFeature", "Features", ("dev.openfeature.kotlin.sdk.Features",), _same(0, "getBooleanValue")),
    # Unleash Java: Unleash.isEnabled(String toggleName[, UnleashContext context][, boolean defaultSetting])
    # https://docs.getunleash.io/reference/sdks/java
    Read("Unleash", "Unleash", ("io.getunleash.Unleash", "no.finn.unleash.Unleash"), _same(0, "isEnabled")),
    Read("Unleash", "DefaultUnleash", ("io.getunleash.DefaultUnleash", "no.finn.unleash.DefaultUnleash"), _same(0, "isEnabled")),
    # ConfigCat Java/Android: ConfigCatClient.getValue(Class<T> classOfT, String key[, User user], T defaultValue):
    # boolean only with `Boolean.class`. https://configcat.com/docs/sdk-reference/java/
    Read("ConfigCat", "ConfigCatClient", ("com.configcat.ConfigCatClient",), _same(1, "getValue"), boolean_argument=0),
    # Flagsmith Java: Flags.isFeatureEnabled(String featureName).
    # https://docs.flagsmith.com/clients/server-side
    Read("Flagsmith", "Flags", ("com.flagsmith.models.Flags",), _same(0, "isFeatureEnabled")),
    # GrowthBook Java: GrowthBook.isOn(String featureKey). https://docs.growthbook.io/lib/java
    Read("GrowthBook", "GrowthBook", ("growthbook.sdk.java.GrowthBook",), _same(0, "isOn")),
    # Featureflip Java: FeatureflipClient.boolVariation(String key, EvaluationContext context, boolean defaultValue)
    # https://featureflip.io/docs/sdks/java/
    Read("Featureflip", "FeatureflipClient", ("io.featureflip.client.FeatureflipClient",), _same(0, "boolVariation")),
    # Featureflip Android: FeatureflipClient.boolVariation(key: String, defaultValue: Boolean)
    # https://featureflip.io/docs/sdks/android/
    Read("Featureflip", "FeatureflipClient", ("dev.featureflip.android.FeatureflipClient",), _same(0, "boolVariation")),
)

#: C#. The origins are namespaces a `using` directive must bring in.
CSHARP: tuple[Read, ...] = (
    # LaunchDarkly .NET server: ILdClient.BoolVariation(string key, Context context, bool defaultValue = false)
    # https://launchdarkly.github.io/dotnet-server-sdk/api/LaunchDarkly.Sdk.Server.Interfaces.ILdClient.html
    Read("LaunchDarkly", "ILdClient", ("LaunchDarkly.Sdk.Server.Interfaces",), _same(0, "BoolVariation")),
    Read("LaunchDarkly", "LdClient", ("LaunchDarkly.Sdk.Server",), _same(0, "BoolVariation")),
    # OpenFeature .NET: IFeatureClient.GetBooleanValueAsync(string flagKey, bool defaultValue, EvaluationContext? context = null, …)
    # https://openfeature.dev/docs/reference/technologies/server/dotnet
    Read("OpenFeature", "IFeatureClient", ("OpenFeature",), _same(0, "GetBooleanValueAsync")),
    Read("OpenFeature", "FeatureClient", ("OpenFeature",), _same(0, "GetBooleanValueAsync")),
    # Unleash .NET: IUnleash.IsEnabled(string toggleName[, UnleashContext context][, bool defaultSetting])
    # https://docs.getunleash.io/reference/sdks/dotnet
    Read("Unleash", "IUnleash", ("Unleash",), _same(0, "IsEnabled")),
    # ConfigCat .NET: IConfigCatClient.GetValue<T>(string key, T defaultValue, User? user = null): boolean only
    # with a `true`/`false` default. https://configcat.com/docs/sdk-reference/dotnet/
    Read("ConfigCat", "IConfigCatClient", ("ConfigCat.Client",), _same(0, "GetValue", "GetValueAsync"), boolean_argument=1),
    # Flagsmith .NET: IFlags.IsFeatureEnabled(string featureName). https://docs.flagsmith.com/clients/server-side
    Read("Flagsmith", "IFlags", ("Flagsmith",), _same(0, "IsFeatureEnabled")),
    # GrowthBook .NET: GrowthBook.IsOn(string key). https://docs.growthbook.io/lib/csharp
    Read("GrowthBook", "GrowthBook", ("GrowthBook",), _same(0, "IsOn")),
    # Featureflip .NET: IFeatureflipClient.BoolVariation(string key, EvaluationContext context, bool defaultValue)
    # https://featureflip.io/docs/sdks/csharp/
    Read("Featureflip", "IFeatureflipClient", ("Featureflip.Client",), _same(0, "BoolVariation")),
    Read("Featureflip", "FeatureflipClient", ("Featureflip.Client",), _same(0, "BoolVariation")),
)

#: Go. The origins are import paths, matched exactly (a ``/vN`` major-version suffix allowed).
GO: tuple[Read, ...] = (
    # LaunchDarkly Go server: (*LDClient).BoolVariation(key string, context ldcontext.Context, defaultVal bool) (bool, error)
    # https://pkg.go.dev/github.com/launchdarkly/go-server-sdk/v7#LDClient.BoolVariation
    # (*LDClient).BoolVariationCtx(ctx context.Context, key string, context ldcontext.Context, defaultVal bool) (bool, error)
    # https://pkg.go.dev/github.com/launchdarkly/go-server-sdk/v7#LDClient.BoolVariationCtx
    # (*LDClient).Initialized() bool: false until the client can evaluate, when every read returns its default.
    # https://pkg.go.dev/github.com/launchdarkly/go-server-sdk/v7#LDClient.Initialized
    Read(
        "LaunchDarkly",
        "LDClient",
        ("github.com/launchdarkly/go-server-sdk", "gopkg.in/launchdarkly/go-server-sdk.v5"),
        {"BoolVariation": 0, "BoolVariationCtx": 1},
        defaults={"BoolVariation": 2, "BoolVariationCtx": 3},
        ready=("Initialized",),
    ),
    # OpenFeature Go: (*Client).BooleanValue(ctx context.Context, flag string, defaultValue bool, evalCtx EvaluationContext, …): the flag is second.
    # https://pkg.go.dev/github.com/open-feature/go-sdk/openfeature#Client.BooleanValue
    Read("OpenFeature", "Client", ("github.com/open-feature/go-sdk/openfeature",), _same(1, "BooleanValue")),
    Read("OpenFeature", "IClient", ("github.com/open-feature/go-sdk/openfeature",), _same(1, "BooleanValue")),
    # Unleash Go: (*Client).IsEnabled(feature string, options ...FeatureOption) bool.
    # https://pkg.go.dev/github.com/Unleash/unleash-client-go/v4#Client.IsEnabled
    Read("Unleash", "Client", ("github.com/Unleash/unleash-client-go",), _same(0, "IsEnabled")),
    # ConfigCat Go: (*Client).GetBoolValue(key string, defaultValue bool, user User) bool.
    # https://pkg.go.dev/github.com/configcat/go-sdk/v9#Client.GetBoolValue
    Read("ConfigCat", "Client", ("github.com/configcat/go-sdk",), _same(0, "GetBoolValue")),
    # Flagsmith Go: Flags.IsFeatureEnabled(featureName string) (bool, error).
    # https://pkg.go.dev/github.com/Flagsmith/flagsmith-go-client/v3#Flags.IsFeatureEnabled
    Read("Flagsmith", "Flags", ("github.com/Flagsmith/flagsmith-go-client",), _same(0, "IsFeatureEnabled")),
    # Featureflip Go: (*Client).BoolVariation(key string, ctx EvaluationContext, defaultValue bool) bool.
    # https://featureflip.io/docs/sdks/go/
    Read("Featureflip", "Client", ("github.com/canopy-labs/featureflip-go",), _same(0, "BoolVariation")),
)

#: Go functions of an SDK or the standard library that only build a value (no shared state,
#: no I/O, no callback kept to run later): an argument made by one has no effect a fold could
#: drop. Import-path pattern (a ``/vN`` element allowed where the SDK has one) -> (the
#: package clause an unaliased import binds, the function names). Each verified in source.
GO_PURE_CALLS: dict[str, tuple[str, frozenset[str]]] = {
    # https://pkg.go.dev/context#Background, #TODO
    r"context": ("context", frozenset({"Background", "TODO"})),
    # https://pkg.go.dev/github.com/launchdarkly/go-sdk-common/v3/ldcontext (constructors.go,
    # builder_simple.go, builder_multi.go in v3.3.0/v3.6.0: local builders and struct literals)
    r"github\.com/launchdarkly/go-sdk-common(/v\d+)?/ldcontext": (
        "ldcontext",
        # `Kind` is `type Kind string`: a conversion. Not `Builder.TryBuild`: it returns
        # `(Context, error)`, which Go spreads only as a call's sole argument, never beside a key.
        frozenset({"New", "NewWithKind", "NewMulti", "NewBuilder", "NewBuilderWithCapacity", "NewBuilderFromContext", "NewMultiBuilder", "Kind"}),
    ),
    # https://pkg.go.dev/github.com/launchdarkly/go-sdk-common/v3/ldvalue (struct literals)
    r"github\.com/launchdarkly/go-sdk-common(/v\d+)?/ldvalue": ("ldvalue", frozenset({"Null", "Bool", "Int", "Float64", "String"})),
    # https://pkg.go.dev/github.com/open-feature/go-sdk/openfeature#NewEvaluationContext (v1.20.0:
    # copies the attribute map into a new struct), #NewTargetlessEvaluationContext
    r"github\.com/open-feature/go-sdk/openfeature": (
        "openfeature",
        frozenset({"NewEvaluationContext", "NewTargetlessEvaluationContext"}),
    ),
    # https://pkg.go.dev/github.com/Unleash/unleash-client-go/v4#WithContext, #WithFallback (v4.5.0
    # config.go: a closure storing the value). NOT WithFallbackFunc: the client calls that
    # callback when it evaluates (client.go, `opts.fallbackFunc(featureName, ctx)`).
    r"github\.com/Unleash/unleash-client-go(/v\d+)?": ("unleash", frozenset({"WithContext", "WithFallback"})),
}

#: Methods that only change a builder of an SDK's own (and return it, or the value it built):
#: pure when the builder is one the same expression just made with a :data:`GO_PURE_CALLS`
#: constructor, never on a builder held anywhere else. (import-path pattern, type) -> names.
GO_PURE_BUILDERS: dict[tuple[str, str], frozenset[str]] = {
    (r"github\.com/launchdarkly/go-sdk-common(/v\d+)?/ldcontext", "Builder"): frozenset(
        {"Kind", "Key", "Name", "Anonymous", "SetString", "SetBool", "SetInt", "SetFloat64", "SetValue", "Private", "Build"}
    ),
    (r"github\.com/launchdarkly/go-sdk-common(/v\d+)?/ldcontext", "MultiBuilder"): frozenset({"Add", "Build"}),
}

#: SDK types that are function types (a value of one is code the SDK calls when it reads):
#: Unleash v4.5.0 config.go `type FeatureOption func(*featureOption)`, `type FallbackFunc
#: func(…) bool`, `type VariantOption func(*variantOption)`; OpenFeature v1.20.0 client.go
#: `type Option func(*EvaluationOptions)`. Import-path pattern -> type names.
GO_SDK_FUNCTION_TYPES: dict[str, frozenset[str]] = {
    r"github\.com/Unleash/unleash-client-go(/v\d+)?": frozenset({"FeatureOption", "FallbackFunc", "VariantOption"}),
    r"github\.com/open-feature/go-sdk/openfeature": frozenset({"Option"}),
}


def go_sdk_function_type(import_path: str, name: str) -> bool:
    return any(re.fullmatch(pattern, import_path) and name in names for pattern, names in GO_SDK_FUNCTION_TYPES.items())


#: The constructors that make each builder type.
GO_BUILDER_CONSTRUCTORS: dict[str, tuple[str, str]] = {
    "NewBuilder": ("ldcontext", "Builder"),
    "NewBuilderWithCapacity": ("ldcontext", "Builder"),
    "NewBuilderFromContext": ("ldcontext", "Builder"),
    "NewMultiBuilder": ("ldcontext", "MultiBuilder"),
}


def go_pure_call(import_path: str, name: str) -> bool:
    return any(re.fullmatch(pattern, import_path) and name in names for pattern, (_, names) in GO_PURE_CALLS.items())


def go_pure_clause(import_path: str) -> str | None:
    """The package clause of a :data:`GO_PURE_CALLS` package, or None."""
    return next((clause for pattern, (clause, _) in GO_PURE_CALLS.items() if re.fullmatch(pattern, import_path)), None)


def go_builder_method(import_path: str, type_name: str, method: str) -> bool:
    return any(
        re.fullmatch(pattern, import_path) and kind == type_name and method in names
        for (pattern, kind), names in GO_PURE_BUILDERS.items()
    )


#: Python. The origins are modules the receiver's class is imported from.
PYTHON: tuple[Read, ...] = (
    # LaunchDarkly Python: LDClient.variation(key: str, context: Context, default: Any): boolean only with a
    # `True`/`False` default. https://launchdarkly-python-sdk.readthedocs.io/en/latest/api-main.html#ldclient.client.LDClient.variation
    Read("LaunchDarkly", "LDClient", ("ldclient", "ldclient.client"), _same(0, "variation"), boolean_argument=2),
    # OpenFeature Python: OpenFeatureClient.get_boolean_value(flag_key, default_value, evaluation_context=None, …).
    # https://openfeature.dev/docs/reference/technologies/server/python
    Read("OpenFeature", "OpenFeatureClient", ("openfeature.client", "openfeature"), _same(0, "get_boolean_value")),
    # Unleash Python: UnleashClient.is_enabled(feature_name, context=None, fallback_function=None).
    # https://docs.getunleash.io/reference/sdks/python
    Read("Unleash", "UnleashClient", ("UnleashClient",), _same(0, "is_enabled")),
    # ConfigCat Python: ConfigCatClient.get_value(key, default_value, user=None): boolean only with a `True`/`False` default.
    # https://configcat.com/docs/sdk-reference/python/
    Read("ConfigCat", "ConfigCatClient", ("configcatclient", "configcatclient.configcatclient"), _same(0, "get_value"), boolean_argument=1),
    # Flagsmith Python: Flags.is_feature_enabled(feature_name). https://docs.flagsmith.com/clients/server-side
    Read("Flagsmith", "Flags", ("flagsmith.models",), _same(0, "is_feature_enabled")),
    # GrowthBook Python: GrowthBook.is_on(key). https://docs.growthbook.io/lib/python
    Read("GrowthBook", "GrowthBook", ("growthbook",), _same(0, "is_on")),
    # PostHog Python: Posthog.feature_enabled(key, distinct_id, …). https://posthog.com/docs/libraries/python#feature-flags
    Read("PostHog", "Posthog", ("posthog",), _same(0, "feature_enabled")),
    # Featureflip Python: FeatureflipClient.variation(key: str, context: dict, default: T, track: bool = True):
    # boolean only with a `True`/`False` default. https://featureflip.io/docs/sdks/python/
    Read("Featureflip", "FeatureflipClient", ("featureflip", "featureflip.client"), _same(0, "variation"), boolean_argument=2),
)

@dataclass(frozen=True)
class ModuleRead:
    """A boolean read an SDK's package offers as a plain function."""

    sdk: str
    #: The argument position of the flag's key.
    position: int
    #: Settings naming a model of the application's own that the function runs.
    extended_by: str | None = None


#: Python functions, by the qualified name an import gives them. Which repository code can
#: stand behind such a name is :mod:`flag_cleanup.python_sdk_modules`'s to rule out.
PYTHON_MODULE_READS: dict[str, ModuleRead] = {
    # django-waffle: flag_is_active(request, flag_name, read_only=False), switch_is_active(switch_name),
    # sample_is_active(sample_name). None calls another. https://waffle.readthedocs.io/en/stable/usage/views.html
    "waffle.flag_is_active": ModuleRead("django-waffle", 1, r"WAFFLE_\w*_MODEL\b"),
    "waffle.switch_is_active": ModuleRead("django-waffle", 0, r"WAFFLE_\w*_MODEL\b"),
    "waffle.sample_is_active": ModuleRead("django-waffle", 0, r"WAFFLE_\w*_MODEL\b"),
    # PostHog: posthog.feature_enabled(key, distinct_id, groups=None, …).
    # https://posthog.com/docs/libraries/python#feature-flags
    "posthog.feature_enabled": ModuleRead("PostHog", 0, r"\bdefault_client\b"),
}


#: Python calls that build an SDK's evaluation context (``Context.builder("k").build()``,
#: ``Context.create("k")``, ``EvaluationContext(targeting_key="k")``), by the class's
#: simple name and the modules it comes from: an argument they build is no string.
PYTHON_CONTEXTS: dict[str, tuple[str, ...]] = {
    # https://launchdarkly-python-sdk.readthedocs.io/en/latest/api-main.html#ldclient.Context
    "Context": ("ldclient", "ldclient.context"),
    # https://openfeature.dev/docs/reference/technologies/server/python#evaluation-context
    "EvaluationContext": ("openfeature.evaluation_context",),
}


#: The package name an unaliased Go import of each SDK binds (``import "github.com/launchdarkly/go-server-sdk/v7"`` is ``ldclient``).
GO_PACKAGE_NAMES: dict[str, str] = {
    "LaunchDarkly": "ldclient",
    "OpenFeature": "openfeature",
    "Unleash": "unleash",
    "ConfigCat": "configcat",
    "Flagsmith": "flagsmith",
    "Featureflip": "featureflip",
}


def jvm_reads(type_name: str) -> list[Read]:
    return [r for r in JVM if r.type_name == type_name]


def csharp_reads(type_name: str) -> list[Read]:
    return [r for r in CSHARP if r.type_name == type_name]


def go_reads(type_name: str, import_path: str) -> list[Read]:
    """Exact import-path match: a sub-package of the SDK (``…/go-server-sdk/v7/ldcomponents``)
    is not the SDK's client package."""
    return [r for r in GO if r.type_name == type_name and any(go_path_is(import_path, o) for o in r.origins)]


def go_path_is(import_path: str, origin: str) -> bool:
    return import_path == origin or re.fullmatch(re.escape(origin) + r"/v\d+", import_path) is not None


def python_reads(type_name: str) -> list[Read]:
    return [r for r in PYTHON if r.type_name == type_name]


#: SDKs whose read runs a provider or hooks the application may implement or register itself:
#: OpenFeature. With one in the repository, any read of the SDK may answer from the
#: repository's own code (which an unjudged sibling argument may change), so it refuses.
EXTENSIBLE = frozenset({"OpenFeature"})

#: OpenFeature's boolean reads by method name, per language family: a read of one of these
#: refuses, direct or wrapped, typed or not, when the repository extends OpenFeature.
OPENFEATURE_READS = {
    "jvm": frozenset({"getBooleanValue", "getBooleanDetails"}),
    "go": frozenset({"BooleanValue", "BooleanValueDetails"}),
    "csharp": frozenset({"GetBooleanValueAsync", "GetBooleanDetailsAsync"}),
    "python": frozenset({"get_boolean_value", "get_boolean_details"}),
}

#: Whether a repository extends OpenFeature is decided by :mod:`flag_cleanup.openfeature_use`
#: (a whitelist of the SDK's API every file that names it may use).


@dataclass(frozen=True)
class LibraryMethod:
    """One documented method of a library type outside the flag SDKs, by its exact
    signature: what it returns, and, for a typed boolean read of a key-value store, where
    the key is."""

    #: The declaring type's qualified name.
    owner: str
    method: str
    #: The argument count the signature takes (no overloads by default value).
    arity: int
    #: The returned type's qualified name, or ``"boolean"``.
    returns: str
    #: For a boolean read under a key: the key's argument position.
    key: int | None = None
    #: For such a read: the position of the value it returns when the store holds no
    #: value under the key (``getBoolean(key, defValue)``). The signature types it, and
    #: it cannot change which key is read.
    default: int | None = None
    #: A query of the store under a key that reads no value and changes nothing
    #: (``contains(key)``): the key's argument position.
    lookup: int | None = None


#: JVM library methods (Java and Kotlin). Exact signatures only, each one documented by
#: its library; a method whose return type depends on its arguments is never listed.
JVM_LIBRARY: tuple[LibraryMethod, ...] = (
    # android.content.SharedPreferences: boolean getBoolean(String key, boolean defValue)
    # https://developer.android.com/reference/android/content/SharedPreferences#getBoolean(java.lang.String,%20boolean)
    LibraryMethod("android.content.SharedPreferences", "getBoolean", 2, "boolean", key=0, default=1),
    # android.content.SharedPreferences: boolean contains(String key)
    # https://developer.android.com/reference/android/content/SharedPreferences#contains(java.lang.String)
    LibraryMethod("android.content.SharedPreferences", "contains", 1, "boolean", lookup=0),
    # android.content.Context: SharedPreferences getSharedPreferences(String name, int mode)
    LibraryMethod("android.content.Context", "getSharedPreferences", 2, "android.content.SharedPreferences"),
    # androidx.preference.PreferenceManager / android.preference.PreferenceManager (static):
    # SharedPreferences getDefaultSharedPreferences(Context context)
    LibraryMethod("androidx.preference.PreferenceManager", "getDefaultSharedPreferences", 1, "android.content.SharedPreferences"),
    LibraryMethod("android.preference.PreferenceManager", "getDefaultSharedPreferences", 1, "android.content.SharedPreferences"),
    # io.github.libxposed.service.XposedService: SharedPreferences getRemotePreferences(String group)
    LibraryMethod("io.github.libxposed.service.XposedService", "getRemotePreferences", 1, "android.content.SharedPreferences"),
    # java.util.prefs.Preferences: boolean getBoolean(String key, boolean def)
    LibraryMethod("java.util.prefs.Preferences", "getBoolean", 2, "boolean", key=0),
)


#: Typed reads of a flag SDK's already-fetched values that change nothing the SDK answers
#: next and return a type whose ``toString`` is the library's: printing one in a log line
#: cannot change what a read of the same key returns. JVM, by the receiver's qualified type.
JVM_LOG_READS: tuple[Read, ...] = (
    # Firebase Remote Config: getBoolean/getDouble/getLong/getString(String key) on the
    # activated config. https://firebase.google.com/docs/reference/android/com/google/firebase/remoteconfig/FirebaseRemoteConfig
    Read(
        "Firebase", "FirebaseRemoteConfig", ("com.google.firebase.remoteconfig.FirebaseRemoteConfig",),
        _same(0, "getBoolean", "getDouble", "getLong", "getString"),
    ),
)


def jvm_log_reads(type_name: str) -> list[Read]:
    return [r for r in JVM_LOG_READS if r.type_name == type_name]


def jvm_library(owner: str, method: str, arity: int) -> LibraryMethod | None:
    return next((m for m in JVM_LIBRARY if m.owner == owner and m.method == method and m.arity == arity), None)
