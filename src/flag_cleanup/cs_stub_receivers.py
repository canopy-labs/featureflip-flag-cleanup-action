"""Which C# receivers a test double of a configured accessor may be stubbed on.

A test pins a flag read through the repository's own accessor with a test double
of the accessor's type::

    _featureService.IsEnabled(FeatureFlagKeys.X).Returns(false);                // NSubstitute
    sutProvider.GetDependency<IFeatureService>().IsEnabled(FeatureFlagKeys.X).Returns(true);
    features.Setup(f => f.IsEnabled(FeatureFlagKeys.X)).Returns(true);          // Moq
    A.CallTo(() => features.IsEnabled(FeatureFlagKeys.X)).Returns(true);     // FakeItEasy

The stub is resolved as a double of the removed flag only when its receiver is
provably a double of the accessor: its type, read from the test file itself, is
a type the repository declares the accessor in, or one such a type lists as a
base (an interface the repository only implements, an SDK's ``IFeatureService``).
Anything else -- a receiver this cannot type, another type with a method of the
same name -- is no recognised stub, so its test stays unprovable and the flag
refuses rather than lose a test that was about something else.

The receiver's type is read from:

* ``x.GetDependency<T>()``, ``Substitute.For<T>()``, ``Mock.Of<T>()``, and a
  Moq mock's ``Mock<T>``: the type argument;
* a name (``_features``, ``this._features``, ``features``): the type its one
  declaration in the file writes (a field, property, local or parameter);
  ``var x = Substitute.For<T>()``, ``var f = A.Fake<T>()`` and
  ``var m = new Mock<T>()`` read the same; FakeItEasy's ``A.CallTo(() => f.…)``
  is typed by its captured fake ``f``.
"""

from __future__ import annotations

import re
from pathlib import Path

from flag_cleanup import source_index

_TYPE = r"(?:global::)?[A-Za-z_][\w.]*(?:<[^<>;()]*(?:<[^<>;()]*>[^<>;()]*)*>)?\??"


def _simple(spelled: str) -> str:
    spelled = spelled.strip().rstrip("?")
    spelled = re.sub(r"<.*", "", spelled, flags=re.S)
    return spelled.rsplit(".", 1)[-1].replace("global::", "")


def _type_argument(spelled: str) -> str | None:
    """``T`` of ``Name<T>``, when there is exactly one."""
    inner = re.fullmatch(r"[^<]*<\s*(.+?)\s*>\s*", spelled.strip(), re.S)
    if inner is None or "," in re.sub(r"<[^<>]*>", "", inner.group(1)):
        return None
    return _simple(inner.group(1))


def declaring_types(repo_dir: str, accessors: tuple[str, ...]) -> frozenset[str]:
    """The simple names of the types any ``.cs`` file of the checkout declares a method
    or property of one of ``accessors`` in, and of the types those list as bases.
    Empty when the checkout declares none (the accessor is a library's own)."""
    memo = source_index.run_memo("cs_stub_receivers.declaring_types")
    key = (source_index.checkout_root(repo_dir), accessors)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import wrapper_csharp
    from flag_cleanup.cross_file_keys import walk

    names = re.compile(r"\b(?:" + "|".join(re.escape(a) for a in accessors) + r")\b") if accessors else None
    found: set[str] = set()
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True) if names else ():
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not names.search(text):
            continue
        root = wrapper_csharp.parse(text)
        for node in walk(root):
            if node.type not in ("method_declaration", "property_declaration"):
                continue
            named = node.child_by_field_name("name")
            if named is None or named.text.decode("utf-8", "replace") not in accessors:
                continue
            owner = node.parent
            while owner is not None and owner.type not in (
                "class_declaration", "interface_declaration", "struct_declaration", "record_declaration"
            ):
                owner = owner.parent
            if owner is None:
                continue
            own = owner.child_by_field_name("name")
            if own is not None:
                found.add(own.text.decode("utf-8", "replace"))
            bases = next((c for c in owner.named_children if c.type == "base_list"), None)
            for base in bases.named_children if bases is not None else ():
                if base.type != "comment":
                    found.add(_simple(base.text.decode("utf-8", "replace")))
    # A type of the repository deriving from one of those (`interface
    # IAppFeatures : IFeatureService { }`) has the accessor too.
    index = _type_index(repo_dir)
    grown = True
    while grown and found:
        grown = False
        for name, entries in index.items():
            if name not in found and any(bases & found for _path, bases in entries):
                found.add(name)
                grown = True
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


_TYPE_HEAD = re.compile(
    r"\b(?:class|interface|struct|record)\s+([A-Za-z_]\w*)\s*(?:<[^<>{;]*(?:<[^<>{;]*>[^<>{;]*)*>)?"
    r"\s*(?:\([^(){;]*\))?\s*(?::\s*([^{;]+?))?\s*(?:\bwhere\b[^{;]*)?[{;]"
)


def _type_index(repo_dir: str) -> dict[str, list[tuple[str, frozenset[str]]]]:
    """Every type head in the checkout's ``.cs`` files, read off the text:
    ``name -> [(path, simple base names)]``."""
    memo = source_index.run_memo("cs_stub_receivers.type_index")
    key = source_index.checkout_root(repo_dir)
    if memo is not None and key in memo:
        return memo[key]
    index: dict[str, list[tuple[str, frozenset[str]]]] = {}
    for source in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _TYPE_HEAD.finditer(text):
            bases = frozenset(_simple(b) for b in _split_bases(match.group(2) or ""))
            index.setdefault(match.group(1), []).append((str(source.path), bases))
    if memo is not None:
        memo[key] = index
    return index


