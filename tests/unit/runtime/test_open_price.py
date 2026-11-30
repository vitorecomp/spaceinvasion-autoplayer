"""Unit, PostgreSQL query, planner, bridge preflight, and 89-open replay tests for dynamic `open_price`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.core.open_price import (
    OPEN_PRICE_HOLD_PREFIX,
    compute_open_price_economics,
    default_open_price_economics,
    evaluate_action_open_price,
    evaluate_value_against_open_price,
    fleet_open_price_res,
    is_open_price_active,
    is_open_price_exempt,
)
from backend.core.settings import SettingsValidationError, validate_config_patch
from backend.db.models import (
    ActionHistory,
    BattleReport,
    HourlyProductionHistory,
    MetaEntry,
    RuntimeEvent,
)
from backend.db.queries import query_open_price_economics, query_raid_stats_detailed
from backend.planner.heuristics import (
    plan_actions,
    plan_fleet_and_attack_actions,
    plan_interplanet_stationing,
    plan_interplanet_transports,
)
from backend.runtime.bridge import GameApiBridge, automation_caller_scope
from backend.runtime.commander import action_to_command_payload
from backend.session.executor import ActionExecutor, ExecutionResult

LIVE_WEIGHTS: dict[str, float] = {
    "pig_iron": 0.572865,
    "metal": 0.87369,
    "kryptonite": 1.0,
    "spice": 0.029654,
}

# Anonymized replay of all 89 executed=1 fleet opens from 2026-11-28 23:00:00Z .. 2026-11-29 02:16:00Z.
# Tuple schema: (ts, kind, tag, cargo_4, debris_4, raw_debris, spy_wtd_value, expected_open_price_status)
_LAST_NIGHT_89_OPENS: tuple[tuple[float, str, str, tuple[int, ...], tuple[int, ...], int, float, str], ...] = (
    (1795906906.2, "ESCAPE_FLIGHT", "other", (), (), 0, 0.0, "exempt"),
    (1795907027.9, "TRANSPORT", "hub_lender", (513494, 0, 0, 0), (), 0, 294162.7, "kept"),
    (1795907087.9, "TRANSPORT", "hub_lender", (30593, 0, 0, 0), (), 0, 17525.7, "held_open_price"),
    (1795907195.1, "TRANSPORT", "plan_transport", (0, 0, 582000, 0), (), 0, 582000.0, "kept"),
    (1795907438.7, "RECYCLE", "other", (), (817682, 577700, 906070, 807733), 500000, 306056.8, "kept"),
    (1795907605.1, "RECYCLE", "other", (), (767191, 729957, 783622, 767212), 50000, 30899.6, "held_open_price"),
    (1795907841.3, "TRANSPORT", "loan", (1214086, 0, 335914, 0), (), 0, 1031421.4, "kept"),
    (1795907993.8, "RECYCLE", "other", (), (889704, 848581, 813818, 973064), 500000, 296971.8, "kept"),
    (1795908069.0, "TRANSPORT", "plan_transport", (66000, 0, 0, 0), (), 0, 37809.1, "held_open_price"),
    (1795908150.3, "TRANSPORT", "hub_convoy", (0, 49782, 352044, 0), (), 0, 395538.0, "kept"),
    (1795908289.1, "TRANSPORT", "hub_convoy", (0, 1437936, 235314, 0), (), 0, 1491624.3, "kept"),
    (1795908360.4, "TRANSPORT", "plan_transport", (0, 0, 2025000, 0), (), 0, 2025000.0, "kept"),
    (1795908452.5, "RECYCLE", "other", (), (522711, 835393, 871121, 938296), 50000, 30438.0, "held_open_price"),
    (1795908518.4, "TRANSPORT", "plan_transport", (2005000, 0, 0, 0), (), 0, 1148594.3, "kept"),
    (1795908589.6, "RECYCLE", "other", (), (701193, 721899, 858725, 525969), 500000, 339542.8, "kept"),
    (1795908681.0, "TRANSPORT", "hub_convoy", (0, 389732, 95268, 0), (), 0, 435773.0, "kept"),
    (1795908915.8, "ESCAPE_FLIGHT", "", (), (), 0, 0.0, "exempt"),
    (1795909005.7, "TRANSPORT", "hub_lender", (426492, 0, 18641, 0), (), 0, 262963.3, "kept"),
    (1795909070.2, "TRANSPORT", "plan_transport", (0, 1489920, 0, 0), (), 0, 1301728.2, "kept"),
    (1795909143.4, "RECALL_FLEET", "other", (), (), 0, 0.0, "exempt"),
    (1795909220.8, "RECYCLE", "other", (), (760103, 958581, 798224, 825208), 37613, 23584.8, "held_open_price"),
    (1795909286.8, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795909376.1, "TRANSPORT", "plan_transport", (0, 0, 174000, 0), (), 0, 174000.0, "kept"),
    (1795909686.8, "RECYCLE", "other", (), (660527, 758292, 870138, 896507), 500000, 304135.9, "kept"),
    (1795909760.2, "RECYCLE", "other", (), (758726, 820793, 689050, 727395), 500000, 310815.9, "kept"),
    (1795910195.1, "TRANSPORT", "plan_transport", (0, 0, 960898, 0), (), 0, 960898.0, "kept"),
    (1795910299.8, "TRANSPORT", "plan_transport", (406053, 778, 943, 4476), (), 0, 234369.0, "kept"),
    (1795910375.5, "TRANSPORT", "plan_transport", (6481, 0, 558519, 0), (), 0, 562231.7, "kept"),
    (1795910434.4, "ESCAPE_FLIGHT", "other", (), (), 0, 0.0, "exempt"),
    (1795910514.1, "TRANSPORT", "plan_transport", (44369, 0, 855631, 0), (), 0, 881048.4, "kept"),
    (1795911046.9, "SPY", "other", (), (), 0, 1338247.4, "kept"),
    (1795911108.7, "TRANSPORT", "hub_lender", (764882, 0, 0, 0), (), 0, 438174.1, "kept"),
    (1795911221.7, "TRANSPORT", "plan_transport", (0, 0, 582000, 0), (), 0, 582000.0, "kept"),
    (1795911680.4, "RECYCLE", "other", (), (623441, 586207, 639872, 623462), 1400000, 864842.2, "kept"),
    (1795911749.4, "TRANSPORT", "hub_convoy", (0, 556387, 0, 0), (), 0, 486109.8, "kept"),
    (1795911857.0, "TRANSPORT", "plan_transport", (240000, 0, 0, 0), (), 0, 137487.6, "kept"),
    (1795911914.7, "SPY", "other", (), (), 0, 1574172.4, "kept"),
    (1795912078.1, "TRANSPORT", "plan_transport", (329111, 0, 0, 0), (), 0, 188536.2, "kept"),
    (1795912146.7, "TRANSPORT", "plan_transport", (0, 0, 536000, 0), (), 0, 536000.0, "kept"),
    (1795912246.6, "TRANSPORT", "loan", (0, 0, 775000, 0), (), 0, 775000.0, "kept"),
    (1795912401.6, "TRANSPORT", "hub_convoy", (0, 727500, 0, 0), (), 0, 635609.5, "kept"),
    (1795912472.0, "TRANSPORT", "hub_convoy", (0, 582000, 0, 0), (), 0, 508487.6, "kept"),
    (1795912566.1, "RECYCLE", "other", (), (901001, 819113, 502264, 744341), 500000, 295973.3, "kept"),
    (1795912645.8, "RECYCLE", "other", (), (640518, 979574, 603602, 781283), 500000, 307746.9, "kept"),
    (1795912720.3, "ESCAPE_FLIGHT", "", (), (), 0, 0.0, "exempt"),
    (1795912983.4, "RECALL_FLEET", "other", (), (), 0, 0.0, "exempt"),
    (1795913057.9, "TRANSPORT", "plan_transport", (1532788, 252896, 0, 337646), (), 0, 1109045.9, "kept"),
    (1795913155.7, "TRANSPORT", "loan", (1825000, 0, 0, 0), (), 0, 1045478.6, "kept"),
    (1795913238.5, "TRANSPORT", "plan_transport", (331361, 0, 617639, 0), (), 0, 807464.1, "kept"),
    (1795913331.7, "TRANSPORT", "plan_transport", (724424, 0, 318326, 0), (), 0, 733323.2, "kept"),
    (1795913456.6, "SPY", "other", (), (), 0, 1338247.4, "kept"),
    (1795913558.3, "TRANSPORT", "hub_lender", (851646, 0, 0, 0), (), 0, 487878.2, "kept"),
    (1795913682.1, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795913915.0, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795914004.0, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795914075.8, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795914199.8, "TRANSPORT", "hub_convoy", (0, 485000, 0, 0), (), 0, 423739.6, "kept"),
    (1795914269.4, "TRANSPORT", "hub_convoy", (0, 148418, 254083, 0), (), 0, 383754.3, "kept"),
    (1795914371.9, "RECYCLE", "other", (), (683714, 511346, 734173, 973504), 1902737, 1049762.9, "kept"),
    (1795914440.9, "RECYCLE", "other", (), (), 500000, 361638.8, "kept"),
    (1795914598.9, "TRANSPORT", "plan_transport", (293071, 0, 0, 0), (), 0, 167890.1, "kept"),
    (1795914747.6, "STATION", "escape_reserve", (), (), 0, 0.0, "exempt"),
    (1795914806.6, "SPY", "other", (), (), 0, 901479.9, "kept"),
    (1795914881.0, "RECYCLE", "other", (), (766618, 817840, 864233, 586838), 500000, 335253.3, "kept"),
    (1795914991.2, "RECYCLE", "other", (), (855442, 736414, 775390, 514121), 500000, 333884.2, "kept"),
    (1795915055.6, "TRANSPORT", "plan_transport", (990000, 0, 0, 0), (), 0, 567136.3, "kept"),
    (1795915443.3, "TRANSPORT", "plan_transport", (410246, 0, 79754, 0), (), 0, 314769.6, "kept"),
    (1795915706.3, "SPY", "other", (), (), 0, 901479.9, "kept"),
    (1795915797.5, "RECYCLE", "other", (), (553469, 950460, 955809, 792115), 1675000, 1095479.3, "kept"),
    (1795915929.6, "TRANSPORT", "plan_transport", (0, 0, 1050000, 0), (), 0, 1050000.0, "kept"),
    (1795916133.9, "TRANSPORT", "hub_lender", (1097856, 0, 0, 0), (), 0, 628923.3, "kept"),
    (1795916301.4, "STATION", "manual_queue", (), (), 0, 0.0, "exempt"),
    (1795916373.1, "ESCAPE_FLIGHT", "other", (), (), 0, 0.0, "exempt"),
    (1795916543.1, "RECYCLE", "other", (), (640518, 979574, 603602, 781283), 2525000, 1554121.7, "kept"),
    (1795916671.9, "RECALL_FLEET", "other", (), (), 0, 0.0, "exempt"),
    (1795916740.6, "TRANSPORT", "plan_transport", (1536000, 0, 0, 0), (), 0, 879920.6, "kept"),
    (1795916846.4, "TRANSPORT", "loan", (726737, 0, 844263, 0), (), 0, 1260585.2, "kept"),
    (1795916945.7, "TRANSPORT", "hub_convoy", (0, 106250, 360540, 0), (), 0, 453369.6, "kept"),
    (1795917061.8, "TRANSPORT", "plan_transport", (181775, 0, 253755, 0), (), 0, 357887.5, "kept"),
    (1795917257.6, "TRANSPORT", "plan_transport", (1350000, 0, 0, 0), (), 0, 773367.8, "kept"),
    (1795917338.3, "TRANSPORT", "plan_transport", (525866, 0, 789134, 0), (), 0, 1090384.2, "kept"),
    (1795917460.8, "STATION", "escape_reserve", (), (), 0, 0.0, "exempt"),
    (1795917534.3, "STATION", "escape_reserve", (), (), 0, 0.0, "exempt"),
    (1795917745.2, "SPY", "other", (), (), 0, 901479.9, "kept"),
    (1795917862.5, "TRANSPORT", "hub_convoy", (0, 448053, 36947, 0), (), 0, 428406.4, "kept"),
    (1795917931.4, "SPY", "other", (), (), 0, 1338247.4, "kept"),
    (1795918212.2, "TRANSPORT", "hub_convoy", (0, 970000, 0, 0), (), 0, 847479.3, "kept"),
    (1795918356.3, "SPY", "other", (), (), 0, 1015954.6, "kept"),
    (1795918437.5, "RECYCLE", "other", (), (971417, 898911, 965339, 862570), 25629, 16166.3, "held_open_price"),
)


def _live_open_price_econ() -> dict[str, object]:
    return {
        "using_default_open_price": False,
        "lookback_days": 14,
        "lull_window_utc": "23:00-06:00",
        "gates_used": 16,
        "open_checks_included": 1,
        "open_check_elapsed_hours": 10.05,
        "day_stop_hours": 0.598,
        "night_stop_hours": 3.441,
        "day_stop_samples": 9,
        "night_stop_samples": 7,
        "stop_hour_rate_wtd": 4918507.9,
        "stop_hour_rate_raw": 5835287.85,
        "rate_source": "starbase_orders",
        "starbase_orders": 97,
        "normal_running_hours": 91.427,
        "weights": dict(LIVE_WEIGHTS),
        "opens": {"day_ordinary": 1375, "day_spy": 260, "night_ordinary": 574, "night_spy": 102},
        "fleet_gates": {"day_ordinary": 2, "day_spy": 1, "night_ordinary": 2, "night_spy": 3},
        "hazard": {"day_ordinary": 0.00145, "day_spy": 0.004, "night_ordinary": 0.00348, "night_spy": 0.02941},
        "open_price_wtd": {"day_ordinary": 4265, "day_spy": 11765, "night_ordinary": 58898, "night_spy": 497752},
        "avg_battle_loot_wtd": 1299810.41,
        "avg_battle_loot_raw": 1846619.45,
        "spy_conversion": {"unspied": 0.3071, "respy": 0.4129},
    }


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_multi_planet": True,
        "allow_transport": True,
        "allow_raids": True,
        "allow_galaxy_scan": True,
        "allow_colonize": False,
        "allow_shipyard": False,
        "allow_research": False,
        "allow_pvp_in_az": False,
        "reserved_spy_slots": 1,
        "colony_escape_reserved_slots": 0,
        "starbase_program_enabled": False,
        "hub_convoy_enabled": True,
        "hub_lender_enabled": True,
        "harvest_floor_raid_share": 0.0,
        "harvest_floor_r_hi_share": 0.0,
        "flight_page_cost_enabled": False,
        "operator_quiet_hours_utc": "",
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Colony",
    ships: dict[str, int] | None = None,
    res: Resources = Resources(500_000, 500_000, 500_000, 500_000),
    storage: Resources = Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    b1: int = 20,
    b7: int = 8,
    b8: int = 8,
    b9: int = 8,
    b10: int = 10,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=res,
        storage=storage,
        energy=EnergyBalance(10_000, 2_000),
        buildings={"b1": b1, "b2": 18, "b3": 16, "b4": 15, "b5": 15, "b7": b7, "b8": b8, "b9": b9, "b10": b10},
        ships=ships or {},
    )


class _SpyBlockingClient:
    """Fake browser client recording page opens so preflight aborts prove zero page views."""

    driver = None

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.current_url: str = "https://example.invalid/game/index.php"

    def __enter__(self) -> _SpyBlockingClient:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def ensure_in_game(self, *args: object, **kwargs: object) -> None:
        return None

    def open_galaxy(self, *args: object, **kwargs: object) -> str:
        self.calls.append(f"open_galaxy:{args}")
        return ""

    def open_fleet(self, *args: object, **kwargs: object) -> str:
        self.calls.append(f"open_fleet:{args}")
        return ""

    def open_overview(self, *args: object, **kwargs: object) -> str:
        self.calls.append("open_overview")
        return ""

    def execute_fleet(self, *args: object, **kwargs: object) -> bool:
        self.calls.append(f"execute_fleet:{args}")
        return True


class _AllowOrBlockClient(_SpyBlockingClient):
    """Test client supporting post-execution snapshot refresh and optional live galaxy fixtures."""

    def __init__(self, state: GameState, *, galaxy_html_by_sys: Mapping[tuple[int, int], str] | None = None) -> None:
        super().__init__()
        self._state = state
        self._galaxy_html_by_sys = dict(galaxy_html_by_sys or {})

    def open_galaxy(self, *args: object, **kwargs: object) -> str:
        self.calls.append(f"open_galaxy:{args}")
        gal = kwargs.get("galaxy", args[0] if len(args) > 0 else 0)
        sys_n = kwargs.get("system", args[1] if len(args) > 1 else 0)
        return self._galaxy_html_by_sys.get((int(gal), int(sys_n)), "")

    def read_full_snapshot(self, *args: object, **kwargs: object) -> GameState:
        return self._state


def test_query_open_price_economics_pg_with_open_check_and_starbase_rate(pg_dsn: str) -> None:
    """Verify PostgreSQL query includes open checks at elapsed time & normal-hour s16 rate."""
    eng = create_engine(pg_dsn.replace("postgresql://", "postgresql+psycopg://"))
    t_now = datetime(2026, 11, 29, 12, 18, 41, tzinfo=timezone.utc).timestamp()
    t_sb0 = t_now - 103.427 * 3600.0
    t_open_16 = datetime(2026, 11, 29, 2, 15, 41, tzinfo=timezone.utc).timestamp()  # 10.05h open elapsed

    with Session(eng) as s:
        s.add(MetaEntry(key="value_plan_state", value=json.dumps({"prices": LIVE_WEIGHTS}), updated_ts=t_now))
        # Seed closed checks: 4 day (0.60h mean) + 2 night (1.5h each) plus open #16 (10.05h night!).
        day_base = datetime(2026, 11, 25, 14, 0, 0, tzinfo=timezone.utc)
        for i in range(4):
            det = (day_base + timedelta(days=i)).timestamp()
            s.add(
                RuntimeEvent(
                    ts=det,
                    kind="gate_detected",
                    source="test",
                    message="gate",
                    details_json=json.dumps(
                        {"requested_page": "internalFleet", "command_kind": "ATTACK" if i < 2 else "SPY"}
                    ),
                )
            )
            s.add(RuntimeEvent(ts=det + 0.60 * 3600.0, kind="gate_cleared", source="test", message="clr"))
        ngt_base = datetime(2026, 11, 26, 1, 0, 0, tzinfo=timezone.utc)
        for i in range(2):
            det = (ngt_base + timedelta(days=i)).timestamp()
            s.add(
                RuntimeEvent(
                    ts=det,
                    kind="gate_detected",
                    source="test",
                    message="gate",
                    details_json=json.dumps({"requested_page": "internalFleet", "command_kind": "SPY"}),
                )
            )
            s.add(RuntimeEvent(ts=det + 1.50 * 3600.0, kind="gate_cleared", source="test", message="clr"))
        # Gate #16 opened at 02:15:41 UTC and STILL OPEN at t_now (10.05h elapsed -> contributes to night_stop_hours!).
        s.add(
            RuntimeEvent(
                ts=t_open_16,
                kind="gate_detected",
                source="test",
                message="gate open",
                details_json=json.dumps({"requested_page": "internalFleet", "command_kind": "SPY"}),
            )
        )
        # Attributed fleet opens across day/night ordinary/spy buckets.
        base_day = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc).timestamp()
        base_ngt = datetime(2026, 11, 28, 1, 30, 0, tzinfo=timezone.utc).timestamp()
        for k in range(200):
            s.add(
                ActionHistory(
                    ts=base_day + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="TRANSPORT",
                    executed=1,
                    dry_run=0,
                    message="Done",
                )
            )
        for k in range(50):
            s.add(
                ActionHistory(
                    ts=base_day + 1500.0 + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="SPY",
                    executed=1,
                    dry_run=0,
                    target_name=f"02:100:{1 + (k % 15):02d}",
                    message="Done",
                )
            )
        for k in range(120):
            s.add(
                ActionHistory(
                    ts=base_ngt + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="RECYCLE",
                    executed=1,
                    dry_run=0,
                    message="Done",
                )
            )
        for k in range(40):
            s.add(
                ActionHistory(
                    ts=base_ngt + 1000.0 + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="SPY",
                    executed=1,
                    dry_run=0,
                    target_name=f"02:200:{1 + (k % 15):02d}",
                    message="Done",
                )
            )
        # Normal-hour starbase orders (90 * s16 since t_sb0).
        for k in range(90):
            s.add(
                ActionHistory(
                    ts=t_sb0 + k * 3600.0,
                    source="bot",
                    command="execute_next",
                    kind="BUILD_SHIP",
                    target_id=16,
                    target_name="Imperial starbase",
                    target_level=1,
                    executed=1,
                    dry_run=0,
                    message="Ordered 1x Imperial starbase on [02:380:12].",
                )
            )
        s.add(
            HourlyProductionHistory(
                minute_bucket=int(t_sb0 // 60),
                recorded_at=t_sb0,
                pig_iron_per_hour=1_000_000.0,
                metal_per_hour=1_000_000.0,
                kryptonite_per_hour=1_000_000.0,
                spice_per_hour=500_000.0,
            )
        )
        s.commit()

        econ = query_open_price_economics(s, now=t_now)
        detailed = query_raid_stats_detailed(s, now=t_now)

    assert detailed["open_price_economics"] == econ
    assert econ["using_default_open_price"] is False
    assert econ["gates_used"] == 7
    assert econ["open_checks_included"] == 1
    assert abs(float(econ["open_check_elapsed_hours"]) - 10.05) < 0.05  # type: ignore[arg-type]
    # Night checks: (1.5 + 1.5 + 10.05) / 3 = 4.35h mean!
    assert abs(float(econ["night_stop_hours"]) - 4.35) < 0.05  # type: ignore[arg-type]
    assert abs(float(econ["day_stop_hours"]) - 0.60) < 0.02  # type: ignore[arg-type]
    assert econ["rate_source"] == "starbase_orders"
    assert econ["starbase_orders"] == 90
    assert float(econ["stop_hour_rate_wtd"]) > 4_000_000.0  # type: ignore[arg-type]
    prices = econ["open_price_wtd"]
    assert isinstance(prices, dict)
    assert prices["night_spy"] > prices["night_ordinary"] > prices["day_ordinary"] > 0

    # Pre-starbase fallback: < 3 starbase orders falls back to weighted Battle+Recycle income per normal hour.
    pre_econ = compute_open_price_economics(
        gate_events=[
            (t_now - 20 * 3600, "gate_detected", "internalFleet", "SPY"),
            (t_now - 18 * 3600, "gate_cleared", "", ""),
            (t_now - 10 * 3600, "gate_detected", "internalFleet", "ATTACK"),
            (t_now - 9 * 3600, "gate_cleared", "", ""),
            (t_now - 4 * 3600, "gate_detected", "internalFleet", "RECYCLE"),
            (t_now - 3 * 3600, "gate_cleared", "", ""),
        ],
        fleet_opens=[(t_now - 12 * 3600, "ATTACK"), (t_now - 11 * 3600, "SPY")],
        starbase_orders=[],
        fleet_inflows=[(t_now - 16 * 3600, (0, 10_000_000, 10_000_000, 0))],
        weights=LIVE_WEIGHTS,
        now_ts=t_now,
    )
    assert pre_econ["rate_source"] == "fleet_income"
    assert pre_econ["using_default_open_price"] is False
    assert float(pre_econ["stop_hour_rate_wtd"]) > 0.0  # type: ignore[arg-type]

    # Cold-start: < 3 gates leaves open_price inactive.
    cold = default_open_price_economics()
    assert is_open_price_active({"open_price_economics": cold}) is False


def test_20_recycler_spice_only_held_vs_metal_kryptonite_launched() -> None:
    """20-Recycler harvest is judged by value_plan weights; mostly-Spice holds while M+K launches."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    rs = {"open_price_economics": _live_open_price_econ()}
    hub = _planet(101, "02:380:12", name="Hub", ships={"s11": 40})
    targets = (
        {
            "coords": "02:380:14",
            "owner": "RubbleA",
            "planet_name": "SpiceField",
            "has_debris": True,
            "debris_spice": 500_000,
        },
        {
            "coords": "02:380:15",
            "owner": "RubbleB",
            "planet_name": "RichField",
            "has_debris": True,
            "debris_metal": 250_000,
            "debris_kryptonite": 250_000,
        },
    )
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4},
        raid_targets=targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    recs = [
        a
        for a in plan_actions(st, config=_cfg(open_price_night_pricing=True), raid_stats=rs, now_ts=t_night)
        if a.kind == "RECYCLE"
    ]
    by_tgt = {a.target_name.split(" -> ")[1].split()[0]: a for a in recs}

    spice_act = by_tgt["02:380:14"]
    rich_act = by_tgt["02:380:15"]
    assert spice_act.executable_now is False
    assert OPEN_PRICE_HOLD_PREFIX in spice_act.reason
    assert "(night, raw 0.50M)" in spice_act.reason
    assert rich_act.executable_now is True
    assert OPEN_PRICE_HOLD_PREFIX not in rich_act.reason


