"""The run environment of a TS/JS test, read as a whitelist.

A module mock whose factory answers the value the removal keeps is spared
(``ts_driven_clients._answer_holds``) only when nothing can change that
answer. What can change it is code the test runs: what it loads, what the
runner's setup loads, and what the runner, its plugins, its transformers,
its aliases and the package manager make of every load. That environment
is read here, and it must be READABLE and INSIDE A WHITELIST; anything else
is unknown and refuses:

* every runner config (``vitest.config.*``, ``vite.config.*`` when vitest
  runs, ``jest.config.*``, a jest preset file, a ``package.json`` ``jest``
  key) is evaluated to a plain value by :class:`_Evaluator` (literals,
  ``path.resolve``/``path.join`` of the config's directory, ``new URL(…,
  import.meta.url)``, ``defineConfig``, ``mergeConfig`` of configs read the
  same way, and calls of allowlisted plugin factories), and only known keys
  with values of the expected form are accepted (:data:`_VITE`,
  :data:`_JEST`);
* a plugin is a call of an allowlisted factory (:data:`_PLUGINS`) with no
  options or literal options from its allowlist; an inline plugin object is
  not one;
* a jest ``transform`` names an allowlisted transformer
  (:data:`_TRANSFORMERS`); a transform matching a data suffix voids the
  data-file shortcut unless its transformer emits no load;
* no JSX import source anywhere: no ``jsxImportSource`` in a
  ``tsconfig``/``jsconfig``, an ``esbuild``/``oxc`` option or ``.swcrc``,
  no ``importSource`` in Babel, no ``@jsx*`` pragma in code the test loads
  (``ts_driven_clients._code_findings``);
* every Babel config is standard (:func:`_babel_findings`);
* the package manager redirects nothing (:func:`_package_manager_findings`);
* aliases: every runner that may run the test file must send a specifier to
  the same place (:meth:`Env.load_target`).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

#: What a scan finds: a reset (harmless to a plain function), a re-stub, or
#: something it cannot read (which may be either).
RESET, RESTUB, UNKNOWN = "reset", "restub", "unknown"


class _Unreadable(Exception):
    """A value outside the whitelist."""


@dataclass(frozen=True)
class Regex:
    pattern: str
    flags: str = ""


@dataclass(frozen=True)
class Factory:
    """A call of a function imported from a package: ``react({ … })``."""

    package: str
    name: str
    args: tuple


@dataclass(frozen=True)
class Imported:
    """A name imported from a module, used as a value."""

    spec: str
    name: str
    base: str


@dataclass(frozen=True)
class _Url:
    path: str


@dataclass(frozen=True)
class Opaque:
    """A value this cannot compute: a function (`onConsoleLog(log) { … }`),
    a spread of the runner's own defaults (`...configDefaults.exclude`), or
    anything else (`process.env`, a call of `loadEnv`). Only a key read by
    the runner's own process (:data:`MAIN`) accepts any of them; an inert
    option of the test worker (:data:`INERT`) accepts the first two."""

    reason: str
    kind: str = "other"


@dataclass(frozen=True)
class JsonText:
    """``JSON.stringify(literal)``: code that is a literal."""

    text: str


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def js_string(node: Node | None) -> str | None:
    """The value of a JavaScript string literal (escapes decoded), or of a
    template literal without substitutions, else ``None``."""
    if node is None or node.type not in ("string", "template_string"):
        return None
    out: list[str] = []
    for child in node.named_children:
        if child.type == "string_fragment":
            out.append(_text(child))
        elif child.type == "escape_sequence":
            body = _text(child)[1:]
            if body[:1] == "x" and len(body) == 3:
                out.append(chr(int(body[1:], 16)))
            elif body[:2] == "u{":
                out.append(chr(int(body[2:-1], 16)))
            elif body[:1] == "u" and len(body) == 5:
                out.append(chr(int(body[1:], 16)))
            elif body[:1] in ("\n", "\r"):
                continue  # a line continuation
            else:
                out.append(_ESCAPES.get(body, body))
        else:
            return None
    if node.type == "template_string" and not node.named_children:
        return _text(node)[1:-1]
    return "".join(out)


# --- the evaluator --------------------------------------------------------------------------

#: Modules a config may import names from, and what each may be used as.
_PATH_MODULES = frozenset({"path", "node:path"})
_URL_MODULES = frozenset({"url", "node:url"})
_DEFINERS = frozenset({"vitest/config", "vite", "vitest", "vitest/node"})
_DEFINE_CALLS = frozenset({"defineConfig", "defineProject", "defineWorkspace"})
#: Imports a config may hold that run nothing a test sees: Node's modules
#: (used only as the evaluator allows), the runner's own, type packages, and
#: `dotenv`, which only fills `process.env`.
_INERT_IMPORTS = re.compile(
    r"^(?:node:[\w/]+|path|url|fs|os|module|vitest|vitest/config|vitest/node|vite|jest|@jest/types|ts-jest"
    r"|dotenv|dotenv/config)$"
)


class _Evaluator:
    """One JS/TS config file, evaluated to a plain value.

    Top-level statements may only be imports (of a relative module, an inert
    module or an allowlisted plugin package), ``const`` declarations
    (evaluated when used), ``import "dotenv/config"`` or
    ``require("dotenv").config()``, and the export (``export default``,
    ``module.exports =``). Anything else is outside the whitelist."""

    def __init__(self, path: Path, text: str, seen: set[Path] | None = None) -> None:
        from flag_cleanup import ts_syntax

        self.path = path
        self.dir = path.parent
        self.seen = seen if seen is not None else set()
        self.seen.add(path.resolve())
        try:
            self.tree = ts_syntax._parse(text, "ts")
        except Exception as exc:  # noqa: BLE001 - an unreadable config is outside the whitelist
            raise _Unreadable("does not parse") from exc
        if self.tree.has_error:
            raise _Unreadable("does not parse")
        self.consts: dict[str, Node] = {}
        self.imports: dict[str, tuple[str, str]] = {}
        self.export: Node | None = None
        self.evaluating: set[str] = set()
        for statement in self.tree.named_children:
            self._statement(statement)

    def _statement(self, statement: Node) -> None:
        kind = statement.type
        if kind in ("comment", "empty_statement"):
            return
        if kind == "import_statement":
            self._import(statement)
            return
        if kind == "lexical_declaration":
            if not any(c.type == "const" for c in statement.children):
                raise _Unreadable("a `let` in the config")
            for declarator in statement.named_children:
                if declarator.type != "variable_declarator":
                    continue
                name = declarator.child_by_field_name("name")
                value = declarator.child_by_field_name("value")
                if name is None or value is None:
                    raise _Unreadable("a declaration without a value")
                if name.type == "identifier" and value.type == "call_expression" and self._require_spec(value) is not None:
                    self.imports[_text(name)] = (self._require_spec(value), "*")
                elif name.type == "identifier":
                    self.consts[_text(name)] = value
                elif name.type == "object_pattern" and self._require_spec(value) is not None:
                    spec = self._require_spec(value)
                    for item in name.named_children:
                        if item.type == "shorthand_property_identifier_pattern":
                            self.imports[_text(item)] = (spec, _text(item))
                        else:
                            raise _Unreadable("a destructured require")
                else:
                    raise _Unreadable("a destructured declaration")
            return
        if kind == "export_statement":
            declaration = statement.child_by_field_name("declaration")
            value = statement.child_by_field_name("value")
            if declaration is not None:
                self._statement(declaration)
                return
            if any(c.type == "default" for c in statement.children) or any(c.type == "=" for c in statement.children):
                target = value or next((c for c in statement.named_children if c.type != "comment"), None)
                if target is None or self.export is not None:
                    raise _Unreadable("an export this cannot read")
                self.export = target
                return
            if statement.child_by_field_name("source") is None and not statement.named_children:
                return
            raise _Unreadable("a re-export in the config")
        if kind == "expression_statement":
            inner = next((c for c in statement.named_children if c.type != "comment"), None)
            if inner is None:
                return
            if inner.type == "string":
                return  # "use strict"
            if inner.type == "assignment_expression" and _text(inner.child_by_field_name("left")) in ("module.exports", "exports.default"):
                if self.export is not None:
                    raise _Unreadable("two exports")
                self.export = inner.child_by_field_name("right")
                return
            if inner.type == "call_expression" and self._dotenv_call(inner):
                return
            raise _Unreadable("a statement that runs code")
        raise _Unreadable(f"a top-level {kind}")

    def _import(self, statement: Node) -> None:
        from flag_cleanup import cross_file_ts

        spec = cross_file_ts._string_value(statement.child_by_field_name("source"))
        if spec is None:
            raise _Unreadable("an import this cannot read")
        if any(c.type == "type" for c in statement.children):
            return
        if not (spec.startswith((".", "/")) or _INERT_IMPORTS.match(spec) or spec in _PLUGIN_PACKAGES):
            raise _Unreadable(f"an import of {spec}")
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        if clause is None:
            if spec not in ("dotenv/config",):
                raise _Unreadable(f"a bare import of {spec}")
            return
        for part in clause.named_children:
            if part.type == "identifier":
                self.imports[_text(part)] = (spec, "default")
            elif part.type == "namespace_import":
                name = next((c for c in part.named_children if c.type == "identifier"), None)
                if name is not None:
                    self.imports[_text(name)] = (spec, "*")
            elif part.type == "named_imports":
                for item in part.named_children:
                    if item.type != "import_specifier":
                        continue
                    if any(c.type == "type" for c in item.children):
                        continue
                    imported = item.child_by_field_name("name")
                    alias = item.child_by_field_name("alias") or imported
                    if imported is not None and alias is not None:
                        self.imports[_text(alias)] = (spec, _text(imported))

    def _require_spec(self, node: Node) -> str | None:
        from flag_cleanup import cross_file_ts, mock_stubs

        if node.type != "call_expression":
            return None
        function = node.child_by_field_name("function")
        if function is None or _text(function) != "require":
            return None
        arguments = mock_stubs.ts_arguments(node)
        spec = cross_file_ts._string_value(arguments[0]) if len(arguments) == 1 else None
        if spec is None or not (spec.startswith((".", "/")) or _INERT_IMPORTS.match(spec) or spec in _PLUGIN_PACKAGES):
            raise _Unreadable(f"a require of {spec}")
        return spec

    def _dotenv_call(self, call: Node) -> bool:
        """`require("dotenv").config()`, `dotenv.config()`, `config()` from dotenv, with literal arguments."""
        function = call.child_by_field_name("function")
        if function is None:
            return False
        if function.type == "member_expression" and _text(function.child_by_field_name("property")) == "config":
            owner = function.child_by_field_name("object")
            ok = owner is not None and (
                (owner.type == "call_expression" and self._require_spec(owner) == "dotenv")
                or (owner.type == "identifier" and self.imports.get(_text(owner), ("", ""))[0] == "dotenv")
            )
        elif function.type == "identifier":
            ok = self.imports.get(_text(function)) == ("dotenv", "config")
        else:
            ok = False
        if not ok:
            return False
        from flag_cleanup import mock_stubs

        for argument in mock_stubs.ts_arguments(call):
            self.value(argument)
        return True

    # --- values ---

    def config(self) -> object:
        if self.export is None:
            raise _Unreadable("no export")
        return self.value(self.export)

    def value(self, node: Node) -> object:
        from flag_cleanup import mock_stubs

        kind = node.type
        if kind in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
            inner = next((c for c in node.named_children if c.type != "comment"), None)
            if inner is None:
                raise _Unreadable("an empty expression")
            return self.value(inner)
        if kind in ("string", "template_string"):
            text = js_string(node)
            if text is None:
                raise _Unreadable("a computed string")
            return text
        if kind == "number":
            text = _text(node).replace("_", "")
            try:
                return int(text, 0) if not any(c in text for c in ".eE") or text.lower().startswith("0x") else float(text)
            except ValueError as exc:
                raise _Unreadable("a number this cannot read") from exc
        if kind == "true":
            return True
        if kind == "false":
            return False
        if kind in ("null", "undefined"):
            return None
        if kind == "regex":
            pattern = node.child_by_field_name("pattern")
            flags = node.child_by_field_name("flags")
            return Regex(_text(pattern) if pattern is not None else "", _text(flags) if flags is not None else "")
        if kind == "array":
            out = []
            for item in node.named_children:
                if item.type == "comment":
                    continue
                if item.type == "spread_element":
                    inner = next((c for c in item.named_children if c.type != "comment"), None)
                    if self._runner_default(inner):
                        continue  # `[...configDefaults.exclude, "e2e/*"]`: vitest's own globs
                    return Opaque("a spread")
                out.append(self._part(item))
            return out
        if kind == "object":
            result: dict = {}
            for item in node.named_children:
                if item.type == "comment":
                    continue
                if item.type == "pair":
                    key = item.child_by_field_name("key")
                    if key is None or key.type == "computed_property_name":
                        raise _Unreadable("a computed key")
                    label = js_string(key) if key.type == "string" else _text(key)
                    if label is None:
                        raise _Unreadable("a key this cannot read")
                    result[label] = self._part(item.child_by_field_name("value"))
                elif item.type == "shorthand_property_identifier":
                    result[_text(item)] = self._name(_text(item))
                elif item.type == "spread_element":
                    inner = next((c for c in item.named_children if c.type != "comment"), None)
                    spread = self._part(inner) if inner is not None else Opaque("an empty spread")
                    if not isinstance(spread, dict):
                        return Opaque("a spread of a value this cannot read")
                    result.update(spread)  # `...createDefaultPreset()`: its keys, then the rest
                else:
                    name = item.child_by_field_name("name") if item.type == "method_definition" else None
                    if name is None or name.type not in ("property_identifier", "string"):
                        raise _Unreadable(f"an object entry of kind {item.type}")
                    label = js_string(name) if name.type == "string" else _text(name)
                    result[label] = Opaque("a method", "function")  # `onConsoleLog(log) { … }`: code, accepted only where inert
            return result
        if kind == "identifier":
            return self._name(_text(node))
        if kind == "member_expression":
            text = "".join(_text(node).split())
            if text == "import.meta.dirname":
                return str(self.dir)
            if text == "import.meta.url":
                return _Url(str(self.path))
            if text == "import.meta.filename":
                return str(self.path)
            owner = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            if owner is not None and prop is not None and _text(prop) == "pathname":
                base = self.value(owner)
                if isinstance(base, _Url):
                    return base.path
            raise _Unreadable(f"a member {text}")
        if kind == "new_expression":
            constructor = node.child_by_field_name("constructor")
            arguments = mock_stubs.ts_arguments(node)
            if constructor is not None and _text(constructor) == "URL" and len(arguments) == 2:
                relative, base = self.value(arguments[0]), self.value(arguments[1])
                if isinstance(relative, str) and isinstance(base, _Url):
                    return _Url(os.path.normpath(os.path.join(os.path.dirname(base.path), relative)))
            raise _Unreadable("a constructed value")
        if kind == "call_expression":
            return self._call(node)
        if kind in ("arrow_function", "function_expression", "function"):
            return self._function_value(node)
        raise _Unreadable(f"an expression of kind {kind}")

    def _part(self, node: Node) -> object:
        """A value inside an array or an object: one this cannot compute is
        :class:`Opaque`, which only an inert option accepts."""
        if node.type in ("arrow_function", "function_expression", "function", "class"):
            return Opaque("a function", "function")
        try:
            return self.value(node)
        except _Unreadable as exc:
            return Opaque(str(exc))

    def _runner_default(self, node: Node | None) -> bool:
        """`configDefaults.exclude`, `coverageConfigDefaults.exclude`: a member
        of a name imported from vitest or vite."""
        if node is None or node.type != "member_expression":
            return False
        owner = node.child_by_field_name("object")
        return (owner is not None and owner.type == "identifier"
                and self.imports.get(_text(owner), ("", ""))[0] in _DEFINERS)

    def _function_value(self, function: Node) -> object:
        """A config function (`defineConfig(({ mode }) => ({ … }))`): its
        returned value; its parameters may not be read."""
        body = function.child_by_field_name("body")
        if body is None:
            raise _Unreadable("a function without a body")
        if body.type != "statement_block":
            return self.value(body)
        statements = [c for c in body.named_children if c.type != "comment"]
        for statement in statements[:-1]:
            if self._ignorable_babel_statement(statement):
                continue
            if statement.type == "lexical_declaration" and any(c.type == "const" for c in statement.children):
                # `const env = loadEnv(mode, process.cwd())`: evaluated where it
                # is used. A config runs in the runner's own process, so what
                # its statements do there reaches no test but through the value.
                for declarator in statement.named_children:
                    name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                    value = declarator.child_by_field_name("value") if declarator.type == "variable_declarator" else None
                    if name is None or name.type != "identifier" or value is None:
                        raise _Unreadable("a declaration this cannot read")
                    self.consts[_text(name)] = value
                continue
            raise _Unreadable("a function that runs code")
        if not statements or statements[-1].type != "return_statement":
            raise _Unreadable("a function that returns nothing")
        returned = next((c for c in statements[-1].named_children if c.type != "comment"), None)
        if returned is None:
            raise _Unreadable("a function that returns nothing")
        return self.value(returned)

    @staticmethod
    def _ignorable_babel_statement(statement: Node) -> bool:
        """`api.cache(true)`, `api.cache.forever()`: a Babel config function caching itself."""
        if statement.type != "expression_statement":
            return False
        inner = next((c for c in statement.named_children if c.type != "comment"), None)
        if inner is None or inner.type != "call_expression":
            return False
        function = inner.child_by_field_name("function")
        return function is not None and "".join(_text(function).split()) in ("api.cache", "api.cache.forever", "api.cache.never")

    def _name(self, name: str) -> object:
        if name == "__dirname":
            return str(self.dir)
        if name == "__filename":
            return str(self.path)
        if name in self.consts:
            if name in self.evaluating:
                raise _Unreadable("a cyclic constant")
            self.evaluating.add(name)
            try:
                return self.value(self.consts[name])
            finally:
                self.evaluating.discard(name)
        if name in self.imports:
            spec, imported = self.imports[name]
            return Imported(spec, imported, str(self.dir))
        raise _Unreadable(f"the name {name}")

    def _call(self, call: Node) -> object:
        from flag_cleanup import mock_stubs

        function = call.child_by_field_name("function")
        arguments = mock_stubs.ts_arguments(call)
        if function is None or call.child_by_field_name("optional_chain") is not None:
            raise _Unreadable("a call this cannot read")
        if function.type == "member_expression":
            owner = function.child_by_field_name("object")
            prop = function.child_by_field_name("property")
            method = _text(prop) if prop is not None else ""
            if owner is not None and owner.type == "identifier":
                bound = self.imports.get(_text(owner))
                if bound is not None and bound[0] in _PATH_MODULES and method in ("resolve", "join"):
                    return self._path(method, arguments)
                if _text(owner) == "JSON" and method == "stringify" and len(arguments) == 1:
                    return JsonText(json.dumps(_plain(self.value(arguments[0]))))
                if bound is not None and bound[0] in _PLUGIN_PACKAGES:
                    return Factory(bound[0], f"{bound[1]}.{method}" if bound[1] != "*" else method,
                                   tuple(self.value(a) for a in arguments))
            raise _Unreadable(f"a call of {_text(function)}")
        if function.type != "identifier":
            raise _Unreadable("a call this cannot read")
        name = _text(function)
        bound = self.imports.get(name)
        if bound is None:
            raise _Unreadable(f"a call of {name}")
        spec, imported = bound
        if spec in _PATH_MODULES and imported in ("resolve", "join"):
            return self._path(imported, arguments)
        if spec in _URL_MODULES and imported == "fileURLToPath" and len(arguments) == 1:
            url = self.value(arguments[0])
            if isinstance(url, _Url):
                return url.path
            if isinstance(url, str) and url.startswith("file://"):
                return url[len("file://"):]
            raise _Unreadable("fileURLToPath of a value this cannot read")
        if spec in _DEFINERS and imported in _DEFINE_CALLS and len(arguments) == 1:
            return self.value(arguments[0])
        if spec in _DEFINERS and imported == "mergeConfig" and len(arguments) >= 2:
            merged = self._config_of(self.value(arguments[0]))
            for argument in arguments[1:]:
                merged = _merge(merged, self._config_of(self.value(argument)))
            return merged
        if spec in _PLUGIN_PACKAGES:
            return Factory(spec, imported, tuple(self.value(a) for a in arguments))
        if spec == "ts-jest" and imported in _TS_JEST_PRESETS and len(arguments) <= 1:
            options = self.value(arguments[0]) if arguments else {}
            if not isinstance(options, dict):
                raise _Unreadable("ts-jest preset options this cannot read")
            pattern, esm = _TS_JEST_PRESETS[imported]
            if esm:
                return {"extensionsToTreatAsEsm": [".ts", ".tsx", ".mts"],
                        "transform": {pattern: ["ts-jest", {**options, "useESM": True}]}}
            return {"transform": {pattern: ["ts-jest", options]}}
        raise _Unreadable(f"a call of {name} from {spec}")

    def _config_of(self, value: object) -> object:
        """A value `mergeConfig` merges: a config, or one imported from a relative module."""
        if isinstance(value, Imported) and value.spec.startswith((".", "/")) and value.name == "default":
            target = _module_file(Path(value.base), value.spec)
            if target is None:
                raise _Unreadable(f"{value.spec} cannot be found")
            if target.resolve() in self.seen:
                raise _Unreadable("a config that imports itself")
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise _Unreadable(f"{value.spec} cannot be read") from exc
            return _Evaluator(target, text, self.seen).config()
        if isinstance(value, dict):
            return value
        raise _Unreadable("mergeConfig of a value this cannot read")

    def _path(self, method: str, arguments: list[Node]) -> str:
        parts = [self.value(a) for a in arguments]
        if not parts or not all(isinstance(p, str) for p in parts):
            raise _Unreadable("a path this cannot read")
        if method == "resolve":
            return os.path.normpath(os.path.join(str(self.dir), *parts))
        return os.path.normpath(os.path.join(*parts))


def _plain(value: object) -> object:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    raise _Unreadable("JSON.stringify of a value this cannot read")


def _merge(base: object, extra: object) -> object:
    """Vite's `mergeConfig`: objects merge, arrays join, the second value wins otherwise."""
    if isinstance(base, dict) and isinstance(extra, dict):
        out = dict(base)
        for key, value in extra.items():
            out[key] = _merge(out[key], value) if key in out else value
        return out
    if isinstance(base, list) and isinstance(extra, list):
        return [*base, *extra]
    return extra


