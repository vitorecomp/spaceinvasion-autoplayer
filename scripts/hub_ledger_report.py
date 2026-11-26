#!/usr/bin/env python3
"""Read-only PostgreSQL report answering where the hub's resources came from and where they went.

Usage:
    .venv/bin/python3 scripts/hub_ledger_report.py --hours 12
    .venv/bin/python3 scripts/hub_ledger_report.py --hours 36 --json
    .venv/bin/python3 scripts/hub_ledger_report.py --since 2026-11-25T22:49Z --until 2026-11-26T10:49Z

Exit codes: 0 report printed, 1 connection or SQL error, 2 bad arguments.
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
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._plan_outcomes_metrics import parse_utc  # noqa: E402

LOG = logging.getLogger("hub_ledger_report")
EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2
_RES_ORDER: tuple[tuple[str, str], ...] = (
    ("pig_iron", "Pig"),
    ("metal", "Metal"),
    ("kryptonite", "Krypt"),
    ("spice", "Spice"),
)


def _emit(line: str = "") -> None:
    sys.stdout.write(f"{line}\n")


def _json_safe(value: object) -> object:
    """Replace NaN/Inf floats with None so emitted JSON stays strict RFC 8259."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _fmt_res(val: object, *, signed: bool = False) -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "-"
    num = float(val)
    if not math.isfinite(num):
        return "-"
    prefix = "+" if signed and num > 0 else ("-" if num < 0 else "")
    mag = abs(num)
    if mag >= 1_000_000.0:
        return f"{prefix}{mag / 1_000_000.0:.2f}M"
    if mag >= 10_000.0:
        return f"{prefix}{mag / 1_000.0:.1f}k"
    return f"{prefix}{int(round(mag)):,}"


def _fmt_utc_hm(ts_val: object) -> str:
    if not isinstance(ts_val, (int, float)) or isinstance(ts_val, bool):
        return "-"
    return dt.datetime.fromtimestamp(float(ts_val), tz=dt.timezone.utc).strftime("%m-%d %H:%M")


def _fmt_res_row(m: Mapping[str, object] | None, *, signed: bool = False) -> str:
    src = m if isinstance(m, Mapping) else {}
    return " | ".join(f"{_fmt_res(src.get(rk), signed=signed):>8}" for rk, _ in _RES_ORDER)


