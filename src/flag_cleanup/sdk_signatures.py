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
    Read("LaunchDarkly", "LDClient", ("github.com/launchdarkly/go-server-sdk", "gopkg.in/launchdarkly/go-server-sdk.v5"), _same(0, "BoolVariation")),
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


#: JVM library methods (Java and Kotlin). Exact signatures only, each one documented by
#: its library; a method whose return type depends on its arguments is never listed.
JVM_LIBRARY: tuple[LibraryMethod, ...] = (
    # android.content.SharedPreferences: boolean getBoolean(String key, boolean defValue)
    LibraryMethod("android.content.SharedPreferences", "getBoolean", 2, "boolean", key=0),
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


def jvm_library(owner: str, method: str, arity: int) -> LibraryMethod | None:
    return next((m for m in JVM_LIBRARY if m.owner == owner and m.method == method and m.arity == arity), None)
