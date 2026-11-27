"""Pure Space Pass auto-claim planner rule (`P2 SPACE_PASS_CLAIM`, <=1 attempt/task/day)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import math
import time
from zoneinfo import ZoneInfo

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction
from backend.planner._space_pass_hold import (
    CLAIM_HOLD_CAPACITY_RATIO,
    build_space_pass_claim_hold_summary,
    evaluate_task_claim_hold,
)
from backend.planner._space_pass_rewards import (
    CLAIM_HOLD_DEADLINE_BUFFER_SECONDS,
    CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS,
    has_multi_production_reward,
    is_held_space_pass_reward,
    is_timed_assistant_reward,
    parse_research_reduction_seconds,
    plan_claim_hold_research_action,
)

_BERLIN_TZ = ZoneInfo("Europe/Berlin")


def _norm_part(raw: object) -> str:
    return " ".join(str(raw or "").strip().lower().split())


def _task_key(period: str, name: str) -> str:
    return f"{_norm_part(period)}|{_norm_part(name)}"


def _day_key(now_ts: float) -> str:
    return datetime.fromtimestamp(now_ts, tz=_BERLIN_TZ).strftime("%Y-%m-%d")


def _opt_nonneg_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float) and math.isfinite(raw):
        return max(0, int(raw))
    if isinstance(raw, str) and raw.strip().isdigit():
        return max(0, int(raw.strip()))
    return None


def _eligible_free_controls(task: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw_ctrls = task.get("controls")
    if not isinstance(raw_ctrls, Sequence) or isinstance(raw_ctrls, (str, bytes)):
        return []
    out: list[Mapping[str, object]] = []
    for ctrl in raw_ctrls:
        if not isinstance(ctrl, Mapping):
            continue
        row = str(ctrl.get("row") or "").strip().lower()
        if row == "free" and not bool(ctrl.get("forbidden", True)):
            out.append(ctrl)
    return out


def plan_space_pass_claim_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    space_pass_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit `P2 SPACE_PASS_CLAIM` for tasks with `done >= goal` and exactly 1 free non-forbidden control."""
    if not bool(cfg.space_pass_auto_claim):
        return []
    if not isinstance(space_pass_status, Mapping):
        return []
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return []

    if isinstance(now_ts, (int, float)) and not isinstance(now_ts, bool) and math.isfinite(float(now_ts)):
        today = _day_key(float(now_ts))
    else:
        today = str(space_pass_status.get("today_day_key") or "").strip() or _day_key(time.time())

    raw_claimed = space_pass_status.get("claimed_keys")
    claimed_keys: set[str] = (
        {str(k).strip().lower() for k in raw_claimed if isinstance(k, str) and k.strip()}
        if isinstance(raw_claimed, Sequence) and not isinstance(raw_claimed, (str, bytes))
        else set()
    )
    raw_attempts = space_pass_status.get("attempted_claims")
    attempted_claims: dict[str, str] = (
        {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw_attempts.items()
            if isinstance(k, str) and k.strip() and isinstance(v, str)
        }
        if isinstance(raw_attempts, Mapping)
        else {}
    )

    active = state.active_planet() or (state.planets[0] if state.planets else None)
    pid = int(active.planet_id) if active is not None else 0
    coords = str(active.coords) if active is not None else ""

    actions: list[PlannedAction] = []
    for task in raw_tasks:
        if not isinstance(task, Mapping):
            continue
        name = str(task.get("name") or "").strip()
        if not name:
            continue
        period = str(task.get("period") or "").strip()
        tkey = _task_key(period, name)
        if bool(task.get("free_collected", False)) or tkey in claimed_keys:
            continue
        if attempted_claims.get(tkey) == today:
            continue
        done = _opt_nonneg_int(task.get("done"))
        goal = _opt_nonneg_int(task.get("goal"))
        if done is None or goal is None or goal <= 0 or done < goal:
            continue
        if len(_eligible_free_controls(task)) != 1:
            continue
        if is_held_space_pass_reward(task):
            dec = evaluate_task_claim_hold(
                state,
                cfg,
                task,
                space_pass_status=space_pass_status,
                merchant_status=merchant_status,
                ai_plan_result=ai_plan_result,
                now_ts=now_ts,
            )
            if dec.hold:
                continue
        raw_rews = task.get("free_rewards")
        rews = (
            [str(r).strip() for r in raw_rews if isinstance(r, str) and r.strip()]
            if isinstance(raw_rews, Sequence) and not isinstance(raw_rews, (str, bytes))
            else []
        )
        rew_txt = ", ".join(rews) if rews else "free reward"
        actions.append(
            PlannedAction(
                priority="P2",
                kind="SPACE_PASS_CLAIM",
                planet_id=pid,
                planet_coords=coords,
                target_id=None,
                target_name=name,
                reason=f"Space Pass auto-claim: {name} ({done}/{goal}, {rew_txt})",
                executable_now=True,
            )
        )
    return actions


def held_space_pass_task_keys(
    state: GameState | None,
    cfg: StrategyConfig,
    *,
    space_pass_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> set[str]:
    """Return lowercase `period|name` keys of timed-assistant Space Pass tasks currently held."""
    if not isinstance(space_pass_status, Mapping):
        return set()
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return set()
    held: set[str] = set()
    for task in raw_tasks:
        if not isinstance(task, Mapping) or bool(task.get("free_collected", False)):
            continue
        name, period = str(task.get("name") or "").strip(), str(task.get("period") or "").strip()
        done, goal = _opt_nonneg_int(task.get("done")), _opt_nonneg_int(task.get("goal"))
        if not name or done is None or goal is None or goal <= 0 or done < goal or not is_held_space_pass_reward(task):
            continue
        if state is None:
            held.add(_task_key(period, name))
            continue
        if evaluate_task_claim_hold(
            state,
            cfg,
            task,
            space_pass_status=space_pass_status,
            merchant_status=merchant_status,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
        ).hold:
            held.add(_task_key(period, name))
    return held


__all__ = [
    "CLAIM_HOLD_CAPACITY_RATIO",
    "CLAIM_HOLD_DEADLINE_BUFFER_SECONDS",
    "CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS",
    "build_space_pass_claim_hold_summary",
    "evaluate_task_claim_hold",
    "has_multi_production_reward",
    "held_space_pass_task_keys",
    "is_held_space_pass_reward",
    "is_timed_assistant_reward",
    "parse_research_reduction_seconds",
    "plan_claim_hold_research_action",
    "plan_space_pass_claim_actions",
]