def _module_file(base: Path, spec: str) -> Path | None:
    target = (base / spec).resolve()
    extensions = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json")
    candidates = [target, *(target.with_name(target.name + e) for e in extensions), *(target / f"index{e}" for e in extensions)]
    return next((c for c in candidates if c.is_file()), None)


# --- the whitelist ---------------------------------------------------------------------------

#: Plugin factories a vite or vitest config may call, keyed by (package,
#: imported name), with the option keys each may be given (all literal).
#: `_REFUSED_OPTIONS` are refused wherever they appear.
_PLUGINS: dict[tuple[str, str], dict] = {
    # `jsxRuntime: "classic"` compiles JSX to `React.createElement` (a name
    # the file binds); `"automatic"` imports `react/jsx-runtime`, a package.
    ("@vitejs/plugin-react", "default"): {"include": None, "exclude": None, "jsxRuntime": {"automatic", "classic"}, "devTarget": None},
    ("@vitejs/plugin-react-swc", "default"): {"tsDecorators": None, "devTarget": None},
    ("@vitejs/plugin-vue", "default"): {"include": None, "exclude": None, "isProduction": None, "features": None, "customElement": None},
    ("@vitejs/plugin-vue-jsx", "default"): {"include": None, "exclude": None},
    # Build-time only (`apply: "build"`): its polyfill chunks never reach a test.
    ("@vitejs/plugin-legacy", "default"): {"targets": None, "modernTargets": None, "polyfills": None, "modernPolyfills": None,
                                           "additionalLegacyPolyfills": None, "renderLegacyChunks": None,
                                           "renderModernChunks": None, "externalSystemJS": None, "assumptions": None},
    ("vite-tsconfig-paths", "default"): {},
    ("@tailwindcss/vite", "default"): {},
    # svgr's `jsxRuntime`/`jsxRuntimeImport` choose the module a component imports, its `template` the code: refused.
    ("vite-plugin-svgr", "default"): {"include": None, "exclude": None, "svgrOptions": {
        "icon": None, "dimensions": None, "expandProps": None, "ref": None, "titleProp": None, "descProp": None,
        "memo": None, "native": None, "typescript": None, "replaceAttrValues": None, "svgProps": None, "svgo": None,
        "svgoConfig": None, "exportType": None, "namedExport": None,
    }},
    ("@storybook/addon-vitest/vitest-plugin", "storybookTest"): {"configDir": None, "storybookScript": None, "storybookUrl": None, "tags": None},
    ("@nx/vite/plugins/nx-tsconfig-paths.plugin", "nxViteTsPaths"): {},
    ("@nx/vite/plugins/nx-copy-assets.plugin", "nxCopyAssetsPlugin"): {"assets": None},
    ("@sveltejs/kit/vite", "sveltekit"): {},
}
_PLUGIN_PACKAGES = frozenset(package for package, _ in _PLUGINS)
#: Option names that choose code to load or a JSX runtime, refused at any depth.
_REFUSED_OPTIONS = frozenset({
    "jsxImportSource", "importSource", "jsxInject", "inject", "moduleName", "absoluteRuntime",
    "rewriteImportExtensions", "resolvePath", "plugins", "presets", "babel", "transformer",
    "jsxRuntimeImport", "template", "runScripts", "resources", "beforeParse",
})