def _format_hub_section(report: Mapping[str, object]) -> list[str]:
    hub = _as_map(report.get("hub"))
    tot = _as_map(hub.get("totals"))
    if not tot:
        return ["1. HUB: no hub planet or snapshot data in window", ""]
    convoy = _as_map(report.get("convoy_lane"))
    in_f = _as_map(tot.get("in_flow"))
    out_f = _as_map(tot.get("out_flow"))
    t_out = _as_map(out_f.get("transports_out"))

    hdr = f"{'Line':<30} | {'Pig':>8} | {'Metal':>8} | {'Krypt':>8} | {'Spice':>8}"
    lines = ["1. HUB RESOURCE LEDGER (whole window)", hdr, "-" * len(hdr)]
    rows: tuple[tuple[str, Mapping[str, object] | None, bool], ...] = (
        ("Stock start", _as_map(tot.get("stock_start")), False),
        ("Stock end", _as_map(tot.get("stock_end")), False),
        ("Actual delta (end - start)", _as_map(tot.get("stock_delta")), True),
        ("IN: raid loot landed", _as_map(in_f.get("raid_loot")), False),
        ("IN: recycle landed", _as_map(in_f.get("recycle_loot")), False),
        ("IN: hub_convoy delivered", _as_map(in_f.get("hub_convoy_deliveries")), False),
        ("    (convoy dispatched)", _as_map(convoy.get("dispatched_to_hub")), False),
        ("IN: loans returned", _as_map(in_f.get("loans_returned")), False),
        ("IN: other transports in", _as_map(in_f.get("other_transports_in")), False),
        ("IN: save cargo returned", _as_map(in_f.get("save_cargo_in")), False),
        ("IN: IDT spin wins", _as_map(in_f.get("transmitter_wins")), False),
        ("IN: mines+furnace (est)", _as_map(in_f.get("own_mines_and_furnace_est")), True),
        ("IN: mines+furnace (resid)", _as_map(in_f.get("own_mines_and_furnace_residual")), True),
        ("OUT: starbases (s16)", _as_map(out_f.get("starbases")), False),
        ("OUT: Transmitters (s3)", _as_map(out_f.get("transmitters")), False),
        ("OUT: other ships", _as_map(out_f.get("other_ships")), False),
        ("OUT: hub builds", _as_map(out_f.get("hub_builds")), False),
        ("OUT: hub research", _as_map(out_f.get("hub_research")), False),
        ("OUT: transport hub_lender", _as_map(t_out.get("hub_lender")), False),
        ("OUT: transport plan_trans", _as_map(t_out.get("plan_transport")), False),
        ("OUT: transport loan", _as_map(t_out.get("loan")), False),
        ("OUT: transport other", _as_map(t_out.get("other")), False),
        ("OUT: standing-save cargo", _as_map(out_f.get("standing_save_cargo")), False),
        ("OUT: fuel (est)", _as_map(out_f.get("fuel")), False),
        ("Unexplained remainder", _as_map(tot.get("unexplained")), True),
    )
    for label, row_m, signed in rows:
        lines.append(f"{label:<30} | {_fmt_res_row(row_m, signed=signed)}")
    upct = _as_map(tot.get("unexplained_pct"))
    pct_str = " | ".join(f"{_to_float(upct.get(rk), 0.0):>+7.1f}%" for rk, _ in _RES_ORDER)
    lines.append(f"{'Unexplained % of flow':<30} | {pct_str}")
    lines.append(f"  Starbases ordered: {int(to_int(out_f.get('starbases_ordered'), 0))}")

    hours_raw = hub.get("hours")
    if isinstance(hours_raw, Sequence) and not isinstance(hours_raw, (str, bytes)):
        lines.append("")
        lines.append("   Hub hourly breakdown (UTC):")
        lines.append(
            f"   {'Hour':<11} {'ok':<2} | {'Conv K':>7} {'Raid K':>7} {'MineK':>7} | "
            f"{'SB#':>3} {'BldK':>7} {'TrOutK':>7} | {'Unexp M':>8} {'Unexp K':>8} {'%M/%K':>11}"
        )
        for h in hours_raw:
            if not isinstance(h, Mapping):
                continue
            hi = _as_map(h.get("in_flow"))
            ho = _as_map(h.get("out_flow"))
            hu = _as_map(h.get("unexplained"))
            hup = _as_map(h.get("unexplained_pct"))
            ok_s = "Y" if h.get("complete") else "~"
            lines.append(
                f"   {_fmt_utc_hm(h.get('bucket_start')):<11} {ok_s:<2} | "
                f"{_fmt_res(_as_map(hi.get('hub_convoy_deliveries')).get('kryptonite')):>7} "
                f"{_fmt_res(_as_map(hi.get('raid_loot')).get('kryptonite')):>7} "
                f"{_fmt_res(_as_map(hi.get('own_mines_and_furnace_est')).get('kryptonite'), signed=True):>7} | "
                f"{int(to_int(ho.get('starbases_ordered'), 0)):>3} "
                f"{_fmt_res(_as_map(ho.get('hub_builds')).get('kryptonite')):>7} "
                f"{_fmt_res(_as_map(_as_map(ho.get('transports_out')).get('total')).get('kryptonite')):>7} | "
                f"{_fmt_res(hu.get('metal'), signed=True):>8} "
                f"{_fmt_res(hu.get('kryptonite'), signed=True):>8} "
                f"{_to_float(hup.get('metal'), 0.0):>+5.1f}/{_to_float(hup.get('kryptonite'), 0.0):>+4.1f}%"
            )
    lines.append("")
    return lines


