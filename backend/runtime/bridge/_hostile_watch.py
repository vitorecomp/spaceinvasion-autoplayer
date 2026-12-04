"""Hostile attack watch-window state, home-check timestamping, and tutorial capture persistence."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import hashlib
import json
import logging
import math
import time

from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    alert_watch_key,
    is_harmless_enemy_alert,
    is_hostile_attack_alert,
)
from backend.core.model import GameState
from backend.parsing import home_origin_coords, parse_home_metadata, parse_speed_bonus, parse_tutorial_from_home
from backend.runtime.bridge._advent_state import observe_advent_home_html
from backend.runtime.bridge._christmas_state import observe_christmas_header_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_recall import (
    hydrate_escape_recall_payload,
    serialize_escape_recall_payload,
    sync_escape_recall_on_home_record,
)
from backend.runtime.bridge._gold_shop_state import observe_gold_header_html
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    hl_rt,
    resolve_bridge_now_wall,
    sync_hostile_lifecycle_on_record,
)
from backend.runtime.bridge._hostile_lifecycle_io import (
    hydrate_hostile_lifecycle_payload,
    serialize_hostile_lifecycle_payload,
)
from backend.runtime.bridge._state_freshness import home_refresh_cooldown_seconds, note_planet_page_seen
from backend.runtime.bridge.operator_alerts import notify_hostile_fleet_alerts
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.client import is_server_rate_limit_html

_LOGGER = logging.getLogger(__name__)


def read_client_snapshot_flags(client: object) -> tuple[bool, bool]:
    """Read ``(observed_active_planet, observed_home)`` flags from a browser client."""
    try:
        obs_active = bool(client.last_snapshot_observed_active_planet)  # type: ignore[attr-defined]
    except AttributeError:
        obs_active = False
    try:
        obs_home = bool(client.last_snapshot_observed_home)  # type: ignore[attr-defined]
    except AttributeError:
        obs_home = True
    return obs_active, obs_home


def sync_hostile_watch_state(
    ctx: BridgeContext,
    state: GameState,
    *,
    fetched_home: bool,
    now_ts: float | None = None,
) -> None:
    """Record ``last_home_check_ts``, alert lifecycle transitions, and first-seen lead times."""
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    active_rem: dict[str, float] = {}
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert):
            continue
        wkey = alert_watch_key(alert)
        rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
        rem_val = float(rem_s) if (rem_s is not None and math.isfinite(rem_s) and rem_s >= 0.0) else 0.0
        if wkey not in active_rem or rem_val < active_rem[wkey]:
            active_rem[wkey] = round(rem_val, 3)

    if fetched_home:
        ctx.last_home_check_ts = round(eff_now, 3)
        for existing_key in list(ctx.hostile_watch_first_rem.keys()):
            if existing_key not in active_rem:
                ctx.hostile_watch_first_rem.pop(existing_key, None)

    for wkey, rem_val in active_rem.items():
        if wkey not in ctx.hostile_watch_first_rem:
            ctx.hostile_watch_first_rem[wkey] = rem_val
    hl = hl_rt(ctx)
    with HL_LOCK:
        pre_active_keys = set(hl.active_attacks.keys())
    sync_hostile_lifecycle_on_record(ctx, state, fetched_home=fetched_home, now_ts=eff_now)
    recalled_keys: set[str] = set()
    if fetched_home and pre_active_keys:
        with HL_LOCK:
            recalled_keys = pre_active_keys - set(hl.active_attacks.keys()) - set(hl.pending_battle_checks.keys())
    sync_escape_recall_on_home_record(
        ctx,
        state,
        fetched_home=fetched_home,
        recalled_alert_keys=recalled_keys,
        now_ts=eff_now,
    )
    if fetched_home or recalled_keys:
        from backend.runtime.bridge._notif_autoclose import resolve_hostile_escape_notifications_locked

        resolve_hostile_escape_notifications_locked(
            ctx,
            state=state,
            resolved_alert_keys=tuple(sorted(recalled_keys)),
            reason_text=(
                "Hostile attack recalled before impact" if recalled_keys else "Hostile alert resolved on home read"
            ),
            fetched_home=fetched_home,
            now_ts=eff_now,
        )


def serialize_hostile_watch_payload(ctx: BridgeContext) -> dict[str, object]:
    """Serialize ``last_home_check_ts``, watched lead times, and active hostile lifecycle state."""
    first_seen = {
        str(k): round(float(v), 3)
        for k, v in ctx.hostile_watch_first_rem.items()
        if str(k) and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0.0
    }
    lhc = ctx.last_home_check_ts
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state)
    return {
        "last_home_check_ts": (
            round(float(lhc), 3)
            if (isinstance(lhc, (int, float)) and not isinstance(lhc, bool) and lhc > 0.0)
            else None
        ),
        "hostile_watch_first_rem": first_seen,
        **serialize_hostile_lifecycle_payload(ctx, now_wall=eff_now),
        **serialize_escape_recall_payload(ctx, now_wall=eff_now),
    }


def hydrate_hostile_watch_payload(ctx: BridgeContext, rt: Mapping[str, object]) -> None:
    """Restore ``last_home_check_ts``, watched lead times, and active hostile alerts from DB runtime state."""
    lhc = safe_api_float(rt.get("last_home_check_ts"), 0.0)
    if lhc > 0.0:
        ctx.last_home_check_ts = round(lhc, 3)
    raw_first = rt.get("hostile_watch_first_rem")
    if isinstance(raw_first, Mapping):
        restored: dict[str, float] = {}
        for raw_k, raw_v in raw_first.items():
            key_s = str(raw_k or "").strip()
            val_f = safe_api_float(raw_v, -1.0)
            if key_s and val_f >= 0.0:
                restored[key_s] = round(val_f, 3)
        ctx.hostile_watch_first_rem = restored
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state)
    hydrate_hostile_lifecycle_payload(ctx, rt, now_wall=eff_now)
    hydrate_escape_recall_payload(ctx, rt, now_wall=eff_now)


def record_tutorial_escape_capture(
    ctx: BridgeContext,
    capture: object,
    *,
    now_ts: float | None = None,
) -> None:
    """Persist redacted tutorial escape-flight HTML + ``var faData`` once per distinct snapshot."""
    if not isinstance(capture, Mapping) or not capture:
        return
    clean_cap = sanitize_json_dict(dict(capture))
    raw_json = json.dumps(clean_cap, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    sig = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
    ctx.last_tutorial_escape_capture = clean_cap
    if sig == ctx.last_tutorial_escape_capture_sig:
        return
    ctx.last_tutorial_escape_capture_sig = sig
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return
    eff_now = time.time() if now_ts is None else float(now_ts)
    ctx.db.save_meta_json("tutorial_escape_capture", clean_cap, ts=eff_now)
    task_msg = bounded_api_str(clean_cap.get("task_text") or "Tutorial escape-flight step captured", default="")
    ctx.db.record_runtime_event(
        "tutorial_escape_capture",
        source="bridge",
        message=task_msg[:240],
        details=clean_cap,
        ts=eff_now,
    )


def apply_home_html_refresh(
    ctx: BridgeContext,
    record_state_fn: Callable[..., GameState],
    base_state: GameState,
    home_html: object,
    *,
    tutorial_capture: object = None,
) -> GameState:
    """Parse valid ``internalHome`` HTML onto ``base_state`` and record with ``fetched_home=True``."""
    record_tutorial_escape_capture(ctx, tutorial_capture)
    if (
        not isinstance(home_html, str)
        or not home_html
        or is_server_rate_limit_html(home_html)
        or "bitmeup-login" in home_html.lower()
        or "sip-tab-universe" in home_html.lower()
    ):
        return base_state
    home_orig = home_origin_coords(home_html, base_state.planets)
    home_pid, h_spd, h_newbie, h_q, h_al = parse_home_metadata(home_html, origin_coords=home_orig, now_ts=time.time())
    h_sb = parse_speed_bonus(home_html)
    tut_home = parse_tutorial_from_home(home_html)
    observe_advent_home_html(ctx, home_html)
    observe_christmas_header_html(ctx, home_html)
    observe_gold_header_html(ctx, home_html)
    p_ids = {p.planet_id for p in base_state.planets}
    updated = replace(
        base_state,
        tutorial=tut_home if tut_home is not None else base_state.tutorial,
        active_queues=h_q,
        fleet_alerts=h_al,
        newbie_protection=bool(h_newbie),
        speedup_factor=h_spd if h_spd is not None else base_state.speedup_factor,
        speed_bonus=h_sb if h_sb is not None else base_state.speed_bonus,
        active_planet_id=(home_pid if (home_pid is not None and home_pid in p_ids) else base_state.active_planet_id),
    )
    return record_state_fn(
        updated,
        fetched_buildings=ctx.last_buildings_fetched,
        fetched_home=True,
        observed_active_planet=(home_pid is not None and home_pid in p_ids),
    )


def maybe_record_client_tutorial_capture(ctx: BridgeContext, tut_cap: object) -> None:
    """Persist ``tut_cap`` when it is a non-empty mapping."""
    if isinstance(tut_cap, Mapping) and tut_cap:
        record_tutorial_escape_capture(ctx, tut_cap)


def update_home_freshness_after_record(
    ctx: BridgeContext,
    state: GameState,
    *,
    prev: GameState | None,
    now_mono: float,
    fetched_buildings: bool,
    fetched_shipyard: bool,
    fetched_home: bool,
    observed_active_planet: bool,
    update_snapshot_ts: bool,
) -> None:
    """Update home-page freshness, planet-page tracking, and confirmation flags during ``record_state``."""
    if fetched_home:
        ctx.last_home_fetched = True
        ctx.last_home_at = now_mono
    elif update_snapshot_ts and (
        prev is None
        or not ctx.last_home_fetched
        or ctx.last_home_at is None
        or (now_mono - ctx.last_home_at) > home_refresh_cooldown_seconds(state)
    ):
        ctx.last_home_fetched = False
    if fetched_buildings or fetched_shipyard or fetched_home:
        note_planet_page_seen(ctx, state.active_planet_id, now_mono=now_mono)
    if observed_active_planet or len(state.planets) <= 1:
        ctx.active_planet_confirmed = True


def record_hostile_watch_and_alerts(
    ctx: BridgeContext,
    state: GameState,
    *,
    fetched_home: bool,
    now_ts: float | None = None,
) -> None:
    """Record watch-window state and dispatch hostile fleet phone alerts."""
    sync_hostile_watch_state(ctx, state, fetched_home=fetched_home, now_ts=now_ts)
    if not (
        fetched_home or any((bool(fa.hostile) or is_harmless_enemy_alert(fa)) for fa in (state.fleet_alerts or ()))
    ):
        return
    try:
        notify_hostile_fleet_alerts(ctx, state=state)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to sync hostile fleet phone alerts", exc_info=True)


def read_client_snapshot_meta(client: object) -> tuple[bool | None, object, object, bool]:
    """Read optional client snapshot metadata without `getattr` (handles minimal test doubles)."""
    try:
        bonus_seen = client.last_home_daily_bonus_present  # type: ignore[attr-defined]
    except AttributeError:
        bonus_seen = None
    try:
        bu_seen = client.last_building_upgrades  # type: ignore[attr-defined]
    except AttributeError:
        bu_seen = None
    try:
        tut_cap = client.last_tutorial_escape_capture  # type: ignore[attr-defined]
    except AttributeError:
        tut_cap = None
    try:
        obs_active = bool(client.last_snapshot_observed_active_planet)  # type: ignore[attr-defined]
    except AttributeError:
        obs_active = False
    return (bonus_seen if isinstance(bonus_seen, bool) else None), bu_seen, tut_cap, obs_active


def read_client_snapshot_fetch_flags(
    client: object,
    *,
    requested_buildings: bool,
    requested_research: bool,
    requested_shipyard: bool,
) -> tuple[bool, bool, bool]:
    """Read actual panel fetch flags from ``client`` without ``getattr``, handling test doubles safely."""
    try:
        short_circuited = client.last_snapshot_short_circuited_for_hostile  # type: ignore[attr-defined]
    except AttributeError:
        short_circuited = False
    if short_circuited is True:
        return False, False, False
    return requested_buildings, requested_research, requested_shipyard


__all__ = [
    "apply_home_html_refresh",
    "hydrate_hostile_watch_payload",
    "maybe_record_client_tutorial_capture",
    "read_client_snapshot_fetch_flags",
    "read_client_snapshot_flags",
    "read_client_snapshot_meta",
    "record_hostile_watch_and_alerts",
    "record_tutorial_escape_capture",
    "serialize_hostile_watch_payload",
    "sync_hostile_watch_state",
    "update_home_freshness_after_record",
]
