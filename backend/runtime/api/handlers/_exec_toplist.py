"""Guarded operator ``toplist_read`` command handler (``rank-watch`` extension)."""

from __future__ import annotations

from dataclasses import dataclass, field
import time

from selenium.common.exceptions import NoSuchElementException

from backend.core.coercion import cap_json_int
from backend.core.page_purpose import PAGE_LEDGER
from backend.core.rank_watch import (
    ALLOWED_TOPLIST_POINT_TYPES,
    MAX_TOPLIST_READ_PAGE_VIEWS,
    TOPLIST_POINT_TYPES,
    utc_day_key,
)
from backend.parsing.toplist import (
    build_toplist_page_query,
    extract_toplist_selected_point_type,
    parse_toplist_html,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority, supports_kwarg
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge.rank_watch import check_toplist_read_guards, store_parsed_toplist_page
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client import RateLimitError, is_server_rate_limit_html

_GUARD_STATUS_DETAILS: dict[str, tuple[str, str]] = {
    "gate_or_paused": ("automation_paused", "Automation is paused; resume before running 'toplist_read'."),
    "probation_active": (
        "probation_active",
        "Post-gate or post-boot probation is active; 'toplist_read' is deferred until probation clears.",
    ),
    "hostile_alert_open": (
        "hostile_alert_active",
        "Hostile attack alert active; 'toplist_read' is deferred until the threat clears.",
    ),
    "fleet_alert_open": (
        "hostile_alert_active",
        "Attack alert active; 'toplist_read' is deferred until the threat clears.",
    ),
}


def _parse_toplist_point_type(raw: object) -> str:
    if isinstance(raw, bool):
        raise ApiRequestError(
            "Command parameter 'point_type' must be one of 1 (Total), 2 (Spaceship/Defence), 3 (Building), 4 (Research), 6 (Spice).",
            field="point_type",
        )
    if isinstance(raw, int):
        code = str(raw)
    elif isinstance(raw, str):
        code = raw.strip()
    else:
        raise ApiRequestError(
            "Command parameter 'point_type' must be one of 1, 2, 3, 4, or 6.",
            field="point_type",
        )
    if code not in ALLOWED_TOPLIST_POINT_TYPES:
        raise ApiRequestError(
            f"Unsupported 'point_type' {code!r}; expected one of 1 (Total), 2 (Spaceship/Defence), 3 (Building), 4 (Research), 6 (Spice).",
            field="point_type",
        )
    return code


@dataclass(frozen=True)
class ToplistReadParams:
    """Parameters for guarded operator `toplist_read` command."""

    point_type: str | int = field(
        default="1",
        metadata={
            "bounds": FieldBounds(
                choices=ALLOWED_TOPLIST_POINT_TYPES,
                description="Toplist category: 1=Total, 2=Spaceship/Defence, 3=Building, 4=Research, 6=Spice.",
            )
        },
    )
    place: int = field(
        default=0,
        metadata={
            "bounds": FieldBounds(
                min_val=0,
                max_val=100_000,
                description="Rank page offset (0, 100, 200, ...).",
            )
        },
    )
    dry_run: bool = True

    def __post_init__(self) -> None:
        _parse_toplist_point_type(self.point_type)
        if isinstance(self.place, bool) or not isinstance(self.place, int) or self.place < 0 or self.place % 100 != 0:
            raise ApiRequestError(
                "Command parameter 'place' must be a non-negative multiple of 100 (0, 100, 200, ...).",
                field="place",
            )


def _check_operator_guards(bridge: BrowserBridgeFacade, *, now_ts: float) -> tuple[bool, str]:
    ctx = bridge.ctx
    allowed, reason, _ = check_toplist_read_guards(ctx, state=ctx.last_state, now_ts=now_ts)
    if not allowed:
        return False, reason
    if bridge.is_galaxy_scan_blocking_locked():
        return False, "galaxy_scan_in_progress"
    return True, "ok"


def _raise_if_toplist_read_blocked(bridge: BrowserBridgeFacade, *, now_ts: float) -> None:
    ctx = bridge.ctx
    allowed, reason, _ = check_toplist_read_guards(ctx, state=ctx.last_state, now_ts=now_ts)
    if allowed:
        if bridge.is_galaxy_scan_blocking_locked():
            raise ApiRequestError(
                bridge.galaxy_scan_busy_error_message(), status_code=409, error_code="galaxy_scan_busy"
            )
        return
    if reason in ("universe_mismatch", "captcha_blocked"):
        raise_if_automation_blocked(ctx)
    if reason == "login_blocked":
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if reason == "rate_limited":
        raise RateLimitError(
            "Server rate limit active; deferring 'toplist_read'.",
            retry_after=max(1.0, float(ctx.rate_limit_remaining())),
        )
    code, err_msg = _GUARD_STATUS_DETAILS.get(
        reason,
        (reason or "blocked", f"Toplist read blocked by guard ({reason})."),
    )
    raise ApiRequestError(err_msg, status_code=409, error_code=code)


def _ledger_total_views() -> int:
    snap = PAGE_LEDGER.snapshot()
    return max(0, safe_api_int(snap.get("total"), 0))


def _navigate_toplist_guarded(
    session: BrowserCommandSession,
    *,
    place: int,
    point_type: str,
) -> tuple[str, int]:
    client = session.get_client()
    views_before = _ledger_total_views()
    if is_real_client_method(client, "ensure_in_game"):
        call_with_optional_priority(client.ensure_in_game, priority="interactive")
    if (_ledger_total_views() - views_before) >= MAX_TOPLIST_READ_PAGE_VIEWS:
        raise ApiRequestError(
            f"Toplist read reached max {MAX_TOPLIST_READ_PAGE_VIEWS} page views per call before loading internalToplist.",
            status_code=409,
            error_code="page_view_budget_exceeded",
        )
    if not is_real_client_method(client, "open_toplist_page"):
        raise ApiRequestError(
            "Browser client does not support open_toplist_page.",
            status_code=500,
            error_code="toplist_client_unsupported",
        )
    fn = client.open_toplist_page
    try:
        if supports_kwarg(fn, "force_get"):
            raw = fn(place, point_type=point_type, player_type="1", priority="interactive", force_get=True)
        elif supports_kwarg(fn, "priority"):
            raw = fn(place, point_type=point_type, player_type="1", priority="interactive")
        else:
            raw = fn(place)
    except (LookupError, NoSuchElementException) as exc:
        raise ApiRequestError(
            "Visible Navi link or selector for 'internalToplist' was not found.",
            status_code=502,
            error_code="toplist_menu_link_not_found",
        ) from exc
    except BRIDGE_RUNTIME_ERRORS as exc:
        raise ApiRequestError(
            f"Failed navigating internalToplist (point_type={point_type}, place={place}): {exc}",
            status_code=502,
            error_code="toplist_navigation_failed",
        ) from exc
    views_used = max(0, _ledger_total_views() - views_before)
    if views_used > MAX_TOPLIST_READ_PAGE_VIEWS:
        raise ApiRequestError(
            f"Toplist read consumed {views_used} page views (limit {MAX_TOPLIST_READ_PAGE_VIEWS}); aborting store.",
            status_code=409,
            error_code="page_view_budget_exceeded",
        )
    return (raw if isinstance(raw, str) else ""), views_used


def _build_dry_run_response(
    bridge: BrowserBridgeFacade,
    *,
    eff_pt: str,
    eff_label: str,
    eff_place: int,
    query: str,
    today_utc: str,
    now_wall: float,
) -> dict[str, object]:
    allowed, blocked_reason = _check_operator_guards(bridge, now_ts=now_wall)
    msg = (
        f"Dry run: would read internalToplist GET ({eff_label}, point_type={eff_pt}, place={eff_place})."
        if allowed
        else f"Dry run: toplist_read blocked by guard ({blocked_reason})."
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "toplist_read",
            "action": "internalToplist",
            "dry_run": True,
            "executed": False,
            "allowed": allowed,
            "blocked_reason": "" if allowed else blocked_reason,
            "point_type": eff_pt,
            "point_type_label": eff_label,
            "place": eff_place,
            "actual_place": eff_place,
            "place_options": [],
            "day_utc": today_utc,
            "query": query,
            "max_page_views": MAX_TOPLIST_READ_PAGE_VIEWS,
            "page_views_used": 0,
            "would_store_rows": allowed,
            "stored_rows": 0,
            "row_count": 0,
            "entries": [],
            "message": msg,
        }
    )


