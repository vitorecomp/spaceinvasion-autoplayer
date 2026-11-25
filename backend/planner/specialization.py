"""Pure P1 planner rule for spending free Specialization points (`SPECIALIZATION_SPEND`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time

from backend.core.coercion import coerce_int
from backend.core.model import GameState, PlannedAction
from backend.core.specialization import (
    SPECIALIZATION_MAX_TIER,
    choose_next_specialization_path,
    normalize_specialization_path,
)


def _opt_finite_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _extract_configured_paths(raw: object) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[str] = []
    for item in raw:
        norm = normalize_specialization_path(item)
        if norm is not None and norm not in out:
            out.append(norm)
    return out


def plan_specialization_action(
    state: GameState,
    *,
    specialization_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Emit one `P1 SPECIALIZATION_SPEND` action when configured, unpaused, free_points > 0, and a path < Tier 4."""
    if not isinstance(specialization_status, Mapping):
        return None
    if specialization_status.get("enabled") is False:
        return None
    configured = _extract_configured_paths(specialization_status.get("configured"))
    if not configured:
        return None

    eff_now = _opt_finite_float(now_ts)
    if eff_now is None:
        eff_now = time.time()

    pause_until = _opt_finite_float(specialization_status.get("failure_pause_until"))
    if pause_until is not None and pause_until > eff_now:
        return None

    free_points = max(0, coerce_int(specialization_status.get("free_points", 0), 0))
    if free_points <= 0:
        return None

    raw_tiers = specialization_status.get("tiers")
    tiers: Mapping[str, object] = raw_tiers if isinstance(raw_tiers, Mapping) else {}
    target_path = choose_next_specialization_path(configured, tiers)
    if target_path is None:
        return None

    cur_tier = max(0, min(SPECIALIZATION_MAX_TIER, coerce_int(tiers.get(target_path, 0), 0)))
    active = state.active_planet() or (state.planets[0] if state.planets else None)
    pid = int(active.planet_id) if active is not None else 0
    coords = str(active.coords) if active is not None else ""
    return PlannedAction(
        priority="P1",
        kind="SPECIALIZATION_SPEND",
        planet_id=pid,
        planet_coords=coords,
        target_id=None,
        target_name=target_path,
        target_level=cur_tier + 1,
        reason=(
            f"Specialization: spend 1 free point on {target_path} "
            f"(Tier {cur_tier} -> Tier {cur_tier + 1}; {free_points} free)"
        ),
        executable_now=True,
    )


__all__ = ["plan_specialization_action"]
