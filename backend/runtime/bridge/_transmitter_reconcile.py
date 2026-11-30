"""Idempotent Interdimensional Transmitter win-table reconciliation and failure cooldown persistence."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import time

from backend.core.coercion import coerce_int
from backend.core.model import homeworld_planet_id
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._transmitter_common import build_transmitter_status
from backend.runtime.bridge._transmitter_payloads import build_transmitter_failure_payload_from_norm

_RECONCILE_LOOKBACK_S: float = 36.0 * 3600.0
_RECONCILE_MATCH_WINDOW_S: float = 120.0


def _resolve_hw_target(ctx: BridgeContext) -> tuple[int | None, str]:
    st = ctx.last_state
    if st is None:
        return None, ""
    hw_pid = homeworld_planet_id(st)
    pl = next((p for p in st.planets if hw_pid is not None and p.planet_id == hw_pid), None) or st.active_planet()
    if pl is None and st.planets:
        pl = st.planets[0]
    if pl is None:
        return None, ""
    return (int(pl.planet_id) if pl.planet_id > 0 else None), str(pl.coords or "")


def _occurrence_keys(rows: Sequence[tuple[str, float, str, str, bool]]) -> list[str]:
    counts: Counter[tuple[str, str]] = Counter()
    keys: list[str] = []
    for ts_s, _row_ts, _dk, rew, _is_free in rows:
        pair = (ts_s, rew)
        counts[pair] += 1
        n = counts[pair]
        keys.append(f"{ts_s}|{rew}" if n == 1 else f"{ts_s}|{rew}#{n}")
    return keys


def _find_live_skip_indices(
    rows: Sequence[tuple[str, float, str, str, bool]],
    occ_keys: Sequence[str],
    seen_set: set[str],
    *,
    exclude_live_ts: float | None,
    exclude_live_reward: str,
    exclude_live_prizes: Sequence[str] | None = None,
    exclude_live_count: int = 1,
) -> set[int]:
    if exclude_live_ts is None or exclude_live_count <= 0:
        return set()
    target_cnt = max(1, int(exclude_live_count))
    cands: list[tuple[int, float, str]] = []
    for idx, (_ts_s, row_ts, _dk, rew, _free) in enumerate(rows):
        if occ_keys[idx] in seen_set:
            continue
        diff = abs(row_ts - exclude_live_ts)
        if diff <= _RECONCILE_MATCH_WINDOW_S:
            cands.append((idx, diff, rew.strip().lower()))
    if not cands:
        return set()
    tokens = [str(p).strip().lower() for p in (exclude_live_prizes or ()) if str(p or "").strip()]
    if not tokens and exclude_live_reward.strip():
        tokens = [exclude_live_reward.strip().lower()]
    picked: set[int] = set()
    for tok in tokens[:target_cnt]:
        best: tuple[tuple[int, int, float, int], int] | None = None
        for idx, diff, rew_low in cands:
            if idx in picked or not rew_low:
                continue
            if rew_low == tok:
                m_kind = 0
            elif tok in rew_low or rew_low in tok:
                m_kind = 1
            else:
                continue
            rank = (0 if diff <= 15.0 else 1, m_kind, diff, idx)
            if best is None or rank < best[0]:
                best = (rank, idx)
        if best is not None:
            picked.add(best[1])
    if len(picked) < target_cnt:
        for idx, _diff, _rew_low in sorted(cands, key=lambda c: (c[1], c[0])):
            if idx in picked:
                continue
            picked.add(idx)
            if len(picked) >= target_cnt:
                break
    return picked


def _match_existing_db_row(
    unmatched: list[tuple[float, str, list[int], Counter[str]]],
    *,
    row_ts: float,
    rew: str,
) -> bool:
    rew_low = rew.strip().lower()
    best_i = -1
    best_score: tuple[int, float] = (9, 999.0)
    best_tok: str | None = None
    for idx, (ah_ts, ah_msg, cap_box, prize_counts) in enumerate(unmatched):
        if cap_box[0] <= 0:
            continue
        diff = abs(ah_ts - row_ts)
        matched_tok: str | None = None
        if rew_low:
            if prize_counts.get(rew_low, 0) > 0:
                matched_tok = rew_low
            else:
                for p_tok, p_cnt in prize_counts.items():
                    if p_cnt > 0 and (p_tok in rew_low or rew_low in p_tok):
                        matched_tok = p_tok
                        break
                if matched_tok is None and not prize_counts and rew_low in ah_msg.lower():
                    matched_tok = ""
        rew_hit = matched_tok is not None
        max_w = 180.0 if rew_hit else _RECONCILE_MATCH_WINDOW_S
        if diff <= max_w:
            cand = (0 if rew_hit else 1, diff)
            if cand < best_score:
                best_score = cand
                best_i = idx
                best_tok = matched_tok
    if best_i >= 0:
        unmatched[best_i][2][0] -= 1
        if best_tok:
            unmatched[best_i][3][best_tok] = max(0, unmatched[best_i][3][best_tok] - 1)
        return True
    return False


def _load_db_bursts(
    db: object,
    *,
    min_ts: float,
    max_ts: float,
) -> list[tuple[float, str, str, int, tuple[str, ...]]]:
    try:
        fn = db.get_executed_transmitter_bursts_in_window  # type: ignore[attr-defined]
    except AttributeError:
        rows = db.get_executed_transmitter_actions_in_window(since_ts=min_ts - 180.0, until_ts=max_ts + 180.0)  # type: ignore[attr-defined]
        return [(ah_ts, ah_msg, ah_key, 1, ()) for ah_ts, ah_msg, ah_key in rows]
    return list(fn(since_ts=min_ts - 180.0, until_ts=max_ts + 180.0))


def reconcile_transmitter_history_rows(
    ctx: BridgeContext,
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None,
    *,
    exclude_live_ts: float | None = None,
    exclude_live_reward: str = "",
    exclude_live_prizes: Sequence[str] | None = None,
    exclude_live_count: int = 1,
    now_ts: float | None = None,
) -> tuple[int, list[float]]:
    """Persist missing win-table rows idempotently as an occurrence multiset per `(server_ts_str, reward)`."""
    if ctx.db is None or not history_rows:
        return 0, []
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    recent = sorted(
        (r for r in history_rows if (eff_now - _RECONCILE_LOOKBACK_S) <= float(r[1]) <= (eff_now + 300.0)),
        key=lambda r: float(r[1]),
    )
    if not recent:
        return 0, []
    raw_keys = ctx.db.load_meta_json("transmitter_reconciled_keys")
    seen_keys: list[str] = [str(k) for k in raw_keys if k] if isinstance(raw_keys, list) else []
    seen_set = set(seen_keys)
    min_ts, max_ts = float(recent[0][1]), float(recent[-1][1])
    db_bursts = _load_db_bursts(ctx.db, min_ts=min_ts, max_ts=max_ts)
    for _ah_ts, _ah_msg, ah_key, _cnt, _prizes in db_bursts:
        if ah_key:
            seen_set.add(ah_key)
    unmatched: list[tuple[float, str, list[int], Counter[str]]] = [
        (ah_ts, ah_msg, [max(1, int(cnt))], Counter(p.strip().lower() for p in prizes if p.strip()))
        for ah_ts, ah_msg, ah_key, cnt, prizes in db_bursts
        if not ah_key
    ]
    occ_keys = _occurrence_keys(recent)
    live_skip_indices = _find_live_skip_indices(
        recent,
        occ_keys,
        seen_set,
        exclude_live_ts=exclude_live_ts,
        exclude_live_reward=exclude_live_reward,
        exclude_live_prizes=exclude_live_prizes,
        exclude_live_count=exclude_live_count,
    )
    hw_pid, hw_coords = _resolve_hw_target(ctx)
    added, keys_changed = 0, False
    added_free_timestamps: list[float] = []
    for idx, (ts_s, row_ts, _dk, rew, is_free) in enumerate(recent):
        key = occ_keys[idx]
        if key in seen_set:
            continue
        if idx in live_skip_indices or _match_existing_db_row(unmatched, row_ts=row_ts, rew=rew):
            seen_set.add(key)
            seen_keys.append(key)
            keys_changed = True
            continue
        ctx.db.record_action(
            ts=row_ts,
            source="reconcile",
            command="activate_transmitter",
            action={
                "priority": "P1",
                "kind": "ACTIVATE_TRANSMITTER",
                "planet_id": hw_pid,
                "planet_coords": hw_coords,
                "target_name": "Interdimensional Transmitter",
                "reason": "Reconciled from Interdimensional Transmitter win history",
            },
            executed=True,
            dry_run=False,
            message=f"Reconciled Interdimensional Transmitter spin on Homeworld [{hw_coords}] — Won: {rew}.",
            details={
                "reconciled": True,
                "transmitter_reconcile_key": key,
                "server_ts_cet": ts_s,
                "free_activation": bool(is_free),
            },
        )
        seen_set.add(key)
        seen_keys.append(key)
        keys_changed = True
        added += 1
        if is_free:
            added_free_timestamps.append(float(row_ts))
    if keys_changed:
        ctx.db.save_meta_json("transmitter_reconciled_keys", seen_keys[-200:], ts=eff_now)
    return added, added_free_timestamps


def persist_transmitter_failure(
    ctx: BridgeContext,
    *,
    reason: str,
    get_status_fn: Callable[..., dict[str, object]],
    ts: float | None = None,
) -> dict[str, object]:
    """Record a failed transmitter activation, set 30m/next-UTC-day cooldown, and notify once at >=2 failures."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    cur_norm = get_status_fn(ctx, now_ts=eff_now)
    eff_now, payload, fail_cnt, utc_day, cooldown_until, notify = build_transmitter_failure_payload_from_norm(
        cur_norm, ts=eff_now
    )
    if ctx.db is not None:
        ctx.db.save_meta_json("transmitter_state", payload, ts=eff_now)
        if notify:
            _, hw_coords = _resolve_hw_target(ctx)
            clean_reason = str(reason or "Interdimensional Transmitter spin could not be confirmed.").strip()[:240]
            ctx.db.create_or_bump_notification(
                title="Interdimensional Transmitter spins paused after 2 consecutive failures",
                message=(
                    f"{clean_reason} Paused automatic spins until next UTC day ({utc_day} 24:00 UTC) "
                    f"after {coerce_int(fail_cnt, 2)} failures in a row."
                ),
                help_prompt=("Check internalTransmitter in Chrome (:9222) and resume/re-enable once verified."),
                severity="warning",
                category="action_aborted",
                action_kind="ACTIVATE_TRANSMITTER",
                planet_coords=hw_coords,
                target_name="Interdimensional Transmitter",
                dedupe_key=f"transmitter_fail_day:{utc_day}",
                details={
                    "consecutive_failures": fail_cnt,
                    "cooldown_until_ts": cooldown_until,
                    "utc_day": utc_day,
                    "reason": clean_reason,
                },
                ts=eff_now,
            )
        return dict(get_status_fn(ctx, now_ts=eff_now))
    ctx.transmitter_state_mem.clear()
    ctx.transmitter_state_mem.update(payload)
    return build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now)


