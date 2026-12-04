"""Per-page-load latency breakdown hooks across navigation, ready-wait, DOM/IPC, and deliberate delays."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import math
import re
import time

PAGE_LOAD_PHASES: tuple[str, ...] = ("nav_to_response", "response_to_ready", "dom_ipc", "deliberate_delay", "total")
_PAGE_KIND_MAX: int = 48
_ACTION_PARAM_RE = re.compile(r"(?:^|[?&])action=([A-Za-z0-9_.-]+)")
_CLEAN_KIND_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_TIMING_CLOCK_FN: Callable[[], float] | None = None


@dataclass(frozen=True)
class PageLoadTimingSample:
    """Completed single-page-load split timings across phases `(a)`, `(b)`, `(c)`, `(d)` and total."""

    page_kind: str
    nav_to_response_s: float
    response_to_ready_s: float
    dom_ipc_s: float
    deliberate_delay_s: float
    total_s: float
    used_nav_timing: bool = False


PageTimingSink = Callable[[PageLoadTimingSample], None]


@dataclass
class _PendingPageLoad:
    page_kind: str
    opened_at: float
    nav_to_response_s: float = 0.0
    response_to_ready_s: float = 0.0
    dom_ipc_s: float = 0.0
    deliberate_delay_s: float = 0.0
    used_nav_timing: bool = False
    loaded: bool = False


@dataclass
class _PageTimingSession:
    sink: PageTimingSink
    pending: _PendingPageLoad | None = None
    in_nav_wait: int = 0
    in_ipc: int = 0
    in_deliberate: int = 0
    dom_paused_stack: list[float] = field(default_factory=list)


_ACTIVE_TIMING_SESSION: ContextVar[_PageTimingSession | None] = ContextVar("si_page_timing_session", default=None)
_EXTEND_READY_WAIT: ContextVar[bool] = ContextVar("si_page_extend_ready_wait", default=False)
_LAST_NAV_TRIGGER: ContextVar[tuple[float, float | None, object] | None] = ContextVar(
    "si_page_last_nav_trigger", default=None
)


def register_timing_clock(clock_fn: Callable[[], float] | None) -> None:
    """Register runtime high-resolution clock override (for deterministic timing tests)."""
    global _TIMING_CLOCK_FN
    _TIMING_CLOCK_FN = clock_fn


def page_timing_now(clock_fn: Callable[[], float] | None = None) -> float:
    """Return finite monotonic timestamp in seconds using injected or registered perf clock."""
    fn = clock_fn or _TIMING_CLOCK_FN or time.perf_counter
    try:
        val = float(fn())
    except (TypeError, ValueError, OSError):
        val = time.perf_counter()
    return val if math.isfinite(val) else time.perf_counter()


def _safe_nonneg_seconds(raw: object) -> float:
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, val) if math.isfinite(val) else 0.0


def normalize_page_kind(raw: object, *, fallback: str = "unknown") -> str:
    """Normalize a menu action, URL, or internal page label into a bounded page-kind key."""
    txt = str(raw or "").strip()
    if not txt:
        return fallback
    match = _ACTION_PARAM_RE.search(txt)
    if match:
        txt = match.group(1)
    else:
        txt = txt.split("?", 1)[0].split("#", 1)[0]
        if "/" in txt and ("indexinternal" in txt.lower() or "://" in txt):
            txt = txt.rsplit("/", 1)[-1]
        txt = txt.split("(", 1)[0].split(":", 1)[0].strip()
    clean = _CLEAN_KIND_RE.sub("_", txt).strip("_.-")[:_PAGE_KIND_MAX]
    return clean or fallback


def _emit_pending_if_loaded(sess: _PageTimingSession) -> PageLoadTimingSample | None:
    cur = sess.pending
    sess.pending = None
    _LAST_NAV_TRIGGER.set(None)
    if cur is None or not cur.loaded:
        return None
    wall_total = max(0.0, page_timing_now() - cur.opened_at)
    phase_sum = cur.nav_to_response_s + cur.response_to_ready_s + cur.dom_ipc_s + cur.deliberate_delay_s
    sample = PageLoadTimingSample(
        page_kind=normalize_page_kind(cur.page_kind),
        nav_to_response_s=round(max(0.0, cur.nav_to_response_s), 6),
        response_to_ready_s=round(max(0.0, cur.response_to_ready_s), 6),
        dom_ipc_s=round(max(0.0, cur.dom_ipc_s), 6),
        deliberate_delay_s=round(max(0.0, cur.deliberate_delay_s), 6),
        total_s=round(max(wall_total, phase_sum), 6),
        used_nav_timing=bool(cur.used_nav_timing),
    )
    sess.sink(sample)
    return sample


@contextmanager
def page_timing_session_scope(sink: PageTimingSink | None) -> Iterator[None]:
    """Bind `sink` for collecting per-page-load timing samples, flushing cleanly on exit."""
    if sink is None or _ACTIVE_TIMING_SESSION.get() is not None:
        yield
        return
    sess = _PageTimingSession(sink=sink)
    token = _ACTIVE_TIMING_SESSION.set(sess)
    try:
        yield
    finally:
        try:
            _emit_pending_if_loaded(sess)
        finally:
            _ACTIVE_TIMING_SESSION.reset(token)


def begin_page_load(kind: object) -> None:
    """Start or transition to a page load of normalized `kind`, flushing any completed prior page."""
    _LAST_NAV_TRIGGER.set(None)
    sess = _ACTIVE_TIMING_SESSION.get()
    if sess is None:
        return
    clean = normalize_page_kind(kind)
    cur = sess.pending
    now = page_timing_now()
    if cur is not None:
        if cur.loaded:
            _emit_pending_if_loaded(sess)
        elif cur.page_kind == clean:
            return
    sess.pending = _PendingPageLoad(page_kind=clean, opened_at=now)


def flush_active_page_load() -> PageLoadTimingSample | None:
    """Flush and emit the currently open loaded page sample, if any."""
    sess = _ACTIVE_TIMING_SESSION.get()
    return _emit_pending_if_loaded(sess) if sess is not None else None


def active_pending_page_kind() -> str:
    """Return active unloaded pending `page_kind` when set explicitly, else `""`."""
    cur = sess.pending if (sess := _ACTIVE_TIMING_SESSION.get()) is not None else None
    pk = cur.page_kind if (cur is not None and not cur.loaded) else ""
    return pk if pk not in ("", "unknown", "F_Hauptframe") else ""


def record_deliberate_delay(duration_s: float) -> None:
    """Add deliberate delay seconds `(d)` onto the active page load (never re-enters DOM/IPC)."""
    sess = _ACTIVE_TIMING_SESSION.get()
    dur = _safe_nonneg_seconds(duration_s)
    if sess is not None and dur > 0.0 and sess.pending is not None:
        sess.pending.deliberate_delay_s += dur


def timed_deliberate_sleep(
    sleep_fn: Callable[[float], object], seconds: float, *, clock_fn: Callable[[], float] | None = None
) -> float:
    """Sleep via `sleep_fn(seconds)` while recording deliberate delay `(d)` cleanly."""
    sess = _ACTIVE_TIMING_SESSION.get()
    if sess is None or seconds <= 0.0:
        sleep_fn(seconds)
        return 0.0
    perf0, clk0 = page_timing_now(), (float(clock_fn()) if clock_fn is not None else None)
    sess.in_deliberate += 1
    try:
        sleep_fn(seconds)
    finally:
        sess.in_deliberate = max(0, sess.in_deliberate - 1)
    elapsed = _elapsed_wall(perf0, clk0, clock_fn)
    record_deliberate_delay(elapsed)
    return elapsed


def record_dom_ipc(duration_s: float) -> None:
    """Add DOM read / WebDriver IPC seconds `(c)` onto active page load outside waits/delays."""
    sess = _ACTIVE_TIMING_SESSION.get()
    dur = _safe_nonneg_seconds(duration_s)
    if sess is None or dur <= 0.0 or sess.pending is None or sess.in_nav_wait > 0 or sess.in_deliberate > 0:
        return
    sess.pending.dom_ipc_s += dur


@contextmanager
def dom_ipc_scope(clock_fn: Callable[[], float] | None = None) -> Iterator[None]:
    """Measure outermost DOM read / WebDriver IPC span when not inside a nav-wait or delay."""
    sess = _ACTIVE_TIMING_SESSION.get()
    if sess is None or sess.pending is None or sess.in_nav_wait > 0 or sess.in_deliberate > 0 or sess.in_ipc > 0:
        yield
        return
    t0 = page_timing_now(clock_fn)
    sess.in_ipc += 1
    try:
        yield
    finally:
        sess.in_ipc = max(0, sess.in_ipc - 1)
        sess.pending.dom_ipc_s += max(0.0, page_timing_now(clock_fn) - t0)


@contextmanager
def pause_nav_wait_for_dom_read() -> Iterator[None]:
    """Pause active nav-wait accounting so post-ready DOM reads (`page_source`, guards) count in `(c)`."""
    sess = _ACTIVE_TIMING_SESSION.get()
    if sess is None or sess.in_nav_wait <= 0 or sess.pending is None:
        with dom_ipc_scope():
            yield
        return
    saved_nav = sess.in_nav_wait
    sess.in_nav_wait = 0
    t0 = page_timing_now()
    sess.in_ipc += 1
    try:
        yield
    finally:
        dt = max(0.0, page_timing_now() - t0)
        sess.in_ipc = max(0, sess.in_ipc - 1)
        sess.in_nav_wait = saved_nav
        if sess.pending is not None:
            sess.pending.dom_ipc_s += dt
        if sess.dom_paused_stack:
            sess.dom_paused_stack[-1] += dt


def _elapsed_wall(t0_perf: float, t0_clk: float | None, clock_fn: Callable[[], float] | None) -> float:
    wall_dt = max(0.0, page_timing_now() - t0_perf)
    clk_dt = max(0.0, float(clock_fn()) - t0_clk) if (clock_fn is not None and t0_clk is not None) else 0.0
    return max(wall_dt, clk_dt)


def _trigger_clock_key(clock_fn: Callable[[], float] | None) -> object:
    if clock_fn is None:
        return None
    owner = getattr(clock_fn, "__self__", None)
    return owner if owner is not None else (clock_fn if _TIMING_CLOCK_FN is None else None)


@contextmanager
def page_nav_trigger_scope(kind: object = "", *, clock_fn: Callable[[], float] | None = None) -> Iterator[None]:
    """Bracket the navigation trigger click/`location.href` so ChromeDriver blocking counts cleanly."""
    sess = _ACTIVE_TIMING_SESSION.get()
    if sess is not None and sess.pending is None and kind:
        begin_page_load(kind)
    cur = sess.pending if sess is not None else None
    clk_key = _trigger_clock_key(clock_fn)
    trig_clk = float(clock_fn()) if (clock_fn is not None and clk_key is not None) else None
    _LAST_NAV_TRIGGER.set((page_timing_now(), trig_clk, clk_key))
    if sess is not None and cur is not None:
        sess.in_nav_wait += 1
    completed = False
    try:
        yield
        completed = True
    finally:
        if sess is not None and cur is not None:
            sess.in_nav_wait = max(0, sess.in_nav_wait - 1)
        if not completed:
            _LAST_NAV_TRIGGER.set(None)


def _split_nav_and_ready(load_wall_s: float, handle: NavWaitState) -> tuple[float, float, bool]:
    if isinstance(handle.nav_timing, Mapping):
        resp_end_ms = _safe_nonneg_seconds(handle.nav_timing.get("re"))
        if resp_end_ms > 0.0:
            nav_s = min(load_wall_s, resp_end_ms / 1000.0)
            return nav_s, max(0.0, load_wall_s - nav_s), True
    if handle.ajax_busy_elapsed_s is not None:
        busy_s = min(load_wall_s, _safe_nonneg_seconds(handle.ajax_busy_elapsed_s))
        return busy_s, max(0.0, load_wall_s - busy_s), False
    ready_s = min(load_wall_s, _safe_nonneg_seconds(handle.poll_sleep_s))
    return max(0.0, load_wall_s - ready_s), ready_s, False


@dataclass
class NavWaitState:
    """Mutable handle passed into `nav_wait_scope` to supply ready/nav metadata on completion."""

    page_kind: str = ""
    nav_timing: Mapping[str, object] | None = None
    ajax_busy_elapsed_s: float | None = None
    poll_sleep_s: float = 0.0
    succeeded: bool = False
    trigger_elapsed_s: float = 0.0
    load_wall_s: float = 0.0


@contextmanager
def ready_wait_extension_scope() -> Iterator[None]:
    """Cause nested `nav_wait_scope` calls to extend the open loaded page's `response_to_ready_s`."""
    tok = _EXTEND_READY_WAIT.set(True)
    try:
        yield
    finally:
        _EXTEND_READY_WAIT.reset(tok)


