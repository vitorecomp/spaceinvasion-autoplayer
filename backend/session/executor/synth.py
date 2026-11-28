"""SpaceInvasion Classic Synth network (`action=internalSynth`) placement collaborator.

Never resets the network (`resetNetwork=1`), never exchanges cores (`coreup` / `coredown`),
never uses Urplasma/Bits/assistant for node upgrades, and never calls `path.handleLeftClick`
on an already-active node or the root node.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol, runtime_checkable

from backend.core.model import PlannedAction
from backend.core.synth import (
    SYNTH_UPGRADE_MAX_TIER,
    ChosenSynthNode,
    SynthProductionPerDay,
    SynthState,
    plan_affordable_synth_upgrade_tiers,
)
from backend.core.synth_chooser import choose_synth_nodes_for_state, empire_production_per_day
from backend.parsing.models import GameState
from backend.parsing.synth import parse_synth_page
from backend.session.client._synth_upgrade import SynthTierStepResult, SynthUpgradeError, SynthUpgradeResult
from backend.session.executor._planet_state import ActionInput, as_planned_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._synth_dom import (
    build_synth_info,
    click_save_and_reload,
    mark_and_verify_pending,
    synth_abort,
    synth_upgrade_prefix,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority


@runtime_checkable
class _SynthTierUpgradeClient(Protocol):
    """Browser client capability for guarded Node Upgrade tier purchases."""

    def upgrade_synth_tiers(
        self, *, max_tiers: int = 30, dry_run: bool = True, open_page: bool = True
    ) -> SynthUpgradeResult: ...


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
        *,
        upgraded_tiers: tuple[SynthTierStepResult, ...] = (),
    ) -> ExecutionResult:
        after_state = parse_synth_page(after_html)
        if after_state is None:
            err = "Could not parse internalSynth page after clicking #save-path-center."
            self.last_synth_info = build_synth_info(
                before_state, chosen, prod_day, dry_run=False, error=err, upgraded_tiers=upgraded_tiers
            )
            return synth_abort(act, err)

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
            self.last_synth_info = build_synth_info(
                after_state,
                chosen,
                prod_day,
                dry_run=False,
                placed=False,
                error=err,
                before_free=before_state.points.free,
                upgraded_tiers=upgraded_tiers,
            )
            return synth_abort(act, err)

        self.last_synth_info = build_synth_info(
            after_state,
            chosen,
            prod_day,
            dry_run=False,
            placed=True,
            before_free=before_state.points.free,
            upgraded_tiers=upgraded_tiers,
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

    def _maybe_upgrade_tiers(
        self,
        client: BrowserClientLike,
        act: PlannedAction,
        before_state: SynthState,
        prod_day: SynthProductionPerDay,
        *,
        dry_run: bool,
        allow_tier_upgrade: bool,
    ) -> tuple[SynthState, tuple[SynthTierStepResult, ...], list[tuple[int, int]], ExecutionResult | None]:
        planned_up = (
            plan_affordable_synth_upgrade_tiers(before_state.points.synth, before_state.energy)
            if allow_tier_upgrade and isinstance(client, _SynthTierUpgradeClient)
            else []
        )
        if dry_run or not planned_up:
            return before_state, (), planned_up, None
        assert isinstance(client, _SynthTierUpgradeClient)
        try:
            up_res = client.upgrade_synth_tiers(max_tiers=SYNTH_UPGRADE_MAX_TIER, dry_run=False, open_page=False)
        except SynthUpgradeError as exc:
            parsed_err_state = parse_synth_page(exc.after_html) if exc.after_html else None
            err_state = parsed_err_state or before_state
            self.last_synth_info = build_synth_info(
                err_state,
                [],
                prod_day,
                dry_run=False,
                error=str(exc),
                upgraded_tiers=exc.purchased_tiers,
            )
            return before_state, exc.purchased_tiers, planned_up, synth_abort(act, str(exc))
        if up_res.tiers_bought <= 0:
            return before_state, (), planned_up, None
        after_state = parse_synth_page(up_res.after_html)
        if after_state is None:
            err = "Could not parse internalSynth page after Synth Node Upgrade."
            self.last_synth_info = build_synth_info(
                before_state, [], prod_day, dry_run=False, error=err, upgraded_tiers=up_res.purchased_tiers
            )
            return before_state, up_res.purchased_tiers, planned_up, synth_abort(act, err)
        return after_state, up_res.purchased_tiers, planned_up, None

    def _dry_or_no_place_result(
        self,
        act: PlannedAction,
        cur_state: SynthState,
        chosen: list[ChosenSynthNode],
        bought_steps: tuple[SynthTierStepResult, ...],
        planned_up: list[tuple[int, int]],
        *,
        dry_run: bool,
    ) -> ExecutionResult | None:
        off_ids = list(cur_state.inactive_ids)
        up_prefix = synth_upgrade_prefix(bought_steps, cur_state.points.synth)
        if cur_state.points.free <= 0 or off_ids or not chosen:
            if dry_run and planned_up:
                return ExecutionResult(
                    executed=False,
                    dry_run=True,
                    action=act,
                    message=(
                        f"[DRY-RUN] Would upgrade {len(planned_up)} Synth tier(s) up to Tier {planned_up[-1][0]} "
                        f"({sum(c for _, c in planned_up):,} Synth energy)."
                    ),
                    validated=True,
                )
            off_txt = (
                f"; over budget {cur_state.points.over_budget}, switched off {off_ids}"
                if (off_ids or cur_state.points.over_budget)
                else ""
            )
            return ExecutionResult(
                executed=bool(bought_steps) and (not dry_run),
                dry_run=dry_run,
                action=act,
                message=(
                    f"{up_prefix}Checked Synth network: {cur_state.points.free} free points "
                    f"({cur_state.points.used}/{cur_state.points.points} used, "
                    f"{cur_state.energy} energy){off_txt}; no nodes to place."
                ),
                validated=True,
            )
        if dry_run:
            total_val = round(sum(c.value for c in chosen), 2)
            up_hint = f" (after {len(planned_up)} tier upgrade(s) up to Tier {planned_up[-1][0]})" if planned_up else ""
            return ExecutionResult(
                executed=False,
                dry_run=True,
                action=act,
                message=(
                    f"[DRY-RUN] Would place {len(chosen)} Synth node(s) {[c.id for c in chosen]} "
                    f"(+{total_val:,.2f} Spice-eq/day){up_hint}."
                ),
                validated=True,
            )
        return None

    def execute_place_nodes(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: ActionInput,
        *,
        dry_run: bool,
        allow_tier_upgrade: bool = True,
    ) -> ExecutionResult:
        """Open `internalSynth`, buy eligible Node Upgrade tiers if enabled, and place free nodes."""
        act = as_planned_action(action)
        self.last_synth_info = None
        call_with_interactive_priority(client.ensure_in_game)

        raw_html = call_with_interactive_priority(client.navigate_menu, "internalSynth")
        before_state = parse_synth_page(raw_html if isinstance(raw_html, str) else "")
        if before_state is None:
            err = "Could not parse Synth network state from internalSynth page."
            self.last_synth_info = {"parsed": False, "dry_run": dry_run, "placed": False, "chosen": [], "error": err}
            return synth_abort(act, err, dry_run=dry_run)

        prod_day = empire_production_per_day(state)
        if before_state.points.deleted:
            err = "Synth network reset is active (deleted=true); refusing to place nodes."
            self.last_synth_info = build_synth_info(before_state, [], prod_day, dry_run=dry_run, error=err)
            return synth_abort(act, err, dry_run=dry_run)

        cur_state, bought_steps, planned_up, up_abort = self._maybe_upgrade_tiers(
            client, act, before_state, prod_day, dry_run=dry_run, allow_tier_upgrade=allow_tier_upgrade
        )
        if up_abort is not None:
            return up_abort

        chosen = choose_synth_nodes_for_state(cur_state, prod_day)
        self.last_synth_info = build_synth_info(
            cur_state, chosen, prod_day, dry_run=dry_run, upgraded_tiers=bought_steps
        )
        early = self._dry_or_no_place_result(act, cur_state, chosen, bought_steps, planned_up, dry_run=dry_run)
        if early is not None:
            return early

        chosen_ids = [c.id for c in chosen]
        active_guard = {cur_state.root_id, *cur_state.active_ids}
        if (
            len(chosen_ids) != len(set(chosen_ids))
            or len(chosen_ids) > cur_state.points.free
            or any(nid in active_guard for nid in chosen_ids)
        ):
            err = f"Invalid Synth node selection {chosen_ids} against active set; saved nothing."
            self.last_synth_info["error"] = err
            return synth_abort(act, err)

        mark_err = mark_and_verify_pending(client, chosen_ids)
        if mark_err is not None:
            self.last_synth_info["error"] = mark_err
            return synth_abort(act, mark_err)

        saved, after_html, save_err = click_save_and_reload(self._ctx, client)
        if not saved:
            self.last_synth_info["error"] = save_err
            return synth_abort(act, save_err)
        place_res = self._validate_and_finalize(
            act, cur_state, after_html, chosen, prod_day, upgraded_tiers=bought_steps
        )
        up_prefix = synth_upgrade_prefix(bought_steps, cur_state.points.synth)
        if place_res.executed and up_prefix:
            return replace(place_res, message=f"{up_prefix}{place_res.message}")
        return place_res


__all__ = ["SynthOps"]
