#!/usr/bin/env python3
"""Read-only per-UTC-day mission scoreboard and gate/page economics from PostgreSQL.

Reports, for each UTC day in `[--since, --until)` (default: last `--days 7` UTC days) plus a
window-level gate-economics header:
  1. Starbases ordered, finished, docked, and idle-funded shipyard hours (G1)
  2. Raid loot, battle wins/losses, and executed ATTACK launches
  3. Builder-wait share per colony and what resource was missing (G3)
  4. Pages by purpose, folding uncounted `GalaxyStepper` system loads into `galaxy` (G2)
  5. Gates, clipped hours stopped, resume-to-first-action latency, resources lost/gate, & page cost (G2)
  6. Fleet slots by class (`high` / `low` / `max_slots`) and mission breakdown
  7. Hub loans vs Hub convoys (flights, cargo, and 6h return churn)
  8. Settings changed by hand vs automatic hot-reload hydrations, plus clean-day streak (G5)

With `--gate-cost`, prints one line per gate check (exposure, landed assets, fleet loss,
post-clear wave) and UTC day vs night (`23:00-06:00` UTC) totals.

Exit codes: 0 scoreboard printed, 1 connection or SQL error, 2 bad arguments.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import datetime as dt
import json
import logging
import math
from pathlib import Path
import sys
from typing import Protocol

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import _mission_scoreboard_fleet as _msfl  # noqa: E402
from scripts import mission_scoreboard_economy as _mse  # noqa: E402
from scripts import mission_scoreboard_furnace as _msf  # noqa: E402
from scripts import mission_scoreboard_rank as _msr  # noqa: E402
import scripts._mission_scoreboard_inbox as _msi  # noqa: E402
import scripts._mission_scoreboard_lock_hold as _lh_mod  # noqa: E402
from scripts._mission_scoreboard_metrics import (  # noqa: E402
    CHURN_RETURN_WINDOW_SECONDS,
    BattleRow,
    ColonySampleRow,
    ConfigHistoryRow,
    GateEventRow,
    LootBucketRow,
    RaidWaitRow,
    SlotSampleRow,
    StarbaseOrderRow,
    StarbaseSampleRow,
    TransportRow,
    build_utc_days,
    builder_waits_for_day,
    commander_flow_for_day,
    default_since_for_days,
    extract_manual_config_changes,
    galaxy_views_for_period,
    gate_economics_summary,
    hub_logistics_for_day,
    manual_settings_for_day,
    manual_settings_streak,
    pair_gate_intervals,
    parse_utc,
    raids_for_day,
    running_income_stats,
    slots_for_day,
    starbases_for_day,
)
from scripts._plan_outcomes_metrics import RESOURCES, PageSample, Period, SeriesRow  # noqa: E402
from scripts._scoreboard_battle_fallback import resolve_scoreboard_battles  # noqa: E402

LOG = logging.getLogger("mission_scoreboard")
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
_LEAD_SECONDS: float = 7200.0
_STARBASE_SHIP_ID: int = 16


class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


class _ConnLike(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> _CursorLike: ...


_f = _msf.safe_float
_num = _msf.fmt_num
_json_obj = _lh_mod.json_obj
_json_list = _msf.json_list
_json_safe = _msf.json_safe


def _json_float_map(value: object) -> dict[str, float]:
    return {k: _f(v, 0.0) for k, v in _json_obj(value).items()}


def _emit(line: str = "") -> None:
    sys.stdout.write(f"{line}\n")


def read_scoreboard_rows(conn: _ConnLike, lo: float, hi: float) -> dict[str, list[tuple[object, ...]]]:
    """Read every non-session PostgreSQL projection needed for `[lo, hi)` in a single pass."""
    span: Sequence[object] = (lo - _LEAD_SECONDS, hi)
    income_span: Sequence[object] = (min(lo - _LEAD_SECONDS, hi - 86_400.0), hi)
    exact: Sequence[object] = (lo, hi)
    act_span: Sequence[object] = (lo - _LEAD_SECONDS, hi + CHURN_RETURN_WINDOW_SECONDS)
    until_only: Sequence[object] = (hi,)
    queries: dict[str, tuple[str, Sequence[object]]] = {
        "series": (
            "SELECT recorded_at, active_builders, pig_iron_per_hour, metal_per_hour, kryptonite_per_hour, "
            "spice_per_hour FROM hourly_production_history WHERE recorded_at >= %s AND recorded_at < %s "
            "ORDER BY minute_bucket",
            income_span,
        ),
        "loot": (
            "SELECT hour_bucket, stolen_total, recycled_total FROM loot_recycle_hourly "
            "WHERE hour_bucket >= %s AND hour_bucket < %s ORDER BY hour_bucket",
            income_span,
        ),
        "battles": (
            "SELECT ts, coalesce(outcome, '') AS outcome, pig_iron, metal, kryptonite, spice, "
            "coalesce(attacker_lost_spice, 0) AS attacker_lost_spice, coalesce(rounds, 0) AS rounds, "
            "coalesce(target_coords, '') AS target_coords, coalesce(loot_spice_eq, 0.0) AS loot_spice_eq, "
            "coalesce(raw_text, '') AS raw_text FROM battle_reports WHERE ts >= %s AND ts < %s ORDER BY ts, id",
            exact,
        ),
        "actions": (
            "SELECT ts, kind, coalesce(planet_id, 0) AS planet_id, coalesce(planet_coords, '') AS planet_coords, "
            "coalesce(target_id, 0) AS target_id, coalesce(target_level, 0) AS target_level, "
            "coalesce(target_name, '') AS target_name, coalesce(reason, '') AS reason, "
            "details_json::text AS details_txt "
            "FROM action_history WHERE executed = 1 AND dry_run = 0 AND ts >= %s AND ts < %s ORDER BY ts, id",
            act_span,
        ),
        "empire_samples": (
            "SELECT ts, coalesce(empire_json->>'binding', '') AS binding, "
            "coalesce(empire_json->'runtime'->>'boot_id', '') AS boot_id, "
            "(empire_json->'pages'->'by_purpose')::text AS pages_txt, "
            "(empire_json->'starbases')::text AS starbases_txt, "
            "(empire_json->'starbase_shipyards')::text AS shipyards_txt, "
            "(empire_json->'slot_yardstick')::text AS yardstick_txt, "
            "(empire_json->'fleet')::text AS fleet_txt, "
            "(empire_json->'pages'->'galaxy_views'->'by_purpose')::text AS galaxy_pages_txt, "
            "furnaces_on, furnace_capacity_per_hour, metal_per_hour, "
            "(empire_json->'pages'->'fleet_views'->'by_purpose')::text AS fleet_pages_txt "
            "FROM plan_eval_samples WHERE ts >= %s AND ts < %s ORDER BY ts, id",
            span,
        ),
        "colony_samples": (
            "SELECT s.ts, coalesce((c->>'planet_id')::bigint, 0) AS planet_id, "
            "coalesce(c->>'coords', '') AS coords, coalesce(c->>'state', '') AS state, "
            "(c->'next'->'missing')::text AS missing_txt, (c->'stock')::text AS stock_txt, "
            "coalesce((c->'ships'->>'s16')::int, 0) AS s16 "
            "FROM plan_eval_samples s, jsonb_array_elements(s.colonies_json) c "
            "WHERE s.ts >= %s AND s.ts < %s ORDER BY s.ts, coalesce(c->>'coords', '')",
            span,
        ),
        "snapshot_starbases": (
            "SELECT s.ts, "
            "coalesce((SELECT sum(coalesce((pl->'ships'->>'s16')::int, 0)) "
            "FROM jsonb_array_elements(coalesce(s.state_json->'planets', '[]'::jsonb)) pl), 0) AS docked_s16, "
            "coalesce((SELECT sum(coalesce((fl->'ships'->>'s16')::int, 0)) "
            "FROM jsonb_array_elements(coalesce(s.state_json->'fleets', '[]'::jsonb)) fl "
            "WHERE coalesce((fl->>'is_hostile')::boolean, false) = false "
            "AND coalesce((fl->>'is_return')::boolean, false) = false), 0) AS inflight_s16, "
            "(s.state_json->'active_queues')::text AS queues_txt "
            "FROM state_snapshots s WHERE s.ts >= %s AND s.ts < %s ORDER BY s.ts, s.id",
            span,
        ),
        "gate_events": (
            "SELECT ts, kind FROM runtime_events "
            "WHERE kind IN ('gate_detected', 'gate_cleared', 'sweep_deferred_tick') AND ts < %s "
            "ORDER BY ts, id",
            until_only,
        ),
        "galaxy_scans": (
            "SELECT ts FROM galaxy_scan_history WHERE ts >= %s AND ts < %s ORDER BY ts",
            span,
        ),
        "config_history": (
            "SELECT id, ts, config_json::text FROM config_history WHERE ts < %s ORDER BY id",
            until_only,
        ),
        "lock_hold_stats": ("SELECT value FROM meta WHERE key = %s", ("lock_hold_stats",)),
        "inbox_sweep_events": _msi.inbox_sweep_query(exact),
        "economy_focus_samples": _mse.sample_query(span),
        "rank_snapshots": _msr.rank_snapshots_query((lo - 86_400.0, hi)),
    }
    return {name: conn.execute(sql, params).fetchall() for name, (sql, params) in queries.items()}


def _unpack_actions(
    raw_rows: Sequence[tuple[object, ...]],
) -> tuple[list[StarbaseOrderRow], list[float], list[float], list[float], list[RaidWaitRow], list[TransportRow]]:
    from backend.core.coords import extract_coords_from_text, normalize_coords

    sb_orders: list[StarbaseOrderRow] = []
    attack_ts: list[float] = []
    all_ts: list[float] = []
    non_sweep_ts: list[float] = []
    raid_waits: list[RaidWaitRow] = []
    transports: list[TransportRow] = []
    for row in raw_rows:
        ts = _f(row[0], 0.0)
        kind = str(row[1] or "").upper()
        pid = int(_f(row[2], 0.0))
        p_coords = str(row[3] or "")
        tid = int(_f(row[4], 0.0))
        tlvl = int(_f(row[5], 0.0))
        tname = str(row[6] or "")
        reason = str(row[7] or "")
        details = _json_obj(row[8])
        all_ts.append(ts)
        if kind != "SCAN_GALAXY":
            non_sweep_ts.append(ts)
        if kind == "ATTACK":
            attack_ts.append(ts)
            wait_s = _f(details.get("ready_wait_seconds"))
            if math.isfinite(wait_s) and wait_s >= 0.0:
                raid_waits.append((ts, wait_s))
        elif kind == "BUILD_SHIP":
            ship_id = int(_f(details.get("ship_id"), float(tid)))
            if ship_id == _STARBASE_SHIP_ID or "starbase" in tname.lower():
                qty = max(1, int(_f(details.get("quantity"), float(max(1, tlvl)))))
                sb_orders.append((ts, qty))
        elif kind == "TRANSPORT":
            plan = _json_obj(details.get("plan"))
            ptag = str(plan.get("tag") or "")
            preason = str(plan.get("reason") or "")
            if reason.startswith("Hub loan:") or ptag == "hub_lender" or preason.startswith("Hub loan:"):
                cls = "loan"
            elif reason.startswith("Hub convoy:") or ptag == "hub_convoy" or preason.startswith("Hub convoy:"):
                cls = "convoy"
            else:
                cls = "other"
            cost_raw = details.get("cost") if isinstance(details.get("cost"), Mapping) else plan.get("cost")
            cargo = _json_float_map(cost_raw)
            orig_c = normalize_coords(p_coords or extract_coords_from_text(preason) or extract_coords_from_text(reason))
            dest_c = normalize_coords(
                extract_coords_from_text(tname) or extract_coords_from_text(preason) or extract_coords_from_text(reason)
            )
            rt_s = _f(details.get("flight_seconds_round_trip"), 0.0)
            transports.append((ts, pid, orig_c, tid, dest_c, cls, cargo, rt_s))
    return sb_orders, attack_ts, all_ts, non_sweep_ts, raid_waits, transports


def _is_idle_funded_shipyard(
    sb_map: Mapping[str, object],
    sy_summary: Mapping[str, object],
    stocks_at_ts: Mapping[int, Mapping[str, float]],
    starbase_cost: Mapping[str, float],
) -> bool:
    phase = str(sb_map.get("phase") or "")
    if phase not in ("squadron", "sink"):
        return False
    raw_sys = sb_map.get("shipyards")
    if not isinstance(raw_sys, Sequence) or isinstance(raw_sys, (str, bytes)):
        return False
    stock_sb = _f(sy_summary.get("stock_starbases"), 0.0)
    for item in raw_sys:
        if not isinstance(item, Mapping) or int(_f(item.get("queued_s16"), 0.0)) > 0:
            continue
        pid = int(_f(item.get("planet_id"), 0.0))
        p_stock = stocks_at_ts.get(pid)
        if p_stock is not None:
            if all(p_stock.get(r, 0.0) >= starbase_cost.get(r, 0.0) for r in RESOURCES):
                return True
        elif bool(item.get("is_hub")) and stock_sb >= 1.0:
            return True
    return False


def _unpack_samples(
    empire_rows: Sequence[tuple[object, ...]],
    colony_rows: Sequence[tuple[object, ...]],
    snapshot_sb_rows: Sequence[tuple[object, ...]],
    starbase_cost: Mapping[str, float],
) -> tuple[
    list[tuple[float, str]],
    list[PageSample],
    list[StarbaseSampleRow],
    list[SlotSampleRow],
    list[ColonySampleRow],
]:
    stocks_by_ts: dict[float, dict[int, dict[str, float]]] = {}
    s16_by_ts: dict[float, int] = {}
    colonies: list[ColonySampleRow] = []
    for crow in colony_rows:
        cts = _f(crow[0], 0.0)
        pid = int(_f(crow[1], 0.0))
        coords = str(crow[2] or "")
        state = str(crow[3] or "")
        missing = _json_float_map(crow[4])
        stock = _json_float_map(crow[5])
        s16 = max(0, int(_f(crow[6], 0.0)))
        stocks_by_ts.setdefault(cts, {})[pid] = stock
        s16_by_ts[cts] = s16_by_ts.get(cts, 0) + s16
        colonies.append((cts, pid, coords, state, missing))

    bindings: list[tuple[float, str]] = []
    pages: list[PageSample] = []
    sb_samples: list[StarbaseSampleRow] = []
    slots: list[SlotSampleRow] = []
    for erow in empire_rows:
        ts = _f(erow[0], 0.0)
        bindings.append((ts, str(erow[1] or "")))
        if erow[3] is not None:
            pages.append((ts, str(erow[2] or ""), _json_float_map(erow[3])))
        sb_map = _json_obj(erow[4])
        sy_map = _json_obj(erow[5])
        if sb_map:
            idle_funded = _is_idle_funded_shipyard(sb_map, sy_map, stocks_by_ts.get(ts, {}), starbase_cost)
            sb_samples.append(
                (
                    ts,
                    int(_f(sb_map.get("docked"), 0.0)),
                    int(_f(sb_map.get("in_flight"), 0.0)),
                    int(_f(sb_map.get("queued"), 0.0)),
                    str(sb_map.get("phase") or ""),
                    idle_funded,
                )
            )
        elif ts in s16_by_ts:
            sb_samples.append((ts, s16_by_ts[ts], 0, 0, "waiting_research", False))

        ys_map = {k: _f(v) for k, v in _json_obj(erow[6]).items() if math.isfinite(_f(v))}
        fleet_map = _json_obj(erow[7])
        raw_missions = _json_obj(fleet_map.get("missions"))
        ms_counts: dict[str, float] = {}
        for m_name, m_val in raw_missions.items():
            m_obj = _json_obj(m_val)
            ms_counts[m_name] = _f(m_obj.get("fleets"), 0.0)
        slots.append((ts, ys_map, ms_counts))

    if not sb_samples and snapshot_sb_rows:
        from backend.core._inflight import parse_ship_counts_text

        for srow in snapshot_sb_rows:
            in_fl = int(_f(srow[2], 0.0))
            if in_fl <= 0 and len(srow) > 3 and srow[3]:
                raw_q = _json_list(srow[3])
                for q in raw_q:
                    if not isinstance(q, Mapping) or str(q.get("category") or "").lower() != "fleet":
                        continue
                    if bool(q.get("hostile", False)):
                        continue
                    det = str(q.get("detail") or "")
                    if det.strip().lower().startswith(("shipyard", "weapons factory")):
                        continue
                    in_fl += int(parse_ship_counts_text(det).get("s16", 0))
            sb_samples.append((_f(srow[0], 0.0), int(_f(srow[1], 0.0)), in_fl, 0, "", False))
    return bindings, pages, sb_samples, slots, colonies


def _unpack_battles_series_loot(
    conn: _ConnLike, raw: Mapping[str, Sequence[tuple[object, ...]]]
) -> tuple[list[SeriesRow], list[LootBucketRow], list[BattleRow], list[tuple[float, float]]]:
    series = [(_f(r[0]), int(_f(r[1])), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5])) for r in raw["series"]]
    loot_map = {float(int(_f(r[0]))): (_f(r[1]), _f(r[2])) for r in raw["loot"]}
    battles, missing_detail = resolve_scoreboard_battles(conn, raw["battles"], loot_map)
    return series, [(hb, vals[0], vals[1]) for hb, vals in sorted(loot_map.items())], battles, missing_detail


def build_scoreboard(conn: _ConnLike, days: Sequence[Period], *, until: float) -> dict[str, object]:
    """Compute the per-UTC-day mission scoreboard and rolling gate economics from one read-only pass."""
    from backend.core import catalog as game_data

    lo, hi = days[0].start, days[-1].end
    raw = read_scoreboard_rows(conn, lo, hi)
    sb_info = game_data.SHIPS.get(game_data.SHIP_SLUG_BY_KEY.get(f"s{_STARBASE_SHIP_ID}", ""), {})
    sb_cost = _json_float_map(sb_info.get("cost"))

    series, loot, battles, missing_detail = _unpack_battles_series_loot(conn, raw)
    sb_orders, attack_ts, all_action_ts, non_sweep_action_ts, raid_waits, transports = _unpack_actions(raw["actions"])
    bindings, page_samples, sb_samples, slot_samples, colonies = _unpack_samples(
        raw["empire_samples"], raw["colony_samples"], raw["snapshot_starbases"], sb_cost
    )
    galaxy_page_samples = _msfl.extract_fleet_page_samples(raw["empire_samples"], col_idx=8)
    fleet_page_samples = _msfl.extract_fleet_page_samples(raw["empire_samples"], col_idx=12)
    gate_events: list[GateEventRow] = [(_f(r[0], 0.0), str(r[1] or "")) for r in raw["gate_events"]]
    sweep_deferred_ts = [ts for ts, kind in gate_events if kind == "sweep_deferred_tick"]
    intervals = pair_gate_intervals(gate_events, until=until)
    gscan_ts = [_f(r[0], 0.0) for r in raw["galaxy_scans"]]
    furn_samples, b2_actions = _msf.unpack_furnace_samples_and_actions(raw["empire_samples"], raw["actions"])
    ef_samples = _mse.unpack_economy_focus_samples(raw.get("economy_focus_samples", ()))
    rank_snaps = _msr.unpack_rank_snapshots(raw.get("rank_snapshots", ()))
    spend_actions = _msr.unpack_spend_actions(raw["actions"])
    cfg_rows: list[ConfigHistoryRow] = [
        (int(_f(r[0], 0.0)), _f(r[1], 0.0), _json_obj(r[2])) for r in raw["config_history"]
    ]
    manual_changes, hydrations = extract_manual_config_changes(cfg_rows)
    lh_by_day, lh_summary = _lh_mod.build_lock_hold_scoreboard_fields(
        raw.get("lock_hold_stats", ()), [d.label for d in days]
    )
    inbox_sweep_events = _msi.unpack_inbox_sweep_events(raw.get("inbox_sweep_events", ()))

    win_inc = running_income_stats(series, loot, Period("income_window", min(lo, hi - 86_400.0), hi))
    day_out: list[dict[str, object]] = []
    for day in days:
        inc, pg, gt = _msfl.day_income_pages_gates(
            day,
            series=series,
            loot=loot,
            win_inc=win_inc,
            page_samples=page_samples,
            gscan_ts=gscan_ts,
            intervals=intervals,
            all_action_ts=all_action_ts,
        )
        day_out.append(
            {
                "date": day.label,
                "start": day.start,
                "end": day.end,
                "hours": day.hours,
                "running_hours": inc["running_hours"],
                "income_per_running_hour": {k: inc[f"{k}_per_running_hour"] for k in ("mines", "fleet", "total")},
                "starbases": starbases_for_day(sb_orders, sb_samples, day),
                "raids": raids_for_day(attack_ts, battles, day, missing_detail_events=missing_detail),
                "builders": builder_waits_for_day(colonies, bindings, day),
                "furnace": _msf.furnace_duty_for_day(furn_samples, b2_actions, day),
                "economy_focus": _mse.economy_focus_for_day(cfg_rows, ef_samples, day),
                "rank_metrics": _msr.rank_metrics_for_day(rank_snaps, furn_samples, series, spend_actions, day),
                "pages": pg,
                "galaxy_views": galaxy_views_for_period(galaxy_page_samples, day),
                "fleet_views": _msfl.fleet_views_for_period(
                    fleet_page_samples,
                    day,
                    gates_detected=int(_f(gt.get("detected"), 0.0)),
                    running_hours=inc["running_hours"],
                ),
                "gates": gt,
                "slots": slots_for_day(slot_samples, day),
                "hub_logistics": hub_logistics_for_day(transports, day),
                "commander_flow": commander_flow_for_day(
                    non_sweep_action_ts,
                    attack_ts,
                    raid_waits,
                    sweep_deferred_ts,
                    day,
                    running_hours=inc["running_hours"],
                ),
                "manual_settings": manual_settings_for_day(manual_changes, day),
                "inbox_sweep": _msi.inbox_sweep_for_day(inbox_sweep_events, day.start, day.end),
                "lock_hold_stats": lh_by_day.get(day.label, {}),
            }
        )

    return {
        "since": lo,
        "until": until,
        "gate_economics": gate_economics_summary(
            page_samples, gscan_ts, intervals, all_action_ts, series, loot, since=lo, until=until
        ),
        "fleet_views": _msfl.fleet_views_window_summary(fleet_page_samples, intervals, until=until),
        "manual_settings_streak": manual_settings_streak(manual_changes, until=until),
        "schema_hydrations": hydrations,
        "lock_hold_stats": lh_summary,
        "days": day_out,
    }


def _shares(value: object, *, top: int = 4) -> str:
    if not isinstance(value, Mapping) or not value:
        return "-"
    total = sum(_f(v, 0.0) for v in value.values()) or 1.0
    return ", ".join(f"{k} {100.0 * _f(v, 0.0) / total:.0f}%" for k, v in list(value.items())[:top])


def _format_header(scoreboard: Mapping[str, object]) -> list[str]:
    since_dt = dt.datetime.fromtimestamp(_f(scoreboard.get("since"), 0.0), dt.timezone.utc)
    until_dt = dt.datetime.fromtimestamp(_f(scoreboard.get("until"), 0.0), dt.timezone.utc)
    streak = _json_obj(scoreboard.get("manual_settings_streak"))
    last_ts = streak.get("last_manual_change_ts")
    last_txt = (
        dt.datetime.fromtimestamp(_f(last_ts), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if last_ts is not None and math.isfinite(_f(last_ts))
        else "none"
    )
    lines = [
        f"Mission scoreboard: {since_dt:%Y-%m-%d %H:%M} to {until_dt:%Y-%m-%d %H:%M} UTC",
        f"  G5 clean settings streak     {_num(streak.get('clean_days'), digits=2)} d without hand-changed settings "
        f"(last: {last_txt}; {int(_f(scoreboard.get('schema_hydrations'), 0.0))} boot hydrations ignored)",
    ]
    ge = _json_obj(scoreboard.get("gate_economics"))
    if bool(ge.get("has_page_ledger")):
        lines += [
            f"  gate & page economics        {int(_f(ge.get('gates_detected'), 0.0))} gates over "
            f"{_num(ge.get('pages_total'))} pages (+{_num(ge.get('galaxy_stepper_added'))} galaxy stepper) = "
            f"{_num(ge.get('pages_per_gate'))} pages/gate "
            f"(complete spans: {_num(ge.get('complete_span_pages_per_gate'))}, n={int(_f(ge.get('complete_inter_gate_spans'), 0.0))})",
            f"    stopped & lost per gate    {_num(ge.get('hours_stopped_per_gate'), digits=2)} h/gate "
            f"(median {_num(ge.get('median_hours_stopped_per_gate'), digits=2)} h); "
            f"lost {_num(ge.get('resources_lost_per_gate_fleet'), scale=1e6, digits=2, suffix='M')} fleet-only / "
            f"{_num(ge.get('resources_lost_per_gate_total'), scale=1e6, digits=2, suffix='M')} total income",
            f"    cost of 1 page             {_num(ge.get('cost_per_page_fleet'))} res fleet / "
            f"{_num(ge.get('cost_per_page_total'))} res total "
            f"(at median stop: {_num(ge.get('cost_per_page_fleet_median_stop'))} fleet / "
            f"{_num(ge.get('cost_per_page_total_median_stop'))} total)",
        ]
    else:
        lines.append("  gate & page economics        -")
    lines.append(_msfl.format_fleet_views_header_line(scoreboard))
    lines.append("")
    return lines


def _top_missing_key(col: Mapping[str, object]) -> str:
    w_map = _json_float_map(col.get("waiting_by_resource"))
    if w_map:
        return max(w_map.items(), key=lambda kv: (kv[1], kv[0]))[0]
    s_map = _json_float_map(col.get("shortfall_by_resource"))
    return max(s_map.items(), key=lambda kv: (kv[1], kv[0]))[0] if s_map else "-"


def _format_raids_line(raids: Mapping[str, object]) -> str:
    miss_cnt = int(_f(raids.get("detail_missing_count"), 0.0))
    miss_tail = (
        f"; detail missing: {miss_cnt} reports, about {_num(raids.get('detail_missing_raw'), scale=1e6, digits=2, suffix='M')}"
        if miss_cnt > 0
        else ""
    )
    return (
        f"  raids & loot                 {_num(raids.get('loot_total'), scale=1e6, digits=2, suffix='M')} loot "
        f"({_num(raids.get('loot_per_win'))}/win); won {int(_f(raids.get('battles_won'), 0.0))}, "
        f"lost {int(_f(raids.get('battles_lost'), 0.0))}; {int(_f(raids.get('attacks_launched'), 0.0))} attacks launched{miss_tail}"
    )


def _format_gv_line(gv: Mapping[str, object]) -> str:
    gv_by_k = _json_obj(gv.get("by_kind"))
    gv_parts = ", ".join(f"{k} {int(_f(v, 0.0)):,}" for k, v in gv_by_k.items()) or "-"
    return (
        f"{_num(gv.get('total'))} (non-sweep {_num(gv.get('non_sweep_total'))}): {gv_parts}"
        if bool(gv.get("has_galaxy_views_ledger"))
        else "-"
    )


def _format_day(rec: Mapping[str, object]) -> list[str]:
    start = dt.datetime.fromtimestamp(_f(rec.get("start"), 0.0), dt.timezone.utc)
    end = dt.datetime.fromtimestamp(_f(rec.get("end"), 0.0), dt.timezone.utc)
    sb = _json_obj(rec.get("starbases"))
    raids = _json_obj(rec.get("raids"))
    bld = _json_obj(rec.get("builders"))
    pg = _json_obj(rec.get("pages"))
    gt = _json_obj(rec.get("gates"))
    sl = _json_obj(rec.get("slots"))
    hub = _json_obj(rec.get("hub_logistics"))
    cf = _json_obj(rec.get("commander_flow"))
    ms = _json_obj(rec.get("manual_settings"))

    owned = "-" if sb.get("owned_end") is None else str(int(_f(sb.get("owned_end"), 0.0)))
    docked = "-" if sb.get("docked_end") is None else str(int(_f(sb.get("docked_end"), 0.0)))
    sb_tail = (
        f"docked {docked}, in flight {int(_f(sb.get('in_flight_end'), 0.0))}, "
        f"queued {int(_f(sb.get('queued_end'), 0.0))}, {sb.get('phase_end') or '-'}"
        if sb.get("docked_end") is not None
        else "-"
    )
    by_p = _json_obj(pg.get("by_purpose"))
    top_pages = ", ".join(f"{k} {int(_f(v, 0.0)):,}" for k, v in list(by_p.items())[:8]) or "-"
    pg_line = (
        f"{_num(pg.get('total'))} ({_num(pg.get('per_running_hour'))}/run h, "
        f"+{_num(pg.get('galaxy_stepper_added'))} stepper): {top_pages}"
        if bool(pg.get("has_page_ledger"))
        else f"- (pre-ledger; {int(_f(pg.get('galaxy_scan_rows'), 0.0))} galaxy scan rows)"
    )
    gv_line = _format_gv_line(_json_obj(rec.get("galaxy_views")))
    per_col_raw = bld.get("per_colony")
    col_items = per_col_raw if isinstance(per_col_raw, Sequence) and not isinstance(per_col_raw, (str, bytes)) else ()
    col_bits = [
        f"{c.get('coords')} {_num(c.get('wait_share'), scale=0.01, suffix='%')} [{_top_missing_key(c)}]"
        for c in col_items[:6]
        if isinstance(c, Mapping) and _f(c.get("wait_share"), 0.0) > 0.0
    ]
    ms_keys = ms.get("keys_changed")
    key_txt = ", ".join(str(k) for k in ms_keys) if isinstance(ms_keys, Sequence) and ms_keys else "none"
    ms_missions = _json_obj(sl.get("missions_mean"))
    mission_txt = ", ".join(f"{k} {_f(v, 0.0):.1f}" for k, v in list(ms_missions.items())[:5]) or "-"
    ev_peak = sl.get("in_flight_event_peak")
    ev_tail = (
        f" / event {_num(sl.get('in_flight_event_mean'), digits=1)} (peak {ev_peak})"
        if isinstance(ev_peak, int) and ev_peak > 0
        else ""
    )

    return [
        f"{rec.get('date')}: {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC, "
        f"{_num(rec.get('hours'), digits=1)} h ({_num(rec.get('running_hours'), digits=1)} h running)",
        f"  starbases                    ordered {int(_f(sb.get('ordered'), 0.0))}, "
        f"finished {int(_f(sb.get('finished'), 0.0))}, owned {owned} ({sb_tail}); "
        f"idle funded {_num(sb.get('idle_funded_hours'), digits=2)} h",
        _format_raids_line(raids),
        f"  builder waits                {_num(bld.get('wait_share'), scale=0.01, digits=1, suffix='%')} waiting "
        f"(+{_num(bld.get('inbound_wait_share'), scale=0.01, digits=1, suffix='%')} inbound), "
        f"worst {bld.get('worst_colony') or '-'} {_num(bld.get('max_colony_wait_share'), scale=0.01, digits=1, suffix='%')} "
        f"({int(_f(bld.get('colonies_over_10pct'), 0.0))} colonies >=10%); missing {_shares(bld.get('shortfall_by_resource'))}",
        f"    top waiting colonies       {', '.join(col_bits) or 'none'}",
        _msf.format_furnace_duty_line(_json_obj(rec.get("furnace"))),
        _mse.format_economy_focus_day_line(_json_obj(rec.get("economy_focus"))),
        _msr.format_rank_metrics_day_line(_json_obj(rec.get("rank_metrics"))),
        f"  pages by purpose             {pg_line}",
        f"  galaxy hits by kind          {gv_line}",
        _msfl.format_fleet_views_day_line(rec),
        f"  gates & hours stopped        {int(_f(gt.get('detected'), 0.0))} detected, "
        f"{int(_f(gt.get('cleared'), 0.0))} cleared, {_num(gt.get('hours_stopped'), digits=2)} h stopped "
        f"(Solved->1st act max {_num(gt.get('resume_to_first_action_max_s'), digits=0, suffix='s')}); "
        f"lost {_num(gt.get('resources_lost_fleet'), scale=1e6, digits=2, suffix='M')} fleet / "
        f"{_num(gt.get('resources_lost_total'), scale=1e6, digits=2, suffix='M')} total",
        f"  slots by class               high {_num(sl.get('in_flight_high_mean'), digits=1)} "
        f"(peak {sl.get('in_flight_high_peak') if sl.get('in_flight_high_peak') is not None else '-'}) / "
        f"low {_num(sl.get('in_flight_low_mean'), digits=1)} "
        f"(peak {sl.get('in_flight_low_peak') if sl.get('in_flight_low_peak') is not None else '-'}, "
        f"cap {_num(sl.get('low_cap_mean'), digits=0)}){ev_tail} of {_num(sl.get('max_slots_mean'), digits=0)}; "
        f"missions {mission_txt}",
        f"  hub loans & convoys          loans {int(_f(hub.get('loans'), 0.0))} "
        f"({_num(hub.get('loans_cargo_total'), scale=1e6, digits=2, suffix='M')}, "
        f"{int(_f(hub.get('loans_returned_within_6h'), 0.0))} returned <=6h); "
        f"convoys {int(_f(hub.get('convoys'), 0.0))} "
        f"({_num(hub.get('convoys_cargo_total'), scale=1e6, digits=2, suffix='M')}); "
        f"other {int(_f(hub.get('other_transports'), 0.0))}",
        f"  commander flow               {_num(cf.get('actions_per_hour'), digits=1)} acts/h, "
        f"{_num(cf.get('raids_per_hour'), digits=1)} raids/h; "
        f"raid wait med {_num(cf.get('raid_wait_median_minutes'), digits=1, suffix='m')} / "
        f"p90 {_num(cf.get('raid_wait_p90_minutes'), digits=1, suffix='m')} "
        f"(n={int(_f(cf.get('raid_wait_samples'), 0.0))}); "
        f"sweep-deferred {int(_f(cf.get('sweep_deferred_ticks'), 0.0))}",
        f"  settings changed by hand     {int(_f(ms.get('count'), 0.0))} ({key_txt})",
        _msi.format_inbox_sweep_day_line(_json_obj(rec.get("inbox_sweep"))),
        _lh_mod.format_lock_hold_day_line(_json_obj(rec.get("lock_hold_stats"))),
        "",
    ]


def format_scoreboard(scoreboard: Mapping[str, object]) -> str:
    """Render the header and one block per UTC day; unmeasured figures print as `-`."""
    lines = _format_header(scoreboard)
    raw_days = scoreboard.get("days")
    if isinstance(raw_days, Sequence) and not isinstance(raw_days, (str, bytes)):
        for rec in raw_days:
            if isinstance(rec, Mapping):
                lines.extend(_format_day(rec))
    return _lh_mod.format_scoreboard_with_lock_hold(lines, scoreboard)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument(
        "--judge", action="store_true", help="print `[since, until)` vs 24 h earlier landing-judgment scoreboard"
    )
    parser.add_argument(
        "--gate-cost",
        action="store_true",
        help="print per-gate exposure, landed assets, fleet loss, post-clear wave, and day/night UTC totals",
    )
    parser.add_argument(
        "--since", default=None, help="start UTC date/time (ISO 8601; default: --days back, or --hours with --judge)"
    )
    parser.add_argument("--until", default=None, help="end UTC date/time (ISO 8601; default: now)")
    parser.add_argument("--days", type=int, default=7, help="UTC days to show when --since is omitted (default: 7)")
    parser.add_argument(
        "--hours", type=float, default=None, help="lookback hours ending at --until (default: 12 with --judge)"
    )
    parser.add_argument(
        "--hub-planet-id", type=int, default=None, help="override hub planet ID for --judge or --gate-cost"
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: SPACEINVASION_DB_URL / SPACEINVASION_DB_NAME / SPACEINVASION_PG_*)",
    )
    parser.add_argument(
        "--db-name",
        default=None,
        help="Override target PostgreSQL database name (default: SPACEINVASION_DB_NAME / SPACEINVASION_PG_DB)",
    )
    parser.add_argument("--connect-timeout", type=int, default=10)
    parser.add_argument("--json", action="store_true", help="print the scoreboard as strict JSON")
    return parser


def _resolve_judge_window(args: argparse.Namespace, until: float) -> tuple[float, float]:
    if args.since:
        since = parse_utc(args.since)
    else:
        hrs = 12.0 if args.hours is None else float(args.hours)
        if not math.isfinite(hrs) or hrs <= 0.0:
            raise ValueError("--hours must be positive")
        since = until - hrs * 3600.0
    if not (math.isfinite(since) and math.isfinite(until)) or since >= until:
        raise ValueError("--since must be strictly earlier than --until")
    return since, until


def _resolve_gate_cost_window(args: argparse.Namespace, until: float) -> tuple[float, float]:
    if args.since:
        since = parse_utc(args.since)
    elif args.hours is not None:
        hrs = float(args.hours)
        if not math.isfinite(hrs) or hrs <= 0.0:
            raise ValueError("--hours must be positive")
        since = until - hrs * 3600.0
    else:
        since = default_since_for_days(until, int(args.days))
    if not (math.isfinite(since) and math.isfinite(until)) or since >= until:
        raise ValueError("--since must be strictly earlier than --until")
    return since, until


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    args = build_parser().parse_args(argv)
    if args.judge and args.gate_cost:
        LOG.error("--judge and --gate-cost are mutually exclusive")
        return EXIT_USAGE
    try:
        until = parse_utc(args.until) if args.until else dt.datetime.now(dt.timezone.utc).timestamp()
        gate_since = 0.0
        judge_since = 0.0
        days: list[Period] = []
        if args.judge:
            judge_since, until = _resolve_judge_window(args, until)
        elif args.gate_cost:
            gate_since, until = _resolve_gate_cost_window(args, until)
        else:
            since = parse_utc(args.since) if args.since else default_since_for_days(until, int(args.days))
            days = build_utc_days(since, until)
    except ValueError as exc:
        LOG.error("%s", exc)
        return EXIT_USAGE
    if not args.judge and not args.gate_cost and not days:
        LOG.error("--since must be strictly earlier than --until")
        return EXIT_USAGE
    try:
        import psycopg
    except ImportError:
        LOG.error("psycopg is not installed for this interpreter; run the script with .venv/bin/python3")
        return EXIT_ERROR
    from backend.db.dsn import build_default_postgres_url, redact_db_url, replace_db_name
    from backend.runtime.postgres_ctl import get_process_env

    dsn = str(args.dsn) if args.dsn else build_default_postgres_url(get_process_env())
    if args.db_name:
        dsn = replace_db_name(dsn, str(args.db_name))
    LOG.info("PostgreSQL: %s", redact_db_url(dsn))
    try:
        with psycopg.connect(dsn, connect_timeout=int(args.connect_timeout), autocommit=True) as conn:
            conn.execute("SET default_transaction_read_only = on")
            if args.judge:
                from scripts._mission_scoreboard_judge import build_judge_board
                from scripts._mission_scoreboard_judge_fmt import emit_judge_json, format_judge_board

                board = build_judge_board(conn, since=judge_since, until=until, hub_planet_id=args.hub_planet_id)
                _emit(emit_judge_json(board) if args.json else format_judge_board(board))
                return EXIT_OK
            if args.gate_cost:
                from scripts._mission_scoreboard_gate_cost_db import build_gate_cost_report
                from scripts._mission_scoreboard_gate_cost_fmt import emit_gate_cost_json, format_gate_cost_report

                report = build_gate_cost_report(conn, since=gate_since, until=until, hub_planet_id=args.hub_planet_id)
                _emit(emit_gate_cost_json(report) if args.json else format_gate_cost_report(report))
                return EXIT_OK
            scoreboard = build_scoreboard(conn, days, until=until)
    except psycopg.Error as exc:
        LOG.error("database error: %s", str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
        return EXIT_ERROR
    if args.json:
        _emit(json.dumps(_json_safe(scoreboard), indent=2, sort_keys=True, allow_nan=False))
    else:
        _emit(format_scoreboard(scoreboard))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
