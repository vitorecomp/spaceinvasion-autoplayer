"""P0 escape execution scopes and post-crash reconciliation on bridge DB hydration."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import contextlib
from dataclasses import replace
import re

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_fast import is_p0_escape_action, p0_escape_fast_scope
from backend.core.model import GameState
from backend.core.standing_save import parse_escape_ships_note
from backend.runtime._p0_deferred_state import (
    defer_or_flush_runtime_persist as defer_or_flush_runtime_persist,
)
from backend.runtime._p0_deferred_state import (
    flush_p0_deferred_if_eager as flush_p0_deferred_if_eager,
)
from backend.runtime._p0_deferred_state import (
    flush_p0_deferred_outside_worker as flush_p0_deferred_outside_worker,
)
from backend.runtime._p0_deferred_state import (
    flush_p0_deferred_persist as flush_p0_deferred_persist,
)
from backend.runtime._p0_deferred_state import (
    is_in_p0_persist_worker as is_in_p0_persist_worker,
)
from backend.runtime._p0_deferred_state import (
    is_p0_defer_db_persist_active as is_p0_defer_db_persist_active,
)
from backend.runtime._p0_deferred_state import (
    kick_p0_deferred_persist as kick_p0_deferred_persist,
)
from backend.runtime._p0_deferred_state import (
    p0_defer_db_persist_scope as p0_defer_db_persist_scope,
)
from backend.runtime._p0_deferred_state import (
    p0_deferred_persist_dispatch_scope as p0_deferred_persist_dispatch_scope,
)
from backend.runtime._p0_deferred_state import (
    persist_runtime_or_defer as persist_runtime_or_defer,
)
from backend.runtime._p0_deferred_state import (
    queue_p0_deferred_persist as queue_p0_deferred_persist,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_recall_io import ESCAPE_RECALL_LEDGER_META_KEY
from backend.runtime.bridge._gate_hygiene import has_post_gate_deferred_syncs
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._hostile_unseen_ttl import has_persisted_hostile_lifecycle_state

_SHIP_ITEM_RE = re.compile(r"\b(\d[\d,\.]*)\s*x\s*(s\d+)\b", re.IGNORECASE)


@contextlib.contextmanager
def p0_escape_exec_fast_scope(ctx: BridgeContext, action: object, *, dry_run: bool) -> Iterator[None]:
    """Activate P0 escape fast-path and deferred DB persist scopes together when live."""
    p0_fast = (not dry_run) and is_p0_escape_action(action)
    is_warm = bool(
        p0_fast
        and ctx.last_snapshot_at > 0.0
        and not ctx.bot_control.get("captcha_blocked")
        and not ctx.bot_control.get("login_blocked")
    )
    with p0_escape_fast_scope(p0_fast, warm_session=is_warm), p0_defer_db_persist_scope(p0_fast and ctx.db is not None):
        yield


def _parse_escape_action_ships(row: Mapping[str, object]) -> dict[str, int]:
    for field_name in ("reason", "message"):
        parsed = parse_escape_ships_note(row.get(field_name))
        if parsed:
            return parsed
    msg_s = str(row.get("message") or "")
    out: dict[str, int] = {}
    for raw_cnt, raw_key in _SHIP_ITEM_RE.findall(msg_s):
        cnt = coerce_int(raw_cnt.replace(".", "").replace(",", ""), 0)
        sk = raw_key.strip().lower()
        if cnt > 0 and sk:
            out[sk] = out.get(sk, 0) + cnt
    return out


def _deduct_escape_ships_from_state(
    state: GameState,
    *,
    planet_id: int | None,
    planet_coords: str,
    ships_sent: Mapping[str, int],
) -> tuple[GameState, bool]:
    norm_c = normalize_coords(planet_coords)
    planets = list(state.planets)
    for idx, planet in enumerate(planets):
        if (planet_id and planet.planet_id == planet_id) or (norm_c and normalize_coords(planet.coords) == norm_c):
            cur = {str(k).strip().lower(): max(0, coerce_int(v, 0)) for k, v in (planet.ships or {}).items()}
            if not all(cur.get(sk, 0) >= cnt for sk, cnt in ships_sent.items() if cnt > 0):
                return state, False
            for sk, cnt in ships_sent.items():
                if cnt > 0:
                    rem = max(0, cur.get(sk, 0) - cnt)
                    if rem > 0:
                        cur[sk] = rem
                    else:
                        cur.pop(sk, None)
            planets[idx] = replace(planet, ships=cur)
            return replace(state, planets=tuple(planets)), True
    return state, False


def _find_ledger_ships(
    ledger_raw: object,
    *,
    pid: int | None,
    coords: str,
    min_ts: float,
    row_ts: float | None = None,
) -> dict[str, int]:
    if not isinstance(ledger_raw, Mapping):
        return {}
    entries = ledger_raw.get("entries")
    if isinstance(entries, Mapping):
        iter_entries = list(entries.values())
    elif isinstance(entries, Sequence) and not isinstance(entries, (str, bytes, bytearray)):
        iter_entries = list(entries)
    else:
        return {}
    norm_c = normalize_coords(coords)
    best_ships: dict[str, int] = {}
    best_score: float | None = None
    for ent in iter_entries:
        if not isinstance(ent, Mapping):
            continue
        ent_pid = coerce_int(ent.get("planet_id"), 0)
        ent_c = normalize_coords(str(ent.get("origin_coords") or ""))
        launched_ts = coerce_finite_float(ent.get("launched_ts"), 0.0)
        if launched_ts < min_ts:
            continue
        if (pid and ent_pid == pid) or (norm_c and ent_c == norm_c):
            raw_ships = ent.get("ships")
            if isinstance(raw_ships, Mapping):
                parsed = {
                    str(k).strip().lower(): max(0, coerce_int(v, 0))
                    for k, v in raw_ships.items()
                    if coerce_int(v, 0) > 0
                }
                if parsed:
                    score = abs(launched_ts - row_ts) if row_ts is not None else -launched_ts
                    if best_score is None or score < best_score:
                        best_score = score
                        best_ships = parsed
    return best_ships


def reconcile_post_crash_escape_actions(
    ctx: BridgeContext,
    persisted_gs: GameState | None,
    rt_map: Mapping[str, object],
) -> tuple[GameState | None, bool]:
    """Reconcile synchronously committed `action_history` escapes after a pre-snapshot crash."""
    db = ctx.db
    if db is None:
        return persisted_gs, False
    snap_wall = coerce_finite_float(rt_map.get("snapshot_at_wall"), 0.0)
    gs_ts = coerce_finite_float(persisted_gs.timestamp, 0.0) if persisted_gs is not None else 0.0
    eff_snap_ts = max(snap_wall, gs_ts)
    try:
        latest_raw: object = db.load_meta_json("latest_game_state")
    except (AttributeError,) + BRIDGE_RUNTIME_ERRORS:
        latest_raw = None
    hwm_raw: object = latest_raw.get("escape_snapshot_hwm") if isinstance(latest_raw, Mapping) else None
    hwm_action_id = coerce_int(hwm_raw.get("action_id"), 0) if isinstance(hwm_raw, Mapping) else 0
    hwm_ts = coerce_finite_float(hwm_raw.get("ts"), 0.0) if isinstance(hwm_raw, Mapping) else 0.0
    query_since = max(0.0, min(eff_snap_ts, hwm_ts) - 5.0) if hwm_ts > 0.0 else max(0.0, eff_snap_ts - 5.0)
    try:
        esc_rows = db.get_executed_escape_actions(since_ts=query_since, limit=5)
    except (AttributeError,) + BRIDGE_RUNTIME_ERRORS:
        return persisted_gs, False
    if not esc_rows:
        return persisted_gs, False

    reconciled_state, needs_invalidate = persisted_gs, False
    try:
        ledger_raw: object = db.load_meta_json(ESCAPE_RECALL_LEDGER_META_KEY)
    except (AttributeError,) + BRIDGE_RUNTIME_ERRORS:
        ledger_raw = None
    for row in reversed(esc_rows):
        row_id = coerce_int(row.get("id"), 0)
        row_ts = coerce_finite_float(row.get("ts"), 0.0)
        if hwm_action_id > 0 and row_id > 0:
            if row_id <= hwm_action_id:
                continue
            needs_invalidate = True
        else:
            if row_ts < eff_snap_ts - 0.001:
                continue
            if row_ts > eff_snap_ts + 0.001:
                needs_invalidate = True
        if reconciled_state is not None:
            raw_pid = row.get("planet_id")
            pid = coerce_int(raw_pid, 0) or None
            coords = str(row.get("planet_coords") or "")
            min_ts = (min(eff_snap_ts, row_ts) - 5.0) if row_ts > 0.0 else (eff_snap_ts - 5.0)
            ships_sent = _find_ledger_ships(
                ledger_raw,
                pid=pid,
                coords=coords,
                min_ts=min_ts,
                row_ts=row_ts if row_ts > 0.0 else None,
            )
            if not ships_sent:
                ships_sent = _parse_escape_action_ships(row)
            if ships_sent:
                reconciled_state, deducted = _deduct_escape_ships_from_state(
                    reconciled_state, planet_id=pid, planet_coords=coords, ships_sent=ships_sent
                )
                if deducted:
                    needs_invalidate = True
    return reconciled_state, needs_invalidate


def reconcile_post_crash_hydrate(
    ctx: BridgeContext,
    persisted_gs: GameState | None,
    rt_map: Mapping[str, object],
) -> tuple[GameState | None, Mapping[str, object]]:
    """Reconcile post-crash escapes on DB hydrate and invalidate stale snapshot cache markers."""
    reconciled_gs, crash_reconciled = reconcile_post_crash_escape_actions(ctx, persisted_gs, rt_map)
    if not crash_reconciled:
        return reconciled_gs, rt_map
    ctx.last_snapshot_at, ctx.last_home_fetched, ctx.last_home_at = -1e9, False, None
    eff_rt_map = {**rt_map, "snapshot_at_wall": 0.0} if rt_map else rt_map
    return reconciled_gs, eff_rt_map


def should_persist_on_bridge_close(ctx: BridgeContext) -> bool:
    """Return True when in-memory bridge state has unsaved telemetry/flags to flush at shutdown."""
    return ctx.db is not None and (
        ctx.page_limiter.total_views() > 0
        or ctx.last_state is not None
        or ctx.last_snapshot_at > 0.0
        or has_post_gate_deferred_syncs(ctx)
        or has_persisted_hostile_lifecycle_state(ctx)
    )


__all__ = [
    "defer_or_flush_runtime_persist",
    "flush_p0_deferred_if_eager",
    "flush_p0_deferred_outside_worker",
    "flush_p0_deferred_persist",
    "is_in_p0_persist_worker",
    "is_p0_defer_db_persist_active",
    "kick_p0_deferred_persist",
    "p0_defer_db_persist_scope",
    "p0_deferred_persist_dispatch_scope",
    "p0_escape_exec_fast_scope",
    "persist_runtime_or_defer",
    "queue_p0_deferred_persist",
    "reconcile_post_crash_escape_actions",
    "reconcile_post_crash_hydrate",
    "should_persist_on_bridge_close",
]
