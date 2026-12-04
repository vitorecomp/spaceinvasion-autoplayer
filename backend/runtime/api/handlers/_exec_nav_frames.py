"""Read-only `page_frames`, `menu_refresh`, and `home_check` browser commands."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import time
from typing import Literal

from backend.core.hostile_alerts import is_hostile_attack_alert
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.parsing import (
    extract_menu_action_links,
    home_origin_coords,
    parse_home_metadata,
    parse_speed_bonus,
    parse_tutorial_from_home,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._advent_state import observe_advent_home_html
from backend.runtime.bridge._christmas_state import observe_christmas_header_html
from backend.runtime.bridge._gold_shop_state import observe_gold_header_html
from backend.runtime.bridge._helpers import (
    ALLOWED_HEADER_BAR_ACTIONS,
    ALLOWED_MENU_ACTIONS,
    ALLOWED_TOOL_SUBPAGES,
    find_denylisted_menu_term,
    redact_api_payload,
    sanitize_json_dict,
)
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import (
    is_enemy_spy_watch_active,
    resolve_seconds_since_last_valid_home_observation,
)
from backend.runtime.bridge._hostile_watch import (
    apply_home_html_refresh,
    record_hostile_watch_and_alerts,
    record_tutorial_escape_capture,
)
from backend.runtime.bridge.merchant_status import record_merchant_menu_refresh
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html

_MENU_ACTION_TOKEN_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]{1,64}$", re.ASCII)
_NAVI_FRAME_ALIASES: tuple[str, ...] = ("Navi", "F_Navi")


@dataclass(frozen=True)
class PageFramesParams:
    """Parameters for `page_frames`."""

    frame: str | None = field(
        default=None,
        metadata={"bounds": FieldBounds(strip=True, allow_empty=False, max_len=128)},
    )
    include_html: bool = False


def cmd_page_frames(bridge: BrowserBridgeFacade, params: PageFramesParams) -> dict[str, object]:
    """Handle `page_frames` command without loading any page."""
    if params.include_html and params.frame is None:
        raise ApiRequestError(
            "Command parameter 'frame' is required when 'include_html' is true.",
            field="frame",
        )

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        client = session.get_client()
        if client.driver is None:
            raise SpaceInvasionAuthError("Browser driver is not attached.")
        snap = client.read_page_frames(frame=params.frame, include_html=params.include_html)
        if params.frame is not None and snap.selected_frame is None:
            available = ", ".join(item.name for item in snap.frames) or "(none)"
            raise ApiRequestError(
                f"Unknown frame {params.frame!r}; available frames: {available}.",
                error_code="unknown_frame",
                field="frame",
            )
        frames_out: list[dict[str, object]] = [
            {
                "name": item.name,
                "url": redact_api_payload(item.url),
                "html_bytes": item.html_bytes,
            }
            for item in snap.frames
        ]
        res_payload: dict[str, object] = {
            "ok": True,
            "command": "page_frames",
            "frames": frames_out,
        }
        if snap.selected_frame is not None:
            res_payload["frame"] = snap.selected_frame
            res_payload["html_bytes"] = snap.selected_html_bytes
            if params.include_html:
                res_payload["html"] = redact_api_payload(snap.selected_html or "")
        return sanitize_json_dict(res_payload)

    return run_browser_command(
        bridge,
        "page_frames",
        {"frame": params.frame, "include_html": params.include_html},
        _run,
    )


def _read_navi_frame_html(client: GameBrowserClient) -> str:
    if client.driver is None:
        raise SpaceInvasionAuthError("Browser driver is not attached.")
    snap = client.read_page_frames(frame=_NAVI_FRAME_ALIASES[0], include_html=True)
    if snap.selected_frame is not None:
        return snap.selected_html or ""
    available_names = {item.name for item in snap.frames}
    for fallback_name in _NAVI_FRAME_ALIASES[1:]:
        if fallback_name in available_names:
            fb_snap = client.read_page_frames(frame=fallback_name, include_html=True)
            if fb_snap.selected_frame is not None:
                return fb_snap.selected_html or ""
    return ""


def resolve_navigate_action_source(
    client: GameBrowserClient,
    raw_action: object,
) -> tuple[str, Literal["allowlist", "menu", "tool_link"]]:
    """Validate and authorize a `navigate` action via allowlist, live `Navi` links, or explicit tool subpages."""
    if not isinstance(raw_action, str):
        raise ApiRequestError(f"Unsupported menu action; allowed: {sorted(ALLOWED_MENU_ACTIONS)}", field="action")
    action = raw_action.strip()
    if not action or not _MENU_ACTION_TOKEN_RE.fullmatch(action):
        raise ApiRequestError(
            f"Unsupported menu action {action!r}; allowed: {sorted(ALLOWED_MENU_ACTIONS)}",
            field="action",
        )
    if action in ALLOWED_MENU_ACTIONS or action in ALLOWED_HEADER_BAR_ACTIONS:
        return action, "allowlist"
    denied_action_term = find_denylisted_menu_term(action)
    if denied_action_term is not None:
        raise ApiRequestError(
            f"Refused menu action {action!r}: matched denylist term {denied_action_term!r}.",
            error_code="denylisted_menu_action",
            field="action",
        )
    parent_action = ALLOWED_TOOL_SUBPAGES.get(action)
    if parent_action is not None:
        resolve_navigate_action_source(client, parent_action)
        return action, "tool_link"
    navi_html = _read_navi_frame_html(client)
    matching_links = [link for link in extract_menu_action_links(navi_html) if link.action == action]
    if not matching_links:
        raise ApiRequestError(
            f"Unsupported menu action {action!r}; allowed: {sorted(ALLOWED_MENU_ACTIONS)} (not present in Navi menu).",
            field="action",
        )
    for link in matching_links:
        denied_term = find_denylisted_menu_term(link.action, link.text)
        if denied_term is not None:
            raise ApiRequestError(
                f"Refused menu action {action!r} ({link.text!r}): matched denylist term {denied_term!r}.",
                error_code="denylisted_menu_action",
                field="action",
            )
    return action, "menu"


def open_navigate_tool_subpage(client: GameBrowserClient, action: str) -> str:
    """Open an allowlisted read-only tool subpage via an ordinary click on its visible parent-page link."""
    parent_action = ALLOWED_TOOL_SUBPAGES[action]

    def _validate_link_text(link_text: str) -> None:
        denied = find_denylisted_menu_term(action, link_text)
        if denied is not None:
            raise ApiRequestError(
                f"Refused tool link {action!r} ({link_text!r}): matched denylist term {denied!r}.",
                error_code="denylisted_menu_action",
                field="action",
            )

    try:
        return str(
            call_with_optional_priority(
                client.open_linked_page,
                parent_action,
                action,
                priority="interactive",
                link_validator=_validate_link_text,
            )
            or ""
        )
    except LookupError as exc:
        raise ApiRequestError(
            f"Visible link for {action!r} was not found on {parent_action!r}.",
            error_code="tool_link_not_found",
            field="action",
        ) from exc


def register_page_frames_handler(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register read-only `page_frames`, `menu_refresh`, and `home_check` browser commands."""
    registry.command(
        "page_frames",
        needs_browser=True,
        mutates=False,
        summary="Inspect open game-window frames without loading any page.",
        params=PageFramesParams,
    )(cmd_page_frames)
    registry.command(
        "menu_refresh",
        needs_browser=True,
        mutates=False,
        summary="Reload only the Navi menu frame once and return its current and diffed links.",
        params=MenuRefreshParams,
    )(cmd_menu_refresh)
    registry.command(
        "home_check",
        needs_browser=True,
        mutates=False,
        summary="Reload only internalHome once to check hostile alerts and active queues without full state sync.",
        params=HomeCheckParams,
    )(cmd_home_check)


