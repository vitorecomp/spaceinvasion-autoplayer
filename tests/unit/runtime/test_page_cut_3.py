"""Runtime unit tests for page-cut-3: message cadence, batched delete, gate ledger floor, and resume latency."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import BuildingOffer, EnergyBalance, GameState, PlanetState, Resources
from backend.core.page_cost import compute_page_cost_economics
from backend.core.page_purpose import PAGE_LEDGER
from backend.db.config_store import save_strategy_config
from backend.parsing import InboxMessage, parse_inbox_messages_html
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._gate_hygiene import (
    compute_pages_since_previous_gate,
    compute_prior_boots_pages_from_samples,
)
from backend.runtime.bridge._ledgers_plan_eval import record_plan_eval_sample
from backend.runtime.bridge._lifecycle_gates import (
    POST_GATE_FAST_RESUME_MAX_SECONDS,
    get_latest_gate_event,
    is_post_gate_fast_resume,
    note_executed_action_for_gate_ledger,
)
from backend.runtime.bridge._message_hygiene import (
    BATCH_DELETE_MAX_AGE_SECONDS,
    BATCH_DELETE_MIN_ROWS,
    FLEET_FOLDER_COOLDOWN_DEFAULT_SECONDS,
    FLEET_FOLDER_COOLDOWN_RUBBLE_OPEN_SECONDS,
    is_pending_battle_sync_ready,
    note_attack_dispatched_for_messages,
    note_folder_deleted,
    note_folder_read,
    note_folder_synced_unread,
    select_due_message_folders,
    should_batch_delete_folder,
)
from backend.session.auth import AntiBotChallengeError


def _make_bridge(tmp_path: Path, *, client_factory: object | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(
            StrategyConfig(
                planner_mode="priority",
                max_planets=2,
                allow_research=True,
                allow_shipyard=True,
            ),
            cfg_path,
        )
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: MagicMock()),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=tmp_path / "state.db",
        log_dir=None,
    )


def _sample_state(*, unread: dict[str, int] | None = None, ts: float = 1_795_600_000.0) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=ts,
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
                building_offers=(
                    BuildingOffer(
                        building_id=1,
                        name="Pig iron mine",
                        current_level=14,
                        target_level=15,
                        cost=Resources(10_000, 5_000, 0, 0),
                        can_build=True,
                        status_text="Build",
                    ),
                ),
            ),
        ),
        active_planet_id=801,
        researches={"r1": 8},
        unread_messages=dict(unread or {}),
        speedup_factor=20.0,
    )


def test_per_folder_message_cadence_rubblefields_header_only_and_no_battle_8s_bypass(tmp_path: Path) -> None:
    bridge = _make_bridge(tmp_path)
    try:
        ctx = bridge.ctx
        t0 = 10_000.0

        # 1) Header-only folders (normal, alliance, admin) are NEVER auto-opened, but open when forced
        due, _, _ = select_due_message_folders(
            ctx,
            {"normal": 3, "alliance": 2, "admin": 1, "total": 6},
            now_mono=t0,
            force=False,
        )
        assert due == []
        due_force, _, _ = select_due_message_folders(
            ctx,
            {"normal": 3, "alliance": 2, "admin": 1, "total": 6},
            now_mono=t0,
            force=True,
        )
        assert due_force == ["normal", "alliance", "admin"]

        # 2) Battle: NO 8s blind bypass after ATTACK; strictly enforces 5-min cooldown on new unread
        note_folder_read(ctx, "battle", now_mono=t0)
        note_folder_deleted(ctx, "battle", now_mono=t0)
        note_attack_dispatched_for_messages(ctx, now_mono=t0 + 5.0)
        assert is_pending_battle_sync_ready(ctx, now_mono=t0 + 20.0) is False
        due_bat_early, _, bat_urg = select_due_message_folders(ctx, {"battle": 1, "total": 1}, now_mono=t0 + 20.0)
        assert bat_urg is False
        assert due_bat_early == []
        due_bat_5m, _, _ = select_due_message_folders(ctx, {"battle": 1, "total": 1}, now_mono=t0 + 301.0)
        assert due_bat_5m == ["battle"]

        # 3) Spio: urgent immediately whenever new unread arrives (> last_synced_unread), flat count held
        note_folder_read(ctx, "spio", now_mono=t0)
        note_folder_deleted(ctx, "spio", now_mono=t0)
        note_folder_synced_unread(ctx, "spio", 2)
        due_spio_flat, sp_urg_flat, _ = select_due_message_folders(ctx, {"spio": 2, "total": 2}, now_mono=t0 + 30.0)
        assert due_spio_flat == [] and sp_urg_flat is False
        due_spio_new, sp_urg_new, _ = select_due_message_folders(ctx, {"spio": 3, "total": 3}, now_mono=t0 + 30.0)
        assert due_spio_new == ["spio"] and sp_urg_new is True

        # 4) Fleet: 30 min when Rubblefields Space Pass goal is open, 60 min otherwise
        note_folder_read(ctx, "fleet", now_mono=t0)
        due_flt_25m_rub, _, _ = select_due_message_folders(
            ctx, {"fleet": 5, "total": 5}, now_mono=t0 + 1500.0, rubble_goal_open=True
        )
        assert due_flt_25m_rub == []
        due_flt_30m_rub, _, _ = select_due_message_folders(
            ctx,
            {"fleet": 5, "total": 5},
            now_mono=t0 + FLEET_FOLDER_COOLDOWN_RUBBLE_OPEN_SECONDS + 1.0,
            rubble_goal_open=True,
        )
        assert due_flt_30m_rub == ["fleet"]
        due_flt_45m_norm, _, _ = select_due_message_folders(
            ctx, {"fleet": 5, "total": 5}, now_mono=t0 + 2700.0, rubble_goal_open=False
        )
        assert due_flt_45m_norm == []
        due_flt_60m_norm, _, _ = select_due_message_folders(
            ctx,
            {"fleet": 5, "total": 5},
            now_mono=t0 + FLEET_FOLDER_COOLDOWN_DEFAULT_SECONDS + 1.0,
            rubble_goal_open=False,
        )
        assert due_flt_60m_norm == ["fleet"]

        # 5) Batched delete threshold: >= 10 rows or >= 30 min (or first delete / force)
        assert should_batch_delete_folder(ctx, "spio", row_count=3, now_mono=t0 + 60.0) is False
        assert should_batch_delete_folder(ctx, "spio", row_count=BATCH_DELETE_MIN_ROWS, now_mono=t0 + 60.0) is True
        assert (
            should_batch_delete_folder(ctx, "spio", row_count=1, now_mono=t0 + BATCH_DELETE_MAX_AGE_SECONDS + 1.0)
            is True
        )
    finally:
        bridge.close()


def test_batched_delete_known_ids_skip_and_single_console_notice(tmp_path: Path) -> None:
    mono = [50_000.0]
    seen_known_sets: list[set[str]] = []
    delete_calls: list[tuple[list[str], bool]] = []
    ui_warnings: list[tuple[str, ...]] = [()]

    def _fleet_html(ids: list[str]) -> str:
        rows = "".join(
            f'<tr><td><input type="checkbox" name="check_{mid}" value="1"></td>'
            f"<td>2026-11-25 10:00:00</td><td>System</td>"
            f'<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={mid}">Fleet return [02:380:12]</a></td></tr>'
            for mid in ids
        )
        return f'<html><body><form name="messages"><table>{rows}</table></form></body></html>'

    current_html = [_fleet_html(["1001", "1002"])]
    current_unread: dict[str, int] = {"fleet": 2, "total": 2}

    class _Client:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        @property
        def last_message_ui_warnings(self) -> tuple[str, ...]:
            return ui_warnings[0]

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(self, **_kw: object) -> GameState:
            return _sample_state(unread=current_unread)

        def open_messages(self, _folder: str = "", **_kw: object) -> str:
            return current_html[0]

        def expand_collapsed_messages_on_page(
            self,
            *,
            folder_type: str = "",
            known_server_msg_ids: object = (),
            **_kw: object,
        ) -> str | None:
            _ = folder_type
            seen_known_sets.append(set(cast(list[str], list(known_server_msg_ids))))  # type: ignore[arg-type]
            return None

        def delete_messages_on_current_page(
            self,
            server_msg_ids: list[str] = (),  # type: ignore[assignment]
            *,
            all_on_page_persisted: bool = False,
            **_kw: object,
        ) -> tuple[bool, str]:
            delete_calls.append((list(server_msg_ids), bool(all_on_page_persisted)))
            return True, "<html><body><form name='messages'>Empty</form></body></html>"

    @contextmanager
    def _factory(_p: int) -> Iterator[_Client]:
        yield _Client()

    with patch("time.time", return_value=time.time() - 601.0):
        bridge = _make_bridge(tmp_path, client_factory=_factory)
    try:
        with (
            patch("backend.runtime.bridge._intel_spio_sync.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._message_hygiene.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge.state_cache.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._state_freshness.time.monotonic", side_effect=lambda: mono[0]),
        ):
            # 1) Cold-start delete runs on first sync (marks 1001, 1002 complete & deleted)
            bridge.get_state(include_buildings=False)
            assert len(delete_calls) == 1
            assert delete_calls[0][0] == ["1001", "1002"]

            # 2) Second sync with 3 rows inside 30 min (forced read, e.g., spio): defers delete & raises 1 deduped notice on UI warning
            mono[0] += 600.0
            note_folder_deleted(bridge.ctx, "fleet", now_mono=mono[0] - 600.0)
            current_html[0] = _fleet_html(["1001", "1003", "1004"])
            ui_warnings[0] = ("messages:read:1004: click failed after retry (ElementClickInterceptedException)",)
            bridge.intel_sync.ingest_and_delete_page_messages(
                _Client(),  # type: ignore[arg-type]
                current_html[0],
                folder_type="fleet",
                now_mono=mono[0],
            )
            assert "1001" in seen_known_sets[-1]
            assert len(delete_calls) == 1  # deferred: only 3 rows < 10 and 10m < 30m

            # Repeat warning bumps the SAME deduped notification rather than creating a second one
            bridge.intel_sync.ingest_and_delete_page_messages(
                _Client(),  # type: ignore[arg-type]
                current_html[0],
                folder_type="fleet",
                now_mono=mono[0] + 10.0,
            )
            assert bridge.ctx.db is not None
            ui_notifs = [
                n
                for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
                if n.get("category") == "message_ui"
            ]
            assert len(ui_notifs) == 1
            assert int(cast(int, ui_notifs[0]["occurrence_count"])) == 2

            # 3) At >= 10 rows, batched delete executes in 1 call covering previously-known & new IDs
            ui_warnings[0] = ()
            ten_ids = [str(2000 + i) for i in range(10)]
            bridge.intel_sync.ingest_and_delete_page_messages(
                _Client(),  # type: ignore[arg-type]
                _fleet_html(ten_ids),
                folder_type="fleet",
                now_mono=mono[0] + 20.0,
            )
            assert len(delete_calls) == 2
            assert delete_calls[1] == (ten_ids, True)

            # 4) Bridge pins session main window handle across client re-attaches and counts stray popups in notice
            ui_warnings[0] = ("messages: closed 2 stray popup window(s) before read",)
            c1 = _Client()
            c1.main_window_handle = "win-session-main"  # type: ignore[attr-defined]
            bridge.intel_sync.ingest_and_delete_page_messages(
                c1,  # type: ignore[arg-type]
                _fleet_html(["3001"]),
                folder_type="spio",
                now_mono=mono[0] + 30.0,
                delete_after_persist=False,
            )
            c2 = _Client()
            c2.main_window_handle = ""  # type: ignore[attr-defined]
            bridge.intel_sync.ingest_and_delete_page_messages(
                c2,  # type: ignore[arg-type]
                _fleet_html(["3001"]),
                folder_type="spio",
                now_mono=mono[0] + 35.0,
                delete_after_persist=False,
            )
            assert c2.main_window_handle == "win-session-main"  # type: ignore[attr-defined]
            spio_notifs = [
                n
                for n in bridge.ctx.db.get_notifications(status="unread", limit=20)
                if n.get("dedupe_key") == "messages:ui_control:spio"
            ]
            assert len(spio_notifs) == 1
            assert "2 stray popup(s) closed" in str(spio_notifs[0]["message"])
            assert cast(dict[str, object], spio_notifs[0]["details"])["stray_popups_closed"] == 2
    finally:
        bridge.close()


def test_pages_since_previous_gate_reconciles_db_floor_and_marks_stepper_counted(tmp_path: Path) -> None:
    # 1) Pure helper handles straddling boot + restarted boot + excludes current boot
    prev_cleared = 1_795_600_000.0
    samples = [
        {"ts": prev_cleared - 300.0, "empire": {"runtime": {"boot_id": "boot-straddle"}, "pages": {"total": 40}}},
        {"ts": prev_cleared + 600.0, "empire": {"runtime": {"boot_id": "boot-straddle"}, "pages": {"total": 140}}},
        {"ts": prev_cleared + 1200.0, "empire": {"runtime": {"boot_id": "boot-mid"}, "pages": {"total": 250}}},
        {"ts": prev_cleared + 1800.0, "empire": {"runtime": {"boot_id": "boot-cur"}, "pages": {"total": 15}}},
    ]
    prior = compute_prior_boots_pages_from_samples(samples, prev_cleared_ts=prev_cleared, exclude_boot_id="boot-cur")
    assert prior == (140 - 40) + 250

    # 2) End-to-end with disposable Postgres: even if runtime_state lost pages (e.g. SIGKILL), DB floor recovers them
    fake_wall = [prev_cleared]
    bridge = _make_bridge(tmp_path)
    try:
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", side_effect=lambda: fake_wall[0]),
            patch("backend.runtime.bridge.lifecycle.time.time", side_effect=lambda: fake_wall[0]),
            patch("backend.runtime.bridge._ledgers_plan_eval.time.time", side_effect=lambda: fake_wall[0]),
        ):
            bridge.record_antibot_pause(AntiBotChallengeError("Gate 1"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            assert bridge.ctx.db is not None
            # Record a real plan_eval sample and verify galaxy_stepper_counted flag is emitted
            PAGE_LEDGER.add(5, "galaxy_sweep")
            stored = record_plan_eval_sample(
                bridge.ctx,
                _sample_state(ts=fake_wall[0] + 30.0),
                (),
                active_plan_result=None,
                active_rec=None,
                cfg=bridge.ctx.strategy_config,
                planner_mode="priority",
                now_ts=fake_wall[0] + 30.0,
            )
            assert stored is True
            db_samples = bridge.ctx.db.get_plan_eval_samples(since_ts=fake_wall[0] - 60.0, limit=10)
            assert db_samples
            pages_blk = cast(dict[str, object], cast(dict[str, object], db_samples[-1]["empire"])["pages"])
            assert pages_blk.get("galaxy_stepper_counted") is True

            # Insert prior-boot plan_eval samples simulating a previous container that died before flushing runtime_state
            bridge.ctx.db.record_plan_eval_sample(
                {
                    "total_colonies": 1,
                    "active_builders": 0,
                    "idle_with_affordable": 0,
                    "furnaces_on": 0,
                    "furnace_capacity_per_hour": 0.0,
                    "metal_per_hour": 0.0,
                    "stock_total": 0.0,
                    "lost_per_hour": 0.0,
                    "empire": {
                        "runtime": {"boot_id": "dead-boot-1"},
                        "pages": {"total": 310, "by_purpose": {"state": 200, "messages": 110}},
                    },
                    "colonies": [],
                },
                planner_mode="priority",
                adaptive_execution=False,
                plan_run_id=None,
                ts=prev_cleared + 900.0,
            )
            # Current boot adds 15 views
            bridge.ctx.page_limiter.record_view(15)
            reconciled = compute_pages_since_previous_gate(bridge.ctx, prev_cleared_ts=prev_cleared)
            assert reconciled == 325  # 310 prior boot + 15 current boot (NOT 15!)

            # Trigger gate 2 -> gate ledger records reconciled 325
            fake_wall[0] = prev_cleared + 1800.0
            bridge.record_antibot_pause(AntiBotChallengeError("Gate 2"))
            latest = get_latest_gate_event(bridge.ctx)
            assert latest is not None
            assert latest["pages_since_previous_gate"] == 325
    finally:
        bridge.close()

    # 3) page_cost_economics stops adding uncounted stepper after 2026-11-25T06:46:47Z
    post_t0 = datetime(2026, 11, 25, 7, 0, 0, tzinfo=timezone.utc).timestamp()
    res_post = compute_page_cost_economics(
        page_samples=[
            (post_t0, "b-post", {"state": 10.0, "galaxy_sweep": 10.0, "spy": 20.0}),
            (post_t0 + 3600.0, "b-post", {"state": 50.0, "galaxy_sweep": 50.0, "spy": 100.0}),
        ],
        gscan_ts=[post_t0 + 10.0 + i for i in range(120)],
        gate_events=[
            (post_t0 - 10.0, "gate_detected"),
            (post_t0, "gate_cleared"),
            (post_t0 + 3650.0, "gate_detected"),
        ],
        series_ts=[post_t0 + i * 60.0 for i in range(60)],
        loot=[],
        action_counts_by_kind={"SPY": 20},
        now_ts=post_t0 + 3660.0,
    )
    assert res_post["sample_pages"] == {"RECYCLE": 0.0, "ATTACK": 0.0, "TRANSPORT": 0.0, "SPY": 80.0}
    assert res_post["pages_per_gate"] == pytest.approx(160.0)  # 40 state + 40 galaxy_sweep + 80 spy; ZERO +120 stepper!


@pytest.mark.parametrize("clock_offset_days", [0, 365, -365])
def test_fast_resume_held_until_action_or_120s_planets_only_and_lockfree_plan(
    tmp_path: Path, clock_offset_days: int
) -> None:
    base_wall = 1_795_600_000.0 + float(clock_offset_days) * 86_400.0
    fake_wall = [base_wall]
    snap_calls: list[tuple[bool, bool, bool, bool]] = []

    class _FastClient:
        driver = None
        last_snapshot_observed_active_planet = True
        last_home_daily_bonus_present = False
        last_building_upgrades = None

        def __enter__(self) -> _FastClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read_full_snapshot(
            self,
            *,
            include_buildings: bool = True,
            include_research: bool = True,
            include_shipyard: bool = True,
            include_home: bool = True,
            **_kw: object,
        ) -> GameState:
            snap_calls.append((include_buildings, include_home, include_research, include_shipyard))
            return _sample_state(ts=fake_wall[0])

    @contextmanager
    def _factory(_p: int) -> Iterator[_FastClient]:
        yield _FastClient()

    bridge = _make_bridge(tmp_path, client_factory=_factory)
    try:
        with (
            patch("backend.runtime.bridge._lifecycle_gates.time.time", side_effect=lambda: fake_wall[0]),
            patch("backend.runtime.bridge.lifecycle.time.time", side_effect=lambda: fake_wall[0]),
            patch("backend.runtime.bridge._ledgers_plan_eval.time.time", side_effect=lambda: fake_wall[0]),
        ):
            # Prime cached state before gate
            bridge.state_cache.record_state(_sample_state(ts=fake_wall[0]), fetched_buildings=True, fetched_home=True)
            bridge.ctx.last_snapshot_at = -1e9
            bridge.ctx.last_home_at = None

            # Gate detected -> operator resumes -> fast_resume armed
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0]) is True

            # 1) GET /state during fast_resume skips internalBuildings AND internalHome (F_planets only!) and keeps fast_resume armed
            bridge.get_state(include_buildings=True)
            assert snap_calls[-1] == (False, False, False, False)
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0] + 5.0) is True

            # 2) Dashboard poll right after does NOT clear fast_resume and reuses fresh cached snapshot (0 extra browser reads)
            before_dash = len(snap_calls)
            bridge.dashboard(refresh=True)
            assert len(snap_calls) == before_dash
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0] + 10.0) is True

            # 3) 120s cap auto-expires fast_resume if no action runs
            assert (
                is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0] + POST_GATE_FAST_RESUME_MAX_SECONDS + 0.5)
                is False
            )

            # 4) Re-arm and verify first executed action clears fast_resume immediately
            fake_wall[0] += 200.0
            bridge.record_antibot_pause(AntiBotChallengeError("Second"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0]) is True
            note_executed_action_for_gate_ledger(bridge.ctx, "BUILD")
            assert is_post_gate_fast_resume(bridge.ctx, now_ts=fake_wall[0] + 1.0) is False
    finally:
        bridge.close()

    # 5) plan(refresh=False) is registered as needing no browser and CANNOT acquire ctx.lock or touch client_factory
    def _forbid_browser(_port: int) -> object:
        raise AssertionError("plan(refresh=False) must never open browser client")

    bridge_nf = _make_bridge(tmp_path / "nf", client_factory=_forbid_browser)
    try:
        bridge_nf.state_cache.record_state(_sample_state(ts=base_wall), fetched_buildings=True, fetched_home=True)
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_browser_lock() -> None:
            with bridge_nf.ctx.lock:
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_browser_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=2.0)
        try:
            t_start = time.monotonic()
            resp_cached = bridge_nf.handle_command({"command": "plan", "refresh": False})
            elapsed = time.monotonic() - t_start
            assert resp_cached["ok"] is True and resp_cached["command"] == "plan"
            assert elapsed < 1.0

            # Even when last_state is None, plan(refresh=False) MUST NOT touch browser or wait on ctx.lock
            bridge_nf.ctx.last_state = None
            resp_empty = bridge_nf.handle_command({"command": "plan", "refresh": False})
            assert resp_empty["ok"] is True and resp_empty["actions"] == []
        finally:
            release_lock.set()
            holder.join(timeout=2.0)
    finally:
        bridge_nf.close()


def test_message_sync_hard_caps_under_lock_folder_expand_clicks_and_18s_budget(tmp_path: Path) -> None:
    mono = [80_000.0]
    opened_folders: list[str] = []
    expand_caps_seen: list[int] = []
    delete_invocations: list[tuple[list[str], bool, int]] = []
    advance_on_open: dict[str, float] = {}

    def _make_html(folder: str) -> str:
        if folder == "spio":
            rows = "".join(
                f'<tr><td><input type="checkbox" name="check_{3100 + i}" value="1"></td>'
                f"<td>2026-11-27 01:00:0{i}</td><td>System</td>"
                f'<td><a href="#" onclick="showSpionageReport({3100 + i});">Espionage report [02:380:{i + 1:02d}]</a></td></tr>'
                for i in range(6)
            )
            return f'<html><body><form name="messages"><table>{rows}</table></form></body></html>'
        if folder == "fleet":
            persisted = "".join(
                f'<tr><td><input type="checkbox" name="check_{4100 + i}" value="1"></td>'
                f"<td>2026-11-27 01:00:00</td><td>System</td>"
                f'<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={4100 + i}">#PP [02:380:12] transport report</a></td></tr>'
                for i in range(25)
            )
            unexpanded = (
                '<tr><td><input type="checkbox" name="check_4999" value="1"></td>'
                "<td>2026-11-27 00:50:00</td><td>System</td>"
                '<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=4999">Spacia [02:72:13] battle report</a></td></tr>'
            )
            return f'<html><body><form name="messages"><table>{persisted}{unexpanded}</table></form></body></html>'
        return (
            '<html><body><form name="messages"><table>'
            '<tr><td><input type="checkbox" name="check_5001" value="1"></td>'
            "<td>2026-11-27 01:00:00</td><td>System</td>"
            '<td><a href="#" onclick="showBattleReport(5001);">Battle report [02:380:09]</a></td></tr>'
            "</table></form></body></html>"
        )

    class _CapClient:
        driver = None
        last_expand_fetch_count: int = 0
        last_delete_single_clicks: int = 0
        last_deleted_server_msg_ids: tuple[str, ...] = ()

        def __init__(self) -> None:
            self._folder = ""

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            self._folder = folder or "inbox"
            opened_folders.append(self._folder)
            if self._folder in advance_on_open:
                mono[0] += advance_on_open[self._folder]
            return _make_html(self._folder)

        def expand_collapsed_messages_on_page(self, *, max_fetches: int = 4, **_kw: object) -> str | None:
            expand_caps_seen.append(max_fetches)
            if self._folder == "spio":
                taken = min(4, max_fetches)
                self.last_expand_fetch_count = taken
                rows = "".join(
                    f'<tr><td><input type="checkbox" name="check_{3100 + i}" value="1"></td>'
                    f'<td data-si-expanded="1">Espionage report [02:380:{i + 1:02d}] Pig iron: 100 Metal: 50</td></tr>'
                    if i < taken
                    else f'<tr><td><input type="checkbox" name="check_{3100 + i}" value="1"></td>'
                    f'<td><a href="#" onclick="showSpionageReport({3100 + i});">Espionage report [02:380:{i + 1:02d}]</a></td></tr>'
                    for i in range(6)
                )
                return f'<html><body><form name="messages"><table>{rows}</table></form></body></html>'
            self.last_expand_fetch_count = 0
            return None

        def delete_messages_on_current_page(
            self,
            server_msg_ids: list[str] = (),  # type: ignore[assignment]
            *,
            all_on_page_persisted: bool = False,
            max_checkbox_clicks: int = 20,
            **_kw: object,
        ) -> tuple[bool, str]:
            chosen = list(server_msg_ids) if all_on_page_persisted else list(server_msg_ids)[:max_checkbox_clicks]
            self.last_delete_single_clicks = 0 if all_on_page_persisted else len(chosen)
            self.last_deleted_server_msg_ids = tuple(chosen)
            delete_invocations.append((chosen, bool(all_on_page_persisted), int(max_checkbox_clicks)))
            return True, "<html><body><form name='messages'>Empty</form></body></html>"

    with patch("time.time", return_value=time.time() - 601.0):
        bridge = _make_bridge(tmp_path)
    try:
        with (
            patch("backend.runtime.bridge._intel_spio_sync.time.monotonic", side_effect=lambda: mono[0]),
            patch("backend.runtime.bridge._message_hygiene.time.monotonic", side_effect=lambda: mono[0]),
        ):
            cli = _CapClient()
            # 1) Tick 1: urgent `spio` + 2 non-urgent due folders (`battle`, `fleet`) -> opens ONLY urgent + 1 non-urgent (`battle`); `fleet` waits!
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _sample_state(unread={"spio": 6, "battle": 1, "fleet": 26, "total": 33}),
            )
            assert opened_folders == ["spio", "battle"]
            assert expand_caps_seen[0] == 4

            # 2) Tick 2: `spio` & `battle` on cooldown; `fleet` opens now, NEVER expands >0, NEVER deletes unexpanded `4999`, caps partial delete to 20 rows, and ONLY marks those 20 rows deleted in DB!
            mono[0] += 30.0
            opened_folders.clear()
            delete_invocations.clear()
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _sample_state(unread={"fleet": 26, "total": 26}),
            )
            assert opened_folders == ["fleet"]
            assert len(delete_invocations) == 1
            del_ids, del_all, del_cap = delete_invocations[0]
            assert del_all is False and del_cap == 20 and len(del_ids) == 20 and "4999" not in del_ids
            assert bridge.ctx.db is not None
            msg_rows = bridge.ctx.db.get_game_messages(folder_type="fleet", limit=50)
            deleted_sids = {str(r["server_msg_id"]) for r in msg_rows if r["deleted_in_game"]}
            assert len(deleted_sids) == 20 and "4999" not in deleted_sids

            # 3) 18s wall/monotonic cap: slow first folder stops subsequent folders and delete cleanly for next tick
            mono[0] += 4000.0
            opened_folders.clear()
            delete_invocations.clear()
            advance_on_open["spio"] = 19.0
            bridge.intel_sync.sync_spio_if_unread(
                cli,  # type: ignore[arg-type]
                _sample_state(unread={"spio": 2, "battle": 1, "fleet": 5, "total": 8}),
            )
            assert opened_folders == ["spio"]
            assert delete_invocations == []
    finally:
        bridge.close()


def test_recycle_report_unexpanded_skips_zero_stub_and_heals_known_ids(tmp_path: Path) -> None:
    """Unexpanded `recycle_report` links must not insert `0/0/0/0` stubs or permanently skip re-expansion."""

    def _fleet_html(*, expanded_ids: set[str]) -> str:
        rows: list[str] = []
        for idx in range(1, 7):
            sid = f"900{idx}"
            coords = f"02:380:0{idx}"
            rows.append(
                f'<tr id="row_{sid}">'
                f'<td><input type="checkbox" name="del[{sid}]" value="1"></td>'
                f"<td>2026-11-28 03:0{idx}:00</td>"
                f"<td>Recycler</td>"
                f'<td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read={sid}">'
                f"Recycling report [{coords}]</a></td>"
                f"</tr>"
            )
            if sid in expanded_ids:
                rows.append(
                    f'<tr class="si-expanded-body"><td colspan="4">'
                    f"Your 5 recyclers retrieved Pig iron: 12.000 Metal: 8.000 from the rubblefield at [{coords}]."
                    f"</td></tr>"
                )
        return f"<html><body><form name='messages'><table>{''.join(rows)}</table></form></body></html>"

    class _RecycleClient:
        def __init__(self) -> None:
            self.last_message_ui_warnings: tuple[str, ...] = ()
            self.last_expand_fetch_count = 0
            self.expanded: set[str] = {"9001", "9002", "9003", "9004"}

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            assert folder == "fleet"
            return _fleet_html(expanded_ids=set())

        def expand_collapsed_messages_on_page(
            self,
            *,
            max_fetches: int = 4,
            known_server_msg_ids: object = (),
            **_kw: object,
        ) -> str | None:
            known = {str(x) for x in (known_server_msg_ids or ())}
            unexpanded = [f"900{i}" for i in range(1, 7) if f"900{i}" not in known and f"900{i}" not in self.expanded]
            if unexpanded and not ({"9001", "9002", "9003", "9004"} - known):
                self.expanded.update(unexpanded[:max_fetches])
            else:
                self.expanded = {"9001", "9002", "9003", "9004"} - known
            self.last_expand_fetch_count = min(max_fetches, len(self.expanded))
            return _fleet_html(expanded_ids=self.expanded | ({"9001", "9002", "9003", "9004"} & known))

        def delete_messages_on_current_page(self, *_a: object, **_kw: object) -> tuple[int, str | None]:
            return 0, None

    cli = _RecycleClient()
    bridge = _make_bridge(tmp_path)
    try:
        assert bridge.ctx.db is not None
        # Seed pre-existing unexpanded 0/0/0/0 stub (9007) + genuine expanded empty report (9008) in recycle_reports
        stub_html = _fleet_html(expanded_ids=set())
        stub_msg = parse_inbox_messages_html(stub_html, folder_type="fleet")[0]
        bridge.ctx.db.record_game_messages(
            [
                InboxMessage(
                    msg_uid="recycle:9007",
                    server_msg_id="9007",
                    folder_type="fleet",
                    category="recycle_report",
                    sender="Recycler",
                    subject="Recycling report [02:380:07]",
                    msg_date_text="2026-11-28 03:00:00",
                    coords="02:380:07",
                    body_text="2026-11-28 03:00:00 Recycler Recycling report [02:380:07]",
                    raw_html=stub_msg.raw_html,
                    parsed_data={
                        "coords": "02:380:07",
                        "harvested": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                        "recycler_count": 0,
                        "full_body": False,
                    },
                    body_complete=True,
                ),
                InboxMessage(
                    msg_uid="recycle:9008",
                    server_msg_id="9008",
                    folder_type="fleet",
                    category="recycle_report",
                    sender="Recycler",
                    subject="Recycling report [02:380:08]",
                    msg_date_text="2026-11-28 03:00:00",
                    coords="02:380:08",
                    body_text=(
                        "Your fleet arrived at the coordinates [02:380:08]. "
                        "Too bad for them that they couldn't find any more resources there. So they fly back!"
                    ),
                    raw_html="",
                    parsed_data={
                        "coords": "02:380:08",
                        "harvested": {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0},
                        "recycler_count": 0,
                        "full_body": True,
                    },
                    body_complete=True,
                ),
            ]
        )
        known_before = bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="fleet")
        assert "9007" not in known_before  # 0/0/0/0 header-only stub is NOT marked complete (self-healing!)
        assert "9008" in known_before  # genuine zero-harvest report with full body IS complete

        bridge.ctx.galaxy_debris_amounts["02:380:01"] = {
            "pig_iron": 12_000,
            "metal": 8_000,
            "kryptonite": 0,
            "spice": 0,
        }
        bridge.ctx.galaxy_debris_amounts["02:380:05"] = {"pig_iron": 20_000, "metal": 0, "kryptonite": 0, "spice": 0}
        bridge.intel_sync.sync_spio_if_unread(
            cli,  # type: ignore[arg-type]
            _sample_state(unread={"fleet": 6, "total": 6}),
            force=True,
        )
        reports_after_1 = bridge.ctx.db.get_recycle_reports(limit=50)
        sids_after_1 = {str(r.get("server_msg_id") or "") for r in reports_after_1}
        assert {"9001", "9002", "9003", "9004"}.issubset(sids_after_1)
        assert "9005" not in sids_after_1 and "9006" not in sids_after_1
        assert "02:380:01" not in bridge.ctx.galaxy_debris_amounts
        assert "02:380:05" in bridge.ctx.galaxy_debris_amounts

        known_after_1 = bridge.ctx.db.get_known_complete_server_msg_ids(folder_type="fleet")
        assert {"9001", "9002", "9003", "9004"}.issubset(known_after_1)
        assert "9005" not in known_after_1 and "9006" not in known_after_1
    finally:
        bridge.close()
