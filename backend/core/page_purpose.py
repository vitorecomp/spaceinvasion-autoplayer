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

from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
import math
import re
import threading
import time

UNTAGGED: str = "untagged"
RANK_COMMAND: int = 0  # the API command that started the work, for example `tick_once`
RANK_PAGE_KIND: int = 1  # what is being read: `state`, `messages` or `galaxy`
RANK_ACTION: int = 2  # the kind of the action being executed, for example `attack`
_NAME_MAX: int = 48
_REQ_PAGE_MAX: int = 96

_ACTIVE: ContextVar[tuple[int, str]] = ContextVar("page_purpose", default=(-1, UNTAGGED))
_COMMAND_KIND: ContextVar[str] = ContextVar("command_kind", default="")
_REQUESTED_PAGE: ContextVar[str] = ContextVar("requested_page", default="")
_SID_STRIP_RE = re.compile(r"([?&])sid=[^&\s\"'<>]+", re.IGNORECASE)
_ACTION_PARAM_RE = re.compile(r"(?:^|[?&])action=([A-Za-z0-9_.-]+)")


def _clean_requested_page(raw: object) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    match = _ACTION_PARAM_RE.search(txt)
    if match and ("?" in txt or "indexinternal" in txt.lower()):
        txt = match.group(1)
    else:
        txt = _SID_STRIP_RE.sub(r"\1sid=REDACTED", txt)
    return txt[:_REQ_PAGE_MAX]


def current_command_kind() -> str:
    """Return the active top-level command or worker kind for gate diagnostics."""
    return _COMMAND_KIND.get()


def current_requested_page() -> str:
    """Return the most recently requested menu action or page in this thread context."""
    return _REQUESTED_PAGE.get()


def note_requested_page(page: object, *, overwrite: bool = True) -> None:
    """Record the menu action or page currently being requested before a browser fetch/guard."""
    clean = _clean_requested_page(page)
    if not clean:
        return
    cur = _REQUESTED_PAGE.get()
    if cur and not overwrite:
        return
    if cur and cur != clean and (cur.startswith(f"{clean}(") or cur.startswith(f"{clean}:")):
        return
    _REQUESTED_PAGE.set(clean)


@contextmanager
def command_context(name: str, *, overwrite: bool = True) -> Iterator[None]:
    """Bind top-level `command_kind` and reset `requested_page` across this block."""
    clean = str(name or "").strip().lower()[:_NAME_MAX]
    if not clean:
        yield
        return
    if _COMMAND_KIND.get() and not overwrite:
        yield
        return
    tok_cmd = _COMMAND_KIND.set(clean)
    tok_page = _REQUESTED_PAGE.set("")
    with page_purpose(clean, rank=RANK_COMMAND):
        try:
            yield
        finally:
            _REQUESTED_PAGE.reset(tok_page)
            _COMMAND_KIND.reset(tok_cmd)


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
    tok_cmd = _COMMAND_KIND.set(clean) if rank <= RANK_COMMAND and not _COMMAND_KIND.get() else None
    tok_page = _REQUESTED_PAGE.set("") if tok_cmd is not None else None
    try:
        yield
    finally:
        if tok_page is not None:
            _REQUESTED_PAGE.reset(tok_page)
        if tok_cmd is not None:
            _COMMAND_KIND.reset(tok_cmd)
        _ACTIVE.reset(token)


def current_page_purpose() -> str:
    """Return the purpose active in this thread, `untagged` when no block has named one."""
    return _ACTIVE.get()[1]


class _RollingTsWindow:
    """Thread-safe externally locked rolling wall-clock timestamp window."""

    def __init__(self, window_seconds: float, *, max_items: int = 2000) -> None:
        self._window = float(window_seconds)
        self._max_items = int(max_items)
        self._items: deque[float] = deque()

    def clear(self) -> None:
        self._items.clear()

    def prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._items and self._items[0] <= cutoff:
            self._items.popleft()

    def add(self, now: float) -> None:
        self.prune(now)
        self._items.append(now)
        if len(self._items) > self._max_items:
            self._items.popleft()

    def count_since(self, since_ts: float, now: float) -> int:
        lo = max(float(since_ts), now - self._window)
        self.prune(now)
        return sum(1 for ts in self._items if lo <= ts <= now + 1.0)

    def export(self, now: float) -> list[float]:
        self.prune(now)
        return [round(float(ts), 3) for ts in self._items if ts <= now + 1.0]

    def seed(self, timestamps: Sequence[object], now: float) -> None:
        cutoff = now - self._window
        loaded: list[float] = []
        for raw in timestamps:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            val = float(raw)
            if math.isfinite(val) and cutoff < val <= now + 5.0:
                loaded.append(val)
        if not loaded:
            return
        self.prune(now)
        merged = sorted((*loaded, *self._items))
        self._items = deque(merged[-self._max_items :])


