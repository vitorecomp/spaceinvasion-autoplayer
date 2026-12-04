"""Regression tests for P1 daily login bonus priority and immediate advent/bot_control unblocking."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from backend.core.config import StrategyConfig
from backend.core.event_rules import EVENT_TREASURE_CHESTS
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.transmitter_hold import transmitter_action_priority
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge

_DEC4_TS: float = datetime(2026, 12, 4, 5, 0, 0, tzinfo=timezone.utc).timestamp()


def _treasure_and_bonus_state(transmitter_status: dict[str, object]) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(5_000, 3_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": 12, "b10": 10},
        resources=Resources(0, 500_000, 500_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s10": 10, "s11": 10, "s3": 50},
    )
    return GameState(
        universe_id=31,
        user_id=9,
        nickname="cmdr",
        active_planet_id=101,
        speedup_factor=20.0,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=(
            {
                "coords": "02:380:04",
                "status_color": "free",
                "owner": "",
                "has_debris": False,
                "is_event_planet": True,
                "event_planet_image": "/img/planet/planet_71_small.gif",
                "event_cooldown_until_ts": 0.0,
            },
        ),
        raid_stats={
            "event_calendar": {
                "entries": [
                    {
                        "slug": EVENT_TREASURE_CHESTS,
                        "name": "Treasure Chests",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-08",
                        "active": True,
                    }
                ]
            },
            "space_pass_status": {
                "read_ts": _DEC4_TS - 30.0,
                "tasks": [
                    {
                        "name": "Treasure Hunt",
                        "description": "Collect 400 Gold chests",
                        "done": 120,
                        "goal": 400,
                        "free_collected": False,
                    }
                ],
            },
            "transmitter_status": transmitter_status,
        },
        timestamp=_DEC4_TS,
    )


def test_transmitter_action_priority_promotes_daily_bonus_despite_hold_active() -> None:
    base = {
        "due": True,
        "hold_active": True,
        "held_spins": 68,
        "free_spins_remaining": 68,
        "spendable_spins": 0,
        "yield_multiplier": 1,
        "transmitter_hold_reserve_spins": 68,
        "hold_release_reason": "",
        "today_day_key": "2026-12-04",
        "last_activated_day": "",
        "activations_today": 0,
        "daily_bonus_available": True,
    }
    assert transmitter_action_priority(base) == "P1"
    assert transmitter_action_priority({**base, "hold_active": False, "free_spins_remaining": 0}) == "P1"
    assert transmitter_action_priority({**base, "daily_bonus_available": False}) == "P2"
    assert transmitter_action_priority({**base, "due": False}) == "P2"


def test_plan_actions_orders_daily_bonus_activate_transmitter_before_p1_event_flight() -> None:
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_transmitter=True,
        allow_galaxy_scan=True,
        allow_raids=True,
        full_events_mode=False,
    )
    tm_bonus = {
        "due": True,
        "hold_active": True,
        "held_spins": 68,
        "free_spins_remaining": 68,
        "spendable_spins": 0,
        "yield_multiplier": 1,
        "transmitter_hold_reserve_spins": 68,
        "hold_release_reason": "",
        "today_day_key": "2026-12-04",
        "last_activated_day": "",
        "activations_today": 0,
        "daily_bonus_available": True,
        "daily_bonus_collected_day": "",
    }
    acts = plan_actions(_treasure_and_bonus_state(tm_bonus), config=cfg, now_ts=_DEC4_TS)
    tm_idx = next(i for i, a in enumerate(acts) if a.kind == "ACTIVATE_TRANSMITTER")
    ev_idx = next(i for i, a in enumerate(acts) if a.kind == "EVENT_FLIGHT")
    assert acts[tm_idx].priority == "P1"
    assert acts[ev_idx].priority == "P1"
    assert tm_idx < ev_idx

    acts_held = plan_actions(
        _treasure_and_bonus_state({**tm_bonus, "daily_bonus_available": False}),
        config=cfg,
        now_ts=_DEC4_TS,
    )
    tm_held_idx = next(i for i, a in enumerate(acts_held) if a.kind == "ACTIVATE_TRANSMITTER")
    ev_held_idx = next(i for i, a in enumerate(acts_held) if a.kind == "EVENT_FLIGHT")
    assert acts_held[tm_held_idx].priority == "P2"
    assert acts_held[ev_held_idx].priority == "P1"
    assert ev_held_idx < tm_held_idx


def test_bridge_daily_login_bonus_arms_p1_despite_hold_and_clears_advent_on_collect(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    home_html = (
        "<html><body>"
        '<div id="header-bar"><select name="planet"><option value="101" selected>Homeworld</option></select></div>'
        '<div id="login-accept"><div onclick="sendDailyLogin();">Collect</div></div>'
        '<div class="xmc-rahmen"></div>'
        "<div onclick=\"location.href='/indexInternal.es?action=internalHome&amp;xmasCalender=4&amp;sid=S'\">4</div>"
        "</body></html>"
    )

    class _FakeHomeClient:
        def __init__(self) -> None:
            self.driver = SimpleNamespace(
                current_url="https://uni31.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome",
                page_source=home_html,
            )

        def __enter__(self) -> _FakeHomeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def ensure_in_game(self, *, priority: str = "normal") -> None:
            _ = priority

        def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
            _ = priority
            return home_html if action == "internalHome" else ""

        def page_source_safe(self) -> str:
            return home_html

    bridge = GameApiBridge(
        debug_port=19996,
        novnc_url="http://127.0.0.1:19996",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        client_factory=lambda _port: _FakeHomeClient(),  # type: ignore[arg-type]
        defer_initial_snapshot=True,
    )
    try:
        bridge.ctx.strategy_config = StrategyConfig(advent_calendar_auto_open=True, allow_transmitter=True)
        bridge.ctx.boot_ts = _DEC4_TS - 7200.0
        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]

        # Persist 68 held spins and simulate checked-empty state before the daily login popup appears.
        bridge.ledgers.add_transmitter_hold_reserve_spins_locked(68, ts=_DEC4_TS - 600.0)
        bridge.ledgers.record_transmitter_state_locked(
            activated=False,
            free_spins_remaining=68,
            daily_bonus_checked=True,
            daily_bonus_collected=False,
            daily_bonus_available=False,
            ts=_DEC4_TS - 300.0,
        )

        # home_check observes #login-accept onto advent meta + ctx.bot_control.
        hc = bridge.handle_command({"command": "home_check"})
        assert hc["ok"] is True
        adv_blocked = bridge.get_bot_control()["advent_calendar"]
        assert isinstance(adv_blocked, dict)
        assert adv_blocked["daily_login_bonus_present"] is True
        assert adv_blocked["due"] is False

        tm_due = bridge.ledgers.get_transmitter_status_locked(now_ts=_DEC4_TS)
        assert tm_due["due"] is True
        assert tm_due["daily_bonus_available"] is True
        assert tm_due["hold_active"] is True
        assert transmitter_action_priority(tm_due) == "P1"

        # Collecting daily login bonus (even when hold_blocks skips IDT spins -> activated=False) clears both immediately.
        bridge.ledgers.record_transmitter_state_locked(
            activated=False,
            free_spins_remaining=68,
            daily_bonus_checked=True,
            daily_bonus_collected=True,
            daily_bonus_available=False,
            ts=_DEC4_TS + 10.0,
        )
        assert bridge.ctx.bot_control.get("daily_login_bonus_present") is False
        adv_unblocked = bridge.get_bot_control()["advent_calendar"]
        assert isinstance(adv_unblocked, dict)
        assert adv_unblocked["daily_login_bonus_present"] is False
        assert adv_unblocked["due"] is True

        tm_after = bridge.ledgers.get_transmitter_status_locked(now_ts=_DEC4_TS + 10.0)
        assert tm_after["daily_bonus_available"] is False
        assert tm_after["due"] is False

        # Subsequent day rollover: note_daily_login_bonus_seen_locked(True) re-arms P1 and False clears both.
        next_day_ts = _DEC4_TS + 86_400.0
        tm_day5 = bridge.ledgers.note_daily_login_bonus_seen_locked(True, ts=next_day_ts)
        assert tm_day5["daily_bonus_available"] is True
        assert tm_day5["due"] is True
        assert transmitter_action_priority(tm_day5) == "P1"
        assert bridge.ctx.bot_control.get("daily_login_bonus_present") is True
        adv_day5 = bridge.get_bot_control()["advent_calendar"]
        assert isinstance(adv_day5, dict) and adv_day5["daily_login_bonus_present"] is True

        tm_cleared = bridge.ledgers.note_daily_login_bonus_seen_locked(False, ts=next_day_ts + 5.0)
        assert tm_cleared["daily_bonus_available"] is False
        assert bridge.ctx.bot_control.get("daily_login_bonus_present") is False
        adv_day5_clear = bridge.get_bot_control()["advent_calendar"]
        assert isinstance(adv_day5_clear, dict) and adv_day5_clear["daily_login_bonus_present"] is False
    finally:
        bridge.close()
