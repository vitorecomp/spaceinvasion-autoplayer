"""Tests for `backend.parsing.statistics` and bridge persistence of `action=internalStatistics`."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.parsing import (
    GAME_STATISTICS_INT_KEYS,
    empty_game_statistics,
    extract_game_statistics_counters,
    has_game_statistics,
    parse_game_statistics,
)
from backend.runtime.api.handlers._exec_nav_pages import _process_navigate_side_effects
from backend.runtime.api.handlers._galaxy_intel_sweep import try_sync_live_research_records
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample

T0: float = 1_763_870_000.0

# Small hand-made HTML snippet matching the DOM structure of `action=internalStatistics` (overall sheet).
_OVERALL_HTML = """
<html><body>
<form><select name="period">
  <option value="overall" selected="selected">Overall</option>
  <option value="daily">Today</option>
</select></form>
<table>
  <tr><td>start date:</td><td>2026-11-15 01:57:52</td></tr>
  <tr><td>Fleet:</td><td><div id="stats-pointsFleet">Points:: 0<br>-&gt; 16.470</div> +16.470 <div>i</div></td></tr>
  <tr><td>Building:</td><td><div>Points:: 0<br>-&gt; 166.628</div> +166.628</td></tr>
  <tr><td>Research:</td><td><div>Points:: 0<br>-&gt; 7.626</div> +7.626</td></tr>
  <tr><td>Total:</td><td><div>Points:: 0<br>-&gt; 190.724</div> +190.724</td></tr>
  <tr><td>Pig iron mined:</td><td>283.307.908</td></tr>
  <tr><td>Metal produced:</td><td>50.743.173</td></tr>
  <tr><td>Kryptonite mined:</td><td>76.619.055</td></tr>
  <tr><td>Spice mined:</td><td>14.702.883</td></tr>
  <tr><td>Non-battle ships built:</td><td>513</td></tr>
  <tr><td>Battleships built:</td><td>241</td></tr>
  <tr><td>Fuel costs:</td><td>171.148</td></tr>
  <tr><td>colonization flights:</td><td>44</td></tr>
  <tr><td>transported resources:</td><td><div>53.959.209 Spice</div> 147.017.107 <div>i</div></td></tr>
  <tr><td>spy missions:</td><td>307</td></tr>
  <tr><td>recycled resources:</td><td><div>13.859.130 Spice</div> 33.543.901 <div>i</div></td></tr>
  <tr><td>captured resources:</td><td><div>15.039.985 Spice</div> 32.534.477 <div>i</div></td></tr>
  <tr><td>involved battles:</td><td>175</td></tr>
  <tr><td>initiated battles:</td><td>175</td></tr>
  <tr><td>battles won:</td><td>163</td></tr>
  <tr><td>battles lost:</td><td>12</td></tr>
  <tr><td>Units destroyed on attack missions:</td><td>3</td></tr>
  <tr><td>Units lost during attack missions:</td><td>64</td></tr>
  <tr><td>Alien Attacks:</td><td>0</td></tr>
  <tr><td>war emblems received:</td><td>0</td></tr>
  <tr><td>Synth Energy:</td><td>0</td></tr>
  <tr><td>Unknown Mystery Counter:</td><td>999.999</td></tr>
