"""Runtime & hermetic PG tests for rubble-reach DB queries, inbox updates, plan_eval, and live preflight."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.db.config_store import save_strategy_config
from backend.parsing import GalaxySlot
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval import build_plan_eval_sample
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._exec_preflight import check_recycle_live_galaxy_preflight
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_raids=True,
            allow_galaxy_scan=True,
            recycle_hit_price_enabled=False,
            quiet_hours_galaxy_hit_budget=0,
        ),
        cfg_path,
    )
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "rubble_reach.db",
    )


def _state(now_ts: float, *, queues: tuple[QueueJob, ...] = ()) -> GameState:
    p_hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5000, 1000),
        buildings={"b10": 10},
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        ships={"s11": 50},
    )
    p_tb = PlanetState(
        planet_id=102,
        name="#TB",
        coords="02:380:06",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=300,
        energy=EnergyBalance(4000, 1000),
        buildings={"b10": 8},
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        ships={"s11": 10},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        planets=(p_hub, p_tb),
        active_planet_id=101,
        researches={"r1": 10, "r8": 8, "r9": 6},
        active_queues=queues,
    )


@pytest.mark.usefixtures("pg_dsn")
def test_db_debris_query_no_2000_cut_includes_own_wraps_and_feeds_plan_eval(tmp_path: Path) -> None:
    """DB active-debris ranking reads past the old 2000-row scan limit, includes own fields, and records plan_eval."""
    now_ts = time.time()
    bridge = _make_bridge(tmp_path)
    try:
        db = bridge.ctx.db
        assert db is not None
        st = _state(now_ts)
        bridge.state_cache.record_state(st, fetched_home=True)

        bulk_slots = [
            GalaxySlot(
                coords=f"02:{150 + (i // 16):03d}:{(i % 16) + 1:02d}",
                position=(i % 16) + 1,
                name="Noise",
                owner=f"P{i}",
                status_color="light_red",
                has_debris=True,
                debris_pig_iron=2_000,
            )
            for i in range(2_050)
        ]
        # Seed oldest wrapped 02:010:06 + own planet 02:380:06 FIRST, then flush 2,050 newer noisy rows after.
        db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:010:06",
                    position=6,
                    name="WrappedHigh",
                    owner="Target",
                    status_color="light_red",
                    has_debris=True,
                    debris_pig_iron=4_000_000,
                    debris_metal=2_000_000,
                ),
                GalaxySlot(
                    coords="02:380:06",
                    position=6,
                    name="#TB",
                    owner="Cmdr",
                    status_color="light_red",
                    has_debris=True,
                    debris_pig_iron=12_000_000,
                    debris_metal=10_990_000,
                ),
            ],
            ts=now_ts - 50_000.0,
        )
        db.record_galaxy_slots(bulk_slots, ts=now_ts - 10.0)

        rows, stats = db.get_active_debris_targets_with_stats(
            origin_coords=("02:380:12", "02:380:06"),
            researches=st.researches,
            limit=200,
            include_own=True,
        )
        top_coords = [str(r["coords"]) for r in rows[:10]]
        assert "02:380:06" in top_coords
        assert "02:010:06" in top_coords
        assert stats.seen == 2_052 and stats.kept == 200 and stats.dropped_own == 0
        assert stats.dropped_limit == 1_852

        ranked_targets = bridge.state_cache.refresh_raid_targets_locked(limit=None, state_override=st)
        assert any(r["coords"] == "02:380:06" and bool(r.get("is_own_planet")) for r in ranked_targets)
        st_ranked = GameState(**{**st.__dict__, "raid_targets": ranked_targets})
        acts = plan_actions(st_ranked, config=bridge.ctx.strategy_config, now_ts=now_ts)
        sample = build_plan_eval_sample(
            st_ranked,
            acts,
            config=bridge.ctx.strategy_config,
            debris_query_stats=bridge.ctx.plan_eval.debris_query_stats,
            now_ts=now_ts,
        )
        assert sample["empire"]["rubble_harvest"]["seen"] >= 2_052  # type: ignore[index]
        assert sample["empire"]["rubble_harvest"]["dropped"]["limit"] == 1_852  # type: ignore[index]
        assert record_plan_eval_sample(
            bridge.ctx,
            st_ranked,
            acts,
            active_plan_result=None,
            active_rec=None,
            cfg=bridge.ctx.strategy_config,
            planner_mode="priority",
            now_ts=now_ts,
        )
    finally:
        bridge.close()


@pytest.mark.usefixtures("pg_dsn")
def test_inbox_own_battle_debris_and_partial_recycle_preservation(tmp_path: Path) -> None:
    """Own-planet defense battle creates harvestable debris and partial recycle_report keeps residual debris."""
    now_ts = time.time()
    bridge = _make_bridge(tmp_path)
    try:
        db = bridge.ctx.db
        assert db is not None
        st = _state(now_ts)
        bridge.state_cache.record_state(st, fetched_home=True)
        db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:380:06", position=6, name="#TB", owner="Cmdr", status_color="light_red", has_debris=False
                )
            ],
            ts=now_ts - 120.0,
        )

        class _MsgClient:
            def open_messages(self, **_kw: object) -> str:
                return ""

        bat_html = """
        <html><body><table>
          <tr>
            <td><input type="checkbox" name="del[910]" value="910" /></td>
            <td>2026-11-28 14:00:00</td>
            <td>System</td>
            <td>Battle report [02:380:06]</td>
          </tr>
          <tr>
            <td colspan="4">Defender defended [02:380:06]! Debris field: Pig iron: 6.690.000 Metal: 5.010.000</td>
          </tr>
        </table></body></html>
        """
        bridge.intel_sync.ingest_and_delete_page_messages(
            _MsgClient(),  # type: ignore[arg-type]
            bat_html,
            folder_type="attack",
            own_coords={"02:380:06", "02:380:12"},
            delete_after_persist=False,
        )
        deb_now = [t["coords"] for t in db.get_active_debris_targets(include_own=True)]
        assert "02:380:06" in deb_now

        # Seed full 4-res galaxy amounts (including Kryptonite & Spice) as scanned before launch.
        db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords="02:380:06",
                    position=6,
                    name="#TB",
                    owner="Cmdr",
                    status_color="light_red",
                    has_debris=True,
                    debris_pig_iron=6_690_000,
                    debris_metal=5_010_000,
                    debris_kryptonite=5_800_000,
                    debris_spice=5_470_000,
                )
            ],
            ts=now_ts - 60.0,
        )
        bridge.ctx.galaxy_debris_amounts["02:380:06"] = {
            "pig_iron": 6_690_000,
            "metal": 5_010_000,
            "kryptonite": 5_800_000,
            "spice": 5_470_000,
        }

        rec_html = """
        <html><body><table>
          <tr>
            <td><input type="checkbox" name="del[911]" value="911" /></td>
            <td>2026-11-28 15:10:00</td>
            <td>System</td>
            <td>Space rubble [02:380:06] recycling report</td>
          </tr>
          <tr>
            <td colspan="4">
              Your fleet (860 Recycler) from planet Hub [02:380:12] reached its goal #TB [02:380:06].
              Your fleet harvested 6.690.000 Pig iron, 3.560.000 Metal, 5.800.000 Kryptonite, 5.470.000 Spice.
            </td>
          </tr>
        </table></body></html>
        """
        bridge.intel_sync.ingest_and_delete_page_messages(
            _MsgClient(),  # type: ignore[arg-type]
            rec_html,
            folder_type="inbox",
            own_coords={"02:380:06", "02:380:12"},
            delete_after_persist=False,
        )
        assert bridge.ctx.galaxy_debris_amounts["02:380:06"] == {
            "pig_iron": 0,
            "metal": 1_450_000,
            "kryptonite": 0,
            "spice": 0,
        }
        assert db.get_galaxy_debris_amounts()["02:380:06"]["total"] == 1_450_000
        active_after = db.get_active_debris_targets(include_own=True)
        row_06 = next(t for t in active_after if t["coords"] == "02:380:06")
        assert row_06["debris_total"] == 1_450_000

        # Final cleanup wave clears remaining 1.45M Metal -> DB + meta + RAM clear cleanly.
        rec_final_html = """
        <html><body><table>
          <tr>
            <td><input type="checkbox" name="del[912]" value="912" /></td>
            <td>2026-11-28 15:20:00</td>
            <td>System</td>
            <td>Space rubble [02:380:06] recycling report</td>
          </tr>
          <tr>
            <td colspan="4">
              Your fleet (60 Recycler) from planet Hub [02:380:12] reached its goal #TB [02:380:06].
              Your fleet harvested 1.450.000 Metal.
            </td>
          </tr>
        </table></body></html>
        """
        bridge.intel_sync.ingest_and_delete_page_messages(
            _MsgClient(),  # type: ignore[arg-type]
            rec_final_html,
            folder_type="inbox",
            own_coords={"02:380:06", "02:380:12"},
            delete_after_persist=False,
        )
        assert "02:380:06" not in [t["coords"] for t in db.get_active_debris_targets(include_own=True)]
        assert "02:380:06" not in bridge.ctx.galaxy_debris_amounts
        assert "02:380:06" not in db.get_galaxy_debris_amounts()
    finally:
        bridge.close()


@pytest.mark.usefixtures("pg_dsn")
def test_preflight_live_refresh_clears_gone_field_everywhere_and_trims_shrunk_residual(tmp_path: Path) -> None:
    """Live galaxy preflight clears gone fields across DB/cache/raid_targets/last_state and trims/aborts shrunk fields."""
    now_ts = time.time()
    bridge = _make_bridge(tmp_path)
    try:
        db = bridge.ctx.db
        assert db is not None
        db.record_galaxy_slots(
            [GalaxySlot("02:380:09", 9, "Rubble", "Target", "yellow", has_debris=True, debris_pig_iron=500_000)],
            ts=now_ts - 3600.0,
        )
        bridge.ctx.galaxy_debris_amounts["02:380:09"] = {"pig_iron": 500_000, "metal": 0, "kryptonite": 0, "spice": 0}
        bridge.ctx.preflight_galaxy_system_cache[(2, 380)] = (
            now_ts - 3600.0,
            (GalaxySlot("02:380:09", 9, "Rubble", "Target", "yellow", has_debris=True, debris_pig_iron=500_000),),
        )
        st = _state(
            now_ts,
            queues=(
                QueueJob(
                    category="fleet",
                    name="Recycle → [02:380:09] Debris",
                    detail="Outbound · 10 Recycler",
                    origin_coords="02:380:06",
                    remaining_seconds=600.0,
                ),
            ),
        )
        bridge.state_cache.record_state(st, fetched_home=True)
        ranked = bridge.state_cache.refresh_raid_targets_locked(limit=None, state_override=st)
        st = GameState(**{**st.__dict__, "raid_targets": ranked})
        bridge.ctx.last_state = st

        action = PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=20,
            target_name="Rubble -> 02:380:09",
            reason="Harvest residual",
            executable_now=True,
        )

        # Case 1: Live galaxy shows shrunk 300k while 10 s11 (250k) outbound -> trims target_level 20 -> 2!
        html_300k = (
            '<div id="json-element">{"position":{"galaxy":2,"system":380},"planets":{'
            '"9":{"pla":9,"uid":10,"name":"Rubble","uname":"Target","rubblefield":[300000,0,0,0]}'
            "}}</div>"
        )

        class _LiveClient:
            def __init__(self, html: str) -> None:
                self.html = html
                self.calls = 0

            def open_galaxy(self, *, galaxy: int, system: int, priority: str = "interactive") -> str:
                _ = (galaxy, system, priority)
                self.calls += 1
                return self.html

        client_300 = _LiveClient(html_300k)
        trimmed, err = check_recycle_live_galaxy_preflight(
            bridge.ctx,
            bridge.state_cache,
            bridge.intel_sync,
            client_300,  # type: ignore[arg-type]
            "plan",
            st,
            action,
            serialize_action_fn=lambda a, _s: {"kind": a.kind},
        )
        assert err is None and client_300.calls == 1
        assert trimmed.target_level == 2
        assert bridge.ctx.galaxy_debris_amounts["02:380:09"]["pig_iron"] == 300_000

        # Case 2: Live galaxy shows 200k <= 250k outbound -> abort as already covered!
        bridge.ctx.preflight_galaxy_system_cache.pop((2, 380), None)
        client_200 = _LiveClient(
            '<div id="json-element">{"position":{"galaxy":2,"system":380},"planets":{'
            '"9":{"pla":9,"uid":10,"name":"Rubble","uname":"Target","rubblefield":[200000,0,0,0]}'
            "}}</div>"
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("backend.runtime.bridge._exec_preflight.time.time", lambda: now_ts + 2_000.0)
            _, abort_cov = check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client_200,  # type: ignore[arg-type]
                "plan",
                st,
                action,
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
            assert client_200.calls == 1
            assert abort_cov is not None and "already covered" in str(abort_cov.get("message", ""))

        # Case 3: Live galaxy shows field is GONE -> marks empty across DB + caches + raid_targets + last_state!
        bridge.ctx.preflight_galaxy_system_cache.pop((2, 380), None)
        st_no_inflight = GameState(**{**st.__dict__, "active_queues": ()})
        client_empty = _LiveClient(
            '<div id="json-element">{"position":{"galaxy":2,"system":380},"planets":{'
            '"9":{"pla":9,"uid":10,"name":"Rubble","uname":"Target","rubblefield":[0,0,0,0]}'
            "}}</div>"
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("backend.runtime.bridge._exec_preflight.time.time", lambda: now_ts + 4_500.0)
            _, abort_gone = check_recycle_live_galaxy_preflight(
                bridge.ctx,
                bridge.state_cache,
                bridge.intel_sync,
                client_empty,  # type: ignore[arg-type]
                "plan",
                st_no_inflight,
                action,
                serialize_action_fn=lambda a, _s: {"kind": a.kind},
            )
            assert client_empty.calls == 1
            assert abort_gone is not None and "clean (no debris field)" in str(abort_gone.get("message", ""))
        assert "02:380:09" not in [t["coords"] for t in db.get_active_debris_targets(include_own=True)]
        assert "02:380:09" not in bridge.ctx.galaxy_debris_amounts
        assert not any(r.get("coords") == "02:380:09" and r.get("has_debris") for r in bridge.ctx.raid_targets)
        assert bridge.ctx.last_state is not None
        assert not any(
            r.get("coords") == "02:380:09" and r.get("has_debris") for r in bridge.ctx.last_state.raid_targets
        )
    finally:
        bridge.close()
