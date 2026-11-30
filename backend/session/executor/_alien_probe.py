"""Guarded read-only Black Hole eligibility probe (`ALIEN_PROBE`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace

from selenium.common.exceptions import WebDriverException

from backend.core.alien_probe import classify_blackhole_verdict
from backend.core.bounded_poll import run_bounded_poll
from backend.core.model import PlannedAction
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.parsing.models import GameState
from backend.session.executor._alien_attack_helpers import (
    build_missing_hole_diagnostics,
    coerce_int,
    extract_hole_keys,
    format_alien_attack_spec,
    hole_snapshot_is_ready,
    parse_alien_attack_spec,
    snapshot_has_valid_hole,
)
from backend.session.executor._alien_attack_js import READ_HOLE_STATE_JS
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    _exec_monotonic,
    _exec_sleep,
    coerce_planned_action,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

_PROBE_WAIT_TIMEOUT_S = 8.0
_PROBE_POLL_STEP_S = 0.25


def evaluate_probe_snapshot(
    act: PlannedAction,
    snap: Mapping[str, object],
    *,
    want_g: int,
    want_s: int,
) -> tuple[str, dict[str, object], PlannedAction]:
    """Classify one `ALIEN_PROBE` galaxy snapshot into `verdict` without requiring an assembled fleet."""
    has_valid = snapshot_has_valid_hole(snap)
    hole_raw = snap.get("hole") if has_valid else {}
    hole: Mapping[str, object] = hole_raw if isinstance(hole_raw, Mapping) else {}
    my_raw = snap.get("my")
    my: Mapping[str, object] = my_raw if isinstance(my_raw, Mapping) else {}
    issue: object = snap.get("issue")
    hole_id = coerce_int(hole.get("id"), 0)
    raw_lvl = coerce_int(hole.get("l"), -1) if "l" in hole else -1
    hole_level: int | None = raw_lvl if raw_lvl >= 0 else None
    hole_keys = extract_hole_keys(snap, hole if has_valid else None)
    verdict = classify_blackhole_verdict(issue, has_hole=has_valid, raw_t=hole.get("t"))
    enriched_act = replace(
        act,
        target_id=hole_id if hole_id > 0 else act.target_id,
        target_name=format_alien_attack_spec(galaxy=want_g, system=want_s),
    )
    details: dict[str, object] = {
        "origin_planet_id": act.planet_id,
        "origin_coords": act.planet_coords,
        "galaxy": want_g,
        "system": want_s,
        "probe": True,
        "verdict": verdict,
        "hole_level": hole_level,
        "hole_keys": hole_keys,
        "hole": dict(hole),
        "my": dict(my),
        "issue": issue,
    }
    msg = f"[PROBE] Black Hole #{hole_id} at {want_g}:{want_s}: hole_level={hole_level}, issue={issue!r} -> verdict={verdict}."
    return (msg, details, enriched_act)


def poll_hole_snapshot_with_clock(
    client: BrowserClientLike,
    *,
    want_g: int,
    want_s: int,
    monotonic_fn: Callable[[], float] = _exec_monotonic,
    sleep_fn: Callable[[float], None] = _exec_sleep,
) -> tuple[object, int, str | None]:
    """Poll `READ_HOLE_STATE_JS` in `F_Hauptframe` until AJAX completes or 8s elapses."""
    snap: object = None
    polls = 0

    def _step() -> tuple[bool, tuple[object, int, str | None] | None]:
        nonlocal snap, polls
        polls += 1
        client._check_page_guards(client.driver.page_source or "")
        try:
            snap = client.driver.execute_script(READ_HOLE_STATE_JS, want_g, want_s)
        except WebDriverException as exc:
            return True, (None, polls, f"Aborted: failed to read si.hole state on {want_g}:{want_s}: {exc}")
        if hole_snapshot_is_ready(snap, want_g=want_g, want_s=want_s):
            return True, (snap, polls, None)
        return False, None

    res, timed_out = run_bounded_poll(
        _step,
        timeout_s=_PROBE_WAIT_TIMEOUT_S,
        poll_s=_PROBE_POLL_STEP_S,
        wait_label="alien_probe.hole_state",
        clock_fn=monotonic_fn,
        sleep_fn=sleep_fn,
        emit_timeout_event=True,
    )
    if not timed_out and res is not None:
        return res
    return (snap, polls, None)


def execute_alien_probe_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedActionLike,
    *,
    galaxy: int | None = None,
    system: int | None = None,
    monotonic_fn: Callable[[], float] = _exec_monotonic,
    sleep_fn: Callable[[float], None] = _exec_sleep,
) -> ExecutionResult:
    """Open one galaxy system without launching fleets and classify Black Hole attack-zone eligibility."""
    del ctx, state
    act = coerce_planned_action(action)
    spec_g, spec_s, _ = parse_alien_attack_spec(act.target_name)
    want_g = galaxy if galaxy is not None else spec_g
    want_s = system if system is not None else spec_s
    if want_g is None or want_s is None or want_g <= 0 or want_s <= 0:
        msg = f"Aborted: ALIEN_PROBE missing valid target galaxy:system ({act.target_name!r})."
        return ExecutionResult(
            executed=False, dry_run=True, action=act, validated=False, validation_error=msg, message=msg
        )

    with page_purpose("alien", rank=RANK_ACTION):
        call_with_interactive_priority(client.ensure_in_game)
        client.open_galaxy_with_coords(galaxy=want_g, system=want_s, priority="interactive")
        client._switch_frame("F_Hauptframe")
        snap, polls, js_err = poll_hole_snapshot_with_clock(
            client, want_g=want_g, want_s=want_s, monotonic_fn=monotonic_fn, sleep_fn=sleep_fn
        )

    if js_err is not None:
        return ExecutionResult(
            executed=False,
            dry_run=True,
            action=act,
            validated=False,
            validation_error=js_err,
            message=js_err,
            details={"probe": True, "galaxy": want_g, "system": want_s},
        )
    if not isinstance(snap, Mapping) or not snapshot_has_valid_hole(snap):
        if isinstance(snap, Mapping) and hole_snapshot_is_ready(snap, want_g=want_g, want_s=want_s):
            p_msg, p_det, p_act = evaluate_probe_snapshot(act, snap, want_g=want_g, want_s=want_s)
            return ExecutionResult(
                executed=False, dry_run=True, action=p_act, validated=True, message=p_msg, details=p_det
            )
        msg, diag = build_missing_hole_diagnostics(snap, act=act, want_g=want_g, want_s=want_s, polls=polls)
        diag["probe"] = True
        return ExecutionResult(
            executed=False, dry_run=True, action=act, validated=False, validation_error=msg, message=msg, details=diag
        )
    p_msg, p_det, p_act = evaluate_probe_snapshot(act, snap, want_g=want_g, want_s=want_s)
    return ExecutionResult(executed=False, dry_run=True, action=p_act, validated=True, message=p_msg, details=p_det)


__all__ = ["evaluate_probe_snapshot", "execute_alien_probe_impl", "poll_hole_snapshot_with_clock"]