def _options_allowed(options: object, allowed: object) -> bool:
    """Whether plugin ``options`` keep to ``allowed``: a dict of key ->
    ``None`` (any literal), a set of literal values, or a nested dict."""
    if allowed is None:
        return _literal(options) and not _refused(options)
    if isinstance(allowed, set):
        return isinstance(options, (str, bool, int)) and options in allowed
    if not isinstance(options, dict):
        return False
    return all(key in allowed and _options_allowed(value, allowed[key]) for key, value in options.items())


#: ts-jest's preset factories, and the transform each returns (ts-jest 29's `presets/create-jest-preset`).
_TS_JEST_PRESETS = {
    "createDefaultPreset": ("^.+\\.tsx?$", False),
    "createJsWithTsPreset": ("^.+\\.[tj]sx?$", False),
    "createDefaultEsmPreset": ("^.+\\.m?tsx?$", True),
    "createJsWithTsEsmPreset": ("^.+m?[tj]sx?$", True),
}


class _Spec:
    """A schema node: what one key of a config may hold."""


@dataclass(frozen=True)
class _Literal(_Spec):
    """Any JSON-like literal (keys unconstrained), no factory call, no
    import; or, when ``inert``, anything: the option cannot change what a
    test worker loads (which tests run, reporting, the dev server, the
    runner's own process)."""

    inert: bool = False
    #: Read only by the runner's own process (reporting, the dev server, a
    #: global setup), never by a test worker: any value, functions included.
    main: bool = False


