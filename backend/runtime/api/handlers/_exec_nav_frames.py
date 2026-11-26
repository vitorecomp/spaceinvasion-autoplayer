"""Read-only `page_frames` browser inspection command handler."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Literal

from backend.parsing import extract_menu_action_links
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import (
    ALLOWED_MENU_ACTIONS,
    ALLOWED_TOOL_SUBPAGES,
    find_denylisted_menu_term,
    redact_api_payload,
    sanitize_json_dict,
)
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge.merchant_status import record_merchant_menu_refresh
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import GameBrowserClient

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
    if action in ALLOWED_MENU_ACTIONS:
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
    """Register read-only `page_frames` and `menu_refresh` browser inspection commands."""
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


@dataclass(frozen=True)
class MenuRefreshParams:
    """Parameters for `menu_refresh`."""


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
