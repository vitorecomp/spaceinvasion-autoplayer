"""SpaceInvasion Classic Synth network (`action=internalSynth`) placement collaborator.

Never resets the network (`resetNetwork=1`), never triggers node upgrades (`upgrade`),
never exchanges cores (`coreup` / `coredown`), and never calls `path.handleLeftClick`
on an already-active node or the root node.
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib

from selenium.webdriver.common.by import By

from backend.core.model import PlannedAction
from backend.core.page_timing import begin_page_load
from backend.core.synth import ChosenSynthNode, SynthProductionPerDay, SynthState
from backend.core.synth_chooser import choose_synth_nodes_for_state, empire_production_per_day
from backend.parsing.models import GameState
from backend.parsing.synth import parse_synth_page
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._dom import mark_frame_nav, timed_nav_safe_click
from backend.session.executor._planet_state import ActionInput, as_planned_action, pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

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


def _synth_abort(action: PlannedAction, err: str, *, dry_run: bool = False) -> ExecutionResult:
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=f"Aborted: {err}",
        validated=False,
        validation_error=err,
    )


def _serialize_chosen(chosen: list[ChosenSynthNode]) -> list[dict[str, object]]:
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


def _build_synth_info(
    synth_state: SynthState,
    chosen: list[ChosenSynthNode],
    prod_day: SynthProductionPerDay,
    *,
    dry_run: bool,
    placed: bool = False,
    error: str = "",
    before_free: int | None = None,
) -> dict[str, object]:
    total_val = round(sum(c.value for c in chosen), 2)
    return {
        "parsed": True,
        "points": synth_state.points.points,
        "used": synth_state.points.used,
        "free": synth_state.points.free,
        "active_ids": list(synth_state.active_ids),
        "inactive_ids": list(synth_state.inactive_ids),
        "over_budget": synth_state.points.over_budget,
        "energy": synth_state.energy,
        "deleted": synth_state.points.deleted,
        "chosen": _serialize_chosen(chosen),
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


def _mark_and_verify_pending(client: BrowserClientLike, chosen_ids: list[int]) -> str | None:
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


def _click_save_and_reload(ctx: ExecutorContext, client: BrowserClientLike) -> tuple[bool, str, str]:
    """Click `#save-path-center` and wait for `internalSynth` to reload."""
    begin_page_load("internalSynth")
    pace_client_action(ctx, client, priority="interactive")
    nav_token = mark_frame_nav(client, "F_Hauptframe")
    try:
        save_btn = client.driver.find_element(By.ID, "save-path-center")
        timed_nav_safe_click(client, save_btn, page_kind="internalSynth", clock_fn=ctx.clock)
    except SELENIUM_NAV_ERRORS as exc:
        return False, "", f"Failed clicking #save-path-center: {exc}"
    try:
        after_html = client._wait_frame_ready("F_Hauptframe", expected_action="internalSynth", nav_token=nav_token)
    except AttributeError:
        after_html = str(client.driver.page_source or "")
    except SELENIUM_NAV_ERRORS as exc:
        return False, "", f"Timed out waiting for internalSynth reload after save: {exc}"
    return True, (after_html if isinstance(after_html, str) else ""), ""


class SynthOps:
    """Explicit collaborator owning live Synth network inspection and free-node placement."""

    def __init__(self, ctx: ExecutorContext) -> None:
        self._ctx = ctx
        self.last_synth_info: dict[str, object] | None = None

    def _validate_and_finalize(
        self,
        act: PlannedAction,
        before_state: SynthState,
        after_html: str,
        chosen: list[ChosenSynthNode],
        prod_day: SynthProductionPerDay,
    ) -> ExecutionResult:
        after_state = parse_synth_page(after_html)
        if after_state is None:
            err = "Could not parse internalSynth page after clicking #save-path-center."
            self.last_synth_info = _build_synth_info(before_state, chosen, prod_day, dry_run=False, error=err)
            return _synth_abort(act, err)

        chosen_ids = [c.id for c in chosen]
        after_active = set(after_state.active_ids)
        missing_ids = [nid for nid in chosen_ids if nid not in after_active]
        expected_free = before_state.points.free - len(chosen_ids)
        free_ok = after_state.points.free == expected_free

        if missing_ids or not free_ok:
            err = (
                f"Post-save Synth verification failed "
                f"(missing_active={missing_ids}, free {before_state.points.free} -> {after_state.points.free}, "
                f"expected_free={expected_free})."
            )
            self.last_synth_info = _build_synth_info(
                after_state,
                chosen,
                prod_day,
                dry_run=False,
                placed=False,
                error=err,
                before_free=before_state.points.free,
            )
            return _synth_abort(act, err)

        self.last_synth_info = _build_synth_info(
            after_state,
            chosen,
            prod_day,
            dry_run=False,
            placed=True,
            before_free=before_state.points.free,
        )
        self._ctx.executed_timestamps.append(self._ctx.clock())
        total_val = round(sum(c.value for c in chosen), 2)
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=act,
            message=(
                f"Placed {len(chosen)} Synth node(s) {chosen_ids} "
                f"(free points {before_state.points.free} -> {after_state.points.free}, "
                f"+{total_val:,.2f} Spice-eq/day)."
            ),
            validated=True,
        )

    def execute_place_nodes(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: ActionInput,
        *,
        dry_run: bool,
    ) -> ExecutionResult:
        """Open `internalSynth`, choose nodes from live state, and optionally place and save them."""
        act = as_planned_action(action)
        self.last_synth_info = None
        call_with_interactive_priority(client.ensure_in_game)

        raw_html = call_with_interactive_priority(client.navigate_menu, "internalSynth")
        html = raw_html if isinstance(raw_html, str) else ""
        before_state = parse_synth_page(html)
        if before_state is None:
            err = "Could not parse Synth network state from internalSynth page."
            self.last_synth_info = {"parsed": False, "dry_run": dry_run, "placed": False, "chosen": [], "error": err}
            return _synth_abort(act, err, dry_run=dry_run)

        prod_day = empire_production_per_day(state)
        if before_state.points.deleted:
            err = "Synth network reset is active (deleted=true); refusing to place nodes."
            self.last_synth_info = _build_synth_info(before_state, [], prod_day, dry_run=dry_run, error=err)
            return _synth_abort(act, err, dry_run=dry_run)

        chosen = choose_synth_nodes_for_state(before_state, prod_day)
        self.last_synth_info = _build_synth_info(before_state, chosen, prod_day, dry_run=dry_run)

        off_ids = list(before_state.inactive_ids)
        if before_state.points.free <= 0 or off_ids or not chosen:
            # Saved-but-off nodes come back by themselves when points return: never re-place them.
            off_txt = (
                f"; over budget {before_state.points.over_budget}, switched off {off_ids}"
                if (off_ids or before_state.points.over_budget)
                else ""
            )
            return ExecutionResult(
                executed=False,
                dry_run=dry_run,
                action=act,
                message=(
                    f"Checked Synth network: {before_state.points.free} free points "
                    f"({before_state.points.used}/{before_state.points.points} used, "
                    f"{before_state.energy} energy){off_txt}; no nodes to place."
                ),
                validated=True,
            )

        chosen_ids = [c.id for c in chosen]
        total_val = round(sum(c.value for c in chosen), 2)
        if dry_run:
            return ExecutionResult(
                executed=False,
                dry_run=True,
                action=act,
                message=(
                    f"[DRY-RUN] Would place {len(chosen)} Synth node(s) {chosen_ids} (+{total_val:,.2f} Spice-eq/day)."
                ),
                validated=True,
            )

        active_guard = {before_state.root_id, *before_state.active_ids}
        if (
            len(chosen_ids) != len(set(chosen_ids))
            or len(chosen_ids) > before_state.points.free
            or any(nid in active_guard for nid in chosen_ids)
        ):
            err = f"Invalid Synth node selection {chosen_ids} against active set; saved nothing."
            self.last_synth_info["error"] = err
            return _synth_abort(act, err)

        mark_err = _mark_and_verify_pending(client, chosen_ids)
        if mark_err is not None:
            self.last_synth_info["error"] = mark_err
            return _synth_abort(act, mark_err)

        saved, after_html, save_err = _click_save_and_reload(self._ctx, client)
        if not saved:
            self.last_synth_info["error"] = save_err
            return _synth_abort(act, save_err)
        return self._validate_and_finalize(act, before_state, after_html, chosen, prod_day)


__all__ = ["SynthOps"]