class PageLedger:
    """Pages loaded since the process started, by purpose. Safe to use from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pages: dict[str, int] = {}
        self._galaxy_views: int = 0
        self._galaxy_views_by_purpose: dict[str, int] = {}
        self._fleet_views: int = 0
        self._fleet_views_by_purpose: dict[str, int] = {}
        self._spy_fleet_opens = _RollingTsWindow(3600.0)
        self._targeted_spacia_views = _RollingTsWindow(86400.0)
        self._targeted_spacia_views_total: int = 0

    def add_spy_fleet_open(self, ts: float | None = None) -> None:
        eff = float(ts) if ts is not None else time.time()
        if math.isfinite(eff) and eff > 0.0:
            with self._lock:
                self._spy_fleet_opens.add(eff)

    def spy_fleet_opens_since(self, since_ts: float, *, now_ts: float | None = None) -> int:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            return self._spy_fleet_opens.count_since(since_ts, eff_now)

    def export_spy_fleet_opens(self, *, now_ts: float | None = None) -> list[float]:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            return self._spy_fleet_opens.export(eff_now)

    def seed_spy_fleet_opens(self, timestamps: Sequence[object], *, now_ts: float | None = None) -> None:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            self._spy_fleet_opens.seed(timestamps, eff_now)

    def add_targeted_spacia_view(self, ts: float | None = None) -> None:
        eff = float(ts) if ts is not None else time.time()
        if math.isfinite(eff) and eff > 0.0:
            with self._lock:
                self._targeted_spacia_views.add(eff)
                self._targeted_spacia_views_total += 1

    def targeted_spacia_views_total(self) -> int:
        with self._lock:
            return int(self._targeted_spacia_views_total)

    def targeted_spacia_views_since(self, since_ts: float, *, now_ts: float | None = None) -> int:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            return self._targeted_spacia_views.count_since(since_ts, eff_now)

    def export_targeted_spacia_views(self, *, now_ts: float | None = None) -> list[float]:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            return self._targeted_spacia_views.export(eff_now)

    def seed_targeted_spacia_views(self, timestamps: Sequence[object], *, now_ts: float | None = None) -> None:
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._lock:
            self._targeted_spacia_views.seed(timestamps, eff_now)

    def add(self, count: int, purpose: str) -> None:
        if count <= 0:
            return
        with self._lock:
            self._pages[purpose] = self._pages.get(purpose, 0) + count

    def add_galaxy_views(self, count: int = 1, purpose: str | None = None, *, ts: float | None = None) -> None:
        if count <= 0:
            return
        key = str(purpose or current_page_purpose() or UNTAGGED).strip().lower()[:_NAME_MAX] or UNTAGGED
        eff_ts = float(ts) if ts is not None else time.time()
        with self._lock:
            self._galaxy_views += count
            self._galaxy_views_by_purpose[key] = self._galaxy_views_by_purpose.get(key, 0) + count
            if key == "targeted_spacia" and math.isfinite(eff_ts) and eff_ts > 0.0:
                for _ in range(int(count)):
                    self._targeted_spacia_views.add(eff_ts)
                    self._targeted_spacia_views_total += 1

    def galaxy_views_total(self) -> int:
        with self._lock:
            return int(self._galaxy_views)

    def galaxy_views_snapshot(self) -> dict[str, object]:
        """Return `{"total": hits, "by_purpose": {purpose: hits}}` sorted largest first."""
        with self._lock:
            total = int(self._galaxy_views)
            by_p = dict(self._galaxy_views_by_purpose)
        ordered = dict(sorted(by_p.items(), key=lambda item: (-item[1], item[0])))
        return {"total": total, "by_purpose": ordered}

    def add_fleet_views(self, count: int = 1, purpose: str | None = None) -> None:
        if count <= 0:
            return
        key = str(purpose or current_page_purpose() or UNTAGGED).strip().lower()[:_NAME_MAX] or UNTAGGED
        with self._lock:
            self._fleet_views += count
            self._fleet_views_by_purpose[key] = self._fleet_views_by_purpose.get(key, 0) + count

    def fleet_views_total(self) -> int:
        with self._lock:
            return int(self._fleet_views)

    def fleet_views_snapshot(self) -> dict[str, object]:
        """Return `{"total": loads, "by_purpose": {purpose: loads}}` sorted largest first."""
        with self._lock:
            total = int(self._fleet_views)
            by_p = dict(self._fleet_views_by_purpose)
        ordered = dict(sorted(by_p.items(), key=lambda item: (-item[1], item[0])))
        return {"total": total, "by_purpose": ordered}

    def snapshot(self) -> dict[str, object]:
        """Return `{"total": pages, "by_purpose": {purpose: pages}}`, the largest purpose first."""
        with self._lock:
            pages = dict(self._pages)
        ordered = dict(sorted(pages.items(), key=lambda item: (-item[1], item[0])))
        return {"total": sum(pages.values()), "by_purpose": ordered}

    def reset(self) -> None:
        with self._lock:
            self._pages.clear()
            self._galaxy_views = 0
            self._galaxy_views_by_purpose.clear()
            self._fleet_views = 0
            self._fleet_views_by_purpose.clear()
            self._spy_fleet_opens.clear()
            self._targeted_spacia_views.clear()
            self._targeted_spacia_views_total = 0


PAGE_LEDGER = PageLedger()


def note_page_views(count: int = 1, *, now_wall: float | None = None) -> None:
    """Add `count` page loads to the ledger under the purpose active in this thread."""
    purpose = current_page_purpose()
    PAGE_LEDGER.add(count, purpose)
    req_low = current_requested_page().strip().lower()
    if count > 0 and req_low.startswith("internalfleet"):
        PAGE_LEDGER.add_fleet_views(count, purpose=purpose)
        if purpose == "spy":
            PAGE_LEDGER.add_spy_fleet_open(now_wall)


def note_spy_fleet_open(*, ts: float | None = None) -> None:
    """Record one `internalFleet` page open triggered during a `SPY` action."""
    PAGE_LEDGER.add_spy_fleet_open(ts)


def spy_fleet_opens_since(since_ts: float, *, now_ts: float | None = None) -> int:
    """Return recorded `SPY` `internalFleet` opens in `[since_ts, now_ts]` (capped at 60m)."""
    return PAGE_LEDGER.spy_fleet_opens_since(since_ts, now_ts=now_ts)


def export_spy_fleet_opens(*, now_ts: float | None = None) -> list[float]:
    """Return persisted rolling 60m timestamps of `SPY` `internalFleet` opens."""
    return PAGE_LEDGER.export_spy_fleet_opens(now_ts=now_ts)


def seed_spy_fleet_opens(timestamps: Sequence[object], *, now_ts: float | None = None) -> None:
    """Restore persisted rolling 60m timestamps of `SPY` `internalFleet` opens across boot."""
    PAGE_LEDGER.seed_spy_fleet_opens(timestamps, now_ts=now_ts)


def note_targeted_spacia_view(*, ts: float | None = None) -> None:
    """Record one `internalGalaxy` page open triggered by targeted Spacia refresh."""
    PAGE_LEDGER.add_targeted_spacia_view(ts)


def targeted_spacia_views_since(since_ts: float, *, now_ts: float | None = None) -> int:
    """Return recorded targeted Spacia galaxy opens in `[since_ts, now_ts]` (capped at 24h)."""
    return PAGE_LEDGER.targeted_spacia_views_since(since_ts, now_ts=now_ts)


def targeted_spacia_views_total() -> int:
    """Return monotonic count of targeted Spacia views emitted in this process since startup/reset."""
    return PAGE_LEDGER.targeted_spacia_views_total()


def export_targeted_spacia_views(*, now_ts: float | None = None) -> list[float]:
    """Return persisted rolling 24h timestamps of targeted Spacia galaxy opens."""
    return PAGE_LEDGER.export_targeted_spacia_views(now_ts=now_ts)


def seed_targeted_spacia_views(timestamps: Sequence[object], *, now_ts: float | None = None) -> None:
    """Restore persisted rolling 24h timestamps of targeted Spacia galaxy opens across boot."""
    PAGE_LEDGER.seed_targeted_spacia_views(timestamps, now_ts=now_ts)


def note_galaxy_views(count: int = 1, *, kind: str | None = None) -> None:
    """Add `count` `action=internalGalaxy` hits under `kind` (defaults to current page purpose)."""
    PAGE_LEDGER.add_galaxy_views(count, purpose=kind)


def total_galaxy_views() -> int:
    """Return total `action=internalGalaxy` hits observed in this process since startup/reset."""
    return PAGE_LEDGER.galaxy_views_total()


def galaxy_views_snapshot() -> dict[str, object]:
    """Return total and per-purpose `action=internalGalaxy` hits observed in this process."""
    return PAGE_LEDGER.galaxy_views_snapshot()


def note_fleet_views(count: int = 1, *, kind: str | None = None) -> None:
    """Add `count` `action=internalFleet` loads under `kind` (defaults to current page purpose)."""
    PAGE_LEDGER.add_fleet_views(count, purpose=kind)


def total_fleet_views() -> int:
    """Return total `action=internalFleet` loads observed in this process since startup/reset."""
    return PAGE_LEDGER.fleet_views_total()


def fleet_views_snapshot() -> dict[str, object]:
    """Return total and per-purpose `action=internalFleet` loads observed in this process."""
    return PAGE_LEDGER.fleet_views_snapshot()


__all__ = [
    "PAGE_LEDGER",
    "RANK_ACTION",
    "RANK_COMMAND",
    "RANK_PAGE_KIND",
    "UNTAGGED",
    "PageLedger",
    "command_context",
    "current_command_kind",
    "current_page_purpose",
    "current_requested_page",
    "export_spy_fleet_opens",
    "export_targeted_spacia_views",
    "fleet_views_snapshot",
    "galaxy_views_snapshot",
    "note_fleet_views",
    "note_galaxy_views",
    "note_page_views",
    "note_requested_page",
    "note_spy_fleet_open",
    "note_targeted_spacia_view",
    "page_purpose",
    "seed_spy_fleet_opens",
    "seed_targeted_spacia_views",
    "spy_fleet_opens_since",
    "targeted_spacia_views_since",
    "targeted_spacia_views_total",
    "total_fleet_views",
    "total_galaxy_views",
]
