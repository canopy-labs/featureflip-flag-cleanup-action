"""Deleting what a C# doc comment says about code the run removes.

A ``<see cref="X"/>``, ``<seealso cref="X"/>`` or ``<paramref name="x"/>``
naming a type, member or parameter that goes would dangle (CS1574/CS1734
under ``-warnaserror`` with documentation on), and a plain-text ``X`` would
describe code that no longer exists. The reference is never edited inside
its sentence, which would leave broken prose: the SENTENCE holding it goes,
from the previous sentence end (or block tag) to its own end, across lines.
A line left with no word goes; a ``///`` doc comment left with no word at
all goes whole, and so does one whose tags the deletion would unbalance.

Only ``///`` lines are edited: a reference in any other comment (a trailing
``//``, a ``/* */`` or ``/** */``, which may share a line with code) is
refused (:func:`refusal`, :class:`Refused`). So is deleting a whole doc
comment from a declaration the compiler would then report as undocumented
(CS1591): one visible outside its assembly, in a project that generates
documentation and does not suppress the warning (:func:`missing_doc`).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

_WORD = re.compile(r"[^\W_]")
_TAG = re.compile(rb"<[^<>]*>")
_DOC = re.compile(rb"^([ \t]*///)")
#: Tags that start or end a block of prose: a sentence never runs across one.
_BLOCK = re.compile(
    rb"</?(?:summary|remarks|returns|value|para|param|typeparam|exception|example|code|list|item|description|term|listheader|br)\b[^<>]*>",
    re.IGNORECASE,
)
_END = re.compile(rb"[.!?]")
#: A word before a period that does not end its sentence.
_ABBREVIATION = re.compile(rb"(?i)(?:^|[^\w])(?:e\.g|i\.e|etc|vs|cf|approx|incl)$")
#: An inline element: a period inside it (`<c>Foo.</c>`) ends nothing.
_INLINE = re.compile(rb"<(c|b|i|em|strong|u|tt|see|seealso|paramref|typeparamref)\b[^<>]*(?<!/)>.*?</\1\s*>", re.DOTALL)


class Refused(ValueError):
    """A doc reference this does not delete; ``str(error)`` says why."""


_SHELL = re.compile(rb"<(summary|remarks|para|returns|value)>\s*</\1>", re.IGNORECASE)


def _words(text: bytes) -> bool:
    """Whether ``text`` holds a word outside XML tags."""
    return _WORD.search(_TAG.sub(b" ", text).decode("utf-8", "replace")) is not None


def _lines(data: bytes) -> list[tuple[int, int]]:
    """``(start, end)`` of each line, its newline included."""
    spans, start = [], 0
    for match in re.finditer(rb"\n", data):
        spans.append((start, match.end()))
        start = match.end()
    if start < len(data):
        spans.append((start, len(data)))
    return spans


def _balance(text: bytes) -> list[bytes]:
    """The tags ``text`` leaves open or closes without opening, by name."""
    stack: list[bytes] = []
    stray: list[bytes] = []
    for tag in re.finditer(rb"<(/?)([A-Za-z]\w*)[^<>]*?(/?)>", text):
        closing, name, self_closing = tag.group(1), tag.group(2).lower(), tag.group(3)
        if self_closing:
            continue
        if not closing:
            stack.append(name)
        elif stack and stack[-1] == name:
            stack.pop()
        else:
            stray.append(name)
    return stack + stray


def _ends(text: bytes) -> list[int]:
    """Where each sentence of ``text`` ends: after a ``.``, ``!`` or ``?``
    followed by a space, the end or a block tag, outside an inline element
    and not closing an abbreviation (``e.g.``)."""
    inline = [m.span() for m in _INLINE.finditer(text)]
    ends = []
    for match in _END.finditer(text):
        at = match.end()
        following = text[at : at + 1]
        if following and not following.isspace() and not (following == b"<" and _BLOCK.match(text, at)):
            continue
        if any(s < match.start() < e for s, e in inline):
            continue
        if match.group(0) == b"." and _ABBREVIATION.search(text, 0, match.start()):
            continue
        ends.append(at)
    return ends


def _sentence(text: bytes, start: int, end: int) -> tuple[int, int]:
    """The span of the sentence of ``text`` holding ``[start, end)``: from
    after the previous sentence end or block tag to its own end (its
    terminator included, or up to the next block tag)."""
    ends = _ends(text)
    before = max([e for e in ends if e <= start], default=0)
    for match in _BLOCK.finditer(text, 0, start):
        before = max(before, match.end())
    after = next((e for e in ends if e >= end), len(text))
    tag = _BLOCK.search(text, end)
    if tag is not None and tag.start() < after:
        after = tag.start()
    return before, after


def delete(data: bytes, start: int, end: int) -> bytes:
    """``data`` without the sentence of its ``///`` doc comment that holds
    the bytes ``[start, end)``, as the module docstring says. Outside a
    ``///`` comment the line holding them goes."""
    lines = _lines(data)
    index = next(i for i, (s, e) in enumerate(lines) if s <= start < e)
    doc = lambda i: _DOC.match(data[lines[i][0] : lines[i][1]]) is not None  # noqa: E731
    if not doc(index):  # a `///` line is comment to its end; any other may hold code
        raise Refused("a doc reference in a comment that is not `///`: only `///` lines are edited")
    first = last = index
    while first > 0 and doc(first - 1):
        first -= 1
    while last + 1 < len(lines) and doc(last + 1):
        last += 1
    block = lines[first : last + 1]
    before, after = data[: block[0][0]], data[block[-1][1] :]
    ending = b"\r\n" if data[block[0][0] : block[0][1]].endswith(b"\r\n") else b"\n"
    # The comment's text without its `///` prefixes, one line per line.
    prefixes = [_DOC.match(data[s:e]).group(1) for s, e in block]
    bodies = [data[s + len(p) : e].rstrip(b"\r\n") for (s, e), p in zip(block, prefixes)]
    offsets = [sum(len(b) + 1 for b in bodies[:n]) for n in range(len(bodies))]
    text = b"\n".join(bodies)

    def position(at: int) -> int:
        n = next(n for n, (s, e) in enumerate(block) if s <= at < e)
        return offsets[n] + max(0, at - block[n][0] - len(prefixes[n]))

    begin, finish = _sentence(text, position(start), position(end - 1) + 1)
    while begin < finish and text[begin : begin + 1] in b" \t\n":
        begin += 1  # the sentence starts at its first word, not the space before it
    kept = text[:begin] + text[finish:].lstrip(b" \t")
    kept = re.sub(rb"(?<=[^\s])[ \t]+(</)", rb"\1", kept)  # `job. </summary>`
    if not _words(kept) or _balance(kept) != _balance(text):
        return before + after
    # The lines: those the sentence spanned are one now, the line it was on.
    at = kept.count(b"\n", 0, begin)
    spanned = text.count(b"\n", begin, finish)
    out = kept.split(b"\n")
    owners = [n if n <= at else n + spanned for n in range(len(out))]
    if at + 1 < len(out) and out[at].strip() and not re.search(rb"[.!?:;>]\s*$", out[at]) and not out[at + 1].lstrip().startswith(b"<"):
        # A fragment of the next sentence (`The`) runs on into its line.
        out[at : at + 2] = [out[at].rstrip() + b" " + out[at + 1].lstrip()]
        del owners[at + 1]
    if not out[at].strip():
        del out[at], owners[at]
    hollow = _SHELL.sub(b"", b"\n".join(out))
    if _SHELL.search(text) is None and hollow != b"\n".join(out):
        # An emptied `<summary></summary>` goes with what it held.
        out = [line for line in hollow.split(b"\n") if line.strip()]
        owners = [0] * len(out)
    return before + b"".join(prefixes[o] + line.rstrip() + ending for o, line in zip(owners, out)) + after


