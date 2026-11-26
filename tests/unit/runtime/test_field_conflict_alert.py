"""Unit tests for quiet one-shot `field_conflict` phone alerts (max 1/planet/day, non-repeating, ±365d invariant)."""

from __future__ import annotations

import pytest

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._operator_alerts_field_conflict import (
    FIELD_CONFLICT_ALERTS_META_KEY,
    notify_field_conflict_created,
)
from backend.runtime.bridge._planner_jobs_state import upsert_field_conflict
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.runtime.bridge.bridge import ModularGameApiBridge


def _sample_conflict(
    *,
    conflict_key: str,
    planet_id: int,
    coords: str,
    b_key: str = "b3",
    b_name: str = "Kryptonite mine",
    b_lvl: int = 31,
) -> dict[str, object]:
    return {
        "conflict_key": conflict_key,
        "planet_id": planet_id,
        "planet_coords": coords,
        "blocked_building_key": b_key,
        "blocked_building_name": b_name,
        "blocked_target_level": b_lvl,
        "candidates": [{"building_key": "b1", "level": 24}],
        "status": "pending",
    }


@pytest.mark.parametrize("day_offset", [-365, 0, 365])
def test_field_conflict_alert_one_shot_per_planet_per_day_and_clock_invariant(
    monkeypatch: pytest.MonkeyPatch,
    day_offset: int,
) -> None:
    """Verify max 1 quiet phone note per planet per Berlin day, non-repeating, across ±365d clock shifts."""
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.example.test/si-quiet")
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_FORMAT", "ntfy")

    base_ts = 1_764_154_800.0 + float(day_offset * 86_400)  # 2025-11-26 12:00 Berlin ± 365 days
    now_box = [base_ts]
    sent: list[tuple[str, str]] = []

    def _fake_sender(*, url: str, fmt: str, message: str, title: str, timeout: float = 5.0) -> tuple[bool, str | None]:
        _ = (url, fmt, timeout)
        sent.append((title, message))
        return True, None

    ctx = BridgeContext(db_path=":memory:")
    bind_operator_alert_hooks(ctx, sender=_fake_sender, clock=lambda: now_box[0], sync_dispatch=True)

    # 1. Brand-new conflict on planet 101 -> sends 1 quiet phone note.
    upsert_field_conflict(ctx, _sample_conflict(conflict_key="101:b3:31", planet_id=101, coords="02:380:06"))
    assert len(sent) == 1
    assert "02:380:06" in sent[0][0]
    assert "Kryptonite mine L31" in sent[0][1]

    # 2. Duplicate upsert of the same conflict -> 0 extra alerts.
    upsert_field_conflict(ctx, _sample_conflict(conflict_key="101:b3:31", planet_id=101, coords="02:380:06"))
    assert len(sent) == 1

    # 3. Different new conflict on the SAME planet on the SAME Berlin day -> 0 extra alerts (max 1/planet/day).
    upsert_field_conflict(
        ctx, _sample_conflict(conflict_key="101:b4:29", planet_id=101, coords="02:380:06", b_key="b4", b_lvl=29)
    )
    assert len(sent) == 1

    # 4. New conflict on a DIFFERENT planet same day -> sends 1 alert.
    upsert_field_conflict(
        ctx, _sample_conflict(conflict_key="102:b2:30", planet_id=102, coords="02:380:08", b_key="b2", b_lvl=30)
    )
    assert len(sent) == 2
    assert "02:380:08" in sent[1][0]

    # 5. Next Berlin day: re-notifying an already-alerted conflict key is non-repeating (0 alerts).
    now_box[0] = base_ts + 86_400.0
    assert (
        notify_field_conflict_created(
            ctx, _sample_conflict(conflict_key="101:b3:31", planet_id=101, coords="02:380:06")
        )
        == 0
    )
    assert len(sent) == 2

    # 6. Next Berlin day: genuinely NEW conflict key on planet 101 sends 1 alert.
    upsert_field_conflict(
        ctx, _sample_conflict(conflict_key="101:b5:35", planet_id=101, coords="02:380:06", b_key="b5", b_lvl=35)
    )
    assert len(sent) == 3


@pytest.mark.usefixtures("pg_dsn")
def test_field_conflict_alert_persists_throttle_across_bridge_restart(
    monkeypatch: pytest.MonkeyPatch,
    pg_dsn: str,
) -> None:
    """Persisted `meta['operator_alerts_field_conflict_state']` suppresses duplicate alerts after restart."""
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_URL", "https://ntfy.example.test/si-restart")
    monkeypatch.setenv("SPACEINVASION_ALERT_WEBHOOK_FORMAT", "ntfy")

    t0 = 1_764_154_800.0
    sent: list[tuple[str, str]] = []

    def _fake_sender(*, url: str, fmt: str, message: str, title: str, timeout: float = 5.0) -> tuple[bool, str | None]:
        _ = (url, fmt, timeout)
        sent.append((title, message))
        return True, None

    bridge1 = ModularGameApiBridge(db_path=pg_dsn, log_dir=None)
    try:
        bind_operator_alert_hooks(bridge1.ctx, sender=_fake_sender, clock=lambda: t0, sync_dispatch=True)
        upsert_field_conflict(
            bridge1.ctx,
            _sample_conflict(conflict_key="501:b3:30", planet_id=501, coords="02:381:05"),
        )
        assert len(sent) == 1
        saved = bridge1.ctx.db.load_meta_json(FIELD_CONFLICT_ALERTS_META_KEY) if bridge1.ctx.db is not None else None
        assert isinstance(saved, dict)
        assert "pid:501" in saved.get("last_day_by_planet", {})
    finally:
        bridge1.close()

    # Restart bridge on same PostgreSQL DB: same conflict AND second conflict on same planet same day stay quiet.
    bridge2 = ModularGameApiBridge(db_path=pg_dsn, log_dir=None)
    try:
        bind_operator_alert_hooks(bridge2.ctx, sender=_fake_sender, clock=lambda: t0 + 3600.0, sync_dispatch=True)
        upsert_field_conflict(
            bridge2.ctx,
            _sample_conflict(conflict_key="501:b3:30", planet_id=501, coords="02:381:05"),
        )
        upsert_field_conflict(
            bridge2.ctx,
            _sample_conflict(conflict_key="501:b4:28", planet_id=501, coords="02:381:05", b_key="b4", b_lvl=28),
        )
        assert len(sent) == 1
    finally:
        bridge2.close()
