"""Alien attack, AZ mismatch, and probe outcome recording for `state_meta['alien_status']`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import time

from backend.combat.points import estimate_account_points, resolve_server_points
from backend.core.alien_probe import (
    apply_alien_class_verdict_to_status,
    apply_alien_probe_to_status,
    has_all_scanned_classes_blocked,
)
from backend.core.alien_status import (
    ALIEN_HOLE_BLOCK_SECONDS,
    apply_alien_attack_failure_to_status,
    apply_alien_attack_launch_to_status,
    apply_alien_class_block_to_status,
    compute_wave_end_ts,
    is_attack_zone_issue_text,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.session.executor import ExecutionResult, parse_alien_attack_spec

_LOGGER = logging.getLogger(__name__)
GetStatusFn = Callable[[BridgeContext, float], dict[str, object]]
SaveStatusFn = Callable[[BridgeContext, Mapping[str, object], float], dict[str, object]]


def extract_attack_coords(res: ExecutionResult) -> tuple[int, int]:
    """Resolve `(galaxy, system)` from `res.action.target_name` or `res.details`."""
    spec_g, spec_s, _ = parse_alien_attack_spec(res.action.target_name or "")
    if spec_g is not None and spec_s is not None and spec_g > 0 and spec_s > 0:
        return (spec_g, spec_s)
    if isinstance(res.details, Mapping):
        g = safe_api_int(res.details.get("galaxy"), 0)
        s = safe_api_int(res.details.get("system"), 0)
        if g > 0 and s > 0:
            return (g, s)
    return (0, 0)


def lookup_scanner_level_class(
    prev: Mapping[str, object],
    *,
    galaxy: int,
    system: int,
    details: Mapping[str, object],
) -> int | None:
    """Resolve scanner `level_class` for `(galaxy, system)` from `prev.holes` or `details`."""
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


def _opt_hole_level(details: Mapping[str, object]) -> int | None:
    raw = details.get("hole_level")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _resolve_alien_points(ctx: BridgeContext, details: Mapping[str, object]) -> int | None:
    my_raw = details.get("my")
    if isinstance(my_raw, Mapping) and my_raw.get("points") is not None:
        pts = safe_api_int(my_raw.get("points"), -1)
        if pts >= 0:
            return pts
    if ctx.last_state is not None:
        srv = resolve_server_points(ctx.last_state)
        if isinstance(srv, int) and srv >= 0:
            return srv
        est = estimate_account_points(ctx.last_state).get("estimated_points")
        if isinstance(est, (int, float)) and not isinstance(est, bool):
            rounded = int(round(est))
            if rounded >= 0:
                return rounded
    return None


def notify_alien_attack(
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
    """Create or bump one deduped `alien_attack` notification when DB is attached."""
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


def _maybe_notify_all_blocked(
    ctx: BridgeContext,
    saved: dict[str, object],
    *,
    save_status: SaveStatusFn,
    galaxy: int,
    system: int,
    planet_coords: str,
    details: Mapping[str, object],
    eff_now: float,
) -> dict[str, object]:
    if not has_all_scanned_classes_blocked(saved, now_ts=eff_now):
        return saved
    window_tag = str(saved.get("window") or "active").strip() or "active"
    if str(saved.get("no_attackable_notified_window") or "").strip() == window_tag:
        return saved
    marked = save_status(ctx, {**saved, "no_attackable_notified_window": window_tag}, eff_now)
    pts = _resolve_alien_points(ctx, details)
    pts_text = str(pts) if pts is not None else "unknown"
    raw_verdicts = marked.get("class_verdicts")
    verdicts_copy = dict(raw_verdicts) if isinstance(raw_verdicts, Mapping) else {}
    notify_alien_attack(
        ctx,
        title="Alien Wave: no attackable black hole class",
        message=f"Alien Wave skipped: no attackable black hole class for this account (points {pts_text}).",
        help_prompt=(
            f"All scanned Black Hole classes for wave {window_tag} failed eligibility checks (points {pts_text}). "
            "No wave fleet will be assembled or launched."
        ),
        planet_coords=planet_coords,
        galaxy=galaxy,
        system=system,
        dedupe_key=f"alien_no_attackable_class:{window_tag}",
        extra_details={"points": pts, "window": window_tag, "class_verdicts": verdicts_copy},
    )
    return marked


def _record_alien_probe_outcome(
    ctx: BridgeContext,
    prev: Mapping[str, object],
    res: ExecutionResult,
    *,
    save_status: SaveStatusFn,
    galaxy: int,
    system: int,
    details: Mapping[str, object],
    eff_now: float,
) -> dict[str, object] | None:
    raw_verdict = details.get("verdict")
    if not res.validated or not isinstance(raw_verdict, str) or not raw_verdict.strip():
        return None
    verdict = raw_verdict.strip()
    scanner_cls = lookup_scanner_level_class(prev, galaxy=galaxy, system=system, details=details)
    updated = apply_alien_probe_to_status(
        prev,
        level_class=scanner_cls,
        verdict=verdict,
        issue=details.get("issue"),
        hole_level=_opt_hole_level(details),
        now_ts=eff_now,
        record_attempt=True,
    )
    saved = save_status(ctx, updated, eff_now)
    if verdict != "ok":
        return _maybe_notify_all_blocked(
            ctx,
            saved,
            save_status=save_status,
            galaxy=galaxy,
            system=system,
            planet_coords=str(res.action.planet_coords or ""),
            details=details,
            eff_now=eff_now,
        )
    return saved


def _record_az_mismatch_outcome(
    ctx: BridgeContext,
    prev: Mapping[str, object],
    res: ExecutionResult,
    *,
    save_status: SaveStatusFn,
    galaxy: int,
    system: int,
    details: Mapping[str, object],
    az_text: str,
    eff_now: float,
) -> dict[str, object]:
    scanner_cls = lookup_scanner_level_class(prev, galaxy=galaxy, system=system, details=details)
    if scanner_cls is not None:
        updated = apply_alien_class_block_to_status(prev, level_class=scanner_cls, now_ts=eff_now)
        updated = apply_alien_class_verdict_to_status(
            updated,
            level_class=scanner_cls,
            verdict="blocked_zone",
            issue=az_text,
            hole_level=_opt_hole_level(details),
            now_ts=eff_now,
        )
        saved = save_status(ctx, updated, eff_now)
        window_tag = str(saved.get("window") or "active").strip() or "active"
        notify_alien_attack(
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
        return _maybe_notify_all_blocked(
            ctx,
            saved,
            save_status=save_status,
            galaxy=galaxy,
            system=system,
            planet_coords=str(res.action.planet_coords or ""),
            details=details,
            eff_now=eff_now,
        )
    block_s = max(ALIEN_HOLE_BLOCK_SECONDS, compute_wave_end_ts(prev, now_ts=eff_now) - eff_now)
    updated = apply_alien_attack_failure_to_status(
        prev, galaxy=galaxy, system=system, block_seconds=block_s, now_ts=eff_now
    )
    saved = save_status(ctx, updated, eff_now)
    notify_alien_attack(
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


def record_alien_attack_outcome_impl(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    get_status: GetStatusFn,
    save_status: SaveStatusFn,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update `alien_status` on `ALIEN_PROBE`, live `ALIEN_ATTACK` launch, AZ block, or error."""
    if res.action.kind == "ALIEN_PROBE":
        galaxy, system = extract_attack_coords(res)
        if galaxy <= 0 or system <= 0:
            return None
        eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
        prev = get_status(ctx, eff_now)
        details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
        return _record_alien_probe_outcome(
            ctx, prev, res, save_status=save_status, galaxy=galaxy, system=system, details=details, eff_now=eff_now
        )

    if dry_run or res.action.kind != "ALIEN_ATTACK":
        return None
    galaxy, system = extract_attack_coords(res)
    if galaxy <= 0 or system <= 0:
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_status(ctx, eff_now)
    details = res.details if isinstance(res.details, Mapping) else {}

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
        return save_status(ctx, updated, eff_now)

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
            ctx,
            prev,
            res,
            save_status=save_status,
            galaxy=galaxy,
            system=system,
            details=details,
            az_text=az_text,
            eff_now=eff_now,
        )

    if flight_err:
        updated = apply_alien_attack_failure_to_status(
            prev, galaxy=galaxy, system=system, block_seconds=ALIEN_HOLE_BLOCK_SECONDS, now_ts=eff_now
        )
        saved = save_status(ctx, updated, eff_now)
        notify_alien_attack(
            ctx,
            title=f"ALIEN_ATTACK failed at [{galaxy:02d}:{system:03d}]",
            message=flight_err,
            help_prompt=(
                f"Black Hole [{galaxy:02d}:{system:03d}] rejected launch ({flight_err}) and was blocked "
                "for 6 hours. Inspect internalGalaxy in the game browser or acknowledge to dismiss."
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
        return save_status(ctx, updated, eff_now)
    return None


__all__ = [
    "extract_attack_coords",
    "lookup_scanner_level_class",
    "notify_alien_attack",
    "record_alien_attack_outcome_impl",
]
