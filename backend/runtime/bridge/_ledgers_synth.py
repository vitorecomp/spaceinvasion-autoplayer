"""Synth network status ledger helpers (PostgreSQL-backed with in-memory fallback)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import time

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_synth import build_synth_meta_payload, normalize_synth_status
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int


def get_synth_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return persisted or in-memory Synth network summary and daily due flag."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    if ctx.db is not None:
        return dict(ctx.db.get_synth_status(now_ts=eff_now))
    return normalize_synth_status(ctx.synth_state_mem, now_ts=eff_now)


def record_synth_state(
    ctx: BridgeContext,
    *,
    points: int | None = None,
    used: int | None = None,
    free: int | None = None,
    active_ids: Sequence[int] | None = None,
    energy: int | None = None,
    deleted: bool | None = None,
    placed: bool = False,
    placed_ids: Sequence[int] | None = None,
    failed: bool = False,
    error: str = "",
    ts: float | None = None,
    inactive_ids: Sequence[int] | None = None,
    synth_tier: int | None = None,
) -> dict[str, object]:
    """Persist Synth reading or placement outcome to DB or in-memory mirror."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        return dict(
            ctx.db.record_synth_state(
                points=points,
                used=used,
                free=free,
                active_ids=active_ids,
                energy=energy,
                deleted=deleted,
                placed=placed,
                placed_ids=placed_ids,
                failed=failed,
                error=error,
                ts=eff_now,
                inactive_ids=inactive_ids,
                synth_tier=synth_tier,
            )
        )
    cur = normalize_synth_status(ctx.synth_state_mem, now_ts=eff_now)
    payload = build_synth_meta_payload(
        cur,
        points=points,
        used=used,
        free=free,
        active_ids=active_ids,
        energy=energy,
        deleted=deleted,
        placed=placed,
        placed_ids=placed_ids,
        failed=failed,
        error=error,
        ts=eff_now,
        inactive_ids=inactive_ids,
        synth_tier=synth_tier,
    )
    ctx.synth_state_mem.clear()
    ctx.synth_state_mem.update(payload)
    return normalize_synth_status(ctx.synth_state_mem, now_ts=eff_now)


class _SynthLedgerMixin:
    """Mixin exposing Synth status accessors on `LedgerTelemetryService`."""

    _ctx: BridgeContext

    def get_synth_status_locked(self, *, now_ts: float | None = None) -> dict[str, object]:
        return get_synth_status(self._ctx, now_ts=now_ts)

    def record_synth_state_locked(
        self,
        *,
        points: int | None = None,
        used: int | None = None,
        free: int | None = None,
        active_ids: Sequence[int] | None = None,
        energy: int | None = None,
        deleted: bool | None = None,
        placed: bool = False,
        placed_ids: Sequence[int] | None = None,
        failed: bool = False,
        error: str = "",
        ts: float | None = None,
        inactive_ids: Sequence[int] | None = None,
        synth_tier: int | None = None,
    ) -> dict[str, object]:
        return record_synth_state(
            self._ctx,
            points=points,
            used=used,
            free=free,
            active_ids=active_ids,
            energy=energy,
            deleted=deleted,
            placed=placed,
            placed_ids=placed_ids,
            failed=failed,
            error=error,
            ts=ts,
            inactive_ids=inactive_ids,
            synth_tier=synth_tier,
        )


def _extract_id_seq(raw: object) -> list[int] | None:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return None
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        iv = safe_api_int(item, -1)
        if iv > 0:
            out.append(iv)
    return out


def record_synth_execution_outcome(
    on_record_synth_state: Callable[..., dict[str, object]] | None,
    info: object,
    *,
    executed: bool,
    validated: bool,
    dry_run: bool,
    validation_error: str | None,
) -> None:
    """Persist live or dry-run Synth page observations from `ActionExecutor.last_synth_info`."""
    if on_record_synth_state is None or not isinstance(info, Mapping):
        return
    parsed = bool(info.get("parsed", False))
    if dry_run and not parsed:
        return
    err_txt = str(info.get("error") or validation_error or "").strip()
    if not parsed:
        on_record_synth_state(failed=True, error=err_txt or "Failed to parse internalSynth page.")
        return
    placed = bool(executed and not dry_run and info.get("placed"))
    failed = bool(not dry_run and not validated)
    raw_pts = info.get("points")
    raw_used = info.get("used")
    raw_free = info.get("free")
    raw_energy = info.get("energy")
    raw_tier = info.get("synth_tier")
    on_record_synth_state(
        points=safe_api_int(raw_pts, 0) if raw_pts is not None else None,
        used=safe_api_int(raw_used, 0) if raw_used is not None else None,
        free=safe_api_int(raw_free, 0) if raw_free is not None else None,
        active_ids=_extract_id_seq(info.get("active_ids")),
        inactive_ids=_extract_id_seq(info.get("inactive_ids")),
        synth_tier=safe_api_int(raw_tier, 0) if raw_tier is not None else None,
        energy=safe_api_int(raw_energy, 0) if raw_energy is not None else None,
        deleted=bool(info.get("deleted", False)),
        placed=placed,
        placed_ids=_extract_id_seq(info.get("chosen_ids")) if placed else None,
        failed=failed,
        error=err_txt if failed else "",
    )


__all__ = ["_SynthLedgerMixin", "get_synth_status", "record_synth_execution_outcome", "record_synth_state"]