@dataclass(frozen=True)
class _OneOf(_Spec):
    values: frozenset


@dataclass(frozen=True)
class _Object(_Spec):
    keys: dict


@dataclass(frozen=True)
class _Custom(_Spec):
    name: str


LIT, ANY_STR, INERT, MAIN = _Literal(), _Custom("strings"), _Literal(inert=True), _Literal(inert=True, main=True)
#: Options that cannot change what a test worker loads, whatever their value.
#: Test-worker options whose value only selects or times tests.
_INERT_TEST = frozenset({
    "include", "exclude", "testTimeout", "hookTimeout", "teardownTimeout", "pool", "maxWorkers", "minWorkers",
    "fileParallelism", "passWithNoTests", "silent", "name", "retry", "bail", "testNamePattern", "slowTestThreshold",
    "logHeapUsage", "printConsoleTrace", "includeTaskLocation", "maxConcurrency", "allowOnly", "attachmentsDir",
})
#: Options only the runner's own process reads (reporting, watching, the UI,
#: a global setup, the dev server and the build): never a test worker.
_MAIN_TEST = frozenset({
    "reporters", "outputFile", "watch", "open", "api", "ui", "update", "forceRerunTriggers", "watchExclude",
    "globalSetup", "typecheck", "onConsoleLog", "onStackTrace",
})
_INERT_VITE = frozenset({"server", "build", "preview", "cacheDir", "publicDir", "logLevel", "clearScreen", "appType", "envDir", "envPrefix"})
_INERT_JEST = frozenset({
    "testMatch", "testRegex", "testPathIgnorePatterns", "testTimeout", "verbose", "collectCoverage",
    "collectCoverageFrom", "coveragePathIgnorePatterns", "displayName", "maxWorkers", "bail",
    "watchPathIgnorePatterns", "slowTestThreshold", "testFailureExitCode", "testLocationInResults",
    "workerIdleMemoryLimit", "detectOpenHandles", "forceExit", "silent", "passWithNoTests", "ci", "cache",
    "openHandlesTimeout", "randomize", "showSeed",
})
_MAIN_JEST = frozenset({
    "globalSetup", "globalTeardown", "coverageDirectory", "coverageReporters", "coverageThreshold", "cacheDirectory",
    "notify", "reporters", "testSequencer", "watchPlugins",
})

_VITE_TEST_KEYS = {
    **{k: LIT for k in (
        "globals", "include", "exclude", "includeSource", "coverage", "reporters", "outputFile", "testTimeout",
        "hookTimeout", "teardownTimeout", "pool", "poolOptions", "maxWorkers", "minWorkers", "fileParallelism",
        "isolate", "watch", "passWithNoTests", "silent", "css", "name", "root", "dir", "clearMocks", "unstubEnvs",
        "unstubGlobals", "typecheck", "retry", "bail", "env", "snapshotFormat", "testNamePattern",
        "slowTestThreshold", "logHeapUsage", "chaiConfig", "diff", "expect", "printConsoleTrace",
        "includeTaskLocation", "maxConcurrency", "allowOnly", "dangerouslyIgnoreUnhandledErrors", "open", "api",
        "ui", "update", "forceRerunTriggers", "watchExclude", "globalSetup", "sequence",
        "attachmentsDir", "provide", "restoreMocks", "mockReset", "server",
    )},
    **{k: INERT for k in _INERT_TEST},
    **{k: MAIN for k in _MAIN_TEST},
    "diff": _Custom("diff"),
    "coverage": _Custom("coverage"),
    "poolOptions": _Custom("pool-options"),
    "environment": _OneOf(frozenset({"node", "jsdom", "happy-dom", "edge-runtime"})),
    "setupFiles": ANY_STR,
    "alias": _Custom("vite-alias"),
    "environmentOptions": _Custom("environment-options"),
    "browser": _Custom("browser"),
    "projects": _Custom("projects"),
    "workspace": _Custom("projects"),
}
_VITE_KEYS = {
    **{k: LIT for k in (
        "root", "base", "mode", "cacheDir", "publicDir", "envDir", "envPrefix", "css", "server", "build", "preview",
        "optimizeDeps", "ssr", "json", "logLevel", "clearScreen", "appType", "assetsInclude",
    )},
    **{k: MAIN for k in _INERT_VITE},
    "test": _Object(_VITE_TEST_KEYS),
    "resolve": _Object({"alias": _Custom("vite-alias"), "dedupe": LIT, "extensions": _Custom("resolve-extensions")}),
    "plugins": _Custom("plugins"),
    "esbuild": _Custom("esbuild"),
    "oxc": _Custom("oxc"),
    "define": _Custom("define"),
}
_PROJECT_KEYS = {**_VITE_KEYS, "extends": _OneOf(frozenset({True}))}

_JEST_KEYS = {
    **{k: LIT for k in (
        "rootDir", "roots", "testMatch", "testRegex", "testPathIgnorePatterns",
        "transformIgnorePatterns", "globalSetup", "globalTeardown", "testTimeout", "verbose", "collectCoverage",
        "collectCoverageFrom", "coverageDirectory", "coveragePathIgnorePatterns", "coverageProvider",
        "coverageReporters", "coverageThreshold", "clearMocks", "resetMocks", "restoreMocks", "resetModules",
        "displayName", "extensionsToTreatAsEsm", "fakeTimers", "maxWorkers", "bail", "cacheDirectory",
        "errorOnDeprecated", "injectGlobals", "notify", "reporters", "testSequencer", "watchPlugins",
        "watchPathIgnorePatterns", "modulePathIgnorePatterns", "globals", "randomize", "showSeed",
        "slowTestThreshold", "testFailureExitCode", "testLocationInResults", "workerIdleMemoryLimit",
        "sandboxInjectedGlobals", "detectOpenHandles", "forceExit", "silent", "passWithNoTests", "ci", "cache",
        "unmockedModulePathPatterns", "snapshotFormat", "maxConcurrency", "openHandlesTimeout", "id",
    )},
    **{k: INERT for k in _INERT_JEST},
    **{k: MAIN for k in _MAIN_JEST},
    "coverageProvider": _OneOf(frozenset({"babel", "v8"})),
    "testEnvironment": _OneOf(frozenset({"node", "jsdom", "jest-environment-jsdom", "jest-environment-node"})),
    "testRunner": _OneOf(frozenset({"jest-circus", "jest-circus/runner"})),
    "moduleFileExtensions": _Custom("extensions"),
    "testEnvironmentOptions": _Custom("environment-options"),
    "moduleDirectories": _OneOf(frozenset({("node_modules",)})),
    "moduleNameMapper": _Custom("jest-mapper"),
    "transform": _Custom("transform"),
    "setupFiles": ANY_STR,
    "setupFilesAfterEnv": ANY_STR,
    "automock": _OneOf(frozenset({False})),
    "preset": _OneOf(frozenset({"ts-jest", "ts-jest/presets/default", "ts-jest/presets/default-esm",
                                "ts-jest/presets/js-with-ts", "ts-jest/presets/js-with-ts-esm",
                                "ts-jest/presets/js-with-babel", "ts-jest/presets/js-with-babel-esm"})),
    "projects": _Custom("jest-projects"),
    "snapshotSerializers": _OneOf(frozenset({()})),
}
_STANDARD_EXTENSIONS = frozenset({"js", "mjs", "cjs", "jsx", "ts", "mts", "cts", "tsx", "json", "node"})
#: Jest transformers allowed, and the ones that turn a data file into an
#: export of no load (allowed on a data suffix without voiding the shortcut).
_TRANSFORMERS = frozenset({"babel-jest", "ts-jest", "@swc/jest", "jest-transform-stub", "jest-css-modules-transform",
                           "jest-svg-transformer"})
