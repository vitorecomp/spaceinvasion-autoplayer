"""Guarded `internalFleet` fleet-recall executor (`RECALL_FLEET` / `recall_fleet`)."""

from __future__ import annotations

from collections.abc import Mapping

from selenium.common.exceptions import (
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.coords import normalize_coords
from backend.core.escape_recall import ESCAPE_RECALL_MIN_REMAINING_SECONDS, parse_recall_fleet_meta
from backend.core.model import PlannedAction
from backend.parsing._common import parse_hms_seconds
from backend.parsing.fleet_actions import FleetActionRow, match_fleet_action_row, parse_internal_fleet_actions
from backend.parsing.models import GameState
from backend.session.client._protocols import WebElementLike
from backend.session.executor._dom import timed_nav_safe_click
from backend.session.executor._fleet_step1 import pace_and_mark_nav
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    coerce_planned_action,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

_STANDING_SAVE_OPERATOR_NOTE = (
    "This row is an s16-only Escape flight (standing-save shape). "
    "Disable starbase_standing_save_enabled or pause automation first if you want starbases to stay docked."
)


def _find_recall_submit_controls(
    client: BrowserClientLike,
    flight_id: str,
) -> tuple[WebElementLike | None, float | None, str | None]:
    """Locate the single visible Recall submit button bound to `input[name="abort"][value=flight_id]`."""
    client._switch_frame("F_Hauptframe")
    try:
        forms = list(client.driver.find_elements(By.CSS_SELECTOR, 'tbody[id="fleetactions.body"] form'))
    except WebDriverException:
        forms = []
    if not forms:
        try:
            forms = list(client.driver.find_elements(By.CSS_SELECTOR, "td.fa-c-abort form"))
        except WebDriverException:
            forms = []

    matched_forms: list[WebElementLike] = []
    for form in forms:
        try:
            aborts = list(form.find_elements(By.CSS_SELECTOR, 'input[name="abort"]'))
        except WebDriverException:
            continue
        if any(str(inp.get_attribute("value") or "").strip() == flight_id for inp in aborts):
            matched_forms.append(form)

    if not matched_forms:
        return None, None, f"Refused: live DOM has no abort form for flight_id {flight_id}."
    if len(matched_forms) > 1:
        return None, None, f"Refused: live DOM matched {len(matched_forms)} abort forms for flight_id {flight_id}."

    target_form = matched_forms[0]
    live_rem_s: float | None = None
    try:
        cds = list(target_form.find_elements(By.CSS_SELECTOR, ".fa-countdown"))
        if cds:
            parsed_cd = parse_hms_seconds(str(cds[0].text or ""))
            if parsed_cd is not None and parsed_cd >= 0.0:
                live_rem_s = float(parsed_cd)
    except WebDriverException:
        live_rem_s = None

    try:
        submits = list(target_form.find_elements(By.CSS_SELECTOR, 'input[type="submit"], button[type="submit"]'))
    except WebDriverException:
        submits = []
    if len(submits) != 1:
        return (
            None,
            live_rem_s,
            f"Refused: expected 1 Recall submit input for flight_id {flight_id}, found {len(submits)}.",
        )
    return submits[0], live_rem_s, None


def _row_inspection_dict(row: FleetActionRow) -> dict[str, object]:
    is_sb_only = bool(row.mission == "Escape flight" and row.ships and set(row.ships.keys()) == {"s16"})
    out: dict[str, object] = {
        "flight_id": row.flight_id,
        "row_no": row.row_no,
        "mission": row.mission,
        "outbound": row.outbound,
        "returning": row.returning,
        "origin_coords": row.origin_coords,
        "dest_coords": row.dest_coords,
        "ships": dict(row.ships),
        "cargo": dict(row.cargo),
        "unit_count": row.unit_count,
        "remaining_outbound_s": row.countdown_remaining_seconds,
        "has_recall_form": row.has_recall_form,
        "is_starbase_only_escape": is_sb_only,
    }
    if is_sb_only:
        out["operator_note"] = _STANDING_SAVE_OPERATOR_NOTE
    return out


def _resolve_expectations(
    act: PlannedAction,
    *,
    flight_id: str | None,
    expected_mission: str | None,
    expected_origin: str | None,
    expected_dest: str | None,
    expected_ships: Mapping[str, int] | None,
    min_remaining_seconds: float | None,
) -> tuple[str, str | None, str | None, str | None, Mapping[str, int] | None, float]:
    meta = parse_recall_fleet_meta(act.reason)
    fid = str(flight_id or "").strip()
    if not fid and isinstance(meta.get("flight_id"), str):
        fid = str(meta["flight_id"]).strip()
    if not fid and act.target_id is not None and int(act.target_id) > 0:
        fid = str(int(act.target_id))

    mission = expected_mission if expected_mission is not None else str(meta.get("expected_mission") or "Escape flight")
    orig = expected_origin
    if orig is None and isinstance(meta.get("origin_coords"), str):
        orig = str(meta["origin_coords"])
    if orig is None and not fid and act.planet_coords:
        orig = normalize_coords(act.planet_coords) or None

    dest = expected_dest
    if dest is None and isinstance(meta.get("dest_coords"), str):
        dest = str(meta["dest_coords"])

    ships = expected_ships
    raw_meta_ships = meta.get("ships")
    if ships is None and isinstance(raw_meta_ships, Mapping):
        ships = {str(k): int(v) for k, v in raw_meta_ships.items() if int(v) > 0}

    raw_mr = meta.get("min_remaining_seconds")
    if min_remaining_seconds is not None:
        min_rem = float(min_remaining_seconds)
    elif isinstance(raw_mr, (int, float)) and not isinstance(raw_mr, bool):
        min_rem = float(raw_mr)
    else:
        min_rem = ESCAPE_RECALL_MIN_REMAINING_SECONDS
    return fid, mission, orig, dest, ships, max(0.0, min_rem)


def _validate_countdown_floor(
    act: PlannedAction,
    row: FleetActionRow,
    rem_s: float | None,
    *,
    min_remaining_seconds: float,
    dry_run: bool,
) -> ExecutionResult | None:
    if min_remaining_seconds <= 0.0:
        return None
    if rem_s is None:
        msg = f"Refused: flight {row.flight_id} has no readable outbound countdown on internalFleet."
        return ExecutionResult(
            executed=False,
            dry_run=dry_run,
            action=act,
            message=msg,
            validated=False,
            validation_error="missing_outbound_countdown",
            details={"too_close_to_turnaround": True, **_row_inspection_dict(row)},
        )
    if rem_s < min_remaining_seconds:
        msg = (
            f"Refused: flight {row.flight_id} has only {int(round(rem_s))}s outbound remaining "
            f"(< {int(round(min_remaining_seconds))}s safety floor)."
        )
        return ExecutionResult(
            executed=False,
            dry_run=dry_run,
            action=act,
            message=msg,
            validated=False,
            validation_error="too_close_to_turnaround",
            details={
                "too_close_to_turnaround": True,
                "min_remaining_seconds": round(float(min_remaining_seconds), 3),
                **_row_inspection_dict(row),
                "remaining_outbound_s": round(float(rem_s), 3),
            },
        )
    return None


def _confirm_post_click_recall(after_html: str, row: FleetActionRow) -> tuple[bool, bool]:
    after_rows = parse_internal_fleet_actions(after_html)
    still_outbound = any(r.flight_id == row.flight_id and r.outbound and r.has_recall_form for r in after_rows)
    now_returning = any(
        r.returning
        and r.origin_coords == row.origin_coords
        and r.dest_coords == row.dest_coords
        and r.ships == row.ships
        and r.mission.lower() == row.mission.lower()
        for r in after_rows
    )
    return (not still_outbound), now_returning


def _click_and_confirm_recall(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    act: PlannedAction,
    row: FleetActionRow,
    submit_btn: WebElementLike,
    *,
    insp: dict[str, object],
    eff_rem_s: float | None,
) -> ExecutionResult:
    try:
        nav_token = pace_and_mark_nav(ctx, client, page_kind="internalFleet")
        timed_nav_safe_click(client, submit_btn, page_kind="internalFleet", clock_fn=ctx.clock)
        after_html = str(client._wait_frame_ready("F_Hauptframe", nav_token=nav_token) or "")
    except (
        StaleElementReferenceException,
        NoSuchElementException,
        ElementNotInteractableException,
        WebDriverException,
    ) as exc:
        msg = f"Aborted: Recall click failed for flight {row.flight_id} ({type(exc).__name__})."
        return ExecutionResult(False, False, act, msg, validated=False, validation_error=msg, details=insp)

    gone_outbound, now_returning = _confirm_post_click_recall(after_html, row)
    if not gone_outbound:
        msg = f"Aborted: flight {row.flight_id} still shows an outbound Recall form after clicking Recall."
        return ExecutionResult(
            False,
            False,
            act,
            msg,
            validated=False,
            validation_error="still_outbound_after_click",
            details={**insp, "confirmed_returning": False},
        )

    ctx.executed_timestamps.append(ctx.clock())
    ret_tag = "confirmed (R)" if now_returning else "outbound abort removed"
    msg = (
        f"Recalled flight {row.flight_id} ({row.mission} [{row.origin_coords}] -> [{row.dest_coords}], "
        f"{row.unit_count} unit(s), {ret_tag})."
    )
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=act,
        message=msg,
        validated=True,
        details={
            **insp,
            "remaining_outbound_s": round(float(eff_rem_s), 3) if eff_rem_s is not None else None,
            "confirmed_returning": bool(now_returning),
        },
    )


