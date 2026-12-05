"""External raid-loot normalization, trailing telemetry extraction, and empire-level direct-Metal math."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Protocol, runtime_checkable

import numpy as np

from backend.core.coercion import coerce_finite_float
from backend.core.config import safe_cfg_bool
from backend.planner.config_optimizer.catalog_math import spice_eq
from backend.planner.config_optimizer.constants import RESOURCE_KEYS, BoolArray, FloatArray, IntArray

ExternalLootRate = tuple[float, float, float, float]
ZERO_EXTERNAL_LOOT: ExternalLootRate = (0.0, 0.0, 0.0, 0.0)
TRAILING_RAID_LOOT_DISCOUNT: float = 0.75
EXTERNAL_LOOT_PARAM_KEYS: tuple[str, ...] = (
    "external_raid_loot_per_hour",
    "include_trailing_raid_loot",
)
_TRAILING_WINDOW_HOURS: float = 24.0


@runtime_checkable
class _HasRaidStatsLike(Protocol):
    @property
    def raid_stats(self) -> object: ...


@runtime_checkable
class _HasTimestampLike(Protocol):
    @property
    def timestamp(self) -> object: ...


@runtime_checkable
class _ExtLootModelLike(Protocol):
    has_external_loot: bool
    external_loot_per_hour: ExternalLootRate
    hours_per_month: float
    limit_names: tuple[str, ...]

    def simulate(
        self, levels: IntArray, planets: Sequence[int] | None = None
    ) -> dict[str, FloatArray | IntArray | BoolArray]: ...

    def empire_limits(self, outcome: Mapping[str, FloatArray | IntArray | BoolArray]) -> FloatArray: ...

    def empire_net_per_hour(self, outcome: Mapping[str, FloatArray | IntArray | BoolArray]) -> FloatArray: ...


def _safe_nonneg_float(raw: object) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    val = coerce_finite_float(raw, 0.0)
    return val if (math.isfinite(val) and val > 0.0) else 0.0


def sanitize_external_loot_tuple(raw: object) -> ExternalLootRate:
    """Coerce a mapping or 4-sequence into non-negative ``(pig_iron, metal, kryptonite, spice)`` / h."""
    if raw is None or isinstance(raw, (bool, str, bytes, bytearray)):
        return ZERO_EXTERNAL_LOOT
    if isinstance(raw, Mapping):
        return (
            _safe_nonneg_float(raw.get("pig_iron")),
            _safe_nonneg_float(raw.get("metal")),
            _safe_nonneg_float(raw.get("kryptonite")),
            _safe_nonneg_float(raw.get("spice")),
        )
    if isinstance(raw, Sequence) and len(raw) == 4:
        return (
            _safe_nonneg_float(raw[0]),
            _safe_nonneg_float(raw[1]),
            _safe_nonneg_float(raw[2]),
            _safe_nonneg_float(raw[3]),
        )
    return ZERO_EXTERNAL_LOOT


def normalize_external_raid_loot(raw: object) -> dict[str, float]:
    """Normalize an external raid loot override into ``{pig_iron, metal, kryptonite, spice}`` (or ``{}``)."""
    rate = sanitize_external_loot_tuple(raw)
    if not any(v > 0.0 for v in rate):
        return {}
    return {rk: float(rate[idx]) for idx, rk in enumerate(RESOURCE_KEYS)}


def external_loot_dict(rate: ExternalLootRate, *, include_spice_eq: bool = False) -> dict[str, float]:
    """Serialize an ``ExternalLootRate`` tuple into a rounded resource dictionary."""
    out: dict[str, float] = {rk: round(float(rate[idx]), 2) for idx, rk in enumerate(RESOURCE_KEYS)}
    if include_spice_eq:
        out["spice_eq"] = round(float(spice_eq({rk: float(rate[idx]) for idx, rk in enumerate(RESOURCE_KEYS)})), 2)
    return out


def _sum_rates(a: ExternalLootRate, b: ExternalLootRate) -> ExternalLootRate:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2], a[3] + b[3])


def _extract_hourly_from_telemetry_map(raw: object) -> ExternalLootRate:
    if not isinstance(raw, Mapping):
        return ZERO_EXTERNAL_LOOT
    for key in ("baseline_hourly_loot", "hourly_loot"):
        cand = sanitize_external_loot_tuple(raw.get(key))
        if any(v > 0.0 for v in cand):
            return cand
    raid_part = sanitize_external_loot_tuple(raw.get("raid_hourly_loot"))
    rec_part = sanitize_external_loot_tuple(raw.get("recycle_hourly_loot"))
    combined = _sum_rates(raid_part, rec_part)
    if any(v > 0.0 for v in combined):
        return combined
    direct = sanitize_external_loot_tuple(raw)
    return direct if any(v > 0.0 for v in direct) else ZERO_EXTERNAL_LOOT


def _extract_hourly_from_loot_recycle(raw: object) -> ExternalLootRate:
    if isinstance(raw, Mapping):
        summ = raw.get("summary")
        if isinstance(summ, Mapping):
            win_h = max(1.0, _safe_nonneg_float(summ.get("window_hours")) or _TRAILING_WINDOW_HOURS)
            vals = tuple(
                (_safe_nonneg_float(summ.get(f"stolen_{rk}")) + _safe_nonneg_float(summ.get(f"recycled_{rk}"))) / win_h
                for rk in RESOURCE_KEYS
            )
            rate: ExternalLootRate = (vals[0], vals[1], vals[2], vals[3])
            if any(v > 0.0 for v in rate):
                return rate
        raw = raw.get("history")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        buckets = [row for row in raw if isinstance(row, Mapping)]
        if not buckets:
            return ZERO_EXTERNAL_LOOT
        acc = [0.0, 0.0, 0.0, 0.0]
        hbs: list[float] = []
        for row in buckets:
            hb = _safe_nonneg_float(row.get("hour_bucket"))
            if hb > 0.0:
                hbs.append(hb / 3600.0 if hb >= 1e8 else hb)
            for idx, rk in enumerate(RESOURCE_KEYS):
                acc[idx] += _safe_nonneg_float(row.get(f"stolen_{rk}")) + _safe_nonneg_float(row.get(f"recycled_{rk}"))
        span_h = (max(hbs) - min(hbs) + 1.0) if len(hbs) >= 2 else float(len(buckets))
        win_h = max(1.0, span_h)
        return (acc[0] / win_h, acc[1] / win_h, acc[2] / win_h, acc[3] / win_h)
    return ZERO_EXTERNAL_LOOT


def _extract_hourly_from_battle_reports(raw: object, *, ref_ts: float) -> ExternalLootRate:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ZERO_EXTERNAL_LOOT
    rows = [row for row in raw if isinstance(row, Mapping)]
    if not rows:
        return ZERO_EXTERNAL_LOOT
    max_ts = max((_safe_nonneg_float(r.get("ts", r.get("battle_ts"))) for r in rows), default=0.0)
    eff_ref = ref_ts if ref_ts > 0.0 else max_ts
    cutoff = max(0.0, eff_ref - _TRAILING_WINDOW_HOURS * 3600.0) if eff_ref > 0.0 else 0.0
    acc = [0.0, 0.0, 0.0, 0.0]
    for row in rows:
        outcome = str(row.get("outcome") or "").strip().lower()
        if outcome and outcome not in ("win", "victory", "attacker_win"):
            continue
        b_ts = _safe_nonneg_float(row.get("ts", row.get("battle_ts")))
        if cutoff > 0.0 and b_ts > 0.0 and b_ts < cutoff:
            continue
        nested = row.get("loot")
        if isinstance(nested, Mapping):
            for idx, rk in enumerate(RESOURCE_KEYS):
                acc[idx] += _safe_nonneg_float(nested.get(rk))
        else:
            for idx, rk in enumerate(RESOURCE_KEYS):
                acc[idx] += _safe_nonneg_float(row.get(f"loot_{rk}", row.get(f"stolen_{rk}")))
    return (
        acc[0] / _TRAILING_WINDOW_HOURS,
        acc[1] / _TRAILING_WINDOW_HOURS,
        acc[2] / _TRAILING_WINDOW_HOURS,
        acc[3] / _TRAILING_WINDOW_HOURS,
    )


def extract_trailing_raid_loot_per_hour(
    state: object | None,
    *,
    discount: float = TRAILING_RAID_LOOT_DISCOUNT,
) -> ExternalLootRate:
    """Extract conservatively discounted trailing realized raid+recycle hourly loot from ``state.raid_stats``."""
    if state is None:
        return ZERO_EXTERNAL_LOOT
    rs_obj: object = (
        state.raid_stats if isinstance(state, _HasRaidStatsLike) else (state if isinstance(state, Mapping) else None)
    )
    if not isinstance(rs_obj, Mapping) or not rs_obj:
        return ZERO_EXTERNAL_LOOT
    eff_disc = _safe_nonneg_float(discount)
    if eff_disc <= 0.0:
        return ZERO_EXTERNAL_LOOT
    ref_ts = _safe_nonneg_float(state.timestamp) if isinstance(state, _HasTimestampLike) else 0.0

    raw_rate = ZERO_EXTERNAL_LOOT
    for candidate in (
        _extract_hourly_from_telemetry_map(rs_obj.get("realized_loot_hourly")),
        _extract_hourly_from_telemetry_map(rs_obj.get("attack_telemetry")),
        sanitize_external_loot_tuple(rs_obj.get("baseline_hourly_loot")),
        sanitize_external_loot_tuple(rs_obj.get("hourly_loot")),
        _extract_hourly_from_loot_recycle(rs_obj.get("loot_recycle_hourly")),
        _extract_hourly_from_battle_reports(rs_obj.get("battle_reports"), ref_ts=ref_ts),
    ):
        if any(v > 0.0 for v in candidate):
            raw_rate = candidate
            break
    return (
        raw_rate[0] * eff_disc,
        raw_rate[1] * eff_disc,
        raw_rate[2] * eff_disc,
        raw_rate[3] * eff_disc,
    )


def resolve_external_raid_loot_per_hour(
    state: object | None,
    cfg: Mapping[str, object] | None,
) -> ExternalLootRate:
    """Resolve active ``(pig_iron, direct_metal, kryptonite, spice)/h`` from explicit ``cfg`` or trailing telemetry."""
    if isinstance(cfg, Mapping):
        explicit = sanitize_external_loot_tuple(cfg.get("external_raid_loot_per_hour"))
        if any(v > 0.0 for v in explicit):
            return explicit
        if safe_cfg_bool(cfg.get("include_trailing_raid_loot"), False):
            return extract_trailing_raid_loot_per_hour(state)
    return ZERO_EXTERNAL_LOOT


def compute_external_limit_offset(
    ext_rate: ExternalLootRate,
    cost_resources: tuple[str, ...],
    ship_cost: FloatArray,
    hours_per_month: float,
) -> FloatArray:
    """Compute additive monthly ship-limit offsets for direct external resources (last column = 0 shipyards)."""
    offset = np.zeros(len(cost_resources) + 1, dtype=np.float64)
    for idx, (res, cost) in enumerate(zip(cost_resources, ship_cost.tolist(), strict=True)):
        if float(cost) > 0.0:
            offset[idx] = float(ext_rate[RESOURCE_KEYS.index(res)]) * float(hours_per_month) / float(cost)
    return offset


def compute_empire_external_totals(
    ext_rate: ExternalLootRate,
    net_per_hour: FloatArray,
    planet_limits: FloatArray,
    spare_pig_wanted: FloatArray,
    spare_metal_cap: FloatArray,
    *,
    cost_resources: tuple[str, ...],
    ship_cost: FloatArray,
    hours_per_month: float,
) -> tuple[FloatArray, FloatArray, FloatArray]:
    """Combine mine totals with external loot: direct Metal bypasses 2:1 smelting; external Pig uses spare furnaces."""
    ext_p, ext_m, ext_k, ext_s = ext_rate
    tot_spare_p: FloatArray = np.asarray(spare_pig_wanted.sum(axis=1), dtype=np.float64)
    tot_spare_m: FloatArray = np.asarray(spare_metal_cap.sum(axis=1), dtype=np.float64)
    ext_p_smelted: FloatArray = np.asarray(np.minimum(ext_p, tot_spare_p), dtype=np.float64)
    ext_m_from_pig: FloatArray = np.asarray(
        np.where(tot_spare_p > 0.0, tot_spare_m * (ext_p_smelted / np.maximum(tot_spare_p, 1e-12)), 0.0),
        dtype=np.float64,
    )
    ext_p_left: FloatArray = np.asarray(ext_p - ext_p_smelted, dtype=np.float64)

    emp_net: FloatArray = np.asarray(net_per_hour.sum(axis=1), dtype=np.float64).copy()
    emp_net[:, 0] += ext_p_left
    emp_net[:, 1] += ext_m_from_pig + ext_m
    emp_net[:, 2] += ext_k
    emp_net[:, 3] += ext_s

    emp_limits: FloatArray = np.stack(
        [
            *(
                emp_net[:, RESOURCE_KEYS.index(res)] * float(hours_per_month) / float(cost)
                for res, cost in zip(cost_resources, ship_cost.tolist(), strict=True)
            ),
            planet_limits[:, :, -1].sum(axis=1),
        ],
        axis=1,
    )
    return emp_net, emp_limits, ext_p_smelted


def attach_sim_external_totals(
    outcome: dict[str, FloatArray | IntArray | BoolArray],
    ext_rate: ExternalLootRate,
    *,
    pig_iron_wanted: FloatArray,
    smelting_ratio: FloatArray,
    metal_cap: FloatArray,
    net_metal: FloatArray,
    cost_resources: tuple[str, ...],
    ship_cost: FloatArray,
    hours_per_month: float,
) -> None:
    """Attach empire-level external loot totals onto a whole-empire ``simulate()`` result dictionary."""
    spare_pig = np.maximum(0.0, pig_iron_wanted - pig_iron_wanted * smelting_ratio)
    spare_metal = np.maximum(0.0, metal_cap - net_metal)
    emp_net, emp_lim, ext_pig_sm = compute_empire_external_totals(
        ext_rate,
        np.asarray(outcome["planet_net_per_hour"], dtype=np.float64),
        np.asarray(outcome["planet_limits"], dtype=np.float64),
        spare_pig,
        spare_metal,
        cost_resources=cost_resources,
        ship_cost=ship_cost,
        hours_per_month=hours_per_month,
    )
    outcome["empire_net_per_hour"] = emp_net
    outcome["empire_limits"] = emp_lim
    outcome["external_pig_smelted_per_hour"] = ext_pig_sm


def _bottleneck_label(limit_names: tuple[str, ...], totals: FloatArray) -> str:
    min_lim = float(totals.min())
    return ", ".join(str(name) for name, val in zip(limit_names, totals.tolist(), strict=True) if float(val) == min_lim)


def attach_external_loot_summary(
    result: dict[str, object],
    model: _ExtLootModelLike,
    levels: IntArray,
) -> None:
    """Attach external raid-loot and combined-vs-mine-only summary fields when external loot is non-zero."""
    if not model.has_external_loot:
        return
    sim = model.simulate(levels[None])
    mine_totals = np.asarray(sim["planet_limits"], dtype=np.float64)[0].sum(axis=0)
    comb_totals = model.empire_limits(sim)[0]
    emp_net = model.empire_net_per_hour(sim)[0]
    raw_smelted = sim.get("external_pig_smelted_per_hour")
    ext_pig_smelted = (
        float(np.asarray(raw_smelted, dtype=np.float64)[0]) if isinstance(raw_smelted, np.ndarray) else 0.0
    )

    mine_ships = float(mine_totals.min())
    comb_ships = float(comb_totals.min())
    mine_bn = _bottleneck_label(model.limit_names, mine_totals)
    comb_bn = _bottleneck_label(model.limit_names, comb_totals)

    summary = result.get("summary")
    if isinstance(summary, dict):
        summary["external_loot_per_hour"] = external_loot_dict(model.external_loot_per_hour, include_spice_eq=True)
        summary["mine_only_ships_per_month"] = round(mine_ships, 2)
        summary["mine_only_limiting_factor"] = mine_bn
        summary["combined_ships_per_month"] = round(comb_ships, 2)
        summary["combined_limiting_factor"] = comb_bn
        summary["external_pig_iron_smelted_per_hour"] = round(ext_pig_smelted, 1)
        summary["pig_iron_left_over_per_month"] = round(float(emp_net[0]) * float(model.hours_per_month), 1)
    inputs = result.get("inputs")
    if isinstance(inputs, dict):
        inputs["external_loot_per_hour"] = external_loot_dict(model.external_loot_per_hour, include_spice_eq=False)


__all__ = [
    "EXTERNAL_LOOT_PARAM_KEYS",
    "TRAILING_RAID_LOOT_DISCOUNT",
    "ZERO_EXTERNAL_LOOT",
    "ExternalLootRate",
    "attach_external_loot_summary",
    "attach_sim_external_totals",
    "compute_empire_external_totals",
    "compute_external_limit_offset",
    "external_loot_dict",
    "extract_trailing_raid_loot_per_hour",
    "normalize_external_raid_loot",
    "resolve_external_raid_loot_per_hour",
    "sanitize_external_loot_tuple",
]
