"""Whether a PHP checkout still reads a flag once the run has rewritten it.

The test-double pass deletes a Pennant line setting the KEPT value
(``Feature::activate('k');``) from a test it keeps: with every read folded,
nothing asks for the flag. A read the run leaves still asks
(``Feature::inactive('k')``, ``Feature::value('k')``, a feature class reading
itself through ``self::class``), and without the line it gets the default. So
when one may be left, the run starts again keeping those lines.

No shape of a read is looked for. Every mention of the flag left in the
rewritten checkout counts: its key in a string, its feature class, key constant
or enum case by any name, and any mention the cross-file judge refuses. Only
three do not: a Pennant write in test code, the key a ``Feature::define`` on
Pennant's facade names (it declares the flag; its closure still counts), and
the declaration itself. ``Feature::all()`` and a key built at run time name no
flag and are not seen. The answer errs toward "a read survives", which costs a line kept.

A string counts when the key is all of it, or a whole token of a text with no
space (``'features:k'``), or quoted inside it; a sentence naming the key does
not, nor a path holding it between dots (``'features.k.title'``). A view is
text, and counts when a quoted text with no space holds the key so. A file that
is not PHP or Blade counts when it holds the key quoted.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import cross_file_php as cp
from flag_cleanup import cross_file_php_guest as guest
from flag_cleanup import mock_stubs, residue, source_index, syntax

_STRINGS = frozenset({"string", "encapsed_string", "heredoc", "nowdoc", "shell_command_expression"})
#: Pennant calls that set or forget a value and read none.
_WRITES = frozenset({*cp._PENNANT_WRITES, "purge", "forget"})
_CALLS = frozenset(
    {"member_call_expression", "nullsafe_member_call_expression", "scoped_call_expression", "function_call_expression"}
)
_FACADE = "laravel\\pennant\\feature"
#: A key written out: nothing in it can read a flag.
_PLAIN_KEYS = frozenset({"string", "encapsed_string", "class_constant_access_expression", "member_access_expression", "name"})
_THIS_CLASS = re.compile(r"\b(?:self|static)\s*::\s*class\b|\$this\s*::\s*class\b|__CLASS__|\bget_(?:called_)?class\b", re.I)


def _writes(root: Node, data: bytes) -> tuple[list[tuple[int, int]], set[tuple[int, str]]]:
    """The key argument of each Pennant write in test code, and of each
    ``Feature::define`` anywhere: its byte span, and its ``(line, text)``."""
    spans, sites = [], set()
    sections, imports = cp._sections(root), cp._imports(root)
    for call in xk.walk(root):
        if call.type not in ("scoped_call_expression", "member_call_expression"):
            continue
        name, scope = call.child_by_field_name("name"), call
        while scope is not None and scope.type == "member_call_expression":
            scope = scope.child_by_field_name("object")
        owner = scope.child_by_field_name("scope") if scope is not None and scope.type == "scoped_call_expression" else None
        arguments = cp._arguments(call)
        if (
            name is None
            or cp._text(name) not in _WRITES
            or owner is None
            or not arguments
            or arguments[0] is None  # named or spread
        ):
            continue
        declares = (
            call.type == "scoped_call_expression"
            and cp._text(name) == "define"
            and arguments[0].type in _PLAIN_KEYS
            and not any("call" in n.type for n in xk.walk(arguments[0]))
            and cp._resolve_class(sections, imports, owner) == _FACADE
        )
        if not declares and (
            cp._text(owner).rsplit("\\", 1)[-1] != "Feature"
            or not (mock_stubs._php_test_code(call, data) or mock_stubs.php_pest_code(call, data))
        ):
            continue
        key = arguments[0]
        spans.append((key.start_byte, key.end_byte))
        sites.add((key.start_point[0] + 1, cp._text(key)))
    return spans, sites


def _spells(text: str, flag_key: str) -> bool:
    if re.search(rf"""["'`]{re.escape(flag_key)}\\?["'`]""", text[1:-1]):
        return True
    return residue._mention(flag_key).search(text) is not None and re.search(r"\s", text) is None


def _declares(node: Node, names: set[str]) -> bool:
    """Whether the string ``node`` is what a resolved declaration holds: a
    constant's or enum case's value, a feature class's name."""
    current = node.parent
    while current is not None and current.type not in ("const_element", "enum_case", "attribute", "property_element"):
        if current.type in ("compound_statement", "arguments") and current.parent is not None and current.parent.type != "attribute":
            return False
        current = current.parent
    if current is None:
        return False
    if current.type in ("const_element", "enum_case"):
        return any(c.type == "name" and cp._text(c) in names for c in current.named_children)
    owner = current.parent
    while owner is not None and owner.type != "class_declaration":
        owner = owner.parent
    name = owner.child_by_field_name("name") if owner is not None else None
    return name is not None and cp._text(name) in names


def _own_mention(root: Node, own: list[xk.KeyDeclaration], spans: list[tuple[int, int]]) -> Node | None:
    """A mention, in the file that declares it, of a declaration left there."""
    members = {d.name for d in own if d.kind != xk.FEATURE_CLASS}
    classes = {d.name for d in own if d.kind == xk.FEATURE_CLASS}
    for node in xk.walk(root):
        if any(a <= node.start_byte and node.end_byte <= b for a, b in spans):
            continue
        if node.type == "class_constant_access_expression" and cp._text(node.named_children[-1]) in members:
            return node
        if node.type == "class_declaration" and cp._text(node.child_by_field_name("name")) in classes:
            hit = next((n for n in xk.walk(node) if n.type != "comment" and not n.named_children
                        and _THIS_CLASS.search(cp._text(n.parent))), None)
            if hit is not None:
                return hit
    return None


def _in_php(path: str, source: str, flag_key: str, resolution: xk.Resolution, repo_dir: str) -> tuple[int, str] | None:
    """``(line, text)`` of the first mention left in a PHP or Blade file."""
    root = syntax._parse(source, "php")
    data = source.encode("utf-8")
    lines = source.splitlines()

    def at(line: int) -> tuple[int, str]:
        return line, lines[line - 1].strip() if line <= len(lines) else ""

    spans, sites = _writes(root, data)
    own = [d for d in resolution.declarations if d.path == path]
    names = {d.name for d in own}
    if flag_key in source:
        for node in xk.walk(root):
            if node.type in _STRINGS:
                if (
                    _spells(cp._text(node), flag_key)
                    and not any(a <= node.start_byte and node.end_byte <= b for a, b in spans)
                    and not _declares(node, names)
                ):
                    return at(node.start_point[0] + 1)
            elif node.type == "text" and node.parent is not None:
                # A Blade view: the whole of it is text to PHP's grammar.
                text = cp._text(node)
                hit = re.search(rf"""["'][^"'\s]*{residue._mention(flag_key).pattern}[^"'\s]*["']""", text)
                if hit is not None:
                    return at(node.start_point[0] + text.count("\n", 0, hit.start()) + 1)
    if not resolution.declarations:
        return None
    if own:
        found = _own_mention(root, own, spans)
        if found is not None:
            return at(found.start_point[0] + 1)
    visible = tuple(d for d in resolution.declarations if d.path != path or d.kind == xk.FEATURE_CLASS)
    reads, refused = cp.references(path, source, visible, frozenset(), repo_dir)
    for refusal in refused:
        if not (refusal.described and (refusal.line, refusal.described) in sites):
            return at(refusal.line)
    if reads:
        return at(1)
    entries = tuple(d for d in resolution.declarations if d.kind == xk.ENUM_ENTRY)
    for note in cp.enum_dynamic_uses(path, source, entries, repo_dir) if entries else ():
        return at(note.line)
    return None


def call_left(repo_dir: str, flag_key: str, resolution: xk.Resolution, accessors: tuple[str, ...]) -> str | None:
    """``path:line `text``` of the first call of an accessor with the flag's
    key left in PHP code, unless that call is a test's own, or ``None``."""
    names = {d.name for d in resolution.declarations}
    owners = {n: {cp._fqn(d) for d in resolution.declarations if d.name == n and d.owner} for n in names}
    index: list[cp._Index] = []

    def another(constant: Node, sections: list, imports: list) -> bool:
        """Whether ``Old::X`` is surely not one of the declarations named X."""
        scope, name = constant.named_children[0], cp._text(constant.named_children[-1])
        if not owners.get(name) or cp._text(scope).lower() in ("self", "static", "parent"):
            return False
        fqn = cp._resolve_class(sections, imports, scope)
        if fqn is None or fqn in owners[name]:
            return False
        if not index:
            index.append(cp.php_index(repo_dir))
        return not any(index[0].inherits(fqn, owner) for owner in owners[name])

    words = re.compile("|".join(re.escape(w) for w in sorted({flag_key, *names})))
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    for file in source_index.files(repo_dir):
        path = Path(file.path).resolve()
        if path.suffix != ".php" or not path.is_file():
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        if words.search(source) is None:
            continue
        reads, data = re.compile(mock_stubs._reads("php", accessors, source)), source.encode("utf-8")
        tree = syntax._parse(source, "php")
        sections, imports = cp._sections(tree), cp._imports(tree)
        for call in xk.walk(tree):
            if call.type not in _CALLS:
                continue
            callee = call.child_by_field_name("name") or call.child_by_field_name("function")
            key = next(iter(cp._arguments(call)), None)
            if callee is None or key is None or reads.fullmatch(cp._text(callee)) is None:
                continue
            if mock_stubs._php_test_code(call, data) or mock_stubs.php_pest_code(call, data):
                continue
            constant = key.named_children[0] if key.type == "member_access_expression" else key
            if cp._literal(key) == flag_key or (
                constant.type == "class_constant_access_expression"
                and {cp._text(n).rsplit("\\", 1)[-1] for n in constant.named_children} & names
                and not another(constant, sections, imports)
            ):
                return f"{path.relative_to(root)}:{call.start_point[0] + 1} `{' '.join(cp._text(call).split())}`"
    return None


def certain(repo_dir: str, flag_key: str, resolution: xk.Resolution) -> str | None:
    """What :func:`first` is sure to find, told before the engine runs: a
    mention the resolution refused in a file that does not spell the key. The
    engine rewrites only files that spell it and proven readers."""
    judged: dict[str, set[tuple[int, str]] | None] = {}
    for refusal in resolution.refusals:
        if refusal.path not in judged:
            judged[refusal.path] = None
            try:
                source = Path(refusal.path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if flag_key not in source:
                judged[refusal.path] = _writes(syntax._parse(source, "php"), source.encode("utf-8"))[1]
        sites = judged[refusal.path]
        if sites is not None and not refusal.harmless and not (refusal.described and (refusal.line, refusal.described) in sites):
            root = Path(source_index.checkout_root(repo_dir)).resolve()
            return f"{os.path.relpath(Path(refusal.path).resolve(), root)}:{refusal.line} `{refusal.text}`"
    return None


def first(repo_dir: str, flag_key: str, resolution: xk.Resolution) -> str | None:
    """``path:line `text``` of the first mention of the flag left anywhere in
    the checkout that is no Pennant write in test code, no definition of the
    flag and not its declaration, or ``None``."""
    root = source_index.checkout_root(repo_dir)
    words = {flag_key, *(d.name for d in resolution.declarations), *(d.owner for d in resolution.declarations if d.owner)}
    spelled = re.compile("|".join(re.escape(w) for w in sorted(words)), re.IGNORECASE)
    quoted = re.compile(rf"""["'`]{re.escape(flag_key)}["'`]""")
    for file in source_index.files(repo_dir):
        path = str(Path(file.path).resolve())
        try:
            source = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue  # deleted by this run
        except (OSError, UnicodeDecodeError):
            try:
                if spelled.search(Path(path).read_bytes().decode("latin-1")) is None:
                    continue
            except OSError:
                pass
            return f"{Path(path).relative_to(Path(root).resolve())} (not readable)"
        if spelled.search(source) is None:
            continue
        if path.endswith(".php"):
            hit = _in_php(path, source, flag_key, resolution, repo_dir)
        else:
            found = quoted.search(source)
            line = source.count("\n", 0, found.start()) + 1 if found is not None else 0
            if found is None and resolution.declarations and path.lower().endswith(guest.PHP_GUEST_EXTENSIONS["php_guest"]):
                refused = guest.references(path, source, tuple(resolution.declarations), frozenset(), repo_dir)[1]
                line = refused[0].line if refused else 0
            hit = (line, source.splitlines()[line - 1].strip()) if line else None
        if hit is not None:
            return f"{Path(path).relative_to(Path(root).resolve())}:{hit[0]} `{hit[1]}`"
    return None
