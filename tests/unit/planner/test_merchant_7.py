"""Unit tests for merchant-7: window anchoring, 600s margin, no partial unblock, over-cap probe, last starbase, and Space Pass claim hold."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig, strategy_config_from_dict
from backend.core.merchant_status import (
    MERCHANT_CLOSE_MARGIN_SECONDS,
    MERCHANT_DURATION_SECONDS,
    MERCHANT_OVER_CAP_PROBE_TAG,
    MERCHANT_SHORTEST_UNKNOWN_DURATION_SECONDS,
    apply_merchant_activation,
    apply_merchant_navi_observation,
    apply_merchant_over_cap_probe,
    apply_merchant_page_read,
    is_merchant_expired,
    is_merchant_over_cap_probe,
    is_merchant_window_closed,
    merchant_status_public_view,
    normalize_merchant_status,
    parse_assistant_duration_seconds,
    shortest_duration_for_source,
)
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    game_state_from_dict,
)
from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    TRADE_RES_ID_TO_KEY,
    decode_merchant_target_id,
    expected_trade_receive,
)
from backend.planner.merchant import plan_merchant_actions
from backend.planner.space_pass import (
    CLAIM_HOLD_DEADLINE_BUFFER_SECONDS,
    build_space_pass_claim_hold_summary,
    held_space_pass_task_keys,
    plan_space_pass_claim_actions,
)

_BERLIN = ZoneInfo("Europe/Berlin")
_FIXTURE_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "merchant_7_live_20261126.json"
_DAY = 86_400.0


def _planet(
    pid: int,
    coords: str,
    *,
    pig_iron: int = 0,
    metal: int = 0,
    kryptonite: int = 0,
    spice: int = 0,
    storage: Resources | None = None,
    buildings: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=236,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=storage or Resources(),
        energy=EnergyBalance(produced=5000, used=1000),
        buildings=dict(buildings or {}),
    )


def _state(*planets: PlanetState, now_ts: float = 1_795_691_888.0, speedup: float = 20.0) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=now_ts,
        speedup_factor=speedup,
        active_planet_id=planets[0].planet_id if planets else 0,
        planets=tuple(planets),
    )


@pytest.mark.parametrize("day_shift", [-365 * _DAY, 0.0, 365 * _DAY])
def test_window_source_anchoring_unknown_duration_and_600s_close_margin(day_shift: float) -> None:
    # Base 24 Nov regression anchor: 2026-11-23 20:31:44 UTC -> ends 2026-11-24 20:31:44 UTC
    t0 = 1_795_465_904.0 + day_shift
    assert MERCHANT_CLOSE_MARGIN_SECONDS == 600.0
    assert MERCHANT_SHORTEST_UNKNOWN_DURATION_SECONDS == 24.0 * 3600.0

    # Multi-source explicit duration parsing
    assert parse_assistant_duration_seconds("Assistant pack (24 hours)") == 24.0 * 3600.0
    assert parse_assistant_duration_seconds("Assistant pack (3 days)") == 72.0 * 3600.0
    assert parse_assistant_duration_seconds("Merchant (7d)") == 7.0 * 86_400.0
    for src in ("space_pass", "advent", "event_shop", "transmitter", "menu", "unknown_src"):
        assert shortest_duration_for_source(src) == 24.0 * 3600.0

    # Page read (6h internalTrade refresh) NEVER sets or resets started_ts
    after_read = apply_merchant_page_read(
        None, rates=dict(DEFAULT_TRADE_RATES), fee_detected=False, key_present=True, now_ts=t0 + 6 * 3600.0
    )
    assert after_read["started_ts"] is None
    assert after_read["first_seen_ts"] is None

    # Explicit source activation anchors started_ts + duration_seconds (e.g. transmitter unknown -> 24h)
    ms_tx = apply_merchant_activation(None, source="transmitter", now_ts=t0)
    assert ms_tx["activation_source"] == "transmitter"
    assert ms_tx["started_ts"] == round(t0, 3)
    assert ms_tx["duration_seconds"] == 24.0 * 3600.0
    ends_tx = round(t0 + 24.0 * 3600.0, 3)
    assert ms_tx["ends_ts_estimate"] == ends_tx

    # 6h later page read preserves original transmitter window start/end
    ms_tx_after_read = apply_merchant_page_read(
        ms_tx, rates=dict(DEFAULT_TRADE_RATES), fee_detected=False, key_present=True, now_ts=t0 + 6 * 3600.0
    )
    assert ms_tx_after_read["started_ts"] == round(t0, 3)
    assert ms_tx_after_read["ends_ts_estimate"] == ends_tx

    # 24 Nov expiry regression: still open at -601 s, closed at exact -600 s (and -300 s old gap!)
    assert is_merchant_expired(ms_tx_after_read, now_ts=ends_tx - 601.0) is False
    assert is_merchant_window_closed(ms_tx_after_read, now_ts=ends_tx - 600.0) is True
    assert is_merchant_window_closed(ms_tx_after_read, now_ts=ends_tx - 300.0) is True
    p = _planet(101, "02:380:12", pig_iron=20_000_000)
    assert (
        plan_merchant_actions(
            _state(p, now_ts=ends_tx - 600.0),
            StrategyConfig(merchant_auto=True),
            merchant_status=ms_tx_after_read,
            now_ts=ends_tx - 600.0,
        )
        == []
    )

    # 3-day Space Pass pack stays active past 25h
    ms_3d = apply_merchant_activation(None, source="space_pass", now_ts=t0, duration_seconds=72.0 * 3600.0)
    ms_3d_30h = normalize_merchant_status(
        ms_3d, now_ts=t0 + 30.0 * 3600.0, assistant_pack_claim_ts=t0, assistant_pack_duration_seconds=72.0 * 3600.0
    )
    assert ms_3d_30h["active"] is True
    assert ms_3d_30h["ends_ts_estimate"] == round(t0 + 72.0 * 3600.0, 3)

    # F_Navi absence -> reappearance clears stale over-cap probe & sets menu source
    ms_absent = apply_merchant_navi_observation(
        apply_merchant_over_cap_probe(ms_tx, honored=True, now_ts=t0 + 60.0),
        navi_has_merchant=False,
        now_ts=t0 + 25 * 3600.0,
    )
    assert ms_absent["last_navi_absent_ts"] == round(t0 + 25 * 3600.0, 3)
    ms_reappear = apply_merchant_navi_observation(ms_absent, navi_has_merchant=True, now_ts=t0 + 26 * 3600.0)
    assert ms_reappear["activation_source"] == "menu"
    assert ms_reappear["over_cap_trades_honored"] is None


def test_live_2026_11_26_snapshot_reaches_29_starbases_with_zero_partial_unblock_and_probes_over_cap() -> None:
    raw = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    cfg = strategy_config_from_dict(raw["strategy_config"])
    base_state = game_state_from_dict(raw["state"])
    ai_res = raw["ai_plan_result"]
    snap_ts = float(raw["captured_ts"])
    hub_pid = 12476

    # 1. With unprobed over-cap (Spice=65.14M >= 25.6M storage cap), first cycle emits 1 small probe
    unprobed = apply_merchant_activation(
        None, source="space_pass", now_ts=snap_ts, duration_seconds=MERCHANT_DURATION_SECONDS
    )
    first_acts = plan_merchant_actions(
        base_state,
        cfg,
        merchant_status={**unprobed, "rates": dict(DEFAULT_TRADE_RATES)},
        ai_plan_result=ai_res,
        now_ts=snap_ts,
    )
    probes = [a for a in first_acts if is_merchant_over_cap_probe(a)]
    assert len(probes) == 1
    assert probes[0].priority == "P1"
    assert MERCHANT_OVER_CAP_PROBE_TAG in probes[0].target_name

    # 2. Simulate hour-1 conversion with over_cap_trades_honored=False AND a waiting multi-leg P1 step (NO PARTIAL UNBLOCK):
    # Fusion plant misses an uncoverable 500M Pig iron leg AND 2M Kryptonite leg -> 0 Spice spent on partial unblock,
    # and Hub conversion reaches 29 whole starbases cleanly across recipe-balanced batches (16 + 13).
    wait_fusion = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=hub_pid,
        planet_coords="02:380:12",
        target_id=5,
        target_name="Fusion plant",
        target_level=30,
        cost=Resources(pig_iron=500_000_000, kryptonite=2_000_000),
        missing=Resources(pig_iron=499_948_585, kryptonite=2_000_000),
        reason="Fusion plant 30 waiting",
        executable_now=False,
    )
    probed_no = apply_merchant_over_cap_probe(unprobed, honored=False, now_ts=snap_ts, note="truncated")
    cur = base_state
    starbases_ordered = 0
    spice_spent_on_waiting = 0
    for rnd in range(1, 5):
        acts = plan_merchant_actions(
            cur,
            cfg,
            existing_plan=[wait_fusion] if rnd == 1 else [],
            merchant_status={**probed_no, "rates": dict(DEFAULT_TRADE_RATES)},
            ai_plan_result=ai_res,
            now_ts=snap_ts + rnd * 60.0,
        )
        for act in acts:
            if "Fusion plant" in act.reason:
                spice_spent_on_waiting += act.cost.spice
            if act.planet_id != hub_pid:
                continue
            pair = decode_merchant_target_id(act.target_id)
            assert pair is not None
            fid, tid = pair
            fk, tk = TRADE_RES_ID_TO_KEY[fid], TRADE_RES_ID_TO_KEY[tid]
            give = int(act.target_level or 0)
            recv = expected_trade_receive(give, fid, tid, DEFAULT_TRADE_RATES)
            idx = next(i for i, pl in enumerate(cur.planets) if pl.planet_id == hub_pid)
            hub_pl = cur.planets[idx]
            # Confirm 95% Metal storage cap is respected and Kryptonite never runs ahead of paired Metal
            if tk in ("metal", "kryptonite"):
                cap = getattr(hub_pl.storage, tk)
                assert getattr(hub_pl.resources, tk) + recv <= int(cap * 0.95)
            new_res = replace(
                hub_pl.resources,
                **{fk: max(0, getattr(hub_pl.resources, fk) - give), tk: getattr(hub_pl.resources, tk) + recv},
            )
            pls = list(cur.planets)
            pls[idx] = replace(hub_pl, resources=new_res)
            cur = replace(cur, planets=tuple(pls))
        hub_now = next(pl for pl in cur.planets if pl.planet_id == hub_pid)
        can_order = min(
            hub_now.resources.metal // 3_000_000,
            hub_now.resources.kryptonite // 2_000_000,
            hub_now.resources.spice // 500_000,
        )
        if can_order > 0:
            starbases_ordered += can_order
            idx = next(i for i, pl in enumerate(cur.planets) if pl.planet_id == hub_pid)
            hub_pl = cur.planets[idx]
            new_res = replace(
                hub_pl.resources,
                metal=hub_pl.resources.metal - can_order * 3_000_000,
                kryptonite=hub_pl.resources.kryptonite - can_order * 2_000_000,
                spice=hub_pl.resources.spice - can_order * 500_000,
            )
            pls = list(cur.planets)
            pls[idx] = replace(hub_pl, resources=new_res)
            cur = replace(cur, planets=tuple(pls))
        elif not acts:
            break

    assert spice_spent_on_waiting == 0
    assert starbases_ordered == 29

    # 3. With over_cap_trades_honored=True, Metal 95% storage ceiling is lifted cleanly
    probed_yes = apply_merchant_over_cap_probe(unprobed, honored=True, now_ts=snap_ts, note="honored")
    acts_uncapped = plan_merchant_actions(
        base_state,
        cfg,
        merchant_status={**probed_yes, "rates": dict(DEFAULT_TRADE_RATES)},
        ai_plan_result=ai_res,
        now_ts=snap_ts + 60.0,
    )
    m_buy = next(
        a for a in acts_uncapped if a.planet_id == hub_pid and decode_merchant_target_id(a.target_id) == (4, 2)
    )
    m_recv = expected_trade_receive(int(m_buy.target_level or 0), 4, 2, DEFAULT_TRADE_RATES)
    assert 11_349_214 + m_recv > 51_200_000  # Lifted beyond Metal storage cap!


def test_last_whole_starbase_allows_below_min_trade_floor_when_floor_n_increases() -> None:
    now = 1_795_691_888.0
    ms = apply_merchant_activation(None, source="space_pass", now_ts=now)
    ms["rates"] = dict(DEFAULT_TRADE_RATES)
    cfg = StrategyConfig(
        merchant_auto=True, merchant_recipe_balance=True, merchant_spice_reserve=2_000_000, merchant_min_trade=3_000_000
    )

    # Hub has 30.015M M (10.005 s16), 19.8M K (9.90 s16), 7.0725M S (5.0725M conv -> 10.005 s16).
    # Buying 210k Kryptonite costs ~70,000 Spice (< 500k min_trade), yet completes the 10th whole starbase!
    hub = _planet(
        101, "02:380:12", metal=30_015_000, kryptonite=19_800_000, spice=7_072_500, buildings={"b8": 12, "b9": 13}
    )
    acts = plan_merchant_actions(_state(hub, now_ts=now), cfg, merchant_status=ms, now_ts=now + 60.0)
    assert len(acts) == 1
    assert decode_merchant_target_id(acts[0].target_id) == (4, 3)
    assert int(acts[0].target_level or 0) < 500_000
    recv_k = expected_trade_receive(int(acts[0].target_level or 0), 4, 3, DEFAULT_TRADE_RATES)
    assert (19_800_000 + recv_k) // 2_000_000 == 10


@pytest.mark.parametrize("day_shift", [-365 * _DAY, 0.0, 365 * _DAY])
def test_space_pass_claim_hold_capacity_deadline_and_instant_rewards(day_shift: float) -> None:
    base_now = datetime(2026, 11, 22, 12, 0, tzinfo=_BERLIN).timestamp() + day_shift
    # Period spans +4 days from base_now -> end is > 36h away even at +/-365d
    end_dt = datetime.fromtimestamp(base_now, tz=_BERLIN)
    end_day_str = f"{end_dt.day}. -> {(end_dt.day + 4) if end_dt.day <= 24 else 28}. {end_dt.strftime('%B')}"
    # Build exact dynamic ISO date range (+4 days) so +/-365d month boundaries work identically
    from datetime import timedelta

    end_cal = datetime.fromtimestamp(base_now, tz=_BERLIN).date() + timedelta(days=4)
    period_iso = f"{end_dt.date().isoformat()} - {end_cal.isoformat()}"
    pass_end_sec = 7 * 86_400

    # Live Hub b9=13, b17=2, b12=9 (51.2M -> 16.21 s16), b13=10 (102.4M -> 48.64 s16), 20x speed -> ~55 yard/d + 16.2 WH = ~71.2 cap
    hub_low = _planet(
        12476,
        "02:380:12",
        metal=11_349_214,
        kryptonite=7_070_658,
        spice=65_139_908,
        storage=Resources(metal=51_200_000, kryptonite=102_400_000, spice=25_600_000),
        buildings={"b8": 12, "b9": 13, "b12": 9, "b13": 10, "b14": 8, "b17": 2},
    )
    tasks = [
        {
            "period": period_iso,
            "name": "Spacia-Raid",
            "done": 100,
            "goal": 100,
            "free_collected": False,
            "free_rewards": ["Assistant pack (24 hours)", "100x mentoring stars"],
            "controls": [{"index": 0, "row": "free", "forbidden": False}],
        },
        {
            "period": period_iso,
            "name": "Instant-Boss",
            "done": 20,
            "goal": 20,
            "free_collected": False,
            "free_rewards": ["200x Transmitter free-spins"],
            "controls": [{"index": 0, "row": "free", "forbidden": False}],
        },
    ]
    sp_status = {
        "read_ts": base_now,
        "runtime": {"text": "07:00:00:00", "seconds": pass_end_sec},
        "tasks": tasks,
        "claimed_keys": [],
        "attempted_claims": {},
    }
    cfg = StrategyConfig()

    # 1. Convertible (~28.8) < 80% of ~71.2 window capacity AND > 36h before deadline -> holds Assistant, emits Instant!
    acts = plan_space_pass_claim_actions(
        _state(hub_low, now_ts=base_now), cfg, space_pass_status=sp_status, now_ts=base_now
    )
    assert [a.target_name for a in acts] == ["Instant-Boss"]
    assert f"{period_iso.lower()}|spacia-raid" in held_space_pass_task_keys(
        _state(hub_low, now_ts=base_now), cfg, space_pass_status=sp_status, now_ts=base_now
    )

    # Dashboard hold summary reports exact N (~71.2) and M (~16.2 for b12 L9->L10)
    hold_sum = build_space_pass_claim_hold_summary(
        _state(hub_low, now_ts=base_now), cfg, space_pass_status=sp_status, now_ts=base_now
    )
    assert hold_sum is not None and hold_sum["held"] is True
    assert hold_sum["next_metal_wh_starbases_added"] == pytest.approx(16.213, abs=0.05)
    assert "one more Metal warehouse level would add 16.2" in str(hold_sum["dashboard_line"])
    assert hold_sum["latest_claim_utc"] is not None

    # 2. Stock reaches >= 80% (~60 starbases worth of Spice) while Merchant inactive -> releases Assistant pack!
    hub_high = replace(hub_low, resources=replace(hub_low.resources, spice=140_000_000))
    acts_ready = plan_space_pass_claim_actions(
        _state(hub_high, now_ts=base_now), cfg, space_pass_status=sp_status, now_ts=base_now
    )
    assert {a.target_name for a in acts_ready} == {"Spacia-Raid", "Instant-Boss"}

    # Even with >= 80% stock, active Merchant window holds Assistant pack (never double-claims)
    acts_active_m = plan_space_pass_claim_actions(
        _state(hub_high, now_ts=base_now),
        cfg,
        space_pass_status=sp_status,
        merchant_status=apply_merchant_activation(None, source="space_pass", now_ts=base_now),
        now_ts=base_now,
    )
    assert [a.target_name for a in acts_active_m] == ["Instant-Boss"]

    # 3. Within 36h of deadline (end_cal + 1d midnight minus 35h) -> releases Assistant pack even on low stock!
    end_midnight = (datetime.combine(end_cal, datetime.min.time(), tzinfo=_BERLIN) + timedelta(days=1)).timestamp()
    near_deadline = end_midnight - CLAIM_HOLD_DEADLINE_BUFFER_SECONDS + 60.0
    acts_deadline = plan_space_pass_claim_actions(
        _state(hub_low, now_ts=near_deadline), cfg, space_pass_status=sp_status, now_ts=near_deadline
    )
    assert {a.target_name for a in acts_deadline} == {"Spacia-Raid", "Instant-Boss"}
    assert end_day_str  # format sanity