</table>
</body></html>
"""


def _sample_state(ts: float) -> GameState:
    planet = PlanetState(
        planet_id=501,
        name="Home",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=300,
        resources=Resources(50_000, 20_000, 15_000, 5_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=3000, used=1200),
        buildings={"b1": 12, "b2": 8, "b3": 10, "b4": 8, "b5": 14},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
        planets=(planet,),
        active_planet_id=501,
        speedup_factor=20.0,
    )


def test_parse_game_statistics_extracts_all_counters_points_pairs_and_start_date() -> None:
    """Verify full counter mapping, dot-separated integers, Spice+raw pairs, unknown labels, and missing fields."""
    stats = parse_game_statistics(_OVERALL_HTML)
    assert has_game_statistics(stats)
    assert stats == {
        "start_date": "2026-11-15 01:57:52",
        "fleet_points": 16_470,
        "building_points": 166_628,
        "research_points": 7_626,
        "total_points": 190_724,
        "pig_iron_mined": 283_307_908,
        "metal_produced": 50_743_173,
        "kryptonite_mined": 76_619_055,
        "spice_mined": 14_702_883,
        "non_battle_ships_built": 513,
        "battleships_built": 241,
        "fuel_costs": 171_148,
        "colonization_flights": 44,
        "transported_resources_spice": 53_959_209,
        "transported_resources": 147_017_107,
        "spy_missions": 307,
        "recycled_resources_spice": 13_859_130,
        "recycled_resources": 33_543_901,
        "captured_resources_spice": 15_039_985,
        "captured_resources": 32_534_477,
        "involved_battles": 175,
        "initiated_battles": 175,
        "battles_won": 163,
        "battles_lost": 12,
        "units_destroyed_attack": 3,
        "units_lost_attack": 64,
        "alien_attacks": 0,
        "war_emblems_received": 0,
        "synth_energy": 0,
    }
    assert set(stats) == {"start_date", *GAME_STATISTICS_INT_KEYS}


def test_parse_game_statistics_missing_unknown_and_non_overall_sheets() -> None:
    """Missing labels return None; unknown labels and non-overall sheets do not pollute counters."""
    partial = parse_game_statistics(
        "<table><tr><td>battles won:</td><td>10</td></tr><tr><td>Extra foo:</td><td>42</td></tr></table>"
    )
    assert partial["battles_won"] == 10
    assert partial["battles_lost"] is None
    assert partial["start_date"] is None
    assert partial["captured_resources"] is None

    daily_html = _OVERALL_HTML.replace(
        '<option value="overall" selected="selected">Overall</option>\n  <option value="daily">Today</option>',
        '<option value="overall">Overall</option>\n  <option value="daily" selected="selected">Today</option>',
    )
    assert parse_game_statistics(daily_html) == empty_game_statistics()
    assert not has_game_statistics(parse_game_statistics(""))
    assert extract_game_statistics_counters(empty_game_statistics()) is None


def test_bridge_persists_game_statistics_on_existing_reads_into_dashboard_and_plan_eval(pg_dsn: str) -> None:
    """Verify `navigate` and research sync persist `game_statistics` into `meta`, `/dashboard`, and `plan_eval`."""
    bridge = GameApiBridge(db_path=pg_dsn, debug_port=9, log_dir=None)
    try:
        state = _sample_state(T0)
        bridge.ctx.last_state = state
        assert bridge.dashboard(refresh=False)["game_statistics"] is None

        # Sample before `internalStatistics` has ever been read -> no `game_stats` key on `empire_json`.
        assert record_plan_eval_sample(
            bridge.ctx,
            state,
            [],
            active_plan_result=None,
            active_rec=None,
            cfg=StrategyConfig(),
            planner_mode="priority",
            now_ts=T0,
        )

        # 1) Navigate side effect parses `internalStatistics` with no extra page load.
        _process_navigate_side_effects(bridge._facade, "internalStatistics", _OVERALL_HTML)
        bridge.publish_snapshot()
        dash = bridge.dashboard(refresh=False)
        gs_dash = dash["game_statistics"]
        assert isinstance(gs_dash, dict)
        assert gs_dash["battles_won"] == 163
        assert gs_dash["battles_lost"] == 12
        assert gs_dash["units_lost_attack"] == 64
        assert gs_dash["captured_resources"] == 32_534_477
        assert gs_dash["captured_resources_spice"] == 15_039_985
        assert isinstance(gs_dash["read_ts"], float) and gs_dash["read_ts"] > 0.0

        # Sample after `internalStatistics` read carries integer counters under `empire.game_stats`.
        assert record_plan_eval_sample(
            bridge.ctx,
            state,
            [],
            active_plan_result=None,
            active_rec=None,
            cfg=StrategyConfig(),
            planner_mode="priority",
            now_ts=T0 + 600.0,
        )

        # 2) `try_sync_live_research_records` updates persisted `game_statistics` on the same visit.
        updated_html = _OVERALL_HTML.replace("<td>163</td>", "<td>170</td>").replace("<td>12</td>", "<td>14</td>")

        class _FakeClient:
            def __enter__(self) -> _FakeClient:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def navigate_menu(self, action: str, **_kw: object) -> str:
                return updated_html if action == "internalStatistics" else ""

        bridge.ctx.is_browser_port_open = lambda: True  # type: ignore[method-assign]
        bridge.ctx.client_factory = lambda _port: _FakeClient()  # type: ignore[assignment]
        synced, _ = try_sync_live_research_records(bridge._facade)
        assert synced is True
        bridge.publish_snapshot()
        assert bridge.dashboard(refresh=False)["game_statistics"]["battles_won"] == 170  # type: ignore[index]
    finally:
        bridge.close()

    # Verify persistence across database reopen (`meta['game_statistics']` and `plan_eval_samples`).
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=1, max_overflow=0, ensure_ready=False)
    try:
        persisted = gw.get_game_statistics()
        assert persisted is not None
        assert persisted["battles_won"] == 170 and persisted["battles_lost"] == 14
        samples = gw.get_plan_eval_samples(limit=10)
        by_ts = {round(float(s["ts"]), 1): s["empire"] for s in samples}
        assert "game_stats" not in by_ts[round(T0, 1)]
        emp_after = by_ts[round(T0 + 600.0, 1)]
        assert emp_after["game_stats"]["battles_won"] == 163
        assert emp_after["game_stats"]["battles_lost"] == 12
        assert emp_after["game_stats"]["units_lost_attack"] == 64
        assert "start_date" not in emp_after["game_stats"]
    finally:
        gw.close()