def execute_recall_fleet(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction | PlannedActionLike,
    *,
    dry_run: bool = True,
    flight_id: str | None = None,
    expected_mission: str | None = None,
    expected_origin: str | None = None,
    expected_dest: str | None = None,
    expected_ships: Mapping[str, int] | None = None,
    min_remaining_seconds: float | None = None,
) -> ExecutionResult:
    """Open empire-wide `internalFleet`, strictly verify ONE outbound row, and click its own Recall button."""
    _ = state
    act = coerce_planned_action(action)
    fid, exp_m, exp_o, exp_d, exp_s, eff_min_rem = _resolve_expectations(
        act,
        flight_id=flight_id,
        expected_mission=expected_mission,
        expected_origin=expected_origin,
        expected_dest=expected_dest,
        expected_ships=expected_ships,
        min_remaining_seconds=min_remaining_seconds,
    )
    if not fid and not (exp_o and exp_d and exp_s):
        msg = "Refused: recall_fleet requires flight_id or full (origin, dest, ships) match constraints."
        return ExecutionResult(False, dry_run, act, msg, validated=False, validation_error=msg)

    fleet_html = str(call_with_interactive_priority(client.navigate_menu, "internalFleet") or "")
    rows = parse_internal_fleet_actions(fleet_html)
    row, err, already_ret = match_fleet_action_row(
        rows,
        flight_id=fid or None,
        expected_mission=exp_m,
        expected_origin=exp_o,
        expected_dest=exp_d,
        expected_ships=exp_s,
        require_outbound=True,
    )
    if already_ret:
        det: dict[str, object] = {"already_returning": True, "flight_id": fid or (row.flight_id if row else "")}
        if row is not None:
            det.update(_row_inspection_dict(row))
        return ExecutionResult(
            False, dry_run, act, err or "Flight is already returning (R).", validated=True, details=det
        )
    if err is not None or row is None or not row.flight_id:
        ref_msg = err or "Refused: could not verify target outbound fleet row on internalFleet."
        return ExecutionResult(
            False,
            dry_run,
            act,
            ref_msg,
            validated=False,
            validation_error=ref_msg,
            details={"refused": True, "flight_id": fid, "rows_seen": len(rows)},
        )

    floor_err = _validate_countdown_floor(
        act, row, row.countdown_remaining_seconds, min_remaining_seconds=eff_min_rem, dry_run=dry_run
    )
    if floor_err is not None:
        return floor_err

    insp = _row_inspection_dict(row)
    submit_btn, live_rem_s, ctrl_err = _find_recall_submit_controls(client, row.flight_id)
    if ctrl_err is not None or submit_btn is None:
        return ExecutionResult(
            False,
            dry_run,
            act,
            ctrl_err or "Refused: Recall control unavailable.",
            validated=False,
            validation_error=ctrl_err,
            details={"inspection": insp, **insp},
        )

    eff_rem_s = live_rem_s if live_rem_s is not None else row.countdown_remaining_seconds
    live_floor_err = _validate_countdown_floor(act, row, eff_rem_s, min_remaining_seconds=eff_min_rem, dry_run=dry_run)
    if live_floor_err is not None:
        return live_floor_err

    if dry_run:
        msg = (
            f"[DRY-RUN] Recall verified for flight {row.flight_id} ({row.mission} "
            f"[{row.origin_coords}] -> [{row.dest_coords}], {row.unit_count} unit(s), "
            f"{int(round(eff_rem_s or 0.0))}s remaining; Recall not clicked)."
        )
        return ExecutionResult(
            False,
            True,
            act,
            msg,
            validated=True,
            details={"inspection": insp, **insp, "remaining_outbound_s": eff_rem_s},
        )
    return _click_and_confirm_recall(ctx, client, act, row, submit_btn, insp=insp, eff_rem_s=eff_rem_s)


__all__ = ["execute_recall_fleet"]
