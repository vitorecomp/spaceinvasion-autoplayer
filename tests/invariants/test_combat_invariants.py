"""Core SpaceInvasion Classic combat, Escape flight, and Bash-rule invariants.

Tagged ``@pytest.mark.invariants``. These tests protect fundamental game-rule
contracts through public surfaces and must never be deleted during refactoring.
"""

from __future__ import annotations

import unittest

import pytest

from backend.combat.cargo import plan_escape_flight
from backend.combat.flight import BashTracker
from backend.combat.simulator import simulate_combat_matchup, simulate_raid_outcome
from backend.combat.specs import plunder_percent_for_specs, spacia_attack_limit_for_specs
from backend.parsing.fleet_page import parse_send_fleet_mission_block
from backend.parsing.models import SpyReport
from backend.combat.points import build_combat_overview
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import effective_non_escape_slots
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.standing_save import STANDING_SAVE_MARKER, is_standing_save_action
from backend.core.standing_save_slots import (
    STANDING_SAVE_RELAUNCH_HOLD_MARKER,
    standing_save_relaunch_reserved_slots,
)
from backend.planner.heuristics import plan_actions

pytestmark = pytest.mark.invariants


def _make_planet(
    *,
    planet_id: int = 101,
    coords: str = "02:380:12",
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    buildings: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=planet_id,
        name="Homeworld",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=20,
        fields_max=230,
        resources=resources or Resources(50_000, 40_000, 30_000, 10_000),
        storage=Resources(200_000, 200_000, 200_000, 200_000),
        energy=EnergyBalance(produced=400, used=200),
        buildings=buildings or {"b1": 5, "b5": 7, "b9": 4, "b10": 1},
        ships=dict(ships or {}),
    )


