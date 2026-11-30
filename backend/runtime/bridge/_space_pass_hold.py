"""Space Pass claim-hold key resolution, notification sync, and dashboard summary helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.core.catalog import cap_json_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlannedAction
from backend.planner.space_pass import (
    build_space_pass_claim_hold_summary,
    held_space_pass_task_keys,
    plan_claim_hold_research_action,
    plan_space_pass_claim_actions,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._db_gateway_common import _clean_str
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int

SPACE_PASS_NOTIF_CATEGORY = "space_pass"


def _norm_key_part(raw: object) -> str:
    return " ".join(str(raw or "").strip().lower().split())


def space_pass_task_key(period: str, name: str) -> str:
    """Return canonical task+period identity key for claimed-state and notification dedupe."""
    return f"{_norm_key_part(period)}|{_norm_key_part(name)}"


def space_pass_notif_dedupe_key(period: str, name: str) -> str:
    """Return deterministic `ui_notifications.dedupe_key` scoped to one task+period."""
    return f"space_pass:ready:{_norm_key_part(period)}:{_norm_key_part(name)}"[:180]


def _opt_nonneg_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip()):
        return cap_json_int(max(0, safe_api_int(raw, 0)))
    return None


def _str_list(raw: object, *, max_len: int = 200) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [clean for item in raw if (clean := _clean_str(item, max_len).strip())]


def held_space_pass_keys_for_ctx(
    ctx: BridgeContext,
    status: Mapping[str, object],
    *,
    now_ts: float,
) -> set[str]:
    """Compute held Space Pass task keys for `ctx` against active Merchant / hub warehouse capacity."""
    from backend.runtime.bridge.merchant_status import get_merchant_status

    return held_space_pass_task_keys(
        ctx.last_state,
        ctx.strategy_config,
        space_pass_status=status,
        merchant_status=get_merchant_status(ctx, now_ts=now_ts),
        now_ts=now_ts,
    )


def attach_space_pass_claim_hold(
    ctx: BridgeContext,
    dash_state: GameState | None,
    *,
    ai_rec: Mapping[str, object] | None,
    merchant_status: Mapping[str, object],
    sp_status: dict[str, object],
) -> None:
    """Attach `claim_hold` summary onto `sp_status` for `/dashboard` when a timed Assistant is held."""
    if dash_state is None:
        return
    raw_ai_res = ai_rec.get("result") if isinstance(ai_rec, Mapping) else None
    ai_res = raw_ai_res if isinstance(raw_ai_res, Mapping) else None
    hold = build_space_pass_claim_hold_summary(
        dash_state,
        ctx.strategy_config,
        space_pass_status=sp_status,
        merchant_status=merchant_status,
        ai_plan_result=ai_res,
    )
    if hold is not None:
        sp_status["claim_hold"] = hold


def plan_bridge_space_pass_and_research(
    state: GameState,
    cfg: StrategyConfig,
    *,
    space_pass_status: Mapping[str, object] | None,
    merchant_status: Mapping[str, object] | None,
    ai_plan_result: Mapping[str, object] | None,
    existing_plan: Sequence[PlannedAction],
    now_ts: float,
    allow_claim_hold_research: bool = True,
) -> list[PlannedAction]:
    """Emit claim-hold self-solving `RESEARCH` (if any) and eligible `SPACE_PASS_CLAIM` actions."""
    out: list[PlannedAction] = []
    if (
        allow_claim_hold_research
        and (
            res_act := plan_claim_hold_research_action(
                state,
                cfg,
                space_pass_status=space_pass_status,
                ai_plan_result=ai_plan_result,
                existing_plan=existing_plan,
                now_ts=now_ts,
            )
        )
        is not None
    ):
        out.append(res_act)
    out.extend(
        plan_space_pass_claim_actions(
            state,
            cfg,
            space_pass_status=space_pass_status,
            merchant_status=merchant_status,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
        )
    )
    return out


def sync_space_pass_notifications_for_db(
    db: RuntimeDatabaseGateway | None,
    status: Mapping[str, object],
    *,
    now_ts: float | None = None,
    held_task_keys: set[str] | None = None,
) -> list[str]:
    """Create deduped per-(task+period) `ui_notifications` when a Space Pass free reward is ready (unless held)."""
    if db is None:
        return []
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    eff_held = (
        held_task_keys
        if held_task_keys is not None
        else held_space_pass_task_keys(None, StrategyConfig(), space_pass_status=status, now_ts=eff_now)
    )
    by_key: dict[str, list[Mapping[str, object]]] = {}
    for item in db.get_notifications(status=None, limit=200):
        if isinstance(item, Mapping) and (dkey := str(item.get("dedupe_key") or "").strip()):
            by_key.setdefault(dkey, []).append(item)

    raw_tasks = status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return []
    raised: list[str] = []
    for task in raw_tasks:
        if not isinstance(task, Mapping) or not (name := str(task.get("name") or "").strip()):
            continue
        period = str(task.get("period") or "").strip()
        dkey = space_pass_notif_dedupe_key(period, name)
        if bool(task.get("free_collected", False)) or space_pass_task_key(period, name) in eff_held:
            for row in by_key.get(dkey, ()):
                if row.get("status") != "dismissed" and (nid := safe_api_int(row.get("id"), 0)) > 0:
                    db.acknowledge_notification(
                        nid,
                        status="dismissed",
                        note="Space Pass reward collected or claim window held",
                        who="bot:space_pass",
                        ts=eff_now,
                    )
            continue
        done, goal = _opt_nonneg_int(task.get("done")), _opt_nonneg_int(task.get("goal"))
        if done is None or goal is None or goal <= 0 or done < goal or dkey in by_key:
            continue
        rew_items = _str_list(task.get("free_rewards"))
        msg = f"Space Pass reward ready: {name} ({', '.join(rew_items) if rew_items else 'free reward'})"
        created = db.create_or_bump_notification(
            title=msg[:180],
            message=msg,
            help_prompt=(
                "Claim the free Space Pass reward in-game or run `space_pass_claim` "
                "(with `dry_run: true` first, and `planet_id` if a reward lands on the selected planet)."
            ),
            severity="info",
            category=SPACE_PASS_NOTIF_CATEGORY,
            action_kind="SPACE_PASS_CLAIM",
            target_name=name,
            dedupe_key=dkey,
            details={"period": period, "task": name, "done": done, "goal": goal, "free_rewards": rew_items},
            ts=eff_now,
        )
        by_key.setdefault(dkey, []).append(created)
        raised.append(dkey)
    return raised


__all__ = [
    "SPACE_PASS_NOTIF_CATEGORY",
    "_opt_nonneg_int",
    "_str_list",
    "attach_space_pass_claim_hold",
    "held_space_pass_keys_for_ctx",
    "plan_bridge_space_pass_and_research",
    "space_pass_notif_dedupe_key",
    "space_pass_task_key",
    "sync_space_pass_notifications_for_db",
]