def test_all_five_mission_paths_and_night_pad_preserved() -> None:
    """Verify open_price across SPY, ATTACK, RECYCLE, TRANSPORT, and STATION without breaking night-pad."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    t_day = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc).timestamp()
    rs = {
        "open_price_economics": _live_open_price_econ(),
        "recycle_median_rph_48h": 0.0,
    }

    # 1. ATTACK: 60k Spice target (~30k plunder = 0.001M wtd) holds at night; 200k Kryptonite (~100k wtd) launches.
    atk_planet = _planet(101, "02:380:12", ships={"s2": 20, "s3": 100})
    atk_targets = (
        {
            "coords": "02:380:14",
            "owner": "InactSpice",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 300,
            "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 60_000},
            "fleet": {},
            "defense": {},
        },
        {
            "coords": "02:380:15",
            "owner": "InactKrypt",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 300,
            "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 200_000, "spice": 0},
            "fleet": {},
            "defense": {},
        },
    )
    st_atk = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(atk_planet,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4},
        raid_targets=atk_targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    atks = {
        a.target_name.split()[0]: a
        for a in plan_actions(st_atk, config=_cfg(open_price_night_pricing=True), raid_stats=rs, now_ts=t_night)
        if a.kind == "ATTACK"
    }
    assert atks["02:380:14"].executable_now is False
    assert OPEN_PRICE_HOLD_PREFIX in atks["02:380:14"].reason
    assert atks["02:380:15"].executable_now is True

    # 2. SPY: stale small target (1M Metal -> 500k plunder * 0.413 = 180k wtd <= 498k) holds at night, launches in day!
    spy_planet = _planet(101, "02:380:12", ships={"s10": 10, "s2": 10, "s3": 50})
    spy_targets = (
        {
            "coords": "02:380:04",
            "owner": "StaleSmall",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 6 * 3600,
            "last_scanned_ts": t_night - 600,
            "resources": {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 0, "spice": 0},
            "fleet": {},
            "defense": {},
        },
        {
            "coords": "02:380:05",
            "owner": "StaleBig",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 6 * 3600,
            "last_scanned_ts": t_night - 600,
            "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 3_000_000, "spice": 0},
            "fleet": {},
            "defense": {},
        },
    )
    st_spy_n = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(spy_planet,),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=spy_targets,
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    spies_n = {
        a.target_name.split()[0]: a
        for a in plan_actions(st_spy_n, config=_cfg(open_price_night_pricing=True), raid_stats=rs, now_ts=t_night)
        if a.kind == "SPY"
    }
    assert spies_n["02:380:04"].executable_now is False
    assert OPEN_PRICE_HOLD_PREFIX in spies_n["02:380:04"].reason
    assert spies_n["02:380:05"].executable_now is True
    # In daytime (day_spy = 11,765 wtd): StaleSmall launches cleanly.
    st_spy_d = GameState(
        timestamp=t_day,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(spy_planet,),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=tuple(
            {**row, "last_spied_ts": t_day - 6 * 3600, "last_scanned_ts": t_day - 600} for row in spy_targets
        ),
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    spies_d = {
        a.target_name.split()[0]: a
        for a in plan_actions(st_spy_d, config=_cfg(open_price_night_pricing=True), raid_stats=rs, now_ts=t_day)
        if a.kind == "SPY"
    }
    assert spies_d["02:380:04"].executable_now is True

    # 3. TRANSPORT: 30k Pig iron (0.017M wtd <= 0.059M) holds at night; non-overflow night hub_convoy still respects night-pad (2).
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        b10=10,
        ships={"s1": 50, "s2": 50},
        res=Resources(1_000_000, 20_000_000, 20_000_000, 10_000_000),
    )
    col_need = _planet(
        102,
        "02:380:06",
        name="ColNeed",
        b1=1,
        b7=0,
        b8=0,
        b9=0,
        b10=5,
        res=Resources(0, 5_000_000, 5_000_000, 5_000_000),
    )
    col_conv = _planet(
        103,
        "02:380:07",
        name="ColConvoy",
        b1=25,
        b7=6,
        b8=6,
        b9=6,
        b10=8,
        ships={"s2": 40},
        res=Resources(5_000_000, 5_000_000, 5_000_000, 200_000),
    )
    st_tr = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub, col_need, col_conv),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 2},
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    trs = [
        a
        for a in plan_actions(
            st_tr,
            config=_cfg(
                allow_raids=False, allow_galaxy_scan=False, starbase_program_enabled=True, open_price_night_pricing=True
            ),
            raid_stats=rs,
            now_ts=t_night,
        )
        if a.kind == "TRANSPORT"
    ]
    conv_acts = [a for a in trs if a.planet_id == 103]
    assert conv_acts and conv_acts[0].executable_now is False
    # Rich M+K convoy must NOT be prematurely exempted from night-pad (2) hold.
    assert "night" in conv_acts[0].reason.lower()
    # Trickle Pig-iron Hub loan / regular transport also holds cleanly via plan_actions at night price.
    st_trickle = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=102,
        planets=(
            _planet(102, "02:380:06", name="ColNeed", b1=18, res=Resources(0, 5_000_000, 5_000_000, 5_000_000)),
            _planet(
                104,
                "02:380:09",
                name="SmallDonor",
                b1=20,
                ships={"s1": 5},
                res=Resources(30_000, 5_000_000, 5_000_000, 5_000_000),
            ),
        ),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    tr_trickle = [
        a
        for a in plan_actions(
            st_trickle,
            config=_cfg(allow_raids=False, allow_galaxy_scan=False, open_price_night_pricing=True),
            raid_stats=rs,
            now_ts=t_night,
        )
        if a.kind == "TRANSPORT"
    ]
    assert any(not a.executable_now and OPEN_PRICE_HOLD_PREFIX in a.reason for a in tr_trickle)

    # 4. STATION: non-exempt zero-yield shuttle holds while [Hub surplus] / [Colony escape reserve] stay exempt.
    st_ord = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name="Station -> 02:380:06 [1x s11]",
        reason="One-way deploy 1x s11 to Col",
        executable_now=True,
    )
    v_st = evaluate_action_open_price(st_tr, st_ord, now_ts=t_night, night_pricing=True)
    assert v_st.allowed is False and v_st.exempt is False


def test_open_price_exemptions_complete() -> None:
    """All #1330 exemptions bypass open_price even with zero cargo/resource value at night."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    rs = {"open_price_economics": _live_open_price_econ()}
    p1 = _planet(101, "02:380:12", ships={"s10": 5, "s11": 5, "s16": 2})
    alert = FleetAlert(
        mission="Attack", hostile=True, summary="Incoming", target_coords="02:380:12", remaining_seconds=1800.0
    )
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(p1,),
        fleet_alerts=(alert,),
        raid_stats=rs,
    )

    exempt_actions = (
        PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Escape",
            reason="P0 emergency escape",
        ),
        PlannedAction(
            priority="P0",
            kind="RECALL_FLEET",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Recall",
            reason="P0 feint auto-recall",
        ),
        PlannedAction(
            priority="P1",
            kind="ESCAPE_FLIGHT",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Save",
            reason="[Standing save] orbital save",
        ),
        PlannedAction(
            priority="P1",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Reserve",
            reason="[Colony escape reserve] 1x s11",
        ),
        PlannedAction(
            priority="P1",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Drain",
            reason="[Hub surplus] One-way deploy 5x s11",
        ),
        PlannedAction(
            priority="P1",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="Manual",
            reason="Move fleet",
            manual_queue_id=77,
        ),
        PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="02:380:14",
            reason="Hostile-alert planet exempt",
        ),
    )
    for act in exempt_actions:
        assert is_open_price_exempt(act, state=st, now_ts=t_night) is True
        assert evaluate_action_open_price(st, act, now_ts=t_night).allowed is True

    # Manual operator API commands & active tutorial also exempt.
    st_quiet = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(p1,),
        raid_stats=rs,
    )
    trickle = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Small",
        reason="Send",
        cost=Resources(pig_iron=10_000),
        executable_now=True,
    )
    assert (
        evaluate_action_open_price(st_quiet, trickle, cmd="execute_next", now_ts=t_night, night_pricing=True).allowed
        is False
    )
    assert (
        evaluate_action_open_price(st_quiet, trickle, cmd="transport", now_ts=t_night, night_pricing=True).allowed
        is True
    )

    st_tut = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(p1,),
        raid_stats=rs,
        tutorial=TutorialStatus(step=2, total_steps=11, can_complete=False, tasks=(TutorialTask(description="Raid"),)),
    )
    assert is_open_price_exempt(trickle, state=st_tut, now_ts=t_night) is True


