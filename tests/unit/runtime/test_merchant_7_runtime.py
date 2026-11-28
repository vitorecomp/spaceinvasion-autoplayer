"""Runtime & PostgreSQL persistence tests for merchant-7 (over-cap probe, multi-source windows, claim-hold silence)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from backend.core.merchant_status import (
    MERCHANT_CLOSE_MARGIN_SECONDS,
    MERCHANT_DURATION_SECONDS,
    MERCHANT_OVER_CAP_PROBE_TAG,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import DEFAULT_TRADE_RATES, encode_merchant_target_id
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_postprocess import ExecutionHooks, apply_transmitter_and_throttle_effects
from backend.runtime.bridge._space_pass import record_space_pass_observed
from backend.runtime.bridge._space_pass_hold import plan_bridge_space_pass_and_research
from backend.runtime.bridge.merchant_status import (
    get_merchant_public_status,
    get_merchant_status,
    record_merchant_activation,
    record_merchant_trade_outcome,
)
from backend.runtime.bridge.space_pass_auto import record_space_pass_claim_outcome
from backend.session.executor import ExecutionResult

_BERLIN = ZoneInfo("Europe/Berlin")
_DAY = 86_400.0


def _probe_action(planet_id: int = 12476, amount: int = 1251) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=planet_id,
        planet_coords="02:380:12",
        target_id=encode_merchant_target_id(2, 4),
        target_name=f"Metal -> Spice {MERCHANT_OVER_CAP_PROBE_TAG}",
        target_level=amount,
        cost=Resources(metal=amount),
        reason=f"Merchant: {amount:,} Metal -> 500 Spice at [02:380:12] {MERCHANT_OVER_CAP_PROBE_TAG}",
        executable_now=True,
    )


def _sample_state(ts: float) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="#PP",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=223,
        fields_max=236,
        resources=Resources(pig_iron=51_415, metal=11_349_214, kryptonite=7_070_658, spice=65_139_908),
        storage=Resources(pig_iron=102_400_000, metal=51_200_000, kryptonite=102_400_000, spice=25_600_000),
        energy=EnergyBalance(produced=5000, used=1000),
        buildings={"b8": 12, "b9": 13, "b12": 9, "b13": 10, "b14": 8, "b17": 2},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub,),
    )


def test_over_cap_probe_persists_honored_and_rejected_without_cooldown_or_alerts(
    tmp_path: Path,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = 1_795_691_888.0
    monkeypatch.setattr(time, "time", lambda: t0)
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        record_merchant_activation(
            bridge.ctx, source="space_pass", now_ts=t0, duration_seconds=MERCHANT_DURATION_SECONDS
        )

        # Case A: Over-cap probe refused/truncated by server -> honored=False, NO cooldown, NO error, NO alert
        probe_fail = ExecutionResult(
            executed=False,
            dry_run=False,
            action=_probe_action(),
            message="Received delta +0 < expected 500",
            validated=False,
            validation_error="Received delta +0 < expected 500",
            details={"planet_id": 12476, "from": 2, "to": 4, "amount": 1251, "before": {"spice": 65_139_908}},
        )
        saved_no = record_merchant_trade_outcome(bridge.ctx, probe_fail, dry_run=False, now_ts=t0 + 10.0)
        assert saved_no is not None
        assert saved_no["over_cap_trades_honored"] is False
        assert saved_no["cooldown_until_ts"] is None
        assert saved_no["last_error"] == ""
        assert saved_no["active"] is True
        assert bridge.lifecycle.record_action_validation_notification_locked("merchant_trade", probe_fail) is None
        assert bridge.ctx.db.get_notifications(status=None, limit=50) == []

        # Case B: New window where probe succeeds -> honored=True and public view exposes it
        record_merchant_activation(bridge.ctx, source="advent", now_ts=t0 + 2 * _DAY, duration_seconds=24.0 * 3600.0)
        assert get_merchant_status(bridge.ctx, now_ts=t0 + 2 * _DAY + 1.0)["over_cap_trades_honored"] is None
        probe_ok = ExecutionResult(
            executed=True,
            dry_run=False,
            action=_probe_action(),
            message="Traded",
            validated=True,
            details={
                "planet_id": 12476,
                "from": 2,
                "to": 4,
                "given": 1251,
                "received": 500,
                "actual_received_delta": 500,
                "rates": dict(DEFAULT_TRADE_RATES),
            },
        )
        saved_yes = record_merchant_trade_outcome(bridge.ctx, probe_ok, dry_run=False, now_ts=t0 + 2 * _DAY + 30.0)
        assert saved_yes is not None
        assert saved_yes["over_cap_trades_honored"] is True
        assert saved_yes["activation_source"] == "advent"
        pub = get_merchant_public_status(bridge.ctx, now_ts=t0 + 2 * _DAY + 40.0)
        assert pub["over_cap_trades_honored"] is True
        assert pub["activation_source"] == "advent"
    finally:
        bridge.close()


def test_space_pass_3day_claim_and_transmitter_activation_sources(
    tmp_path: Path,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = 1_795_600_000.0
    monkeypatch.setattr(time, "time", lambda: t0)
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        sp_claim_res = ExecutionResult(
            executed=True,
            dry_run=False,
            action=PlannedAction(
                priority="P2",
                kind="SPACE_PASS_CLAIM",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="VIP Pack",
                reason="Claim",
                executable_now=True,
            ),
            message="Claimed Assistant pack (3 days)",
            validated=True,
            details={
                "control_disappeared": True,
                "task": {"period": "All Time", "name": "VIP Pack", "free_rewards": ["Assistant pack (3 days)"]},
            },
        )
        record_space_pass_claim_outcome(bridge.ctx, None, sp_claim_res, dry_run=False, now_ts=t0)
        st_sp = get_merchant_status(bridge.ctx, now_ts=t0 + 3600.0)
        assert st_sp["activation_source"] == "space_pass"
        assert st_sp["duration_seconds"] == 72.0 * 3600.0
        assert st_sp["ends_ts_estimate"] == round(t0 + 72.0 * 3600.0, 3)

        # IDT winning Assistant pack records transmitter source
        exec_dummy = SimpleNamespace(
            last_transmitter_info={
                "free_spins": 0,
                "latest_reward": "Merchant Assistant (24h)",
                "daily_bonus_checked": True,
                "daily_bonus_collected": True,
            }
        )
        tx_res = ExecutionResult(
            executed=True,
            dry_run=False,
            action=PlannedAction(
                priority="P2",
                kind="ACTIVATE_TRANSMITTER",
                planet_id=0,
                planet_coords="",
                target_name="IDT",
                reason="IDT",
                executable_now=True,
            ),
            message="IDT spin won Merchant Assistant (24h)",
            validated=True,
        )
        t_tx = t0 + 80 * 3600.0
        monkeypatch.setattr(time, "time", lambda: t_tx)
        apply_transmitter_and_throttle_effects(
            bridge.ctx,
            bridge.lifecycle,
            ExecutionHooks(),
            exec_dummy,
            _sample_state(t_tx),
            tx_res,  # type: ignore[arg-type]
        )
        st_tx = get_merchant_status(bridge.ctx, now_ts=t_tx + 10.0)
        assert st_tx["activation_source"] == "transmitter"
        assert st_tx["duration_seconds"] == 24.0 * 3600.0
    finally:
        bridge.close()


@pytest.mark.parametrize("day_shift", [-365 * _DAY, 0.0, 365 * _DAY])
def test_claim_hold_suppresses_notifications_and_exposes_dashboard_hold(
    tmp_path: Path,
    pg_dsn: str,
    day_shift: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_now = datetime(2026, 11, 22, 12, 0, tzinfo=_BERLIN).timestamp() + day_shift
    monkeypatch.setattr(time, "time", lambda: t_now)
    end_cal = datetime.fromtimestamp(t_now, tz=_BERLIN).date() + timedelta(days=4)
    period_iso = f"{datetime.fromtimestamp(t_now, tz=_BERLIN).date().isoformat()} - {end_cal.isoformat()}"

    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        st = _sample_state(t_now)
        bridge.ctx.last_state = st
        bridge.ctx.db.record_state_snapshot(st)
        parsed_doc = {
            "runtime": {"text": "07:00:00:00", "seconds": 7 * 86_400},
            "tasks": [
                {
                    "index": 0,
                    "period": period_iso,
                    "name": "Spacia-Raid",
                    "done": 100,
                    "goal": 100,
                    "free_rewards": ["Assistant pack (24 hours)"],
                    "controls": [{"index": 0, "row": "free", "forbidden": False, "text": "Collect", "tag": "a"}],
                    "free_collected": False,
                }
            ],
        }
        status = record_space_pass_observed(bridge.ctx, parsed_doc, ts=t_now)
        assert status["tasks"]
        # Held task raises ZERO ui_notifications!
        assert bridge.ctx.db.get_notifications(status=None, limit=50) == []

        bridge.publish_snapshot()
        dash = bridge.get_dashboard()
        hold = dash["space_pass_status"]["claim_hold"]
        assert hold["held"] is True
        assert hold["latest_claim_utc"] is not None
        assert "this window can convert" in hold["dashboard_line"]
        assert "one more Metal warehouse level would add 16.2" in hold["dashboard_line"]

        # Verify 24h window close safety margin constant
        assert MERCHANT_CLOSE_MARGIN_SECONDS == 600.0
        ms_chk = normalize_merchant_status(
            {"active": True, "started_ts": t_now, "duration_seconds": 86_400.0}, now_ts=t_now + 86_400.0 - 600.0
        )
        assert ms_chk["active"] is False
    finally:
        bridge.close()


@pytest.mark.parametrize("day_shift", [-365 * _DAY, 0.0, 365 * _DAY])
def test_claim_hold_2_rubblefields_runtime_silence_dashboard_and_self_solving(
    tmp_path: Path,
    pg_dsn: str,
    day_shift: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_now = datetime(2026, 11, 27, 12, 0, tzinfo=_BERLIN).timestamp() + day_shift
    monkeypatch.setattr(time, "time", lambda: t_now)
    start_dt = datetime.fromtimestamp(t_now, tz=_BERLIN)
    end_cal = start_dt.date() + timedelta(days=6)
    period_iso = f"{start_dt.date().isoformat()} - {end_cal.isoformat()}"
    end_ts = (datetime.combine(end_cal, datetime.min.time(), tzinfo=_BERLIN) + timedelta(days=1)).timestamp()

    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="tester",
            planets=(
                PlanetState(
                    planet_id=12476,
                    name="#PP",
                    coords="02:380:12",
                    planet_type="normal",
                    temperature=20,
                    fields_used=223,
                    fields_max=236,
                    resources=Resources(pig_iron=12_000_000, metal=11_349_214, kryptonite=7_070_658, spice=5_000_000),
                    storage=Resources(pig_iron=102_400_000, metal=51_200_000, kryptonite=102_400_000, spice=25_600_000),
                    energy=EnergyBalance(produced=5000, used=1000),
                    buildings={"b8": 12, "b9": 13, "b12": 9, "b13": 10, "b14": 8, "b17": 2},
                ),
            ),
            active_planet_id=12476,
            researches={"r1": 13, "r2": 11, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
            research_offers=(),
            active_queues=(),
            timestamp=t_now,
            speedup_factor=20.0,
        )
        bridge.ctx.last_state = st
        bridge.ctx.db.record_state_snapshot(st)
        parsed_doc = {
            "runtime": {"text": "06:12:00:00", "seconds": int(end_ts - t_now + 86_400)},
            "tasks": [
                {
                    "index": 0,
                    "period": period_iso,
                    "name": "Rubblefields",
                    "done": 100,
                    "goal": 100,
                    "free_rewards": ["2x Multi-Production (24 hours)", "research time reduction (3 days)"],
                    "controls": [{"index": 0, "row": "free", "forbidden": False, "text": "Collect", "tag": "a"}],
                    "free_collected": False,
                }
            ],
        }
        sp_status = record_space_pass_observed(bridge.ctx, parsed_doc, ts=t_now)
        assert bridge.ctx.db.get_notifications(status=None, limit=50) == []

        bridge.publish_snapshot()
        dash = bridge.get_dashboard()
        hold = dash["space_pass_status"]["claim_hold"]
        assert hold["held"] is True
        assert hold["task_name"] == "Rubblefields"
        assert "multi-production + 3.0d research cut" in hold["dashboard_line"]
        assert "hard release" in hold["dashboard_line"]

        # Inside 36h release window: hybrid helper starts affordable planned r1 L14 instead of leaving lab idle.
        in_win = end_ts - 35 * 3600.0
        from backend.core.model import ResearchOffer

        st_win = GameState(
            universe_id=31,
            user_id=1,
            nickname="tester",
            planets=st.planets,
            active_planet_id=12476,
            researches=st.researches,
            research_offers=(
                ResearchOffer(
                    research_id=1,
                    research_key="r1",
                    name="Mining technology",
                    current_level=13,
                    target_level=14,
                    cost=Resources(pig_iron=8_192_000, kryptonite=4_096_000),
                    can_research=True,
                    status_text="Research level 14",
                    active=False,
                    research_href="indexInternal.es?action=internalBuildItem&researchID=1",
                ),
            ),
            active_queues=(),
            timestamp=in_win,
            speedup_factor=20.0,
        )
        acts = plan_bridge_space_pass_and_research(
            st_win,
            bridge.ctx.strategy_config,
            space_pass_status=sp_status,
            merchant_status=None,
            ai_plan_result={"steps": [{"kind": "RESEARCH", "key": "r1", "target_level": 14}]},
            existing_plan=(),
            now_ts=in_win,
        )
        assert len(acts) == 1
        assert acts[0].kind == "RESEARCH" and acts[0].target_id == 1 and acts[0].target_level == 14
    finally:
        bridge.close()