def _format_colonies_section(report: Mapping[str, object]) -> list[str]:
    col = _as_map(report.get("colonies"))
    tot = _as_map(col.get("totals"))
    if not tot:
        return ["2. COLONIES: none", ""]
    hdr = f"{'Colonies Total':<30} | {'Pig':>8} | {'Metal':>8} | {'Krypt':>8} | {'Spice':>8}"
    lines = ["2. COLONIES (aggregate and per colony)", hdr, "-" * len(hdr)]
    for label, key, signed in (
        ("Stock start", "stock_start", False),
        ("Stock end", "stock_end", False),
        ("Sent to hub", "sent_to_hub", False),
        ("Received from hub", "received_from_hub", False),
        ("Builds paid", "builds_paid", False),
        ("Research paid", "research_paid", False),
        ("Ships built", "ships_built", False),
        ("Loot & recycle", "loot_and_recycle", False),
        ("Residual production", "residual_production", True),
        ("Catalog mines+furnace est", "mines_est", True),
    ):
        lines.append(f"{label:<30} | {_fmt_res_row(_as_map(tot.get(key)), signed=signed)}")

    by_col = col.get("by_colony")
    if isinstance(by_col, Sequence) and not isinstance(by_col, (str, bytes)) and by_col:
        lines.append("")
        lines.append(
            f"   {'Colony':<20} | {'End P/M/K/S':<31} | {'->Hub K':>7} {'Hub-> K':>7} | {'Bld K':>7} {'ResP':>8} {'ResM':>8} {'ResK':>8}"
        )
        for c in by_col:
            if not isinstance(c, Mapping):
                continue
            lbl = f"[{c.get('coords', '')}] {c.get('name', '')}"[:20]
            se = _as_map(c.get("stock_end"))
            sh = _as_map(c.get("sent_to_hub"))
            rh = _as_map(c.get("received_from_hub"))
            bp = _as_map(c.get("builds_paid"))
            rp = _as_map(c.get("residual_production"))
            end_pack = "/".join(_fmt_res(se.get(rk)) for rk, _ in _RES_ORDER)
            lines.append(
                f"   {lbl:<20} | {end_pack:<31} | {_fmt_res(sh.get('kryptonite')):>7} {_fmt_res(rh.get('kryptonite')):>7} | "
                f"{_fmt_res(bp.get('kryptonite')):>7} {_fmt_res(rp.get('pig_iron'), signed=True):>8} "
                f"{_fmt_res(rp.get('metal'), signed=True):>8} {_fmt_res(rp.get('kryptonite'), signed=True):>8}"
            )
    lines.append("")
    return lines