def delete_all(data: bytes, tag: bytes, count: int) -> bytes | None:
    """``data`` with the sentence of each of the ``count`` occurrences of
    ``tag`` deleted (one sentence may hold several); ``None`` when it occurs
    any other number of times."""
    if data.count(tag) != count:
        return None
    return delete_tags(data, [tag])


def delete_tags(data: bytes, tags: list[bytes]) -> bytes:
    """``data`` with the sentence of every occurrence of each of ``tags``
    deleted."""
    for tag in tags:
        while (at := data.find(tag)) >= 0:
            data = delete(data, at, at + len(tag))
    return data


def refusal(data: bytes, at: int, tags: list[bytes], path: str, repo_dir: str) -> str | None:
    """Why the doc reference at byte ``at`` of ``path`` (its bytes ``data``)
    is not deleted when ``tags`` go from its comment: it is not on a ``///``
    line, or the comment would go whole from a declaration CS1591 would then
    report (:func:`missing_doc`). ``None`` when it may go."""
    lines = _lines(data)
    found = next(((s, e) for s, e in lines if s <= at < e), None)
    if found is None or not _DOC.match(data[found[0] : found[1]]):
        return "a doc reference in a comment that is not `///`: only `///` lines are edited"
    first = last = lines.index(found)
    while first > 0 and _DOC.match(data[lines[first - 1][0] : lines[first - 1][1]]):
        first -= 1
    while last + 1 < len(lines) and _DOC.match(data[lines[last + 1][0] : lines[last + 1][1]]):
        last += 1
    start, end = lines[first][0], lines[last][1]
    try:
        left = delete_tags(data[start:end], [t for t in tags if t in data[start:end]])
    except Refused as error:
        return str(error)
    return None if left.strip() else missing_doc(data, end, path, repo_dir)


