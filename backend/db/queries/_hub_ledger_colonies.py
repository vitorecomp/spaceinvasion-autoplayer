"""Colony aggregation, empire spend shares, and hub convoy lane builders."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
import re

from backend.core.catalog import BUILDING_BY_ID, building_cost, resolve_unit
from backend.db.queries._hub_ledger_actions import SpendEvent, TransportEvent
from backend.db.queries._hub_ledger_inflow import RES_KEYS, copy_res, zero_res
from backend.db.queries._hub_ledger_snaps import (
    LootReturnEvent,
    PlanetSnapRow,
    eval_planet_stocks_at,
    integrate_planet_mines,
)

_MKS_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")
_KEEPS_FOR_RE = re.compile(r"\bkeeps\s+\S+\s+for\s+([^\[\(;]+)", re.IGNORECASE)
_NAME_LVL_RE = re.compile(r"^(.*?)\s+(\d+)$")
_BUILDING_KEY_BY_SLUG: dict[str, int] = {
    str(info.get("slug") or ""): bkey for bkey, info in BUILDING_BY_ID.items() if isinstance(info, Mapping)
}

_SPEND_CATS: tuple[str, ...] = ("starbases", "builds", "research", "transmitters", "other_ships")
_COLONY_TOTAL_KEYS: tuple[str, ...] = (
    "stock_start",
    "stock_end",
    "sent_to_hub",
    "received_from_hub",
    "builds_paid",
    "research_paid",
    "ships_built",
    "colony_transports_out",
    "colony_transports_in",
    "loot_and_recycle",
    "fuel",
    "residual_production",
    "mines_est",
)


def add_res_into(dst: dict[str, int], src: Mapping[str, int]) -> None:
    """Accumulate 4-resource integer values in place."""
    for rk in RES_KEYS:
        dst[rk] += int(src.get(rk, 0))


def _build_colony_entry(
    *,
    pid: int,
    hub_pid: int,
    since_ts: float,
    until_ts: float,
    snaps: Sequence[PlanetSnapRow],
    coords: str,
    name: str,
    loots: Sequence[LootReturnEvent],
    spends: Sequence[SpendEvent],
    transports: Sequence[TransportEvent],
    fuel_events: Sequence[tuple[float, int]],
    default_r1: int,
    speedup: float,
) -> dict[str, object]:
    st_s = eval_planet_stocks_at(snaps, since_ts)
    st_e = eval_planet_stocks_at(snaps, until_ts)
    sent_hub, recv_hub, c_out, c_in = zero_res(), zero_res(), zero_res(), zero_res()
    for tr in transports:
        if tr.orig_pid == pid and since_ts <= tr.ts < until_ts:
            add_res_into(sent_hub if tr.dest_pid == hub_pid else c_out, tr.cargo)
        if tr.dest_pid == pid and since_ts <= tr.arr_ts < until_ts:
            add_res_into(recv_hub if tr.orig_pid == hub_pid else c_in, tr.cargo)

    b_paid, r_paid, sh_paid, idt_in = zero_res(), zero_res(), zero_res(), zero_res()
    for sp in spends:
        if sp.planet_id != pid or not (since_ts <= sp.ts < until_ts):
            continue
        if sp.category == "builds":
            add_res_into(b_paid, sp.spend)
        elif sp.category == "research":
            add_res_into(r_paid, sp.spend)
        elif sp.category in ("starbases", "transmitters", "other_ships"):
            add_res_into(sh_paid, sp.spend)
        elif sp.category == "transmitter_win":
            add_res_into(idt_in, sp.spend)

    loot_in = dict(idt_in)
    for lt in loots:
        if lt.origin_pid == pid and since_ts <= lt.return_ts < until_ts:
            add_res_into(loot_in, lt.resources)
    fuel_s = sum(amt for ts_f, amt in fuel_events if since_ts <= ts_f < until_ts)
    fuel = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": fuel_s}
    mines_f = integrate_planet_mines(snaps, t_lo=since_ts, t_hi=until_ts, default_r1=default_r1, speedup=speedup)
    mines_est = {rk: int(round(mines_f[rk])) for rk in RES_KEYS}
    residual = {
        rk: (
            (st_e[rk] - st_s[rk])
            + sent_hub[rk]
            - recv_hub[rk]
            + b_paid[rk]
            + r_paid[rk]
            + sh_paid[rk]
            + c_out[rk]
            - c_in[rk]
            - loot_in[rk]
            + fuel[rk]
        )
        for rk in RES_KEYS
    }
    return {
        "planet_id": pid,
        "coords": coords,
        "name": name,
        "stock_start": st_s,
        "stock_end": st_e,
        "sent_to_hub": sent_hub,
        "received_from_hub": recv_hub,
        "builds_paid": b_paid,
        "research_paid": r_paid,
        "ships_built": sh_paid,
        "colony_transports_out": c_out,
        "colony_transports_in": c_in,
        "loot_and_recycle": loot_in,
        "fuel": fuel,
        "residual_production": residual,
        "mines_est": mines_est,
    }


def build_colonies_section(
    *,
    hub_pid: int,
    since_ts: float,
    until_ts: float,
    by_pid: Mapping[int, Sequence[PlanetSnapRow]],
    meta: Mapping[int, tuple[str, str]],
    loots: Sequence[LootReturnEvent],
    spends: Sequence[SpendEvent],
    transports: Sequence[TransportEvent],
    fuel_by_pid: Mapping[int, Sequence[tuple[float, int]]],
    default_r1: int,
    speedup: float,
) -> dict[str, object]:
    """Build Section 2 aggregate and per-colony resource flow breakdown."""
    colony_pids: set[int] = {pid for pid in meta if pid != hub_pid}
    for sp in spends:
        if sp.planet_id > 0 and sp.planet_id != hub_pid:
            colony_pids.add(sp.planet_id)
    for tr in transports:
        if tr.orig_pid > 0 and tr.orig_pid != hub_pid and since_ts <= tr.ts < until_ts:
            colony_pids.add(tr.orig_pid)
        if tr.dest_pid > 0 and tr.dest_pid != hub_pid and since_ts <= tr.arr_ts < until_ts:
            colony_pids.add(tr.dest_pid)

    rows: list[dict[str, object]] = []
    totals: dict[str, dict[str, int]] = {k: zero_res() for k in _COLONY_TOTAL_KEYS}
    for pid in sorted(colony_pids, key=lambda p: (meta.get(p, ("99:999:99", ""))[0], p)):
        coords, name = meta.get(pid, ("", f"#{pid}"))
        entry = _build_colony_entry(
            pid=pid,
            hub_pid=hub_pid,
            since_ts=since_ts,
            until_ts=until_ts,
            snaps=by_pid.get(pid, ()),
            coords=coords,
            name=name,
            loots=loots,
            spends=spends,
            transports=transports,
            fuel_events=fuel_by_pid.get(pid, ()),
            default_r1=default_r1,
            speedup=speedup,
        )
        rows.append(entry)
        for k in _COLONY_TOTAL_KEYS:
            add_res_into(totals[k], entry[k])  # type: ignore[arg-type]
    return {"totals": totals, "by_colony": rows}


def build_spend_shares_section(spends: Sequence[SpendEvent], *, hub_pid: int) -> dict[str, object]:
    """Build Section 4 empire spend totals and % shares across ship/build/research categories."""
    cats = {c: zero_res() for c in _SPEND_CATS}
    builds_split = {"hub": zero_res(), "colonies": zero_res()}
    for sp in spends:
        if sp.category not in cats:
            continue
        add_res_into(cats[sp.category], sp.spend)
        if sp.category == "builds":
            add_res_into(builds_split["hub" if sp.planet_id == hub_pid else "colonies"], sp.spend)

    totals = {rk: sum(cats[c][rk] for c in _SPEND_CATS) for rk in RES_KEYS}
    shares_pct: dict[str, dict[str, float]] = {}
    for rk in RES_KEYS:
        denom = max(1, totals[rk])
        shares_pct[rk] = {c: round(100.0 * cats[c][rk] / denom, 2) if totals[rk] > 0 else 0.0 for c in _SPEND_CATS}
    return {"by_category": cats, "builds_split": builds_split, "total_spent": totals, "shares_pct": shares_pct}


def _step_reserve_vector(reason: str) -> dict[str, int] | None:
    if not reason or not (m := _KEEPS_FOR_RE.search(reason)):
        return None
    if not (m_lvl := _NAME_LVL_RE.match(m.group(1).strip())):
        return None
    unit = resolve_unit("buildings", m_lvl.group(1).strip())
    slug = str(unit.get("slug") or "") if isinstance(unit, Mapping) else ""
    if not (bkey := _BUILDING_KEY_BY_SLUG.get(slug)):
        return None
    cost = building_cost(bkey, int(m_lvl.group(2)))
    return {rk: max(0, int(cost.get(rk, 0))) for rk in RES_KEYS}


def _post_convoy_stocks(conv: TransportEvent, snaps: Sequence[PlanetSnapRow]) -> dict[str, int] | None:
    if not snaps:
        return None
    ts_list = [s.ts for s in snaps]
    idx_pre = bisect_right(ts_list, conv.ts) - 1
    pre = snaps[idx_pre] if idx_pre >= 0 and (conv.ts - snaps[idx_pre].ts) <= 1_200.0 else None
    pre2 = snaps[idx_pre - 1] if idx_pre >= 1 else None
    idx_post = bisect_left(ts_list, conv.ts)
    post = snaps[idx_post] if idx_post < len(snaps) and (snaps[idx_post].ts - conv.ts) <= 600.0 else None
    if pre is not None:
        dt_pre = conv.ts - pre.ts
        load_mks = sum(conv.cargo[rk] for rk in _MKS_KEYS)
        underflow = any(pre.stocks[rk] < conv.cargo[rk] for rk in _MKS_KEYS if conv.cargo[rk] > 0)
        dropped_pre2 = (
            pre2 is not None
            and load_mks > 0
            and sum(max(0, pre2.stocks[rk] - pre.stocks[rk]) for rk in _MKS_KEYS) >= int(0.7 * load_mks)
        )
        no_drop_to_post = (
            post is not None
            and load_mks > 0
            and sum(max(0, pre.stocks[rk] - post.stocks[rk]) for rk in _MKS_KEYS) < int(0.4 * load_mks)
        )
        if underflow or (dt_pre <= 30.0 and (dropped_pre2 or no_drop_to_post)):
            return copy_res(pre.stocks)
        return {rk: max(0, pre.stocks[rk] - conv.cargo[rk]) for rk in RES_KEYS}
    return copy_res(post.stocks) if post is not None else None


def _convoy_left_above_reserve(conv: TransportEvent, snaps: Sequence[PlanetSnapRow]) -> int | None:
    if conv.reserve_stated is None or (post := _post_convoy_stocks(conv, snaps)) is None:
        return None
    return max(0, sum(post[rk] for rk in _MKS_KEYS) - conv.reserve_stated)


def _convoy_row_and_totals(
    conv: TransportEvent,
    *,
    by_pid: Mapping[int, Sequence[PlanetSnapRow]],
    meta: Mapping[int, tuple[str, str]],
    post_left_tot: dict[str, int],
    step_resv_tot: dict[str, int],
    left_above_step_tot: dict[str, int],
) -> tuple[dict[str, object], int | None]:
    snaps = by_pid.get(conv.orig_pid, ())
    post_stocks = _post_convoy_stocks(conv, snaps)
    left_above = (
        max(0, sum(post_stocks[rk] for rk in _MKS_KEYS) - conv.reserve_stated)
        if post_stocks is not None and conv.reserve_stated is not None
        else None
    )
    left_above_step: dict[str, int] | None = None
    if post_stocks is not None:
        add_res_into(post_left_tot, post_stocks)
        if (step_vec := _step_reserve_vector(conv.reason)) is not None:
            add_res_into(step_resv_tot, step_vec)
            left_above_step = {rk: max(0, post_stocks[rk] - step_vec[rk]) for rk in RES_KEYS}
            add_res_into(left_above_step_tot, left_above_step)
    load_tot = sum(conv.cargo.values())
    fill_pct = round(100.0 * load_tot / conv.cargo_capacity, 2) if conv.cargo_capacity > 0 else None
    coords, name = meta.get(conv.orig_pid, (conv.orig_coords, f"#{conv.orig_pid}"))
    row: dict[str, object] = {
        "ts": conv.ts,
        "arr_ts": conv.arr_ts,
        "origin_planet_id": conv.orig_pid,
        "origin_coords": coords or conv.orig_coords,
        "origin_name": name,
        "hulls": dict(conv.ships),
        "cargo_capacity": conv.cargo_capacity,
        "load_total": load_tot,
        "fill_pct": fill_pct,
        "cargo": dict(conv.cargo),
        "reserve_stated": conv.reserve_stated,
        "left_above_reserve": left_above,
        "post_stocks": post_stocks,
        "left_above_step": left_above_step,
    }
    return row, left_above


def build_convoy_lane_section(
    *,
    hub_pid: int,
    since_ts: float,
    until_ts: float,
    transports: Sequence[TransportEvent],
    by_pid: Mapping[int, Sequence[PlanetSnapRow]],
    meta: Mapping[int, tuple[str, str]],
) -> dict[str, object]:
    """Build Section 5 hub convoy counts, hull capacity, fill %, and left-above-reserve metrics."""
    dispatched = [
        tr
        for tr in transports
        if tr.tag == "hub_convoy" and tr.orig_pid != hub_pid and tr.dest_pid == hub_pid and since_ts <= tr.ts < until_ts
    ]
    delivered_tot = zero_res()
    for tr in transports:
        if (
            tr.tag == "hub_convoy"
            and tr.orig_pid != hub_pid
            and tr.dest_pid == hub_pid
            and since_ts <= tr.arr_ts < until_ts
        ):
            add_res_into(delivered_tot, tr.cargo)

    hull_totals: dict[str, int] = {}
    dispatched_tot, post_left_tot, step_resv_tot, left_above_step_tot = zero_res(), zero_res(), zero_res(), zero_res()
    cap_sum, load_sum = 0, 0
    fill_samples: list[float] = []
    left_samples: list[int] = []
    items: list[dict[str, object]] = []
    for conv in dispatched:
        add_res_into(dispatched_tot, conv.cargo)
        load_sum += sum(conv.cargo.values())
        cap_sum += conv.cargo_capacity
        for sk, cnt in conv.ships.items():
            hull_totals[sk] = hull_totals.get(sk, 0) + cnt
        row, left_above = _convoy_row_and_totals(
            conv,
            by_pid=by_pid,
            meta=meta,
            post_left_tot=post_left_tot,
            step_resv_tot=step_resv_tot,
            left_above_step_tot=left_above_step_tot,
        )
        if isinstance(row["fill_pct"], float):
            fill_samples.append(row["fill_pct"])
        if left_above is not None:
            left_samples.append(left_above)
        items.append(row)

    n_conv = len(dispatched)
    return {
        "convoy_count": n_conv,
        "hull_totals": hull_totals,
        "total_cargo_loaded": load_sum,
        "total_cargo_capacity": cap_sum,
        "avg_cargo_capacity_per_convoy": round(cap_sum / n_conv, 1) if n_conv else 0.0,
        "avg_load_per_convoy": round(load_sum / n_conv, 1) if n_conv else 0.0,
        "overall_fill_pct": round(100.0 * load_sum / cap_sum, 2) if cap_sum > 0 else None,
        "mean_convoy_fill_pct": round(sum(fill_samples) / len(fill_samples), 2) if fill_samples else None,
        "dispatched_to_hub": dispatched_tot,
        "delivered_to_hub": delivered_tot,
        "convoys_with_reserve": len(left_samples),
        "total_left_above_reserve": sum(left_samples),
        "avg_left_above_reserve": round(sum(left_samples) / len(left_samples), 1) if left_samples else None,
        "post_convoy_left_totals": post_left_tot,
        "step_reserve_totals": step_resv_tot,
        "left_above_step_totals": left_above_step_tot,
        "left_above_step_mk": left_above_step_tot["metal"] + left_above_step_tot["kryptonite"],
        "convoys": items,
    }


__all__ = [
    "add_res_into",
    "build_colonies_section",
    "build_convoy_lane_section",
    "build_spend_shares_section",
]