def _execute_toplist_live(
    bridge: BrowserBridgeFacade,
    session: BrowserCommandSession,
    *,
    eff_pt: str,
    eff_label: str,
    eff_place: int,
    query: str,
    today_utc: str,
    now_wall: float,
) -> dict[str, object]:
    _raise_if_toplist_read_blocked(bridge, now_ts=now_wall)
    html, views_used = _navigate_toplist_guarded(session, place=eff_place, point_type=eff_pt)
    if is_server_rate_limit_html(html):
        raise RateLimitError("Rate limit page returned during internalToplist read.", retry_after=30.0)
    selected_pt = extract_toplist_selected_point_type(html)
    if selected_pt is not None and selected_pt != eff_pt:
        raise ApiRequestError(
            f"internalToplist returned pointType={selected_pt!r} instead of requested {eff_pt!r}; aborting store.",
            status_code=502,
            error_code="toplist_point_type_mismatch",
        )
    page = parse_toplist_html(html)
    if not page.entries:
        raise ApiRequestError(
            f"No toplist rows parsed for point_type={eff_pt}, place={eff_place}.",
            status_code=502,
            error_code="toplist_empty_parse",
        )
    stored = store_parsed_toplist_page(
        bridge.ctx,
        page,
        day_utc=today_utc,
        fallback_place=eff_place,
        point_type=eff_pt,
        ts=now_wall,
    )
    bridge.ctx.invalidate_dashboard_cache()
    entries_out = [
        {"rank": int(e.rank), "name": e.name, "alliance": e.alliance, "points": cap_json_int(e.points)}
        for e in page.entries
    ]
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "toplist_read",
            "action": "internalToplist",
            "dry_run": False,
            "executed": True,
            "allowed": True,
            "blocked_reason": "",
            "point_type": eff_pt,
            "point_type_label": eff_label,
            "place": eff_place,
            "actual_place": int(page.place),
            "place_options": list(page.place_options),
            "day_utc": today_utc,
            "query": query,
            "max_page_views": MAX_TOPLIST_READ_PAGE_VIEWS,
            "page_views_used": views_used,
            "would_store_rows": False,
            "stored_rows": stored,
            "row_count": len(entries_out),
            "entries": entries_out,
            "message": (
                f"Read internalToplist ({eff_label}, point_type={eff_pt}, place={page.place}): "
                f"{len(entries_out)} rows parsed, {stored} stored ({views_used} page view(s))."
            ),
        }
    )


