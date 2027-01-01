"""The text of a checkout's files for a pass that asks about them once per changed file.

A pass that settles one changed file after another, and looks at every other file for each,
reads the checkout again every time. :class:`ReadOnce` keeps the texts, and what the pass
worked out from one, for as long as the pass holds it. The pass says which files it writes.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

from flag_cleanup import source_index

T = TypeVar("T")


class ReadOnce(Generic[T]):
    """The files of ``repo_dir`` with one suffix, and what ``read`` makes of a text."""

    def __init__(self, repo_dir: str, suffix: str, read: Callable[[str], T]) -> None:
        self.repo_dir = repo_dir
        self._suffix, self._read = suffix, read
        self._texts: dict[str, tuple[Path, str]] | None = None
        self._made: dict[str, T] = {}

    def texts(self) -> dict[str, tuple[Path, str]]:
        """Each file's path and text by its resolved path, without the unreadable ones."""
        if self._texts is None:
            self._texts = {}
            for file in source_index.files(self.repo_dir, (self._suffix,)):
                self._load(file.resolved, file.path)
        return self._texts

    def made(self, resolved: str) -> T:
        """What ``read`` makes of the file's text."""
        if resolved not in self._made:
            self._made[resolved] = self._read(self.texts()[resolved][1])
        return self._made[resolved]

    def wrote(self, path: str) -> None:
        """Read the file at ``path`` afresh: the pass has written it."""
        resolved = str(Path(path).resolve())
        self._made.pop(resolved, None)
        if self._texts is not None and resolved in self._texts:
            self._load(resolved, self._texts.pop(resolved)[0])

    def _load(self, resolved: str, path: Path) -> None:
        try:
            # Old files are not all UTF-8, and the names looked for are ASCII.
            self._texts[resolved] = (path, path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
