"""Whether a Babel config or a jest ``moduleNameMapper`` can send a bare
package specifier to a file of the checkout.

:func:`flag_cleanup.cross_file_ts.package_outside` answers "this package
cannot be a file of the checkout". A Babel plugin runs arbitrary code over
every import, and a jest mapper rewrites any specifier its regex matches, so
either could map the package to the checkout's own code. Both are read here
precisely, and anything that cannot be read that way counts as mapping it
(fail closed):

* jest: every ``moduleNameMapper`` key is a regular expression tested against
  the specifier, as jest tests it. A key that matches, a key Python cannot
  compile, or a mapper that is not a map of strings to a string or a list of
  strings, maps it.
* Babel: a config is read as a static literal only: a JSON file, or a script
  whose one statement exports an object literal, or a function returning one
  (``(api) => { api.cache(true); return {…} }``: nothing but ``api.cache…``
  calls before the ``return``). Its presets and plugins must be on closed
  lists of ones that resolve no import (:data:`PRESETS`, :data:`PLUGINS`), or
  be ``module-resolver`` with literal ``alias`` keys that do not match the
  package and a ``root`` under which nothing is named like it. Any other
  preset or plugin, an ``extends``, a ``plugins``/``presets`` inside ``env``
  or ``overrides``, an option this does not know, or a value that is not a
  literal, maps it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from tree_sitter import Node

#: Presets that resolve no import of the code they compile (by the name Babel
#: normalizes them to).
PRESETS = frozenset(
    {
        "metro-react-native-babel-preset",
        "@react-native/babel-preset",
        "babel-preset-expo",
        "@babel/preset-env",
        "@babel/preset-typescript",
        "@babel/preset-react",
    }
)

#: Plugins that resolve no import (by normalized name), besides every
#: ``@babel/plugin-transform-*`` and ``@babel/plugin-proposal-*``.
PLUGINS = frozenset(
    {
        "react-native-reanimated/plugin",
        "react-native-worklets/plugin",
        "nativewind/babel",
        "react-native-dotenv",
        "babel-plugin-transform-remove-console",
    }
)
PLUGIN_PREFIXES = ("@babel/plugin-transform-", "@babel/plugin-proposal-")

#: The normalized name of ``babel-plugin-module-resolver``.
MODULE_RESOLVER = "babel-plugin-module-resolver"
#: The ``module-resolver`` options read; any other refuses.
_RESOLVER_OPTIONS = frozenset({"alias", "root", "extensions", "stripExtensions", "loglevel", "transformFunctions"})

#: Top-level (and ``env``/``overrides``) options that resolve nothing.
_PLAIN_OPTIONS = frozenset(
    {
        "sourceMaps", "sourceType", "comments", "compact", "minified", "retainLines", "assumptions",
        "targets", "ignore", "only", "babelrc", "babelrcRoots", "test", "include", "exclude",
        "browserslistConfigFile", "auxiliaryCommentBefore", "auxiliaryCommentAfter", "highlightCode",
    }
)

#: Babel config file names read as a static literal. Others (``.babelrc.js``,
#: ``babel.config.ts``, ``.cts``) are not read and refuse.
_JSON_NAMES = frozenset({".babelrc", ".babelrc.json", "babel.config.json"})
_SCRIPT_NAMES = frozenset({"babel.config.js", "babel.config.cjs", "babel.config.mjs"})


class _NotLiteral(Exception):
    """A value, statement or option this does not read."""


class _Opaque:
    """A regular-expression literal: a value of ``ignore``/``only`` and the
    like, never a name."""


def jest_maps(mapper: object, specifier: str) -> bool:
    """Whether a jest ``moduleNameMapper`` may rewrite ``specifier`` (or its
    package name)."""
    if not isinstance(mapper, dict):
        return True
    names = {specifier, _package(specifier)}
    for key, value in mapper.items():
        if not isinstance(key, str):
            return True
        if not (isinstance(value, str) or isinstance(value, list) and all(isinstance(v, str) for v in value)):
            return True
        if any(js_regex_may_match(key, name) for name in names):
            return True
    return False


#: Past these lengths a key is not run (:func:`js_regex_runnable`).
_MAX_KEY = 256
_MAX_TEXT = 512
#: Escapes of a letter both engines read alike on ASCII text with
#: ``re.ASCII`` (``\u`` only as ``\uXXXX``; ``\u{…}`` is refused first).
_SHARED_ESCAPES = frozenset("dDwWsSbBnrtfvxu")
#: A key with more quantifiers than this is not run, bounded ones included;
#: a bound above ``_MAX_BOUND`` counts as unbounded.
_MAX_QUANTIFIERS = 4
_MAX_BOUND = 16
#: The most work (:func:`_pattern_cost`) a search may cost before the key is
#: not run. Measured over about 19,000 keys and texts built to be slow at or
#: under this cost (adjacent overlapping quantifiers, alternations,
#: lookaheads, a long tail; texts of 16 to 512 characters), the slowest
#: search took under 10 ms; a search costs well under a nanosecond a unit.
_MAX_COST = 20_000_000


def js_regex_may_match(key: str, text: str) -> bool:
    r"""Whether the JavaScript regular expression ``key`` (a jest
    ``moduleNameMapper`` key or a Babel alias, written by the checkout, so
    untrusted) may match ``text``, read as ``RegExp.prototype.test`` reads it.

    Fails closed (True, "may match") without running the pattern whenever
    :func:`js_regex_runnable` will not compile it; only what is left is
    searched."""
    pattern = js_regex_runnable(key, text)
    return pattern is None or pattern.search(text) is not None


def js_regex_runnable(key: str, text: str, flags: int = 0) -> re.Pattern[str] | None:
    r"""``key``, a JavaScript regular expression from the checkout, compiled
    with ``re.ASCII`` (and ``flags``) when Python reads it as JavaScript does
    and searching ``text`` with it is provably cheap; None otherwise, and the
    caller then must not run it and must take it as possibly matching.

    None for: a key over 256 characters or a text over 512; a text holding a
    newline or a non-ASCII character (``$``, ``\s`` and ``\d`` differ there);
    a quantified group holding a quantifier or an alternation (``(a+)+``,
    ``(a|aa)*``), more than four quantifiers of any kind or more than two
    unbounded ones (a bound over 16 counts as unbounded), a backreference; a
    brace that is not a plain ``{n}``, ``{n,}`` or ``{n,m}`` quantifier
    (Python reads ``{,n}`` as one, JavaScript as text); any ``(?`` but
    ``(?:``, ``(?=``, ``(?!`` (named groups, lookbehind, inline flags,
    Python's ``(?P``); ``\k<``, ``\p{``, ``\u{``, ``\c``, a letter escape the
    two engines do not share, ``[^]`` or ``[]``; a pattern Python cannot
    compile; and a key whose cost over ``text`` (:func:`_pattern_cost`) is
    past :data:`_MAX_COST` (``[a-z]*[a-z]*!`` over 512 letters is)."""
    if len(key) > _MAX_KEY or len(text) > _MAX_TEXT or "\n" in text or not text.isascii():
        return None
    cost = _pattern_cost(key, len(text))
    if cost is None or cost > _MAX_COST:
        return None
    try:
        return re.compile(key, re.ASCII | flags)
    except (re.error, RecursionError, OverflowError, ValueError):
        return None


def _plain_pattern(key: str) -> bool:
    r"""Whether ``key`` holds only syntax both engines read alike and no
    shape refused outright (:func:`js_regex_runnable`), at any text length."""
    return _pattern_cost(key, 0) is not None


def _pattern_cost(key: str, length: int) -> int | None:
    r"""None when ``key`` holds syntax the two engines may read apart or a
    shape refused outright (:func:`js_regex_runnable`); otherwise an upper
    bound on the work of searching a ``length``-character text with it.

    With no quantified group holding a quantifier or an alternation and no
    backreference, a backtracking matcher chooses only at a quantifier (a
    count from its least to its most: at most ``length + 1`` of them) and at
    an alternation (a branch), each at most once along a path, a lookahead's
    own choices included. So the paths from one start number at most the
    product of those choices; a search tries every start (``length + 1``),
    and a path steps through at most every atom of the key. The bound is
    that product times the starts times the key's length: loose, never low."""
    groups: list[list] = []  # per open group: [holds a quantifier or an alternation, branches]
    top_branches = 1
    product = 1
    unbounded = 0
    quantifiers = 0
    in_class = False
    i = 0
    n = len(key)
    span = length + 1
    last_group_risky: bool | None = None  # the group just closed, until the next token
    while i < n:
        ch = key[i]
        closed, last_group_risky = last_group_risky, None
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = key[i + 1]
            if nxt.isdigit() and (nxt != "0" or (i + 2 < n and key[i + 2].isdigit())):
                return None  # a backreference, or an octal escape
            if nxt.isalpha():
                if nxt not in _SHARED_ESCAPES:
                    return None  # `\k<…>`, `\p{…}`, `\c`, `\A`, `\Z`, `\z`, …
                if nxt == "u" and (i + 2 >= n or key[i + 2] == "{"):
                    return None
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            if key.startswith("[^]", i) or key.startswith("[]", i):
                return None
            in_class = True
            i += 1
            if i < n and key[i] == "^":
                i += 1
            if i < n and key[i] == "]":
                return None  # a literal `]` first: Python reads it so, JavaScript does not
            continue
        if ch == "(":
            if key.startswith("(?", i) and not key.startswith(("(?:", "(?=", "(?!"), i):
                return None
            groups.append([False, 1])
            i += 3 if key.startswith("(?", i) else 1
            continue
        if ch == ")":
            if not groups:
                return None
            risky, branches = groups.pop()
            product *= branches
            if groups and risky:
                groups[-1][0] = True
            last_group_risky = risky
            i += 1
            continue
        if ch == "|":
            if groups:
                groups[-1][0] = True
                groups[-1][1] += 1
            else:
                top_branches += 1
            i += 1
            continue
        if ch == "}":
            return None  # a `}` closing no quantifier: read alike only by luck
        if ch in "*+?{":
            if ch == "{":
                end = key.find("}", i)
                body = key[i + 1 : end] if end != -1 else ""
                if end == -1 or not re.fullmatch(r"\d{1,4}(,\d{0,4})?", body):
                    # Python reads `{,n}` as `{0,n}` where JavaScript reads it as
                    # text, and the two part ways on other odd braces too: any
                    # `{` but a plain `{n}`, `{n,}` or `{n,m}` is not run.
                    return None
                low, comma, high = body.partition(",")
                most = int(high) if high else (None if comma else int(low))
                is_unbounded = most is None or most > _MAX_BOUND
                choices = span if most is None else max(1, min(most, length) - int(low) + 1)
                size = end + 1 - i
            else:
                is_unbounded = ch != "?"
                choices = 2 if ch == "?" else span
                size = 1
            if closed:
                return None  # a quantified group holding a quantifier or an alternation
            quantifiers += 1
            if quantifiers > _MAX_QUANTIFIERS:
                return None
            if is_unbounded:
                unbounded += 1
                if unbounded > 2:
                    return None
            product *= choices
            if groups:
                groups[-1][0] = True
            i += size
            if i < n and key[i] in "?+":
                i += 1  # lazy (or Python's possessive, read alike or refused by the compile)
            continue
        i += 1
    if in_class or groups:
        return None
    return product * top_branches * span * (n + 1)


def babel_maps(config: Path | None, specifier: str, data: object = None) -> bool:
    """Whether the Babel config file ``config`` (or, with ``config`` None,
    the ``babel`` object of a ``package.json``, ``data``) may map
    ``specifier`` to a file. A ``module-resolver`` ``root`` is read from
    ``base`` (the config's folder)."""
    try:
        if config is None:
            value, base = data, None
        else:
            value, base = _read(config), config.parent
        _check_config(value, specifier, base, nested=False)
    except (_NotLiteral, OSError, UnicodeDecodeError, ValueError, RecursionError):
        return True
    return False


def babel_resolver_matches(config: Path | None, specifier: str, data: object = None) -> bool:
    """Whether a ``module-resolver`` plugin the Babel config ``config`` (or,
    with ``config`` None, a ``package.json``'s ``babel`` object, ``data``)
    spells literally has an ``alias`` key, or a ``root`` folder entry, that
    ``specifier`` matches. Unlike :func:`babel_maps` this answers no for what
    it cannot read (a config that is not a literal, a preset, a plugin given
    by a path): it finds aliases, it does not prove there are none."""
    try:
        if config is None:
            value, base = data, None
        else:
            value, base = _read(config), config.parent
    except (_NotLiteral, OSError, UnicodeDecodeError, ValueError, RecursionError):
        return False
    return _resolver_matches(value, specifier, base, 0)


def _resolver_matches(value: object, specifier: str, base: Path | None, depth: int) -> bool:
    if not isinstance(value, dict) or depth > 8:
        return False
    plugins = value.get("plugins")
    for item in plugins if isinstance(plugins, list) else ():
        entry = [item] if isinstance(item, str) else item
        if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
            continue
        try:
            name = _normalized(entry[0], "plugin")
        except _NotLiteral:
            continue
        if name != MODULE_RESOLVER or len(entry) < 2 or not isinstance(entry[1], dict):
            continue
        options = entry[1]
        alias = options.get("alias")
        for key in alias if isinstance(alias, dict) else ():
            if not isinstance(key, str):
                continue
            if key.startswith("^"):
                if js_regex_may_match(key, specifier):
                    return True
            elif specifier == key or specifier.startswith(key if key.endswith("/") else f"{key}/"):
                return True
        try:
            _check_resolver({"root": options.get("root", [])}, specifier, base)
        except _NotLiteral:
            return True  # a root that holds the name, or one this cannot read
    blocks: list = []
    nested = value.get("env")
    if isinstance(nested, dict):
        blocks += list(nested.values())
    if isinstance(value.get("overrides"), list):
        blocks += value["overrides"]
    return any(_resolver_matches(block, specifier, base, depth + 1) for block in blocks)


def _package(specifier: str) -> str:
    parts = specifier.split("/")
    return "/".join(parts[:2]) if specifier.startswith("@") else parts[0]


def _read(config: Path) -> object:
    name = config.name
    if name in _JSON_NAMES:
        return json.loads(config.read_text(encoding="utf-8"))
    if name not in _SCRIPT_NAMES:
        raise _NotLiteral(name)
    from flag_cleanup import ts_syntax

    source = config.read_bytes()
    tree = ts_syntax._parser("js").parse(source).root_node
    if tree.has_error:
        raise _NotLiteral(name)
    statements = [c for c in tree.named_children if c.type not in ("comment", "hash_bang_line")]
    while statements and _directive(statements[0]):
        statements = statements[1:]
    if len(statements) != 1:
        raise _NotLiteral(name)
    return _exported(statements[0])


def _directive(node: Node) -> bool:
    inner = node.named_children[0] if node.type == "expression_statement" and node.named_children else None
    return inner is not None and inner.type == "string"


def _exported(statement: Node) -> object:
    """The value ``module.exports = …`` or ``export default …`` exports."""
    if statement.type == "export_statement":
        value = statement.child_by_field_name("value") or statement.child_by_field_name("declaration")
        if value is None or not any(c.type == "default" for c in statement.children):
            raise _NotLiteral("export")
    elif statement.type == "expression_statement" and statement.named_children:
        assignment = statement.named_children[0]
        if assignment.type != "assignment_expression":
            raise _NotLiteral("statement")
        left = assignment.child_by_field_name("left")
        if left is None or _text(left).replace(" ", "") != "module.exports":
            raise _NotLiteral("statement")
        value = assignment.child_by_field_name("right")
    else:
        raise _NotLiteral("statement")
    value = _unwrap(value)
    if value is not None and value.type in ("arrow_function", "function_expression", "function"):
        value = _returned(value)
    return _literal(value)


def _unwrap(node: Node | None) -> Node | None:
    while node is not None and node.type == "parenthesized_expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    return node


def _returned(function: Node) -> Node | None:
    """The object a config function returns: an arrow's expression body, or
    a block of ``<api>.cache…(…)`` calls ended by one ``return``. Not async,
    not a generator, at most one plain parameter."""
    if any(c.type in ("async", "*") for c in function.children):
        raise _NotLiteral("function")
    parameters = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    names: list[str] = []
    if parameters is not None:
        items = [parameters] if parameters.type == "identifier" else [c for c in parameters.named_children if c.type != "comment"]
        for item in items:
            if item.type == "required_parameter":
                pattern = item.child_by_field_name("pattern")
                item = pattern if pattern is not None and len(item.named_children) == 1 else item
            if item.type != "identifier":
                raise _NotLiteral("parameter")
            names.append(_text(item))
    if len(names) > 1:
        raise _NotLiteral("parameter")
    body = function.child_by_field_name("body")
    if body is None:
        raise _NotLiteral("function")
    if body.type != "statement_block":
        return _unwrap(body)
    statements = [c for c in body.named_children if c.type != "comment"]
    if not statements or statements[-1].type != "return_statement":
        raise _NotLiteral("function")
    for statement in statements[:-1]:
        if not _cache_call(statement, names[0] if names else None):
            raise _NotLiteral("statement")
    returned = [c for c in statements[-1].named_children if c.type != "comment"]
    if len(returned) != 1:
        raise _NotLiteral("return")
    return _unwrap(returned[0])


def _cache_call(statement: Node, api: str | None) -> bool:
    """``api.cache(…)``, ``api.cache.forever()``, ``api.cache.using(…)``…:
    a call that only says how long the config may be reused."""
    if api is None or statement.type != "expression_statement" or len(statement.named_children) != 1:
        return False
    call = statement.named_children[0]
    if call.type != "call_expression":
        return False
    callee = _text(call.child_by_field_name("function")).replace(" ", "")
    return callee == f"{api}.cache" or callee.startswith(f"{api}.cache.") and "(" not in callee


def _literal(node: Node | None) -> object:
    """A JSON-like Python value of a literal; regex literals are opaque."""
    node = _unwrap(node)
    if node is None:
        raise _NotLiteral("value")
    kind = node.type
    if kind == "object":
        found: dict[str, object] = {}
        for pair in node.named_children:
            if pair.type == "comment":
                continue
            if pair.type != "pair":
                raise _NotLiteral("member")  # spread, shorthand, method, getter
            key = pair.child_by_field_name("key")
            if key is None:
                raise _NotLiteral("key")
            if key.type in ("property_identifier", "identifier"):
                name = _text(key)
            elif key.type == "string":
                name = _string(key)
            elif key.type == "number":
                name = _text(key)
            else:
                raise _NotLiteral("key")  # computed
            if name in found:
                raise _NotLiteral("repeated key")
            found[name] = _literal(pair.child_by_field_name("value"))
        return found
    if kind == "array":
        items: list[object] = []
        expecting = True  # a value may come next
        for child in node.children[1:-1]:
            if child.type == "comment":
                continue
            if child.type == ",":
                if expecting:
                    raise _NotLiteral("hole")
                expecting = True
            elif child.type == "spread_element" or not expecting:
                raise _NotLiteral("array")
            else:
                items.append(_literal(child))
                expecting = False
        return items
    if kind == "string":
        return _string(node)
    if kind == "template_string":
        if any(c.type == "template_substitution" for c in node.named_children):
            raise _NotLiteral("template")
        return _text(node)[1:-1]
    if kind == "number":
        return float(_text(node).replace("_", "")) if "." in _text(node) else int(_text(node).replace("_", ""), 0)
    if kind in ("true", "false"):
        return kind == "true"
    if kind == "null":
        return None
    if kind == "regex":
        return _Opaque()
    if kind == "unary_expression" and _text(node.child_by_field_name("operator")) == "-":
        value = _literal(node.child_by_field_name("argument"))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return -value
    raise _NotLiteral(kind)


#: The escape sequences a string literal is decoded through; any other
#: (``\u…``, ``\x…``, a line continuation) refuses.
_ESCAPES = {"\\\\": "\\", "\\'": "'", '\\"': '"', "\\n": "\n", "\\t": "\t", "\\/": "/", "\\.": "."}


def _string(node: Node) -> str:
    found: list[str] = []
    for part in node.named_children:
        if part.type == "string_fragment":
            found.append(_text(part))
        elif part.type == "escape_sequence" and _text(part) in _ESCAPES:
            found.append(_ESCAPES[_text(part)])
        else:
            raise _NotLiteral("escape")
    return "".join(found)


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _check_config(value: object, specifier: str, base: Path | None, nested: bool) -> None:
    if not isinstance(value, dict):
        raise _NotLiteral("config")
    for key, option in value.items():
        if key == "presets":
            if nested:
                raise _NotLiteral("nested presets")
            for entry in _entries(option):
                name = _normalized(entry[0], "preset")
                if name not in PRESETS:
                    raise _NotLiteral(name)
        elif key == "plugins":
            if nested:
                raise _NotLiteral("nested plugins")
            for entry in _entries(option):
                name = _normalized(entry[0], "plugin")
                if name == MODULE_RESOLVER:
                    _check_resolver(entry[1] if len(entry) > 1 else {}, specifier, base)
                elif name not in PLUGINS and not name.startswith(PLUGIN_PREFIXES):
                    raise _NotLiteral(name)
        elif key == "env":
            if not isinstance(option, dict):
                raise _NotLiteral(key)
            for block in option.values():
                _check_config(block, specifier, base, nested=True)
        elif key == "overrides":
            if not isinstance(option, list):
                raise _NotLiteral(key)
            for block in option:
                _check_config(block, specifier, base, nested=True)
        elif key not in _PLAIN_OPTIONS:
            raise _NotLiteral(key)  # `extends`, `passPerPreset`, `plugins` under another name…


def _entries(option: object) -> list[list]:
    """A ``presets``/``plugins`` list as ``[name, options?, label?]`` lists."""
    if not isinstance(option, list):
        raise _NotLiteral("list")
    found: list[list] = []
    for item in option:
        entry = [item] if isinstance(item, str) else item
        if not isinstance(entry, list) or not 1 <= len(entry) <= 3 or not isinstance(entry[0], str):
            raise _NotLiteral("entry")
        if len(entry) > 1 and not isinstance(entry[1], (dict, type(None), bool)):
            raise _NotLiteral("entry options")
        found.append(entry)
    return found


def _normalized(name: str, kind: str) -> str:
    """The package name Babel loads a preset or plugin by, standardized as
    ``@babel/core``'s config resolution does: ``module:`` names as written;
    ``x`` as ``babel-{kind}-x``; ``@babel/x`` as ``@babel/{kind}-x``;
    ``@scope/x`` as ``@scope/babel-{kind}-x`` unless it already names
    ``babel-{kind}``; ``@scope`` as ``@scope/babel-{kind}``; a name with a
    slash after its package as written. A path refuses."""
    if name.startswith("module:"):
        return name[len("module:") :]
    if not name or name.startswith((".", "/")) or "\\" in name:
        raise _NotLiteral(name)
    k = re.escape(kind)
    name = re.sub(rf"^(?!@|[^/]+/|babel-{k}-)", f"babel-{kind}-", name)
    name = re.sub(rf"^(@babel/)(?!{k}-|[^/]+/)", rf"\g<1>{kind}-", name)
    name = re.sub(rf"^(@(?!babel/)[^/]+/)(?![^/]*babel-{k}(?:-|/|$)|[^/]+/)", rf"\g<1>babel-{kind}-", name)
    name = re.sub(r"^(@(?!babel$)[^/]+)$", rf"\g<1>/babel-{kind}", name)
    return name


def _check_resolver(options: object, specifier: str, base: Path | None) -> None:
    if options is None:
        return
    if not isinstance(options, dict) or set(options) - _RESOLVER_OPTIONS:
        raise _NotLiteral("module-resolver options")
    alias = options.get("alias", {})
    if not isinstance(alias, dict):
        raise _NotLiteral("alias")
    for key, target in alias.items():
        if not isinstance(target, str):
            raise _NotLiteral("alias target")
        if key.startswith("^"):
            if js_regex_may_match(key, specifier):
                raise _NotLiteral("alias matches")
        elif specifier == key or specifier.startswith(key if key.endswith("/") else f"{key}/"):
            raise _NotLiteral("alias matches")
    roots = options.get("root", [])
    if isinstance(roots, str):
        roots = [roots]
    if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
        raise _NotLiteral("root")
    if roots and base is None:
        raise _NotLiteral("root without a folder")
    first = _package(specifier).split("/")[0]
    for root in roots:
        if any(ch in root for ch in "*?[{"):
            raise _NotLiteral("root glob")
        folder = (base / root).resolve() if base is not None else None
        if folder is None or not folder.is_dir():
            continue  # a root that does not exist holds nothing
        for entry in folder.iterdir():
            stem = entry.name.split(".", 1)[0] if entry.is_file() else entry.name
            if stem == first:
                raise _NotLiteral("root holds the name")