def missing_doc(data: bytes, at: int, path: str, repo_dir: str) -> str | None:
    """Why deleting the whole doc comment ending at byte ``at`` of ``path``
    may fail the build with CS1591 (a visible declaration left without
    documentation): the declaration after it is visible outside its
    assembly (:func:`_visible`), and a project compiling the file generates
    documentation without suppressing the warning (:func:`_documented`).
    ``None`` when either is proven not to hold."""
    from flag_cleanup import syntax

    offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    root = syntax._parse(data[offset:].decode("utf-8", "replace"), "csharp")
    declaration = _declaration_at(root, at - offset, data[offset:])
    if declaration is not None and not _visible(declaration):
        return None
    if _suppressed_in_source(data[:at]):
        return None
    if not _documented(path, repo_dir):
        return None
    what = "a declaration this cannot tell" if declaration is None else "a declaration visible outside its assembly"
    return (
        f"deleting the whole doc comment of {what} would fail CS1591 (missing XML comment): "
        "its project generates documentation and does not suppress the warning"
    )


def _declaration_at(root, at: int, data: bytes):
    """The declaration starting at the first token at or after byte ``at``."""
    while at < len(data) and data[at : at + 1].isspace():
        at += 1
    best = None
    stack = [root]
    while stack:
        node = stack.pop()
        if node.start_byte == at and node.type in _DECLARATIONS:
            if best is None or node.end_byte > best.end_byte:
                best = node
        if node.start_byte <= at < node.end_byte:
            stack.extend(node.children)
    return best


#: The declarations whose modifiers and defaults decide visibility.
_DECLARATIONS = frozenset(
    {
        "class_declaration", "struct_declaration", "interface_declaration", "enum_declaration", "record_declaration",
        "record_struct_declaration", "delegate_declaration", "method_declaration", "constructor_declaration",
        "destructor_declaration", "property_declaration", "indexer_declaration", "event_declaration",
        "event_field_declaration", "field_declaration", "operator_declaration", "conversion_operator_declaration",
        "enum_member_declaration",
    }
)


def _visible(node) -> bool:
    """Whether a declaration may be visible outside its assembly: unless it,
    or a type enclosing it, is proven private, internal or file-local
    (``private protected`` included), by its modifiers or C#'s defaults."""
    current = node
    while current is not None:
        if current.type in _DECLARATIONS:
            words = {c.text.decode() for c in current.children if c.type == "modifier"}
            if words & {"private", "file"} or ("internal" in words and "protected" not in words):
                return False
            if not words & {"public", "protected", "internal"}:
                owner = current.parent
                while owner is not None and owner.type not in _DECLARATIONS:
                    owner = owner.parent
                explicit = any(c.type == "explicit_interface_specifier" for c in current.children)
                if current.type in ("enum_member_declaration", "destructor_declaration") or explicit or (
                    owner is not None and owner.type == "interface_declaration"
                ):
                    pass  # as visible as what holds it
                else:
                    return False  # a type's member is private, a top-level type internal
        current = current.parent
    return True


