"""Getters the customer declares an outside source (the ``trusted-sources`` input).

TypeScript and JavaScript, for the ``flag-maps`` write check. A key read from the
browser's storage (``localStorage.getItem``), the URL or the environment is an
override a person sets by hand: once the flag is gone, an override naming it sets a
key nothing reads. A repository's own storage wrapper (``store.get(key)``, which
falls back to an in-memory map) reads the same storage, but nothing in the program
proves it, so a write keyed by its result is refused.

A trusted source is named as the receiver and the method, joined by a dot
(``store.get``, ``app.storage.read``). The customer's word: a call of that method on
that receiver returns text a person set outside the program, and never a key the
program chose. The call counts only where the receiver's first name is bound in that
file by an import, never by a local declaration or a parameter of the same name.
What the call is handed is not judged: it names the storage slot, not the key.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable, Iterator
from contextvars import ContextVar

_DECLARED: ContextVar[frozenset[tuple[str, str]]] = ContextVar("trusted_sources", default=frozenset())

#: ``<receiver>.<method>``: identifiers joined by dots, two at least.
PATTERN = re.compile(r"\A[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+\Z")


def split(entry: str) -> tuple[str, str]:
    """``(receiver, method)`` of a validated entry."""
    receiver, _, method = entry.rpartition(".")
    return receiver, method


@contextlib.contextmanager
def declaring(entries: Iterable[str]) -> Iterator[None]:
    token = _DECLARED.set(frozenset(split(e) for e in entries))
    try:
        yield
    finally:
        _DECLARED.reset(token)


def declared() -> frozenset[tuple[str, str]]:
    return _DECLARED.get()
