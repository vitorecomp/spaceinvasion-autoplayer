"""Persisted Synth network daily check and node-placement status in `meta['synth_state']`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.core.catalog import cap_json_int
from backend.core.synth import next_synth_upgrade_tier
from backend.runtime.bridge._db_gateway_common import (
    _clean_str,
    _GatewayCore,
    _safe_float,
    _safe_int,
    server_day_key,
)


def _clean_id_list(raw: object) -> list[int]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        iv = _safe_int(item, -1)
        if iv > 0 and iv not in seen:
            seen.add(iv)
            out.append(cap_json_int(iv))
    return out


def _opt_nonneg_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = _safe_int(raw, -1)
    return cap_json_int(val) if val >= 0 else None


def _opt_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    return cap_json_int(_safe_int(raw, 0))


def normalize_synth_status(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Normalize persisted or in-memory Synth state into the public `synth_status` dict."""
    eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    data = raw if isinstance(raw, Mapping) else {}
    last_chk_day = _clean_str(data.get("last_checked_day")).strip()
    last_plc_day = _clean_str(data.get("last_placed_day")).strip()
    last_fail_day = _clean_str(data.get("last_failed_day")).strip()
    points_opt = _opt_nonneg_int(data.get("points"))
    used_opt = _opt_nonneg_int(data.get("used"))
    free_opt = _opt_int(data.get("free"))
    energy_opt = _opt_nonneg_int(data.get("energy"))
    deleted = bool(data.get("deleted", False))
    raw_tier = _opt_nonneg_int(data.get("synth_tier"))
    eff_tier = raw_tier if raw_tier is not None else (0 if points_opt is not None else None)

    checked_today = last_chk_day == today
    failed_today = last_fail_day == today
    has_free = free_opt is not None and free_opt > 0
    if eff_tier is not None and energy_opt is not None:
        nxt_tier, nxt_cost, tier_aff = next_synth_upgrade_tier(eff_tier, energy_opt)
    else:
        nxt_tier, nxt_cost, tier_aff = None, None, False
    upgrade_due = bool((not failed_today) and (not deleted) and tier_aff)
    # Refresh once per Europe/Berlin day, or act immediately when stored state shows free points or an affordable upgrade.
    # A failed real attempt or active reset suppresses retries for the rest of the day.
    if failed_today or (checked_today and deleted):
        due = False
    elif not checked_today:
        due = True
    else:
        due = has_free or upgrade_due

    return {
        "today_day_key": today,
        "due": due,
        "points": points_opt,
        "used": used_opt,
        "free": free_opt,
        "synth_tier": eff_tier,
        "next_upgrade_tier": nxt_tier,
        "next_upgrade_cost": nxt_cost,
        "upgrade_due": upgrade_due,
        "over_budget": max(0, -free_opt) if free_opt is not None else 0,
        "active_ids": _clean_id_list(data.get("active_ids")),
        "inactive_ids": _clean_id_list(data.get("inactive_ids")),
        "energy": energy_opt,
        "deleted": deleted,
        "last_checked_day": last_chk_day,
        "last_checked_ts": _safe_float(data.get("last_checked_ts"), 0.0),
        "last_placed_day": last_plc_day,
        "last_placed_ts": _safe_float(data.get("last_placed_ts"), 0.0),
        "last_placed_ids": _clean_id_list(data.get("last_placed_ids")),
        "last_failed_day": last_fail_day,
        "last_error": _clean_str(data.get("last_error"), 240).strip(),
        "total_placements": cap_json_int(max(0, _safe_int(data.get("total_placements"), 0))),
    }


def build_synth_meta_payload(
    cur: Mapping[str, object],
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
    ts: float,
    inactive_ids: Sequence[int] | None = None,
    synth_tier: int | None = None,
) -> dict[str, object]:
    """Merge a new Synth observation or placement outcome onto `cur` for persistence."""
    today = server_day_key(ts)
    tot_plc = max(0, _safe_int(cur.get("total_placements"), 0))
    clean_err = _clean_str(error, 240).strip()
    parsed = points is not None
    if placed:
        last_fail_day = ""
        last_err = ""
    elif failed:
        last_fail_day = today
        last_err = clean_err or "Synth placement failed"
    else:
        last_fail_day = _clean_str(cur.get("last_failed_day")).strip()
        last_err = clean_err if clean_err else _clean_str(cur.get("last_error"), 240).strip()

    return {
        "points": _opt_nonneg_int(points) if parsed else _opt_nonneg_int(cur.get("points")),
        "used": _opt_nonneg_int(used) if used is not None else _opt_nonneg_int(cur.get("used")),
        "free": _opt_int(free) if free is not None else _opt_int(cur.get("free")),
        "synth_tier": _opt_nonneg_int(synth_tier) if synth_tier is not None else _opt_nonneg_int(cur.get("synth_tier")),
        "active_ids": _clean_id_list(active_ids) if active_ids is not None else _clean_id_list(cur.get("active_ids")),
        "inactive_ids": (
            _clean_id_list(inactive_ids) if inactive_ids is not None else _clean_id_list(cur.get("inactive_ids"))
        ),
        "energy": _opt_nonneg_int(energy) if energy is not None else _opt_nonneg_int(cur.get("energy")),
        "deleted": bool(deleted) if deleted is not None else bool(cur.get("deleted", False)),
        "last_checked_day": today if parsed else _clean_str(cur.get("last_checked_day")).strip(),
        "last_checked_ts": ts if parsed else _safe_float(cur.get("last_checked_ts"), 0.0),
        "last_placed_day": today if placed else _clean_str(cur.get("last_placed_day")).strip(),
        "last_placed_ts": ts if placed else _safe_float(cur.get("last_placed_ts"), 0.0),
        "last_placed_ids": (
            _clean_id_list(placed_ids)
            if placed and placed_ids is not None
            else _clean_id_list(cur.get("last_placed_ids"))
        ),
        "last_failed_day": last_fail_day,
        "last_error": last_err,
        "total_placements": cap_json_int(tot_plc + 1) if placed else cap_json_int(tot_plc),
    }


class _SynthGatewayMixin(_GatewayCore):
    """Synth network summary persistence stored in `meta['synth_state']`."""

    def get_synth_status(self, *, now_ts: float | None = None) -> dict[str, object]:
        """Return persisted Synth network summary and daily check due flag."""
        return normalize_synth_status(self.load_meta_json("synth_state"), now_ts=now_ts)

    def record_synth_state(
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
        """Persist a Synth page reading or placement outcome into `meta['synth_state']`."""
        eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
        cur = self.get_synth_status(now_ts=eff_now)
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
        self.save_meta_json("synth_state", payload, ts=eff_now)
        return self.get_synth_status(now_ts=eff_now)


__all__ = ["_SynthGatewayMixin", "build_synth_meta_payload", "normalize_synth_status"]
