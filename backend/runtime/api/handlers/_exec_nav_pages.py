"""Page navigation (`navigate`) and inbox message sync (`sync_messages`) browser handlers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
import time

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.parsing import (
    extract_galaxy_system_coords,
    has_game_statistics,
    parse_building_upgrades,
    parse_daily_login_bonus,
    parse_economy_rates,
    parse_galaxy_system_html,
    parse_game_statistics,
    parse_home_metadata,
    parse_space_pass,
    parse_synth_page,
    parse_universe_research_records,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_nav_frames import open_navigate_tool_subpage, resolve_navigate_action_source
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._advent_state import observe_advent_home_html
from backend.runtime.bridge._christmas_state import observe_christmas_header_html, observe_event_shop_html
from backend.runtime.bridge._gold_shop_state import observe_nav_gold_html
from backend.runtime.bridge._helpers import (
    ALLOWED_HEADER_BAR_ACTIONS,
    ALLOWED_TOOL_SUBPAGES,
    BRIDGE_RUNTIME_ERRORS,
    parse_command_int,
    redact_api_payload,
    sanitize_json_dict,
)
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, is_commander_automation_request
from backend.runtime.bridge._ledgers_transmitter import observe_transmitter_html
from backend.runtime.bridge._ledgers_universe import ingest_universe_page_for_ctx
from backend.runtime.bridge._message_budget import (
    SYNC_MESSAGES_DEFAULT_MAX_PAGES,
    SYNC_MESSAGES_DEFAULT_MAX_SECONDS,
    SYNC_MESSAGES_MAX_PAGES_CAP,
    SYNC_MESSAGES_MAX_SECONDS_CAP,
)
from backend.runtime.bridge._shop_purchase_counts import get_enriched_gold_shop_status
from backend.runtime.bridge._space_pass import record_space_pass_observed
from backend.runtime.bridge.specialization import observe_specialization_html
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html
from backend.session.client._event_nav import open_header_bar_action_impl
from backend.session.executor import ActionExecutor

_DIRECT_URL_FALLBACK_ACTIONS: frozenset[str] = frozenset(
    "internalStatistics internalToplist internalUniverse internalSettings "
    "internalAlienScan internalAlienShop internalAlienBossRanking".split()
)
_PLANET_SELECT_ACTIONS: frozenset[str] = frozenset(
    "internalBuildings internalEconomy internalResearch "
    "internalWeaponFactory internalTransmitter internalSpacePass".split()
)


@dataclass(frozen=True)
class NavigateParams:
    """Parameters for `navigate`."""

    action: object = None
    galaxy: object = None
    system: object = None
    message_type: object = None
    building_detail_id: object = None
    include_html: bool = False
    return_home: bool = False


@dataclass(frozen=True)
class SyncMessagesParams:
    """Parameters for `sync_messages`."""

    max_seconds: float = field(
        default=SYNC_MESSAGES_DEFAULT_MAX_SECONDS,
        metadata={
            "bounds": FieldBounds(
                min_val=1.0,
                max_val=SYNC_MESSAGES_MAX_SECONDS_CAP,
                description="Hard wall-clock budget in seconds (default 45, max 120).",
            )
        },
    )
    max_pages: int = field(
        default=SYNC_MESSAGES_DEFAULT_MAX_PAGES,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=SYNC_MESSAGES_MAX_PAGES_CAP,
                description="Maximum page passes per message folder (default 2, max 20).",
            )
        },
    )


@dataclass(frozen=True)
class InboxSweepParams:
    """Parameters for `inbox_sweep`."""

    dry_run: bool = True


def _navigate_open_html(client: GameBrowserClient, action: str, params: NavigateParams) -> str:
    gal_int = parse_command_int("galaxy", params.galaxy, allow_none=True, min_val=1, max_val=1000)
    sys_int = parse_command_int("system", params.system, allow_none=True, min_val=1, max_val=1000)
    call_with_optional_priority(client.ensure_in_game, priority="interactive")
    if action in ALLOWED_TOOL_SUBPAGES:
        return open_navigate_tool_subpage(client, action)
    if action in ALLOWED_HEADER_BAR_ACTIONS:
        try:
            return str(
                call_with_optional_priority(open_header_bar_action_impl, client, action, priority="interactive") or ""
            )
        except LookupError as exc:
            raise ApiRequestError(
                f"Visible header link for {action!r} was not found.",
                error_code="header_link_not_found",
                field="action",
            ) from exc
    if action == "internalGalaxy" and (gal_int is not None or sys_int is not None):
        return str(
            call_with_optional_priority(client.open_galaxy, galaxy=gal_int, system=sys_int, priority="interactive")
            or ""
        )
    if action == "internalMessages" and isinstance(params.message_type, str):
        return str(
            call_with_optional_priority(client.open_messages, params.message_type.strip(), priority="interactive") or ""
        )
    if action == "internalBuildings" and params.building_detail_id is not None:
        b_det_id = parse_command_int("building_detail_id", params.building_detail_id, min_val=1, max_val=99)
        assert b_det_id is not None
        return str(call_with_optional_priority(client.open_building_detail, b_det_id, priority="interactive") or "")
    try:
        return str(call_with_optional_priority(client.navigate_menu, action, priority="interactive") or "")
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        if action not in _DIRECT_URL_FALLBACK_ACTIONS or client.driver is None:
            raise
        sid_q = str(client._resolve_sid_query() or "")
        q_str = f"action={action}" + (f"&{sid_q}" if sid_q else "")
        tgt_url = client._build_internal_url(q_str)
        tok = client._mark_frame_navigation("F_Hauptframe")
        client._switch_frame("F_Hauptframe")
        client.driver.execute_script("location.href = arguments[0];", tgt_url)
        return str(client._wait_frame_ready("F_Hauptframe", expected_action=action, nav_token=tok) or "")


def _detect_nav_observed_planet(bridge: BrowserBridgeFacade, action: str, html: str) -> int | None:
    ctx = bridge.ctx
    if not html:
        return None
    observe_christmas_header_html(ctx, html)
    if observe_nav_gold_html(ctx, action, html):
        bridge.refresh_bot_control_status_snapshot()
        if ctx.snapshot_publisher.current() is not None:
            bridge.publish_section_snapshot({"gold_shop": get_enriched_gold_shop_status(ctx)})
    if action == "internalHome":
        low_h = html.lower()
        if not is_server_rate_limit_html(html) and "bitmeup-login" not in low_h and "sip-tab-universe" not in low_h:
            db_info = parse_daily_login_bonus(html)
            bridge.note_daily_login_bonus_seen_locked(present=bool(db_info.get("present", False)), daily_info=db_info)
            observe_advent_home_html(ctx, html)
            if db_info.get("present"):
                bridge.refresh_bot_control_status_snapshot()
            return parse_home_metadata(html)[0]
        return None
    if action == "internalFleet" and ctx.last_state is not None:
        nav_fc = ActionExecutor._extract_internal_fleet_planet_coords(html)
        nav_fp = (
            next((p for p in ctx.last_state.planets if normalize_coords(p.coords) == nav_fc), None)
            if nav_fc
            else ctx.last_state.active_planet()
        )
        nav_slots = ActionExecutor._parse_internal_fleet_slot_status(html)
        if nav_slots is not None:
            bridge.record_observed_fleet_slots_locked(nav_fp, nav_slots[0], filled=nav_slots[1], state=ctx.last_state)
            bridge.lifecycle.persist_runtime_state()
        return nav_fp.planet_id if (nav_fp is not None and nav_fc) else None
    if action == "internalSpacePass" and (parsed_sp := parse_space_pass(html)) is not None:
        record_space_pass_observed(ctx, parsed_sp)
        bridge.publish_snapshot()
    elif action == "internalSpecs" and observe_specialization_html(ctx, html):
        bridge.publish_snapshot()
    elif action == "internalTransmitter" and observe_transmitter_html(ctx, html) is not None:
        bridge.publish_snapshot()
    elif action == "internalEventShop" and observe_event_shop_html(ctx, html) is not None:
        bridge.refresh_bot_control_status_snapshot()
    if action in _PLANET_SELECT_ACTIONS:
        return GameBrowserClient._extract_selected_planet_id(html, action)
    return None


def _process_navigate_side_effects(bridge: BrowserBridgeFacade, action: str, html: str) -> None:
    ctx = bridge.ctx
    if html and action == "internalUniverse":
        ingest_universe_page_for_ctx(ctx, html, state=ctx.last_state, source="nav:internalUniverse")
        ctx.invalidate_dashboard_cache()
    if html and action == "internalStatistics":
        nav_stats = parse_game_statistics(html)
        if has_game_statistics(nav_stats):
            bridge.record_game_statistics_locked(nav_stats)
            ctx.invalidate_dashboard_cache()
    if html and action in ("internalStatistics", "internalToplist") and ctx.db is not None:
        nav_srv_recs = parse_universe_research_records(html)
        if nav_srv_recs:
            st_nav = ctx.last_state
            ctx.db.refresh_universe_research_max(
                own_researches=(st_nav.researches if st_nav is not None else None),
                own_nick=(st_nav.nickname if st_nav is not None else ""),
                server_records=nav_srv_recs,
                source=f"nav:{action}",
            )
            ctx.invalidate_dashboard_cache()
    bot_status_dirty = False
    if html and action == "internalSynth":
        synth_st = parse_synth_page(html)
        if synth_st is not None:
            bridge.record_synth_state_locked(
                points=synth_st.points.points,
                used=synth_st.points.used,
                free=synth_st.points.free,
                active_ids=synth_st.active_ids,
                energy=synth_st.energy,
                deleted=synth_st.points.deleted,
            )
            ctx.invalidate_dashboard_cache()
            bot_status_dirty = True
    obs_nav_pid = _detect_nav_observed_planet(bridge, action, html)
    handled_econ = False
    if action == "internalEconomy":
        from backend.runtime.bridge._stacking_check import observe_economy_html

        observe_economy_html(ctx, html, planet_id=obs_nav_pid, state=ctx.last_state)
        upgrades = parse_building_upgrades(html)
        if upgrades is not None:
            bridge.record_building_upgrades_observed_locked(upgrades)
            ctx.invalidate_dashboard_cache()
            bot_status_dirty = True
        rates = parse_economy_rates(html)
        if rates and ctx.last_state is not None:
            valid_pid = (
                obs_nav_pid
                if isinstance(obs_nav_pid, int) and any(p.planet_id == obs_nav_pid for p in ctx.last_state.planets)
                else None
            )
            active_p = ctx.last_state.active_planet()
            target_pid = valid_pid or (active_p.planet_id if active_p is not None else None)
            if target_pid is not None:
                ctx.economy_rates[target_pid] = dict(rates)
                ctx.economy_sync_timestamps[target_pid] = time.time()
                if ctx.db is not None:
                    p_coords = next((p.coords for p in ctx.last_state.planets if p.planet_id == target_pid), "")
                    ctx.db.save_economy_rates(target_pid, p_coords, rates)
                switched = valid_pid is not None and ctx.last_state.active_planet_id != valid_pid
                offers = () if len(ctx.last_state.planets) > 1 else ctx.last_state.research_offers
                st_econ = (
                    replace(ctx.last_state, active_planet_id=valid_pid, research_offers=offers)
                    if switched
                    else ctx.last_state
                )
                bridge.state_cache.record_state(
                    st_econ,
                    fetched_buildings=(ctx.last_buildings_fetched and not switched),
                    fetched_home=False,
                    observed_active_planet=(valid_pid is not None),
                    update_snapshot_ts=False,
                )
                handled_econ = True
    if (
        not handled_econ
        and ctx.last_state is not None
        and isinstance(obs_nav_pid, int)
        and any(p.planet_id == obs_nav_pid for p in ctx.last_state.planets)
    ):
        bridge.state_cache.sync_observed_active_planet_state(ctx.last_state, obs_pid=obs_nav_pid, obs_confirmed=True)
    if bot_status_dirty:
        bridge.refresh_bot_control_status_snapshot()


def _process_navigate_galaxy(
    bridge: BrowserBridgeFacade,
    client: GameBrowserClient,
    html: str,
    gal_int: int | None,
    sys_int: int | None,
) -> tuple[int, int, int]:
    ctx = bridge.ctx
    bridge.observe_galaxy_universe_bounds_locked(client=client, html=html)
    coords_attr = client.last_galaxy_coords
    if (
        isinstance(coords_attr, tuple)
        and len(coords_attr) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in coords_attr)
    ):
        actual_gal = max(1, min(1000, game_data.cap_json_int(coords_attr[0])))
        actual_sys = max(1, min(1000, game_data.cap_json_int(coords_attr[1])))
    else:
        def_gal, def_sys = gal_int or 1, sys_int or 1
        if gal_int is None and sys_int is None and ctx.last_state is not None:
            ap = ctx.last_state.active_planet()
            if ap is not None:
                m_ap = re.search(r"(\d{1,2}):(\d{1,3})", ap.coords, re.ASCII)
                if m_ap:
                    def_gal, def_sys = int(m_ap.group(1)), int(m_ap.group(2))
        actual_gal, actual_sys = extract_galaxy_system_coords(html, default=(def_gal, def_sys))
    slots: list[object] = list(parse_galaxy_system_html(html, galaxy=actual_gal, system=actual_sys))
    bridge.persist_galaxy_scan(actual_gal, actual_sys, slots)
    ctx.last_galaxy_browser_coords = (actual_gal, actual_sys)
    saved_slots = bridge.persist_galaxy_slots(slots)
    if ctx.last_state is not None:
        bridge.state_cache.refresh_cached_economy(ctx.last_state)
    bridge.refresh_bot_control_status_snapshot()
    return actual_gal, actual_sys, saved_slots


def cmd_navigate(bridge: BrowserBridgeFacade, params: NavigateParams) -> dict[str, object]:
    """Handle `navigate` command."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        client = session.get_client()
        action, allowed_by = resolve_navigate_action_source(client, params.action)
        gal_int = parse_command_int("galaxy", params.galaxy, allow_none=True, min_val=1, max_val=1000)
        sys_int = parse_command_int("system", params.system, allow_none=True, min_val=1, max_val=1000)
        html = _navigate_open_html(client, action, params)
        _process_navigate_side_effects(bridge, action, html)
        res_payload: dict[str, object] = {
            "ok": True,
            "command": "navigate",
            "action": action,
            "allowed_by": allowed_by,
            "html_bytes": len(html),
        }
        if action == "internalGalaxy":
            actual_gal, actual_sys, saved_slots = _process_navigate_galaxy(bridge, client, html, gal_int, sys_int)
            res_payload["scanned_targets"] = saved_slots
            res_payload["galaxy"] = actual_gal
            res_payload["system"] = actual_sys
        if params.include_html:
            res_payload["html"] = redact_api_payload(html)
        if params.return_home:
            call_with_optional_priority(client.navigate_menu, "internalHome", priority="interactive")
        return sanitize_json_dict(res_payload)

    return run_browser_command(bridge, "navigate", {"action": params.action}, _run)


def cmd_sync_messages(bridge: BrowserBridgeFacade, params: SyncMessagesParams) -> dict[str, object]:
    """Handle `sync_messages` command."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        return bridge.ingest_messages_locked(
            session.get_client(),
            bridge.ctx.last_state,
            include_folders=True,
            delete_processed=True,
            priority="interactive",
            max_seconds=params.max_seconds,
            max_pages=params.max_pages,
        )

    return run_browser_command(
        bridge,
        "sync_messages",
        {"max_seconds": params.max_seconds, "max_pages": params.max_pages},
        _run,
    )


def cmd_inbox_sweep(bridge: BrowserBridgeFacade, params: InboxSweepParams) -> dict[str, object]:
    """Handle `inbox_sweep` command."""
    scheduled = bool(is_commander_automation_request())

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        return bridge.inbox_sweep_locked(
            session.get_client(),
            bridge.ctx.last_state,
            dry_run=params.dry_run,
            scheduled=scheduled,
            priority="interactive",
        )

    return run_browser_command(
        bridge,
        "inbox_sweep",
        {"dry_run": params.dry_run},
        _run,
    )