@dataclass(frozen=True)
class MenuRefreshParams:
    """Parameters for `menu_refresh`."""


@dataclass(frozen=True)
class HomeCheckParams:
    """Parameters for `home_check` (read-only by nature; dry_run not applicable)."""


def _refresh_home_state_locked(
    bridge: BrowserBridgeFacade,
    ret_html: str,
    *,
    tut_cap: object,
) -> GameState:
    ctx = bridge.ctx
    if ctx.last_state is not None:
        return apply_home_html_refresh(
            ctx,
            bridge.state_cache.record_state,
            ctx.last_state,
            ret_html,
            tutorial_capture=tut_cap,
        )
    record_tutorial_escape_capture(ctx, tut_cap)
    observe_advent_home_html(ctx, ret_html)
    observe_christmas_header_html(ctx, ret_html)
    observe_gold_header_html(ctx, ret_html)
    home_orig = home_origin_coords(ret_html, ())
    now_wall = time.time()
    home_pid, h_spd, h_newbie, h_q, h_al = parse_home_metadata(ret_html, origin_coords=home_orig, now_ts=now_wall)
    cold_state = GameState(
        universe_id=0,
        user_id=0,
        nickname="",
        active_planet_id=home_pid,
        planets=(),
        tutorial=parse_tutorial_from_home(ret_html),
        active_queues=h_q,
        fleet_alerts=h_al,
        speedup_factor=h_spd,
        speed_bonus=parse_speed_bonus(ret_html),
        newbie_protection=bool(h_newbie),
        timestamp=now_wall,
    )
    ctx.last_home_fetched = True
    ctx.last_home_at = time.monotonic()
    record_hostile_watch_and_alerts(ctx, cold_state, fetched_home=True, now_ts=now_wall)
    return cold_state


