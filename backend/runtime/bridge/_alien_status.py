"""Persistent Alien Wave status mirror (`state_meta['alien_status']`) and periodic 6h scan."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
import weakref

from backend.core.alien_status import (
    ALIEN_HOLE_BLOCK_SECONDS,
    ALIEN_SCAN_INTERVAL_SECONDS,
    ALIEN_STATUS_META_KEY,
    alien_status_from_scan_result,
    apply_alien_attack_failure_to_status,
    apply_alien_attack_launch_to_status,
    apply_alien_class_block_to_status,
    apply_alien_setup_to_status,
    clone_alien_status,
    compute_wave_end_ts,
    is_attack_zone_issue_text,
    normalize_alien_status,
)
from backend.core.model import GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import (
    ExecutionResult,
    execute_alien_scan_impl,
    navi_has_alien_entry,
    parse_alien_attack_spec,
)

_LOGGER = logging.getLogger(__name__)
_ALIEN_STATUS_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, dict[str, object]] = weakref.WeakKeyDictionary()


def get_alien_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized persisted Alien Wave status (`WeakKeyDictionary` + `state_meta`)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cached = _ALIEN_STATUS_BY_CTX.get(ctx)
    if cached is None:
        raw_db: object = None
        if ctx.db is not None:
            raw_db = ctx.db.load_meta_json(ALIEN_STATUS_META_KEY)
        cached = normalize_alien_status(raw_db, now_ts=eff_now)
        _ALIEN_STATUS_BY_CTX[ctx] = cached
    return clone_alien_status(cached, now_ts=eff_now)


def _save_alien_status(
    ctx: BridgeContext,
    raw_doc: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    clean = normalize_alien_status(raw_doc, now_ts=eff_now)
    _ALIEN_STATUS_BY_CTX[ctx] = clean
    if ctx.db is not None:
        ctx.db.save_meta_json(ALIEN_STATUS_META_KEY, clean)
    ctx.invalidate_dashboard_cache()
    return clone_alien_status(clean, now_ts=eff_now)


def record_alien_scan_result(
    ctx: BridgeContext,
    scan_result: Mapping[str, object],
    *,
    scanned_at_ts: float | None = None,
    navi_has_alien: bool | None = None,
) -> dict[str, object]:
    """Persist `alien_status` immediately after an operator or periodic `alien_scan`."""
    eff_now = safe_api_float(scanned_at_ts, time.time()) if scanned_at_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    updated = alien_status_from_scan_result(
        scan_result,
        prev_status=prev,
        scanned_at_ts=eff_now,
        navi_has_alien=navi_has_alien,
    )
    return _save_alien_status(ctx, updated, now_ts=eff_now)


def record_alien_setup_result(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update `alien_status` immediately after live `alien_wave_setup` composes a wave fleet."""
    if dry_run or not res.executed or res.action.kind != "ALIEN_WAVE_SETUP":
        return None
    details = res.details if isinstance(res.details, Mapping) else None
    parsed = details.get("parsed") if isinstance(details, Mapping) else None
    if not isinstance(parsed, Mapping):
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    updated = apply_alien_setup_to_status(prev, parsed, now_ts=eff_now)
    return _save_alien_status(ctx, updated, now_ts=eff_now)


def _extract_attack_coords(res: ExecutionResult) -> tuple[int, int]:
    spec_g, spec_s, _ = parse_alien_attack_spec(res.action.target_name or "")
    if spec_g is not None and spec_s is not None and spec_g > 0 and spec_s > 0:
        return (spec_g, spec_s)
    if isinstance(res.details, Mapping):
        g = safe_api_int(res.details.get("galaxy"), 0)
        s = safe_api_int(res.details.get("system"), 0)
        if g > 0 and s > 0:
            return (g, s)
    return (0, 0)


