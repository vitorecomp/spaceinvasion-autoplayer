"""Unit tests for Merchant window close (`-600 s`), post-end single `menu_refresh` (`+60 s`), and no-alert open failures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time

import pytest

from backend.core.merchant_status import (
    MERCHANT_CLOSE_MARGIN_SECONDS,
    MERCHANT_DURATION_SECONDS,
    MERCHANT_END_MENU_REFRESH_DELAY_SECONDS,
    MERCHANT_STATUS_META_KEY,
    normalize_merchant_status,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.trade import DEFAULT_TRADE_RATES, encode_merchant_target_id
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.merchant_status import (
    get_merchant_status,
    is_merchant_post_end_open_failure,
    recheck_merchant_after_space_pass_read,
    record_merchant_navi_observation,
    record_merchant_trade_outcome,
    sync_merchant_status_if_due,
)
from backend.session.executor import ActionExecutor, ExecutionResult

# 2026-11-23 20:31:44 UTC -> ends 2026-11-24 20:31:44 UTC
CLAIM_TS = 1_795_465_904.0
ENDS_TS = CLAIM_TS + MERCHANT_DURATION_SECONDS
GATE_TS = ENDS_TS + 54.0  # 20:32:38 UTC
SWEEP_FAIL_TS = ENDS_TS + 249.0  # 20:35:53 UTC


@dataclass(frozen=True)
class _FakeMenuSnap:
    before_html: str
    after_html: str


class _SpyBrowserClient:
    """Minimal browser client stub that records every `navigate_menu` and `refresh_menu_frame` call."""

    def __init__(self, *, after_links_has_merchant: bool) -> None:
        self.after_links_has_merchant = after_links_has_merchant
        self.driver: object = object()
        self.navigate_calls: list[str] = []
        self.refresh_calls: int = 0

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        self.navigate_calls.append(f"{action}:{priority}")
        raise AssertionError(f"Unexpected navigate_menu({action!r}) call after window close")

    def refresh_menu_frame(self, *, priority: str = "interactive") -> _FakeMenuSnap:
        self.refresh_calls += 1
        trade_link = (
            '<a href="indexInternal.es?action=internalTrade">Merchant</a>' if self.after_links_has_merchant else ""
        )
        return _FakeMenuSnap(
            before_html='<a href="indexInternal.es?action=internalHome">Overview</a>',
            after_html=f'<a href="indexInternal.es?action=internalHome">Overview</a>{trade_link}',
        )


def _sample_state(merchant_status: dict[str, object] | None = None) -> GameState:
    planet = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=300,
        resources=Resources(pig_iron=4_928_861, metal=100_000, kryptonite=100_000, spice=500_000),
        storage=Resources(pig_iron=100_000_000, metal=100_000_000, kryptonite=100_000_000, spice=100_000_000),
        energy=EnergyBalance(produced=5000, used=1000),
        buildings={"b1": 20},
    )
    raid_stats: dict[str, object] = {}
    if merchant_status is not None:
        raid_stats["merchant_status"] = merchant_status
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=ENDS_TS - 300.0,
        speedup_factor=1.0,
        active_planet_id=12476,
        planets=(planet,),
        raid_stats=raid_stats,
    )


def _sweep_action(amount: int = 4_428_861) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=encode_merchant_target_id(1, 2),
        target_name="Pig iron -> Metal (bulk)",
        target_level=amount,
        cost=Resources(pig_iron=amount),
        reason=f"Merchant: {amount:,} Pig iron -> Metal at [02:380:12] (final sweep)",
        executable_now=True,
    )


def _active_window() -> dict[str, object]:
    return normalize_merchant_status(
        {
            "active": True,
            "navi_has_merchant": True,
            "first_seen_ts": CLAIM_TS,
            "last_seen_ts": CLAIM_TS + 3600.0,
            "started_ts": CLAIM_TS,
            "assistant_pack_claim_ts": CLAIM_TS,
            "last_read_ts": CLAIM_TS + 3600.0,
            "rates": dict(DEFAULT_TRADE_RATES),
        },
        now_ts=CLAIM_TS + 3600.0,
        assistant_pack_claim_ts=CLAIM_TS,
    )


@pytest.mark.parametrize("dry_run", [False, True])
def test_executor_refuses_merchant_trade_at_close_margin_without_clicks(
    dry_run: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ms = _active_window()
    client = _SpyBrowserClient(after_links_has_merchant=True)
    executor = ActionExecutor(dry_run=dry_run)
    action = _sweep_action()

    # Exact cutoff: ends - 600 s (20:21:44 UTC), -300 s, and post-end 20:32:38 / 20:35:53 UTC all refuse with zero clicks.
    for ts in (ENDS_TS - MERCHANT_CLOSE_MARGIN_SECONDS, ENDS_TS - 300.0, GATE_TS, SWEEP_FAIL_TS):
        monkeypatch.setattr(time, "time", lambda _ts=ts: _ts)
        res = executor.execute_action(client, _sample_state(ms), action)  # type: ignore[arg-type]
        assert res.executed is False
        assert res.validated is False
        assert res.message == "Merchant window closed"
        assert res.validation_error == "Merchant window closed"
        assert res.details is not None and res.details.get("window_closed") is True
        assert client.navigate_calls == []
        assert client.refresh_calls == 0


def _seed_active_window(bridge: GameApiBridge) -> None:
    assert bridge.ctx.db is not None
    bridge.ctx.db.record_action(
        source="commander",
        command="space_pass_claim",
        action=PlannedAction(
            priority="P2",
            kind="SPACE_PASS_CLAIM",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Assistant Milestone 1",
            reason="Claim Assistant pack",
            executable_now=True,
        ),
        executed=True,
        dry_run=False,
        message="Claimed Assistant pack",
        details={"task": {"free_rewards": ["1x Assistant pack (24h)"]}},
        ts=CLAIM_TS,
    )
    record_merchant_navi_observation(bridge.ctx, navi_has_merchant=True, now_ts=CLAIM_TS + 60.0)


def test_post_end_open_failure_and_refusal_raise_no_alert_and_no_cooldown(
    tmp_path: Path,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: SWEEP_FAIL_TS)
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        _seed_active_window(bridge)

        # 1. Exact 20:35:53 UTC stale-link "no such element" failure on 4,428,861 Pig iron sweep trade
        stale_fail = ExecutionResult(
            executed=False,
            dry_run=False,
            action=_sweep_action(4_428_861),
            message="Failed to open internalTrade on planet 12476: no such element",
            validated=False,
            validation_error="Failed to open internalTrade on planet 12476: no such element",
            details={"planet_id": 12476, "from": 1, "to": 2, "amount": 4_428_861, "before": None},
        )
        prev = get_merchant_status(bridge.ctx, now_ts=SWEEP_FAIL_TS)
        assert is_merchant_post_end_open_failure(prev, stale_fail, now_ts=SWEEP_FAIL_TS) is True

        saved = record_merchant_trade_outcome(bridge.ctx, stale_fail, dry_run=False, now_ts=SWEEP_FAIL_TS)
        assert saved is not None
        assert saved["active"] is False
        assert saved["navi_has_merchant"] is False
        assert saved["cooldown_until_ts"] is None
        assert saved["last_error"] == ""

        # Lifecycle validation notification path also suppresses alerts for post-end open failures.
        assert bridge.lifecycle.record_action_validation_notification_locked("merchant_trade", stale_fail) is None
        assert bridge.ctx.db.get_notifications(status=None, limit=50) == []
    finally:
        bridge.close()

    # 2. Mid-window genuine trade failure (before ends - 120 s, page opened) STILL alerts + sets cooldown.
    mid_ts = CLAIM_TS + 7200.0
    monkeypatch.setattr(time, "time", lambda: mid_ts)
    bridge_mid = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge_mid.ctx.db is not None
        bridge_mid.ctx.db.save_meta_json(MERCHANT_STATUS_META_KEY, _active_window())
    finally:
        bridge_mid.close()

    bridge_mid2 = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge_mid2.ctx.db is not None
        live_fail = ExecutionResult(
            executed=False,
            dry_run=False,
            action=_sweep_action(1_200_000),
            message="Aborted by fee guard",
            validated=False,
            validation_error="Aborted by fee guard",
            details={"planet_id": 12476, "from": 1, "to": 2, "amount": 1_200_000, "before": {"key_present": True}},
        )
        saved_mid = record_merchant_trade_outcome(bridge_mid2.ctx, live_fail, dry_run=False, now_ts=mid_ts)
        assert saved_mid is not None
        assert saved_mid["active"] is False
        assert saved_mid["cooldown_until_ts"] is not None
        assert float(saved_mid["cooldown_until_ts"]) > mid_ts
        notifs = bridge_mid2.ctx.db.get_notifications(status=None, limit=50)
        assert any(n.get("category") == "merchant" for n in notifs)
    finally:
        bridge_mid2.close()


def test_post_end_single_menu_refresh_and_space_pass_recheck(
    tmp_path: Path,
    pg_dsn: str,
) -> None:
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        _seed_active_window(bridge)

        # Between ends - 120 s and ends + 59 s: zero menu_refresh and zero internalTrade loads.
        client_gone = _SpyBrowserClient(after_links_has_merchant=False)
        assert (
            sync_merchant_status_if_due(
                bridge.ctx, client_gone, None, priority="normal", now_ts=ENDS_TS - MERCHANT_CLOSE_MARGIN_SECONDS
            )
            is False
        )
        assert sync_merchant_status_if_due(bridge.ctx, client_gone, None, priority="normal", now_ts=GATE_TS) is False
        assert client_gone.refresh_calls == 0
        assert client_gone.navigate_calls == []
        assert get_merchant_status(bridge.ctx, now_ts=GATE_TS)["active"] is False

        # At ends + 60 s: exactly ONE menu_refresh; link gone -> inactive, no repeat refreshes.
        refresh_ts = ENDS_TS + MERCHANT_END_MENU_REFRESH_DELAY_SECONDS
        assert sync_merchant_status_if_due(bridge.ctx, client_gone, None, priority="normal", now_ts=refresh_ts) is True
        assert client_gone.refresh_calls == 1
        st_gone = get_merchant_status(bridge.ctx, now_ts=refresh_ts + 1.0)
        assert st_gone["active"] is False
        assert st_gone["navi_has_merchant"] is False

        assert (
            sync_merchant_status_if_due(bridge.ctx, client_gone, None, priority="normal", now_ts=refresh_ts + 300.0)
            is False
        )
        assert client_gone.refresh_calls == 1
        # Space Pass next-day recheck does not run when link was already confirmed gone.
        assert (
            recheck_merchant_after_space_pass_read(
                bridge.ctx, client_gone, priority="normal", now_ts=refresh_ts + 24 * 3600.0
            )
            is False
        )
        assert client_gone.refresh_calls == 1

        # Reset DB row for Case B (fresh bridge will load it into cache on boot)
        bridge.ctx.db.save_meta_json(MERCHANT_STATUS_META_KEY, _active_window())
    finally:
        bridge.close()

    bridge2 = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        client_linger = _SpyBrowserClient(after_links_has_merchant=True)
        refresh_ts = ENDS_TS + MERCHANT_END_MENU_REFRESH_DELAY_SECONDS
        assert (
            sync_merchant_status_if_due(bridge2.ctx, client_linger, None, priority="normal", now_ts=refresh_ts) is True
        )
        assert client_linger.refresh_calls == 1
        st_linger = get_merchant_status(bridge2.ctx, now_ts=refresh_ts + 1.0)
        assert st_linger["active"] is False
        assert st_linger["navi_has_merchant"] is True

        # Subsequent sync ticks and immediate same-tick Space Pass read do NOT repeat menu_refresh.
        assert (
            sync_merchant_status_if_due(bridge2.ctx, client_linger, None, priority="normal", now_ts=refresh_ts + 300.0)
            is False
        )
        assert (
            recheck_merchant_after_space_pass_read(
                bridge2.ctx, client_linger, priority="normal", now_ts=refresh_ts + 10.0
            )
            is False
        )
        assert client_linger.refresh_calls == 1

        # Next daily Space Pass read (24h later): re-checks menu_refresh once and sees link now gone!
        client_linger.after_links_has_merchant = False
        next_day = refresh_ts + 24 * 3600.0
        assert (
            recheck_merchant_after_space_pass_read(bridge2.ctx, client_linger, priority="normal", now_ts=next_day)
            is True
        )
        assert client_linger.refresh_calls == 2
        assert get_merchant_status(bridge2.ctx, now_ts=next_day + 1.0)["navi_has_merchant"] is False
    finally:
        bridge2.close()


def test_post_end_menu_refresh_reactivates_when_newer_claim_exists(
    tmp_path: Path,
    pg_dsn: str,
) -> None:
    bridge = GameApiBridge(db_url=pg_dsn, log_dir=tmp_path)
    try:
        assert bridge.ctx.db is not None
        _seed_active_window(bridge)
        # Expire the first window first, then record a newer Assistant pack claim just before ends + 60 s
        get_merchant_status(bridge.ctx, now_ts=ENDS_TS)
        new_claim_ts = ENDS_TS + 15.0
        bridge.ctx.db.record_action(
            source="commander",
            command="space_pass_claim",
            action=PlannedAction(
                priority="P2",
                kind="SPACE_PASS_CLAIM",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Assistant Milestone 2",
                reason="Claim Assistant pack",
                executable_now=True,
            ),
            executed=True,
            dry_run=False,
            message="Claimed Assistant pack",
            details={"task": {"free_rewards": ["1x Assistant pack (24h)"]}},
            ts=new_claim_ts,
        )

        client = _SpyBrowserClient(after_links_has_merchant=True)
        refresh_ts = ENDS_TS + MERCHANT_END_MENU_REFRESH_DELAY_SECONDS
        assert sync_merchant_status_if_due(bridge.ctx, client, None, priority="normal", now_ts=refresh_ts) is True
        assert client.refresh_calls == 1
        st = get_merchant_status(bridge.ctx, now_ts=refresh_ts + 1.0)
        assert st["active"] is True
        assert st["started_ts"] == pytest.approx(new_claim_ts, abs=1.0)
        assert st["ends_ts_estimate"] == pytest.approx(new_claim_ts + MERCHANT_DURATION_SECONDS, abs=1.0)
    finally:
        bridge.close()