def test_bridge_preflight_blocks_held_opens_before_internal_fleet(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preflight aborts low-value commander opens before any internalGalaxy / internalFleet browser open."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: t_night)
    p1 = _planet(101, "02:380:12", ships={"s1": 50, "s2": 20, "s10": 5, "s11": 25})
    rs = {"open_price_economics": _live_open_price_econ()}
    targets = (
        {
            "coords": "02:380:14",
            "owner": "SpiceRubble",
            "has_debris": True,
            "debris_spice": 500_000,
        },
        {
            "coords": "02:380:15",
            "owner": "SmallTarget",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 6 * 3600,
            "resources": {"pig_iron": 0, "metal": 100_000, "kryptonite": 0, "spice": 0},
        },
    )
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(p1,),
        raid_targets=targets,
        raid_stats=rs,
    )
    client = _SpyBlockingClient()
    cfg_path = tmp_path / "strategy.json"
    cfg_path.write_text(json.dumps({"open_price_night_pricing": True}), encoding="utf-8")
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        sessions_dir=tmp_path / "sessions",
    )
    try:
        actions = (
            PlannedAction(
                priority="P2",
                kind="RECYCLE",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=11,
                target_level=20,
                target_name="Rubble -> 02:380:14",
                reason="Harvest 02:380:14",
                executable_now=True,
            ),
            PlannedAction(
                priority="P2",
                kind="ATTACK",
                planet_id=101,
                planet_coords="02:380:12",
                target_name="02:380:15 (SmallTarget)",
                reason="Raid",
                executable_now=True,
            ),
            PlannedAction(
                priority="P1",
                kind="SPY",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=10,
                target_level=1,
                target_name="02:380:15 (SmallTarget)",
                reason="Spy",
                executable_now=True,
            ),
            PlannedAction(
                priority="P2",
                kind="TRANSPORT",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Transport -> 02:380:06",
                reason="Trickle",
                cost=Resources(pig_iron=30_000),
                executable_now=True,
            ),
            PlannedAction(
                priority="P2",
                kind="STATION",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Station -> 02:380:06 [1x s11]",
                reason="One-way deploy 1x s11",
                executable_now=True,
            ),
        )
        for act in actions:
            resp = bridge.execution.execute_and_summarize("execute_next", client, st, act, dry_run=False)
            assert resp.get("executed") is False
            assert "open price" in str(resp.get("message") or "").lower()
            assert client.calls == []
    finally:
        bridge.lifecycle.close()