#: Transformers that turn a data file into a module loading no file of the
#: checkout (`jest-svg-transformer` emits a component that requires `react`).
_DATA_TRANSFORMERS = frozenset({"jest-transform-stub", "jest-css-modules-transform", "jest-svg-transformer"})
_TS_JEST_OPTIONS = frozenset({"tsconfig", "diagnostics", "isolatedModules", "useESM", "babelConfig", "stringifyContentPathRegex"})
#: Sample names of the data suffixes (`ts_driven_clients._DATA_SUFFIXES`), matched against a transform's pattern.
_DATA_SAMPLES = ("x.css", "x.scss", "x.sass", "x.less", "x.styl", "x.pcss", "x.svg", "x.png", "x.jpg", "x.jpeg",
                 "x.gif", "x.webp", "x.avif", "x.ico", "x.bmp", "x.woff", "x.woff2", "x.ttf", "x.otf", "x.eot",
                 "x.mp3", "x.mp4", "x.webm", "x.wav", "x.ogg", "x.txt", "x.csv", "x.json")
_DEFINE_KEY = re.compile(r"^(?:import\.meta\.env\.\w+|import\.meta\.vitest|process\.env\.\w+|__\w+__|[A-Z_][A-Z0-9_]*)$")
_RESOLVE_EXTENSIONS = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json"})
#: Browser-mode options that inject no script and run no code of their own.
_BROWSER_KEYS = frozenset({"enabled", "provider", "instances", "headless", "name", "screenshotFailures",
                           "screenshotDirectory", "viewport", "ui", "api", "isolate", "fileParallelism", "trace",
                           "locators", "connectTimeout"})
#: What one `browser.instances[]` entry may set (its `setupFiles` are read as setup files).
_INSTANCE_KEYS = frozenset({"browser", "name", "headless", "viewport", "launch", "context", "setupFiles"})
#: Suffixes of the files a path in an option may name that a worker could run.
_RUNNABLE = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_ESBUILD_KEYS = frozenset({"target", "include", "exclude", "keepNames", "jsx", "jsxDev", "sourcemap", "legalComments",
                           "supported", "charset", "minify", "minifyIdentifiers", "minifySyntax", "minifyWhitespace"})
_OXC_KEYS = frozenset({"jsx", "include", "exclude", "typescript", "target", "sourcemap"})


@dataclass
class Alias:
    """One alias entry of one runner, in that runner's order."""

    #: ``vite`` (an exact or prefix string, or a regex) or ``jest`` (a pattern).
    kind: str
    find: object
    replacement: object
    #: What ``<rootDir>`` stands for (jest), or the config's directory (vite).
    base: Path
    #: Vite's `root` (`test.root` first): what a `/`-prefixed target is read under.
    root: Path | None = None


@dataclass
class Runner:
    """One runner configuration that may run tests under ``homes``."""

    config: Path
    homes: list[Path]
    aliases: list[Alias] = field(default_factory=list)


@dataclass
class Env:
    """The run environment of the checkout, as far as a module mock's answer goes."""

    root: Path
    findings: set[str] = field(default_factory=set)
    runners: list[Runner] = field(default_factory=list)
    #: A jest transform runs code for a data suffix: no data-file shortcut.
    data_code: bool = False
    #: Setup files (and the storybook preview) every test may run.
    setup_files: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def unknown(self, why: str) -> None:
        self.findings.add(UNKNOWN)
        self.reasons.append(why)

    def runners_for(self, reader: str) -> list[Runner]:
        """The runners whose tests may include ``reader``."""
        path = Path(reader).resolve()
        return [r for r in self.runners if any(path == h or h in path.parents for h in r.homes)]


def environment(repo_dir: str, vitest_test: bool) -> Env:
    """The checkout's run environment, read once per run."""
    from flag_cleanup import source_index

    root = Path(source_index.checkout_root(repo_dir)).resolve()
    memo = source_index.run_memo("mock_env")
    key = (str(root), vitest_test)
    if memo is not None and key in memo:
        return memo[key]
    env = Env(root)
    _read_environment(env, vitest_test)
    if memo is not None:
        memo[key] = env
    return env


def _listing(root: Path) -> list[Path]:
    from flag_cleanup.piranha_runner import _SKIP_DIRS

    found: list[Path] = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and d not in ("node_modules", ".git"))
        found.extend(Path(directory) / name for name in sorted(filenames))
    return found


_SETUP_NAME = re.compile(r"\.setup\.", re.IGNORECASE)
_TSCONFIG_NAME = re.compile(r"^(?:tsconfig|jsconfig)(?:\..*)?\.json$", re.IGNORECASE)
_BABEL_NAME = re.compile(r"^(?:\.babelrc(?:\..+)?|babel\.config\..+)$")


def _read_environment(env: Env, vitest_test: bool) -> None:
    from flag_cleanup import ts_mock_config

    files = _listing(env.root)
    texts: dict[Path, str | None] = {}

    def read(path: Path) -> str | None:
        if path not in texts:
            try:
                texts[path] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                texts[path] = None
        return texts[path]

    manifests = [p for p in files if p.name == "package.json"]
    vitest = vitest_test or any(re.match(r"vitest.*\.config\.|vitest\.workspace\.", p.name, re.IGNORECASE) for p in files) or any(
        (t := read(p)) is not None and ts_mock_config._uses_vitest(t) for p in manifests
    )
    for path in files:
        name = path.name
        if _TSCONFIG_NAME.match(name) or name == ".swcrc":
            text = read(path)
            if text is None or re.search(r"jsxImportSource|importSource", text):
                env.unknown(f"{_shown(env, path)} sets a JSX import source")
        elif name.startswith(".pnpmfile") or name == "pnpmfile.js":
            env.unknown(f"{_shown(env, path)} rewrites packages")
        elif name in ("pnpm-workspace.yaml", "pnpm-workspace.yml"):
            text = read(path)
            if text is None or re.search(r"(?m)^(?:overrides|patchedDependencies)\s*:", text):
                env.unknown(f"{_shown(env, path)} overrides packages")
        elif _BABEL_NAME.match(name):
            text = read(path)
            if text is None or not _babel_file_standard(path, text):
                env.unknown(f"{_shown(env, path)} is not a standard Babel config")
    for path in manifests:
        text = read(path)
        if text is None:
            env.unknown(f"{_shown(env, path)} cannot be read")
            continue
        try:
            data = json.loads(text)
        except ValueError:
            env.unknown(f"{_shown(env, path)} does not parse")
            continue
        if not isinstance(data, dict):
            continue
        _manifest(env, path, data)
    for path in files:
        name = path.name
        named = ts_mock_config._CONFIG_NAME.match(name) or ts_mock_config._VITE_NAME.match(name)
        if not named or name == "package.json" or _SETUP_NAME.search(name):
            continue
        if ts_mock_config._VITE_NAME.match(name) and not vitest:
            continue
        text = read(path)
        if text is None:
            env.unknown(f"{_shown(env, path)} cannot be read")
            continue
        jest = name.lower().startswith("jest")
        if path.suffix == ".json":
            try:
                value = json.loads(text)
            except ValueError:
                env.unknown(f"{_shown(env, path)} does not parse")
                continue
        else:
            try:
                value = _Evaluator(path, text).config()
            except _Unreadable as exc:
                env.unknown(f"{_shown(env, path)}: {exc}")
                continue
        if name.lower().startswith("vitest.workspace"):
            _projects(env, path, value, path.parent)
        elif jest:
            _jest(env, path, value, path.parent)
        else:
            _vite(env, path, value, path.parent, _VITE_KEYS)


def _shown(env: Env, path: Path) -> str:
    try:
        return path.resolve().relative_to(env.root).as_posix()
    except ValueError:
        return path.name


_SCRIPT_CONFIG = re.compile(
    r"(?:^|\s)(?:--config|-c|--project|--workspace|--root|-r|--dir|--rootDir|--roots|--environment|--env"
    r"|--testEnvironment|--setupFiles|--setupFilesAfterEnv|--moduleNameMapper|--transform|--resolver|--preset"
    r"|--alias|--globals)(?:[\s=]|$)"
)
_SCRIPT_RESETS = re.compile(r"--(?:resetMocks|restoreMocks|mockReset)\b")
_OWN_CONFIG_RUNNERS = re.compile(r"(?<![\w-])(?:react-scripts|craco|react-app-rewired)\s+test\b")