def _consume_nav_trigger(eff_extend: bool, clock_fn: Callable[[], float] | None) -> tuple[float, float | None, float]:
    enter_perf = page_timing_now()
    clk_key = _trigger_clock_key(clock_fn)
    enter_clk = float(clock_fn()) if (clock_fn is not None and clk_key is not None) else None
    trig = None if eff_extend else _LAST_NAV_TRIGGER.get()
    if not eff_extend:
        _LAST_NAV_TRIGGER.set(None)
    if trig is None:
        return enter_perf, enter_clk, 0.0
    lt_perf, lt_clk, lt_key = trig
    use_clk = clock_fn is not None and clk_key is not None and lt_key is clk_key and lt_clk is not None
    t0_clk = lt_clk if use_clk else enter_clk
    clk_dt = max(0.0, enter_clk - lt_clk) if (use_clk and enter_clk is not None and lt_clk is not None) else 0.0
    return lt_perf, t0_clk, max(max(0.0, enter_perf - lt_perf), clk_dt)


@contextmanager
def nav_wait_scope(
    default_kind: object = "", *, clock_fn: Callable[[], float] | None = None, extend_existing: bool = False
) -> Iterator[NavWaitState]:
    """Track `(a)` nav-to-response + `(b)` response-to-ready across a frame/AJAX wait loop."""
    sess, eff_extend = _ACTIVE_TIMING_SESSION.get(), bool(extend_existing or _EXTEND_READY_WAIT.get())
    handle = NavWaitState(page_kind=normalize_page_kind(default_kind) if default_kind else "")
    t0_perf, t0_clk, handle.trigger_elapsed_s = _consume_nav_trigger(eff_extend, clock_fn)
    if sess is not None and not eff_extend and sess.pending is None and default_kind:
        begin_page_load(default_kind)
    cur = sess.pending if sess is not None else None
    if sess is not None and cur is not None:
        ph = ("", "unknown", "F_Hauptframe")
        if handle.page_kind in ph and cur.page_kind not in ph:
            handle.page_kind = cur.page_kind
        sess.in_nav_wait += 1
        sess.dom_paused_stack.append(0.0)
    try:
        yield handle
    finally:
        paused_dom = 0.0
        if sess is not None and cur is not None:
            paused_dom = sess.dom_paused_stack.pop() if sess.dom_paused_stack else 0.0
            sess.in_nav_wait = max(0, sess.in_nav_wait - 1)
        if handle.succeeded:
            load_wall = max(0.0, _elapsed_wall(t0_perf, t0_clk, clock_fn) - paused_dom)
            handle.load_wall_s = load_wall
            if sess is not None and cur is not None and sess.pending is cur:
                if handle.page_kind and (cur.page_kind in ("unknown", "F_Hauptframe") or not cur.loaded):
                    cur.page_kind = normalize_page_kind(handle.page_kind, fallback=cur.page_kind)
                if eff_extend and cur.loaded:
                    cur.response_to_ready_s += load_wall
                else:
                    nav_s, ready_s, used_nt = _split_nav_and_ready(load_wall, handle)
                    cur.nav_to_response_s += nav_s
                    cur.response_to_ready_s += ready_s
                    cur.used_nav_timing = cur.used_nav_timing or used_nt
                    cur.loaded = True


__all__ = [
    "NavWaitState",
    "PAGE_LOAD_PHASES",
    "PageLoadTimingSample",
    "PageTimingSink",
    "active_pending_page_kind",
    "begin_page_load",
    "dom_ipc_scope",
    "flush_active_page_load",
    "nav_wait_scope",
    "normalize_page_kind",
    "page_nav_trigger_scope",
    "page_timing_now",
    "page_timing_session_scope",
    "pause_nav_wait_for_dom_read",
    "ready_wait_extension_scope",
    "record_deliberate_delay",
    "record_dom_ipc",
    "register_timing_clock",
    "timed_deliberate_sleep",
]