def test_replay_last_night_89_executed_opens_fixture() -> None:
    """Replay all 89 executed=1 night opens (23:00Z..02:16Z) against recomputed table."""
    assert len(_LAST_NIGHT_89_OPENS) == 89
    rs = {"open_price_economics": _live_open_price_econ()}
    op_n_ord, win_ord, active_ord = fleet_open_price_res(rs, "TRANSPORT", now_ts=1795907027.9, night_pricing=True)
    op_n_spy, win_spy, active_spy = fleet_open_price_res(rs, "SPY", now_ts=1795911046.9, night_pricing=True)
    assert active_ord and win_ord == "night" and op_n_ord == 58_898
    assert active_spy and win_spy == "night" and op_n_spy == 497_752

    counts: dict[str, int] = {"kept": 0, "exempt": 0, "held_open_price": 0}
    held_details: list[tuple[str, float]] = []
    for ts, kind, tag, cargo, deb, raw_deb, wtd, expected in _LAST_NIGHT_89_OPENS:
        if kind in ("ESCAPE_FLIGHT", "RECALL_FLEET") or (
            kind == "STATION" and tag in ("escape_reserve", "manual_queue")
        ):
            status = "exempt"
        elif kind == "TRANSPORT":
            val = sum(
                float(cargo[i]) * LIVE_WEIGHTS[rk] for i, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice"))
            )
            verdict = evaluate_value_against_open_price(
                rs, kind="TRANSPORT", value_wtd=val, value_raw=float(sum(cargo)), now_ts=ts, night_pricing=True
            )
            status = "kept" if verdict.allowed else "held_open_price"
        elif kind == "RECYCLE":
            if deb and sum(deb) > 0:
                deb_wtd = sum(
                    float(deb[i]) * LIVE_WEIGHTS[rk]
                    for i, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice"))
                )
                val = min(1.0, float(raw_deb) / float(sum(deb))) * deb_wtd
            else:
                val = float(raw_deb) * 0.5 * (LIVE_WEIGHTS["pig_iron"] + LIVE_WEIGHTS["metal"])
            verdict = evaluate_value_against_open_price(
                rs, kind="RECYCLE", value_wtd=val, value_raw=float(raw_deb), now_ts=ts, night_pricing=True
            )
            status = "kept" if verdict.allowed else "held_open_price"
        else:
            verdict = evaluate_value_against_open_price(
                rs, kind=kind, value_wtd=wtd, value_raw=wtd, now_ts=ts, night_pricing=True
            )
            status = "kept" if verdict.allowed else "held_open_price"
        assert status == expected
        counts[status] += 1
        if status == "held_open_price":
            held_details.append((kind, wtd))

    assert counts == {"kept": 71, "exempt": 12, "held_open_price": 6}
    assert sum(1 for k, _ in held_details if k == "TRANSPORT") == 2
    assert sum(1 for k, _ in held_details if k == "RECYCLE") == 4