def _manifest(env: Env, path: Path, data: dict) -> None:
    """One `package.json`: its scripts, its package-manager redirects, its `jest` and `babel` keys."""
    from flag_cleanup import ts_mock_config

    scripts = data.get("scripts")
    if scripts is not None:
        if not isinstance(scripts, dict):
            env.unknown(f"{_shown(env, path)} has scripts this cannot read")
        else:
            for script in scripts.values():
                script = str(script)
                if _OWN_CONFIG_RUNNERS.search(script):
                    env.unknown(f"{_shown(env, path)} runs tests through a runner with its own configuration")
                if ts_mock_config._RUNNER_SCRIPT.search(script):
                    if _SCRIPT_CONFIG.search(script):
                        env.unknown(f"{_shown(env, path)} points the test runner at another configuration")
                    if _SCRIPT_RESETS.search(script):
                        env.findings.add(RESET)
    for kind in ("dependencies", "devDependencies"):
        if isinstance(data.get(kind), dict) and "react-scripts" in data[kind]:
            env.unknown(f"{_shown(env, path)} depends on react-scripts, whose configuration resets mocks")
    pnpm = data.get("pnpm")
    if isinstance(pnpm, dict) and any(k in pnpm for k in ("overrides", "patchedDependencies", "readPackage")):
        env.unknown(f"{_shown(env, path)} overrides packages (pnpm)")
    for kind in ("resolutions", "overrides"):
        if kind in data and _redirects(data[kind]):
            env.unknown(f"{_shown(env, path)} points a package at a path ({kind})")
    if "babel" in data and not _babel_options_standard(data["babel"]):
        env.unknown(f"{_shown(env, path)} has a Babel config that is not standard")
    if "jest" in data:
        _jest(env, path, data["jest"], path.parent)


def _redirects(value: object) -> bool:
    """Whether a `resolutions`/`overrides` value points anywhere but the registry."""
    if isinstance(value, dict):
        return any(_redirects(v) for v in value.values())
    if isinstance(value, list):
        return any(_redirects(v) for v in value)
    if isinstance(value, str):
        return bool(re.match(r"^(?:patch:|portal:|link:|file:|workspace:|\.|/|~)", value)) or "patch:" in value
    return True


# --- vite / vitest ---------------------------------------------------------------------------


def _vite(env: Env, path: Path, value: object, base: Path, schema: dict, inherited: list[Alias] | None = None) -> None:
    if not isinstance(value, dict):
        env.unknown(f"{_shown(env, path)} is not a config object")
        return
    homes = [base]
    test = value.get("test") if isinstance(value.get("test"), dict) else {}
    for key in ("root",):
        if isinstance(value.get(key), str):
            homes.append((base / value[key]).resolve())
    for key in ("root", "dir"):
        if isinstance(test.get(key), str):
            homes.append((base / test[key]).resolve())
    runner = Runner(path, homes, [])
    _check(env, path, value, _Object(schema), runner, base)
    root = base
    if isinstance(test.get("root"), str):
        root = (base / test["root"]).resolve()
    elif isinstance(value.get("root"), str):
        root = (base / value["root"]).resolve()
    # Vitest merges `test.alias` over `resolve.alias`: its entries win.
    for key in ("test", "resolve"):
        holder = value.get(key)
        if isinstance(holder, dict) and "alias" in holder:
            runner.aliases.extend(_vite_aliases(env, path, holder["alias"], base, root))
    runner.aliases.extend(inherited or [])
    plugins = value.get("plugins") if isinstance(value.get("plugins"), list) else []
    if any(isinstance(p, Factory) and p.name == "sveltekit" for p in plugins):
        _sveltekit_aliases(env, runner, base, root)
    env.runners.append(runner)
    if test.get("mockReset") is True or test.get("restoreMocks") is True:
        env.findings.add(RESET)
    setup = test.get("setupFiles")
    for entry in _strings(setup):
        env.setup_files.append(_local_entry(entry, (base / test["root"]).resolve() if isinstance(test.get("root"), str) else base))
    for key in ("projects", "workspace"):
        if key in test:
            _projects(env, path, test[key], base, runner.aliases)
    for plugin in plugins:
        if isinstance(plugin, Factory) and plugin.name == "storybookTest":
            options = plugin.args[0] if plugin.args and isinstance(plugin.args[0], dict) else {}
            directory = (base / options.get("configDir", ".storybook")).resolve()
            for suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs"):
                preview = directory / f"preview{suffix}"
                if preview.is_file():
                    env.setup_files.append(str(preview))


def _projects(env: Env, path: Path, value: object, base: Path, inherited: list[Alias] | None = None) -> None:
    if not isinstance(value, list):
        env.unknown(f"{_shown(env, path)} has projects this cannot read")
        return
    for item in value:
        if isinstance(item, str):
            continue  # a path or glob of configs, each read on its own
        if isinstance(item, dict):
            _vite(env, path, item, base, _PROJECT_KEYS, inherited if item.get("extends") is True else None)
        else:
            env.unknown(f"{_shown(env, path)} has a project this cannot read")


def _sveltekit_aliases(env: Env, runner: Runner, base: Path, root: Path) -> None:
    """SvelteKit's aliases: `$lib` is `src/lib` unless `svelte.config.*`
    configures its files or adds aliases (`kit.files`, `kit.alias`), which
    this does not read; such a config is unknown. `$app/*`, `$env/*` and the
    rest are virtual modules, which no resolver here reads (a load of one is
    unknown)."""
    for suffix in (".js", ".mjs", ".cjs", ".ts"):
        config = base / f"svelte.config{suffix}"
        if not config.is_file():
            continue
        try:
            text = config.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            env.unknown(f"{_shown(env, config)} cannot be read")
            return
        if re.search(r"(?<![\w$])(?:alias|files)(?![\w$])", text):
            env.unknown(f"{_shown(env, config)} configures SvelteKit's aliases or files")
            return
    runner.aliases.insert(0, Alias("vite", "$lib", str(base / "src" / "lib"), base, root))


def _vite_aliases(env: Env, path: Path, value: object, base: Path, root: Path | None = None) -> list[Alias]:
    found: list[Alias] = []
    if isinstance(value, dict):
        for key, target in value.items():
            if not isinstance(target, str):
                env.unknown(f"{_shown(env, path)} has an alias this cannot read")
                continue
            found.append(Alias("vite", key, target, base, root))
    elif isinstance(value, list):
        for entry in value:
            if not isinstance(entry, dict) or set(entry) - {"find", "replacement"}:
                env.unknown(f"{_shown(env, path)} has an alias this cannot read")
                continue
            find, target = entry.get("find"), entry.get("replacement")
            if not isinstance(find, (str, Regex)) or not isinstance(target, str):
                env.unknown(f"{_shown(env, path)} has an alias this cannot read")
                continue
            found.append(Alias("vite", find, target, base, root))
    else:
        env.unknown(f"{_shown(env, path)} has aliases this cannot read")
    return found


# --- jest ------------------------------------------------------------------------------------


def _jest(env: Env, path: Path, value: object, base: Path) -> None:
    if isinstance(value, str):
        return  # a path to a config, read on its own
    if not isinstance(value, dict):
        env.unknown(f"{_shown(env, path)} has a jest config this cannot read")
        return
    root_dir = (base / value["rootDir"]).resolve() if isinstance(value.get("rootDir"), str) else base
    homes = [base, root_dir]
    for entry in _strings(value.get("roots")):
        homes.append(Path(entry.replace("<rootDir>", str(root_dir))).resolve() if "<rootDir>" in entry else (root_dir / entry).resolve())
    runner = Runner(path, homes)
    _check(env, path, value, _Object(_JEST_KEYS), runner, root_dir)
    mapper = value.get("moduleNameMapper")
    if isinstance(mapper, dict):
        for pattern, target in mapper.items():
            if not isinstance(target, str):
                env.unknown(f"{_shown(env, path)} maps a module to a list of targets")
                continue
            runner.aliases.append(Alias("jest", pattern, target, root_dir))
    env.runners.append(runner)
    if value.get("resetMocks") is True or value.get("restoreMocks") is True:
        env.findings.add(RESET)
    for key in ("setupFiles", "setupFilesAfterEnv"):
        for entry in _strings(value.get(key)):
            env.setup_files.append(_local_entry(entry.replace("<rootDir>", str(root_dir)), root_dir))
    projects = value.get("projects")
    if isinstance(projects, list):
        for item in projects:
            _jest(env, path, item, root_dir)
    elif projects is not None:
        env.unknown(f"{_shown(env, path)} has projects this cannot read")


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return []