def _format_units_shares_convoys(report: Mapping[str, object]) -> list[str]:
    lines = ["3. HUB IN STARBASE UNITS PER HOUR (Metal/3M, Krypt/2M, Spice/0.5M)"]
    units_rows = report.get("hub_starbase_units_hourly")
    if isinstance(units_rows, Sequence) and not isinstance(units_rows, (str, bytes)) and units_rows:
        lines.append(
            f"   {'Hour':<11} | {'M_u':>6} {'K_u':>6} {'S_u':>6} | {'Short':<10} | {'Idle M':>8} {'Idle K':>8} {'Idle S':>8} | {'SB#':>3}"
        )
        for r in units_rows:
            if not isinstance(r, Mapping):
                continue
            u = _as_map(r.get("units"))
            idle = _as_map(r.get("idle_resources"))
            lines.append(
                f"   {_fmt_utc_hm(r.get('bucket_start')):<11} | "
                f"{_to_float(u.get('metal'), 0.0):>6.2f} {_to_float(u.get('kryptonite'), 0.0):>6.2f} {_to_float(u.get('spice'), 0.0):>6.2f} | "
                f"{str(r.get('short_resource', '-')):<10} | "
                f"{_fmt_res(idle.get('metal')):>8} {_fmt_res(idle.get('kryptonite')):>8} {_fmt_res(idle.get('spice')):>8} | "
                f"{int(to_int(r.get('starbases_ordered'), 0)):>3}"
            )
    else:
        lines.append("   none")

    lines.extend(["", "4. EMPIRE SPEND SHARES"])
    sh = _as_map(report.get("spend_shares"))
    by_cat = _as_map(sh.get("by_category"))
    pcts = _as_map(sh.get("shares_pct"))
    tots = _as_map(sh.get("total_spent"))
    for rk, label in _RES_ORDER:
        t_val = int(to_int(tots.get(rk), 0))
        rp = _as_map(pcts.get(rk))
        parts = ", ".join(
            f"{cat} {_fmt_res(_as_map(by_cat.get(cat)).get(rk))} ({_to_float(rp.get(cat), 0.0):.1f}%)"
            for cat in ("starbases", "builds", "research", "transmitters", "other_ships")
        )
        lines.append(f"   {label:<6} total {_fmt_res(t_val):>8} -> {parts}")

    cv = _as_map(report.get("convoy_lane"))
    disp = _as_map(cv.get("dispatched_to_hub"))
    delv = _as_map(cv.get("delivered_to_hub"))
    left_tot = _as_map(cv.get("post_convoy_left_totals"))
    left_step = _as_map(cv.get("left_above_step_totals"))
    hulls = _as_map(cv.get("hull_totals"))
    hull_desc = ", ".join(f"{int(to_int(v, 0))}x {k}" for k, v in sorted(hulls.items())) or "none"
    lines.extend(
        [
            "",
            "5. CONVOY LANE",
            f"   Convoys: {int(to_int(cv.get('convoy_count'), 0))} | hulls: {hull_desc}",
            f"   Capacity total/avg: {_fmt_res(cv.get('total_cargo_capacity'))} / {_fmt_res(cv.get('avg_cargo_capacity_per_convoy'))} "
            f"| loaded avg: {_fmt_res(cv.get('avg_load_per_convoy'))} | fill: {cv.get('overall_fill_pct')}% (mean {cv.get('mean_convoy_fill_pct')}%)",
            f"   Dispatched -> hub: M {_fmt_res(disp.get('metal'))}, K {_fmt_res(disp.get('kryptonite'))}, S {_fmt_res(disp.get('spice'))} "
            f"| Delivered -> hub: M {_fmt_res(delv.get('metal'))}, K {_fmt_res(delv.get('kryptonite'))}, S {_fmt_res(delv.get('spice'))}",
            f"   Left above stated M+K+S reserve ({int(to_int(cv.get('convoys_with_reserve'), 0))} matched): "
            f"total {_fmt_res(cv.get('total_left_above_reserve'))}, avg {_fmt_res(cv.get('avg_left_above_reserve'))}/convoy",
            f"   Left above step cost: M+K {_fmt_res(cv.get('left_above_step_mk'))} "
            f"(M {_fmt_res(left_step.get('metal'))}, K {_fmt_res(left_step.get('kryptonite'))}), "
            f"S {_fmt_res(left_step.get('spice'))}, Pig {_fmt_res(left_step.get('pig_iron'))} "
            f"| post-convoy Pig {_fmt_res(left_tot.get('pig_iron'))}",
            "",
        ]
    )
    return lines


def _as_map(val: object) -> Mapping[str, object]:
    return val if isinstance(val, Mapping) else {}


