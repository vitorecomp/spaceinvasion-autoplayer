"""Catch-up order tests: Blast furnace ON -> standing save -> value/browser-s + calm reserve P2 + morning replay."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.core.action_priority import action_value_tier, ai_tick_rank_key
from backend.core.catch_up_value import (
    estimated_dispatch_browser_seconds,
    is_blast_furnace_on_throttle,
    value_per_browser_second,
)
from backend.core.colony_escape_reserve import (
    COLONY_ESCAPE_RESERVE_TAG,
    COLONY_PEAK_MKS_24H_META_KEY,
    is_p1_colony_escape_reserve_station,
)
from backend.core.config import StrategyConfig
from backend.core.hub_slot_pricing import p2_value_sort_key, priced_action_rph
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.standing_save import STANDING_SAVE_MARKER
from backend.planner.heuristics import plan_colony_escape_station_actions
from backend.planner.heuristics.assembly import fleet_action_sort_key, plan_band_sort_key
from backend.runtime.commander import action_dedup_key, pick_next_ready_action

NOW = datetime(2026, 11, 29, 15, 50, tzinfo=timezone.utc).timestamp()


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    b8: int = 0,
    b9: int = 8,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(produced=6_000, used=3_000),
        buildings={"b8": b8, "b9": b9, "b10": 10},
        resources=resources or Resources(500_000, 500_000, 500_000, 100_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _state(
    *planets: PlanetState,
    queues: tuple[QueueJob, ...] = (),
    alerts: tuple[FleetAlert, ...] = (),
    rs: dict | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        active_planet_id=planets[0].planet_id,
        planets=planets,
        researches={"r4": 11, "r5": 10, "r6": 10, "r15": 1},
        active_queues=queues,
        fleet_alerts=alerts,
        raid_stats=rs or {},
    )


def _legacy_pre_catch_up_rank_key(act: PlannedAction) -> tuple[int, int, float, int]:
    """Model the pre-catch-up-order morning priority (unconditional P1 reserve stations; no P2 furnace-ON / convoy)."""
    kind = str(act.kind or "").strip().upper()
    prio = str(act.priority or "").strip().upper()
    rph = priced_action_rph(act)
    if prio == "P0":
        return (0, 0, 0.0, 0)
    # Before catch-up-order: ALL escape-reserve STATIONs were emitted as P1 and ranked in Tier 1.
    if COLONY_ESCAPE_RESERVE_TAG in str(act.reason or "") and kind == "STATION":
        return (1, 5, 0.0, 0)
    if kind == "ESCAPE_FLIGHT":
        return (1, -1, 0.0, 0)
    if prio == "P1" and kind == "THROTTLE_BUILDING":
        return (1, 0, 0.0, 0)
    if prio == "P1" and kind == "TRANSPORT":
        return (1, 5, 0.0, 0)
    if kind == "ATTACK":
        return (2, 0, -rph, 0)
    if kind == "THROTTLE_BUILDING":
        return (3, 0, 0.0, 0)
    if kind == "TRANSPORT":
        return (4, 4, 0.0, 0)
    if kind == "RECYCLE":
        return (4, 6, -rph, 0)
    return (4, 5, -rph, 0)


def test_colony_escape_reserve_station_p1_only_on_alert_or_over_escape_cap() -> None:
    hub = _planet(1, "02:380:12", "Hub", b8=12, b9=13, ships={"s3": 200, "s16": 2})
    # Colony 2: calm, cur_mks=700k <= (docked 4 + inbound 0) * 250k = 1.0M, peak 5.0M -> target 20, q1=16 -> P2!
    col_calm_covered = _planet(
        2, "02:379:04", "CalmCovered", resources=Resources(0, 500_000, 150_000, 50_000), ships={"s3": 4}
    )
    # Colony 3: calm, cur_mks=800k <= (docked 0 + inbound 4) * 250k = 1.0M, peak 5.0M -> target 20, q1=16 -> P2!
    col_inbound_cov = _planet(
        3, "02:380:06", "InboundCovered", resources=Resources(0, 600_000, 150_000, 50_000), ships={"s3": 0}
    )
    # Colony 4: calm, cur_mks=1.5M > (docked 4 + inbound 0) * 250k = 1.0M, peak 5.0M -> P1!
    col_over_cap = _planet(
        4, "02:381:05", "OverCap", resources=Resources(0, 1_000_000, 400_000, 100_000), ships={"s3": 4}
    )
    # Colony 5: covered by docked (4 s3 -> 1.0M >= 500k) BUT under hostile non-attack alert -> P1!
    col_alerted = _planet(
        5, "02:382:04", "UnderAlert", resources=Resources(0, 300_000, 150_000, 50_000), ships={"s3": 4}
    )

    q_inbound = QueueJob(
        "fleet",
        "Station -> [02:380:06] InboundCovered Planet",
        detail="Outbound · 4 Transmitter",
        origin_coords="02:380:12",
        remaining_seconds=600.0,
    )
    spy_alert = FleetAlert(
        mission="SPY",
        hostile=True,
        summary="Enemy Espionage -> [02:382:04]",
        target_coords="02:382:04",
        target_name="UnderAlert",
        remaining_seconds=120.0,
        arrival_ts=NOW + 120.0,
        source="fadata",
    )
    rs = {COLONY_PEAK_MKS_24H_META_KEY: {"2": 5_000_000, "3": 5_000_000, "4": 5_000_000, "5": 5_000_000}}
    st = _state(
        hub,
        col_calm_covered,
        col_inbound_cov,
        col_over_cap,
        col_alerted,
        queues=(q_inbound,),
        alerts=(spy_alert,),
        rs=rs,
    )
    cfg = StrategyConfig(allow_transport=True, allow_multi_planet=True, max_planets=5)

    acts = plan_colony_escape_station_actions(st, cfg, now_ts=NOW)
    by_tgt = {a.target_id: a for a in acts}
    assert set(by_tgt) == {2, 3, 4, 5}
    assert by_tgt[2].priority == "P2" and not is_p1_colony_escape_reserve_station(by_tgt[2])
    assert by_tgt[3].priority == "P2" and not is_p1_colony_escape_reserve_station(by_tgt[3])
    assert by_tgt[4].priority == "P1" and is_p1_colony_escape_reserve_station(by_tgt[4])
    assert by_tgt[5].priority == "P1" and is_p1_colony_escape_reserve_station(by_tgt[5])
    assert action_value_tier(by_tgt[2]) == 4
    assert action_value_tier(by_tgt[3]) == 4
    assert action_value_tier(by_tgt[4]) == 1
    assert action_value_tier(by_tgt[5]) == 1


def test_blast_furnace_on_before_standing_save_then_value_per_browser_second() -> None:
    st = _state(_planet(1, "02:380:12", "Hub", b8=12, b9=13))
    bf_on_p2 = PlannedAction(
        priority="P2",
        kind="THROTTLE_BUILDING",
        planet_id=2,
        planet_coords="02:379:04",
        target_id=2,
        target_level=100,
        target_name="Blast furnace 100%",
        reason="AI-Planner surplus: smelt Pig iron into Metal",
        executable_now=True,
    )
    bf_off_p2 = PlannedAction(
        priority="P2",
        kind="THROTTLE_BUILDING",
        planet_id=3,
        planet_coords="02:380:06",
        target_id=2,
        target_level=0,
        target_name="Blast furnace 0%",
        reason="AI-Planner: excess Metal",
        executable_now=True,
    )
    standing_save = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=2,
        target_name="Save -> 02:379:05",
        reason=f"{STANDING_SAVE_MARKER} Keep starbases safe in orbit",
        executable_now=True,
    )
    # Value/browser-s ordering across RECYCLE (5.0p=15s), TRANSPORT (3.5p=10.5s), ATTACK (3.0p=9.0s), STATION (0 value):
    # rec_high: 2.7M / 3600 / 15s = 50.0 res/s per browser-s
    rec_high = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=4,
        planet_coords="02:381:05",
        target_id=11,
        target_level=100,
        target_name="Rubble -> 02:021:03",
        reason="Harvest ~2,700,000 rubble at 02:021:03 (1h 0m RT · 2,700,000 res/h)",
        executable_now=True,
    )
    # convoy_mid: 1.512M / 3600 / 10.5s = 40.0 res/s per browser-s
    convoy_mid = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=5,
        planet_coords="02:382:04",
        target_id=1,
        target_name="Transport -> 02:380:12 (Hub)",
        cost=Resources(0, 1_000_000, 512_000, 0),
        reason="Hub convoy: 1.51M from [02:382:04] [10x s3] (1h 0m RT · 1,512,000 res/h)",
        executable_now=True,
    )
    # raid_fast: 972k / 3600 / 9.0s = 30.0 res/s per browser-s -> beats slower-to-click rec_mid (24.0)!
    raid_fast = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=6,
        planet_coords="02:383:04",
        target_name="Spacia [02:100:05]",
        reason="Raid Spacia (~972k, 1h 0m RT · 972,000 res/h)",
        executable_now=True,
    )
    # rec_mid: 1.296M / 3600 / 15s = 24.0 res/s per browser-s
    rec_mid = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=7,
        planet_coords="02:384:04",
        target_id=11,
        target_level=50,
        target_name="Rubble -> 02:030:08",
        reason="Harvest ~1,296,000 rubble at 02:030:08 (1h 0m RT · 1,296,000 res/h)",
        executable_now=True,
    )
    calm_station_p2 = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=2,
        target_name="Station -> 02:379:04 10x s3",
        reason=f"{COLONY_ESCAPE_RESERVE_TAG} Station 10x s3 -> [02:379:04] (CalmCovered; deficit 10/20, 20m one-way)",
        executable_now=True,
    )

    assert is_blast_furnace_on_throttle(bf_on_p2) is True
    assert is_blast_furnace_on_throttle(bf_off_p2) is False
    assert value_per_browser_second(2_700_000.0, "RECYCLE", state=st) > value_per_browser_second(
        1_512_000.0, "TRANSPORT", state=st
    )
    assert value_per_browser_second(972_000.0, "ATTACK", state=st) > value_per_browser_second(
        1_296_000.0, "RECYCLE", state=st
    )
    assert p2_value_sort_key(convoy_mid, state=st) is not None

    backlog = [calm_station_p2, bf_off_p2, rec_mid, raid_fast, standing_save, convoy_mid, rec_high, bf_on_p2]
    picked: list[PlannedAction] = []
    attempted: set[tuple[str, int, int | None, int | None, str]] = set()
    while (nxt := pick_next_ready_action(backlog, attempted, set(), is_ai_planner=True, state=st)) is not None:
        picked.append(nxt)
        attempted.add(action_dedup_key(nxt))

    assert picked == [bf_on_p2, standing_save, rec_high, convoy_mid, raid_fast, rec_mid, bf_off_p2, calm_station_p2]
    st_with_floor = _state(
        _planet(1, "02:380:12", "Hub", b8=12, b9=13),
        rs={"slot_yardstick_history": {"empire": {"r_hi": 200_000.0, "h_hi": 1.0}}},
    )
    assert sorted(
        [rec_mid, raid_fast, convoy_mid, rec_high], key=lambda a: fleet_action_sort_key(a, state=st_with_floor)
    ) == [
        rec_high,
        convoy_mid,
        raid_fast,
        rec_mid,
    ]
    assert sorted(
        [rec_mid, raid_fast, convoy_mid, rec_high], key=lambda a: plan_band_sort_key(a, state=st_with_floor)
    ) == [
        rec_high,
        convoy_mid,
        raid_fast,
        rec_mid,
    ]


def test_morning_ready_backlog_replay_before_vs_after_20min() -> None:
    """Replay the morning 52-action ready list (10 stations, 12 harvests, 12 transports, 13 throttles, 5 raids)."""
    st = _state(_planet(1, "02:380:12", "Hub", b8=12, b9=13))

    # 10 colony escape-reserve STATIONs: 9 calm & covered (drop P1->P2), 1 urgent over-cap (stays P1).
    stations_before = [
        PlannedAction(
            priority="P1",
            kind="STATION",
            planet_id=1,
            planet_coords="02:380:12",
            target_id=10 + i,
            target_name=f"Station -> 02:{370 + i}:04 {5 + i}x s3",
            reason=f"{COLONY_ESCAPE_RESERVE_TAG} Station {5 + i}x s3 -> [02:{370 + i}:04] (Col{i}; deficit {5 + i}/25, 25m one-way)",
            executable_now=True,
        )
        for i in range(10)
    ]
    stations_after = [
        PlannedAction(
            priority="P1" if i == 0 else "P2",
            kind=a.kind,
            planet_id=a.planet_id,
            planet_coords=a.planet_coords,
            target_id=a.target_id,
            target_name=a.target_name,
            reason=a.reason,
            executable_now=True,
        )
        for i, a in enumerate(stations_before)
    ]

    # 12 high-value harvests (RECYCLE): 2.3M–3.5M rubble each, ~1.2M–3.2M res/h.
    harvests = [
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=10 + (i % 6),
            planet_coords=f"02:{370 + (i % 6)}:04",
            target_id=11,
            target_level=95 + i * 4,
            target_name=f"Rubble -> 02:02{i}:03",
            reason=f"Harvest ~{2_300_000 + i * 110_000:,} rubble at 02:02{i}:03 with {95 + i * 4} Recycler(s) (1h 15m RT · {1_550_000 + i * 145_000:,} res/h)",
            executable_now=True,
        )
        for i in range(12)
    ]

    # 12 transports: 2 urgent P1 hub transfers + 10 P2 Hub convoys (400k–1.8M res/h).
    transports = [
        PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=1,
            planet_coords="02:380:12",
            target_id=10 + i,
            target_name=f"Transport -> 02:37{i}:04",
            cost=Resources(0, 800_000, 200_000, 0),
            reason=f"Supply urgent P1 Mine lv30 ({i + 1})",
            executable_now=True,
        )
        for i in range(2)
    ] + [
        PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=10 + i,
            planet_coords=f"02:{370 + i}:04",
            target_id=1,
            target_name="Transport -> 02:380:12 (Hub)",
            cost=Resources(0, 450_000 + i * 120_000, 150_000, 0),
            reason=f"Hub convoy: 600k from [02:{370 + i}:04] [10x s3] (1h 10m RT · {420_000 + i * 150_000:,} res/h)",
            executable_now=True,
        )
        for i in range(10)
    ]

    # 13 throttles (THROTTLE_BUILDING b2): 7 switching ON (100%, P2 surplus/healthy) + 6 switching OFF (0%, non-emerg).
    throttles = [
        PlannedAction(
            priority="P2",
            kind="THROTTLE_BUILDING",
            planet_id=10 + i,
            planet_coords=f"02:{370 + i}:04",
            target_id=2,
            target_level=100,
            target_name="Blast furnace 100%",
            reason="AI-Planner surplus: marginal Pig iron saturated; smelt Pig iron into Metal",
            executable_now=True,
        )
        for i in range(7)
    ] + [
        PlannedAction(
            priority="P2",
            kind="THROTTLE_BUILDING",
            planet_id=20 + i,
            planet_coords=f"02:{380 + i}:06",
            target_id=2,
            target_level=0,
            target_name="Blast furnace 0%",
            reason="AI-Planner: excess Metal reserve",
            executable_now=True,
        )
        for i in range(6)
    ]

    # 5 raids (ATTACK): 150k–620k res/h.
    raids = [
        PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=10 + i,
            planet_coords=f"02:{370 + i}:04",
            target_name=f"02:21{i}:05 (Spacia)",
            reason=f"Raid Spacia (~{250_000 + i * 150_000:,}, 1h 30m RT · {180_000 + i * 110_000:,} res/h)",
            executable_now=True,
        )
        for i in range(5)
    ]

    standing_save = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=10,
        target_name="Save -> 02:379:05",
        reason=f"{STANDING_SAVE_MARKER} Keep 97x s16 safe in orbit",
        executable_now=True,
    )

    before_backlog = [*stations_before, *raids, *throttles, *transports, *harvests, standing_save]
    after_backlog = [*stations_after, *raids, *throttles, *transports, *harvests, standing_save]
    assert len(before_backlog) == 10 + 12 + 12 + 13 + 5 + 1

    # Calibrated live-pace browser cost per action (~63s–105s incl. nav pacing) matching live action_history intervals.
    def _live_pace_s(act: PlannedAction) -> float:
        return estimated_dispatch_browser_seconds(act.kind, state=st) * 7.0

    def _simulate_20min(ordered: list[PlannedAction]) -> tuple[list[PlannedAction], float, int]:
        elapsed = 0.0
        launched: list[PlannedAction] = []
        for act in ordered:
            cost_s = _live_pace_s(act)
            if elapsed + cost_s > 1_200.0:
                break
            elapsed += cost_s
            launched.append(act)
        rph_sum = sum(priced_action_rph(a, state=st) for a in launched)
        harvest_cnt = sum(1 for a in launched if a.kind == "RECYCLE")
        return launched, rph_sum, harvest_cnt

    before_order = sorted(before_backlog, key=_legacy_pre_catch_up_rank_key)
    after_order: list[PlannedAction] = []
    attempted: set[tuple[str, int, int | None, int | None, str]] = set()
    while (nxt := pick_next_ready_action(after_backlog, attempted, set(), is_ai_planner=True, state=st)) is not None:
        after_order.append(nxt)
        attempted.add(action_dedup_key(nxt))

    assert [a.kind for a in after_order[:8]] == ["THROTTLE_BUILDING"] * 7 + ["ESCAPE_FLIGHT"]
    assert all(is_blast_furnace_on_throttle(a) for a in after_order[:7])

    before_20m, before_rph, before_harvests = _simulate_20min(before_order)
    after_20m, after_rph, after_harvests = _simulate_20min(after_order)

    # Before: 10 unconditional P1 reserve stations + 1 save + 2 P1 transports + 4 small raids starve harvests & furnace ON!
    assert before_harvests == 0
    assert sum(1 for a in before_20m if a.kind == "STATION") == 10
    assert not any(is_blast_furnace_on_throttle(a) for a in before_20m)

    # After: all 7 furnace-ON resumes + standing save + 1 urgent station + top harvests fit inside first 20 min!
    assert sum(1 for a in after_20m if is_blast_furnace_on_throttle(a)) == 7
    assert any(a.kind == "ESCAPE_FLIGHT" for a in after_20m)
    assert after_harvests >= 3
    assert after_rph > before_rph * 3.0
    assert after_order.index(stations_after[0]) < after_order.index(stations_after[1])
    print(
        f"CATCH_UP_20M_REPLAY: before_n={len(before_20m)} before_harvests={before_harvests} "
        f"before_stations={sum(1 for a in before_20m if a.kind == 'STATION')} before_rph={round(before_rph):,} | "
        f"after_n={len(after_20m)} after_harvests={after_harvests} "
        f"after_furnace_on={sum(1 for a in after_20m if is_blast_furnace_on_throttle(a))} "
        f"after_rph={round(after_rph):,}"
    )
