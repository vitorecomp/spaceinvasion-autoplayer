"""Tests for automatic notification soft-delete (`dismissed`), resolution notes, scope, and History filters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import pytest

from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlannedAction,
    PlanetState,
    Resources,
)
from backend.db.repos.notifications import NotificationsRepository
from backend.db.session import DatabaseEngine, count_statements, db_uow
from backend.db.store import DatabaseStore
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge.furnace_duty_watchdog import check_furnace_duty_watchdog
from backend.session.client import PageViewLimiter
from backend.session.executor import ExecutionResult


def _make_state(
    *,
    ts: float = 1_760_000_000.0,
    s16_hub: int = 0,
    alerts: tuple[FleetAlert, ...] = (),
) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=10,
        fields_max=269,
        resources=Resources(pig_iron=100_000, metal=50_000, kryptonite=30_000, spice=20_000),
        storage=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        energy=EnergyBalance(produced=200, used=100),
        ships={"s16": s16_hub, "s3": 10} if s16_hub > 0 else {"s3": 10},
    )
    col = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:380:04",
        planet_type="normal",
        temperature=25,
        fields_used=5,
        fields_max=315,
        resources=Resources(pig_iron=10_000, metal=5_000, kryptonite=3_000, spice=2_000),
        storage=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        energy=EnergyBalance(produced=100, used=50),
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        timestamp=ts,
        planets=(hub, col),
        active_planet_id=101,
        fleet_alerts=alerts,
    )


def _open_bridge(pg_dsn: str, tmp_path: Path) -> ModularGameApiBridge:
    return ModularGameApiBridge(
        db_url=pg_dsn,
        env_file=tmp_path / ".env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0)),
    )


class _DummyExecutorClient:
    last_observed_active_planet_id = None
    last_observed_active_planet_confirmed = None
    last_snapshot_observed_active_planet = True

    def __init__(self, state: GameState) -> None:
        self._state = state

    def current_url(self) -> str:
        return "https://example.invalid/game"

    def read_full_snapshot(self, *args: Any, **kwargs: Any) -> GameState:
        return self._state

    def open_messages(self, folder_type: str = "inbox", *args: Any, **kwargs: Any) -> str:
        return "<html><body><div>Nachrichten</div></body></html>"


def test_action_aborted_autoclose_and_gate_resume_soft_delete(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        st = _make_state(ts=t0)
        br.state_cache.record_state(st, fetched_home=True)

        build_hub = PlannedAction("P1", "BUILD", 101, "02:380:12", "Pig iron mine", "Mine", executable_now=True)
        tr_hub = PlannedAction("P1", "TRANSPORT", 101, "02:380:12", "02:380:04", "Convoy", executable_now=True)
        build_col = PlannedAction("P2", "BUILD", 102, "02:380:04", "Metal mine", "Mine", executable_now=True)

        n_b_hub = br.lifecycle.record_action_validation_notification_locked(
            "build",
            ExecutionResult(
                executed=False, dry_run=False, action=build_hub, message="Planet switch failed on 02:380:12"
            ),
        )
        n_tr_hub = br.lifecycle.record_action_validation_notification_locked(
            "transport",
            ExecutionResult(executed=False, dry_run=False, action=tr_hub, message="Planet switch failed on 02:380:12"),
        )
        n_b_col = br.lifecycle.record_action_validation_notification_locked(
            "build",
            ExecutionResult(
                executed=False, dry_run=False, action=build_col, message="Planet switch failed on 02:380:04"
            ),
        )
        assert n_b_hub and n_tr_hub and n_b_col

        # Execute BUILD cleanly on 02:380:12 -> ONLY BUILD abort on 02:380:12 auto-dismisses with details.resolution.
        exec_ok = ExecutionResult(executed=True, dry_run=False, action=build_hub, message="Started Pig iron mine")
        with patch("backend.session.executor.ActionExecutor.execute_action", return_value=exec_ok):
            res = br.execution.execute_and_summarize(
                "build",
                _DummyExecutorClient(st),  # type: ignore[arg-type]
                st,
                build_hub,
                dry_run=False,
            )
        assert res["executed"] is True

        active_items = br.handle_command({"command": "notifications_list"})["items"]
        assert isinstance(active_items, list)
        active_ids = {int(row["id"]) for row in active_items}
        assert int(n_b_hub["id"]) not in active_ids
        assert {int(n_tr_hub["id"]), int(n_b_col["id"])} <= active_ids

        # Soft delete only: row remains preserved in DB & visible under status="dismissed" / "history".
        b_hub_row = br.handle_command({"command": "notification_get", "notification_id": int(n_b_hub["id"])})["item"]
        assert isinstance(b_hub_row, Mapping)
        assert b_hub_row["status"] == "dismissed"
        res_meta = b_hub_row["details"]["resolution"]
        assert res_meta["who"] == "bot:executor"
        assert "BUILD" in res_meta["why"] and "02:380:12" in res_meta["why"]
        assert isinstance(res_meta["when"], (int, float))

        # Gate + login alerts: one read, one unread -> bot resume soft-deletes BOTH cleanly.
        br.record_antibot_pause(RuntimeError("CAPTCHA required"))
        br.record_login_pause(RuntimeError("Login required"))
        pre_active = {
            str(r["category"]): int(r["id"]) for r in br.handle_command({"command": "notifications_list"})["items"]
        }  # type: ignore[index]
        assert {"captcha_gate", "login_gate"} <= set(pre_active)
        br.handle_command(
            {"command": "notification_ack", "notification_id": pre_active["login_gate"], "status": "read"}
        )

        resumed = br.handle_command({"command": "bot_control", "paused": False})
        assert resumed["ok"] is True

        post_active = br.handle_command({"command": "notifications_list"})["items"]
        assert not any(r.get("category") in ("captcha_gate", "login_gate") for r in post_active)  # type: ignore[attr-defined]

        hist = br.handle_command({"command": "notifications_list", "status": "history"})["items"]
        hist_by_id = {int(r["id"]): r for r in hist}  # type: ignore[attr-defined]
        for cat in ("captcha_gate", "login_gate"):
            gid = pre_active[cat]
            assert hist_by_id[gid]["status"] == "dismissed"
            assert hist_by_id[gid]["details"]["resolution"]["who"] == "bot:gate_resume"
            assert hist_by_id[gid]["details"]["resolution"]["why"]
    finally:
        br.close()


def test_escape_alert_resolution_and_info_24h_soft_delete(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        alert = FleetAlert(
            mission="ATTACK",
            hostile=True,
            attacker="Raider",
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            origin_coords="02:390:01",
            remaining_seconds=600.0,
        )
        st_hostile = _make_state(ts=t0, s16_hub=5, alerts=(alert,))
        br.state_cache.record_state(st_hostile, fetched_home=True)

        p0_esc = PlannedAction("P0", "ESCAPE_FLIGHT", 101, "02:380:12", "Escape", "Hostile escape", executable_now=True)
        standing_esc = PlannedAction(
            "P1",
            "ESCAPE_FLIGHT",
            101,
            "02:380:12",
            "Standing save -> [02:380:04]",
            "Standing starbase save (~20m window) [Standing save]",
            executable_now=True,
        )
        p0_abort = ExecutionResult(
            executed=False,
            dry_run=False,
            action=p0_esc,
            message="No free fleet slot (14/14)",
            observed_fleet_slots_available=14,
            observed_fleet_slots_filled=14,
            target_block_reason="fleet_slot_busy",
        )
        with patch("backend.session.executor.ActionExecutor.execute_action", return_value=p0_abort):
            br.execution.execute_and_summarize(
                "escape_flight",
                _DummyExecutorClient(st_hostile),  # type: ignore[arg-type]
                st_hostile,
                p0_esc,
                dry_run=False,
            )
        ref_hostile = br.lifecycle.record_action_validation_notification_locked(
            "escape_flight",
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=p0_esc,
                message="Insufficient spice for escape fuel",
                details={"ships": {"s16": 5}},
            ),
        )
        ref_standing = br.lifecycle.record_action_validation_notification_locked(
            "escape_flight",
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=standing_esc,
                message="Insufficient spice for standing save",
                details={"ships": {"s16": 5}},
            ),
        )
        assert ref_hostile and ref_standing
        assert ref_hostile["id"] != ref_standing["id"]

        # Create old info, newer info, requires_action info, and warning notifications.
        info_old = br.ctx.db.create_or_bump_notification(
            title="Old info", message="Inspect completed", severity="info", category="inventory_inspect", ts=t0
        )
        info_action = br.ctx.db.create_or_bump_notification(
            title="Action info",
            message="Operator step",
            severity="info",
            category="custom",
            requires_action=True,
            ts=t0,
        )
        warn_old = br.ctx.db.create_or_bump_notification(
            title="Old warn", message="Keep warning", severity="warning", category="furnace_duty_low", ts=t0
        )
        info_recent = br.ctx.db.create_or_bump_notification(
            title="Recent info",
            message="Keep under 24h",
            severity="info",
            category="shop_claim_free",
            ts=t0 + 12.0 * 3600.0,
        )

        # Home refresh at t0 + 25h with alert cleared (but 5 s16 still docked on hub):
        # - hostile escape_blocked_no_slot + hostile escape_starbase_refused resolve
        # - standing save refusal stays active while s16 remain docked
        # - >24h plain info soft-deletes; <24h info, action info, and warning remain active.
        st_clear = _make_state(ts=t0 + 25.0 * 3600.0, s16_hub=5, alerts=())
        br.state_cache.record_state(st_clear, fetched_home=True)

        active_after = br.handle_command({"command": "notifications_list"})["items"]
        active_cats = {str(r["category"]) for r in active_after}  # type: ignore[attr-defined]
        active_ids = {int(r["id"]) for r in active_after}  # type: ignore[attr-defined]
        assert "escape_blocked_no_slot" not in active_cats
        assert int(ref_hostile["id"]) not in active_ids
        assert int(ref_standing["id"]) in active_ids
        assert int(info_old["id"]) not in active_ids
        assert {int(info_action["id"]), int(warn_old["id"]), int(info_recent["id"])} <= active_ids

        # Once hub starbases launch/undock (s16 == 0) and t0+37h arrives, both standing refusal and recent info dismiss.
        st_undocked = _make_state(ts=t0 + 37.0 * 3600.0, s16_hub=0, alerts=())
        br.state_cache.record_state(st_undocked, fetched_home=True)
        final_active_ids = {int(r["id"]) for r in br.handle_command({"command": "notifications_list"})["items"]}  # type: ignore[attr-defined]
        assert int(ref_standing["id"]) not in final_active_ids
        assert int(info_recent["id"]) not in final_active_ids

        # Verify soft delete only: every notification ever created is still in status="all".
        all_rows = br.handle_command({"command": "notifications_list", "status": "all", "limit": 100})["items"]
        all_by_id = {int(r["id"]): r for r in all_rows}  # type: ignore[attr-defined]
        assert all_by_id[int(info_old["id"])]["status"] == "dismissed"
        assert all_by_id[int(info_old["id"])]["details"]["resolution"]["who"] == "bot:info_ttl"
        assert all_by_id[int(ref_standing["id"])]["status"] == "dismissed"
        assert all_by_id[int(ref_standing["id"])]["details"]["resolution"]["who"] == "bot:hostile_lifecycle"
    finally:
        br.close()


def test_notification_ack_note_and_ack_all_scopes(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        r_u1 = br.ctx.db.create_or_bump_notification(
            title="U1", message="m1", severity="warning", details={"k": 1}, ts=t0
        )
        r_u2 = br.ctx.db.create_or_bump_notification(title="U2", message="m2", severity="warning", ts=t0 + 1)
        r_r1 = br.ctx.db.create_or_bump_notification(title="R1", message="m3", severity="warning", ts=t0 + 2)
        r_r2 = br.ctx.db.create_or_bump_notification(title="R2", message="m4", severity="warning", ts=t0 + 3)

        # (2) notification_ack stores optional note inside details.resolution while keeping original details.
        acked = br.handle_command(
            {
                "command": "notification_ack",
                "notification_id": int(r_u1["id"]),
                "status": "read",
                "note": "Checked hulls in Hangar",
            }
        )["item"]
        assert isinstance(acked, Mapping)
        assert acked["status"] == "read"
        assert acked["details"]["k"] == 1
        assert acked["details"]["resolution"]["who"] == "operator"
        assert acked["details"]["resolution"]["why"] == "Checked hulls in Hangar"

        # Mark r_r1 and r_r2 read cleanly so we have 3 read + 1 unread.
        for rid in (int(r_r1["id"]), int(r_r2["id"])):
            br.handle_command({"command": "notification_ack", "notification_id": rid, "status": "read"})

        # Default scope ("unread") dismisses ONLY unread u2, leaving all 3 read rows untouched!
        res_unread = br.handle_command({"command": "notifications_ack_all", "status": "dismissed"})
        assert res_unread["updated_count"] == 1
        assert len(br.handle_command({"command": "notifications_list"})["items"]) == 3

        # Scope "read" dismisses ONLY read rows, leaving any new unread untouched!
        r_u3 = br.ctx.db.create_or_bump_notification(title="U3", message="m5", severity="warning", ts=t0 + 4)
        res_read = br.handle_command(
            {
                "command": "notifications_ack_all",
                "status": "dismissed",
                "scope": "read",
                "note": "Cleared treated read queue",
            }
        )
        assert res_read["updated_count"] == 3
        active_left = br.handle_command({"command": "notifications_list"})["items"]
        assert [int(x["id"]) for x in active_left] == [int(r_u3["id"])]

        # Previously dismissed u2 MUST NOT have its original resolution overwritten by later ack_all.
        u2_hist = br.handle_command({"command": "notification_get", "notification_id": int(r_u2["id"])})["item"]
        r1_hist = br.handle_command({"command": "notification_get", "notification_id": int(r_r1["id"])})["item"]
        assert u2_hist["details"]["resolution"]["why"] == "Bulk dismissed (unread)"  # type: ignore[index]
        assert r1_hist["details"]["resolution"]["why"] == "Cleared treated read queue"  # type: ignore[index]

        # Scope "all" sweeps both unread and read active rows into dismissed.
        r_r3 = br.ctx.db.create_or_bump_notification(
            title="R3", message="m6", severity="info", status="read", ts=t0 + 5
        )
        res_all = br.handle_command(
            {"command": "notifications_ack_all", "status": "dismissed", "scope": "all", "note": "Clear all active"}
        )
        assert res_all["updated_count"] == 2
        assert br.handle_command({"command": "notifications_list"})["items"] == []
        assert r_r3["id"] in {
            int(x["id"]) for x in br.handle_command({"command": "notifications_list", "status": "dismissed"})["items"]
        }  # type: ignore[attr-defined]

        # Invalid scope rejected loudly.
        with pytest.raises(ApiRequestError):
            br.handle_command({"command": "notifications_ack_all", "status": "dismissed", "scope": "invalid"})
    finally:
        br.close()


def test_acknowledge_all_with_scope_and_resolution_stays_single_sql_statement(pg_dsn: str) -> None:
    store = DatabaseStore.from_dsn(pg_dsn)
    ts = 1_760_000_000.0
    try:
        with store.repositories() as repos:
            for idx in range(5):
                repos.notifications.create_or_bump(
                    title=f"Bulk {idx}",
                    message="Body",
                    status="read" if idx < 3 else "unread",
                    dedupe_key=f"scope_sql_{idx}",
                    ts=ts + idx,
                )
    finally:
        store.close()

    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
        with count_statements(db, max_statements=1) as c_sql:
            with db_uow(db) as session:
                updated = NotificationsRepository(session).acknowledge_all(
                    status="dismissed",
                    scope="all",
                    note="One statement sweep",
                    ts=ts + 100.0,
                )
                assert updated == 5
        assert c_sql.count == 1


def test_furnace_watchdog_ignores_unknown_binding_and_empty_buildings_before_recovery(
    pg_dsn: str, tmp_path: Path
) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        alert = br.ctx.db.create_or_bump_notification(
            title="Low Blast furnace duty: 0/1 ON (0%)",
            message="Blast furnace OFF while Metal binds.",
            severity="warning",
            category="furnace_duty_low",
            action_kind="THROTTLE_BUILDING",
            dedupe_key="furnace_duty_low:test",
            ts=t0,
        )

        st_no_buildings = _make_state(ts=t0 + 60.0)
        assert check_furnace_duty_watchdog(br.ctx, st_no_buildings, now_ts=t0 + 60.0) is False
        assert (
            br.handle_command({"command": "notification_get", "notification_id": int(alert["id"])})["item"]["status"]
            == "unread"
        )  # type: ignore[index]

        p_hub_off = replace(
            st_no_buildings.planets[0],
            buildings={"b2": 5},
            economy_rates={"resource2": 0},
        )
        st_unknown_binding = replace(st_no_buildings, planets=(p_hub_off, st_no_buildings.planets[1]), raid_stats={})
        assert check_furnace_duty_watchdog(br.ctx, st_unknown_binding, now_ts=t0 + 120.0) is False
        assert (
            br.handle_command({"command": "notification_get", "notification_id": int(alert["id"])})["item"]["status"]
            == "unread"
        )  # type: ignore[index]

        st_non_metal = replace(st_unknown_binding, raid_stats={"hub_truth": {"binding": "pig_iron"}})
        assert check_furnace_duty_watchdog(br.ctx, st_non_metal, now_ts=t0 + 180.0) is False
        row = br.handle_command({"command": "notification_get", "notification_id": int(alert["id"])})["item"]
        assert isinstance(row, Mapping)
        assert row["status"] == "dismissed"
        assert row["details"]["resolution"]["who"] == "bot:furnace_watchdog"
        assert "pig_iron" in row["details"]["resolution"]["why"]
    finally:
        br.close()


def test_escape_exec_requires_zero_s16_and_separates_hostile_from_standing_modes(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        alert = FleetAlert(
            mission="ATTACK",
            hostile=True,
            attacker="Raider",
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            origin_coords="02:390:01",
            remaining_seconds=600.0,
        )
        st_hostile = _make_state(ts=t0, s16_hub=5, alerts=(alert,))
        br.state_cache.record_state(st_hostile, fetched_home=True)

        p0_esc = PlannedAction("P0", "ESCAPE_FLIGHT", 101, "02:380:12", "Escape", "Hostile escape", executable_now=True)
        standing_esc = PlannedAction(
            "P1",
            "ESCAPE_FLIGHT",
            101,
            "02:380:12",
            "Standing save -> [02:380:04]",
            "Standing starbase save (~20m window) [Standing save]",
            executable_now=True,
        )
        with patch(
            "backend.session.executor.ActionExecutor.execute_action",
            return_value=ExecutionResult(
                executed=False,
                dry_run=False,
                action=p0_esc,
                message="No free fleet slot (14/14)",
                observed_fleet_slots_available=14,
                observed_fleet_slots_filled=14,
                target_block_reason="fleet_slot_busy",
            ),
        ):
            br.execution.execute_and_summarize(
                "escape_flight",
                _DummyExecutorClient(st_hostile),  # type: ignore[arg-type]
                st_hostile,
                p0_esc,
                dry_run=False,
            )
        ref_hostile = br.lifecycle.record_action_validation_notification_locked(
            "escape_flight",
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=p0_esc,
                message="Insufficient spice",
                details={"ships": {"s16": 5}},
            ),
        )
        ref_standing = br.lifecycle.record_action_validation_notification_locked(
            "escape_flight",
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=standing_esc,
                message="Insufficient spice for standing save",
                details={"ships": {"s16": 5}},
            ),
        )
        assert ref_hostile and ref_standing and int(ref_hostile["id"]) != int(ref_standing["id"])

        # Hostile escape leaving 5 s16 docked closes escape_blocked_no_slot ONLY, keeping both starbase alerts active.
        st_partial = _make_state(ts=t0 + 10.0, s16_hub=5, alerts=(alert,))
        with patch(
            "backend.session.executor.ActionExecutor.execute_action",
            return_value=ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_esc,
                message="Launched cargo escape",
                observed_fleet_slots_available=14,
                observed_fleet_slots_filled=1,
                updated_state=st_partial,
            ),
        ):
            br.execution.execute_and_summarize(
                "escape_flight",
                _DummyExecutorClient(st_partial),  # type: ignore[arg-type]
                st_hostile,
                p0_esc,
                dry_run=False,
            )
        cats_after_partial = {
            str(r["category"]): int(r["id"]) for r in br.handle_command({"command": "notifications_list"})["items"]
        }  # type: ignore[attr-defined]
        assert "escape_blocked_no_slot" not in cats_after_partial
        ids_after_partial = {int(r["id"]) for r in br.handle_command({"command": "notifications_list"})["items"]}  # type: ignore[attr-defined]
        assert {int(ref_hostile["id"]), int(ref_standing["id"])} <= ids_after_partial

        # Standing save launching all s16 closes ONLY standing_save=True alert, NEVER hostile slot/refusal alerts.
        slot_alert_2 = br.ctx.db.create_or_bump_notification(
            title="Escape blocked",
            message="No slots",
            severity="error",
            category="escape_blocked_no_slot",
            planet_coords="02:380:12",
            details={"planet_id": 101},
            ts=t0 + 20.0,
        )
        st_calm_pre = _make_state(ts=t0 + 24.0, s16_hub=5, alerts=())
        st_zero_s16 = _make_state(ts=t0 + 25.0, s16_hub=0, alerts=())
        with patch(
            "backend.session.executor.ActionExecutor.execute_action",
            return_value=ExecutionResult(
                executed=True,
                dry_run=False,
                action=standing_esc,
                message="Launched starbase standing save",
                updated_state=st_zero_s16,
            ),
        ):
            br.execution.execute_and_summarize(
                "escape_flight",
                _DummyExecutorClient(st_zero_s16),  # type: ignore[arg-type]
                st_calm_pre,
                standing_esc,
                dry_run=False,
            )
        ids_after_standing = {int(r["id"]) for r in br.handle_command({"command": "notifications_list"})["items"]}  # type: ignore[attr-defined]
        assert int(ref_standing["id"]) not in ids_after_standing
        assert {int(ref_hostile["id"]), int(slot_alert_2["id"])} <= ids_after_standing

        # Hostile escape launching all s16 closes hostile refusal and hostile slot alert.
        with patch(
            "backend.session.executor.ActionExecutor.execute_action",
            return_value=ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_esc,
                message="Launched starbases on hostile escape",
                updated_state=st_zero_s16,
            ),
        ):
            br.execution.execute_and_summarize(
                "escape_flight",
                _DummyExecutorClient(st_zero_s16),  # type: ignore[arg-type]
                st_partial,
                p0_esc,
                dry_run=False,
            )
        assert br.handle_command({"command": "notifications_list"})["items"] == []
    finally:
        br.close()


def test_pending_battle_check_and_post_reload_preboot_alerts_stay_protected(pg_dsn: str, tmp_path: Path) -> None:
    cur_t = [float(int(time.time()))]
    with patch("time.time", side_effect=lambda: cur_t[0]):
        t0 = cur_t[0]
        br = _open_bridge(pg_dsn, tmp_path)
        try:
            assert br.ctx.db is not None
            alert = FleetAlert(
                mission="ATTACK",
                hostile=True,
                attacker="Raider",
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                origin_coords="02:390:01",
                remaining_seconds=30.0,
            )
            st_active = _make_state(ts=t0, s16_hub=5, alerts=(alert,))
            br.state_cache.record_state(st_active, fetched_home=True)

            p0_esc = PlannedAction(
                "P0", "ESCAPE_FLIGHT", 101, "02:380:12", "Escape", "Hostile escape", executable_now=True
            )
            with patch(
                "backend.session.executor.ActionExecutor.execute_action",
                return_value=ExecutionResult(
                    executed=False,
                    dry_run=False,
                    action=p0_esc,
                    message="No free fleet slot (14/14)",
                    observed_fleet_slots_available=14,
                    observed_fleet_slots_filled=14,
                    target_block_reason="fleet_slot_busy",
                ),
            ):
                br.execution.execute_and_summarize(
                    "escape_flight",
                    _DummyExecutorClient(st_active),  # type: ignore[arg-type]
                    st_active,
                    p0_esc,
                    dry_run=False,
                )
            ref_hostile = br.lifecycle.record_action_validation_notification_locked(
                "escape_flight",
                ExecutionResult(
                    executed=False,
                    dry_run=False,
                    action=p0_esc,
                    message="Insufficient spice",
                    details={"ships": {"s16": 5}},
                ),
            )
            br.record_antibot_pause(RuntimeError("CAPTCHA open"))
            br.ctx.db.create_or_bump_notification(
                title="Low Blast furnace duty: 0/1 ON",
                message="Pre-boot furnace off",
                severity="warning",
                category="furnace_duty_low",
                dedupe_key="furnace_duty_low:preboot",
                ts=t0,
            )
            assert ref_hostile is not None

            # Simulate API reload while attack is active -> active_attacks persists and hydrates on br2.
            br.lifecycle.persist_runtime_state()
        finally:
            br.close()

        cur_t[0] = t0 + 10.0
        br2 = _open_bridge(pg_dsn, tmp_path)
        try:
            # Incomplete first snapshot after reload (fetched_home=False, ships={}, buildings={}, unknown binding):
            # ZERO pre-boot gate/escape/furnace rows may be closed.
            cur_t[0] = t0 + 15.0
            st_incomplete = _make_state(ts=cur_t[0], s16_hub=0, alerts=())
            hub_no_ships = replace(st_incomplete.planets[0], ships={}, buildings={})
            st_boot_partial = replace(st_incomplete, planets=(hub_no_ships, st_incomplete.planets[1]), raid_stats={})
            br2.state_cache.record_state(st_boot_partial, fetched_home=False)
            check_furnace_duty_watchdog(br2.ctx, st_boot_partial, now_ts=cur_t[0])

            pre_cats = {str(r["category"]) for r in br2.handle_command({"command": "notifications_list"})["items"]}  # type: ignore[attr-defined]
            assert {"captcha_gate", "escape_blocked_no_slot", "escape_starbase_refused", "furnace_duty_low"} <= pre_cats

            # First fetched_home=True right after impact (t0+46 > t0+30/+45, before battle folder check):
            # pending_battle_checks keeps escape alerts active!
            cur_t[0] = t0 + 46.0
            st_impact = _make_state(ts=cur_t[0], s16_hub=5, alerts=())
            br2.state_cache.record_state(st_impact, fetched_home=True)
            cats_pending_battle = {
                str(r["category"]) for r in br2.handle_command({"command": "notifications_list"})["items"]
            }  # type: ignore[attr-defined]
            assert {"captcha_gate", "escape_blocked_no_slot", "escape_starbase_refused", "furnace_duty_low"} <= (
                cats_pending_battle
            )

            # Once battle folder check completes and resolves pending check, hostile escape alerts soft-delete.
            st_battle_unread = replace(st_impact, unread_messages={"battle": 1, "total": 1})
            br2.intel_sync.sync_spio_if_unread(_DummyExecutorClient(st_battle_unread), st_battle_unread, force=True)  # type: ignore[arg-type]
            cats_after_battle = {
                str(r["category"]) for r in br2.handle_command({"command": "notifications_list"})["items"]
            }  # type: ignore[attr-defined]
            assert "escape_blocked_no_slot" not in cats_after_battle
            assert "escape_starbase_refused" not in cats_after_battle
            assert {"captcha_gate", "furnace_duty_low"} <= cats_after_battle
        finally:
            br2.close()


def test_autoclose_sql_filters_past_120_unrelated_active_notifications(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        br.record_antibot_pause(RuntimeError("Gate old"))
        f_alert = br.ctx.db.create_or_bump_notification(
            title="Old furnace alert",
            message="0/1 ON",
            severity="warning",
            category="furnace_duty_low",
            dedupe_key="furnace_duty_low:old",
            ts=t0 + 1.0,
        )
        e_alert = br.ctx.db.create_or_bump_notification(
            title="Old escape slot alert",
            message="Busy",
            severity="error",
            category="escape_blocked_no_slot",
            planet_coords="02:380:12",
            details={"planet_id": 101},
            ts=t0 + 2.0,
        )
        # Seed >120 newer active `read` info rows so limit=100 naive scans would miss the 3 alerts above.
        for idx in range(130):
            br.ctx.db.create_or_bump_notification(
                title=f"Noise {idx}",
                message="Already read",
                severity="info",
                status="read",
                dedupe_key=f"noise_{idx}",
                ts=t0 + 100.0 + idx,
            )

        br.handle_command({"command": "bot_control", "paused": False})
        st_rec = _make_state(ts=t0 + 300.0, s16_hub=0, alerts=())
        p_on = replace(st_rec.planets[0], buildings={"b2": 4}, economy_rates={"resource2": 100})
        st_on = replace(st_rec, planets=(p_on, st_rec.planets[1]), raid_stats={"hub_truth": {"binding": "metal"}})
        br.state_cache.record_state(st_on, fetched_home=True)
        check_furnace_duty_watchdog(br.ctx, st_on, now_ts=t0 + 300.0)

        active_cats = {
            str(r["category"])
            for r in br.ctx.db.get_notifications(
                status="active", categories=("captcha_gate", "furnace_duty_low", "escape_blocked_no_slot"), limit=50
            )
        }
        assert active_cats == set()
        assert (
            br.handle_command({"command": "notification_get", "notification_id": int(f_alert["id"])})["item"]["status"]
            == "dismissed"
        )  # type: ignore[index]
        assert (
            br.handle_command({"command": "notification_get", "notification_id": int(e_alert["id"])})["item"]["status"]
            == "dismissed"
        )  # type: ignore[index]
    finally:
        br.close()


def test_bulk_dismiss_read_without_note_preserves_existing_operator_resolution(pg_dsn: str, tmp_path: Path) -> None:
    t0 = 1_760_000_000.0
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        r_noted = br.ctx.db.create_or_bump_notification(title="Noted", message="m1", severity="warning", ts=t0)
        r_plain = br.ctx.db.create_or_bump_notification(title="Plain", message="m2", severity="warning", ts=t0 + 1.0)
        br.handle_command(
            {
                "command": "notification_ack",
                "notification_id": int(r_noted["id"]),
                "status": "read",
                "note": "Inspected manually",
            }
        )
        br.handle_command({"command": "notification_ack", "notification_id": int(r_plain["id"]), "status": "read"})

        # Clicking Dismiss Read (scope="read", no note) must keep r_noted's saved resolution note intact.
        res = br.handle_command({"command": "notifications_ack_all", "status": "dismissed", "scope": "read"})
        assert res["updated_count"] == 2
        noted_hist = br.handle_command({"command": "notification_get", "notification_id": int(r_noted["id"])})["item"]
        plain_hist = br.handle_command({"command": "notification_get", "notification_id": int(r_plain["id"])})["item"]
        assert noted_hist["status"] == "dismissed"  # type: ignore[index]
        assert noted_hist["details"]["resolution"]["why"] == "Inspected manually"  # type: ignore[index]
        assert plain_hist["details"]["resolution"]["why"] == "Bulk dismissed (read)"  # type: ignore[index]
    finally:
        br.close()