def _local_entry(entry: str, base: Path) -> str:
    """A setup entry: an absolute path, or a package name kept as written."""
    if entry.startswith((".", "/")) or os.path.isabs(entry):
        return str((base / entry).resolve())
    return entry


# --- the checker -----------------------------------------------------------------------------


def _check(env: Env, path: Path, value: object, spec: _Spec, runner: Runner, base: Path, where: str = "") -> None:
    shown = _shown(env, path)
    if isinstance(spec, _Literal):
        if spec.main:
            _scan_paths(env, path, value, base, where)
            return
        if not _literal(value, opaque_functions=spec.inert):
            env.unknown(f"{shown}: `{where}` is not a literal")
            return
        _scan_paths(env, path, value, base, where)
        return
    if isinstance(spec, _OneOf):
        key = tuple(value) if isinstance(value, list) else value
        if key not in spec.values:
            env.unknown(f"{shown}: `{where}` is not one of the values this reads")
        return
    if isinstance(spec, _Object):
        if not isinstance(value, dict):
            env.unknown(f"{shown}: `{where}` is not an object")
            return
        for key, item in value.items():
            if key not in spec.keys:
                env.unknown(f"{shown}: `{where + '.' if where else ''}{key}` is not an option this reads")
                continue
            _check(env, path, item, spec.keys[key], runner, base, f"{where + '.' if where else ''}{key}")
        return
    assert isinstance(spec, _Custom)
    name = spec.name
    if name == "strings":
        if not (isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))):
            env.unknown(f"{shown}: `{where}` is not a list of paths")
    elif name in ("vite-alias", "jest-mapper", "projects", "jest-projects"):
        if not _literal(value, allow_regex=True) and not (name in ("projects", "jest-projects") and isinstance(value, list)):
            env.unknown(f"{shown}: `{where}` is not a literal")
    elif name == "plugins":
        if not isinstance(value, list):
            env.unknown(f"{shown}: `plugins` is not a list")
            return
        for plugin in value:
            if plugin is False or plugin is None:
                continue
            if not isinstance(plugin, Factory) or (plugin.package, plugin.name) not in _PLUGINS:
                env.unknown(f"{shown}: a plugin this does not know (only allowlisted factories are read)")
                continue
            allowed = _PLUGINS[(plugin.package, plugin.name)]
            if len(plugin.args) > 1 or (plugin.args and not isinstance(plugin.args[0], dict) and plugin.args[0] is not None):
                env.unknown(f"{shown}: plugin options this cannot read")
                continue
            options = plugin.args[0] if plugin.args else {}
            if options is None:
                continue
            if not _options_allowed(options, allowed):
                bad = sorted(set(options) - set(allowed)) if isinstance(options, dict) else []
                env.unknown(f"{shown}: plugin options this does not read ({', '.join(bad) or 'an option or value it does not prove inert'})")
    elif name == "esbuild":
        if value is False:
            return
        if not isinstance(value, dict) or set(value) - _ESBUILD_KEYS or not _literal(value) or value.get("jsx", "automatic") not in ("automatic", "preserve"):
            env.unknown(f"{shown}: `esbuild` options this does not read")
    elif name == "oxc":
        if value is False:
            return
        if not isinstance(value, dict) or set(value) - _OXC_KEYS or not _literal(value) or _refused(value):
            env.unknown(f"{shown}: `oxc` options this does not read")
            return
        jsx = value.get("jsx")
        if jsx is not None and jsx != "preserve" and not (isinstance(jsx, dict) and set(jsx) <= {"runtime", "development"}):
            env.unknown(f"{shown}: `oxc.jsx` options this does not read")
    elif name == "define":
        if not isinstance(value, dict):
            env.unknown(f"{shown}: `define` is not an object")
            return
        for key, item in value.items():
            literal = (isinstance(item, (bool, int, float)) or item is None or isinstance(item, JsonText)
                       or (isinstance(item, str) and (_json_literal(item) or item.strip() == "undefined")))
            if not _DEFINE_KEY.match(key) or not literal:
                env.unknown(f"{shown}: `define.{key}` may replace code with code")
    elif name == "resolve-extensions":
        # Every file a specifier may name under another order is read anyway
        # (`ts_driven_clients._alternatives`), so only the members matter.
        if not isinstance(value, list) or not all(isinstance(v, str) and v in _RESOLVE_EXTENSIONS for v in value):
            env.unknown(f"{shown}: `resolve.extensions` holds an extension this does not read")
    elif name == "environment-options":
        if not _literal(value) or _refused(value):
            env.unknown(f"{shown}: `{where}` may run a script or load a resource")
    elif name == "browser":
        if not isinstance(value, dict) or set(value) - _BROWSER_KEYS or not _literal(value) or _refused(value):
            env.unknown(f"{shown}: `{where}` options this does not read")
            return
        if value.get("provider") is not None and value["provider"] not in ("playwright", "webdriverio", "preview"):
            env.unknown(f"{shown}: a browser provider this does not read")
            return
        instances = value.get("instances", [])
        if not isinstance(instances, list) or not all(isinstance(i, dict) and set(i) <= _INSTANCE_KEYS for i in instances):
            env.unknown(f"{shown}: `{where}.instances` options this does not read")
            return
        for instance in instances:
            for entry in _strings(instance.get("setupFiles")):
                env.setup_files.append(_local_entry(entry, base))
            if "setupFiles" in instance and not _strings(instance["setupFiles"]) and instance["setupFiles"] != []:
                env.unknown(f"{shown}: `{where}.instances[].setupFiles` is not a list of paths")
        _scan_paths(env, path, {k: v for k, v in value.items() if k != "instances"}, base, where)
        for instance in instances:
            _scan_paths(env, path, {k: v for k, v in instance.items() if k != "setupFiles"}, base, where)
    elif name == "diff":
        # Vitest imports a string `diff` as a module in the test worker.
        if not isinstance(value, dict) or not _literal(value):
            env.unknown(f"{shown}: `{where}` names a module the test worker loads")
            return
        _scan_paths(env, path, value, base, where)
    elif name == "coverage":
        if not isinstance(value, dict) or not _literal(value, opaque_functions=True):
            env.unknown(f"{shown}: `{where}` is not a literal")
            return
        if "customProviderModule" in value or value.get("provider", "v8") not in ("v8", "istanbul"):
            env.unknown(f"{shown}: a custom coverage provider runs in the test worker")
            return
        _scan_paths(env, path, value, base, where)
    elif name == "pool-options":
        # `execArgv` hands the worker's Node flags such as `--import`.
        if not _literal(value) or _has_key(value, "execArgv"):
            env.unknown(f"{shown}: `{where}` may load a module into the test worker")
            return
        _scan_paths(env, path, value, base, where)
    elif name == "extensions":
        if not isinstance(value, list) or not all(isinstance(v, str) and v in _STANDARD_EXTENSIONS for v in value):
            env.unknown(f"{shown}: `moduleFileExtensions` holds an extension this does not read")
    elif name == "transform":
        _transform(env, path, value, base)


def _transform(env: Env, path: Path, value: object, base: Path) -> None:
    shown = _shown(env, path)
    if not isinstance(value, dict):
        env.unknown(f"{shown}: `transform` is not an object")
        return
    for pattern, target in value.items():
        options: object = None
        if isinstance(target, list) and target and isinstance(target[0], str) and len(target) <= 2:
            transformer, options = target[0], (target[1] if len(target) == 2 else None)
        elif isinstance(target, str):
            transformer = target
        else:
            env.unknown(f"{shown}: a transform this cannot read")
            continue
        if transformer not in _TRANSFORMERS:
            env.unknown(f"{shown}: the transformer {transformer} is not one this reads")
            continue
        from flag_cleanup import resolver_configs

        compiled = [resolver_configs.js_regex_runnable(pattern, sample) for sample in _DATA_SAMPLES] if js_regex_ok(pattern) else [None]
        if any(c is None for c in compiled):
            matches_data = None  # one this may not run cheaply
        else:
            matches_data = any(c.search(sample) for c, sample in zip(compiled, _DATA_SAMPLES))
        if matches_data is None:
            env.unknown(f"{shown}: a transform pattern this cannot evaluate")
            continue
        if matches_data and transformer not in _DATA_TRANSFORMERS:
            env.data_code = True
        if options is None or options == {}:
            continue
        if not isinstance(options, dict) or not _literal(options):
            env.unknown(f"{shown}: {transformer} options this cannot read")
        elif transformer == "babel-jest":
            config = options.get("configFile")
            rest = {k: v for k, v in options.items() if k != "configFile"}
            if rest and not _babel_options_standard(rest):
                env.unknown(f"{shown}: babel-jest options that are not standard")
            if isinstance(config, str):
                target_file = (base / config).resolve() if not os.path.isabs(config) else Path(config)
                try:
                    text = target_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    env.unknown(f"{shown}: the babel-jest configFile cannot be read")
                    continue
                if not _babel_file_standard(target_file, text):
                    env.unknown(f"{shown}: the babel-jest configFile is not a standard Babel config")
            elif config is not None:
                env.unknown(f"{shown}: a babel-jest configFile this cannot read")
        elif transformer == "ts-jest":
            if set(options) - _TS_JEST_OPTIONS or options.get("babelConfig") not in (None, True, False):
                env.unknown(f"{shown}: ts-jest options this does not read")
            tsconfig = options.get("tsconfig")
            if isinstance(tsconfig, dict) and _refused(tsconfig):
                env.unknown(f"{shown}: ts-jest sets a JSX import source")
        elif transformer == "@swc/jest":
            if _refused(options) or re.search(r'"(?:paths|baseUrl)"', json.dumps(_plain_or_none(options))):
                env.unknown(f"{shown}: @swc/jest options that may load code")
        else:
            env.unknown(f"{shown}: {transformer} options this does not read")