def _suppressed_in_source(before: bytes) -> bool:
    """Whether a ``#pragma warning disable`` of CS1591 (or of everything) is
    in force at the end of ``before``."""
    state = False
    for match in re.finditer(rb"(?m)^[ \t]*#[ \t]*pragma[ \t]+warning[ \t]+(disable|restore)\b([^\r\n]*)", before):
        codes = re.sub(rb"//.*", b"", match.group(2)).strip()
        if not codes or re.search(rb"(?i)\b(?:CS)?1591\b", codes):
            state = match.group(1) == b"disable"
    return state


def _documented(path: str, repo_dir: str) -> bool:
    """Whether a project compiling ``path`` may generate documentation and
    report CS1591. Conservative by construction:

    * it generates when ANY ``GenerateDocumentationFile`` that is not
      ``false``, or any ``DocumentationFile``, appears in its ``.csproj`` or
      a ``Directory.Build`` file anywhere above it, whatever its condition;
    * it suppresses only when an ``.editorconfig`` does, or when every
      ``NoWarn`` assignment can be followed in evaluation order (the
      ``Directory.Build.props`` chain, the project, the
      ``Directory.Build.targets`` chain, :func:`_no_warn_1591`) and 1591 is
      still in it at the end;
    * an ``<Import>`` of anything but the next ``Directory.Build`` file up,
      an ``<Sdk>`` element, a ``Directory.Build.rsp``, an unreadable file or
      a link graph that cannot be read counts as generating, unsuppressed.
    """
    from flag_cleanup import csharp_family, source_index
    from flag_cleanup import cross_file_csharp as xcs

    projects = xcs._project_dirs(repo_dir)
    holders = csharp_family._enclosing(path, projects, repo_dir)
    if csharp_family.project_graph(repo_dir) is None:
        return True  # a file another project links in cannot be ruled out
    if not holders:
        return False
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    editorconfig = _editorconfig_suppresses(Path(path), root)
    for project in holders:
        project = project.resolve()
        above = [project, *(p for p in project.parents if root in (p, *p.parents))]
        if any((d / "Directory.Build.rsp").is_file() for d in above):
            return True  # command-line properties this does not read
        csprojs = sorted(project.glob("*.csproj"))
        chain = csprojs + [d / n for d in above for n in ("Directory.Build.props", "Directory.Build.targets")]
        texts: dict[Path, str] = {}
        for file in chain:
            if not file.is_file():
                continue
            try:
                texts[file] = file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                return True
        if not any(_generates(text) for text in texts.values()):
            continue
        if editorconfig:
            continue
        if len(csprojs) != 1 or _no_warn_1591(csprojs[0], root, texts) is not True:
            return True
    return False


def _chain_import(project: str) -> str | None:
    """The ``Directory.Build`` file name an ``<Import Project="…">`` names as
    the next one up (a bare name or MSBuild's ``GetPathOfFileAbove``), or
    ``None`` for any other import."""
    for name in ("Directory.Build.props", "Directory.Build.targets"):
        if Path(project.strip()).name == name or (
            "GetPathOfFileAbove" in project and re.search(rf"['\"]{re.escape(name)}['\"]", project)
        ):
            return name
    return None


def _generates(text: str) -> bool:
    """Whether a project file may turn documentation on: any
    ``GenerateDocumentationFile`` not literally ``false`` or any
    ``DocumentationFile``, whatever its condition, or an ``<Import>`` of
    anything but the ``Directory.Build`` chain or an ``<Sdk>`` element, which
    may set either."""
    if re.search(r"(?i)<Sdk\b", text):
        return True
    for project in re.findall(r"(?is)<Import\b[^>]*?\bProject\s*=\s*\"([^\"]*)\"|<Import\b[^>]*?\bProject\s*=\s*'([^']*)'", text):
        if _chain_import(project[0] or project[1]) is None:
            return True
    if re.search(r"(?i)<Import\b(?![^>]*\bProject\s*=)", text):
        return True
    for value in re.findall(r"(?is)<GenerateDocumentationFile\b[^>]*?(?:/>|>(.*?)</GenerateDocumentationFile\s*>)", text):
        if value.strip().lower() != "false":
            return True
    return re.search(r"(?i)<DocumentationFile\b", text) is not None


