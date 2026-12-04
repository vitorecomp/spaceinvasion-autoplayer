"""Single source of truth for active vs expired research queue and offer predicates."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from backend.core.coercion import coerce_int, coerce_optional_finite_float

URPLASMA_EXTRACTION_RESEARCH_ID: int = 16


class QueueJobExpiryLike(Protocol):
    """Minimal structural interface for a queue job entry."""

    @property
    def category(self) -> str: ...


class ResearchOfferActiveLike(Protocol):
    """Minimal structural interface for a research offer entry."""

    @property
    def active(self) -> bool: ...


class ResearchStateLike(Protocol):
    """Minimal structural interface for `GameState`, planner `GameStateLike`, or test stubs."""

    @property
    def active_queues(self) -> Sequence[QueueJobExpiryLike]: ...

    @property
    def research_offers(self) -> Sequence[ResearchOfferActiveLike]: ...


def _read_optional_float_attr(obj: object, field: str) -> float | None:
    try:
        if field == "finish_ts":
            raw: object = obj.finish_ts  # type: ignore[attr-defined]
        elif field == "remaining_seconds":
            raw = obj.remaining_seconds  # type: ignore[attr-defined]
        elif field == "timestamp":
            raw = obj.timestamp  # type: ignore[attr-defined]
        else:
            raw = None
    except AttributeError:
        return None
    return coerce_optional_finite_float(raw)


def resolve_research_ref_ts(state: ResearchStateLike | None, *, now_ts: float | None = None) -> float:
    """Resolve reference UNIX timestamp (explicit `now_ts` if positive, else `state.timestamp`)."""
    explicit = coerce_optional_finite_float(now_ts)
    if explicit is not None and explicit > 0.0:
        return explicit
    if state is None:
        return 0.0
    st_ts = _read_optional_float_attr(state, "timestamp")
    return st_ts if (st_ts is not None and st_ts > 0.0) else 0.0


def is_queue_job_finished(job: QueueJobExpiryLike, ref_ts: float) -> bool:
    """Return True when `job` has a past `finish_ts` (or explicitly non-positive remaining_seconds with no `finish_ts`)."""
    fin = _read_optional_float_attr(job, "finish_ts")
    if fin is not None and fin > 0.0:
        return ref_ts > 0.0 and fin <= ref_ts
    try:
        has_fin_attr = job.finish_ts is None  # type: ignore[attr-defined]
    except AttributeError:
        has_fin_attr = True
    if has_fin_attr:
        rem = _read_optional_float_attr(job, "remaining_seconds")
        if rem is not None and rem <= 0.0:
            return True
    return False


def is_research_job_active(job: QueueJobExpiryLike, *, ref_ts: float) -> bool:
    """Return True iff `job` is a `research` queue entry that has not expired at `ref_ts`."""
    return str(job.category or "").strip().lower() == "research" and not is_queue_job_finished(job, ref_ts)


def has_active_research_jobs(queues: Sequence[QueueJobExpiryLike] | None, *, ref_ts: float) -> bool:
    """Return True if any non-expired `category == 'research'` queue job exists in `queues`."""
    return any(is_research_job_active(q, ref_ts=ref_ts) for q in (queues or ()))


def has_matured_research_queue(state: ResearchStateLike | None, *, now_ts: float | None = None) -> bool:
    """Return True when `state.active_queues` holds a research job that has reached `finish_ts`."""
    if state is None:
        return False
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    return any(
        str(q.category or "").strip().lower() == "research" and is_queue_job_finished(q, ref_ts)
        for q in (state.active_queues or ())
    )


def active_research_offers_suppressed(state: ResearchStateLike | None, *, now_ts: float | None = None) -> bool:
    """Return True when `state.active_queues` has only expired research job(s) (suppressing stale active offers)."""
    if state is None:
        return False
    queues = state.active_queues or ()
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    has_any_res_q = any(str(q.category or "").strip().lower() == "research" for q in queues)
    return has_any_res_q and not has_active_research_jobs(queues, ref_ts=ref_ts)


def active_research_queue_jobs(
    state: ResearchStateLike | None,
    *,
    now_ts: float | None = None,
) -> tuple[QueueJobExpiryLike, ...]:
    """Return all unexpired `category == 'research'` queue jobs on `state`."""
    if state is None:
        return ()
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    return tuple(q for q in (state.active_queues or ()) if is_research_job_active(q, ref_ts=ref_ts))


def active_research_offers(
    state: ResearchStateLike | None,
    *,
    now_ts: float | None = None,
) -> tuple[ResearchOfferActiveLike, ...]:
    """Return live `active=True` research offers, suppressing stale offers once all queued research jobs expire."""
    if state is None or active_research_offers_suppressed(state, now_ts=now_ts):
        return ()
    return tuple(o for o in (state.research_offers or ()) if bool(o.active))


def is_research_slot_busy(state: ResearchStateLike | None, *, now_ts: float | None = None) -> bool:
    """Return True iff the empire Research Lab slot has an unexpired queue job or active offer."""
    if state is None:
        return False
    ref_ts = resolve_research_ref_ts(state, now_ts=now_ts)
    return has_active_research_jobs(state.active_queues, ref_ts=ref_ts) or (
        not active_research_offers_suppressed(state, now_ts=now_ts)
        and any(bool(o.active) for o in (state.research_offers or ()))
    )


def is_non_reducible_research_name(name: object) -> bool:
    """Return True when a research name is server-exempt from time-reduction items (Urplasma-extraction)."""
    return "urplasma" in str(name or "").strip().lower()


def _is_non_reducible_active_offer(offer: object) -> bool:
    try:
        is_act = bool(offer.active)  # type: ignore[attr-defined]
    except AttributeError:
        return False
    if not is_act:
        return False
    try:
        rid: object = offer.research_id  # type: ignore[attr-defined]
    except AttributeError:
        rid = None
    if rid is not None and not isinstance(rid, bool) and coerce_int(rid, -1) == URPLASMA_EXTRACTION_RESEARCH_ID:
        return True
    try:
        oname: object = offer.name  # type: ignore[attr-defined]
    except AttributeError:
        oname = ""
    return is_non_reducible_research_name(oname)


def is_research_job_time_reducible(job: QueueJobExpiryLike, *, state: object = None) -> bool:
    """Return False for research jobs that SpaceInvasion refuses to speed up (`Urplasma-extraction`, id=16)."""
    try:
        raw_bid: object = job.building_id  # type: ignore[attr-defined]
    except AttributeError:
        raw_bid = None
    if (
        raw_bid is not None
        and not isinstance(raw_bid, bool)
        and coerce_int(raw_bid, -1) == URPLASMA_EXTRACTION_RESEARCH_ID
    ):
        return False
    try:
        raw_name: object = job.name  # type: ignore[attr-defined]
    except AttributeError:
        raw_name = ""
    try:
        raw_detail: object = job.detail  # type: ignore[attr-defined]
    except AttributeError:
        raw_detail = ""
    if is_non_reducible_research_name(raw_name) or is_non_reducible_research_name(raw_detail):
        return False
    if not str(raw_name or "").strip() and state is not None:
        try:
            offers: object = state.research_offers  # type: ignore[attr-defined]
        except AttributeError:
            offers = None
        if isinstance(offers, Sequence) and any(_is_non_reducible_active_offer(o) for o in offers):
            return False
    return True


def _resolve_research_remaining_seconds(
    state: object, *, now_ts: float | None = None, reducible_only: bool = False
) -> float | None:
    try:
        queues: object = state.active_queues  # type: ignore[attr-defined]
    except AttributeError:
        return None
    if not isinstance(queues, Sequence):
        return None
    st_ts = _read_optional_float_attr(state, "timestamp") if state is not None else None
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else (st_ts if st_ts and st_ts > 0.0 else 0.0)
    best: float | None = None
    for job in queues:
        if not is_research_job_active(job, ref_ts=eff_now):
            continue
        if reducible_only and not is_research_job_time_reducible(job, state=state):
            continue
        fin_ts = _read_optional_float_attr(job, "finish_ts")
        rem_val = _read_optional_float_attr(job, "remaining_seconds")
        rem_s: float | None = None
        if fin_ts is not None and fin_ts > 0.0 and eff_now > 0.0:
            rem_s = max(0.0, fin_ts - eff_now)
        elif rem_val is not None and rem_val > 0.0:
            rem_s = max(0.0, rem_val - ((eff_now - st_ts) if (st_ts and st_ts > 0.0 and eff_now > st_ts) else 0.0))
        if rem_s is not None and rem_s > 0.0:
            best = rem_s if best is None else max(best, rem_s)
    return best


def resolve_active_research_remaining_seconds(state: object, *, now_ts: float | None = None) -> float | None:
    """Return remaining seconds of the active unexpired research queue job, or `None`."""
    return _resolve_research_remaining_seconds(state, now_ts=now_ts, reducible_only=False)


def resolve_reducible_active_research_remaining_seconds(state: object, *, now_ts: float | None = None) -> float | None:
    """Return remaining seconds of the active unexpired time-reducible research job, or `None`."""
    return _resolve_research_remaining_seconds(state, now_ts=now_ts, reducible_only=True)