def _lookup_scanner_level_class(
    prev: Mapping[str, object],
    *,
    galaxy: int,
    system: int,
    details: Mapping[str, object],
) -> int | None:
    holes_raw = prev.get("holes")
    if isinstance(holes_raw, list):
        for hole in holes_raw:
            if not isinstance(hole, Mapping):
                continue
            if safe_api_int(hole.get("galaxy"), 0) == galaxy and safe_api_int(hole.get("system"), 0) == system:
                lvl = hole.get("level_class")
                if isinstance(lvl, int) and not isinstance(lvl, bool):
                    return lvl
    raw_hl = details.get("hole_level")
    if isinstance(raw_hl, int) and not isinstance(raw_hl, bool):
        return raw_hl
    raw_hole = details.get("hole")
    if isinstance(raw_hole, Mapping) and isinstance(raw_hole.get("l"), int) and not isinstance(raw_hole.get("l"), bool):
        return int(raw_hole["l"])
    return None


def _notify_alien_attack(
    ctx: BridgeContext,
    *,
    title: str,
    message: str,
    help_prompt: str,
    planet_coords: str,
    galaxy: int,
    system: int,
    dedupe_key: str,
    extra_details: Mapping[str, object],
) -> None:
    if ctx.db is None:
        return
    try:
        ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            help_prompt=help_prompt,
            severity="warning",
            category="alien_attack",
            action_kind="ALIEN_ATTACK",
            planet_coords=planet_coords,
            target_name=f"{galaxy:02d}:{system:03d}",
            dedupe_key=dedupe_key,
            details={
                "galaxy": galaxy,
                "system": system,
                "target_coords": f"{galaxy:02d}:{system:03d}",
                **extra_details,
            },
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record Alien attack notification", exc_info=True)


def _record_az_mismatch_outcome(
    ctx: BridgeContext,
    prev: Mapping[str, object],
    res: ExecutionResult,
    *,
    galaxy: int,
    system: int,
    details: Mapping[str, object],
    az_text: str,
    eff_now: float,
) -> dict[str, object]:
    scanner_cls = _lookup_scanner_level_class(prev, galaxy=galaxy, system=system, details=details)
    if scanner_cls is not None:
        updated = apply_alien_class_block_to_status(prev, level_class=scanner_cls, now_ts=eff_now)
        saved = _save_alien_status(ctx, updated, now_ts=eff_now)
        window_tag = str(saved.get("window") or "active").strip() or "active"
        _notify_alien_attack(
            ctx,
            title=f"ALIEN_ATTACK blocked class l{scanner_cls} (attack zone mismatch)",
            message=(
                f"{az_text} at [{galaxy:02d}:{system:03d}] (hole.l={details.get('hole_level')!r}). "
                f"Blocked all scanner level_class={scanner_cls} Black Holes until the current wave ends."
            ),
            help_prompt=(
                f"si.getBlackHoleIssue() reported {az_text!r} for scanner class {scanner_cls}. "
                "All Black Holes of that class are skipped until this wave ends."
            ),
            planet_coords=str(res.action.planet_coords or ""),
            galaxy=galaxy,
            system=system,
            dedupe_key=f"alien_attack_az_class:{window_tag}:l{scanner_cls}",
            extra_details={"level_class": scanner_cls, "hole_level": details.get("hole_level"), "issue": az_text},
        )
        return saved
    block_s = max(ALIEN_HOLE_BLOCK_SECONDS, compute_wave_end_ts(prev, now_ts=eff_now) - eff_now)
    updated = apply_alien_attack_failure_to_status(
        prev, galaxy=galaxy, system=system, block_seconds=block_s, now_ts=eff_now
    )
    saved = _save_alien_status(ctx, updated, now_ts=eff_now)
    _notify_alien_attack(
        ctx,
        title=f"ALIEN_ATTACK blocked at [{galaxy:02d}:{system:03d}] (attack zone mismatch)",
        message=az_text,
        help_prompt=f"si.getBlackHoleIssue() reported {az_text!r} at [{galaxy:02d}:{system:03d}].",
        planet_coords=str(res.action.planet_coords or ""),
        galaxy=galaxy,
        system=system,
        dedupe_key=f"alien_attack_az_hole:{galaxy}:{system}",
        extra_details={"hole_level": details.get("hole_level"), "issue": az_text},
    )
    return saved


