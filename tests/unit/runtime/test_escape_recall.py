"""Unit & disposable-PG tests for `escape-recall` (#755/#756/#757): parser, guarded executor, N=2 rule, restart survival, clock invariance."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
import tempfile
import time
from typing import Any

from bs4 import BeautifulSoup
import psycopg
import pytest

from backend.core.config import StrategyConfig
from backend.core.escape_recall import (
    ESCAPE_RECALL_CONFIRM_HOME_READS,
    ESCAPE_RECALL_CONFIRM_PENDING_META_KEY,
    PENDING_ESCAPE_RECALLS_META_KEY,
    format_recall_fleet_reason,
)
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, Resources
from backend.core.standing_save import STANDING_SAVE_MARKER
from backend.db.config_store import save_strategy_config
from backend.parsing.fleet_actions import (
    find_newly_dispatched_escape_flight_id,
    match_fleet_action_row,
    parse_internal_fleet_actions,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._escape_recall import (
    get_ready_escape_recalls,
    has_pending_escape_recall_confirmation,
    record_escape_recall_outcome,
    record_p0_escape_launched,
)
from backend.runtime.bridge._hostile_battle_events import record_defense_battle_reports_on_ingest
from backend.runtime.bridge._hostile_lifecycle import HL_LOCK, hl_rt
from backend.runtime.bridge._state_freshness import should_fetch_home_page
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.runtime.commander.payloads import action_to_command_payload
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds
from backend.session.executor._protocols import ExecutorContext
from backend.session.executor._types import ExecutionResult
from backend.session.executor.fleet_recall import execute_recall_fleet
from tests.pg_harness import get_shared_pg_harness

_FIXTURE_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "internal_fleet_recall_sanitized.html"


class _FakeElement:
    def __init__(self, tag: Any, on_click: Any = None) -> None:
        self._tag = tag
        self._on_click = on_click
        self.clicked = False

    @property
    def text(self) -> str:
        return str(self._tag.get_text(" ", strip=True))

    def get_attribute(self, name: str) -> str | None:
        val = self._tag.get(name)
        if val is None:
            return None
        if isinstance(val, list):
            return " ".join(str(x) for x in val)
        return str(val)

    def find_elements(self, _by: object, css: str) -> list[_FakeElement]:
        return [_FakeElement(el, on_click=self._on_click) for el in self._tag.select(css)]

    def click(self) -> None:
        self.clicked = True
        if self._on_click is not None:
            self._on_click(self._tag)


class _FakeDriver:
    def __init__(self, html: str, on_recall_submit: Any) -> None:
        self.html = html
        self._on_recall_submit = on_recall_submit

    @property
    def page_source(self) -> str:
        return self.html

    def find_elements(self, _by: object, css: str) -> list[_FakeElement]:
        soup = BeautifulSoup(self.html, "html.parser")
        return [_FakeElement(el, on_click=self._on_recall_submit) for el in soup.select(css)]

    def execute_script(self, _script: str, *_args: object) -> None:
        return None


class _FakeRecallClient:
    def __init__(self, initial_html: str, *, after_html: str | None = None) -> None:
        self.initial_html = initial_html
        self.after_html = after_html
        self.clicked_flight_ids: list[str] = []
        self.nav_actions: list[str] = []
        self.driver = _FakeDriver(initial_html, self._on_submit_tag)

    def _on_submit_tag(self, submit_tag: Any) -> None:
        form = submit_tag.find_parent("form")
        fid = ""
        if form is not None:
            inp = form.find("input", {"name": "abort"})
            if inp is not None:
                fid = str(inp.get("value") or "").strip()
        self.clicked_flight_ids.append(fid)
        if self.after_html is not None:
            self.driver.html = self.after_html
        elif fid:
            soup = BeautifulSoup(self.driver.html, "html.parser")
            for inp in soup.select(f'input[name="abort"][value="{fid}"]'):
                tr = inp.find_parent("tr")
                if tr is None:
                    continue
                cnt_a = tr.select_one("td.fa-c-count a")
                if cnt_a is not None:
                    cnt_a.string = cnt_a.get_text(" ", strip=True).replace("(O)", "(R)")
                abort_td = tr.select_one("td.fa-c-abort")
                if abort_td is not None:
                    abort_td.clear()
            self.driver.html = str(soup)

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        _ = priority
        self.nav_actions.append(action)
        return self.driver.html

    def _switch_frame(self, _frame_id: str) -> None:
        return None

    def _mark_frame_navigation(self, _frame_id: str) -> str:
        return "tok-1"

    def _wait_frame_ready(self, _frame_id: str, **_kwargs: object) -> str:
        return self.driver.html


def _planet(pid: int, name: str, coords: str, *, ships: Mapping[str, int] | None = None) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=300,
        resources=Resources(50_000, 50_000, 20_000, 10_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 10, "b2": 6, "b3": 6, "b5": 10, "b8": 4, "b9": 6, "b10": 6},
        ships=dict(ships or {}),
        defense={},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )


def _state(
    now_ts: float,
    *,
    alerts: tuple[FleetAlert, ...] = (),
    raid_stats: Mapping[str, object] | None = None,
) -> GameState:
    p_hub = _planet(101, "Hub", "02:380:12", ships={"s16": 51})
    p_tg = _planet(102, "#TG", "02:379:06", ships={"s4": 18, "s11": 20})
    return GameState(
        timestamp=now_ts,
        universe_id=1,
        user_id=1,
        nickname="TestPlayer",
        active_planet_id=101,
        planets=(p_hub, p_tg),
        fleet_alerts=alerts,
        raid_stats=dict(raid_stats or {}),
    )


def _attack_alert(arrival_ts: float, *, target_coords: str = "02:379:06", attacker: str = "EnemyOne") -> FleetAlert:
    return FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary=f"Attack on {target_coords}",
        target_coords=target_coords,
        origin_coords="02:378:01",
        attacker=attacker,
        attacker_id=9001,
        remaining_seconds=max(1.0, arrival_ts - (arrival_ts - 600.0)),
        arrival_ts=arrival_ts,
        ships_detail="100 Battleship",
        row_id=501,
    )


def _new_bridge(dsn: str, log_dir: Path, *, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = log_dir / "config.yaml"
    save_strategy_config(cfg, cfg_path)

    class _NoBrowser:
        def __enter__(self) -> object:
            raise AssertionError("Browser must not be invoked")

        def __exit__(self, *_exc: object) -> None:
            return None

    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        log_dir=log_dir,
        db_backend="postgres",
        db_url=dsn,
        client_factory=lambda _port: _NoBrowser(),  # type: ignore[arg-type,return-value]
        ensure_session_fn=lambda: None,
    )


def test_parser_on_sanitized_live_fixture() -> None:
    html = _FIXTURE_PATH.read_text(encoding="utf-8")
    rows = parse_internal_fleet_actions(html)
    assert len(rows) == 9

    by_id = {r.flight_id: r for r in rows if r.flight_id}
    assert set(by_id.keys()) == {
        "220001001",
        "220001002",
        "220001003",
        "220001004",
        "220001005",
        "220001006",
        "220001007",
        "220001008",
    }
    r_esc = by_id["220001001"]
    assert r_esc.mission == "Escape flight"
    assert r_esc.outbound is True and r_esc.returning is False
    assert r_esc.origin_coords == "02:379:06" and r_esc.dest_coords == "02:380:12"
    assert r_esc.ships == {"s4": 18, "s11": 20}
    assert r_esc.cargo == {"pig_iron": 63167, "metal": 437687}
    assert r_esc.countdown_remaining_seconds == 3735.0
    assert r_esc.has_recall_form is True

    # Player name "SavePlayer99" inside td.fa-c-mission anchor must NOT corrupt "Attack" into "Escape flight".
    assert by_id["220001005"].mission == "Attack"
    assert by_id["220001006"].mission == "Transport"
    assert by_id["220001002"].ships == {"s16": 51}

    # Returning row has empty flight_id, returning=True, outbound=False.
    ret_rows = [r for r in rows if r.returning]
    assert len(ret_rows) == 1
    assert ret_rows[0].flight_id == ""
    assert ret_rows[0].ships == {"s4": 18, "s11": 20}

    # Newly dispatched escape flight_id extraction from confirm HTML.
    fid = find_newly_dispatched_escape_flight_id(
        html, origin_coords="02:379:06", dest_coords="02:380:12", ships={"s4": 18, "s11": 20}
    )
    assert fid == "220001001"


def test_strict_matcher_refuses_mismatch_ambiguity_and_detects_returning() -> None:
    rows = parse_internal_fleet_actions(_FIXTURE_PATH.read_text(encoding="utf-8"))

    row, err, already_ret = match_fleet_action_row(
        rows,
        flight_id="220001001",
        expected_mission="Escape flight",
        expected_origin="02:379:06",
        expected_dest="02:380:12",
        expected_ships={"s4": 18, "s11": 20},
    )
    assert err is None and already_ret is False and row is not None and row.flight_id == "220001001"

    # Ships mismatch must refuse.
    row_bad, err_bad, _ = match_fleet_action_row(
        rows, flight_id="220001001", expected_mission="Escape flight", expected_ships={"s4": 17, "s11": 20}
    )
    assert row_bad is None and err_bad is not None and "ships mismatch" in err_bad

    # Mission mismatch must refuse.
    row_m, err_m, _ = match_fleet_action_row(rows, flight_id="220001005", expected_mission="Escape flight")
    assert row_m is None and err_m is not None and "mission mismatch" in err_m

    # Ambiguous duplicate rows without flight_id must refuse.
    row_dup, err_dup, _ = match_fleet_action_row(
        rows,
        flight_id=None,
        expected_mission="Escape flight",
        expected_origin="02:382:04",
        expected_dest="02:380:12",
        expected_ships={"s11": 5},
    )
    assert row_dup is None and err_dup is not None and "ambiguous" in err_dup.lower()

    # Unknown flight_id matching an already-(R) row reports already_returning=True.
    row_r, _err_r, is_ret = match_fleet_action_row(
        rows,
        flight_id="999999999",
        expected_mission="Escape flight",
        expected_origin="02:379:06",
        expected_dest="02:380:12",
        expected_ships={"s4": 18, "s11": 20},
    )
    assert is_ret is True and row_r is not None and row_r.returning is True


def test_executor_refuses_under_60s_countdown_without_clicking() -> None:
    html = _FIXTURE_PATH.read_text(encoding="utf-8")
    st = _state(1_795_670_000.0)
    act = PlannedAction(
        priority="P1",
        kind="RECALL_FLEET",
        planet_id=102,
        planet_coords="02:381:05",
        target_id=220001004,
        target_name="Recall Escape -> 02:380:12 (#220001004)",
        reason=format_recall_fleet_reason(
            flight_id="220001004",
            origin_coords="02:381:05",
            dest_coords="02:380:12",
            ships={"s3": 50, "s11": 40},
            clear_reads=2,
        ),
        executable_now=True,
    )
    for dry in (True, False):
        client = _FakeRecallClient(html)
        ctx = ExecutorContext(dry_run=dry, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
        res = execute_recall_fleet(ctx, client, st, act, dry_run=dry)  # type: ignore[arg-type]
        assert res.executed is False
        assert res.validated is False
        assert res.validation_error == "too_close_to_turnaround"
        assert res.details is not None and res.details.get("too_close_to_turnaround") is True
        assert res.details.get("remaining_outbound_s") == 45.0
        assert client.clicked_flight_ids == []


def test_executor_dry_run_live_click_standing_save_note_and_unconfirmed_abort() -> None:
    html = _FIXTURE_PATH.read_text(encoding="utf-8")
    st = _state(1_795_670_000.0)
    act = PlannedAction(
        priority="P1",
        kind="RECALL_FLEET",
        planet_id=102,
        planet_coords="02:379:06",
        target_id=220001001,
        target_name="Recall Escape -> 02:380:12 (#220001001)",
        reason=format_recall_fleet_reason(
            flight_id="220001001",
            origin_coords="02:379:06",
            dest_coords="02:380:12",
            ships={"s4": 18, "s11": 20},
            clear_reads=2,
        ),
        executable_now=True,
    )

    # Dry-run verifies without clicking.
    c_dry = _FakeRecallClient(html)
    ctx_dry = ExecutorContext(dry_run=True, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    r_dry = execute_recall_fleet(ctx_dry, c_dry, st, act, dry_run=True)  # type: ignore[arg-type]
    assert r_dry.executed is False and r_dry.dry_run is True and r_dry.validated is True
    assert c_dry.clicked_flight_ids == []
    assert c_dry.nav_actions == ["internalFleet"]

    # Live click submits ONLY flight 220001001 and confirms (R).
    c_live = _FakeRecallClient(html)
    ctx_live = ExecutorContext(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    r_live = execute_recall_fleet(ctx_live, c_live, st, act, dry_run=False)  # type: ignore[arg-type]
    assert r_live.executed is True and r_live.validated is True
    assert c_live.clicked_flight_ids == ["220001001"]
    assert r_live.details is not None and r_live.details.get("confirmed_returning") is True
    assert r_live.details.get("remaining_outbound_s") == 3735.0

    # Manual operator recall of standing save 220001002 includes operator_note reminder.
    c_sb = _FakeRecallClient(html)
    act_sb = PlannedAction(
        priority="P1",
        kind="RECALL_FLEET",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=220001002,
        target_name="Recall Escape (#220001002)",
        reason=format_recall_fleet_reason(flight_id="220001002", prefix="API recall_fleet command"),
        executable_now=True,
    )
    r_sb = execute_recall_fleet(ctx_dry, c_sb, st, act_sb, dry_run=True)  # type: ignore[arg-type]
    assert r_sb.validated is True and r_sb.details is not None
    assert r_sb.details.get("is_starbase_only_escape") is True
    assert "starbase_standing_save_enabled" in str(r_sb.details.get("operator_note") or "")

    # Post-click HTML still containing the outbound abort form must report unconfirmed abort.
    c_stuck = _FakeRecallClient(html, after_html=html)
    r_stuck = execute_recall_fleet(ctx_live, c_stuck, st, act, dry_run=False)  # type: ignore[arg-type]
    assert r_stuck.executed is False and r_stuck.validated is False
    assert r_stuck.validation_error == "still_outbound_after_click"


def test_auto_recall_n2_home_reads_reattack_reset_and_never_standing_save() -> None:
    pg = get_shared_pg_harness()
    dsn = pg.create_database()
    cfg = StrategyConfig(allow_fleetsave=True, starbase_standing_save_enabled=True)
    base_ts = 1_795_670_000.0
    now_box = [base_ts]

    with tempfile.TemporaryDirectory() as td:
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, clock=lambda: now_box[0])
            atk = _attack_alert(base_ts + 900.0)
            st_atk = _state(base_ts, alerts=(atk,))
            bridge.state_cache.record_state(st_atk, fetched_home=True)

            # Standing save is NEVER tracked for auto-recall.
            sb_act = PlannedAction(
                priority="P1",
                kind="ESCAPE_FLIGHT",
                planet_id=101,
                planet_coords="02:380:12",
                target_name="Save -> 02:380:08",
                reason=f"Standing starbase save {STANDING_SAVE_MARKER} [Ships: 51x s16]",
                executable_now=True,
            )
            sb_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=sb_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220001002",
                    "origin_coords": "02:380:12",
                    "dest_coords": "02:380:08",
                    "ships": {"s16": 51},
                },
            )
            assert record_p0_escape_launched(bridge.ctx, st_atk, sb_res, now_ts=base_ts + 5.0) is None

            # Bare manual API escape_flight is NEVER tracked for auto-recall.
            man_act = PlannedAction(
                priority="P2",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="API escape_flight command",
                executable_now=True,
            )
            man_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=man_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220009999",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            assert record_p0_escape_launched(bridge.ctx, st_atk, man_res, now_ts=base_ts + 6.0) is None

            # Real P0 escape launch IS tracked.
            p0_act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="Escape flight packs 500,854 res [Ships: 18x s4, 20x s11]",
                executable_now=True,
            )
            p0_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220001001",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            tracked = record_p0_escape_launched(bridge.ctx, st_atk, p0_res, now_ts=base_ts + 10.0)
            assert tracked is not None and tracked.flight_id == "220001001"

            # Enemy spy alert active must NOT block auto-recall.
            spy_only = FleetAlert(
                mission="SPY",
                hostile=False,
                summary="Enemy spy on 02:379:06",
                target_coords="02:379:06",
                origin_coords="02:378:01",
                attacker="EnemyOne",
                attacker_id=9001,
                remaining_seconds=120.0,
                arrival_ts=base_ts + 180.0,
            )

            # Clear home read #1 (enemy attack recalled).
            now_box[0] = base_ts + 60.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=(spy_only,)), fetched_home=True)
            assert has_pending_escape_recall_confirmation(bridge.ctx, now_wall=now_box[0]) is True
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Freshness & Commander wakeup both accelerate to 30s while awaiting confirmation read #2.
            bridge.ctx.last_home_at = 100.0
            assert should_fetch_home_page(bridge.ctx, now_mono=115.0, now_wall=now_box[0] + 15.0) is False
            assert should_fetch_home_page(bridge.ctx, now_mono=131.0, now_wall=now_box[0] + 31.0) is True
            st_pend = _state(now_box[0], raid_stats={ESCAPE_RECALL_CONFIRM_PENDING_META_KEY: True})
            wake_s, wake_rsn = compute_next_wakeup_seconds(st_pend, None, quiet_hours_active=True)
            assert wake_s == 30.0 and "recall confirm" in wake_rsn.lower()

            # Too-early 2nd read (<30s gap) does NOT satisfy N=2.
            now_box[0] = base_ts + 75.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=(spy_only,)), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Re-attack before read #2 resets clear counter to 0.
            now_box[0] = base_ts + 90.0
            atk2 = _attack_alert(base_ts + 1200.0, attacker="EnemyTwo")
            bridge.state_cache.record_state(_state(now_box[0], alerts=(atk2, spy_only)), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Re-attack recalled: read #1 at +120s, read #2 at +155s (>=30s gap).
            now_box[0] = base_ts + 120.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=(spy_only,)), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            now_box[0] = base_ts + 155.0
            st_clear2 = bridge.state_cache.record_state(_state(now_box[0], alerts=(spy_only,)), fetched_home=True)
            ready = get_ready_escape_recalls(bridge.ctx, st_clear2, now_ts=now_box[0])
            assert len(ready) == 1
            assert ready[0]["flight_id"] == "220001001"
            assert ready[0]["clear_valid_home_reads"] == ESCAPE_RECALL_CONFIRM_HOME_READS

            # Planner emits P1 RECALL_FLEET and Commander builds strict recall_fleet payload.
            enriched = replace(st_clear2, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready})
            acts = plan_actions(enriched, config=cfg, now_ts=now_box[0])
            rec_acts = [a for a in acts if a.kind == "RECALL_FLEET"]
            assert len(rec_acts) == 1
            assert rec_acts[0].priority == "P1" and rec_acts[0].executable_now is True
            payload = action_to_command_payload(rec_acts[0], dry_run=False)
            assert payload["command"] == "recall_fleet"
            assert payload["flight_id"] == "220001001"
            assert payload["expected_mission"] == "Escape flight"
            assert payload["expected_origin"] == "02:379:06"
            assert payload["expected_dest"] == "02:380:12"
            assert payload["expected_ships"] == {"s4": 18, "s11": 20}
            assert payload["min_remaining_seconds"] == 60.0
            assert payload["dry_run"] is False
        finally:
            bridge.close()


def test_auto_recalls_after_landed_or_expired_blocked_before_arrival_and_by_followup() -> None:
    from backend.parsing.inbox import InboxMessage

    pg = get_shared_pg_harness()
    dsn = pg.create_database()
    cfg = StrategyConfig(allow_fleetsave=True)
    base_ts = 1_795_670_000.0
    now_box = [base_ts]

    with tempfile.TemporaryDirectory() as td:
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, clock=lambda: now_box[0])
            p0_act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="Escape flight packs 100,000 res [Ships: 18x s4, 20x s11]",
                executable_now=True,
            )

            # Case A: Attack lands (arrival_ts passed) -> waits for arrival, then N=2 clear home reads >=30s apart
            # emit RECALL_FLEET (even during 5m post-impact lock!) and log `escape_recalled` with `reason="landed"`.
            atk = _attack_alert(base_ts + 300.0)
            st_atk = _state(base_ts, alerts=(atk,))
            bridge.state_cache.record_state(st_atk, fetched_home=True)
            p0_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220002001",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            assert record_p0_escape_launched(bridge.ctx, st_atk, p0_res, now_ts=base_ts + 5.0) is not None

            # Before arrival (inside -15s edge skew): must NOT recall or count clear reads early.
            now_box[0] = base_ts + 292.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Defense battle report arrives after impact -> marks landed; N=1 clear read at +305s -> pending only.
            now_box[0] = base_ts + 305.0
            def_msg = InboxMessage(
                folder_type="battle",
                msg_uid="b_landed_1",
                category="battle_report",
                subject="Defense battle at [02:379:06]",
                body_text="Attacker EnemyOne vs Defender TestPlayer",
                coords="02:379:06",
                parsed_data={
                    "defender": "TestPlayer",
                    "attacker": "EnemyOne",
                    "outcome": "loss",
                    "battle_id": "99011",
                    "defender_lost_spice": 0,
                    "attacker_lost_spice": 0,
                    "loot_spice_eq": 0.0,
                    "loot": {},
                },
            )
            record_defense_battle_reports_on_ingest(
                bridge.ctx, (def_msg,), excl={"02:379:06", "02:380:12"}, now_ts=now_box[0]
            )
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert has_pending_escape_recall_confirmation(bridge.ctx, now_wall=now_box[0]) is True
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Follow-up wave during confirmation stops & resets the landed recall cleanly!
            now_box[0] = base_ts + 320.0
            wave2 = replace(_attack_alert(base_ts + 600.0, attacker="WaveTwo"), row_id=502)
            st_w2 = bridge.state_cache.record_state(_state(now_box[0], alerts=(wave2,)), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, st_w2, now_ts=now_box[0]) == []

            # Even at +345s while WaveTwo is STILL open, recall stays blocked!
            now_box[0] = base_ts + 345.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=(wave2,)), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Once WaveTwo's arrival passes (+605s, +640s >= 30s apart, still inside impact cooldown): READY!
            now_box[0] = base_ts + 605.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []
            now_box[0] = base_ts + 640.0
            st_landed2 = bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready_l = get_ready_escape_recalls(bridge.ctx, st_landed2, now_ts=now_box[0])
            assert len(ready_l) == 1
            assert ready_l[0]["resolved_reason"] == "landed"

            # Open follow-up alert injected on state during plan_actions ALSO blocks RECALL_FLEET immediately.
            wave3 = replace(_attack_alert(base_ts + 900.0, attacker="WaveThree"), row_id=503)
            acts_blocked = plan_actions(
                replace(st_landed2, fleet_alerts=(wave3,), raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready_l}),
                config=cfg,
                now_ts=now_box[0],
            )
            assert [a for a in acts_blocked if a.kind == "RECALL_FLEET"] == []

            # With zero open waves, planner emits P1 RECALL_FLEET EVEN inside the 5m post-impact lock (+640s < +900s)!
            acts_l = plan_actions(
                replace(st_landed2, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready_l}),
                config=cfg,
                now_ts=now_box[0],
            )
            rec_l = [a for a in acts_l if a.kind == "RECALL_FLEET"]
            assert len(rec_l) == 1 and rec_l[0].executable_now is True and "attack landed" in rec_l[0].reason.lower()
            res_ok = ExecutionResult(
                executed=True,
                dry_run=False,
                action=rec_l[0],
                message="Recalled escape flight 220002001",
                details={
                    "flight_id": "220002001",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                    "remaining_outbound_s": 1800.0,
                },
            )
            record_escape_recall_outcome(bridge.ctx, st_landed2, res_ok, dry_run=False, now_ts=now_box[0])

            # Case B: Alert removed before arrival_ts without home confirmation (expired_unseen) MUST NOT recall
            # until its arrival_ts actually passes, after which N=2 clear home reads recall with `reason="expired"`.
            now_box[0] = base_ts + 1000.0
            atk_u = replace(_attack_alert(now_box[0] + 900.0, attacker="GhostAttacker"), row_id=504)
            st_u = _state(now_box[0], alerts=(atk_u,))
            bridge.state_cache.record_state(st_u, fetched_home=True)
            p0_res2 = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220002002",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            assert record_p0_escape_launched(bridge.ctx, st_u, p0_res2, now_ts=now_box[0] + 5.0) is not None

            # Transient clear BEFORE arrival_ts (+1100 < +1900): stays empty (never jumps the gun before arrival!).
            hl = hl_rt(bridge.ctx)
            with HL_LOCK:
                hl.active_attacks.clear()
            now_box[0] += 60.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            now_box[0] += 40.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []

            # Once +1900 arrival_ts has passed (+1905, +1940): resolves as "expired" and becomes ready!
            now_box[0] = base_ts + 1905.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert get_ready_escape_recalls(bridge.ctx, now_ts=now_box[0]) == []
            now_box[0] = base_ts + 1940.0
            st_exp = bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready_exp = get_ready_escape_recalls(bridge.ctx, st_exp, now_ts=now_box[0])
            assert len(ready_exp) == 1 and ready_exp[0]["resolved_reason"] == "expired"
            acts_exp = plan_actions(
                replace(st_exp, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready_exp}),
                config=cfg,
                now_ts=now_box[0],
            )
            rec_exp = [a for a in acts_exp if a.kind == "RECALL_FLEET"]
            assert len(rec_exp) == 1 and "hostile alert expired" in rec_exp[0].reason.lower()
            record_escape_recall_outcome(
                bridge.ctx,
                st_exp,
                ExecutionResult(
                    executed=True,
                    dry_run=False,
                    action=rec_exp[0],
                    message="Recalled escape flight 220002002",
                    details={"flight_id": "220002002", "remaining_outbound_s": 900.0},
                ),
                dry_run=False,
                now_ts=now_box[0],
            )

            # Case C: Untimed alert expires via UNSEEN_TTL (900s) -> recalls as "expired" after N=2 clear reads.
            now_box[0] = base_ts + 3000.0
            atk_untimed = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Untimed attack on 02:379:06",
                target_coords="02:379:06",
                origin_coords="02:378:01",
                attacker="NoTimer",
                attacker_id=9002,
                remaining_seconds=None,
                arrival_ts=0.0,
                row_id=505,
            )
            st_ut = _state(now_box[0], alerts=(atk_untimed,))
            bridge.state_cache.record_state(st_ut, fetched_home=True)
            p0_res3 = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220002003",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            assert record_p0_escape_launched(bridge.ctx, st_ut, p0_res3, now_ts=now_box[0] + 2.0) is not None
            now_box[0] += 910.0
            bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            now_box[0] += 35.0
            st_ut2 = bridge.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready_ut = get_ready_escape_recalls(bridge.ctx, st_ut2, now_ts=now_box[0])
            assert len(ready_ut) == 1 and ready_ut[0]["resolved_reason"] == "expired"
        finally:
            bridge.close()

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT message, details_json FROM runtime_events WHERE kind = 'escape_recalled' ORDER BY ts ASC"
            )
            evs = cur.fetchall()
        assert len(evs) == 2
        assert evs[0][1]["reason"] == "landed" and "landed" in evs[0][0].lower()
        assert evs[1][1]["reason"] == "expired" and "expired" in evs[1][0].lower()


def test_restart_survival_escape_recalled_event_and_already_returning_drop() -> None:
    pg = get_shared_pg_harness()
    dsn = pg.create_database()
    cfg = StrategyConfig(allow_fleetsave=True)
    base_ts = 1_795_670_000.0
    now_box = [base_ts]

    with tempfile.TemporaryDirectory() as td:
        log_dir = Path(td)
        # Bridge #1 launches P0 escape and persists runtime state before restart.
        b1 = _new_bridge(dsn, log_dir, cfg=cfg)
        try:
            bind_operator_alert_hooks(b1.ctx, clock=lambda: now_box[0])
            atk = _attack_alert(base_ts + 900.0)
            st_atk = _state(base_ts, alerts=(atk,))
            b1.state_cache.record_state(st_atk, fetched_home=True)
            p0_act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="Escape flight packs 500,854 res [Ships: 18x s4, 20x s11]",
                executable_now=True,
            )
            p0_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220001001",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            tracked = record_p0_escape_launched(b1.ctx, st_atk, p0_res, now_ts=base_ts + 10.0)
            assert tracked is not None
            b1.lifecycle.persist_runtime_state()
        finally:
            b1.close()

        # Bridge #2 starts fresh against the same PG DSN (simulating API restart).
        b2 = _new_bridge(dsn, log_dir, cfg=cfg)
        try:
            bind_operator_alert_hooks(b2.ctx, clock=lambda: now_box[0])
            now_box[0] = base_ts + 70.0
            b2.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            assert get_ready_escape_recalls(b2.ctx, now_ts=now_box[0]) == []

            now_box[0] = base_ts + 110.0
            st_ready = b2.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready = get_ready_escape_recalls(b2.ctx, st_ready, now_ts=now_box[0])
            assert len(ready) == 1 and ready[0]["flight_id"] == "220001001"

            # Execute live recall on sanitized fixture and record outcome -> writes ONE escape_recalled event.
            html = _FIXTURE_PATH.read_text(encoding="utf-8")
            client = _FakeRecallClient(html)
            exec_ctx = ExecutorContext(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
            acts = plan_actions(
                replace(st_ready, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready}),
                config=cfg,
                now_ts=now_box[0],
            )
            rec_act = next(a for a in acts if a.kind == "RECALL_FLEET")
            res = execute_recall_fleet(exec_ctx, client, st_ready, rec_act, dry_run=False)  # type: ignore[arg-type]
            assert res.executed is True
            record_escape_recall_outcome(b2.ctx, st_ready, res, dry_run=False, now_ts=now_box[0])
            assert get_ready_escape_recalls(b2.ctx, st_ready, now_ts=now_box[0]) == []
        finally:
            b2.close()

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT kind, details_json FROM runtime_events WHERE kind = 'escape_recalled'")
            ev_rows = cur.fetchall()
        assert len(ev_rows) == 1
        kind_val, det = ev_rows[0]
        assert kind_val == "escape_recalled"
        assert det["flight_id"] == "220001001"
        assert det["planet_id"] == 102
        assert det["origin_coords"] == "02:379:06"
        assert det["dest_coords"] == "02:380:12"
        assert det["seconds_flown"] == 100.0
        assert det["remaining_outbound_s"] == 3735.0
        assert det["ships"] == {"s4": 18, "s11": 20}
        assert det["ship_count"] == 38
        assert det["saved_ship_hours_est"] == round(38 * (2.0 * 3735.0) / 3600.0, 3)
        assert det["alert_key"]

        # Verify restart + already-(R) drops cleanly with zero additional escape_recalled rows.
        b3 = _new_bridge(dsn, log_dir, cfg=cfg)
        try:
            now_box[0] = base_ts + 2000.0
            bind_operator_alert_hooks(b3.ctx, clock=lambda: now_box[0])
            atk_r = _attack_alert(now_box[0] + 900.0, attacker="AlreadyRet")
            st_r = _state(now_box[0], alerts=(atk_r,))
            b3.state_cache.record_state(st_r, fetched_home=True)
            p0_act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="Escape flight packs 500,854 res [Ships: 18x s4, 20x s11]",
                executable_now=True,
            )
            p0_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "999999999",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            record_p0_escape_launched(b3.ctx, st_r, p0_res, now_ts=now_box[0] + 5.0)
            now_box[0] += 40.0
            b3.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            now_box[0] += 40.0
            st_r2 = b3.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready_r = get_ready_escape_recalls(b3.ctx, st_r2, now_ts=now_box[0])
            assert len(ready_r) == 1
            rec_act_r = next(
                a
                for a in plan_actions(
                    replace(st_r2, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready_r}), config=cfg, now_ts=now_box[0]
                )
                if a.kind == "RECALL_FLEET"
            )
            c_ret = _FakeRecallClient(_FIXTURE_PATH.read_text(encoding="utf-8"))
            res_ret = execute_recall_fleet(
                ExecutorContext(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None),
                c_ret,  # type: ignore[arg-type]
                st_r2,
                rec_act_r,
                dry_run=False,
            )
            assert (
                res_ret.executed is False
                and res_ret.details is not None
                and res_ret.details.get("already_returning") is True
            )
            record_escape_recall_outcome(b3.ctx, st_r2, res_ret, dry_run=False, now_ts=now_box[0])
            assert get_ready_escape_recalls(b3.ctx, st_r2, now_ts=now_box[0]) == []
        finally:
            b3.close()

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'escape_recalled'")
            assert cur.fetchone()[0] == 1


@pytest.mark.parametrize("offset_days", [-365, 0, 365])
def test_clock_invariance_plus_minus_365_days(offset_days: int) -> None:
    pg = get_shared_pg_harness()
    dsn = pg.create_database()
    cfg = StrategyConfig(allow_fleetsave=True)
    base_ts = round(time.time() + offset_days * 86400.0, 3)
    now_box = [base_ts]

    with tempfile.TemporaryDirectory() as td:
        b = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(b.ctx, clock=lambda: now_box[0])
            atk = _attack_alert(base_ts + 900.0)
            st0 = _state(base_ts, alerts=(atk,))
            b.state_cache.record_state(st0, fetched_home=True)
            p0_act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=102,
                planet_coords="02:379:06",
                target_name="Save -> 02:380:12",
                reason="Escape flight packs 500,854 res [Ships: 18x s4, 20x s11]",
                executable_now=True,
            )
            p0_res = ExecutionResult(
                executed=True,
                dry_run=False,
                action=p0_act,
                message="Dispatched escape flight",
                details={
                    "flight_id": "220001001",
                    "origin_coords": "02:379:06",
                    "dest_coords": "02:380:12",
                    "ships": {"s4": 18, "s11": 20},
                },
            )
            record_p0_escape_launched(b.ctx, st0, p0_res, now_ts=base_ts + 5.0)
            now_box[0] = base_ts + 50.0
            b.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            now_box[0] = base_ts + 85.0
            st2 = b.state_cache.record_state(_state(now_box[0], alerts=()), fetched_home=True)
            ready = get_ready_escape_recalls(b.ctx, st2, now_ts=now_box[0])
            assert len(ready) == 1
            acts = plan_actions(
                replace(st2, raid_stats={PENDING_ESCAPE_RECALLS_META_KEY: ready}), config=cfg, now_ts=now_box[0]
            )
            rec = [a for a in acts if a.kind == "RECALL_FLEET"]
            assert len(rec) == 1 and rec[0].target_id == 220001001 and rec[0].executable_now is True
        finally:
            b.close()
