"""Read-only `research_queue` handler and post-run research cache refresh helper."""

from __future__ import annotations

from dataclasses import dataclass

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.research_queue_state import is_research_slot_busy
from backend.planner.research_program import select_lab_planet
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._research_queue_view import build_research_queue_payload
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.session.client import GameBrowserClient


@dataclass(frozen=True)
class ResearchQueueParams:
    """Parameters for `research_queue`."""

    refresh: bool = False


def maybe_refresh_post_run_research(
    bridge: BrowserBridgeFacade,
    client: GameBrowserClient,
    state: GameState,
    *,
    act_r: bool,
    fast_resume: bool,
    act_b: bool,
    act_s: bool,
    eff_inc_h: bool,
    obs_home: bool,
    obs_active: bool,
) -> tuple[GameState, bool]:
    """Re-read `internalResearch` on the lab planet when a running job just cleared linkless offers."""
    ctx = bridge.ctx
    res_busy_now = is_research_slot_busy(state, now_ts=resolve_bridge_now_wall(ctx, state))
    need_refresh = (
        not act_r
        and not fast_resume
        and not res_busy_now
        and not has_active_hostile_attack(state)
        and ctx.strategy_config.allow_research
        and (
            ctx.research_offers_stale
            or not state.research_offers
            or not any(o.research_href for o in state.research_offers)
        )
    )
    if not need_refresh:
        return state, act_r
    lab_now = select_lab_planet(state)
    if lab_now is None or lab_now.building_level(8) < 1:
        return state, act_r
    refreshed = bridge.state_cache.read_snapshot(
        client,
        include_buildings=False,
        include_research=True,
        include_shipyard=False,
        include_home=False,
        return_home=False,
        priority="normal",
        research_planet_id=int(lab_now.planet_id),
    )
    recorded = bridge.state_cache.record_state(
        refreshed,
        fetched_buildings=act_b,
        fetched_research=True,
        fetched_shipyard=act_s,
        fetched_home=bool(eff_inc_h and obs_home),
        observed_active_planet=obs_active,
    )
    return recorded, True


def handle_research_queue(bridge: BrowserBridgeFacade, params: ResearchQueueParams) -> dict[str, object]:
    """Handle `research_queue` from cache or live `internalResearch` when `refresh=True`."""
    if not params.refresh and bridge.ctx.last_state is not None:
        with bridge.ctx.state_lock:
            st = bridge.names.apply_custom_planet_names_to_state(bridge.ctx.last_state) or bridge.ctx.last_state
            sp = get_space_pass_status(bridge.ctx)
            return build_research_queue_payload(bridge.ctx, st, space_pass_status=sp)
    if params.refresh:

        def _run_live(session: BrowserCommandSession) -> dict[str, object]:
            lab_hint = select_lab_planet(bridge.ctx.last_state) if bridge.ctx.last_state is not None else None
            st = session.cached_or_fetch(
                include_buildings=False,
                include_research=True,
                include_shipyard=False,
                include_home=False,
                research_planet_id=int(lab_hint.planet_id) if lab_hint is not None else None,
            )
            disp_st = bridge.names.apply_custom_planet_names_to_state(st) or st
            return build_research_queue_payload(
                bridge.ctx, disp_st, space_pass_status=get_space_pass_status(bridge.ctx)
            )

        return run_browser_command(bridge, "research_queue", {"refresh": True}, _run_live)
    return build_research_queue_payload(bridge.ctx, None, space_pass_status=get_space_pass_status(bridge.ctx))