def test_execute_next_gate_command_kind_attributes_to_spy_via_action_history(pg_dsn: str) -> None:
    """Finding 1: live `command_kind="execute_next"` falls back to `ActionHistory` so SPY gates hit `*_spy`."""
    eng = create_engine(pg_dsn.replace("postgresql://", "postgresql+psycopg://"))
    t_now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    t_sb0 = t_now - 80 * 3600.0
    pure_econ = compute_open_price_economics(
        gate_events=[
            (t_now - 30 * 3600, "gate_detected", "internalFleet", "execute_next"),
            (t_now - 29 * 3600, "gate_cleared", "", ""),
            (t_now - 20 * 3600, "gate_detected", "internalFleet", "execute_next"),
            (t_now - 19 * 3600, "gate_cleared", "", ""),
            (t_now - 10 * 3600, "gate_detected", "internalFleet", "execute_next"),
            (t_now - 9 * 3600, "gate_cleared", "", ""),
        ],
        fleet_opens=[
            (t_now - 30 * 3600 - 45.0, "SPY"),
            (t_now - 20 * 3600 - 45.0, "SPY"),
            (t_now - 10 * 3600 - 45.0, "ATTACK"),
        ],
        starbase_orders=[(t_sb0 + k * 3600.0, 1) for k in range(30)],
        fleet_inflows=[],
        weights=LIVE_WEIGHTS,
        now_ts=t_now,
        min_activity_ts=t_sb0,
    )
    assert sum(pure_econ["fleet_gates"][k] for k in ("day_spy", "night_spy")) == 2  # type: ignore[index]
    assert sum(pure_econ["fleet_gates"][k] for k in ("day_ordinary", "night_ordinary")) == 1  # type: ignore[index]

    with Session(eng) as s:
        s.add(MetaEntry(key="value_plan_state", value=json.dumps({"prices": LIVE_WEIGHTS}), updated_ts=t_now))
        for i in range(4):
            det = (datetime(2026, 11, 25 + i, 1, 30, 0, tzinfo=timezone.utc)).timestamp()
            s.add(
                ActionHistory(
                    ts=det - 45.0,
                    source="bot",
                    command="execute_next",
                    kind="SPY",
                    executed=1,
                    dry_run=0,
                    target_name=f"02:100:{1 + i:02d}",
                    message="Done",
                )
            )
            s.add(
                RuntimeEvent(
                    ts=det,
                    kind="gate_detected",
                    source="test",
                    message="gate",
                    details_json=json.dumps({"requested_page": "internalFleet", "command_kind": "execute_next"}),
                )
            )
            s.add(RuntimeEvent(ts=det + 1.5 * 3600.0, kind="gate_cleared", source="test", message="clr"))
        base_day = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc).timestamp()
        base_ngt = datetime(2026, 11, 28, 1, 0, 0, tzinfo=timezone.utc).timestamp()
        for k in range(100):
            s.add(
                ActionHistory(
                    ts=base_day + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="TRANSPORT",
                    executed=1,
                    dry_run=0,
                    message="Done",
                )
            )
            s.add(
                ActionHistory(
                    ts=base_ngt + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="RECYCLE",
                    executed=1,
                    dry_run=0,
                    message="Done",
                )
            )
        for k in range(60):
            s.add(
                ActionHistory(
                    ts=base_ngt + 1000.0 + k * 5.0,
                    source="bot",
                    command="execute_next",
                    kind="SPY",
                    executed=1,
                    dry_run=0,
                    target_name=f"02:110:{1 + (k % 15):02d}",
                    message="Done",
                )
            )
        for k in range(60):
            s.add(
                ActionHistory(
                    ts=t_sb0 + k * 3600.0,
                    source="bot",
                    command="execute_next",
                    kind="BUILD_SHIP",
                    target_id=16,
                    target_name="Imperial starbase",
                    target_level=1,
                    executed=1,
                    dry_run=0,
                    message="Ordered 1x Imperial starbase on [02:380:12].",
                )
            )
        s.add(
            HourlyProductionHistory(
                minute_bucket=int(t_sb0 // 60),
                recorded_at=t_sb0,
                pig_iron_per_hour=1_000_000.0,
                metal_per_hour=1_000_000.0,
                kryptonite_per_hour=1_000_000.0,
                spice_per_hour=500_000.0,
            )
        )
        s.commit()

        econ = query_open_price_economics(s, now=t_now)

    assert econ["fleet_gates"] == {"day_ordinary": 0, "day_spy": 0, "night_ordinary": 0, "night_spy": 4}
    prices = econ["open_price_wtd"]
    assert isinstance(prices, dict)
    assert prices["night_spy"] > prices["night_ordinary"] > 0


def test_combat_station_and_4h_recycler_station_planner_preflight_parity(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 2: combat support `STATION` and 4h recycler `STATION` horizon match between planner and preflight."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: t_night)
    monkeypatch.setattr(
        ActionExecutor,
        "execute_action",
        lambda self, _client, _state, action, *, active_planet_confirmed=True: ExecutionResult(
            executed=not self.dry_run, dry_run=self.dry_run, action=action, message="dispatched"
        ),
    )

    econ = dict(_live_open_price_econ())
    econ["open_price_wtd"] = {
        "day_ordinary": 4_265,
        "day_spy": 11_765,
        "night_ordinary": 100_000,
        "night_spy": 497_752,
    }
    econ["avg_battle_loot_wtd"] = 100_000.0
    econ["avg_battle_loot_raw"] = 120_000.0
    rs = {"open_price_economics": econ}

    hub = _planet(101, "02:380:12", name="Hub", b10=10, ships={"s4": 30, "s16": 2})
    col = _planet(102, "02:380:06", name="ColCombat", b10=8, ships={})
    st_combat = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub, col),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    combat_stations = [
        a
        for a in plan_interplanet_stationing(
            st_combat,
            _cfg(
                allow_raids=False,
                allow_galaxy_scan=False,
                station_combat_hulls_enabled=True,
                open_price_night_pricing=True,
            ),
            now_ts=t_night,
        )
        if a.kind == "STATION" and a.target_id == 102
    ]
    assert combat_stations
    combat_act = combat_stations[0]
    assert combat_act.executable_now is True
    assert "combat support" in combat_act.reason.lower()

    # 4h vs 2h recycler STATION: 50k res/h * 2h * 0.723 = 72.3k <= 100k, while 4h * 50k * 0.723 = 144.7k > 100k.
    rec_station_4h = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_level=2,
        target_name="Station -> 02:380:06 (ColCombat) [2x s11]",
        reason="One-way deploy 2x s11 to ColCombat [02:380:06] (b10 L8, 8 independent flight slots · 20m one-way · 50,000 res/h)",
        executable_now=True,
    )

    cfg_path_night = tmp_path / "strategy.json"
    cfg_path_night.write_text(json.dumps({"open_price_night_pricing": True}), encoding="utf-8")
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path_night,
        sessions_dir=tmp_path / "sessions",
    )
    try:
        client = _AllowOrBlockClient(st_combat)
        resp_combat = bridge.execution.execute_and_summarize(
            "execute_next", client, st_combat, combat_act, dry_run=False
        )
        assert resp_combat.get("executed") is True
        assert "open price" not in str(resp_combat.get("message") or "").lower()

        resp_4h = bridge.execution.execute_and_summarize(
            "execute_next", client, st_combat, rec_station_4h, dry_run=False
        )
        assert resp_4h.get("executed") is True
        assert "open price" not in str(resp_4h.get("message") or "").lower()

        # Under account_end_utc 1.5h ahead, 1.5h * 50k * 0.723 = 54.2k <= 100k -> preflight holds cleanly!
        end_iso = datetime.fromtimestamp(t_night + 1.5 * 3600.0, tz=timezone.utc).isoformat()
        end_cfg_path = tmp_path / "strategy_end.json"
        end_cfg_path.write_text(
            json.dumps({"account_end_utc": end_iso, "open_price_night_pricing": True}), encoding="utf-8"
        )
        bridge_end = GameApiBridge(
            db_url=pg_dsn,
            log_dir=tmp_path / "logs",
            config_path=end_cfg_path,
            sessions_dir=tmp_path / "sessions",
        )
        try:
            end_client = _AllowOrBlockClient(st_combat)
            resp_end = bridge_end.execution.execute_and_summarize(
                "execute_next", end_client, st_combat, rec_station_4h, dry_run=False
            )
            assert resp_end.get("executed") is False
            assert "open price" in str(resp_end.get("message") or "").lower()
            assert end_client.calls == []
        finally:
            bridge_end.lifecycle.close()
    finally:
        bridge.lifecycle.close()


