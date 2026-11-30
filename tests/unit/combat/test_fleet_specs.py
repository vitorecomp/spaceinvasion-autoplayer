"""Unit tests for account-specialization plunder percent and Spacia attack limits."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
from unittest.mock import MagicMock

import pytest

from backend.combat.flight import BashTracker
from backend.combat.points import build_combat_overview
from backend.combat.raid_fleet import lootable_resources, select_raid_fleet, too_small_for_capped_target
from backend.combat.simulator import (
    CombatReport,
    GalaxySlotLike,
    score_raid_target,
    simulate_combat_matchup,
    simulate_raid_outcome,
)
from backend.combat.specs import plunder_percent_for_specs, spacia_attack_limit_for_specs
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge


class _Slot:
    def __init__(self, coords: str, *, status_color: str = "yellow", is_spacia: bool = False) -> None:
        self.coords = coords
        self.owner = "Spacia" if is_spacia else "Target"
        self.status_color = status_color
        self.is_spacia = is_spacia


def _state(
    *,
    specs: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
) -> GameState:
    planet = PlanetState(
        planet_id=1,
        name="Home",
        coords="02:100:01",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(10_000, 10_000, 10_000, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b9": 5, "b10": 8},
        ships=dict(ships or {"s2": 20, "s4": 10}),
    )
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="Tester",
        timestamp=1_700_000_000.0,
        active_planet_id=1,
        planets=(planet,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r8": 5, "r9": 5, "r10": 5},
        specs=dict(specs or {}),
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
        active_queues=active_queues,
    )


def test_plunder_percent_tiers_and_odd_inputs() -> None:
    expected = {0: 50, 1: 53, 2: 57, 3: 65, 4: 70}
    for tier, pct in expected.items():
        assert plunder_percent_for_specs({"fleeter": tier}) == pct

    odd_inputs: list[object] = [
        None,
        {},
        "not_a_dict",
        {"miner": 4, "researcher": 4},
        {"fleeter": -1},
        {"fleeter": 5},
        {"fleeter": 10**400},
        {"fleeter": "bad"},
        {"fleeter": True},
        {"fleeter": None},
        {"fleeter": 2.5},
        {"fleeter": float("nan")},
        {"fleeter": float("inf")},
    ]
    for raw in odd_inputs:
        assert plunder_percent_for_specs(raw) == 50  # type: ignore[arg-type]


def test_spacia_attack_limit_tiers_and_odd_inputs() -> None:
    fleeter_bonus = {0: 0, 1: 0, 2: 1, 3: 1, 4: 2}
    researcher_bonus = {0: 0, 1: 0, 2: 0, 3: 0, 4: 1}
    for f_tier in range(5):
        for r_tier in range(5):
            assert (
                spacia_attack_limit_for_specs({"fleeter": f_tier, "researcher": r_tier})
                == 3 + fleeter_bonus[f_tier] + researcher_bonus[r_tier]
            )

    for odd in (
        None,
        {},
        "bad",
        {"fleeter": -1, "researcher": 5},
        {"fleeter": True, "researcher": "x"},
        {"fleeter": 2.5},
    ):
        assert spacia_attack_limit_for_specs(odd) == 3  # type: ignore[arg-type]


def test_bash_tracker_spacia_limits_at_fleeter_0_2_4_and_researcher_4() -> None:
    t0 = 1_700_000_000.0
    spacia = "02:380:05"
    active = "02:380:09"
    inactive = "02:380:04"

    bt0 = BashTracker(specs={"fleeter": 0})
    bt2 = BashTracker(specs={"fleeter": 2})
    bt44 = BashTracker(specs={"fleeter": 4, "researcher": 4})

    for tracker in (bt0, bt2, bt44):
        for i in range(3):
            tracker.record_attack(spacia, timestamp=t0 + i * 60.0)
            tracker.record_attack(active, timestamp=t0 + i * 60.0)
        for i in range(6):
            tracker.record_attack(inactive, timestamp=t0 + i * 60.0)
        # Active players stay at 3/24h regardless of specs; inactive players stay exempt.
        assert not tracker.can_attack(active, is_inactive=False, is_spacia=False, timestamp=t0 + 300.0)
        assert tracker.can_attack(inactive, is_inactive=True, is_spacia=False, timestamp=t0 + 300.0)

    # A Spacia with 3 attacks in the last 24h can be attacked at Fleeter 2 and not at Fleeter 0.
    assert not bt0.can_attack(spacia, is_inactive=True, is_spacia=True, timestamp=t0 + 300.0)
    assert bt2.can_attack(spacia, is_inactive=True, is_spacia=True, timestamp=t0 + 300.0)

    # A Spacia with 4 attacks cannot be attacked at Fleeter 2, but can at Fleeter 4 + Researcher 4 (up to 6).
    bt2.record_attack(spacia, timestamp=t0 + 300.0)
    assert not bt2.can_attack(spacia, is_inactive=True, is_spacia=True, timestamp=t0 + 400.0)
    assert bt44.can_attack(spacia, is_inactive=True, is_spacia=True, timestamp=t0 + 400.0)
    for i in range(3, 6):
        bt44.record_attack(spacia, timestamp=t0 + i * 60.0)
    assert not bt44.can_attack(spacia, is_inactive=True, is_spacia=True, timestamp=t0 + 500.0)

    # Server refusal block overrides the Fleeter 2 Spacia limit until cooldown expires.
    bt2.record_block("02:380:06", t0 + 3600.0, reason="bash protection")
    assert not bt2.can_attack("02:380:06", is_inactive=True, is_spacia=True, timestamp=t0 + 400.0)
    assert bt2.can_attack("02:380:06", is_inactive=True, is_spacia=True, timestamp=t0 + 3601.0)


def test_expected_loot_and_cargo_sizing_at_fleeter_2_57_percent() -> None:
    stock = Resources(pig_iron=100, metal=1_000, kryptonite=10_000, spice=100_000)
    report = CombatReport(target_coords="02:380:05", owner="Spacia", resources=stock, is_spacia=True)

    # Exact integer percent (no IEEE-754 float drift on 100 * 0.57 == 56.99999999999999).
    assert lootable_resources(report, plunder_percent=57) == 57 + 570 + 5_700 + 57_000
    est = simulate_raid_outcome({"s2": 10}, report, plunder_percent=57)
    assert est.expected_loot == Resources(57, 570, 5_700, 57_000)

    # Combat matchup simulator reads state.specs.
    matchup = simulate_combat_matchup(
        _state(specs={"fleeter": 2}),
        attacker_ships={"s2": 10},
        target_resources={"pig_iron": 100, "metal": 1_000, "kryptonite": 10_000, "spice": 100_000},
    )
    assert matchup["expected_plunder"] == {"pig_iron": 57, "metal": 570, "kryptonite": 5_700, "spice": 57_000}

    # Cargo sizing: 120,000 Metal gives 60,000 loot at 50% (2x s2) vs 68,400 loot at 57% (3x s2).
    metal_rep = CombatReport(
        target_coords="02:380:05", owner="Spacia", resources=Resources(0, 120_000, 0, 0), is_spacia=True
    )
    assert select_raid_fleet({"s2": 5}, metal_rep, "02:100:01", "02:380:05", plunder_percent=50) == {"s2": 2}
    assert select_raid_fleet({"s2": 5}, metal_rep, "02:100:01", "02:380:05", plunder_percent=57) == {"s2": 3}

    assert not too_small_for_capped_target({"s2": 2}, metal_rep, 65_000, plunder_percent=50)
    assert too_small_for_capped_target({"s2": 2}, metal_rep, 65_000, plunder_percent=57)

    slot: GalaxySlotLike = _Slot("02:380:05", status_color="yellow", is_spacia=True)
    rec = score_raid_target("02:100:01", slot, metal_rep, {"s2": 3}, plunder_percent=57)
    assert rec is not None and rec.total_plunder_resources == 68_400


def test_combat_overview_bash_rule_and_planner_integration() -> None:
    t0 = 1_700_000_000.0
    ov0 = build_combat_overview(_state(specs={"fleeter": 0}))
    ov2 = build_combat_overview(_state(specs={"fleeter": 2}))
    assert ov0["bash_rule"] == "Max 3 attacks / 24h on active planets and on Spacia (exempt: yellow inactive players)"
    assert "4 on Spacia" in str(ov2["bash_rule"])

    spacia_row = {
        "coords": "02:380:05",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": True,
        "has_spy_intel": True,
        "last_spied_ts": t0 - 600.0,
        "resources": {"pig_iron": 0, "metal": 120_000, "kryptonite": 0, "spice": 0},
        "fleet": {},
        "defense": {},
    }
    history_3 = [
        {"target_coords": "02:380:05", "attacked_ts": t0 - 300.0 + i * 30.0, "is_exempt": False} for i in range(3)
    ]
    history_4 = [
        {"target_coords": "02:380:05", "attacked_ts": t0 - 300.0 + i * 30.0, "is_exempt": False} for i in range(4)
    ]
    cfg = StrategyConfig(planner_mode="priority", allow_raids=True, raid_min_loot_spice_eq=100.0)

    acts_f0_3 = plan_actions(
        _state(specs={"fleeter": 0}, raid_targets=(spacia_row,), raid_stats={"history": history_3}),
        config=cfg,
        now_ts=t0,
    )
    assert not any(a.kind == "ATTACK" for a in acts_f0_3)

    acts_f2_3 = plan_actions(
        _state(
            specs={"fleeter": 2},
            raid_targets=(spacia_row,),
            raid_stats={"history": history_3, "spacia_refill_rph_by_coords": {"02:380:05": 500_000.0}},
        ),
        config=cfg,
        now_ts=t0,
    )
    atk_f2 = next(a for a in acts_f2_3 if a.kind == "ATTACK")
    assert atk_f2.executable_now
    assert "[Fleet: 3x s2]" in atk_f2.reason

    acts_f2_4 = plan_actions(
        _state(specs={"fleeter": 2}, raid_targets=(spacia_row,), raid_stats={"history": history_4}),
        config=cfg,
        now_ts=t0,
    )
    assert not any(a.kind == "ATTACK" for a in acts_f2_4)


def test_bridge_queue_enrichment_uses_fleeter_plunder_percent() -> None:
    row = {
        "coords": "02:380:05",
        "resources": {"pig_iron": 100, "metal": 1_000, "kryptonite": 10_000, "spice": 100_000},
    }
    job = QueueJob(
        category="fleet",
        name="Attack -> 02:380:05",
        detail="10x Large transport",
        origin_coords="02:100:01",
    )
    with tempfile.TemporaryDirectory() as tmp:
        bridge = GameApiBridge(
            debug_port=9222,
            config_path=Path(tmp) / "config.json",
            log_dir=Path(tmp) / "logs",
            db_path=None,
            ensure_session_fn=lambda: None,
        )
        enriched = bridge.ledgers.enrich_active_queues_locked(
            _state(specs={"fleeter": 2}, raid_targets=(row,), active_queues=(job,))
        )
        assert enriched.active_queues[0].expected_cargo == Resources(57, 570, 5_700, 57_000)


@pytest.mark.parametrize(("fleeter", "should_execute_4th"), [(0, False), (2, True)])
def test_attack_handler_enforces_spacia_limit_and_sizes_fleet_by_specs(fleeter: int, should_execute_4th: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        logs_dir = Path(tmp) / "logs"
        db_path = Path(tmp) / "state" / "backend.db"
        cfg_path = Path(tmp) / "config.json"
        cfg_path.write_text('{"allow_raids": true}', encoding="utf-8")

        st = _state(specs={"fleeter": fleeter}, ships={"s2": 5, "s4": 5})
        fake_client = MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.read_full_snapshot.return_value = st
        fake_client._wait_frame_ready.return_value = "<div>Fleet dispatched</div>"

        bridge = GameApiBridge(
            debug_port=9222,
            config_path=cfg_path,
            log_dir=logs_dir,
            db_path=db_path,
            client_factory=lambda _port: fake_client,
            ensure_session_fn=lambda: None,
        )
        db = bridge.ctx.db
        assert db is not None
        try:
            now = time.time()
            db.record_galaxy_slots(
                [GalaxySlot("02:380:05", 5, "Spacia", "Spacia", "yellow", is_spacia=True)],
                ts=now,
            )
            db.record_spy_report(
                SpyReport(
                    target_coords="02:380:05",
                    owner="Spacia",
                    resources=Resources(0, 120_000, 0, 0),
                    is_spacia=True,
                ),
                is_inactive=True,
                ts=now,
            )
            bridge.ctx.raid_targets = tuple(db.get_spy_targets(limit=100))
            for i in range(3):
                db.record_raid("02:380:05", attacked_ts=now - 100.0 + i, is_exempt=False)

            resp = bridge.handle_command({"command": "attack", "target_coords": "02:380:05", "dry_run": True})
            if should_execute_4th:
                assert "Aborted:" not in str(resp["message"])
                assert "[Fleet: 3x s2]" in str(resp["action"]["reason"])
                # A 4th recorded attack blocks the 5th at Fleeter 2 with 4/24h message.
                db.record_raid("02:380:05", attacked_ts=now - 10.0, is_exempt=False)
                resp_5th = bridge.handle_command({"command": "attack", "target_coords": "02:380:05", "dry_run": True})
                assert not resp_5th["executed"]
                assert "4/24h" in str(resp_5th["message"])
            else:
                assert not resp["executed"]
                assert "3/24h" in str(resp["message"])
        finally:
            db.close()