def _split_bases(text: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for ch in text:
        if ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current)
    return [p.strip() for p in parts if p.strip()]


def with_bases(source: str, repo_dir: str, depth: int = 3) -> str:
    """``source`` followed by the text of every checkout file declaring a base
    class of a type ``source`` declares, ``depth`` levels up: a test reaches a
    field its base test class declares (``protected readonly IFeatureService
    Features = Substitute.For<IFeatureService>();``). A name declared twice
    there reads as declared more than once, which types nothing."""
    index = _type_index(repo_dir)
    seen: set[str] = set()
    texts = [source]
    heads = [m.group(2) or "" for m in _TYPE_HEAD.finditer(source)]
    pending = {_simple(b) for head in heads for b in _split_bases(head)}
    for _ in range(depth):
        paths = {path for name in pending for path, _bases in index.get(name, ()) if path not in seen}
        if not paths:
            break
        pending = set()
        for path in sorted(paths):
            seen.add(path)
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            texts.append(text)
            pending |= {_simple(b) for m in _TYPE_HEAD.finditer(text) for b in _split_bases(m.group(2) or "")}
    return "\n".join(texts)


def receiver_type(statement: str, accessors: tuple[str, ...], source: str) -> str | None:
    """The simple type of the receiver a stub or verification statement reads one of
    ``accessors`` on, from the test file's own text, or None when it cannot be told."""
    names = "|".join(re.escape(a) for a in sorted(accessors, key=len, reverse=True))
    flat = re.sub(r"\s+", " ", statement)
    # Moq: `mock.Setup(f => f.IsEnabled(…))`, `mock.Verify(…)`: the mock's `Mock<T>`.
    moq = re.match(rf"\s*(?:_\s*=\s*)?(?P<mock>[\w.]+)\s*\.\s*(?:Setup|Verify)\s*\(", flat)
    if moq is not None and re.search(rf"=>\s*\w+\s*\.\s*(?:{names})\b", flat):
        declared = _declared_type(moq.group("mock"), source)
        return _type_argument(declared) if declared is not None and _simple(declared) == "Mock" else None
    # FakeItEasy: `A.CallTo(() => fake.IsEnabled(…))`: the captured fake's declared type.
    fake = re.match(rf"\s*A\s*\.\s*CallTo\s*\(\s*\(\s*\)\s*=>\s*(?:this\s*\.\s*)?([A-Za-z_]\w*)\s*\.\s*(?:{names})\s*\(", flat)
    if fake is not None:
        declared = _declared_type(fake.group(1), source)
        return _simple(declared) if declared is not None else None
    # NSubstitute: `<chain>.IsEnabled(…).Returns(…)`, `<chain>.Received(n).IsEnabled(…)`.
    call = re.search(rf"\.\s*(?:{names})\s*\(", flat)
    if call is None:
        return None
    chain = flat[: call.start()].strip()
    chain = re.sub(r"^_\s*=\s*", "", chain)
    chain = re.sub(r"\s*\.\s*(?:Received\s*\(\s*\d*\s*\)|DidNotReceive\s*\(\s*\))$", "", chain)
    generic = re.fullmatch(
        rf"(?:[\w.]+\s*\.\s*)?(?:GetDependency|For|Of|GetRequiredService|GetService)\s*<\s*({_TYPE})\s*>\s*\(\s*\)", chain
    )
    if generic is not None:
        return _simple(generic.group(1))
    name = re.fullmatch(r"(?:this\s*\.\s*)?([A-Za-z_]\w*)", chain)
    if name is None:
        return None
    declared = _declared_type(name.group(1), source)
    return _simple(declared) if declared is not None else None


def _declared_type(name: str, source: str) -> str | None:
    """The type the file's one declaration of ``name`` writes, or None (none, more than
    one that disagree, or one this cannot read)."""
    spelled = re.escape(name)
    kinds: set[str] = set()
    for match in re.finditer(rf"(?<![\w.])({_TYPE})\s+{spelled}\s*(?=[;=,){{]|$)", source, re.M):
        written = match.group(1)
        if written in ("return", "new", "var", "await", "is", "as", "in", "out", "ref", "else", "case", "using"):
            continue
        kinds.add(written)
    for match in re.finditer(
        rf"\bvar\s+{spelled}\s*=\s*(?:new\s+({_TYPE})\s*\(|(?:Substitute\s*\.\s*For|Mock\s*\.\s*Of|A\s*\.\s*Fake"
        rf"|[\w.]+\s*\.\s*GetRequiredService|[\w.]+\s*\.\s*GetService)\s*<\s*({_TYPE})\s*>\s*\()",
        source,
    ):
        kinds.add(match.group(1) or match.group(2))
    spellings = {re.sub(r"\s+", "", k) for k in kinds}
    if len({_simple(k) + "|" + str(_type_argument(k)) for k in spellings}) != 1:
        return None
    return sorted(spellings)[0]
