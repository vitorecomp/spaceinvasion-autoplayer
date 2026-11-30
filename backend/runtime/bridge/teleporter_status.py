"""Daily Europe/Berlin & post-build Teleporter (`b18`) status sync, persistence, and rate metrics."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
from weakref import WeakKeyDictionary

from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.teleporter_status import (
    TELEPORTER_META_KEY,
    apply_teleporter_jump_delta,
    apply_teleporter_observation,
    build_teleporter_status_payload,
    is_teleporter_planet_due,
)
from backend.parsing.teleporter import TeleporterPageData, parse_teleporter_detail
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import ExecutionResult, select_planet_for_teleporter_sync

_LOGGER = logging.getLogger(__name__)
_TELEPORTER_MEM: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


def _load_raw_meta(ctx: BridgeContext) -> dict[str, object]:
    if ctx.db is not None:
        raw = ctx.db.load_meta_json(TELEPORTER_META_KEY)
        if isinstance(raw, Mapping):
            out = dict(raw)
            _TELEPORTER_MEM[ctx] = dict(out)
            return out
    return dict(_TELEPORTER_MEM.get(ctx, {}))


def _save_raw_meta(ctx: BridgeContext, data: dict[str, object], *, ts: float) -> None:
    if ctx.db is not None:
        ctx.db.save_meta_json(TELEPORTER_META_KEY, data, ts=ts)
    _TELEPORTER_MEM[ctx] = dict(data)
    ctx.invalidate_dashboard_cache()


def get_teleporter_mem_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return lock-free Teleporter status from in-memory mirror without touching DB."""
    planets = ctx.last_state.planets if ctx.last_state is not None else ()
    return build_teleporter_status_payload(_TELEPORTER_MEM.get(ctx, {}), state_planets=planets, now_ts=now_ts)