def cmd_home_check(bridge: BrowserBridgeFacade, _params: HomeCheckParams) -> dict[str, object]:
    """Handle `home_check` by loading only `internalHome` once and updating hostile/home observation."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        ctx = bridge.ctx
        with command_context("home_check", overwrite=False):
            client = session.get_client()
            call_with_optional_priority(client.ensure_in_game, priority="normal")
            ret_html = str(call_with_optional_priority(client.navigate_menu, "internalHome", priority="normal") or "")
            try:
                tut_cap: object = client.last_tutorial_escape_capture
            except AttributeError:
                tut_cap = None
            low_html = ret_html.lower()
            if is_server_rate_limit_html(ret_html):
                raise RateLimitError("Rate limit page returned during internalHome check.", retry_after=30.0)
            if not ret_html.strip() or "bitmeup-login" in low_html or "sip-tab-universe" in low_html:
                record_tutorial_escape_capture(ctx, tut_cap)
                raise SpaceInvasionAuthError("Home check returned an invalid or logged-out internalHome page.")
            updated = _refresh_home_state_locked(bridge, ret_html, tut_cap=tut_cap)
        ctx.invalidate_dashboard_cache()
        bridge.refresh_bot_control_status_snapshot()
        alerts_out = [sanitize_json_dict(asdict(fa)) for fa in (updated.fleet_alerts or ())]
        queues_out = [sanitize_json_dict(asdict(qj)) for qj in (updated.active_queues or ())]
        has_attack = any(is_hostile_attack_alert(fa) for fa in (updated.fleet_alerts or ()))
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "home_check",
                "action": "internalHome",
                "observed_active_planet_id": updated.active_planet_id,
                "hostile_attack": has_attack,
                "fleet_alerts": alerts_out,
                "active_queues": queues_out,
                "enemy_spy_watch_active": bool(is_enemy_spy_watch_active(ctx, updated)),
                "seconds_since_last_valid_home_observation": resolve_seconds_since_last_valid_home_observation(ctx),
                "html_bytes": len(ret_html),
            }
        )

    return run_browser_command(bridge, "home_check", {}, _run)


def _unique_menu_link_pairs(html: str) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for item in extract_menu_action_links(html):
        pair = (item.action, item.text)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def cmd_menu_refresh(bridge: BrowserBridgeFacade, _params: MenuRefreshParams) -> dict[str, object]:
    """Handle `menu_refresh` by reloading only the `Navi` frame and diffing menu links."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        client = session.get_client()
        if client.driver is None:
            raise SpaceInvasionAuthError("Browser driver is not attached.")
        snap = client.refresh_menu_frame(priority="interactive")
        before_pairs = _unique_menu_link_pairs(snap.before_html)
        after_pairs = _unique_menu_link_pairs(snap.after_html)
        before_set = set(before_pairs)
        after_set = set(after_pairs)
        added_pairs = [pair for pair in after_pairs if pair not in before_set]
        removed_pairs = [pair for pair in before_pairs if pair not in after_set]
        record_merchant_menu_refresh(
            bridge.ctx,
            navi_has_merchant=any(act == "internalTrade" for act, _ in after_pairs),
        )
        bridge.refresh_bot_control_status_snapshot()
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "menu_refresh",
                "links": [{"action": act, "text": txt} for act, txt in after_pairs],
                "added": [{"action": act, "text": txt} for act, txt in added_pairs],
                "removed": [{"action": act, "text": txt} for act, txt in removed_pairs],
                "html_bytes": len(snap.after_html),
            }
        )

    return run_browser_command(bridge, "menu_refresh", {}, _run)