def _to_float(val: object, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else default
    return default


def to_int(val: object, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    return default


def format_report(report: Mapping[str, object]) -> str:
    """Format the 5-section hub resource ledger as human-readable tables."""
    hub_id = report.get("hub_planet_id")
    hub_coords = str(report.get("hub_coords") or "")
    lines = [
        f"Hub Ledger [{hub_coords or '-'}] (planet_id={hub_id}) | "
        f"{_fmt_utc_hm(report.get('since_ts'))} -> {_fmt_utc_hm(report.get('until_ts'))} UTC ({report.get('hours_duration')}h)",
        "",
    ]
    lines.extend(_format_hub_section(report))
    lines.extend(_format_colonies_section(report))
    lines.extend(_format_units_shares_convoys(report))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--hours", type=float, default=None, help="lookback hours ending at --until (default: 12)")
    parser.add_argument("--since", default=None, help="window start ISO 8601 UTC timestamp")
    parser.add_argument("--until", default=None, help="window end ISO 8601 UTC timestamp (default: now)")
    parser.add_argument("--hub-planet-id", type=int, default=None, help="override resolved hub planet ID")
    parser.add_argument("--dsn", default=None, help="PostgreSQL DSN (default: SPACEINVASION_DB_URL / PG env)")
    parser.add_argument("--db-name", default=None, help="override PostgreSQL database name")
    parser.add_argument("--connect-timeout", type=int, default=10)
    parser.add_argument("--json", action="store_true", help="print strict JSON output")
    return parser


def _resolve_window(args: argparse.Namespace) -> tuple[float, float]:
    until_raw = parse_utc(args.until) if args.until else dt.datetime.now(dt.timezone.utc).timestamp()
    until_ts = round(until_raw, 3)
    if args.since:
        since_ts = round(parse_utc(args.since), 3)
    else:
        hours = 12.0 if args.hours is None else float(args.hours)
        if not math.isfinite(hours) or hours <= 0.0:
            raise ValueError("--hours must be positive")
        since_ts = round(until_ts - hours * 3600.0, 3)
    if not (math.isfinite(since_ts) and math.isfinite(until_ts) and since_ts < until_ts):
        raise ValueError("window start must lie before window end")
    return since_ts, until_ts


def _run_read_only_query(dsn: str, since_ts: float, until_ts: float, hub_pid: int | None) -> dict[str, object]:
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session

    from backend.db.queries.hub_ledger import query_hub_ledger
    from backend.db.session import create_db_engine

    engine = create_db_engine(dsn, pool_size=1, max_overflow=0, pool_pre_ping=False)

    @event.listens_for(engine, "connect")
    def _set_read_only(dbapi_conn: Any, _rec: Any) -> None:
        cur = dbapi_conn.cursor()
        try:
            cur.execute("SET default_transaction_read_only = on")
        finally:
            cur.close()
        dbapi_conn.commit()

    try:
        with Session(engine) as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            return query_hub_ledger(session, since_ts=since_ts, until_ts=until_ts, hub_planet_id=hub_pid)
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    args = build_parser().parse_args(argv)
    try:
        since_ts, until_ts = _resolve_window(args)
    except ValueError as exc:
        LOG.error("%s", exc)
        return EXIT_USAGE
    try:
        import psycopg
        from sqlalchemy.exc import SQLAlchemyError
    except ImportError:
        LOG.error("psycopg and sqlalchemy are required; run with .venv/bin/python3")
        return EXIT_ERROR

    from backend.db.dsn import build_default_postgres_url, redact_db_url, replace_db_name
    from backend.runtime.postgres_ctl import get_process_env

    dsn = str(args.dsn) if args.dsn else build_default_postgres_url(get_process_env())
    if args.db_name:
        dsn = replace_db_name(dsn, str(args.db_name))
    LOG.info("PostgreSQL (read-only): %s", redact_db_url(dsn))
    try:
        report = _run_read_only_query(dsn, since_ts, until_ts, args.hub_planet_id)
    except (psycopg.Error, SQLAlchemyError) as exc:
        LOG.error("database error: %s", str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__)
        return EXIT_ERROR
    if args.json:
        _emit(json.dumps(_json_safe(report), indent=2, sort_keys=True, allow_nan=False))
    else:
        _emit(format_report(report))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