def get_teleporter_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized `dashboard.teleporter` dictionary from persisted meta & state."""
    planets = ctx.last_state.planets if ctx.last_state is not None else ()
    return build_teleporter_status_payload(_load_raw_meta(ctx), state_planets=planets, now_ts=now_ts)


def record_teleporter_observation(
    ctx: BridgeContext,
    planet: PlanetState,
    parsed: TeleporterPageData,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Persist one parsed `internalDetail&type=building&id=18` reading and update 2-point rate."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    meta = _load_raw_meta(ctx)
    raw_planets = meta.get("planets")
    planets_map: dict[str, object] = dict(raw_planets) if isinstance(raw_planets, Mapping) else {}
    pid_key = str(int(planet.planet_id))
    prev = planets_map.get(pid_key)
    updated_entry = apply_teleporter_observation(
        prev if isinstance(prev, Mapping) else None,
        planet_id=int(planet.planet_id),
        coords=str(planet.coords or ""),
        name=str(planet.name or ""),
        level=max(int(parsed.level), int(planet.building_level(18))),
        particles_current=parsed.particles_current,
        particles_max=parsed.particles_max,
        portal_active=parsed.portal_active,
        portal_countdown_seconds=parsed.portal_countdown_seconds,
        portal_countdown_text=parsed.portal_countdown_text,
        charge_rate_text=parsed.charge_rate_text,
        surplus_energy=parsed.surplus_energy,
        urplasma_detected=parsed.urplasma_detected,
        now_ts=eff_now,
    )
    planets_map[pid_key] = updated_entry
    meta["planets"] = planets_map
    _save_raw_meta(ctx, meta, ts=eff_now)
    return get_teleporter_status(ctx, now_ts=eff_now)


def _record_raw_obs_dict(
    planets_map: dict[str, object],
    pid_key: str,
    raw_obs: Mapping[str, object],
    *,
    fallback_ts: float,
) -> None:
    prev = planets_map.get(pid_key)
    obs_ts = safe_api_float(raw_obs.get("observed_ts"), fallback_ts)
    p_cur_raw = raw_obs.get("particles_current")
    p_max_raw = raw_obs.get("particles_max")
    cd_raw = raw_obs.get("portal_countdown_seconds")
    eng_raw = raw_obs.get("surplus_energy")
    p_act_raw = raw_obs.get("portal_active")
    cd_txt_raw = raw_obs.get("portal_countdown_text")
    rate_txt_raw = raw_obs.get("charge_rate_text")
    planets_map[pid_key] = apply_teleporter_observation(
        prev if isinstance(prev, Mapping) else None,
        planet_id=safe_api_int(raw_obs.get("planet_id"), safe_api_int(pid_key, 0)),
        coords=str(raw_obs.get("coords") or ""),
        name=str(raw_obs.get("name") or ""),
        level=max(0, safe_api_int(raw_obs.get("level"), 0)),
        particles_current=safe_api_int(p_cur_raw, 0) if isinstance(p_cur_raw, int) else None,
        particles_max=safe_api_int(p_max_raw, 0) if isinstance(p_max_raw, int) else None,
        portal_active=p_act_raw if isinstance(p_act_raw, bool) else None,
        portal_countdown_seconds=safe_api_int(cd_raw, 0) if isinstance(cd_raw, int) else None,
        portal_countdown_text=str(cd_txt_raw) if isinstance(cd_txt_raw, str) else None,
        charge_rate_text=str(rate_txt_raw) if isinstance(rate_txt_raw, str) else None,
        surplus_energy=safe_api_int(eng_raw, 0) if isinstance(eng_raw, int) else None,
        urplasma_detected=bool(raw_obs.get("urplasma_detected", False)),
        now_ts=obs_ts if obs_ts > 0.0 else fallback_ts,
    )


def record_teleporter_execution_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    now_ts: float | None = None,
) -> None:
    """Persist observations and jump particle deltas emitted by `TELEPORTER_INSPECT`/`TELEPORTER_JUMP`."""
    if res.action.kind not in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP"):
        return
    if not isinstance(res.details, Mapping):
        return
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    meta = _load_raw_meta(ctx)
    raw_planets = meta.get("planets")
    planets_map: dict[str, object] = dict(raw_planets) if isinstance(raw_planets, Mapping) else {}
    changed = False

    raw_deltas = res.details.get("teleporter_jump_deltas")
    handled_pids: set[str] = set()
    if isinstance(raw_deltas, Mapping) and res.executed:
        for pid_k, d_row in raw_deltas.items():
            if not isinstance(d_row, Mapping):
                continue
            pid_s = str(pid_k)
            prev = planets_map.get(pid_s)
            p_b = d_row.get("particles_before")
            p_a = d_row.get("particles_after")
            p_m = d_row.get("particles_max")
            planets_map[pid_s] = apply_teleporter_jump_delta(
                prev if isinstance(prev, Mapping) else None,
                planet_id=safe_api_int(d_row.get("planet_id"), safe_api_int(pid_s, 0)),
                coords=str(d_row.get("coords") or ""),
                name=str(d_row.get("name") or ""),
                level=max(1, safe_api_int(d_row.get("level"), 1)),
                particles_before=safe_api_int(p_b, 0) if isinstance(p_b, int) else None,
                particles_after=safe_api_int(p_a, 0) if isinstance(p_a, int) else None,
                particles_max=safe_api_int(p_m, 0) if isinstance(p_m, int) else None,
                now_ts=safe_api_float(d_row.get("ts"), eff_now),
            )
            handled_pids.add(pid_s)
            changed = True

    raw_obs_map = res.details.get("teleporter_observations")
    if isinstance(raw_obs_map, Mapping):
        for pid_k, obs_row in raw_obs_map.items():
            pid_s = str(pid_k)
            if pid_s in handled_pids or not isinstance(obs_row, Mapping):
                continue
            _record_raw_obs_dict(planets_map, pid_s, obs_row, fallback_ts=eff_now)
            changed = True

    if changed:
        meta["planets"] = planets_map
        _save_raw_meta(ctx, meta, ts=eff_now)


def _select_planet_for_teleporter_sync(
    ctx: BridgeContext,
    client: GameBrowserClient,
    planet_count: int,
    current_active_pid: int | None,
    planet_id: int,
    *,
    priority: str,
) -> bool:
    if planet_count <= 1 or (current_active_pid is not None and int(current_active_pid) == planet_id):
        return True
    try:
        return select_planet_for_teleporter_sync(
            client,
            planet_count,
            current_active_pid,
            planet_id,
            priority=priority,
        )
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        return False


def _effective_b18_level(ctx: BridgeContext, planet: PlanetState) -> int:
    lvl = planet.building_level(18)
    if lvl >= 1 or planet.buildings:
        return lvl
    prev = ctx.last_state
    if prev is None:
        return lvl
    for prev_p in prev.planets:
        if int(prev_p.planet_id) == int(planet.planet_id):
            return max(lvl, prev_p.building_level(18))
    return lvl


def sync_teleporter_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient,
    state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Read `internalDetail&type=building&id=18` once per Berlin day (and after build completion) if any `b18 >= 1`."""
    if state is None or ctx.rate_limit_remaining() > 0.0 or is_planet_switch_hold_active(ctx):
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    meta = _load_raw_meta(ctx)
    raw_planets = meta.get("planets")
    stored_map: Mapping[str, object] = raw_planets if isinstance(raw_planets, Mapping) else {}

    due_planets: list[tuple[PlanetState, int]] = []
    for p in state.planets:
        if normalize_planet_type(p) != "normal":
            continue
        b18_lvl = _effective_b18_level(ctx, p)
        if b18_lvl < 1:
            continue
        raw_entry = stored_map.get(str(p.planet_id))
        typed_entry = raw_entry if isinstance(raw_entry, Mapping) else None
        if is_teleporter_planet_due(typed_entry, current_level=b18_lvl, now_ts=eff_now):
            due_planets.append((p, b18_lvl))
    if not due_planets:
        return False

    planet_count = len(state.planets)
    orig_active_pid = state.active_planet_id
    cur_active_pid = orig_active_pid
    any_updated = False
    switched_away = False
    with page_purpose("teleporter", rank=RANK_PAGE_KIND):
        for planet, b18_lvl in due_planets:
            try:
                target_pid = int(planet.planet_id)
                if cur_active_pid is not None and target_pid != int(cur_active_pid) and planet_count > 1:
                    if not _select_planet_for_teleporter_sync(
                        ctx, client, planet_count, cur_active_pid, target_pid, priority=priority
                    ):
                        continue
                    cur_active_pid = target_pid
                    switched_away = True
                raw_html = call_with_optional_priority(client.open_building_detail, 18, priority=priority)
                html = raw_html if isinstance(raw_html, str) else ""
                if not html.strip():
                    continue
                parsed = parse_teleporter_detail(html, buildings_level_hint=b18_lvl)
                record_teleporter_observation(ctx, planet, parsed, now_ts=eff_now)
                any_updated = True
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Periodic teleporter detail sync failed for planet %s", planet.planet_id, exc_info=True)
        if switched_away and orig_active_pid is not None and cur_active_pid != int(orig_active_pid):
            try:
                _select_planet_for_teleporter_sync(
                    ctx, client, planet_count, cur_active_pid, int(orig_active_pid), priority=priority
                )
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except BRIDGE_RUNTIME_ERRORS:
                ctx.active_planet_confirmed = False
    return any_updated


__all__ = [
    "get_teleporter_mem_status",
    "get_teleporter_status",
    "record_teleporter_execution_outcome",
    "record_teleporter_observation",
    "sync_teleporter_status_if_due",
]
