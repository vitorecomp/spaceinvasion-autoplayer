"""Shared SPY/ATTACK preflight hygiene, Attack Zone bands, probe cooldowns, and soft 24h budget."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

from backend.core.coercion import (
    coerce_finite_float,
    coerce_int,
    coerce_optional_int,
)
from backend.core.coords import normalize_coords

NEWBIE_PROTECTION_POINTS: int = 10_000
TOP_ATTACK_ZONE_UNLIMITED: int = 18
SPY_TARGET_COOLDOWN_SECONDS: float = 3600.0
SPY_PENDING_HORIZON_SECONDS: float = 24.0 * 3600.0
PROTECTED_STATUS_COLORS: frozenset[str] = frozenset({"blue", "green", "white", "purple", "dark_red"})


@dataclass(frozen=True)
class AttackZoneBand:
    """SpaceInvasion Classic Attack Zone point band (`internalUniverse`)."""

    zone: int
    min_pts: int
    max_pts: int | None

    @property
    def label(self) -> str:
        return f"AZ {self.zone}"

    @property
    def range_text(self) -> str:
        if self.max_pts is None:
            return f"{self.min_pts:,}+"
        return f"{self.min_pts:,} – {self.max_pts:,}"


ATTACK_ZONES: tuple[AttackZoneBand, ...] = (
    AttackZoneBand(1, 0, 1_000),
    AttackZoneBand(2, 1_000, 5_000),
    AttackZoneBand(3, 5_000, 25_000),
    AttackZoneBand(4, 25_000, 50_000),
    AttackZoneBand(5, 50_000, 100_000),
    AttackZoneBand(6, 100_000, 250_000),
    AttackZoneBand(7, 250_000, 500_000),
    AttackZoneBand(8, 500_000, 1_000_000),
    AttackZoneBand(9, 1_000_000, 2_500_000),
    AttackZoneBand(10, 2_500_000, 5_000_000),
    AttackZoneBand(11, 5_000_000, 10_000_000),
    AttackZoneBand(12, 10_000_000, 20_000_000),
    AttackZoneBand(13, 20_000_000, 35_000_000),
    AttackZoneBand(14, 35_000_000, 50_000_000),
    AttackZoneBand(15, 50_000_000, 75_000_000),
    AttackZoneBand(16, 75_000_000, 100_000_000),
    AttackZoneBand(17, 100_000_000, 250_000_000),
    AttackZoneBand(18, 250_000_000, 1_000_000_000),
    AttackZoneBand(19, 1_000_000_000, 5_000_000_000),
    AttackZoneBand(20, 5_000_000_000, None),
)


def attack_zone_for_points(points: float) -> dict[str, object]:
    """Return current and next Attack Zone metadata for `points`."""
    pts = max(0.0, coerce_finite_float(points, 0.0))
    chosen = ATTACK_ZONES[-1]
    next_band: AttackZoneBand | None = None
    for idx, band in enumerate(ATTACK_ZONES):
        if band.max_pts is None or pts < band.max_pts:
            chosen = band
            next_band = ATTACK_ZONES[idx + 1] if idx + 1 < len(ATTACK_ZONES) else None
            break

    return {
        "zone": chosen.zone,
        "label": chosen.label,
        "range_text": chosen.range_text,
        "min_pts": chosen.min_pts,
        "max_pts": chosen.max_pts,
        "next_zone": next_band.label if next_band else None,
        "next_zone_pts": next_band.min_pts if next_band else None,
        "pts_to_next_zone": max(0.0, (next_band.min_pts - pts)) if next_band else 0.0,
    }


def soft_spy_budget_24h(raids_24h: int) -> int:
    """Return the soft 24h `SPY` cap: `max(24, round(2.5 * max(raids_24h, 8)))`."""
    return max(24, round(2.5 * max(max(0, coerce_int(raids_24h, 0)), 8)))


def check_spy_probe_hygiene(
    *,
    coords: str,
    in_flight: bool,
    last_spied_ts: float,
    last_spy_launch_ts: float,
    now_ts: float,
    cooldown_seconds: float = SPY_TARGET_COOLDOWN_SECONDS,
    pending_horizon_seconds: float = SPY_PENDING_HORIZON_SECONDS,
) -> str | None:
    """Return a block reason if `coords` has an un-ingested probe or is within the 60m cooldown."""
    norm = normalize_coords(coords) or str(coords or "").strip()
    now = max(0.0, coerce_finite_float(now_ts, 0.0))
    spied = max(0.0, coerce_finite_float(last_spied_ts, 0.0))
    launched = max(0.0, coerce_finite_float(last_spy_launch_ts, 0.0))
    if in_flight:
        return f"probe already in flight to {norm} (cooled down)"
    if launched > 0.0 and launched > spied and 0.0 <= (now - launched) <= max(0.0, pending_horizon_seconds):
        age_s = int(max(0.0, now - launched))
        return f"last probe report for {norm} is not yet ingested (launched {age_s}s ago; cooled down)"
    last_probe = max(spied, launched)
    cd_s = max(0.0, float(cooldown_seconds))
    if last_probe > 0.0 and 0.0 <= (now - last_probe) < cd_s:
        rem_s = int(max(1.0, math.ceil(cd_s - (now - last_probe))))
        return f"target {norm} is cooled down ({rem_s}s remaining of {int(cd_s // 60)}m spy cooldown)"
    return None


def check_hostile_target_precheck(
    *,
    kind: str,
    target_coords: str,
    own_newbie_protection: bool,
    own_points: int | None,
    target_status_color: str,
    target_is_inactive: bool,
    target_is_spacia: bool,
    target_points: int | None,
    target_owner: str = "",
    target_planet_name: str = "",
    known_slot: bool = False,
) -> str | None:
    """Pre-check protected colors, newbie protection (<10k pts), and Attack Zone range (±2; 18+ unlimited)."""
    norm_kind = str(kind or "").strip().upper()
    norm_target = normalize_coords(target_coords) or str(target_coords or "").strip()
    sc = str(target_status_color or "").strip().lower()
    eff_spacia = bool(target_is_spacia)
    eff_inactive = bool(target_is_inactive or sc == "yellow")
    own_pts_opt = coerce_optional_int(own_points, None)
    tgt_pts_opt = coerce_optional_int(target_points, None)
    is_free = (sc == "free" and not eff_spacia) or (
        known_slot
        and not eff_spacia
        and not str(target_owner or "").strip()
        and not str(target_planet_name or "").strip()
    )
    if norm_kind == "ATTACK" and is_free:
        return f"target {norm_target} is uninhabited/ownerless (free slot) and cannot be attacked (protected)"
    if sc in PROTECTED_STATUS_COLORS and not eff_spacia:
        return f"target {norm_target} is protected ({sc})"
    if not eff_spacia and not is_free:
        if tgt_pts_opt is not None and 0 <= tgt_pts_opt < NEWBIE_PROTECTION_POINTS:
            return (
                f"target {norm_target} is under newbie protection "
                f"({tgt_pts_opt:,} < {NEWBIE_PROTECTION_POINTS:,} points; protected)"
            )
        is_known_active = (sc == "light_red") or (
            known_slot
            and not eff_inactive
            and bool(str(target_owner or "").strip() or str(target_planet_name or "").strip())
        )
        if not eff_inactive:
            if is_known_active and (
                own_newbie_protection or (own_pts_opt is not None and 0 <= own_pts_opt < NEWBIE_PROTECTION_POINTS)
            ):
                return (
                    f"account is under newbie protection (<{NEWBIE_PROTECTION_POINTS:,} points) "
                    f"against active target {norm_target} (protected)"
                )
            if (
                own_pts_opt is not None
                and tgt_pts_opt is not None
                and own_pts_opt >= NEWBIE_PROTECTION_POINTS
                and tgt_pts_opt >= NEWBIE_PROTECTION_POINTS
            ):
                own_az = coerce_int(attack_zone_for_points(own_pts_opt)["zone"], 1)
                tgt_az = coerce_int(attack_zone_for_points(tgt_pts_opt)["zone"], 1)
                both_unlimited = own_az >= TOP_ATTACK_ZONE_UNLIMITED and tgt_az >= TOP_ATTACK_ZONE_UNLIMITED
                if not both_unlimited and abs(own_az - tgt_az) > 2:
                    return (
                        f"target {norm_target} is outside Attack Zone range "
                        f"(own AZ {own_az} vs target AZ {tgt_az}; protected)"
                    )
    return None


def extract_recent_spy_launch_map(stats_sources: Sequence[Mapping[str, object]]) -> dict[str, float]:
    """Extract normalized `{coords: last_live_spy_launch_ts}` from telemetry/raid_stats mappings."""
    merged: dict[str, float] = {}
    for src in stats_sources:
        raw_hyg = src.get("spy_hygiene")
        raw_map = raw_hyg.get("recent_spy_launches") if isinstance(raw_hyg, Mapping) else src.get("recent_spy_launches")
        if not isinstance(raw_map, Mapping):
            continue
        for raw_c, raw_ts in raw_map.items():
            nc = normalize_coords(str(raw_c or ""))
            ts_f = coerce_finite_float(raw_ts, 0.0)
            if nc and ts_f > merged.get(nc, 0.0):
                merged[nc] = ts_f
    return merged


def extract_raids_24h(stats_sources: Sequence[Mapping[str, object]], *, ref_now: float) -> int:
    """Extract trailing 24h executed raid count from telemetry or raid history."""
    for src in stats_sources:
        raw_hyg = src.get("spy_hygiene")
        if isinstance(raw_hyg, Mapping) and raw_hyg.get("raids_24h") is not None:
            return max(0, coerce_int(raw_hyg.get("raids_24h"), 0))
        raw_budget = src.get("spy_budget_24h")
        if isinstance(raw_budget, Mapping) and raw_budget.get("raids_24h") is not None:
            return max(0, coerce_int(raw_budget.get("raids_24h"), 0))
    cutoff = max(0.0, float(ref_now)) - 86_400.0
    for src in stats_sources:
        hist = src.get("history")
        if isinstance(hist, Sequence) and not isinstance(hist, (str, bytes)):
            cnt = 0
            for item in hist:
                if not isinstance(item, Mapping):
                    continue
                ats = coerce_finite_float(item.get("attacked_ts"), 0.0)
                if cutoff <= ats <= ref_now:
                    cnt += 1
            return cnt
    return 0


__all__ = [
    "ATTACK_ZONES",
    "NEWBIE_PROTECTION_POINTS",
    "PROTECTED_STATUS_COLORS",
    "SPY_PENDING_HORIZON_SECONDS",
    "SPY_TARGET_COOLDOWN_SECONDS",
    "TOP_ATTACK_ZONE_UNLIMITED",
    "AttackZoneBand",
    "attack_zone_for_points",
    "check_hostile_target_precheck",
    "check_spy_probe_hygiene",
    "extract_raids_24h",
    "extract_recent_spy_launch_map",
    "soft_spy_budget_24h",
]