def test_p1_research_transport_and_hub_loan_exempt_from_open_price(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: P1 `TRANSPORT` / Hub loan feeding a `RESEARCH` step stay exempt while `Research lab` build stays gated."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: t_night)
    monkeypatch.setattr(
        ActionExecutor,
        "execute_action",
        lambda self, _client, _state, action, *, active_planet_confirmed=True: ExecutionResult(
            executed=not self.dry_run, dry_run=self.dry_run, action=action, message="dispatched"
        ),
    )

    rs = {"open_price_economics": _live_open_price_econ()}
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        ships={"s2": 30},
        res=Resources(0, 5_000_000, 5_000_000, 600_000),
    )
    lab_col = _planet(102, "02:380:06", name="LabCol", b8=12, ships={}, res=Resources(0, 0, 0, 0))
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub, lab_col),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 4},
        raid_stats=rs,
        speed_bonus={"fleet_speed": 1.0},
    )
    wait_research = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=102,
        planet_coords="02:380:06",
        target_id=15,
        target_name="Black hole research",
        target_level=5,
        cost=Resources(spice=500_000),
        missing=Resources(spice=500_000),
        reason="Research Program: Black hole research 5 (missing 500k Spice)",
        executable_now=False,
    )
    planned_tr = [
        a
        for a in plan_interplanet_transports(
            st,
            _cfg(allow_raids=False, allow_galaxy_scan=False, hub_lender_enabled=False),
            existing_plan=(wait_research,),
            now_ts=t_night,
        )
        if a.kind == "TRANSPORT" and a.target_id == 102
    ]
    assert planned_tr
    tr_res = planned_tr[0]
    assert tr_res.executable_now is True
    assert OPEN_PRICE_HOLD_PREFIX not in tr_res.reason
    assert is_open_price_exempt(tr_res, state=st, now_ts=t_night) is True

    loan_research = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name="Transport -> 02:380:06 (LabCol)",
        cost=Resources(spice=500_000),
        reason="[Hub loan] 500.0k Spice to [02:380:06] for Energy technology 10 (unblocks; hub keeps 0 starbases)",
        executable_now=True,
    )
    assert is_open_price_exempt(loan_research, state=st, now_ts=t_night) is True
    assert evaluate_action_open_price(st, loan_research, now_ts=t_night).allowed is True

    loan_research_lab_build = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_name="Transport -> 02:380:06 (LabCol)",
        cost=Resources(pig_iron=10_000),
        reason="[Hub loan] 10.0k Pig iron to [02:380:06] for Research lab 12 (saves 2.0 h of builder time)",
        executable_now=True,
    )
    assert is_open_price_exempt(loan_research_lab_build, state=st, now_ts=t_night) is False
    assert evaluate_action_open_price(st, loan_research_lab_build, now_ts=t_night, night_pricing=True).allowed is False

    cfg_path_atk = tmp_path / "strategy.json"
    cfg_path_atk.write_text(json.dumps({"open_price_night_pricing": True}), encoding="utf-8")
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path_atk,
        sessions_dir=tmp_path / "sessions",
    )
    try:
        client = _AllowOrBlockClient(st)
        resp_tr = bridge.execution.execute_and_summarize("execute_next", client, st, tr_res, dry_run=False)
        assert resp_tr.get("executed") is True
        resp_loan = bridge.execution.execute_and_summarize("execute_next", client, st, loan_research, dry_run=False)
        assert resp_loan.get("executed") is True
    finally:
        bridge.lifecycle.close()


