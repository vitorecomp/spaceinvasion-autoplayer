"""Which purpose a page load serves, and how many pages each purpose has cost.

The test universe limits the pages a player may load, by server load, and answers too many with a
time ban. Until 2026-11-23 the bot knew how many pages it had loaded in the last minute and nothing
about what they were for. Here every page is counted under the purpose that was active when it was
loaded: the kind of the action being executed, the kind of page being read, or the API command
that started the work.

A purpose has a rank. A block names its purpose with `page_purpose`, and a block inside it takes
over only when its rank is at least as high. So the state the bot reads again after an attack counts
as the attack's cost, and the state it reads at the start of a tick counts as `state`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import threading

UNTAGGED: str = "untagged"
RANK_COMMAND: int = 0  # the API command that started the work, for example `tick_once`
RANK_PAGE_KIND: int = 1  # what is being read: `state`, `messages` or `galaxy`
RANK_ACTION: int = 2  # the kind of the action being executed, for example `attack`
_NAME_MAX: int = 48

_ACTIVE: ContextVar[tuple[int, str]] = ContextVar("page_purpose", default=(-1, UNTAGGED))


@contextmanager
def page_purpose(name: str, *, rank: int) -> Iterator[None]:
    """Count the pages loaded inside this block under `name`, unless a purpose of a higher rank is active.

    Each thread has its own active purpose, so a galaxy sweep on its own thread never takes the
    pages of a command that runs beside it.
    """
    clean = str(name or "").strip().lower()[:_NAME_MAX]
    if not clean or rank < _ACTIVE.get()[0]:
        yield
        return
    token = _ACTIVE.set((rank, clean))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current_page_purpose() -> str:
    """Return the purpose active in this thread, `untagged` when no block has named one."""
    return _ACTIVE.get()[1]


class PageLedger:
    """Pages loaded since the process started, by purpose. Safe to use from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pages: dict[str, int] = {}

    def add(self, count: int, purpose: str) -> None:
        if count <= 0:
            return
        with self._lock:
            self._pages[purpose] = self._pages.get(purpose, 0) + count

    def snapshot(self) -> dict[str, object]:
        """Return `{"total": pages, "by_purpose": {purpose: pages}}`, the largest purpose first."""
        with self._lock:
            pages = dict(self._pages)
        ordered = dict(sorted(pages.items(), key=lambda item: (-item[1], item[0])))
        return {"total": sum(pages.values()), "by_purpose": ordered}

    def reset(self) -> None:
        with self._lock:
            self._pages.clear()


PAGE_LEDGER = PageLedger()


def note_page_views(count: int = 1) -> None:
    """Add `count` page loads to the ledger under the purpose active in this thread."""
    PAGE_LEDGER.add(count, current_page_purpose())


__all__ = [
    "PAGE_LEDGER",
    "RANK_ACTION",
    "RANK_COMMAND",
    "RANK_PAGE_KIND",
    "UNTAGGED",
    "PageLedger",
    "current_page_purpose",
    "note_page_views",
    "page_purpose",
]