def cmd_toplist_read(bridge: BrowserBridgeFacade, params: ToplistReadParams) -> dict[str, object]:
    """Read `internalToplist` via GET navigation (`pointType`, `place`) and store rows in `toplist_snapshots`."""
    eff_pt = _parse_toplist_point_type(params.point_type)
    eff_label = TOPLIST_POINT_TYPES[eff_pt]
    eff_place = int(params.place)
    query = build_toplist_page_query(eff_place, point_type=eff_pt, player_type="1")
    now_wall = time.time()
    today_utc = utc_day_key(now_wall)
    if params.dry_run:
        return _build_dry_run_response(
            bridge,
            eff_pt=eff_pt,
            eff_label=eff_label,
            eff_place=eff_place,
            query=query,
            today_utc=today_utc,
            now_wall=now_wall,
        )
    return run_browser_command(
        bridge,
        "toplist_read",
        {"point_type": eff_pt, "place": eff_place, "dry_run": params.dry_run, "refresh": False},
        lambda session: _execute_toplist_live(
            bridge,
            session,
            eff_pt=eff_pt,
            eff_label=eff_label,
            eff_place=eff_place,
            query=query,
            today_utc=today_utc,
            now_wall=now_wall,
        ),
    )


def register_toplist_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded operator `toplist_read` command."""
    registry.command(
        "toplist_read",
        needs_browser=True,
        needs_browser_fn=lambda p: not bool(p.dry_run),
        mutates=False,
        summary=(
            "Read internalToplist via GET (point_type 1/2/3/4/6, place offset, <=4 page views, "
            "dry_run defaults to true) and store rows in toplist_snapshots."
        ),
        params=ToplistReadParams,
    )(cmd_toplist_read)


__all__ = ["ToplistReadParams", "cmd_toplist_read", "register_toplist_handlers"]