def test_attack_preflight_uses_cargo_cap_and_drops_planned_cost_fallback(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 5: `ATTACK` preflight caps loot by parsed fleet `cargo_cap` and never falls back to fuel `cost`."""
    t_night = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: t_night)
    monkeypatch.setattr(
        ActionExecutor,
        "execute_action",
        lambda self, _client, _state, action, *, active_planet_confirmed=True: ExecutionResult(
            executed=not self.dry_run, dry_run=self.dry_run, action=action, message="dispatched"
        ),
    )

    econ = dict(_live_open_price_econ())
    econ["open_price_wtd"] = {
        "day_ordinary": 4_265,
        "day_spy": 11_765,
        "night_ordinary": 400_000,
        "night_spy": 497_752,
    }
    rs = {"open_price_economics": econ}
    hub = _planet(101, "02:380:12", name="Hub", ships={"s2": 10, "s3": 5})
    targets = (
        {
            "coords": "02:380:15",
            "owner": "RichYellow",
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": t_night - 600,
            "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 20_000_000, "spice": 0},
        },
    )
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(hub,),
        raid_targets=targets,
        raid_stats=rs,
    )
    small_fleet_atk = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="02:380:15 (RichYellow)",
        reason="Raid inactive target 02:380:15 [Fleet: 10x s2]",
        executable_now=True,
    )
    big_fleet_atk = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="02:380:15 (RichYellow)",
        reason="Raid inactive target 02:380:15 [Fleet: 2x s3]",
        executable_now=True,
    )
    missing_stock_atk = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="02:380:16 (NoIntelTarget)",
        reason="Raid target 02:380:16 [Fleet: 2x s3]",
        cost=Resources(spice=50_000),
        executable_now=True,
    )

    cfg_path_atk = tmp_path / "strategy.json"
    cfg_path_atk.write_text(json.dumps({"open_price_night_pricing": True}), encoding="utf-8")
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path_atk,
        sessions_dir=tmp_path / "sessions",
    )
    try:
        sys_html = (
            "<html><body><div>Galaxy [2:380]</div><table>"
            "<tr class='yellow'><td>15</td><td>RichYellowCol</td><td>RichYellow</td>"
            "<td><a href='indexInternal.es?page=galaxy&p=2:380:15'>x</a></td></tr>"
            "<tr class='yellow'><td>16</td><td>NoIntelCol</td><td>NoIntelTarget</td>"
            "<td><a href='indexInternal.es?page=galaxy&p=2:380:16'>x</a></td></tr>"
            "</table></body></html>"
        )
        client = _AllowOrBlockClient(st, galaxy_html_by_sys={(2, 380): sys_html})
        resp_small = bridge.execution.execute_and_summarize("execute_next", client, st, small_fleet_atk, dry_run=False)
        assert resp_small.get("executed") is False
        assert "open price" in str(resp_small.get("message") or "").lower()
        assert client.calls == []

        resp_big = bridge.execution.execute_and_summarize("execute_next", client, st, big_fleet_atk, dry_run=False)
        assert resp_big.get("executed") is True
        assert "open price" not in str(resp_big.get("message") or "").lower()

        resp_missing = bridge.execution.execute_and_summarize(
            "execute_next", client, st, missing_stock_atk, dry_run=False
        )
        assert resp_missing.get("executed") is True
        assert "open price" not in str(resp_missing.get("message") or "").lower()
    finally:
        bridge.lifecycle.close()


def test_query_open_price_economics_cache_invalidation_and_telemetry_reuse(pg_dsn: str) -> None:
    """Finding 6: cache isolates mutations and invalidates immediately when DB watermark or weights change."""
    eng = create_engine(pg_dsn.replace("postgresql://", "postgresql+psycopg://"))
    t_now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    with Session(eng) as s:
        s.add(MetaEntry(key="value_plan_state", value=json.dumps({"prices": LIVE_WEIGHTS}), updated_ts=t_now))
        for i in range(3):
            det = (datetime(2026, 11, 25 + i, 14, 0, 0, tzinfo=timezone.utc)).timestamp()
            s.add(
                RuntimeEvent(
                    ts=det,
                    kind="gate_detected",
                    source="test",
                    message="gate",
                    details_json=json.dumps({"requested_page": "internalFleet", "command_kind": "ATTACK"}),
                )
            )
            s.add(RuntimeEvent(ts=det + 3600.0, kind="gate_cleared", source="test", message="clr"))
        s.add(BattleReport(msg_uid="br-1", target_coords="02:380:14", ts=t_now - 7200.0, metal=100_000))
        s.commit()

        econ1 = query_open_price_economics(s, now=t_now)
        econ1_copy = dict(econ1)
        econ1["starbase_orders"] = -999
        econ2 = query_open_price_economics(s, now=t_now)
        assert econ2 == econ1_copy
        assert econ2["starbase_orders"] == 0

        detailed = query_raid_stats_detailed(s, now=t_now)
        assert detailed["open_price_economics"] == econ1_copy

        # Adding a BattleReport invalidates cache immediately even at the identical `t_now`.
        s.add(BattleReport(msg_uid="br-2", target_coords="02:380:15", ts=t_now - 3600.0, metal=300_000))
        s.commit()
        econ3 = query_open_price_economics(s, now=t_now)
        assert float(econ3["avg_battle_loot_raw"]) > float(econ2["avg_battle_loot_raw"])  # type: ignore[arg-type]

        # Editing MetaEntry weights with the exact same `updated_ts` also invalidates cache immediately.
        new_weights = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0}
        entry = s.get(MetaEntry, "value_plan_state")
        assert entry is not None
        entry.value = json.dumps({"prices": new_weights})
        s.commit()
        econ4 = query_open_price_economics(s, now=t_now)
        assert econ4["weights"] == new_weights


def test_open_price_night_pricing_off_by_default_matches_day_plan(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default `open_price_night_pricing=False` uses day thresholds at night so plans match day vs night."""
    cfg_def = StrategyConfig()
    assert cfg_def.open_price_night_pricing is False
    assert validate_config_patch({"open_price_night_pricing": True}) == {"open_price_night_pricing": True}
    with pytest.raises(SettingsValidationError):
        validate_config_patch({"open_price_night_pricing": "yes"})

    t_night = datetime(2026, 11, 29, 4, 0, tzinfo=timezone.utc).timestamp()
    t_day = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc).timestamp()
    rs = {"open_price_economics": _live_open_price_econ()}

    p_n, w_n, a_n = fleet_open_price_res(rs, "TRANSPORT", now_ts=t_night)
    p_d, w_d, a_d = fleet_open_price_res(rs, "TRANSPORT", now_ts=t_day)
    sp_n, sw_n, _ = fleet_open_price_res(rs, "SPY", now_ts=t_night)
    sp_d, sw_d, _ = fleet_open_price_res(rs, "SPY", now_ts=t_day)
    assert (p_n, w_n, a_n) == (p_d, w_d, a_d) == (4_265.0, "day", True)
    assert (sp_n, sw_n) == (sp_d, sw_d) == (11_765.0, "day")
    assert fleet_open_price_res(rs, "TRANSPORT", now_ts=t_night, night_pricing=True) == (58_898.0, "night", True)

    def _state_at(ts: float) -> GameState:
        p1 = _planet(
            101,
            "02:380:12",
            name="Hub",
            ships={"s2": 20, "s3": 100, "s10": 10, "s11": 40},
            res=Resources(1_000_000, 10_000_000, 10_000_000, 10_000_000),
        )
        p2 = _planet(
            102,
            "02:380:06",
            name="Col",
            b1=18,
            ships={"s1": 5},
            res=Resources(30_000, 5_000_000, 5_000_000, 5_000_000),
        )
        targets = (
            {
                "coords": "02:380:14",
                "owner": "InactSpice",
                "status_color": "yellow",
                "is_inactive": True,
                "has_spy_intel": True,
                "last_spied_ts": ts - 300,
                "resources": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 600_000},
                "fleet": {},
                "defense": {},
                "has_debris": True,
                "debris_spice": 500_000,
            },
            {
                "coords": "02:380:04",
                "owner": "StaleSmall",
                "status_color": "yellow",
                "is_inactive": True,
                "has_spy_intel": True,
                "last_spied_ts": ts - 6 * 3600,
                "last_scanned_ts": ts - 600,
                "resources": {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 0, "spice": 0},
                "fleet": {},
                "defense": {},
            },
        )
        return GameState(
            timestamp=ts,
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            active_planet_id=101,
            planets=(p1, p2),
            researches={"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4},
            raid_targets=targets,
            raid_stats=rs,
            speed_bonus={"fleet_speed": 1.0},
        )

    st_night = _state_at(t_night)
    st_day = _state_at(t_day)
    cfg_default = _cfg(allow_shipyard=False, allow_research=False, allow_free_building_upgrades=False)
    acts_night = plan_actions(st_night, config=cfg_default, raid_stats=rs, now_ts=t_night)
    acts_day = plan_actions(st_day, config=cfg_default, raid_stats=rs, now_ts=t_day)
    assert [(a.kind, a.target_name, a.executable_now, a.reason) for a in acts_night] == [
        (a.kind, a.target_name, a.executable_now, a.reason) for a in acts_day
    ]
    fleet_n = plan_fleet_and_attack_actions(st_night, config=cfg_default, raid_stats=rs, now_ts=t_night)
    fleet_d = plan_fleet_and_attack_actions(st_day, config=cfg_default, raid_stats=rs, now_ts=t_day)
    assert [(a.kind, a.target_name, a.executable_now, a.reason) for a in fleet_n] == [
        (a.kind, a.target_name, a.executable_now, a.reason) for a in fleet_d
    ]
    assert all(f"{OPEN_PRICE_HOLD_PREFIX}" not in a.reason for a in acts_night)

    # Turning `open_price_night_pricing=True` holds those night missions against night_ordinary / night_spy.
    acts_night_opt_in = plan_actions(
        st_night, config=_cfg(open_price_night_pricing=True), raid_stats=rs, now_ts=t_night
    )
    assert any(not a.executable_now and "(night," in a.reason for a in acts_night_opt_in)

    # Bridge preflight defaults to day pricing at night and respects `update_config` toggle.
    monkeypatch.setattr(time, "time", lambda: t_night)
    monkeypatch.setattr(
        ActionExecutor,
        "execute_action",
        lambda self, _client, _state, action, *, active_planet_confirmed=True: ExecutionResult(
            executed=not self.dry_run, dry_run=self.dry_run, action=action, message="dispatched"
        ),
    )
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=tmp_path / "strategy.json",
        sessions_dir=tmp_path / "sessions",
    )
    try:
        assert bridge.ctx.strategy_config.open_price_night_pricing is False
        client = _AllowOrBlockClient(st_night)
        med_tr = PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Transport -> 02:380:06",
            reason="Routine",
            cost=Resources(pig_iron=30_000),  # 17,186 wtd > 4,265 day_ordinary, <= 58,898 night_ordinary
            executable_now=True,
        )
        resp_default = bridge.execution.execute_and_summarize("execute_next", client, st_night, med_tr, dry_run=False)
        assert resp_default.get("executed") is True

        upd = bridge.handle_command({"command": "update_config", "config": {"open_price_night_pricing": True}})
        assert upd["ok"] is True
        assert bridge.ctx.strategy_config.open_price_night_pricing is True
        resp_enabled = bridge.execution.execute_and_summarize("execute_next", client, st_night, med_tr, dry_run=False)
        assert resp_enabled.get("executed") is False
        assert "open price" in str(resp_enabled.get("message") or "").lower()
    finally:
        bridge.lifecycle.close()