def extract_transmitter_postprocess_kwargs(
    tm_map: Mapping[str, object] | None,
) -> tuple[int | None, str, dict[str, object]]:
    """Extract normalized `(free_rem, reward_text, common_kwargs)` from `executor.last_transmitter_info`."""
    g = tm_map.get if tm_map is not None else lambda _k, d=None: d
    free_rem = safe_api_int(g("free_spins"), 0) if g("free_spins") is not None else None
    raw_sd, raw_ym, raw_exp, raw_psrc, raw_pool = (
        g("login_streak_day"),
        g("yield_multiplier"),
        g("expiry_ts"),
        g("untracked_gift_pool_src_id"),
        g("untracked_gift_pool_spins"),
    )
    common_kw: dict[str, object] = {
        "daily_bonus_checked": bool(g("daily_bonus_checked", True)),
        "daily_bonus_collected": bool(g("daily_bonus_collected", False)),
        "daily_bonus_available": False,
        "login_streak_day": (
            int(raw_sd) if isinstance(raw_sd, int) and not isinstance(raw_sd, bool) and raw_sd > 0 else None
        ),
        "yield_multiplier": (
            int(raw_ym) if isinstance(raw_ym, int) and not isinstance(raw_ym, bool) and raw_ym >= 1 else None
        ),
        "expiry_ts": float(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None,
        "untracked_jump_added": safe_api_int(g("untracked_jump_added"), 0),
        "untracked_gift_pool_spins": safe_api_int(raw_pool, 0) if raw_pool is not None else None,
        "untracked_gift_pool_src_id": (
            int(raw_psrc) if isinstance(raw_psrc, int) and not isinstance(raw_psrc, bool) and raw_psrc > 0 else None
        ),
        "gift_pool_note": str(g("gift_pool_note") or "")
        if (tm_map is not None and "gift_pool_note" in tm_map)
        else None,
        "latest_reward_day": str(g("latest_reward_day") or ""),
        "activation_count": max(0, safe_api_int(g("activation_count"), 1))
        if (tm_map and "activation_count" in tm_map)
        else 1,
        "history_entries": g("history_entries") if isinstance(g("history_entries"), (list, tuple)) else None,
        "history_rows": g("history_rows") if isinstance(g("history_rows"), (list, tuple)) else None,
        "prizes": [str(p) for p in raw_pz if str(p or "").strip()]
        if isinstance((raw_pz := g("prizes")), (list, tuple))
        else None,
    }
    return free_rem, str(g("latest_reward") or ""), common_kw


__all__ = [
    "extract_transmitter_postprocess_kwargs",
    "persist_transmitter_failure",
    "reconcile_transmitter_history_rows",
]