def _plain_or_none(value: object) -> object:
    try:
        return _plain(value)
    except _Unreadable:
        return None


def _literal(value: object, allow_regex: bool = False, opaque_functions: bool = False) -> bool:
    """A JSON-like literal; with ``opaque_functions``, a function or a spread
    of the runner's defaults may stand in (an inert option's callback)."""
    if isinstance(value, (str, int, float, bool)) or value is None or isinstance(value, JsonText):
        return True
    if isinstance(value, Regex):
        return allow_regex or opaque_functions
    if isinstance(value, Opaque):
        return opaque_functions and value.kind == "function"
    if isinstance(value, list):
        return all(_literal(v, allow_regex, opaque_functions) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _literal(v, allow_regex, opaque_functions) for k, v in value.items())
    return False


def _has_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_has_key(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_has_key(v, key) for v in value)
    return False


_GLOB = re.compile(r"[*?{}\[\]!]")


def _scan_paths(env: Env, path: Path, value: object, base: Path, where: str) -> None:
    """Every string in an option's value, at any depth, that may name a file
    of the checkout (a `./`, `../` or `/` path, a `path.resolve` or `URL`
    result, or a relative name that exists): a file a worker could run (or a
    directory's index) is read as a setup file, so whatever reads the option
    loads nothing unread; an HTML file (which may load scripts) is unknown.
    A directory, a data file and a name that is not on disk load no code."""
    if isinstance(value, dict):
        for item in value.values():
            _scan_paths(env, path, item, base, where)
        return
    if isinstance(value, list):
        for item in value:
            _scan_paths(env, path, item, base, where)
        return
    text = value.path if isinstance(value, _Url) else value
    if not isinstance(text, str) or not text or "\n" in text or len(text) > 4096:
        return
    rooted = text.startswith(("./", "../", "/")) or os.path.isabs(text)
    if not rooted and (_GLOB.search(text) or not (base / text).exists()):
        return
    try:
        target = _module_file(Path("/") if os.path.isabs(text) else base, text.lstrip("/") if os.path.isabs(text) else text)
    except (OSError, ValueError):
        target = None
    if target is None:
        candidate = Path(text) if os.path.isabs(text) else (base / text)
        if candidate.suffix.lower() in (".html", ".htm") and candidate.is_file():
            env.unknown(f"{_shown(env, path)}: `{where}` names an HTML file, which may load scripts")
        return
    if target.suffix in _RUNNABLE:
        env.setup_files.append(str(target.resolve()))


def _refused(value: object) -> bool:
    if isinstance(value, dict):
        return any(k in _REFUSED_OPTIONS or _refused(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_refused(v) for v in value)
    return False


def _json_literal(text: str) -> bool:
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    return isinstance(parsed, (str, int, float, bool)) or parsed is None


#: Escapes and groups whose meaning differs between JavaScript and Python's
#: `re`, or that only one of them has: such a pattern is not evaluated.
_JS_PY_DIFFERENT = re.compile(r"\\[AZzGQEN]|\\[pP]\{|\(\?(?:P|#|>|\(|[aiLmsux-])|\\[0-9]")


def js_regex_ok(pattern: str) -> bool:
    """Whether a JavaScript pattern means the same under Python's `re` with
    `re.ASCII` (JavaScript's `\\d`, `\\w` and `\\b` are ASCII): none of the
    escapes or groups only one of them reads, and it compiles."""
    if _JS_PY_DIFFERENT.search(pattern):
        return False
    try:
        re.compile(pattern, re.ASCII)
    except re.error:
        return False
    return True


# --- Babel -----------------------------------------------------------------------------------

_BABEL_SHORT = re.compile(r"^@babel/(?!preset-|plugin-)([\w-]+)$")
#: Standard Babel presets and plugins, and the options each may take.
_BABEL_ENTRIES: dict[str, frozenset[str]] = {
    "@babel/preset-env": frozenset({"targets", "modules", "useBuiltIns", "corejs", "loose", "bugfixes", "debug", "exclude",
                                    "include", "shippedProposals", "spec", "forceAllTransforms", "ignoreBrowserslistConfig",
                                    "browserslistEnv"}),
    "@babel/preset-react": frozenset({"runtime", "development", "throwIfNamespace", "pure", "useBuiltIns", "useSpread",
                                      "pragma", "pragmaFrag"}),
    "@babel/preset-typescript": frozenset({"isTSX", "allExtensions", "onlyRemoveTypeImports", "allowNamespaces",
                                           "allowDeclareFields", "disallowAmbiguousJSXLike", "optimizeConstEnums",
                                           "jsxPragma", "jsxPragmaFrag"}),
    "@babel/preset-flow": frozenset({"all", "allowDeclareFields"}),
    "babel-preset-jest": frozenset(),
    "babel-plugin-jest-hoist": frozenset(),
    "@babel/plugin-transform-runtime": frozenset({"corejs", "helpers", "regenerator", "version"}),
}
_BABEL_PLUGIN = re.compile(r"^@babel/plugin-(?:syntax|transform|proposal)-[\w-]+$")
_BABEL_KEYS = frozenset({"presets", "plugins", "env", "overrides", "ignore", "only", "sourceType", "targets",
                         "assumptions", "compact", "comments", "retainLines", "sourceMaps", "babelrc", "test", "include",
                         "exclude", "browserslistConfigFile", "configFile"})


def _babel_name(name: str, preset: bool) -> str:
    """A Babel entry's full name: `@babel/env` is `@babel/preset-env`."""
    match = _BABEL_SHORT.match(name)
    if match:
        return f"@babel/{'preset' if preset else 'plugin'}-{match.group(1)}"
    return name


def _babel_options_standard(options: object) -> bool:
    """Whether Babel options configure only standard syntax presets and
    plugins, with option-free entries or allowlisted literal options."""
    if not isinstance(options, dict) or not _literal(options, allow_regex=True):
        return False
    if set(options) - _BABEL_KEYS or options.get("configFile") not in (None, False) or "extends" in options:
        return False
    for key in ("presets", "plugins"):
        entries = options.get(key, [])
        if not isinstance(entries, list):
            return False
        for entry in entries:
            if isinstance(entry, str):
                name, settings = entry, {}
            elif isinstance(entry, list) and entry and isinstance(entry[0], str) and len(entry) <= 3:
                name, settings = entry[0], (entry[1] if len(entry) > 1 else {})
            else:
                return False
            name = _babel_name(name, key == "presets")
            if settings is None:
                settings = {}
            if not isinstance(settings, dict):
                return False
            if name in _BABEL_ENTRIES:
                if set(settings) - _BABEL_ENTRIES[name]:
                    return False
            elif key == "plugins" and _BABEL_PLUGIN.match(name):
                if _refused(settings) or set(settings) & {"moduleName", "importSource", "absoluteRuntime", "alias", "root"}:
                    return False
            else:
                return False
    for key in ("env", "overrides"):
        nested = options.get(key)
        if nested is None:
            continue
        items = nested.values() if isinstance(nested, dict) else nested if isinstance(nested, list) else None
        if items is None or not all(_babel_options_standard(v) for v in items):
            return False
    return True


def _babel_file_standard(path: Path, text: str) -> bool:
    """A Babel config file (any name and extension): JSON, or a module whose
    export (an object, or a function returning one after `api.cache`)
    :class:`_Evaluator` reads, holding standard options only."""
    if path.suffix == ".json" or path.name == ".babelrc":
        try:
            return _babel_options_standard(json.loads(text))
        except ValueError:
            return False
    try:
        return _babel_options_standard(_Evaluator(path, text).config())
    except _Unreadable:
        return False
