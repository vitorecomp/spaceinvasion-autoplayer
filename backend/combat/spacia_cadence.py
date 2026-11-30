"""Spacia net yield per Transmitter-hour ranking and refill-gated attack cadence helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import normalize_coords
from backend.combat.fuel import estimate_escape_fuel_spice

SPACIA_REFILL_MAP_KEY = "spacia_refill_rph_by_coords"
SPACIA_CADENCE_HOLD_TAG = "[Hold: Spacia 1/24h until refill supports more]"


def ship_tx_equivalent(ships: Mapping[str, int], *, miner_spec_level: int = 0) -> float:
    """Express fleet capacity in Transmitter (`s3`) hull equivalents."""
    tx_cap = max(1, fleet_cargo_capacity({"s3": 1}, miner_spec_level=miner_spec_level))
    total_cap = fleet_cargo_capacity(ships, miner_spec_level=miner_spec_level)
    if total_cap > 0:
        return max(1.0, float(total_cap) / float(tx_cap))
    return float(max(1, sum(max(0, int(qty)) for qty in ships.values())))


def extract_spacia_refill_map(stats_sources: Sequence[Mapping[str, object]]) -> Mapping[str, float] | None:
    """Return `{coords: rph}` if any stats source provides measured Spacia refill telemetry, else `None`."""
    for src in stats_sources:
        if not isinstance(src, Mapping) or SPACIA_REFILL_MAP_KEY not in src:
            continue
        raw = src.get(SPACIA_REFILL_MAP_KEY)
        if not isinstance(raw, Mapping):
            return {}
        out: dict[str, float] = {}
        for coords, val in raw.items():
            norm = normalize_coords(str(coords))
            if not norm or isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            rate = float(val)
            if rate > 0.0:
                out[norm] = max(out.get(norm, 0.0), rate)
        return out
    return None


def compute_net_loot_per_tx_hour(
    weighted_res: float,
    ships: Mapping[str, int],
    *,
    origin_coords: str,
    target_coords: str,
    flight_s: float,
    researches: Mapping[str, int] | None = None,
    page_cost_res: float = 0.0,
    miner_spec_level: int = 0,
) -> float:
    """Return weighted net loot per Transmitter-hour after round-trip Spice fuel and page price."""
    fuel_spice = float(
        estimate_escape_fuel_spice(
            ships,
            origin_coords=origin_coords,
            dest_coords=target_coords,
            researches=researches,
        )
    )
    net_loot = float(weighted_res) - fuel_spice - max(0.0, float(page_cost_res))
    tx_equiv = ship_tx_equivalent(ships, miner_spec_level=miner_spec_level)
    hours = max(1.0 / 3600.0, float(flight_s) / 3600.0)
    return net_loot / (tx_equiv * hours)


def spacia_multi_attack_supported(
    *,
    is_spacia: bool,
    attacks_24h: int,
    target_coords: str,
    spacia_refill_rph: Mapping[str, float] | None,
    ref_plunder_pct: int,
    flight_s: float,
    ships: Mapping[str, int],
    origin_coords: str,
    researches: Mapping[str, int] | None = None,
    page_cost_res: float = 0.0,
    rph_floor: float = 0.0,
    miner_spec_level: int = 0,
) -> bool:
    """Allow 1/24h on Spacia by default; unlock >1/24h only when measured refill supports net profit."""
    if not is_spacia or attacks_24h < 1:
        return True
    if spacia_refill_rph is None:
        return False
    norm = normalize_coords(target_coords)
    rate_rph = float(spacia_refill_rph.get(norm, 0.0))
    if rate_rph <= 0.0:
        return False
    interval_h = 24.0 / float(attacks_24h + 1)
    expected_plunder = rate_rph * interval_h * (max(1, int(ref_plunder_pct)) / 100.0)
    net_per_tx_h = compute_net_loot_per_tx_hour(
        expected_plunder,
        ships,
        origin_coords=origin_coords,
        target_coords=target_coords,
        flight_s=flight_s,
        researches=researches,
        page_cost_res=page_cost_res,
        miner_spec_level=miner_spec_level,
    )
    if net_per_tx_h <= 0.0:
        return False
    hours = max(1.0 / 3600.0, float(flight_s) / 3600.0)
    fuel_spice = float(
        estimate_escape_fuel_spice(ships, origin_coords=origin_coords, dest_coords=target_coords, researches=researches)
    )
    cycle_net_rph = (expected_plunder - fuel_spice - max(0.0, float(page_cost_res))) / hours
    return cycle_net_rph >= max(0.0, float(rph_floor))
