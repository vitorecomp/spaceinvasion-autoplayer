"""Per-universe database stamp and fail-fast cross-universe write/automation guard."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import logging
import math
import time
import weakref

from backend.core.env import get_env
from backend.core.instances import detect_expected_universe_conflict, resolve_db_name_from_dsn
from backend.core.model import GameState
from backend.core.notifications import notification_requires_action
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    bounded_api_str,
    get_entered_portal_universe,
    safe_api_float,
    safe_api_int,
)
from backend.session.auth import AntiBotChallengeError

_LOGGER = logging.getLogger(__name__)

UNIVERSE_STAMP_META_KEY: str = "db_universe_stamp"
UNIVERSE_MISMATCH_CATEGORY: str = "universe_mismatch"
UNIVERSE_MISMATCH_DEDUPE_KEY: str = "universe:mismatch"
UNIVERSE_MISMATCH_NOTIFICATION_CODE: str = "NTF-UNIV"


class UniverseMismatchError(AntiBotChallengeError):
    """Raised when the live browser universe differs from the active database's stamped universe."""

    def __init__(self, message: str, *, db_universe_id: int, browser_universe_id: int) -> None:
        super().__init__(message)
        self.db_universe_id = int(db_universe_id)
        self.browser_universe_id = int(browser_universe_id)


@dataclass
class _UniverseGuardRuntime:
    """In-memory per-bridge universe stamp mirror and latch state (zero DB writes on mismatch)."""

    stamp: dict[str, object] | None = None
    mismatch: dict[str, object] | None = None


_GUARD_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, _UniverseGuardRuntime] = weakref.WeakKeyDictionary()


def _guard_state(ctx: BridgeContext) -> _UniverseGuardRuntime | None:
    if not isinstance(ctx, BridgeContext):
        return None
    rt = _GUARD_BY_CTX.get(ctx)
    if rt is None:
        rt = _UniverseGuardRuntime()
        _GUARD_BY_CTX[ctx] = rt
    return rt


def format_universe_mismatch_message(
    db_universe_id: int,
    browser_universe_id: int,
    *,
    db_universe_name: str = "",
) -> str:
    """Build the operator-facing mismatch alert naming both universes and the `.env` fix."""
    db_uid = int(db_universe_id)
    browser_uid = int(browser_universe_id)
    if db_uid <= 0 and db_universe_name:
        return (
            f"This instance expects universe {db_universe_name!r}; the browser is logged in to universe "
            f"{browser_uid}. Open the target universe in Chrome or fix `SPACEINVASION_UNIVERSE` and restart."
        )
    return (
        f"This database belongs to universe {db_uid}; the browser is logged in to universe {browser_uid}. "
        f"Set `SPACEINVASION_DB_NAME=spaceinvasion_u{browser_uid}` in `.env` and restart."
    )