def _next_up(directory: Path, name: str, root: Path) -> Path | None:
    """The ``name`` file MSBuild finds from ``directory`` up to ``root``."""
    for current in (directory, *directory.parents):
        if (current / name).is_file():
            return current / name
        if current == root:
            return None
    return None


def _no_warn_1591(csproj: Path, root: Path, texts: dict[Path, str]) -> bool | None:
    """Whether 1591 is in ``NoWarn`` once ``csproj`` is evaluated: the
    nearest ``Directory.Build.props`` (and what it imports of the chain
    above), the project, then the nearest ``Directory.Build.targets``, each
    element in document order. An unconditional assignment keeping
    ``$(NoWarn)`` adds to it, one without replaces it; a conditional one
    that drops ``$(NoWarn)`` and 1591 may clear it, and a conditional
    addition of 1591 is not credited. ``None`` when the order cannot be
    followed (another import, an unreadable or malformed file)."""
    state = [False]

    def walk(element, file: Path, conditioned: bool, seen: frozenset[Path]) -> bool:
        tag = str(element.tag).rsplit("}", 1)[-1]
        conditioned = conditioned or bool(element.get("Condition"))
        if tag in ("Import", "Sdk"):
            name = _chain_import(element.get("Project") or "") if tag == "Import" else None
            if name is not None:
                above = _next_up(file.parent.parent, name, root) if file.parent != root else None
                if above is None:
                    return True  # nothing further up: imports nothing
                return evaluate(above, seen)
            return False
        if tag == "NoWarn":
            value = element.text or ""
            keeps = re.search(r"(?i)\$\(\s*NoWarn\s*\)", value) is not None
            listed = re.search(r"(?i)(?:^|[;,\s])(?:CS)?1591(?:$|[;,\s])", value) is not None
            if not conditioned:
                state[0] = (state[0] and keeps) or listed
            elif not keeps and not listed:
                state[0] = False
            return True
        return all(walk(child, file, conditioned, seen) for child in element)

    def evaluate(file: Path, seen: frozenset[Path]) -> bool:
        if file in seen:
            return False
        text = texts.get(file)
        if text is None:
            try:
                text = file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                return False
        try:
            project = ET.fromstring(text)
        except ET.ParseError:
            return False
        return walk(project, file, False, seen | {file})

    for file in (
        _next_up(csproj.parent, "Directory.Build.props", root), csproj,
        _next_up(csproj.parent, "Directory.Build.targets", root),
    ):
        if file is not None and not evaluate(file, frozenset()):
            return None
    return state[0]


def _editorconfig_suppresses(path: Path, root: Path) -> bool:
    """Whether the ``.editorconfig`` files above ``path`` set CS1591's
    severity to ``none``, ``silent`` or ``suggestion`` in a section for
    every ``.cs`` file (``[*]``, ``[*.cs]``, ``[*.{…,cs,…}]``): the nearest
    setting wins, and a ``root = true`` file ends the search."""
    section = re.compile(r"^\[(?:\*\*?|\*\*?\.cs|\*\*?\.\{[^}]*\bcs\b[^}]*\}|\*\*/\*\.cs)\]$")
    for directory in path.resolve().parents:
        config = directory / ".editorconfig"
        if config.is_file():
            try:
                text = config.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                return False
            found = None
            applies = False
            is_root = False
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line[0] in "#;":
                    continue
                if line.startswith("["):
                    applies = bool(section.match(line))
                    continue
                key, _, value = (part.strip().lower() for part in line.partition("="))
                if key == "root" and found is None and not applies:
                    is_root = value == "true"
                if key == "dotnet_diagnostic.cs1591.severity":
                    # A section for only some files may set it back: not proven.
                    found = value if applies else "unknown"
            if found is not None:
                return found in ("none", "silent", "suggestion")
            if is_root:
                return False
        if directory == root:
            return False
    return False
