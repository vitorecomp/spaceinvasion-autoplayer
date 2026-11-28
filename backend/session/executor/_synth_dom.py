"""Live `internalSynth` JS/DOM helpers and telemetry payload builders for `SynthOps`."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib

from selenium.webdriver.common.by import By

from backend.core.model import PlannedAction
from backend.core.synth import ChosenSynthNode, SynthProductionPerDay, SynthState
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.client._synth_upgrade import SynthTierStepResult
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult

_SYNTH_PRECHECK_JS = (
    "var wanted = (arguments[0] || []).map(Number);"
    "if (typeof window.path !== 'object' || !window.path) return {ok: false, reason: 'missing_path'};"
    "if (typeof path.handleLeftClick !== 'function') return {ok: false, reason: 'missing_handleLeftClick'};"
    "if (!(path.active instanceof Set) || !Array.isArray(path.pendingOrder)) {"
    "  return {ok: false, reason: 'missing_path_state'};"
    "}"
    "if (path.pendingOrder.length !== 0 || (path.pending && path.pending.size !== 0)) {"
    "  return {ok: false, reason: 'preexisting_pending', pending: Array.from(path.pendingOrder).map(Number)};"
    "}"
    "var rootId = Number(path.rootId || 0);"
    "for (var i = 0; i < wanted.length; i++) {"
    "  var nid = wanted[i];"
    "  if (!Number.isInteger(nid) || nid === rootId || path.active.has(nid)) {"
    "    return {ok: false, reason: 'already_active_or_root', node_id: nid};"
    "  }"
    "}"
    "return {ok: true};"
)

_SYNTH_MARK_ONE_JS = (
    "var nid = Number(arguments[0]);"
    "if (typeof window.path !== 'object' || !window.path || typeof path.handleLeftClick !== 'function') {"
    "  return {ok: false, reason: 'missing_path'};"
    "}"
    "if (nid === Number(path.rootId || 0) || (path.active instanceof Set && path.active.has(nid))) {"
    "  return {ok: false, reason: 'already_active_or_root', node_id: nid};"
    "}"
    "path.handleLeftClick(nid);"
    "var ovUpg = document.getElementById('overlay-upgrade');"
    "if (ovUpg && ovUpg.classList && ovUpg.classList.contains('show')) {"
    "  return {ok: false, reason: 'upgrade_modal_opened', node_id: nid};"
    "}"
    "return {ok: true};"
)

_SYNTH_READ_PENDING_JS = (
    "if (typeof window.path !== 'object' || !window.path || !Array.isArray(path.pendingOrder)) {"
    "  return {ok: false, reason: 'missing_path'};"
    "}"
    "var order = Array.from(path.pendingOrder).map(Number);"
    "var pset = path.pending ? Array.from(path.pending).map(Number) : order.slice();"
    "var btn = document.getElementById('save-path-center');"
    "return {ok: true, pending_order: order, pending_set: pset, save_ready: Boolean(btn && !btn.disabled)};"
)


def synth_abort(action: PlannedAction, err: str, *, dry_run: bool = False) -> ExecutionResult:
    """Return a validated=False aborted `ExecutionResult` for Synth operations."""
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=f"Aborted: {err}",
        validated=False,
        validation_error=err,
    )


def serialize_chosen(chosen: list[ChosenSynthNode]) -> list[dict[str, object]]:
    """Serialize chosen Synth nodes into plain telemetry dictionaries."""
    return [
        {
            "id": node.id,
            "name": node.name,
            "description": node.description,
            "value": round(node.value, 2),
            "percent": node.percent,
        }
        for node in chosen
    ]


def synth_upgrade_prefix(bought_steps: tuple[SynthTierStepResult, ...], synth_tier: int) -> str:
    """Format message prefix when automated Synth tier upgrades preceded node placement."""
    return f"Upgraded {len(bought_steps)} Synth tier(s) -> Tier {synth_tier}; " if bought_steps else ""


def build_synth_info(
    synth_state: SynthState,
    chosen: list[ChosenSynthNode],
    prod_day: SynthProductionPerDay,
    *,
    dry_run: bool,
    placed: bool = False,
    error: str = "",
    before_free: int | None = None,
    upgraded_tiers: tuple[SynthTierStepResult, ...] = (),
) -> dict[str, object]:
    """Assemble `SynthOps.last_synth_info` telemetry dictionary."""
    total_val = round(sum(c.value for c in chosen), 2)
    return {
        "parsed": True,
        "points": synth_state.points.points,
        "used": synth_state.points.used,
        "free": synth_state.points.free,
        "synth_tier": synth_state.points.synth,
        "active_ids": list(synth_state.active_ids),
        "inactive_ids": list(synth_state.inactive_ids),
        "over_budget": synth_state.points.over_budget,
        "energy": synth_state.energy,
        "deleted": synth_state.points.deleted,
        "upgraded_tiers": [{"tier": s.tier, "cost": s.cost} for s in upgraded_tiers],
        "upgrade_energy_spent": sum(s.cost for s in upgraded_tiers),
        "chosen": serialize_chosen(chosen),
        "chosen_ids": [c.id for c in chosen],
        "total_value": total_val,
        "production_per_day": {
            "pig_iron": prod_day.pig_iron,
            "metal": prod_day.metal,
            "kryptonite": prod_day.kryptonite,
            "spice": prod_day.spice,
        },
        "dry_run": dry_run,
        "placed": placed,
        "before_free": before_free if before_free is not None else synth_state.points.free,
        "after_free": synth_state.points.free,
        "error": error,
    }


def _coerce_id_list(raw: object) -> list[int] | None:
    if not isinstance(raw, list):
        return None
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        iv = int(item)
        if float(item) != float(iv):
            return None
        out.append(iv)
    return out


def mark_and_verify_pending(client: BrowserClientLike, chosen_ids: list[int]) -> str | None:
    """Mark `chosen_ids` via `path.handleLeftClick` and verify the page's pending list matches."""
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    try:
        pre = client.driver.execute_script(_SYNTH_PRECHECK_JS, chosen_ids)
    except SELENIUM_NAV_ERRORS as exc:
        return f"Failed Synth live pre-check: {exc}"
    if not isinstance(pre, Mapping) or not pre.get("ok"):
        reason = pre.get("reason") if isinstance(pre, Mapping) else "invalid_precheck_result"
        return f"Synth live DOM guard refused placement ({reason}); saved nothing."

    for nid in chosen_ids:
        try:
            marked = client.driver.execute_script(_SYNTH_MARK_ONE_JS, nid)
        except SELENIUM_NAV_ERRORS as exc:
            return f"Failed marking Synth node {nid}: {exc}; saved nothing."
        if not isinstance(marked, Mapping) or not marked.get("ok"):
            reason = marked.get("reason") if isinstance(marked, Mapping) else "invalid_mark_result"
            return f"Synth live guard stopped at node {nid} ({reason}); saved nothing."

    try:
        pending_res = client.driver.execute_script(_SYNTH_READ_PENDING_JS)
    except SELENIUM_NAV_ERRORS as exc:
        return f"Failed reading Synth pending list: {exc}; saved nothing."
    if not isinstance(pending_res, Mapping) or not pending_res.get("ok"):
        return "Could not read Synth pending list from page; saved nothing."

    obs_order = _coerce_id_list(pending_res.get("pending_order"))
    obs_set = _coerce_id_list(pending_res.get("pending_set"))
    if obs_order != chosen_ids or obs_set is None or sorted(obs_set) != sorted(chosen_ids):
        return f"Synth pending list mismatch (expected={chosen_ids}, observed={obs_order}); saved nothing."
    if not pending_res.get("save_ready"):
        return "Synth save button #save-path-center is missing or disabled; saved nothing."
    return None


def click_save_and_reload(ctx: ExecutorContext, client: BrowserClientLike) -> tuple[bool, str, str]:
    """Click `#save-path-center` and wait for `internalSynth` to reload."""
    pace_client_action(ctx, client, priority="interactive")
    nav_token = mark_frame_nav(client, "F_Hauptframe")
    try:
        save_btn = client.driver.find_element(By.ID, "save-path-center")
        safe_click(client, save_btn)
    except SELENIUM_NAV_ERRORS as exc:
        return False, "", f"Failed clicking #save-path-center: {exc}"
    try:
        after_html = client._wait_frame_ready("F_Hauptframe", expected_action="internalSynth", nav_token=nav_token)
    except AttributeError:
        after_html = str(client.driver.page_source or "")
    except SELENIUM_NAV_ERRORS as exc:
        return False, "", f"Timed out waiting for internalSynth reload after save: {exc}"
    return True, (after_html if isinstance(after_html, str) else ""), ""


__all__ = [
    "build_synth_info",
    "click_save_and_reload",
    "mark_and_verify_pending",
    "serialize_chosen",
    "synth_abort",
    "synth_upgrade_prefix",
]