def _normalize_stamp(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    uid = safe_api_int(raw.get("universe_id"), 0)
    if uid <= 0:
        return None
    name = bounded_api_str(raw.get("universe_name") or "", default="").strip()[:64]
    stamped_ts = safe_api_float(raw.get("stamped_ts"), 0.0)
    source = bounded_api_str(raw.get("source") or "live", default="live").strip()[:32] or "live"
    out: dict[str, object] = {
        "universe_id": uid,
        "universe_name": name,
        "stamped_ts": round(stamped_ts, 3) if math.isfinite(stamped_ts) and stamped_ts > 0.0 else 0.0,
        "source": source,
    }
    adopted_ts = safe_api_float(raw.get("adopted_from_ts"), 0.0)
    if math.isfinite(adopted_ts) and adopted_ts > 0.0:
        out["adopted_from_ts"] = round(adopted_ts, 3)
    return out


def _resolve_live_universe_name() -> str:
    return bounded_api_str(get_env("SPACEINVASION_UNIVERSE", ""), default="").strip()[:64]


def get_universe_stamp(ctx: BridgeContext) -> dict[str, object] | None:
    """Return a shallow copy of the database universe stamp cached on `ctx`, or `None`."""
    rt = _guard_state(ctx)
    return dict(rt.stamp) if (rt is not None and rt.stamp is not None) else None


def get_universe_mismatch(ctx: BridgeContext) -> dict[str, object] | None:
    """Return a shallow copy of the active universe-mismatch latch state on `ctx`, or `None`."""
    rt = _guard_state(ctx)
    return dict(rt.mismatch) if (rt is not None and rt.mismatch is not None) else None


def is_universe_mismatch_blocked(ctx: BridgeContext) -> bool:
    """Return True when the fail-fast universe guard has paused automation for `ctx`."""
    rt = _guard_state(ctx)
    return bool(rt is not None and rt.mismatch is not None)


def load_or_adopt_universe_stamp(
    ctx: BridgeContext,
    db: RuntimeDatabaseGateway | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Load `meta['db_universe_stamp']`, or adopt it from the newest snapshot row of an existing DB."""
    rt = _guard_state(ctx)
    eff_db = db if db is not None else ctx.db
    if eff_db is None:
        return dict(rt.stamp) if (rt is not None and rt.stamp is not None) else None
    try:
        stored = _normalize_stamp(eff_db.load_meta_json(UNIVERSE_STAMP_META_KEY))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to load db_universe_stamp from meta", exc_info=True)
        stored = None
    if stored is not None:
        if rt is not None:
            rt.stamp = dict(stored)
        return dict(stored)

    try:
        inferred = eff_db.get_newest_snapshot_universe()
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to infer universe_id from existing snapshots", exc_info=True)
        inferred = None
    if inferred is None:
        return None
    uid, snap_ts = inferred
    if uid <= 0:
        return None
    eff_now = round(float(now_ts) if (now_ts is not None and math.isfinite(now_ts)) else time.time(), 3)
    adopted: dict[str, object] = {
        "universe_id": int(uid),
        "universe_name": "",
        "stamped_ts": eff_now,
        "adopted_from_ts": round(float(snap_ts), 3) if math.isfinite(snap_ts) and snap_ts > 0.0 else 0.0,
        "source": "adopted",
    }
    try:
        eff_db.save_meta_json(UNIVERSE_STAMP_META_KEY, adopted, ts=eff_now)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist adopted db_universe_stamp", exc_info=True)
    if rt is not None:
        rt.stamp = dict(adopted)
    return dict(adopted)


def _latch_mismatch_gate(
    ctx: BridgeContext,
    rt: _UniverseGuardRuntime,
    *,
    db_universe_id: int,
    browser_universe_id: int,
    db_universe_name: str,
    now_ts: float,
) -> UniverseMismatchError:
    msg = format_universe_mismatch_message(db_universe_id, browser_universe_id, db_universe_name=db_universe_name)
    first_trip = rt.mismatch is None
    if first_trip:
        rt.mismatch = {
            "db_universe_id": int(db_universe_id),
            "browser_universe_id": int(browser_universe_id),
            "db_universe_name": db_universe_name,
            "message": msg,
            "detected_ts": round(now_ts, 3),
        }
    else:
        assert rt.mismatch is not None
        msg = str(rt.mismatch.get("message") or msg)
    ctx.bot_control["paused"] = True
    ctx.bot_control["captcha_blocked"] = True
    ctx.bot_control["captcha_message"] = msg
    ctx.bot_control["universe_mismatch_blocked"] = True
    ctx.sweep_wake_event.set()
    ctx.invalidate_dashboard_cache()
    if first_trip:
        _LOGGER.error("[UNIVERSE GUARD] %s", msg)
    from backend.runtime.bridge.operator_alerts import evaluate_operator_alerts

    evaluate_operator_alerts(ctx)
    return UniverseMismatchError(msg, db_universe_id=db_universe_id, browser_universe_id=browser_universe_id)


def verify_or_stamp_live_universe(
    ctx: BridgeContext,
    state: GameState,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Verify `state.universe_id` against the DB stamp, stamping fresh DBs or tripping the guard.

    Never writes to `ctx.db` when a universe mismatch is detected.
    """
    rt = _guard_state(ctx)
    if rt is None:
        return None
    eff_now = round(float(now_ts) if (now_ts is not None and math.isfinite(now_ts)) else time.time(), 3)
    if rt.mismatch is not None:
        db_uid = safe_api_int(rt.mismatch.get("db_universe_id"), 0)
        br_uid = safe_api_int(rt.mismatch.get("browser_universe_id"), 0)
        raise _latch_mismatch_gate(
            ctx,
            rt,
            db_universe_id=db_uid,
            browser_universe_id=br_uid,
            db_universe_name=str(rt.mismatch.get("db_universe_name") or ""),
            now_ts=eff_now,
        )

    live_uid = safe_api_int(state.universe_id, 0)
    if live_uid <= 0:
        return dict(rt.stamp) if rt.stamp is not None else None

    stamp = rt.stamp
    if stamp is None and ctx.db is not None:
        stamp = load_or_adopt_universe_stamp(ctx, ctx.db, now_ts=eff_now)

    if stamp is None:
        portal_uid, portal_label = get_entered_portal_universe(ctx.debug_host, ctx.debug_port)
        db_name_hint = resolve_db_name_from_dsn(ctx.resolved_postgres_url) or (
            resolve_db_name_from_dsn(ctx.db.display_target) if ctx.db is not None else ""
        )
        conflict = detect_expected_universe_conflict(
            live_uid=live_uid,
            portal_uid=portal_uid,
            portal_label=portal_label,
            db_name=db_name_hint,
        )
        if conflict is not None:
            exp_uid, exp_label, _ = conflict
            raise _latch_mismatch_gate(
                ctx,
                rt,
                db_universe_id=exp_uid,
                browser_universe_id=live_uid,
                db_universe_name=exp_label,
                now_ts=eff_now,
            )
        new_stamp: dict[str, object] = {
            "universe_id": int(live_uid),
            "universe_name": _resolve_live_universe_name(),
            "stamped_ts": eff_now,
            "source": "live",
        }
        if ctx.db is not None:
            try:
                ctx.db.save_meta_json(UNIVERSE_STAMP_META_KEY, new_stamp, ts=eff_now)
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.warning("Failed to persist live db_universe_stamp", exc_info=True)
        rt.stamp = dict(new_stamp)
        return dict(new_stamp)

    stamp_uid = safe_api_int(stamp.get("universe_id"), 0)
    if stamp_uid > 0 and stamp_uid != live_uid:
        raise _latch_mismatch_gate(
            ctx,
            rt,
            db_universe_id=stamp_uid,
            browser_universe_id=live_uid,
            db_universe_name=str(stamp.get("universe_name") or ""),
            now_ts=eff_now,
        )
    return dict(stamp)


def raise_if_automation_blocked(ctx: BridgeContext) -> None:
    """Raise `UniverseMismatchError` or `AntiBotChallengeError` when automation is gated."""
    rt = _guard_state(ctx)
    if rt is not None and rt.mismatch is not None:
        db_uid = safe_api_int(rt.mismatch.get("db_universe_id"), 0)
        br_uid = safe_api_int(rt.mismatch.get("browser_universe_id"), 0)
        msg = str(rt.mismatch.get("message") or format_universe_mismatch_message(db_uid, br_uid))
        raise UniverseMismatchError(msg, db_universe_id=db_uid, browser_universe_id=br_uid)
    if ctx.bot_control.get("captcha_blocked"):
        raise AntiBotChallengeError(
            str(ctx.bot_control.get("captcha_message") or "Paused for CAPTCHA — confirm solved in UI to resume.")
        )


def build_universe_mismatch_notification(ctx: BridgeContext) -> dict[str, object] | None:
    """Build the persistent, in-memory unread Operator Console alert for a universe mismatch."""
    mismatch = get_universe_mismatch(ctx)
    if mismatch is None:
        return None
    db_uid = safe_api_int(mismatch.get("db_universe_id"), 0)
    br_uid = safe_api_int(mismatch.get("browser_universe_id"), 0)
    msg = str(mismatch.get("message") or format_universe_mismatch_message(db_uid, br_uid))
    detected_ts = safe_api_float(mismatch.get("detected_ts"), 0.0)
    details: dict[str, object] = {
        "db_universe_id": db_uid,
        "browser_universe_id": br_uid,
        "restart_required": True,
    }
    return {
        "id": 0,
        "notification_code": UNIVERSE_MISMATCH_NOTIFICATION_CODE,
        "created_ts": detected_ts,
        "updated_ts": detected_ts,
        "severity": "error",
        "category": UNIVERSE_MISMATCH_CATEGORY,
        "title": "Database Universe Mismatch",
        "message": msg,
        "help_prompt": (
            "Automation is paused with zero browser actions and zero game-data writes to protect this database. "
            f"Set SPACEINVASION_DB_NAME=spaceinvasion_u{br_uid} in .env and restart the stack."
        ),
        "action_kind": "UNIVERSE_GUARD",
        "planet_coords": "",
        "target_name": f"Universe {br_uid}",
        "dedupe_key": UNIVERSE_MISMATCH_DEDUPE_KEY,
        "occurrence_count": 1,
        "status": "unread",
        "acknowledged_ts": None,
        "details": details,
        "requires_action": notification_requires_action(UNIVERSE_MISMATCH_CATEGORY, details),
    }


def merge_universe_mismatch_notifications(
    ctx: BridgeContext,
    items: Sequence[Mapping[str, object]],
    unread_count: int,
    *,
    status: str = "active",
    limit: int = 50,
) -> tuple[list[dict[str, object]], int]:
    """Prepend the persistent universe-mismatch alert when active (without writing to the DB)."""
    out_items = [dict(row) for row in items if isinstance(row, Mapping)]
    alert = build_universe_mismatch_notification(ctx)
    if alert is None:
        return out_items, int(unread_count)
    norm_status = str(status or "active").strip().lower()
    if norm_status in ("", "all", "active", "unread"):
        out_items = [alert, *out_items][: max(1, int(limit))]
    return out_items, int(unread_count) + 1


__all__ = [
    "UNIVERSE_MISMATCH_CATEGORY",
    "UNIVERSE_MISMATCH_DEDUPE_KEY",
    "UNIVERSE_MISMATCH_NOTIFICATION_CODE",
    "UNIVERSE_STAMP_META_KEY",
    "UniverseMismatchError",
    "build_universe_mismatch_notification",
    "format_universe_mismatch_message",
    "get_universe_mismatch",
    "get_universe_stamp",
    "is_universe_mismatch_blocked",
    "load_or_adopt_universe_stamp",
    "merge_universe_mismatch_notifications",
    "raise_if_automation_blocked",
    "verify_or_stamp_live_universe",
]
