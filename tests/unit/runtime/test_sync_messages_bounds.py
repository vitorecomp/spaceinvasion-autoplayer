"""Runtime tests for bounded interactive `sync_messages` budgets, page caps, and clean yields."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge


def _make_state(*, alerts: tuple[FleetAlert, ...] = ()) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=time.time(),
        planets=(
            PlanetState(
                planet_id=801,
                coords="02:380:12",
                name="Prime",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=300,
                resources=Resources(200_000, 150_000, 100_000, 50_000),
                storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
                energy=EnergyBalance(produced=4000, used=1200),
                buildings={"b1": 14, "b2": 10, "b5": 12, "b8": 5, "b9": 10},
            ),
        ),
        fleet_alerts=alerts,
    )


def _folder_bar(*, spio: int = 0, battle: int = 0, fleet: int = 0) -> str:
    return (
        '<div class="info" id="msg-normal"><span class="counter">0 / 0</span></div>'
        '<div class="info" id="msg-alliance"><span class="counter">0 / 0</span></div>'
        f'<div class="info" id="msg-spio"><span class="counter">{spio} / {spio}</span></div>'
        f'<div class="info" id="msg-battle"><span class="counter">{battle} / {battle}</span></div>'
        f'<div class="info" id="msg-fleet"><span class="counter">{fleet} / {fleet}</span></div>'
        '<div class="info" id="msg-admin"><span class="counter">0 / 0</span></div>'
    )


def _spio_page_html(msg_id: int, *, fleet_total: int = 0, spio_total: int = 1) -> str:
    row = (
        '<tr class="hover-ui">'
        f'<td><input type="checkbox" name="check_{msg_id}" value="1"></td>'
        f"<td>2026-11-28 18:00:00</td>"
        f"<td>Espionage report for 02:380:04 Player: Dormant Pig iron: 45.000 Metal: 12.000 Kryptonite: 8.000 Spice: 3.000 Mortar: 1</td>"
        "</tr>"
    )
    return (
        f"<html><body>{_folder_bar(spio=spio_total, fleet=fleet_total)}"
        f'<form name="messages"><table>{row}</table></form></body></html>'
    )


def _fleet_page_html(start_id: int, *, count: int = 12, fleet_total: int = 500) -> str:
    rows = "".join(
        '<tr class="hover-ui">'
        f'<td><input name="check_{start_id + idx}" type="checkbox" value="1"></td>'
        f"<td>2026-11-28 18:00:{idx % 60:02d}</td>"
        "<td>System</td>"
        f"<td>Your fleet returns from [02:380:04] to [02:380:12]</td>"
        "</tr>"
        for idx in range(count)
    )
    return (
        f"<html><body>{_folder_bar(spio=0, fleet=fleet_total)}"
        f'<form name="messages"><table>{rows}</table></form></body></html>'
    )


class _ScriptedSyncClient:
    """Minimal real-method browser client double driving multi-pass `sync_messages` scenarios."""

    def __init__(
        self,
        *,
        on_open: Callable[[str, int], str],
        on_delete: Callable[[list[str], float | None], tuple[bool, str]] | None = None,
    ) -> None:
        self.driver = None
        self.opened_folders: list[str] = []
        self.delete_calls: list[dict[str, object]] = []
        self.last_message_ui_warnings: tuple[str, ...] = ()
        self.last_expand_fetch_count: int = 0
        self.last_delete_single_clicks: int = 0
        self.last_deleted_server_msg_ids: tuple[str, ...] = ()
        self._on_open = on_open
        self._on_delete = on_delete

    def __enter__(self) -> _ScriptedSyncClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def ensure_in_game(self, *, priority: str = "interactive") -> None:
        _ = priority

    def open_messages(self, folder_type: str = "", *, priority: str = "interactive") -> str:
        _ = priority
        self.opened_folders.append(folder_type)
        return self._on_open(folder_type, len(self.opened_folders))

    def delete_messages_on_current_page(
        self,
        server_msg_ids: list[str],
        *,
        all_on_page_persisted: bool = False,
        max_checkbox_clicks: int = 20,
        deadline_mono: float | None = None,
        clock_fn: Callable[[], float] | None = None,
        priority: str = "interactive",
    ) -> tuple[bool, str]:
        _ = clock_fn
        self.delete_calls.append(
            {
                "ids": list(server_msg_ids),
                "all_on_page_persisted": all_on_page_persisted,
                "max_checkbox_clicks": max_checkbox_clicks,
                "deadline_mono": deadline_mono,
                "priority": priority,
            }
        )
        if self._on_delete is not None:
            return self._on_delete(list(server_msg_ids), deadline_mono)
        return True, f"<html><body>{_folder_bar(spio=0, fleet=0)}<form name='messages'></form></body></html>"


def _build_bridge(tmp_path: Path, client: _ScriptedSyncClient, *, state: GameState | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=2), cfg_path)
    bridge = GameApiBridge(
        debug_port=9222,
        log_dir=None,
        db_path=tmp_path / "state.db",
        config_path=cfg_path,
        client_factory=lambda _port: client,  # type: ignore[arg-type]
        ensure_session_fn=lambda: None,
    )
    bridge.ctx.last_state = state or _make_state()
    bridge.ctx.last_home_check_ts = time.time() - 5.0
    return bridge


def test_sync_messages_param_validation_bounds(tmp_path: Path) -> None:
    client = _ScriptedSyncClient(on_open=lambda _ft, _idx: _spio_page_html(501))
    bridge = _build_bridge(tmp_path, client)
    try:
        for bad_payload, expected_field in (
            ({"command": "sync_messages", "max_seconds": 0}, "max_seconds"),
            ({"command": "sync_messages", "max_seconds": 120.5}, "max_seconds"),
            ({"command": "sync_messages", "max_seconds": True}, "max_seconds"),
            ({"command": "sync_messages", "max_pages": 0}, "max_pages"),
            ({"command": "sync_messages", "max_pages": 21}, "max_pages"),
            ({"command": "sync_messages", "max_pages": False}, "max_pages"),
        ):
            with pytest.raises(ApiRequestError) as exc_info:
                bridge.handle_command(bad_payload)
            assert exc_info.value.status_code == 400
            assert exc_info.value.field == expected_field

        ok_res = bridge.handle_command({"command": "sync_messages", "max_seconds": 30, "max_pages": 3})
        assert ok_res["ok"] is True
        assert ok_res["budget_exhausted"] is False
        assert ok_res["exhausted_reason"] is None
        assert ok_res["pages_processed"] == 1
    finally:
        bridge.close()


def test_sync_messages_max_pages_bounds_large_folder_backlog(tmp_path: Path) -> None:
    fleet_remaining = [500]

    def _on_open(ft: str, idx: int) -> str:
        if ft == "spio":
            return _spio_page_html(1000 + idx, fleet_total=fleet_remaining[0], spio_total=1)
        return _fleet_page_html(2000 + idx * 100, count=12, fleet_total=fleet_remaining[0])

    def _on_delete(_ids: list[str], _deadline: float | None) -> tuple[bool, str]:
        fleet_remaining[0] = max(0, fleet_remaining[0] - 100)
        return (
            True,
            f"<html><body>{_folder_bar(spio=0, fleet=fleet_remaining[0])}<form name='messages'></form></body></html>",
        )

    client = _ScriptedSyncClient(on_open=_on_open, on_delete=_on_delete)
    bridge = _build_bridge(tmp_path, client)
    try:
        res = bridge.handle_command({"command": "sync_messages", "max_pages": 2})
        assert res["ok"] is True
        assert res["budget_exhausted"] is True
        assert res["exhausted_reason"] == "max_pages"
        assert res["pages_processed"] == 3
        assert client.opened_folders == ["spio", "fleet", "fleet"]
        assert res["archived_messages"] >= 24
        assert res["deleted_in_game"] is True
    finally:
        bridge.close()


def test_sync_messages_max_seconds_exhausted_between_clicks_returns_partial_work(tmp_path: Path) -> None:
    now_clock = [100.0]

    def _on_open(ft: str, idx: int) -> str:
        if ft == "spio":
            return _spio_page_html(3000 + idx, fleet_total=400, spio_total=1)
        return _fleet_page_html(4000 + idx * 100, count=12, fleet_total=400)

    def _on_delete(_ids: list[str], deadline: float | None) -> tuple[bool, str]:
        assert deadline is not None
        if len(client.delete_calls) >= 2:
            # Simulate wall-clock expiry happening during this fleet page's delete clicks
            now_clock[0] = deadline + 0.5
            return True, f"<html><body>{_folder_bar(spio=0, fleet=380)}<form name='messages'></form></body></html>"
        return True, f"<html><body>{_folder_bar(spio=0, fleet=400)}<form name='messages'></form></body></html>"

    client = _ScriptedSyncClient(on_open=_on_open, on_delete=_on_delete)
    bridge = _build_bridge(tmp_path, client)
    try:
        res = bridge.intel_sync.ingest_messages_locked(
            client,  # type: ignore[arg-type]
            bridge.ctx.last_state,
            include_folders=True,
            delete_processed=True,
            max_seconds=15.0,
            max_pages=5,
            clock_fn=lambda: now_clock[0],
        )
        assert res["ok"] is True
        assert res["budget_exhausted"] is True
        assert res["exhausted_reason"] == "max_seconds"
        assert res["pages_processed"] == 2
        assert client.opened_folders == ["spio", "fleet"]
        assert res["archived_messages"] >= 12
        assert res["deleted_in_game"] is True
    finally:
        bridge.close()


def test_sync_messages_yields_between_passes_when_home_observation_stale(tmp_path: Path) -> None:
    client = _ScriptedSyncClient(
        on_open=lambda _ft, idx: _spio_page_html(5000 + idx, fleet_total=300, spio_total=1),
        on_delete=lambda _ids, _d: (
            True,
            f"<html><body>{_folder_bar(spio=0, fleet=300)}<form name='messages'></form></body></html>",
        ),
    )
    bridge = _build_bridge(tmp_path, client)
    try:
        bridge.ctx.last_home_check_ts = time.time() - 160.0
        res = bridge.handle_command({"command": "sync_messages", "max_pages": 5})
        assert res["ok"] is True
        assert res["budget_exhausted"] is True
        assert res["exhausted_reason"] == "home_observation_stale"
        assert res["pages_processed"] == 1
        assert client.opened_folders == ["spio"]
        assert res["synced_reports"] == 1
    finally:
        bridge.close()


def test_sync_messages_yields_between_passes_when_hostile_alert_active(tmp_path: Path) -> None:
    client = _ScriptedSyncClient(
        on_open=lambda _ft, idx: _spio_page_html(6000 + idx, fleet_total=300, spio_total=1),
        on_delete=lambda _ids, _d: (
            True,
            f"<html><body>{_folder_bar(spio=0, fleet=300)}<form name='messages'></form></body></html>",
        ),
    )
    hostile_alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Hostile fleet attacking",
        attacker="Raider",
        origin_coords="02:380:09",
        target_coords="02:380:12",
        remaining_seconds=120,
        arrival_ts=time.time() + 120.0,
    )
    bridge = _build_bridge(tmp_path, client, state=_make_state(alerts=(hostile_alert,)))
    try:
        res = bridge.handle_command({"command": "sync_messages", "max_pages": 5})
        assert res["ok"] is True
        assert res["budget_exhausted"] is True
        assert res["exhausted_reason"] == "hostile_alert"
        assert res["pages_processed"] == 1
        assert client.opened_folders == ["spio"]
    finally:
        bridge.close()

    client_flag = _ScriptedSyncClient(
        on_open=lambda _ft, idx: _spio_page_html(7000 + idx, fleet_total=300, spio_total=1),
        on_delete=lambda _ids, _d: (
            True,
            f"<html><body>{_folder_bar(spio=0, fleet=300)}<form name='messages'></form></body></html>",
        ),
    )
    bridge_flag = _build_bridge(tmp_path / "flag", client_flag, state=_make_state())
    try:
        bridge_flag.ctx.bot_control["hostile_alert_active"] = True
        res_flag = bridge_flag.handle_command({"command": "sync_messages", "max_pages": 5})
        assert res_flag["ok"] is True
        assert res_flag["budget_exhausted"] is True
        assert res_flag["exhausted_reason"] == "hostile_alert"
        assert res_flag["pages_processed"] == 1
        assert client_flag.opened_folders == ["spio"]
    finally:
        bridge_flag.close()
