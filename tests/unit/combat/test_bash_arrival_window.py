"""Hermetic tests for arrival-indexed 24h Bash tracking, 12-refusal replay, and exact reset timers."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time

import pytest

from backend.combat.flight import BashTracker, estimate_attack_arrival_ts
from backend.core.bash_arrivals import (
    BASH_RESET_SKEW_BUFFER_SECONDS,
    BashRaidInput,
    extract_outbound_attack_finishes,
    extract_raid_arrival_ts,
    infer_battle_tz_offset_seconds,
    reconcile_bash_arrivals,
    resolve_battle_impact_ts,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.db.queries import query_bash_window
from backend.db.store import DatabaseStore
from backend.parsing.fleet_page import parse_bash_reset_seconds, parse_send_fleet_mission_block
from backend.parsing.models import InboxMessage, SpyReport
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from tests.pg_harness import get_shared_pg_harness, open_test_db


def _utc(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def _utc_to_local_str(ts: float, tz_offset_s: float = 3.0 * 3600.0) -> str:
    return datetime.fromtimestamp(ts - tz_offset_s, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# All 12 live Spacia bash refusals observed 2026-11-23..2026-11-25 UTC (Fleeter 2 -> 4/24h cap).
# Each tuple: (ref_id, coords, ref_utc, server_reset_utc, launches_utc, arrived_battles_utc, inflight_finishes_utc)
_LIVE_12_REFUSALS: tuple[tuple[int, str, str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        8686,
        "02:357:08",
        "2026-11-23 15:03:04",
        "2026-11-23 15:42:41",
        ("2026-11-22 14:02:36", "2026-11-22 14:52:40", "2026-11-22 16:10:55", "2026-11-23 07:39:57"),
        ("2026-11-22 15:42:40", "2026-11-22 16:19:27", "2026-11-22 17:50:59", "2026-11-23 09:06:45"),
        (),
    ),
    (
        9148,
        "02:316:12",
        "2026-11-24 03:24:26",
        "2026-11-24 04:38:30",
        ("2026-11-23 01:16:35", "2026-11-23 01:40:21", "2026-11-23 02:58:28", "2026-11-24 03:14:47"),
        ("2026-11-23 04:38:28", "2026-11-23 04:44:41", "2026-11-23 06:29:13"),
        ("2026-11-24 05:55:52",),
    ),
    (
        9348,
        "02:373:05",
        "2026-11-24 16:02:46",
        "2026-11-24 16:50:54",
        ("2026-11-23 15:52:58", "2026-11-23 19:10:15", "2026-11-23 23:27:36", "2026-11-24 15:59:01"),
        ("2026-11-23 16:50:52", "2026-11-23 20:10:47", "2026-11-24 00:25:30"),
        ("2026-11-24 16:53:46",),
    ),
    (
        9496,
        "02:382:12",
        "2026-11-24 18:30:33",
        "2026-11-24 18:40:40",
        ("2026-11-23 17:50:38", "2026-11-24 02:01:39", "2026-11-24 02:12:18", "2026-11-24 16:03:36"),
        ("2026-11-23 18:40:38", "2026-11-24 02:49:01", "2026-11-24 03:13:29", "2026-11-24 16:46:26"),
        (),
    ),
    (
        9497,
        "02:387:05",
        "2026-11-24 18:31:05",
        "2026-11-24 19:10:46",
        ("2026-11-23 18:07:36", "2026-11-23 23:28:27", "2026-11-24 02:04:23", "2026-11-24 16:32:04"),
        ("2026-11-23 19:10:45", "2026-11-24 00:28:59", "2026-11-24 03:07:33", "2026-11-24 17:29:12"),
        (),
    ),
    (
        10426,
        "02:303:03",
        "2026-11-25 15:12:58",
        "2026-11-25 18:05:12",
        ("2026-11-24 14:57:53", "2026-11-24 20:37:23", "2026-11-24 21:16:03", "2026-11-25 07:00:14"),
        ("2026-11-24 18:05:10", "2026-11-24 23:44:40", "2026-11-25 00:23:20", "2026-11-25 10:07:33"),
        (),
    ),
    (
        10429,
        "02:283:02",
        "2026-11-25 15:15:02",
        "2026-11-25 18:46:28",
        ("2026-11-24 14:58:52", "2026-11-24 21:22:06", "2026-11-24 23:30:21", "2026-11-25 12:36:21"),
        ("2026-11-24 18:46:26", "2026-11-25 01:09:40", "2026-11-25 03:17:55"),
        ("2026-11-25 16:23:57",),
    ),
    (
        10452,
        "02:316:12",
        "2026-11-25 15:45:12",
        "2026-11-25 17:53:29",
        ("2026-11-24 15:12:22", "2026-11-25 03:43:56", "2026-11-25 07:09:27", "2026-11-25 08:58:34"),
        ("2026-11-24 17:53:27", "2026-11-25 06:25:01", "2026-11-25 09:50:34", "2026-11-25 11:39:42"),
        (),
    ),
    (
        10495,
        "02:339:07",
        "2026-11-25 16:39:35",
        "2026-11-25 17:43:11",
        ("2026-11-24 15:48:24", "2026-11-24 19:39:21", "2026-11-25 04:25:13", "2026-11-25 13:18:19"),
        ("2026-11-24 17:43:09", "2026-11-24 21:34:06", "2026-11-25 06:41:01", "2026-11-25 15:13:06"),
        (),
    ),
    (
        10533,
        "02:273:06",
        "2026-11-25 17:24:44",
        "2026-11-25 21:42:05",
        ("2026-11-24 16:51:19", "2026-11-24 22:43:12", "2026-11-25 13:25:11", "2026-11-25 15:46:57"),
        ("2026-11-24 21:42:03", "2026-11-25 02:50:55"),
        ("2026-11-25 17:32:56", "2026-11-25 19:54:41"),
    ),
    (
        10601,
        "02:382:12",
        "2026-11-25 18:55:46",
        "2026-11-25 19:35:32",
        ("2026-11-24 18:50:16", "2026-11-25 04:57:44", "2026-11-25 14:24:31", "2026-11-25 17:34:01"),
        ("2026-11-24 19:35:29", "2026-11-25 05:40:34", "2026-11-25 15:07:24", "2026-11-25 18:16:52"),
        (),
    ),
    (
        10641,
        "02:387:05",
        "2026-11-25 19:51:13",
        "2026-11-25 20:45:05",
        ("2026-11-24 19:50:17", "2026-11-25 06:39:28", "2026-11-25 18:11:44", "2026-11-25 18:34:07"),
        ("2026-11-24 20:45:02", "2026-11-25 07:34:12", "2026-11-25 18:58:01", "2026-11-25 19:20:24"),
        (),
    ),
)


def _raid_state_for_planner(
    *,
    now_ts: float,
    target_coords: str,
    is_spacia: bool,
    is_inactive: bool,
    raid_stats: dict[str, object],
    active_queues: tuple[QueueJob, ...] = (),
) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5000, 2000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b5": 15, "b9": 10, "b10": 10},
        ships={"s3": 200, "s2": 100, "s10": 50},
    )
    target = {
        "coords": target_coords,
        "owner": "Spacia" if is_spacia else "hunter_z",
        "is_spacia": is_spacia,
        "is_inactive": is_inactive,
        "status_color": "yellow" if (is_spacia or is_inactive) else "white",
        "resources": {"pig_iron": 5_000_000, "metal": 5_000_000, "kryptonite": 5_000_000, "spice": 5_000_000},
        "fleet": {},
        "defense": {},
        "last_spied_ts": now_ts - 600.0,
        "last_scanned_ts": now_ts - 600.0,
    }
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(hub,),
        active_planet_id=12476,
        researches={"r4": 8, "r5": 8, "r6": 8, "r7": 8, "r8": 8},
        specs={"fleeter": 2, "miner": 0, "researcher": 0, "alien": 0},
        active_queues=active_queues,
        raid_targets=(target,),
        raid_stats=raid_stats,
    )


def test_replay_all_12_live_bash_refusals_prevented_and_yellow_inactive_unblocked() -> None:
    """Replay all 12 live 72h refusals through DB, BashTracker, and planner: 12/12 prevented, 0 false blocks."""
    specs = {"fleeter": 2, "miner": 0, "researcher": 0, "alien": 0}
    cfg = StrategyConfig(
        allow_raids=True,
        allow_pvp_in_az=True,
        allow_galaxy_scan=False,
        allow_research=False,
        allow_shipyard=False,
        allow_transport=False,
        raid_min_loot_spice_eq=1000.0,
    )
    prevented = 0
    for ref_id, coords, ref_s, reset_s, launches_s, battles_s, inflight_s in _LIVE_12_REFUSALS:
        ref_ts = _utc(ref_s)
        server_reset_ts = _utc(reset_s)
        with tempfile.TemporaryDirectory(prefix=f"si_bash_{ref_id}_") as td:
            db = open_test_db(Path(td) / "bash.db")
            try:
                for l_s in launches_s:
                    db.record_raid(coords, attacked_ts=_utc(l_s), is_exempt=False, outcome="Dispatched attack")
                msgs = [
                    InboxMessage(
                        msg_uid=f"bat-{ref_id}-{idx}",
                        category="battle_report",
                        coords=coords,
                        msg_date_text=_utc_to_local_str(_utc(b_s), tz_offset_s=3.0 * 3600.0),
                        subject="Battle report",
                        body_text="Battle report",
                        parsed_data={"outcome": "win", "defender": "Spacia"},
                    )
                    for idx, b_s in enumerate(battles_s)
                ]
                if msgs:
                    # Seed read timestamp +45s after each battle (matching live inbox polling latency).
                    for msg_i, b_s in zip(msgs, battles_s, strict=True):
                        db.record_game_messages([msg_i], ts=_utc(b_s) + 45.0)

                queues = tuple(
                    QueueJob(
                        category="fleet",
                        name=f"Attack → [{coords}] Spacia Planet",
                        detail="Outbound · 45 Transmitter",
                        remaining_text="00:40:00",
                        remaining_seconds=max(10.0, _utc(f_s) - ref_ts),
                        finish_ts=_utc(f_s),
                        origin_coords="02:380:12",
                    )
                    for f_s in inflight_s
                )

                # 1. DB BashTracker (used by executor pre-dispatch gate) blocks at ref_ts and opens at server reset.
                tracker = db.load_bash_tracker(now=ref_ts, specs=specs, active_queues=queues, own_coords={"02:380:12"})
                assert tracker.attacks_last_24h(coords, timestamp=ref_ts) == 4, f"REF#{ref_id} count mismatch"
                assert not tracker.can_attack(coords, is_inactive=True, is_spacia=True, timestamp=ref_ts)
                opens_ts = tracker.next_slot_opens_ts(coords, is_inactive=True, is_spacia=True, timestamp=ref_ts)
                assert abs(opens_ts - server_reset_ts) <= 5.0, (
                    f"REF#{ref_id} opens_ts drift {opens_ts - server_reset_ts}"
                )
                # Zero false block 5 seconds after server reset!
                assert tracker.can_attack(coords, is_inactive=True, is_spacia=True, timestamp=server_reset_ts + 5.0)

                # 2. Planner (hydrated from raid_stats + active_queues) does NOT propose an ATTACK at ref_ts.
                rstats = db.get_raid_stats(now=ref_ts, include_telemetry_summary=False)
                st_blocked = _raid_state_for_planner(
                    now_ts=ref_ts,
                    target_coords=coords,
                    is_spacia=True,
                    is_inactive=True,
                    raid_stats=rstats,
                    active_queues=queues,
                )
                acts_blocked = plan_actions(st_blocked, config=cfg, now_ts=ref_ts)
                assert not any(a.kind == "ATTACK" and coords in str(a.target_name) for a in acts_blocked), (
                    f"Planner proposed refused raid REF#{ref_id} on {coords}"
                )

                # 3. Planner DOES propose the ATTACK once the server reset passes (0 false blocks).
                st_open = _raid_state_for_planner(
                    now_ts=server_reset_ts + 10.0,
                    target_coords=coords,
                    is_spacia=True,
                    is_inactive=True,
                    raid_stats=rstats,
                    active_queues=(),
                )
                acts_open = plan_actions(st_open, config=cfg, now_ts=server_reset_ts + 10.0)
                assert any(a.kind == "ATTACK" and coords in str(a.target_name) for a in acts_open), (
                    f"False block after reset on REF#{ref_id}"
                )
                prevented += 1
            finally:
                db.close()

    assert prevented == 12

    # 4. Yellow inactive player (`hunter_z`, 4 prior arrivals in 24h) has 0 false blocks.
    t_hunter = _utc("2026-11-22 20:03:08")
    bt_yellow = BashTracker(specs=specs)
    for b_s in ("2026-11-22 08:41:57", "2026-11-22 15:17:26", "2026-11-22 16:30:44", "2026-11-22 16:41:02"):
        b_ts = _utc(b_s)
        bt_yellow.record_attack("02:266:08", timestamp=b_ts - 3600.0, arrival_ts=b_ts)
    assert bt_yellow.can_attack("02:266:08", is_inactive=True, is_spacia=False, timestamp=t_hunter)


def test_active_player_3_per_24h_uses_arrival_window_and_handles_out_of_order_inflight() -> None:
    t0 = _utc("2026-11-25 10:00:00")
    tracker = BashTracker()
    target = "02:380:09"

    # Attack 1: slow 5h flight (launch 10:00 -> arrival 15:00).
    # Attack 2: fast 1h flight (launch 11:00 -> arrival 12:00).
    # Attack 3: still in flight (launch +22h -> arrival +26h).
    tracker.record_attack(target, timestamp=t0, arrival_ts=t0 + 5 * 3600.0)
    tracker.record_attack(target, timestamp=t0 + 3600.0, arrival_ts=t0 + 2 * 3600.0)
    tracker.record_attack(target, timestamp=t0 + 22 * 3600.0, arrival_ts=t0 + 26 * 3600.0)

    # At t0 + 25h (Attack 1 launched 25h ago, Attack 2 launched 24h ago, Attack 3 still in flight):
    # Arrival 2 = t0+2h -> expires at t0+26h; Arrival 1 = t0+5h -> expires at t0+29h; Attack 3 in flight.
    # All 3 are STILL in the arrival-indexed 24h window -> 4th attack blocked!
    t_check = t0 + 25 * 3600.0
    assert tracker.attacks_last_24h(target, timestamp=t_check) == 3
    assert not tracker.can_attack(target, is_inactive=False, is_spacia=False, timestamp=t_check)
    assert tracker.next_slot_opens_ts(target, timestamp=t_check) == t0 + 26 * 3600.0

    # At t0 + 26h + 1s: fast Attack 2 (arrived at t0+2h) ages out even though slow Attack 1 launched earlier!
    t_open = t0 + 26 * 3600.0 + 1.0
    assert tracker.attacks_last_24h(target, timestamp=t_open) == 2
    assert tracker.can_attack(target, is_inactive=False, is_spacia=False, timestamp=t_open)


def test_stored_arrival_persistence_query_bash_window_and_reconciliation() -> None:
    t0 = _utc("2026-11-25 00:00:00")
    est_arr = estimate_attack_arrival_ts(
        "02:380:12", "02:273:06", "50x s3", researches={"r4": 8, "r5": 8, "r6": 8, "r7": 8, "r8": 8}, launch_ts=t0
    )
    assert est_arr is not None and est_arr > t0 + 3600.0

    dsn = get_shared_pg_harness().create_database(prefix="bash_arr_win", from_template=True)
    db = open_test_db(dsn)
    store = DatabaseStore.from_dsn(dsn)
    try:
        # 3 attacks with stored 4h arrival times; check at t0 + 25h (past launch+24h, before arrival+24h).
        for idx in range(3):
            l_ts = t0 + idx * 600.0
            db.record_raid(
                "02:380:09",
                attacked_ts=l_ts,
                arrival_ts=l_ts + 4 * 3600.0,
                is_exempt=False,
                outcome="Dispatched attack",
            )
        t_check = t0 + 25 * 3600.0
        tracker = db.load_bash_tracker(now=t_check)
        assert tracker.attacks_last_24h("02:380:09", timestamp=t_check) == 3
        assert not tracker.can_attack("02:380:09", timestamp=t_check)

        with store.session() as session:
            entries = query_bash_window(session, now_ts=t_check, max_hits=3)
        assert len(entries) == 1
        assert entries[0].target_coords == "02:380:09"
        assert entries[0].hits_in_window == 3
        assert entries[0].is_bash_blocked is True
        assert entries[0].next_slot_opens_ts == t0 + 28 * 3600.0

        # Loot aggregation ignores the metadata key cleanly, while history exposes arrival_ts.
        rstats = db.get_raid_stats(now=t_check, include_telemetry_summary=False)
        assert rstats["overall"]["total_loot"] == {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
        assert rstats["history"][0]["arrival_ts"] == t0 + 4 * 3600.0

        # Reconciling Attack 0 with an actual earlier battle report (3h30m flight instead of 4h est)
        # tightens next_slot_opens_ts to exact battle arrival + 24h!
        actual_arr0 = t0 + 3.5 * 3600.0
        db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="bat-exact-0",
                    category="battle_report",
                    coords="02:380:09",
                    msg_date_text=_utc_to_local_str(actual_arr0, tz_offset_s=0.0),
                    subject="Battle report",
                    body_text="Battle report",
                    parsed_data={"outcome": "win"},
                )
            ],
            ts=actual_arr0 + 30.0,
        )
        tracker_rec = db.load_bash_tracker(now=t_check)
        assert tracker_rec.next_slot_opens_ts("02:380:09", timestamp=t_check) == actual_arr0 + 86400.0
        assert extract_raid_arrival_ts('{"arrival_ts": 10500.0, "pig_iron": 10}', 10000.0) == 10500.0
    finally:
        store.close()
        db.close()


def test_tz_inference_queue_extraction_and_exact_server_reset_timer() -> None:
    base = _utc("2026-11-25 18:00:00")
    # UTC-3 account clock with one fresh read (+40s) and one 6h-late post-gate read -> still snaps to +3h.
    assert (
        infer_battle_tz_offset_seconds(
            [
                (_utc_to_local_str(base, tz_offset_s=10800.0), base + 40.0),
                (_utc_to_local_str(base - 3600.0, tz_offset_s=10800.0), base + 5 * 3600.0),
            ]
        )
        == 10800.0
    )
    # Europe/Berlin (+1h) clock -> -3600s offset.
    assert infer_battle_tz_offset_seconds([(_utc_to_local_str(base, tz_offset_s=-3600.0), base + 25.0)]) == -3600.0
    assert resolve_battle_impact_ts(_utc_to_local_str(base, tz_offset_s=10800.0), base + 40.0, 10800.0) == base

    # Outbound queue extractor keeps real outbound attacks, ignores returning & synthetic "in transit" placeholders.
    queues = (
        QueueJob(
            category="fleet",
            name="Attack → [02:273:06] Spacia Planet",
            detail="Outbound · 50 Transmitter",
            remaining_text="01:12:00",
            finish_ts=base + 4320.0,
        ),
        QueueJob(
            category="fleet",
            name="Attack → [02:273:06]",
            detail="Outbound · 50x s3",
            remaining_text="in transit",
            finish_ts=base + 1800.0,
        ),
        QueueJob(
            category="fleet",
            name="Attack ↩ [02:283:02] Spacia Planet",
            detail="Returning · 44 Transmitter",
            remaining_text="00:17:34",
            finish_ts=base + 1054.0,
        ),
    )
    finishes = extract_outbound_attack_finishes(queues, now_ts=base, own_coords={"02:380:12"})
    assert finishes == [("02:273:06", base + 4320.0)]

    # Unmatched manual outbound attack in active_queues is counted by reconcile_bash_arrivals.
    resolved = reconcile_bash_arrivals(
        [BashRaidInput("02:273:06", base - 3600.0, stored_arrival_ts=base - 1800.0)],
        [("02:273:06", base - 1800.0)],
        outbound_finishes=finishes,
        ref_now=base,
    )
    assert len(resolved) == 2
    assert resolved[1].source == "queue_unmatched" and resolved[1].arrival_ts == base + 4320.0

    # Exact Reset in timer: no +30s padding and no 60s floor on short timers.
    assert parse_bash_reset_seconds("Reset in 00:00:15") == 15.0 + BASH_RESET_SKEW_BUFFER_SECONDS
    short_html = (
        "<div>Attack (forbidden): Player was attacked too often by you (bash protection) "
        "( currently: 4 &bull; Reset in 00:00:15 )</div>"
    )
    parsed = parse_send_fleet_mission_block(short_html, "ATTACK")
    assert parsed is not None
    reason, cd_s, is_bash = parsed
    assert is_bash is True
    assert cd_s == 15.0 + BASH_RESET_SKEW_BUFFER_SECONDS
    assert "00:00:15" in reason

    # Exact server reset overwrites a longer stale fallback block cleanly.
    with tempfile.TemporaryDirectory(prefix="si_bash_blk_") as td:
        db = open_test_db(Path(td) / "blk.db")
        try:
            db.record_target_block(
                "02:380:09", blocked_until_ts=base + 21600.0, reason="Protection fallback", is_bash=False, ts=base
            )
            db.record_target_block(
                "02:380:09",
                blocked_until_ts=base + 603.0,
                reason="Attack (forbidden): bash protection (Reset in 00:10:00)",
                is_bash=True,
                ts=base + 1.0,
            )
            bt = db.load_bash_tracker(now=base + 2.0)
            assert bt.blocked_until("02:380:09", timestamp=base + 2.0) == base + 603.0
        finally:
            db.close()


def test_attack_command_aborts_before_browser_when_arrival_window_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Executor attack command rejects 5th Spacia raid before opening any browser page and reports exact reset CD."""
    ref_ts = _utc("2026-11-25 17:24:44")
    monkeypatch.setattr(time, "time", lambda: ref_ts)
    dsn = get_shared_pg_harness().create_database(prefix="bash_cmd_abort", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_bash_cmd_") as td:
        bridge = GameApiBridge(
            debug_port=19999,
            env_file=Path(td) / "no.env",
            db_path=dsn,
            log_dir=None,
            ensure_session_fn=lambda: None,
        )
        try:
            assert bridge.ctx.db is not None
            coords = "02:273:06"
            bridge.ctx.db.record_spy_report(
                SpyReport(target_coords=coords, owner="Spacia", resources=Resources(metal=100_000), is_spacia=True),
                is_inactive=True,
                status_color="yellow",
                ts=ref_ts - 600.0,
            )
            # Seed REF#10533: 1 launch >24h ago (arrived <24h ago) + 1 landed + 2 in flight.
            for l_s in (
                "2026-11-24 16:51:19",
                "2026-11-24 22:43:12",
                "2026-11-25 13:25:11",
                "2026-11-25 15:46:57",
            ):
                bridge.ctx.db.record_raid(coords, attacked_ts=_utc(l_s), is_exempt=False, outcome="Dispatched attack")
            for idx, b_s in enumerate(("2026-11-24 21:42:03", "2026-11-25 02:50:55")):
                bridge.ctx.db.record_game_messages(
                    [
                        InboxMessage(
                            msg_uid=f"cmd-bat-{idx}",
                            category="battle_report",
                            coords=coords,
                            msg_date_text=_utc_to_local_str(_utc(b_s), tz_offset_s=3.0 * 3600.0),
                            subject="Battle report",
                            body_text="Battle report",
                            parsed_data={"outcome": "win", "defender": "Spacia"},
                        )
                    ],
                    ts=_utc(b_s) + 45.0,
                )
            queues = (
                QueueJob(
                    category="fleet",
                    name=f"Attack → [{coords}] Spacia Planet",
                    detail="Outbound · 45 Transmitter",
                    remaining_text="00:08:12",
                    finish_ts=_utc("2026-11-25 17:32:56"),
                    origin_coords="02:380:12",
                ),
                QueueJob(
                    category="fleet",
                    name=f"Attack → [{coords}] Spacia Planet",
                    detail="Outbound · 50 Transmitter",
                    remaining_text="02:29:57",
                    finish_ts=_utc("2026-11-25 19:54:41"),
                    origin_coords="02:380:12",
                ),
            )
            st = _raid_state_for_planner(
                now_ts=ref_ts,
                target_coords=coords,
                is_spacia=True,
                is_inactive=True,
                raid_stats={},
                active_queues=queues,
            )
            bridge.state_cache.record_state(st, fetched_home=True, observed_active_planet=True)
            res = bridge.handle_command(
                {
                    "command": "attack",
                    "planet_id": 12476,
                    "target_coords": coords,
                    "ships": {"s3": 10},
                    "dry_run": True,
                }
            )
            assert res["executed"] is False
            msg = str(res["message"])
            assert "BashTracker 4/24h limit reached" in msg
            # Expected remaining cooldown = 21:42:03 - 17:24:44 = 15439s.
            assert "15439s cooldown remaining" in msg
        finally:
            bridge.close()