def record_alien_attack_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update `alien_status` on live `ALIEN_ATTACK` launch, AZ class block, or `lastAlienFlightError`."""
    if dry_run or res.action.kind != "ALIEN_ATTACK":
        return None
    galaxy, system = _extract_attack_coords(res)
    if galaxy <= 0 or system <= 0:
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}

    if res.executed:
        raw_ships = details.get("planned_ships")
        planned_ships = raw_ships if isinstance(raw_ships, Mapping) else {}
        planned_power = safe_api_float(details.get("planned_power"), 0.0)
        updated = apply_alien_attack_launch_to_status(
            prev,
            galaxy=galaxy,
            system=system,
            planned_ships=planned_ships,
            planned_power=planned_power,
            now_ts=eff_now,
        )
        return _save_alien_status(ctx, updated, now_ts=eff_now)

    raw_err = details.get("last_alien_flight_error")
    flight_err = bounded_api_str(raw_err, default="").strip() if isinstance(raw_err, str) else ""
    raw_issue = details.get("issue")
    az_text = next(
        (
            bounded_api_str(cand, default="").strip()
            for cand in (raw_issue, flight_err, res.validation_error, res.message)
            if isinstance(cand, str) and is_attack_zone_issue_text(cand)
        ),
        None,
    )
    if az_text:
        return _record_az_mismatch_outcome(
            ctx, prev, res, galaxy=galaxy, system=system, details=details, az_text=az_text, eff_now=eff_now
        )

    if flight_err:
        updated = apply_alien_attack_failure_to_status(
            prev, galaxy=galaxy, system=system, block_seconds=ALIEN_HOLE_BLOCK_SECONDS, now_ts=eff_now
        )
        saved = _save_alien_status(ctx, updated, now_ts=eff_now)
        _notify_alien_attack(
            ctx,
            title=f"ALIEN_ATTACK failed at [{galaxy:02d}:{system:03d}]",
            message=flight_err,
            help_prompt=(
                f"Black Hole [{galaxy:02d}:{system:03d}] rejected launch ({flight_err}) and was blocked "
                "for 6 hours. Inspect internalGalaxy in Chrome (:9222) or acknowledge to dismiss."
            ),
            planet_coords=str(res.action.planet_coords or ""),
            galaxy=galaxy,
            system=system,
            dedupe_key=f"alien_attack_error:{galaxy}:{system}",
            extra_details={"last_alien_flight_error": flight_err},
        )
        return saved

    if isinstance(raw_issue, str) and raw_issue.strip():
        updated = apply_alien_attack_failure_to_status(
            prev, galaxy=galaxy, system=system, block_seconds=ALIEN_HOLE_BLOCK_SECONDS, now_ts=eff_now
        )
        return _save_alien_status(ctx, updated, now_ts=eff_now)
    return None


def sync_alien_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    _state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Inspect `F_Navi` without page loads; if `internalAlien` exists and 6h elapsed, run `alien_scan`."""
    from backend.runtime.bridge._intel_messages import is_real_client_method

    if priority != "normal":
        return False
    if ctx.bot_control.get("captcha_blocked") or ctx.rate_limit_remaining() > 0.0:
        return False
    if client is None or not is_real_client_method(client, "open_alien_page"):
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)

    has_alien = navi_has_alien_entry(client)
    if has_alien is False:
        if prev.get("navi_has_alien") is not False or bool(prev.get("wave_active")):
            _save_alien_status(
                ctx,
                {
                    **prev,
                    "wave_active": False,
                    "navi_has_alien": False,
                    "last_navi_check_ts": round(eff_now, 3),
                },
                now_ts=eff_now,
            )
        return False
    if has_alien is not True:
        return False

    last_scan_ts = safe_api_float(prev.get("last_scan_ts"), 0.0)
    just_appeared = prev.get("navi_has_alien") is False
    if last_scan_ts > 0.0 and not just_appeared and (eff_now - last_scan_ts) < ALIEN_SCAN_INTERVAL_SECONDS:
        return False

    try:
        scan_raw = execute_alien_scan_impl(client, priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Periodic normal alien_scan failed", exc_info=True)
        return False
    record_alien_scan_result(ctx, scan_raw, scanned_at_ts=eff_now, navi_has_alien=True)
    return True


__all__ = [
    "get_alien_status",
    "record_alien_attack_outcome",
    "record_alien_scan_result",
    "record_alien_setup_result",
    "sync_alien_status_if_due",
]