def test_commander_http_commands_respect_open_price_while_preserving_exemptions(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commander HTTP `/command` calls enforce `open_price` while keeping exemptions and manual API calls free."""
    t_night = datetime(2026, 11, 30, 3, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: t_night)
    p1 = _planet(101, "02:380:12", ships={"s1": 50, "s2": 20, "s3": 20, "s10": 5, "s11": 25})
    p2 = _planet(102, "02:380:06", ships={"s3": 2})
    rs = {"open_price_economics": _live_open_price_econ()}
    gal_html = (
        "<html><body><div>Galaxy [2:380]</div><table>"
        "<tr class='yellow'><td>5</td><td>SmallPlanet</td><td>IdleSmall</td>"
        "<td><a href='indexInternal.es?page=galaxy&p=2:380:5'>x</a></td></tr>"
        "</table></body></html>"
    )
    st = GameState(
        timestamp=t_night,
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        active_planet_id=101,
        planets=(p1, p2),
        researches={"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4},
        raid_targets=(
            {
                "coords": "02:380:05",
                "owner": "IdleSmall",
                "status_color": "yellow",
                "is_inactive": True,
                "has_spy_intel": True,
                "last_spied_ts": t_night - 600.0,
                "resources": {"pig_iron": 0, "metal": 100_000, "kryptonite": 0, "spice": 0},
            },
            {
                "coords": "02:380:16",
                "owner": "TinyDebris",
                "has_debris": True,
                "debris_pig_iron": 52_000,
            },
        ),
        raid_stats=rs,
    )
    client = _AllowOrBlockClient(st, galaxy_html_by_sys={(2, 380): gal_html})
    dispatched: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ActionExecutor,
        "execute_action",
        lambda self, _client, _state, action, *, active_planet_confirmed=True: (
            dispatched.append((action.kind, action.reason)),
            ExecutionResult(executed=not self.dry_run, dry_run=self.dry_run, action=action, message="ok"),
        )[1],
    )
    cfg_path = tmp_path / "strategy.json"
    cfg_path.write_text(
        json.dumps({"open_price_night_pricing": True, "allow_raids": True, "inactive_raid_stage": "stage0"}),
        encoding="utf-8",
    )
    bridge = GameApiBridge(
        db_url=pg_dsn,
        log_dir=tmp_path / "logs",
        config_path=cfg_path,
        sessions_dir=tmp_path / "sessions",
        client_factory=lambda _p: client,
        ensure_session_fn=lambda: None,
    )
    try:
        bridge.ctx.last_state = st
        bridge.ctx.last_state_fetched_mono = time.monotonic()
        bridge.ctx.raid_stats_cache = dict(rs)
        bridge.ctx.raid_targets = tuple(st.raid_targets)
        assert bridge.ctx.db is not None
        from backend.parsing.models import GalaxySlot, SpyReport

        bridge.ctx.db.record_galaxy_slots(
            [GalaxySlot("02:380:05", 5, "SmallPlanet", "IdleSmall", "yellow")], ts=t_night - 600.0
        )
        bridge.ctx.db.record_spy_report(
            SpyReport(target_coords="02:380:05", owner="IdleSmall", resources=Resources(0, 100_000, 0, 0)),
            is_inactive=True,
            status_color="yellow",
            ts=t_night - 600.0,
        )
        # Seed plan_history with two same-(101->102) transports + one Colony escape reserve station + loan recycle.
        plan_acts = (
            PlannedAction(
                priority="P1",
                kind="TRANSPORT",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Transport -> 02:380:06 (Colony)",
                cost=Resources(pig_iron=35_000),
                reason="AI-Planner fill #205 [Research]: for Metal technology",
                executable_now=True,
            ),
            PlannedAction(
                priority="P2",
                kind="TRANSPORT",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_name="Transport -> 02:380:06 (Colony)",
                cost=Resources(pig_iron=30_000),
                reason="Hub loan: Supply 30,000 Pig iron to 02:380:06",
                executable_now=True,
            ),
            PlannedAction(
                priority="P1",
                kind="STATION",
                planet_id=101,
                planet_coords="02:380:12",
                target_id=102,
                target_level=2,
                target_name="Station -> 02:380:06 [2x s3]",
                reason="[Colony escape reserve] Station 2x s3 -> [02:380:06]",
                executable_now=True,
            ),
        )
        bridge.ledgers.note_live_plan_locked(st, plan_acts, gate={}, cfg=bridge.ctx.strategy_config)

        with automation_caller_scope("commander"):
            # 1) Non-exempt automated TRANSPORT (`Hub loan` 30k Pig iron) blocked before internalFleet.
            blk_tr = bridge.handle_command(
                {
                    "command": "transport",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "resources": {"pig_iron": 30_000},
                    "dry_run": False,
                }
            )
            assert blk_tr["executed"] is False
            assert "open price" in str(blk_tr["message"]).lower()

            # 2) Same-route exempt `[Research]` TRANSPORT (35k Pig iron) recovers exemption via cost match.
            ok_res = bridge.handle_command(
                {
                    "command": "transport",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "resources": {"pig_iron": 35_000},
                    "dry_run": False,
                }
            )
            assert ok_res["executed"] is True

            # 3) Non-exempt automated STATION (`1x s11` with planner RPH metadata) blocked before internalFleet.
            blk_st = bridge.handle_command(
                {
                    "command": "station",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "ships": {"s11": 1},
                    "reason": "One-way deploy 1x s11 to 02:380:06 (500 res/h)",
                    "priority": "P2",
                    "dry_run": False,
                }
            )
            assert blk_st["executed"] is False
            assert "open price" in str(blk_st["message"]).lower()

            # 4) Exempt `[Colony escape reserve]` STATION (`2x s3`) recovers exemption from plan_history even without reason.
            ok_st = bridge.handle_command(
                {
                    "command": "station",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "ships": {"s3": 2},
                    "dry_run": False,
                }
            )
            assert ok_st["executed"] is True, ok_st.get("message")

            # 5) 1-resource drift (35,000 -> 35,001 Pig iron) without reason still matches `[Research]` in plan_history.
            ok_drift = bridge.handle_command(
                {
                    "command": "transport",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "resources": {"pig_iron": 35_001},
                    "dry_run": False,
                }
            )
            assert ok_drift["executed"] is True, ok_drift.get("message")

            # 6) Automated low-value RECYCLE and ATTACK blocked before open_fleet / execute_fleet.
            blk_rec = bridge.handle_command(
                {"command": "recycle", "planet_id": 101, "target_coords": "02:380:16", "quantity": 3, "dry_run": False}
            )
            assert blk_rec["executed"] is False
            assert "open price" in str(blk_rec["message"]).lower()

            blk_atk = bridge.handle_command(
                {"command": "attack", "planet_id": 101, "target_coords": "02:380:05", "dry_run": False}
            )
            assert blk_atk["executed"] is False
            assert "open price" in str(blk_atk["message"]).lower()

            # 7) Empty plan_history: metadata-less STATION does not score as 0 res/h, and payload-borne exemptions survive.
            bridge.ctx.plan_eval.plan_history.clear()
            ok_no_meta_st = bridge.handle_command(
                {
                    "command": "station",
                    "planet_id": 101,
                    "target_coords": "02:380:06",
                    "ships": {"s11": 1},
                    "dry_run": False,
                }
            )
            assert ok_no_meta_st["executed"] is True, ok_no_meta_st.get("message")

            exempt_payload_acts = (
                PlannedAction(
                    priority="P1",
                    kind="STATION",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=102,
                    target_level=2,
                    target_name="Station -> 02:380:06 [2x s3]",
                    reason="[Colony escape reserve] Station 2x s3 -> [02:380:06]",
                    executable_now=True,
                ),
                PlannedAction(
                    priority="P1",
                    kind="STATION",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=102,
                    target_level=1,
                    target_name="Station -> 02:380:06 [1x s11]",
                    reason="[Hub surplus] Station 1x s11 -> [02:380:06]",
                    executable_now=True,
                ),
                PlannedAction(
                    priority="P1",
                    kind="TRANSPORT",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=102,
                    target_name="Transport -> 02:380:06",
                    cost=Resources(kryptonite=3_000),
                    reason="AI-Planner fill #205 [Research]: for Fusion plant",
                    executable_now=True,
                ),
                PlannedAction(
                    priority="P0",
                    kind="TRANSPORT",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=102,
                    target_name="Transport -> 02:380:06",
                    cost=Resources(pig_iron=5_000),
                    reason="Urgent P0 supply",
                    executable_now=True,
                ),
                PlannedAction(
                    priority="P2",
                    kind="TRANSPORT",
                    planet_id=101,
                    planet_coords="02:380:12",
                    target_id=102,
                    target_name="Transport -> 02:380:06",
                    cost=Resources(pig_iron=4_000),
                    reason="Routine transport",
                    manual_queue_id=42,
                    executable_now=True,
                ),
            )
            for ex_act in exempt_payload_acts:
                ok_ex = bridge.handle_command(action_to_command_payload(ex_act, dry_run=False))
                assert ok_ex["executed"] is True, (ex_act.reason, ok_ex.get("message"))

        assert not any(c.startswith(("open_fleet", "execute_fleet")) for c in client.calls)

        # 8) Manual operator API calls (outside commander automation scope) stay exempt.
        man_tr = bridge.handle_command(
            {
                "command": "transport",
                "planet_id": 101,
                "target_coords": "02:380:06",
                "resources": {"pig_iron": 30_000},
                "dry_run": False,
            }
        )
        man_st = bridge.handle_command(
            {
                "command": "station",
                "planet_id": 101,
                "target_coords": "02:380:06",
                "ships": {"s11": 1},
                "reason": "One-way deploy 1x s11 to 02:380:06 (500 res/h)",
                "dry_run": False,
            }
        )
        assert man_tr["executed"] is True
        assert man_st["executed"] is True
        assert len(dispatched) == 11
    finally:
        bridge.lifecycle.close()
