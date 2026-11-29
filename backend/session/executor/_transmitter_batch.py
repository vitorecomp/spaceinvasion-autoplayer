"""Live automatic `(10, 5, 1)` IDT batch selection and guard resolution helpers."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.coercion import coerce_int
from backend.core.model import PlannedAction
from backend.core.transmitter_hold import MAX_TRANSMITTER_SPINS_PER_HOUR, compute_transmitter_batch_headroom
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._transmitter_multi import (
    evaluate_transmitter_multi_guard,
    resolve_active_tab_free_and_spendable,
)
from backend.session.executor._transmitter_spin import check_transmitter_pre_spin_guards
from backend.session.executor._types import ExecutionResult


def resolve_transmitter_guard_selection(
    client: BrowserClientLike,
    html: str,
    info: Mapping[str, object],
    hold_state: Mapping[str, object],
    eff_act: PlannedAction,
    *,
    play_count: int,
    auto_batch: bool,
    allowed_src_id: int,
    multi_locked: bool,
    lock_reason: str,
    daily_seen: bool,
    daily_collected: bool,
    dry_run: bool,
) -> tuple[int, dict[str, object] | None, ExecutionResult | None]:
    """Select `(play_count, verdict)` honoring `auto_batch` fallback or strict explicit tier."""
    if not dry_run and (play_count == 1 or auto_batch):
        pre_res = check_transmitter_pre_spin_guards(
            info,
            eff_act,
            daily_bonus_seen=daily_seen,
            daily_bonus_collected=daily_collected,
            hold_decision=hold_state,
            play_count=1,
        )
        if pre_res is not None:
            return play_count, None, pre_res
    if auto_batch and play_count == 1:
        _tab_free, spendable_tab = resolve_active_tab_free_and_spendable(
            info, hold_state, allowed_src_id=allowed_src_id
        )
        headroom = compute_transmitter_batch_headroom(
            spendable_spins=spendable_tab,
            spins_last_hour=coerce_int(hold_state.get("activations_last_hour"), 0),
            activations_today=coerce_int(hold_state.get("activations_today"), 0),
            daily_spin_cap=coerce_int(hold_state.get("daily_spin_cap"), 10),
            hourly_spin_cap=coerce_int(hold_state.get("hourly_spin_cap"), MAX_TRANSMITTER_SPINS_PER_HOUR),
        )["batch_headroom"]
        cands = [c for c in (10, 5) if not multi_locked and headroom >= c] + [1]
    else:
        cands = [play_count]
    verdict: dict[str, object] = {}
    for cand in cands:
        verdict = evaluate_transmitter_multi_guard(
            client,
            html,
            info,
            hold_state,
            play_count=cand,
            allowed_src_id=allowed_src_id,
            multi_spin_locked=multi_locked,
            lock_reason=lock_reason,
        )
        if bool(verdict.get("allowed")):
            return cand, verdict, None
    return cands[-1], verdict, None


__all__ = ["resolve_transmitter_guard_selection"]