@pytest.mark.invariants
class TestCombatInvariants(unittest.TestCase):
    """SpaceInvasion Classic combat invariants: 1:1 zero-rapidfire, Escape flights, Bash rules."""

    def test_zero_rapidfire_1_to_1_targeting_and_1_4x_safety_threshold(self) -> None:
        report_small = SpyReport(
            target_coords="02:380:04",
            owner="Target",
            resources=Resources(20_000, 10_000, 5_000, 2_000),
            fleet={"s4": 10},
            defense={"d1": 10},
        )
        report_double = SpyReport(
            target_coords="02:380:04",
            owner="Target",
            resources=Resources(20_000, 10_000, 5_000, 2_000),
            fleet={"s4": 20},
            defense={"d1": 20},
        )

        # 1:1 targeting: doubling fleet or defender scales power strictly linearly (no rapidfire bonus).
        est_a = simulate_raid_outcome({"s6": 5}, report_small)
        est_b = simulate_raid_outcome({"s6": 10}, report_small)
        self.assertAlmostEqual(est_b.attacker_power, 2.0 * est_a.attacker_power, places=6)

        est_2d = simulate_raid_outcome({"s6": 5}, report_double)
        self.assertAlmostEqual(est_2d.defender_power, 2.0 * est_a.defender_power, places=6)

        # Mixed ship classes combine additively with zero cross-class rapidfire multiplier.
        est_s4 = simulate_raid_outcome({"s4": 10}, report_small)
        est_s6 = simulate_raid_outcome({"s6": 4}, report_small)
        est_mix = simulate_raid_outcome({"s4": 10, "s6": 4}, report_small)
        self.assertAlmostEqual(
            est_mix.attacker_power,
            est_s4.attacker_power + est_s6.attacker_power,
            places=6,
        )

        # Default safety margin strictly requires >= 1.4x power ratio.
        mirror_report = SpyReport(
            target_coords="02:380:04",
            owner="Mirror",
            resources=Resources(10_000, 10_000, 10_000, 1_000),
            fleet={"s4": 10},
        )
        est_unsafe = simulate_raid_outcome({"s4": 13}, mirror_report)
        self.assertLess(est_unsafe.power_ratio, 1.4)
        self.assertFalse(est_unsafe.safe_to_attack)

        est_safe = simulate_raid_outcome({"s4": 14}, mirror_report)
        self.assertGreaterEqual(est_safe.power_ratio, 1.4)
        self.assertTrue(est_safe.safe_to_attack)

        # Public ranking matchup helper preserves the same 1:1 zero-rapidfire & >=1.4x contract.
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=1_700_000_000.0,
            planets=(_make_planet(ships={"s4": 20}),),
            active_planet_id=101,
        )
        matchup = simulate_combat_matchup(
            state,
            attacker_ships={"s4": 14},
            defender_ships={"s4": 10},
            target_resources={"pig_iron": 10_000, "metal": 10_000, "kryptonite": 0, "spice": 0},
        )
        self.assertTrue(matchup["safe_to_attack"])
        self.assertAlmostEqual(matchup["win_ratio"], 1.4, places=6)

        overview = build_combat_overview(state)
        self.assertIn("1:1 zero-rapidfire", overview["combat_model"])

    def test_escape_flight_packing_priority_and_hostile_p0_dispatch_semantics(self) -> None:
        # Stationary Solar cells (s9) must be excluded from mobile Escape flights by default,
        # and cargo packs in priority order: Metal -> Kryptonite -> Spice -> Pig iron.
        planet = _make_planet(
            planet_id=101,
            coords="02:380:12",
            ships={"s1": 1, "s9": 25},
            resources=Resources(pig_iron=8_000, metal=4_000, kryptonite=3_000, spice=1_500),
        )
        plan = plan_escape_flight(planet, target_coords="02:380:15", fuel_reserve_spice=500)
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.ships, {"s1": 1})
        self.assertNotIn("s9", plan.ships)
        rem = plan.total_capacity - plan.fuel_reserved_spice
        self.assertGreater(rem, 4_000)
        self.assertLess(rem, 4_000 + 3_000)
        self.assertEqual(plan.cargo.metal, 4_000)
        self.assertEqual(plan.cargo.kryptonite, rem - 4_000)
        self.assertEqual(plan.cargo.spice, 0)
        self.assertEqual(plan.cargo.pig_iron, 0)

        # Without mobile cargo ships (only stationary s9), Escape flight is not feasible.
        s9_only = _make_planet(ships={"s9": 10})
        self.assertFalse(plan_escape_flight(s9_only, target_coords="02:380:15").feasible)

        # Under hostile alert, planner emits P0 ALERT_HOSTILE (advisory) + P0 ESCAPE_FLIGHT
        # (SpaceInvasion Classic Escape flights are invisible to Asteroid Galaxy scanners).
        colony = _make_planet(planet_id=102, coords="02:380:15", ships={})
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=1_700_000_000.0,
            planets=(planet, colony),
            active_planet_id=101,
            fleet_alerts=(FleetAlert(mission="Attack", summary="Incoming hostile attack in 00:12:00", hostile=True),),
        )
        actions_guarded = plan_actions(state, config=StrategyConfig(planner_mode="priority", allow_fleetsave=False))
        alert_act = next(a for a in actions_guarded if a.kind == "ALERT_HOSTILE")
        esc_guarded = next(a for a in actions_guarded if a.kind == "ESCAPE_FLIGHT")
        self.assertEqual(alert_act.priority, "P0")
        self.assertFalse(alert_act.executable_now)
        self.assertEqual(esc_guarded.priority, "P0")
        self.assertFalse(esc_guarded.executable_now)

        actions_live = plan_actions(state, config=StrategyConfig(planner_mode="priority", allow_fleetsave=True))
        esc_live = next(a for a in actions_live if a.kind == "ESCAPE_FLIGHT")
        self.assertEqual(esc_live.priority, "P0")
        self.assertTrue(esc_live.executable_now)
        self.assertIn("02:380:15", esc_live.target_name)

    def test_bash_limit_3_per_24h_exemptions_and_server_banner_override(self) -> None:
        t0 = 1_700_000_000.0
        tracker = BashTracker()
        active_target = "02:380:09"
        inactive_target = "02:380:04"
        spacia_target = "02:380:05"

        # Active planet: 3 attacks allowed in rolling 24h, 4th blocked, re-opened after 24h window.
        for idx in range(3):
            self.assertTrue(tracker.can_attack(active_target, timestamp=t0 + idx * 60.0))
            tracker.record_attack(active_target, timestamp=t0 + idx * 60.0)
        self.assertEqual(tracker.attacks_last_24h(active_target, timestamp=t0 + 300.0), 3)
        self.assertFalse(tracker.can_attack(active_target, timestamp=t0 + 300.0))
        self.assertTrue(tracker.can_attack(active_target, timestamp=t0 + 86401.0))

        # Yellow inactive players are exempt from the 3/24h cap.
        for idx in range(5):
            tracker.record_attack(inactive_target, timestamp=t0 + idx * 60.0)
        self.assertTrue(tracker.can_attack(inactive_target, is_inactive=True, timestamp=t0 + 600.0))

        # Spacia planets are not: the server refuses the fourth attack within 24 hours ("Player was attacked
        # too often by you (bash protection)", seen on the live universe 2026-11-18 to 21). A Spacia shows
        # yellow like an inactive player, so the Spacia flag decides.
        for idx in range(2):
            tracker.record_attack(spacia_target, timestamp=t0 + idx * 60.0)
        self.assertTrue(tracker.can_attack(spacia_target, is_inactive=True, is_spacia=True, timestamp=t0 + 600.0))
        tracker.record_attack(spacia_target, timestamp=t0 + 600.0)
        self.assertFalse(tracker.can_attack(spacia_target, is_inactive=True, is_spacia=True, timestamp=t0 + 700.0))
        self.assertTrue(tracker.can_attack(spacia_target, is_spacia=True, timestamp=t0 + 86401.0))  # oldest aged out
        self.assertTrue(tracker.can_attack(spacia_target, is_spacia=True, timestamp=t0 + 2 * 86400.0 + 601.0))

        # Server bash-block banner overrides the inactive exemption and the Spacia count until reset.
        bash_html = (
            "<div>Attack (forbidden): You have attacked this planet too often! "
            "Attack-Bash-Regulations active. Reset in 04:30:00</div>"
        )
        parsed = parse_send_fleet_mission_block(bash_html, "ATTACK")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        reason, cooldown_s, is_bash = parsed
        self.assertTrue(is_bash)
        self.assertGreaterEqual(cooldown_s, 4 * 3600.0 + 30 * 60.0)
        self.assertIn("04:30:00", reason)

        other_spacia = "02:380:06"
        tracker.record_block(inactive_target, t0 + 600.0 + cooldown_s, reason=reason)
        tracker.record_block(other_spacia, t0 + 600.0 + cooldown_s, reason=reason)
        self.assertFalse(tracker.can_attack(inactive_target, is_inactive=True, timestamp=t0 + 700.0))
        self.assertFalse(tracker.can_attack(other_spacia, is_spacia=True, timestamp=t0 + 700.0))
        # Once the server bash cooldown expires, the exemption and the count apply again.
        self.assertTrue(tracker.can_attack(inactive_target, is_inactive=True, timestamp=t0 + 600.0 + cooldown_s + 1.0))
        self.assertTrue(tracker.can_attack(other_spacia, is_spacia=True, timestamp=t0 + 600.0 + cooldown_s + 1.0))

        # Specialization raises the 24h Spacia cap (3 + Fleeter/Researcher extras) while keeping active targets at 3.
        max_specs = {"fleeter": 4, "researcher": 4}
        self.assertEqual(spacia_attack_limit_for_specs(max_specs), 6)
        self.assertEqual(plunder_percent_for_specs({"fleeter": 2}), 57)
        spec_tracker = BashTracker(specs=max_specs)
        for idx in range(3):
            spec_tracker.record_attack(active_target, timestamp=t0 + idx * 60.0)
        self.assertFalse(spec_tracker.can_attack(active_target, timestamp=t0 + 300.0))
        for idx in range(5):
            spec_tracker.record_attack(spacia_target, timestamp=t0 + idx * 60.0)
        self.assertTrue(spec_tracker.can_attack(spacia_target, is_inactive=True, is_spacia=True, timestamp=t0 + 600.0))
        spec_tracker.record_attack(spacia_target, timestamp=t0 + 600.0)
        self.assertFalse(spec_tracker.can_attack(spacia_target, is_inactive=True, is_spacia=True, timestamp=t0 + 700.0))
        # A server bash-block banner still overrides the specialization Spacia limit until reset.
        spec_tracker.record_block(other_spacia, t0 + 600.0 + cooldown_s, reason=reason)
        self.assertFalse(spec_tracker.can_attack(other_spacia, is_spacia=True, timestamp=t0 + 700.0))

    def test_standing_save_relaunch_slot_reservation_invariant(self) -> None:
        t0 = 1_795_900_000.0
        hub = PlanetState(
            planet_id=101,
            name="Hub",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=120,
            fields_max=300,
            resources=Resources(5_000_000, 5_000_000, 5_000_000, 500_000),
            storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            energy=EnergyBalance(produced=2_000, used=1_000),
            buildings={"b1": 10, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            ships={"s16": 6, "s3": 40, "s10": 10, "s11": 20},
        )
        col = PlanetState(
            planet_id=102,
            name="Colony",
            coords="02:380:08",
            planet_type="normal",
            temperature=25,
            fields_used=40,
            fields_max=250,
            resources=Resources(10_000, 10_000, 10_000, 10_000),
            storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
            energy=EnergyBalance(produced=500, used=200),
            buildings={"b1": 5, "b5": 5, "b9": 5, "b10": 5},
            ships={},
        )
        cfg = StrategyConfig(
            allow_fleetsave=True,
            allow_multi_planet=True,
            allow_raids=True,
            allow_transport=True,
            allow_galaxy_scan=True,
            starbase_standing_save_enabled=True,
        )
        queues_12 = tuple(
            QueueJob(
                category="fleet",
                name=f"Attack -> [02:381:{i:02d}]",
                detail="Outbound · 6x Small Transporter",
                origin_coords="02:380:12",
                remaining_seconds=600.0,
            )
            for i in range(1, 13)
        )
        targets = (
            {
                "coords": "02:381:50",
                "owner": "InactiveA",
                "planet_name": "OutpostA",
                "status_color": "yellow",
                "last_scanned_ts": t0 - 60.0,
            },
            {
                "coords": "02:381:51",
                "owner": "InactiveB",
                "planet_name": "LootB",
                "status_color": "yellow",
                "last_scanned_ts": t0 - 60.0,
                "last_spied_ts": t0 - 60.0,
                "has_spy_intel": True,
                "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 100_000},
            },
            {
                "coords": "02:381:52",
                "has_debris": True,
                "debris": {"pig_iron": 400_000, "metal": 400_000, "kryptonite": 400_000, "spice": 0},
            },
        )
        # 1. Permanent P0 escape slot remains 14/14 (usable cap 13/14); standing save still cannot take slot 14.
        st_docked_12 = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=t0,
            planets=(hub, col),
            active_planet_id=101,
            researches={"r6": 10, "r15": 2},
            active_queues=queues_12,
            raid_targets=targets,
            raid_stats={"fleet_slot_limits": {"101": 14, "102": 6}},
        )
        self.assertEqual(effective_non_escape_slots(14, hub, state=st_docked_12), 13)
        self.assertEqual(standing_save_relaunch_reserved_slots(st_docked_12, hub, cfg, now_ts=t0, physical_slots=14), 1)
        plan_docked = plan_actions(st_docked_12, config=cfg, now_ts=t0)
        save_acts = [a for a in plan_docked if is_standing_save_action(a) and a.planet_id == 101]
        self.assertEqual(len(save_acts), 1)
        self.assertTrue(save_acts[0].executable_now)
        self.assertIn(STANDING_SAVE_MARKER, save_acts[0].reason)
        hub_non_save_ready = [
            a
            for a in plan_docked
            if a.planet_id == 101
            and a.kind in ("ATTACK", "RECYCLE", "TRANSPORT", "STATION", "COLONIZE", "SPY")
            and a.executable_now
        ]
        self.assertEqual(hub_non_save_ready, [])
        held_docked_relaunch = [
            a
            for a in plan_docked
            if a.planet_id == 101 and not a.executable_now and STANDING_SAVE_RELAUNCH_HOLD_MARKER in a.reason.lower()
        ]
        self.assertTrue(any(a.kind == "ATTACK" for a in held_docked_relaunch))
        self.assertTrue(any(a.kind == "RECYCLE" for a in held_docked_relaunch))
        self.assertTrue(any(a.kind == "SPY" for a in held_docked_relaunch))

        st_docked_13 = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=t0,
            planets=(hub, col),
            active_planet_id=101,
            researches={"r6": 10, "r15": 2},
            active_queues=(
                *queues_12,
                QueueJob(
                    category="fleet",
                    name="Attack -> [02:381:13]",
                    detail="Outbound · 6x Small Transporter",
                    origin_coords="02:380:12",
                    remaining_seconds=600.0,
                ),
            ),
            raid_stats={"fleet_slot_limits": {"101": 14, "102": 6}},
        )
        plan_13 = plan_actions(st_docked_13, config=cfg, now_ts=t0)
        save_13 = next(a for a in plan_13 if is_standing_save_action(a) and a.planet_id == 101)
        self.assertFalse(save_13.executable_now)
        self.assertIn("reserved for starbase escape", save_13.reason.lower())

        # 2. All s16 in flight: >15m out does not hold slot 13; <=15m (900s) before return holds slot 13!
        hub_away = PlanetState(
            planet_id=101,
            name="Hub",
            coords="02:380:12",
            planet_type="normal",
            temperature=25,
            fields_used=120,
            fields_max=300,
            resources=Resources(5_000_000, 5_000_000, 5_000_000, 500_000),
            storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            energy=EnergyBalance(produced=2_000, used=1_000),
            buildings={"b1": 10, "b5": 10, "b8": 12, "b9": 13, "b10": 13},
            ships={"s16": 0, "s3": 40, "s10": 10, "s11": 20},
        )
        st_away_20m = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=t0,
            planets=(hub_away, col),
            active_planet_id=101,
            researches={"r6": 10, "r15": 2},
            active_queues=(
                *queues_12[:11],
                QueueJob(
                    category="fleet",
                    name="Save -> [02:380:08]",
                    detail="Outbound · 6x Imperial starbase",
                    origin_coords="02:380:12",
                    finish_ts=t0 - 10_000.0,
                    return_finish_ts=t0 + 1_200.0,
                ),
            ),
            raid_targets=targets,
            raid_stats={"fleet_slot_limits": {"101": 14, "102": 6}},
        )
        self.assertEqual(
            standing_save_relaunch_reserved_slots(st_away_20m, hub_away, cfg, now_ts=t0, physical_slots=14), 0
        )
        plan_20m = plan_actions(st_away_20m, config=cfg, now_ts=t0)
        self.assertTrue(
            any(a.planet_id == 101 and a.kind in ("ATTACK", "RECYCLE", "SPY") and a.executable_now for a in plan_20m)
        )

        st_away_15m = GameState(
            universe_id=31,
            user_id=1,
            nickname="Commander",
            timestamp=t0,
            planets=(hub_away, col),
            active_planet_id=101,
            researches={"r6": 10, "r15": 2},
            active_queues=(
                *queues_12[:11],
                QueueJob(
                    category="fleet",
                    name="Escape flight ↩ [02:380:08]",
                    detail="Returning · 6x Imperial starbase",
                    origin_coords="02:380:12",
                    finish_ts=t0 + 900.0,
                    remaining_seconds=900.0,
                ),
            ),
            raid_targets=targets,
            raid_stats={"fleet_slot_limits": {"101": 14, "102": 6}},
        )
        self.assertEqual(
            standing_save_relaunch_reserved_slots(st_away_15m, hub_away, cfg, now_ts=t0, physical_slots=14), 1
        )
        plan_15m = plan_actions(st_away_15m, config=cfg, now_ts=t0)
        held_15m = [
            a
            for a in plan_15m
            if a.planet_id == 101 and not a.executable_now and STANDING_SAVE_RELAUNCH_HOLD_MARKER in a.reason.lower()
        ]
        self.assertTrue(any(a.kind == "ATTACK" for a in held_15m))
        self.assertTrue(any(a.kind == "RECYCLE" for a in held_15m))
        self.assertTrue(any(a.kind == "SPY" for a in held_15m))
