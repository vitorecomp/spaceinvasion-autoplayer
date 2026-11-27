"""Leaf helpers for hub surplus convoy parsing, formatting, and P1 commitment accounting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.combat.flight import format_flight_duration
from backend.core import catalog
from backend.core.model import PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import TRANSPORT_HULL_NAMING_ORDER
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str

HUB_CONVOY_PREFIX: str = "Hub convoy:"
HUB_CONVOY_SPICE_FULL_PCT: int = 95
_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
_ALLOWED_HULL_KEYS: frozenset[str] = frozenset({"s1", "s2", "s3", "s11"})


def is_hub_convoy_action(act: PlannedAction) -> bool:
    """Return True when `act` is a Hub surplus convoy `TRANSPORT` action."""
    return act.kind == "TRANSPORT" and _safe_strategy_str(act.reason).startswith(HUB_CONVOY_PREFIX)


def hub_convoy_reason_ships(reason: object) -> dict[str, int]:
    """Parse ``Nx sK`` hull counts from a Hub convoy reason string."""
    out: dict[str, int] = {}
    for qty_s, sk_raw in _SHIP_TOKEN_RE.findall(_safe_strategy_str(reason)):
        qty = _safe_strategy_int(qty_s, 0)
        sk = sk_raw.lower()
        if qty > 0 and sk in _ALLOWED_HULL_KEYS:
            out[sk] = out.get(sk, 0) + qty
    return out


def _fmt_convoy_amt(value: int) -> str:
    val = max(0, int(value))
    return f"{val / 1_000_000.0:.1f}M" if val >= 100_000 else (f"{val / 1_000.0:.1f}k" if val >= 1_000 else str(val))


def _planet_next_build_label(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> str:
    for act in existing_plan:
        if act.planet_id != planet.planet_id or act.priority not in ("P0", "P1"):
            continue
        if act.kind not in ("BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP") or act.cost.is_zero():
            continue
        tname = _safe_strategy_str(act.target_name).strip()
        if not tname:
            continue
        if act.kind == "BUILD_SHIP" and act.target_level is not None and act.target_level > 0:
            return f"{int(act.target_level)}x {tname}"
        if act.target_level is not None and act.target_level > 0:
            return f"{tname} {int(act.target_level)}"
        return tname
    if isinstance(priority_resource_need, Mapping) and isinstance(
        raw := priority_resource_need.get(planet.planet_id), Mapping
    ):
        lbl = _safe_strategy_str(raw.get("label")).strip()
        if lbl:
            return lbl
    return ""


def _collect_p1_transport_commitments(
    p1_transports: Sequence[PlannedAction],
) -> tuple[dict[int, dict[str, int]], dict[int, list[int]]]:
    ships_by_pid: dict[int, dict[str, int]] = {}
    res_by_pid: dict[int, list[int]] = {}
    for act in p1_transports:
        if act.kind != "TRANSPORT" or act.planet_id <= 0:
            continue
        buf = res_by_pid.setdefault(act.planet_id, [0, 0, 0, 0])
        for i, rk in enumerate(_RESOURCE_KEYS):
            buf[i] += max(0, _safe_strategy_int(getattr(act.cost, rk, 0), 0))
        if parsed_ships := hub_convoy_reason_ships(act.reason):
            s_buf = ships_by_pid.setdefault(act.planet_id, {})
            for sk, qty in parsed_ships.items():
                s_buf[sk] = s_buf.get(sk, 0) + qty
    return ships_by_pid, res_by_pid


def convoy_usable_capacity(raw_cap: int, fuel_reserve: int) -> int:
    """Return cargo capacity after subtracting convoy fuel headroom (`min(cap//10, max(fuel_reserve, 3%))`)."""
    cap = max(0, int(raw_cap))
    if cap <= 0:
        return 0
    return max(0, cap - min(cap // 10, max(int(fuel_reserve), int(cap * 0.03))))


def min_raw_cap_for_usable(min_load: int, fuel_reserve: int) -> int:
    """Return the smallest raw fleet capacity whose `convoy_usable_capacity` is at least `min_load`."""
    need = max(0, int(min_load))
    if need <= 0:
        return 0
    return max(min(need + max(0, int(fuel_reserve)), -(-need * 10 // 9)), -(-need * 100 // 97))


def convoy_relieves_capped_storage(planet: PlanetState, cargo: Resources, warn_ratio: float) -> bool:
    """Return True when `cargo` removes any resource sitting at or above `warn_ratio` of warehouse storage."""
    for rk in ("metal", "kryptonite", "spice"):
        if _safe_strategy_int(getattr(cargo, rk, 0), 0) <= 0:
            continue
        sto = _safe_strategy_int(getattr(planet.storage, rk, 0), 0)
        if sto > 0 and _safe_strategy_int(getattr(planet.resources, rk, 0), 0) >= sto * warn_ratio:
            return True
    return False


def _build_convoy_reason(
    load_res: Resources,
    load_tot: int,
    norm_orig: str,
    kept_total: int,
    build_label: str,
    spice_floor: int,
    chosen_ships: Mapping[str, int],
    *,
    flight_s: float = 0.0,
    rph: float = 0.0,
) -> str:
    parts = [
        f"{_fmt_convoy_amt(v)} {lbl}"
        for k, lbl in (("metal", "Metal"), ("kryptonite", "Kryptonite"), ("spice", "Spice"))
        if (v := getattr(load_res, k)) > 0
    ]
    keep_note = (
        f", keeps {_fmt_convoy_amt(kept_total)} for {build_label}"
        if build_label
        else f", keeps {_fmt_convoy_amt(spice_floor)} Spice floor"
    )
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    rph_note = (
        f" ({format_flight_duration(flight_s)} RT · {catalog.fmt_compact_int(round(rph), grouped=True)} res/h)"
        if (flight_s > 0.0 and rph > 0.0)
        else ""
    )
    return (
        f"{HUB_CONVOY_PREFIX} {_fmt_convoy_amt(load_tot)} ({', '.join(parts)}) "
        f"from [{norm_orig}]{keep_note} [{ship_desc}]{rph_note}"
    )
