"""Automated 1-minute multi-production stacking check orchestration & bell verdict alerts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

from backend.core.coercion import coerce_int, coerce_optional_finite_float
from backend.core.economy_stacking import (
    MULTI_PROD_CHECK_DELAY_SECONDS,
    MULTI_PROD_DETECTION_MAX_AGE_SECONDS,
    apply_baseline_reading_to_state,
    classify_stacking_reading,
    is_stacking_check_due,
    parse_multi_production_win_text,
    reading_active_bucket_and_factor,
    upsert_active_detection,
)
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState, homeworld_planet_id
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.parsing.pages import parse_economy_stacking_reading
from backend.runtime.bridge._boot_probation import get_api_boot_ts, is_boot_probation_active
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)
_META_KEY = "economy_stacking_state"


def _resolve_hub_target(ctx: BridgeContext, state: GameState | None = None) -> tuple[int, str]:
    st = state if state is not None else ctx.last_state
    if st is None:
        return 0, ""
    hw_pid = homeworld_planet_id(st)
    pl = next((p for p in st.planets if hw_pid is not None and p.planet_id == hw_pid), None) or st.active_planet()
    if pl is None and st.planets:
        pl = st.planets[0]
    if pl is None:
        return 0, ""
    return max(0, int(pl.planet_id)), str(pl.coords or "")


def _load_stacking_state(ctx: BridgeContext) -> dict[str, object]:
    if ctx.db is None:
        return {}
    raw = ctx.db.load_meta_json(_META_KEY)
    return {str(k): v for k, v in raw.items()} if isinstance(raw, Mapping) else {}


def _save_stacking_state(ctx: BridgeContext, state_dict: Mapping[str, object], *, ts: float) -> None:
    if ctx.db is not None:
        ctx.db.save_meta_json(_META_KEY, dict(state_dict), ts=ts)


def note_multi_production_detected(
    ctx: BridgeContext,
    *,
    source: str,
    reward_text: str = "",
    factor: int | None = None,
    duration_hours: int | None = None,
    started_ts: float | None = None,
    bucket: str = "normal",
    ts: float | None = None,
) -> bool:
    """Record a detected multi-production start so the Hub economy check fires >= 60s later."""
    if ctx.db is None:
        return False
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    cur = _load_stacking_state(ctx)
    changed, next_state = upsert_active_detection(
        cur,
        source=source,
        bucket=bucket,
        factor=factor,
        duration_hours=duration_hours,
        reward_text=reward_text,
        started_ts=started_ts,
        ts=eff_now,
    )
    if changed:
        _save_stacking_state(ctx, next_state, ts=eff_now)
    return changed


def maybe_detect_transmitter_multi_prod(
    ctx: BridgeContext,
    *,
    reward: str = "",
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None = None,
    history_entries: Sequence[tuple[str, str, int | None]] | None = None,
    ts: float | None = None,
) -> bool:
    """Inspect IDT reward text and recent history rows for an immediate multi-production win."""
    if ctx.db is None:
        return False
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if reward:
        matched, fac, hrs = parse_multi_production_win_text(reward)
        if matched:
            return note_multi_production_detected(
                ctx,
                source="transmitter",
                reward_text=reward,
                factor=fac,
                duration_hours=hrs,
                started_ts=eff_now,
                ts=eff_now,
            )
    for _ts_s, row_ts, _dk, rew_s, _is_free in history_rows or ():
        if float(row_ts) < (eff_now - MULTI_PROD_DETECTION_MAX_AGE_SECONDS) or float(row_ts) > (eff_now + 300.0):
            continue
        matched, fac, hrs = parse_multi_production_win_text(rew_s)
        if matched:
            return note_multi_production_detected(
                ctx,
                source="transmitter",
                reward_text=rew_s,
                factor=fac,
                duration_hours=hrs,
                started_ts=float(row_ts),
                ts=eff_now,
            )
    for _dk, rew_s, _mult in history_entries or ():
        matched, fac, hrs = parse_multi_production_win_text(rew_s)
        if matched:
            return note_multi_production_detected(
                ctx,
                source="transmitter",
                reward_text=rew_s,
                factor=fac,
                duration_hours=hrs,
                started_ts=eff_now,
                ts=eff_now,
            )
    return False


def _finalize_stacking_classification(
    ctx: BridgeContext,
    cur_state: Mapping[str, object],
    after_reading: Mapping[str, object],
    *,
    hub_pid: int,
    hub_coords: str,
    eff_now: float,
) -> dict[str, object]:
    raw_act = cur_state.get("active_detection")
    act_map = dict(raw_act) if isinstance(raw_act, Mapping) else {}
    det_id = str(act_map.get("detection_id") or f"passive:{int(eff_now)}")
    exp_factor_raw = act_map.get("factor")
    exp_factor = (
        int(exp_factor_raw)
        if isinstance(exp_factor_raw, int) and not isinstance(exp_factor_raw, bool) and exp_factor_raw >= 2
        else None
    )
    baseline = cur_state.get("baseline")
    if isinstance(baseline, Mapping):
        verdict = classify_stacking_reading(baseline, after_reading, expected_factor=exp_factor)
    else:
        bucket, row_fac = reading_active_bucket_and_factor(after_reading)
        no_timer_summary = "No active multi-production timer (prodLeft/eventLeft) found on internalEconomy."
        missing_base_summary = (
            "Outcome INCONCLUSIVE: multi-production active on Hub internalEconomy, "
            "but no pre-boost baseline reading was recorded before boost start."
        )
        verdict = {
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "bucket": bucket or act_map.get("bucket") or "normal",
            "factor": row_fac or exp_factor,
            "subcheck_q3": "unknown",
            "after_total": after_reading.get("total_production"),
            "after_per_hour": after_reading.get("production_per_hour"),
            "summary": no_timer_summary if bucket is None else missing_base_summary,
        }

    act_map["completed"] = True
    act_map["checked_ts"] = eff_now
    result_record: dict[str, object] = {
        **verdict,
        "detection_id": det_id,
        "source": str(act_map.get("source") or "eco_overview"),
        "reward_text": str(act_map.get("reward_text") or ""),
        "started_ts": act_map.get("started_ts"),
        "checked_ts": eff_now,
        "after_reading": dict(after_reading),
    }
    next_state = dict(cur_state)
    next_state["active_detection"] = act_map
    next_state["last_result"] = result_record
    _save_stacking_state(ctx, next_state, ts=eff_now)

    summary_msg = str(verdict.get("summary") or "Completed 1-minute stacking check.")
    outcome = str(verdict.get("outcome") or "inconclusive")
    decision = str(verdict.get("decision") or "INCONCLUSIVE")
    boost_day_set = bool(str(ctx.strategy_config.boost_day_start_utc or "").strip())
    quiet_inconclusive = outcome.strip().lower() == "inconclusive" and not boost_day_set
    sev = "info" if quiet_inconclusive else "warning"
    notif_status = "read" if quiet_inconclusive else "unread"
    if ctx.db is not None:
        ctx.db.record_action(
            ts=eff_now,
            source="auto",
            command="stacking_check",
            action={
                "priority": "P1",
                "kind": "STACKING_CHECK",
                "planet_id": hub_pid or None,
                "planet_coords": hub_coords,
                "target_name": f"Stacking Check ({outcome})",
                "reason": "1-minute post-detection internalEconomy verification",
            },
            executed=True,
            dry_run=False,
            message=summary_msg,
            details=result_record,
        )
        ctx.db.create_or_bump_notification(
            title=f"Boost Stacking Check: Outcome {outcome} ({decision})",
            message=summary_msg,
            help_prompt="Verdict from 1-minute Hub internalEconomy reading (Page 18 decision table).",
            severity=sev,
            status=notif_status,
            category="stacking_check",
            action_kind="STACKING_CHECK",
            planet_coords=hub_coords,
            target_name=f"Outcome {outcome}",
            dedupe_key=f"stacking_check:{det_id}",
            details={**result_record, "requires_action": False},
            ts=eff_now,
        )
    return result_record


def record_economy_stacking_observed(
    ctx: BridgeContext,
    reading: Mapping[str, object] | None,
    *,
    state: GameState | None = None,
    allow_complete: bool = True,
    ts: float | None = None,
) -> dict[str, object] | None:
    """Persist passive Hub baseline or detect/classify active multi-production from `internalEconomy`."""
    if ctx.db is None or not isinstance(reading, Mapping):
        return None
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    hub_pid, hub_coords = _resolve_hub_target(ctx, state)
    cur = _load_stacking_state(ctx)
    first_after_boot = not ctx.stacking_boot_reading_seen
    ctx.stacking_boot_reading_seen = True
    if first_after_boot:
        changed, next_state = apply_baseline_reading_to_state(cur, reading, hub_planet_id=(hub_pid or None), ts=eff_now)
        if changed:
            _save_stacking_state(ctx, next_state, ts=eff_now)
        return None
    bucket, row_fac = reading_active_bucket_and_factor(reading)
    if bucket is None:
        changed, next_state = apply_baseline_reading_to_state(cur, reading, hub_planet_id=(hub_pid or None), ts=eff_now)
        if changed:
            _save_stacking_state(ctx, next_state, ts=eff_now)
        return None

    changed, next_state = upsert_active_detection(
        cur,
        source="eco_overview",
        bucket=bucket,
        factor=row_fac,
        started_ts=eff_now,
        ts=eff_now,
    )
    if changed:
        _save_stacking_state(ctx, next_state, ts=eff_now)

    raw_act = next_state.get("active_detection")
    act_m = raw_act if isinstance(raw_act, Mapping) else {}
    started = coerce_optional_finite_float(act_m.get("started_ts")) or eff_now
    obs_pid = reading.get("planet_id")
    on_hub = (hub_pid <= 0) or (isinstance(obs_pid, int) and not isinstance(obs_pid, bool) and obs_pid == hub_pid)
    if (
        allow_complete
        and on_hub
        and not bool(act_m.get("completed", False))
        and (eff_now - started) >= MULTI_PROD_CHECK_DELAY_SECONDS
    ):
        return _finalize_stacking_classification(
            ctx, next_state, reading, hub_pid=hub_pid, hub_coords=hub_coords, eff_now=eff_now
        )
    return None


def observe_economy_html(
    ctx: BridgeContext,
    html: str,
    *,
    planet_id: int | None = None,
    state: GameState | None = None,
    ts: float | None = None,
) -> dict[str, object] | None:
    """Parse already-loaded `internalEconomy` HTML and update stacking baseline/verdict without extra views."""
    reading = parse_economy_stacking_reading(html, planet_id=planet_id)
    if reading is None:
        return None
    return record_economy_stacking_observed(ctx, reading, state=state, ts=ts)


def maybe_record_client_stacking_reading(
    ctx: BridgeContext,
    client: object,
    *,
    state: GameState | None = None,
    ts: float | None = None,
) -> dict[str, object] | None:
    """Consume `client.last_economy_stacking_reading` safely without `getattr`."""
    try:
        reading: object = client.last_economy_stacking_reading  # type: ignore[attr-defined]
    except AttributeError:
        return None
    if isinstance(reading, Mapping):
        return record_economy_stacking_observed(ctx, reading, state=state, ts=ts)
    return None


def sync_stacking_check_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient,
    state: GameState,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """When an active multi-production has aged >= 60s, read Hub `internalEconomy` once and classify."""
    if (
        ctx.db is None
        or ctx.rate_limit_remaining() > 0.0
        or has_active_hostile_attack(state)
        or is_planet_switch_hold_active(ctx)
    ):
        return False
    eff_now = round(safe_api_float(now_ts, time.time()) if now_ts is not None else time.time(), 3)
    cur = _load_stacking_state(ctx)
    if not is_stacking_check_due(cur, now_ts=eff_now):
        return False
    hub_pid, hub_coords = _resolve_hub_target(ctx, state)
    if hub_pid <= 0:
        return False

    raw_act_cur = cur.get("active_detection")
    act_upd = dict(raw_act_cur) if isinstance(raw_act_cur, Mapping) else {}
    act_src = str(act_upd.get("source") or "")
    started_ts = coerce_optional_finite_float(act_upd.get("started_ts")) or 0.0
    if is_boot_probation_active(ctx, now_ts=eff_now) and (
        act_src == "eco_overview" or started_ts < get_api_boot_ts(ctx)
    ):
        return False
    act_upd["attempts"] = coerce_int(act_upd.get("attempts"), 0) + 1
    act_upd["last_attempt_ts"] = eff_now
    cur_with_attempt = {**cur, "active_detection": act_upd}
    _save_stacking_state(ctx, cur_with_attempt, ts=eff_now)

    try:
        with page_purpose("stacking_check", rank=RANK_PAGE_KIND):
            if state.active_planet_id != hub_pid and ctx.live_executor is not None:
                html = str(
                    ctx.live_executor._navigate_and_select_planet(client, state, "internalEconomy", hub_pid) or ""
                )
            else:
                raw_html = call_with_optional_priority(client.navigate_menu, "internalEconomy", priority=priority)
                html = raw_html if isinstance(raw_html, str) else ""
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Stacking check Hub internalEconomy read failed", exc_info=True)
        return True

    reading = parse_economy_stacking_reading(html)
    if reading is None:
        return True
    if reading.get("planet_id") is None and hub_pid > 0:
        reading["planet_id"] = hub_pid
    _finalize_stacking_classification(
        ctx, cur_with_attempt, reading, hub_pid=hub_pid, hub_coords=hub_coords, eff_now=eff_now
    )
    return True


__all__ = [
    "maybe_detect_transmitter_multi_prod",
    "maybe_record_client_stacking_reading",
    "note_multi_production_detected",
    "observe_economy_html",
    "record_economy_stacking_observed",
    "sync_stacking_check_if_due",
]
