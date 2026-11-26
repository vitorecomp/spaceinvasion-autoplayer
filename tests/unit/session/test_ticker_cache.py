"""Regression tests for `ticker-cache`: post-build `#ress` poisoning, partial rate merge, and smelting-slope auto-heal."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.parsing.overview import parse_planets_overview_json, parse_ticker_rates
from backend.runtime.bridge import GameApiBridge
from backend.session.client import GameBrowserClient

_PAGES_DIR = Path(__file__).resolve().parents[2] / "goldens" / "pages"
_FULL_RATES_ON: dict[str, int] = {
    "resource1": 100,
    "resource2": 100,
    "resource3": 100,
    "resource4": 100,
    "resource5": 100,
}


def _make_bridge(tmp_path: Path) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=4), cfg_path)
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def _load_golden_overview() -> GameState:
    raw_json = (_PAGES_DIR / "planets_overview.json").read_text(encoding="utf-8")
    return replace(parse_planets_overview_json(raw_json), active_planet_id=20001, speedup_factor=20.0)


def _read_snapshot_against_page(
    overview: GameState,
    *,
    main_url: str,
    page_html: str,
    include_home: bool = False,
) -> GameState:
    driver = MagicMock()
    driver.execute_script.return_value = main_url
    driver.page_source = page_html
    client = GameBrowserClient(driver, min_nav_delay=(0.0, 0.0))
    with (
        patch.object(client, "ensure_in_game"),
        patch.object(client, "read_planets_overview", return_value=overview),
        patch.object(client, "read_menu_status", return_value=({}, 500_000, 12)),
        patch.object(client, "_switch_frame"),
    ):
        return client.read_full_snapshot(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=include_home,
            return_home=False,
        )


def _make_live_like_state(
    *,
    ts: float,
    tf_metal: int,
    c12500_metal: int,
    gg_metal: int,
    td_metal: int,
) -> GameState:
    p_tf = PlanetState(
        planet_id=12484,
        name="#TF Planet",
        coords="02:381:04",
        planet_type="normal",
        temperature=24,
        fields_used=180,
        fields_max=260,
        resources=Resources(4_700_000, tf_metal, 960_000, 368_000),
        storage=Resources(51_200_000, 25_600_000, 25_600_000, 25_600_000),
        energy=EnergyBalance(13_164, 12_829),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 19, "b5": 28},
    )
    p_12500 = PlanetState(
        planet_id=12500,
        name="Colony",
        coords="02:382:04",
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=240,
        resources=Resources(0, c12500_metal, 41_000, 33_600),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(572, 407),
        buildings={"b1": 9, "b2": 16, "b3": 10, "b4": 0, "b5": 11},
    )
    p_gg = PlanetState(
        planet_id=12487,
        name="#GG Planet",
        coords="02:381:07",
        planet_type="normal",
        temperature=15,
        fields_used=170,
        fields_max=250,
        resources=Resources(3_600_000, gg_metal, 2_900_000, 1_400_000),
        storage=Resources(51_200_000, 25_600_000, 25_600_000, 25_600_000),
        energy=EnergyBalance(13_164, 11_495),
        buildings={"b1": 28, "b2": 25, "b3": 25, "b4": 18, "b5": 28},
    )
    p_td = PlanetState(
        planet_id=12488,
        name="#TD Planet",
        coords="02:381:08",
        planet_type="normal",
        temperature=12,
        fields_used=175,
        fields_max=255,
        resources=Resources(500_000, td_metal, 400_000, 30_000),
        storage=Resources(51_200_000, 25_600_000, 25_600_000, 25_600_000),
        energy=EnergyBalance(13_164, 10_845),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 18, "b5": 27},
    )
    return GameState(
        universe_id=31,
        user_id=900001,
        nickname="GoldenPilot",
        timestamp=ts,
        planets=(p_tf, p_12500, p_gg, p_td),
        active_planet_id=12484,
        researches={"r1": 15, "r2": 10},
        speedup_factor=20.0,
    )


def test_post_build_page_pair_preserves_cached_rates_and_never_wipes_r1_to_r5(tmp_path: Path) -> None:
    """Real saved page pair (post-BUILD `internalBuildItem` + next `planets_overview`) must not poison `resource2`."""
    overview = _load_golden_overview()
    buildings_body = (_PAGES_DIR / "buildings.html").read_text(encoding="utf-8")
    economy_body = (_PAGES_DIR / "economy.html").read_text(encoding="utf-8")

    # Page 1a: saved buildings page rendered as post-BUILD `internalBuildItem` with zeroed hidden `#ress` inputs.
    post_build_zero_ress = buildings_body.replace(
        "<body>",
        (
            "<body>\n"
            '<form name="ress" id="ress" style="display:none;">'
            '<input type="hidden" id="roheisen" value="0"/>'
            '<input type="hidden" id="metall" value="0"/>'
            '<input type="hidden" id="kryptonit" value="0"/>'
            '<input type="hidden" id="spice" value="0"/>'
            "</form>"
        ),
        1,
    )
    # Page 1b: post-BUILD `internalBuildItem` where only `#metall` is 0 while `#roheisen` is non-zero.
    post_build_partial_ress = post_build_zero_ress.replace(
        '<input type="hidden" id="roheisen" value="0"/>',
        '<input type="hidden" id="roheisen" value="29.13"/>',
        1,
    )
    # Page 1c: post-Calculate `internalEconomy` whose header `#ress` still carries pre-POST `#metall=0` while select=100%.
    post_econ_stale_header = economy_body.replace(
        "<body>",
        (
            "<body>\n"
            '<form name="ress" id="ress" style="display:none;">'
            '<input type="hidden" id="roheisen" value="29.13"/>'
            '<input type="hidden" id="metall" value="0"/>'
            "</form>"
        ),
        1,
    )
    assert parse_ticker_rates(post_build_zero_ress)["metal"] == 0.0
    assert parse_ticker_rates(post_build_partial_ress)["metal"] == 0.0
    assert parse_ticker_rates(post_econ_stale_header)["metal"] == 0.0

    bridge = _make_bridge(tmp_path)
    try:
        bridge.ctx.economy_rates[20001] = dict(_FULL_RATES_ON)
        assert bridge.ctx.db is not None
        bridge.ctx.db.save_economy_rates(20001, "03:120:07", dict(_FULL_RATES_ON))

        for main_url, html in (
            (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildItem&buildingID=5&sid=test",
                post_build_zero_ress,
            ),
            (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildItem&buildingID=5&sid=test",
                post_build_partial_ress,
            ),
            (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildItem&buildShip=1&sid=test",
                post_build_partial_ress,
            ),
            (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalEconomy&sid=test",
                post_econ_stale_header,
            ),
        ):
            snap = _read_snapshot_against_page(overview, main_url=main_url, page_html=html, include_home=False)
            assert snap.planets[0].economy_rates == {}, f"Unexpected passive rate write on {main_url}"
            recorded = bridge.state_cache.record_state(snap, fetched_buildings=False, fetched_home=False)
            assert recorded.planets[0].economy_rates == _FULL_RATES_ON
            assert bridge.ctx.economy_rates[20001] == _FULL_RATES_ON
            assert bridge.ctx.db.get_all_economy_rates()[20001] == _FULL_RATES_ON
    finally:
        bridge.close()


def test_home_live_ticker_heals_poisoned_cache_and_merges_without_wiping_other_resources(tmp_path: Path) -> None:
    """Saved `home.html` with live `#metall > 0` heals poisoned `resource2=0`, preserves partial rates, and merges `0%`."""
    overview = _load_golden_overview()
    home_html = (_PAGES_DIR / "home.html").read_text(encoding="utf-8")
    home_url = "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=goldensid0001"
    assert parse_ticker_rates(home_html)["metal"] > 0.0

    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        # 1) Poisoned `{"resource2": 0}` heals to `100` on next live `internalHome` overview.
        bridge.ctx.economy_rates[20001] = {"resource2": 0}
        bridge.ctx.db.save_economy_rates(20001, "03:120:07", {"resource2": 0})
        snap_on = _read_snapshot_against_page(overview, main_url=home_url, page_html=home_html, include_home=True)
        assert snap_on.planets[0].economy_rates.get("resource2") == 100
        rec_on = bridge.state_cache.record_state(snap_on, fetched_buildings=False, fetched_home=True)
        assert rec_on.planets[0].economy_rates["resource2"] == 100
        assert bridge.ctx.db.get_all_economy_rates()[20001]["resource2"] == 100

        # 2) Partial throttle (`50%`) is preserved when passive positive ticker arrives.
        partial_rates = {**_FULL_RATES_ON, "resource2": 50}
        bridge.ctx.economy_rates[20001] = dict(partial_rates)
        bridge.ctx.db.save_economy_rates(20001, "03:120:07", dict(partial_rates))
        rec_partial = bridge.state_cache.record_state(snap_on, fetched_buildings=False, fetched_home=True)
        assert rec_partial.planets[0].economy_rates == partial_rates

        # 3) Genuine OFF furnace on live `internalHome` (`#roheisen > 0`, `#metall = 0`) merges without wiping r1..r5.
        home_off = home_html.replace(
            '<input type="hidden" id="metall" value="4.5"/>', '<input type="hidden" id="metall" value="0"/>'
        )
        bridge.ctx.economy_rates[20001] = dict(_FULL_RATES_ON)
        bridge.ctx.db.save_economy_rates(20001, "03:120:07", dict(_FULL_RATES_ON))
        snap_off = _read_snapshot_against_page(overview, main_url=home_url, page_html=home_off, include_home=True)
        assert snap_off.planets[0].economy_rates == {"resource2": 0}
        rec_off = bridge.state_cache.record_state(snap_off, fetched_buildings=False, fetched_home=True)
        expected_off = {**_FULL_RATES_ON, "resource2": 0}
        assert rec_off.planets[0].economy_rates == expected_off
        assert bridge.ctx.db.get_all_economy_rates()[20001] == expected_off

        # 4) Blank all-zero `<form id="ress">` even on `internalHome` must NOT flip a known rate to 0.
        home_blank = (
            home_off.replace('id="roheisen" value="29.13"', 'id="roheisen" value="0"')
            .replace('id="kryptonit" value="11.02"', 'id="kryptonit" value="0"')
            .replace('id="spice" value="6.75"', 'id="spice" value="0"')
        )
        bridge.ctx.economy_rates[20001] = dict(_FULL_RATES_ON)
        snap_blank = _read_snapshot_against_page(overview, main_url=home_url, page_html=home_blank, include_home=True)
        assert snap_blank.planets[0].economy_rates == {}
    finally:
        bridge.close()


@pytest.mark.parametrize("clock_offset_s", [0.0, -365.0 * 86400.0, 365.0 * 86400.0])
def test_smelting_slope_heals_tf_and_12500_without_extra_reads_and_ignores_off_planets_and_spikes(
    tmp_path: Path,
    clock_offset_s: float,
) -> None:
    """Normal `F_planets` polls auto-heal `#TF` & `12500` after 2 steady smelting intervals; OFF planets stay 0."""
    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        seed_rates = {
            12484: ("02:381:04", {"resource2": 0}),
            12500: ("02:382:04", {"resource2": 0}),
            12487: ("02:381:07", {"resource2": 0}),
            12488: ("02:381:08", {**_FULL_RATES_ON, "resource2": 0}),
        }
        for pid, (coords, rates) in seed_rates.items():
            bridge.ctx.economy_rates[pid] = dict(rates)
            bridge.ctx.db.save_economy_rates(pid, coords, dict(rates))

        t0 = 1_795_660_000.0 + clock_offset_s
        # Poll 0: baseline stock readings.
        st0 = _make_live_like_state(ts=t0, tf_metal=500_000, c12500_metal=58_000, gg_metal=555_122, td_metal=6_455)
        rec0 = bridge.state_cache.record_state(st0)
        assert all(p.economy_rates["resource2"] == 0 for p in rec0.planets)

        # Poll 1 (+120s): #TF +7,013 (+210.4k/h), 12500 +337 (+10.1k/h), #GG flat, #TD gets +5,000 raid arrival.
        st1 = _make_live_like_state(
            ts=t0 + 120.0,
            tf_metal=507_013,
            c12500_metal=58_337,
            gg_metal=555_122,
            td_metal=11_455,
        )
        rec1 = bridge.state_cache.record_state(st1)
        # Single interval must NOT heal yet (prevents single-tick transport/raid false positive).
        assert all(p.economy_rates["resource2"] == 0 for p in rec1.planets)

        # Poll 2 (+240s): #TF +7,014 (+210.4k/h), 12500 +337 (+10.1k/h), #GG gets +2,500,000 transport spike, #TD flat.
        st2 = _make_live_like_state(
            ts=t0 + 240.0,
            tf_metal=514_027,
            c12500_metal=58_674,
            gg_metal=3_055_122,
            td_metal=11_455,
        )
        rec2 = bridge.state_cache.record_state(st2)
        by_pid = {p.planet_id: p.economy_rates for p in rec2.planets}
        db_rates = bridge.ctx.db.get_all_economy_rates()

        # #TF and 12500 automatically healed to 100 in memory and PG; #GG and #TD remain 0.
        assert by_pid[12484]["resource2"] == 100
        assert db_rates[12484]["resource2"] == 100
        assert by_pid[12500]["resource2"] == 100
        assert db_rates[12500]["resource2"] == 100
        assert by_pid[12487]["resource2"] == 0
        assert db_rates[12487]["resource2"] == 0
        assert by_pid[12488] == {**_FULL_RATES_ON, "resource2": 0}
        assert db_rates[12488] == {**_FULL_RATES_ON, "resource2": 0}

        # Stock-contradiction guard: a known-ON planet actively smelting Metal refuses a spurious partial `{"resource2": 0}`.
        bridge.ctx.economy_rates[12484] = dict(_FULL_RATES_ON)
        st3 = _make_live_like_state(
            ts=t0 + 360.0,
            tf_metal=521_040,
            c12500_metal=59_011,
            gg_metal=3_055_122,
            td_metal=11_455,
        )
        st3_poisoned = replace(
            st3,
            planets=tuple(
                replace(p, economy_rates={"resource2": 0}) if p.planet_id == 12484 else p for p in st3.planets
            ),
        )
        rec3 = bridge.state_cache.record_state(st3_poisoned)
        tf3 = next(p for p in rec3.planets if p.planet_id == 12484)
        assert tf3.economy_rates == _FULL_RATES_ON
    finally:
        bridge.close()


def test_refresh_cached_economy_after_sync_economy_does_not_revert_to_stale_last_state(tmp_path: Path) -> None:
    """`refresh_cached_economy(ctx.last_state)` must project updated `ctx.economy_rates`, never revert to stale `last_state`."""
    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        bridge.ctx.economy_rates[12484] = {"resource2": 0}
        bridge.ctx.db.save_economy_rates(12484, "02:381:04", {"resource2": 0})
        st0 = _make_live_like_state(
            ts=1_795_660_000.0, tf_metal=500_000, c12500_metal=58_000, gg_metal=555_122, td_metal=6_455
        )
        bridge.state_cache.record_state(st0)
        assert bridge.ctx.last_state is not None
        assert bridge.ctx.last_state.planets[0].economy_rates == {"resource2": 0}

        # Simulate `sync_economy` writing full authoritative rates and refreshing cached `ctx.last_state`.
        bridge.ctx.economy_rates[12484] = dict(_FULL_RATES_ON)
        bridge.ctx.db.save_economy_rates(12484, "02:381:04", dict(_FULL_RATES_ON))
        refreshed = bridge.state_cache.refresh_cached_economy(bridge.ctx.last_state)
        assert refreshed.planets[0].economy_rates == _FULL_RATES_ON
        assert bridge.ctx.economy_rates[12484] == _FULL_RATES_ON
        assert bridge.ctx.db.get_all_economy_rates()[12484] == _FULL_RATES_ON
    finally:
        bridge.close()
