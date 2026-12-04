"""Logging entry points the customer declares harmless (the ``trusted-loggers`` input).

Go only, for now. The key proof holds every statement beside a read to a known logging
call (``log.Printf``, a ``*zap.Logger``'s ``Warn``, …) or to a call it proves does
nothing but compute. A repository's own logging wrapper (``logger.L().Warn(ctx, msg,
fields…)``, whose ``L()`` builds a wrapper whose ``Warn`` gathers trace fields) is
neither, so a wrapper that logs through it is refused.

A trusted logger is named by the import path of its package and the function that is
its entry point, joined by a dot: ``github.com/acme/app/pkg/logger.L``. The customer's
word: a call rooted at that function, and any method called on what it returns, does
nothing a flag removal could change (it only writes logs). Resolution is by the import,
never by name:

- the statement is a call whose function is ``p.F`` (the entry point called directly),
  or a chain of method calls on such a call (``p.F(…).Warn(…)``,
  ``p.F(…).With(…).Info(…)``);
- ``p`` is no local name and is bound in that file by an import of exactly the
  declared path: its alias, the package clause of a package of this checkout, or, for a
  package from outside it, the path's last element (a ``/vN`` element skipped) when no
  other import of the file could bind that name.

What the logger is handed is still judged: every argument, at every link of the chain,
must be one that runs no code of its own (:meth:`flag_cleanup.go_scope.KeyProfile.effect_free`;
a known logging field constructor such as ``zap.String`` is allowed over such values),
and a typed flag handle may not be handed bare (logging it could run its methods).
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable, Iterator
from contextvars import ContextVar

_DECLARED: ContextVar[frozenset[tuple[str, str]]] = ContextVar("trusted_loggers", default=frozenset())

#: ``<import path>.<Function>``: path elements as Go module paths spell them.
PATTERN = re.compile(r"\A[A-Za-z0-9_~-][A-Za-z0-9_.~-]*(?:/[A-Za-z0-9_.~-]+)*\.[A-Za-z_][A-Za-z0-9_]*\Z")


def split(entry: str) -> tuple[str, str]:
    """``(import path, function)`` of a validated entry."""
    path, _, name = entry.rpartition(".")
    return path, name


@contextlib.contextmanager
def declaring(entries: Iterable[str]) -> Iterator[None]:
    token = _DECLARED.set(frozenset(split(e) for e in entries))
    try:
        yield
    finally:
        _DECLARED.reset(token)


def declared() -> frozenset[tuple[str, str]]:
    return _DECLARED.get()


def last_element(path: str) -> str:
    """The name an unaliased import of an outside package binds by convention: the last
    path element, a major-version element (``/v2``) skipped."""
    parts = path.split("/")
    if len(parts) > 1 and re.fullmatch(r"v\d+", parts[-1]):
        return parts[-2]
    return parts[-1]
