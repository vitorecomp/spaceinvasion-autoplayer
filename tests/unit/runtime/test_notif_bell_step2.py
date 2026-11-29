"""Tests for notification actionability, info read-defaults, and 6-hour abort dedupe."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core.model import (
    EnergyBalance,
    GameState,
    PlannedAction,
    PlanetState,
    Resources,
)
from backend.core.notifications import (
    ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
    ACTION_REQUIRED_CATEGORIES,
    build_action_validation_dedupe_key,
    classify_action_abort_reason,
    merge_notification_details_requires_action,
    notification_requires_action,
    notification_severity_rank,
)
from backend.db.store import DatabaseStore
from backend.parsing.models import InboxMessage
from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.runtime.api.handlers._exec_inventory_log import record_inventory_inspect_telemetry
from backend.runtime.api.handlers._exec_missions_card_log import record_card_probe_telemetry
from backend.runtime.api.handlers._exec_shop_claim_log import record_shop_claim_telemetry
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge._loss_alert import notify_defense_battle_loss_report
from backend.runtime.bridge._space_pass_hold import sync_space_pass_notifications_for_db
from backend.runtime.bridge.universe_guard import (
    UniverseMismatchError,
    build_universe_mismatch_notification,
    verify_or_stamp_live_universe,
)
from backend.session.client import PageViewLimiter
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.executor import ExecutionResult


def _make_state(*, universe_id: int = 31, ts: float = 1_760_000_000.0) -> GameState:
    planet = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:380:06",
        planet_type="planet",
        temperature=20,
        fields_used=10,
        fields_max=200,
        resources=Resources(pig_iron=10_000, metal=5_000, kryptonite=3_000, spice=2_000),
        storage=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        energy=EnergyBalance(produced=200, used=100),
    )
    return GameState(
        universe_id=universe_id,
        user_id=1,
        nickname="Hero",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=101,
    )


def _open_bridge(pg_dsn: str, tmp_path: Path) -> ModularGameApiBridge:
    return ModularGameApiBridge(
        db_url=pg_dsn,
        env_file=tmp_path / ".env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0)),
    )


def test_core_requires_action_and_abort_reason_helpers() -> None:
    assert ACTION_REQUIRED_CATEGORIES == frozenset({"captcha_gate", "antibot", "login_gate"})
    for gate_cat in ("captcha_gate", "antibot", "login_gate", "CAPTCHA_GATE"):
        assert notification_requires_action(gate_cat) is True
        assert notification_requires_action(gate_cat, {"requires_action": False}) is True

    for passive_cat in ("action_aborted", "action_validation", "attack_loss", "universe_mismatch", "space_pass"):
        assert notification_requires_action(passive_cat) is False
        assert notification_requires_action(passive_cat, {"requires_action": True}) is True
        assert notification_requires_action(passive_cat, details_json='{"requires_action": true}') is True
        assert notification_requires_action(passive_cat, details_json='{"requires_action": false}') is False
        assert notification_requires_action(passive_cat, {"requires_action": "true"}) is False
        assert notification_requires_action(passive_cat, details_json="{invalid") is False

    assert merge_notification_details_requires_action({"a": 1}, None) == {"a": 1}
    assert merge_notification_details_requires_action({"a": 1}, True) == {"a": 1, "requires_action": True}
    assert merge_notification_details_requires_action(None, False) == {"requires_action": False}

    assert classify_action_abort_reason("No cargo hulls stationed on [02:380:06].") == "no_cargo_hulls"
    assert classify_action_abort_reason("Request timed out after 10s.") == "server_timeout"
    assert classify_action_abort_reason("Not enough Pig iron for build.") == "insufficient_resources"
    assert classify_action_abort_reason("Fleet slots full right now.") == "fleet_slots_full"
    assert classify_action_abort_reason("") == "unknown"
    slug_a = classify_action_abort_reason("Unexpected target block at 01:02:03 for 15s")
    slug_b = classify_action_abort_reason("Unexpected target block at 04:05:06 for 99s")
    assert slug_a == slug_b == "unexpected_target_block_at_for_s"

    long_key = build_action_validation_dedupe_key("abort", "RAID", "02:380:06", "X" * 220, "no_cargo_hulls")
    long_key2 = build_action_validation_dedupe_key("abort", "RAID", "02:380:06", "X" * 219 + "Y", "no_cargo_hulls")
    assert len(long_key) <= 180 and len(long_key2) <= 180
    assert long_key != long_key2

    assert (
        notification_severity_rank("info")
        < notification_severity_rank("warning")
        < notification_severity_rank("error")
        < notification_severity_rank("critical")
    )


def test_repo_read_init_requires_action_and_six_hour_dedupe(pg_dsn: str) -> None:
    store = DatabaseStore.from_dsn(pg_dsn)
    t0 = 1_760_000_000.0
    try:
        with store.repositories() as repos:
            info_rec = repos.notifications.create_or_bump(
                title="Passive log",
                message="Completed inspect",
                severity="info",
                category="inventory_inspect",
                dedupe_key="log:info:1",
                status="read",
                ts=t0,
            )
            assert info_rec.status == "read"
            assert info_rec.acknowledged_ts == t0
            assert info_rec.requires_action is False
            assert repos.notifications.unread_count() == 0

            flagged_rec = repos.notifications.create_or_bump(
                title="Manual check requested",
                message="Please inspect",
                severity="warning",
                category="custom_check",
                dedupe_key="custom:flag",
                requires_action=True,
                ts=t0 + 1.0,
            )
            assert flagged_rec.status == "unread"
            assert flagged_rec.requires_action is True

            gate_rec = repos.notifications.create_or_bump(
                title="CAPTCHA Gate",
                message="Solve gate",
                severity="error",
                category="captcha_gate",
                dedupe_key="captcha:gate",
                requires_action=False,
                ts=t0 + 2.0,
            )
            assert gate_rec.requires_action is True

            # Ack gate row, then immediately hit gate again -> MUST create a new unread row.
            acked_gate = repos.notifications.acknowledge(gate_rec.id, status="read", ts=t0 + 3.0)
            assert acked_gate is not None and acked_gate.status == "read"
            next_gate = repos.notifications.create_or_bump(
                title="CAPTCHA Gate",
                message="Solve gate again",
                severity="error",
                category="captcha_gate",
                dedupe_key="captcha:gate",
                ts=t0 + 4.0,
            )
            assert next_gate.id != gate_rec.id
            assert next_gate.status == "unread"

            # 6h dedupe window: mark read, keep read on equal/lower severity, reopen only on severity rise, split >6h.
            abort_1 = repos.notifications.create_or_bump(
                title="RAID aborted",
                message="No cargo hulls stationed",
                severity="warning",
                category="action_aborted",
                dedupe_key="abort:RAID:02:380:06:Target:no_cargo_hulls",
                dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
                ts=t0 + 10.0,
            )
            assert abort_1.occurrence_count == 1 and abort_1.status == "unread"
            repos.notifications.acknowledge(abort_1.id, status="read", ts=t0 + 20.0)

            abort_2 = repos.notifications.create_or_bump(
                title="RAID aborted",
                message="No cargo hulls stationed (repeat)",
                severity="info",
                category="action_aborted",
                dedupe_key="abort:RAID:02:380:06:Target:no_cargo_hulls",
                dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
                ts=t0 + 3_600.0,
            )
            assert abort_2.id == abort_1.id
            assert abort_2.occurrence_count == 2
            assert abort_2.status == "read"
            assert abort_2.severity == "warning"
            assert abort_2.acknowledged_ts == t0 + 20.0

            abort_3 = repos.notifications.create_or_bump(
                title="RAID validation failed",
                message="Escalated to error",
                severity="error",
                category="action_validation",
                dedupe_key="abort:RAID:02:380:06:Target:no_cargo_hulls",
                dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
                ts=t0 + 7_200.0,
            )
            assert abort_3.id == abort_1.id
            assert abort_3.occurrence_count == 3
            assert abort_3.severity == "error"
            assert abort_3.status == "unread"
            assert abort_3.acknowledged_ts is None

            abort_4 = repos.notifications.create_or_bump(
                title="RAID aborted after 6h",
                message="No cargo hulls stationed",
                severity="warning",
                category="action_aborted",
                dedupe_key="abort:RAID:02:380:06:Target:no_cargo_hulls",
                dedupe_window_seconds=ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
                ts=t0 + 7_200.0 + ACTION_ABORTED_DEDUPE_WINDOW_SECONDS + 1.0,
            )
            assert abort_4.id != abort_1.id
            assert abort_4.occurrence_count == 1
            assert abort_4.status == "unread"
    finally:
        store.close()


def test_action_aborted_reason_dedupe_universe_guard_and_api_payloads(pg_dsn: str, tmp_path: Path) -> None:
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        raid_act = PlannedAction(
            priority="P2",
            kind="RAID",
            planet_id=101,
            planet_coords="02:380:06",
            target_name="Spacia [02:380:99]",
            reason="Raid",
        )
        res_cargo = ExecutionResult(
            executed=False,
            dry_run=False,
            action=raid_act,
            message="No cargo hulls stationed on [02:380:06].",
        )
        first = br.lifecycle.record_action_validation_notification_locked("raid", res_cargo)
        assert first is not None
        assert first["category"] == "action_aborted"
        assert first["requires_action"] is False
        assert first["status"] == "unread"
        assert first["details"]["reason_class"] == "no_cargo_hulls"  # type: ignore[index]

        nid = int(str(first["id"]))
        br.handle_command({"command": "notification_ack", "notification_id": nid, "status": "read"})
        second = br.lifecycle.record_action_validation_notification_locked("raid", res_cargo)
        assert second is not None and int(str(second["id"])) == nid
        assert second["occurrence_count"] == 2 and second["status"] == "read"

        # Different abort reason for same action+target creates its own unread notification.
        res_timeout = ExecutionResult(
            executed=False,
            dry_run=False,
            action=raid_act,
            message="Server timed out loading fleet dispatcher.",
        )
        third = br.lifecycle.record_action_validation_notification_locked("raid", res_timeout)
        assert third is not None and int(str(third["id"])) != nid
        assert third["status"] == "unread"
        assert third["details"]["reason_class"] == "server_timeout"  # type: ignore[index]

        # Also add a gate notification to verify requires_action=True propagates in all API payloads.
        gate = br.ctx.db.create_or_bump_notification(
            title="Login Gate",
            message="Session expired",
            severity="error",
            category="login_gate",
            dedupe_key="login:gate",
        )
        gate_id = int(str(gate["id"]))

        listed = br.handle_command({"command": "notifications_list", "status": "all", "limit": 20})
        by_id = {int(str(item["id"])): item for item in listed["items"]}  # type: ignore[attr-defined]
        assert by_id[nid]["requires_action"] is False
        assert by_id[gate_id]["requires_action"] is True

        single = br.handle_command({"command": "notification_get", "notification_id": gate_id})
        assert single["item"]["requires_action"] is True  # type: ignore[index]

        dash = br.dashboard(refresh=True)
        dash_by_id = {int(str(item["id"])): item for item in dash["notifications"]["items"]}  # type: ignore[index]
        assert dash_by_id[nid]["requires_action"] is False
        assert dash_by_id[gate_id]["requires_action"] is True

        # Universe mismatch alert also carries requires_action=False via core helper.
        verify_or_stamp_live_universe(br.ctx, _make_state(universe_id=31), now_ts=1_760_000_000.0)
        with pytest.raises(UniverseMismatchError):
            verify_or_stamp_live_universe(br.ctx, _make_state(universe_id=99), now_ts=1_760_000_010.0)
        mismatch_notif = build_universe_mismatch_notification(br.ctx)
        assert mismatch_notif is not None and mismatch_notif["requires_action"] is False
    finally:
        br.close()


def test_info_log_only_notifications_mark_read_and_space_pass_stays_unread(pg_dsn: str, tmp_path: Path) -> None:
    br = _open_bridge(pg_dsn, tmp_path)
    try:
        assert br.ctx.db is not None
        cleanup = MissionPageCleanupResult(
            cleanup_ok=True,
            cleanup_method="frame_reload",
            dialog_closed=False,
            frame_reloaded=True,
            planet_switch_verified=True,
            planet_options_count=1,
            probe_planet_from=101,
            probe_planet_to=101,
            final_planet_id=101,
            cleanup_error="",
        )

        record_inventory_inspect_telemetry(
            br,  # type: ignore[arg-type]
            parsed=None,
            redacted_count=0,
            raw_redacted_html="",
            cleanup_res=cleanup,
            severity="info",
            message="Inventory read OK #1",
            post_error="",
        )
        record_inventory_inspect_telemetry(
            br,  # type: ignore[arg-type]
            parsed=None,
            redacted_count=0,
            raw_redacted_html="",
            cleanup_res=cleanup,
            severity="info",
            message="Inventory read OK #2",
            post_error="",
        )
        record_card_probe_telemetry(
            br,  # type: ignore[arg-type]
            card_target="Debris Harvest",
            before_counter="0 / 4",
            after_counter="1 / 4",
            opened_detected=True,
            panel_changed=True,
            confirm_count=1,
            raw_redacted_html="",
            cleanup_res=cleanup,
            severity="info",
            message="Card inspect OK #1",
            post_error="",
        )
        record_shop_claim_telemetry(
            br,  # type: ignore[arg-type]
            item="daily_spice",
            card_title="Daily Spice",
            control_text="Claim",
            control_target="claim-1",
            balances_before=ShopBalanceSnapshot(urplasma_shown=0, global_urplasma=0, uni_urplasma=0, bits_shown=0),
            balances_after=ShopBalanceSnapshot(urplasma_shown=0, global_urplasma=0, uni_urplasma=0, bits_shown=0),
            balance_unchanged=True,
            claimed_or_gone=True,
            confirm_handled="none",
            tx_games=0,
            received_items=[],
            raw_redacted_html="",
            cleanup_res=cleanup,
            severity="info",
            message="Shop claim OK #1",
            post_error="",
        )
        st = _make_state(ts=1_760_000_000.0)
        msg_info = InboxMessage(
            msg_uid="b_info",
            server_msg_id="1001",
            folder_type="combat",
            category="battle_report",
            msg_date_text="2026-11-28 12:00:00",
            subject="Battle report [02:380:06]",
            coords="02:380:06",
            parsed_data={
                "battle_id": "1001",
                "coords": "02:380:06",
                "attacker": "RaiderLow",
                "defender": "Hero",
                "outcome": "win",
                "loot": {"pig_iron": 10_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "defender_lost_spice": 0,
            },
        )
        notify_defense_battle_loss_report(
            br.ctx, msg=msg_info, defense_coords="02:380:06", state=st, now_ts=st.timestamp
        )
        assert br.ctx.db.unread_notification_count() == 0

        by_cat = {str(item["category"]): item for item in br.ctx.db.get_notifications(limit=20)}
        assert by_cat["inventory_inspect"]["status"] == "read"
        assert by_cat["inventory_inspect"]["occurrence_count"] == 2
        assert by_cat["missions_inspect"]["status"] == "read"
        assert by_cat["shop_claim_free"]["status"] == "read"
        assert by_cat["attack_loss"]["status"] == "read"
        assert by_cat["attack_loss"]["severity"] == "info"

        # Error variants of inspect/claim + above-threshold attack_loss + Space Pass free reward MUST remain unread.
        record_inventory_inspect_telemetry(
            br,  # type: ignore[arg-type]
            parsed=None,
            redacted_count=0,
            raw_redacted_html="",
            cleanup_res=cleanup,
            severity="error",
            message="Inventory probe timeout",
            post_error="timeout",
        )
        msg_warn = InboxMessage(
            msg_uid="b_warn",
            server_msg_id="1002",
            folder_type="combat",
            category="battle_report",
            msg_date_text="2026-11-28 12:05:00",
            subject="Battle report [02:380:06]",
            coords="02:380:06",
            parsed_data={
                "battle_id": "1002",
                "coords": "02:380:06",
                "attacker": "RaiderHigh",
                "defender": "Hero",
                "outcome": "loss",
                "loot": {"pig_iron": 2_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "defender_lost_spice": 50_000,
            },
        )
        notify_defense_battle_loss_report(
            br.ctx, msg=msg_warn, defense_coords="02:380:06", state=st, now_ts=st.timestamp + 60.0
        )
        sync_space_pass_notifications_for_db(
            br.ctx.db,
            {
                "tasks": [
                    {
                        "period": "Weekly",
                        "name": "Raid Spacia",
                        "done": 10,
                        "goal": 10,
                        "free_collected": False,
                        "free_rewards": ["200x Transmitter"],
                    }
                ]
            },
            now_ts=st.timestamp + 120.0,
        )
        assert br.ctx.db.unread_notification_count() == 3
        unread_cats = {str(item["category"]) for item in br.ctx.db.get_notifications(status="unread", limit=20)}
        assert unread_cats == {"inventory_inspect", "attack_loss", "space_pass"}
    finally:
        br.close()
