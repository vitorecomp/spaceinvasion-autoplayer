"""Runtime lock state and critical/warning notifications for `x5`/`x10` IDT activations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import time

from backend.core.model import PlannedAction, homeworld_planet_id
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int, sanitize_json_dict

TRANSMITTER_MULTI_LOCK_META_KEY: str = "transmitter_multi_lock"


def _hw_coords(ctx: BridgeContext) -> str:
    st = ctx.last_state
    if st is None:
        return ""
    hw_pid = homeworld_planet_id(st)
    pl = next((p for p in st.planets if hw_pid is not None and p.planet_id == hw_pid), None) or st.active_planet()
    if pl is None and st.planets:
        pl = st.planets[0]
    return str(pl.coords or "") if pl is not None else ""


def load_transmitter_multi_lock(ctx: BridgeContext) -> dict[str, object]:
    """Load persisted 5/10 Urplasma-change lock state from DB `meta` or memory mirror."""
    raw: object = (
        ctx.db.load_meta_json(TRANSMITTER_MULTI_LOCK_META_KEY) if ctx.db is not None else ctx.transmitter_multi_lock_mem
    )
    if not isinstance(raw, Mapping):
        return {
            "locked": False,
            "locked_ts": 0.0,
            "reason": "",
            "urplasma_before": None,
            "urplasma_after": None,
            "play_count": None,
        }
    return {
        "locked": bool(raw.get("locked", False)),
        "locked_ts": safe_api_float(raw.get("locked_ts"), 0.0),
        "reason": str(raw.get("reason") or "")[:240],
        "urplasma_before": raw.get("urplasma_before"),
        "urplasma_after": raw.get("urplasma_after"),
        "play_count": raw.get("play_count"),
    }


def lock_transmitter_multi(
    ctx: BridgeContext,
    *,
    reason: str,
    urplasma_before: int | None,
    urplasma_after: int | None,
    play_count: int,
    ts: float | None = None,
) -> dict[str, object]:
    """Persistently lock the `x5`/`x10` IDT path until an operator command clears it."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    payload: dict[str, object] = {
        "locked": True,
        "locked_ts": eff_now,
        "reason": str(reason or "Urplasma balance changed during IDT activation.")[:240],
        "urplasma_before": urplasma_before,
        "urplasma_after": urplasma_after,
        "play_count": safe_api_int(play_count, 1),
    }
    ctx.transmitter_multi_lock_mem.clear()
    ctx.transmitter_multi_lock_mem.update(payload)
    if ctx.db is not None:
        ctx.db.save_meta_json(TRANSMITTER_MULTI_LOCK_META_KEY, payload, ts=eff_now)
    return dict(payload)


def clear_transmitter_multi_lock(ctx: BridgeContext, *, ts: float | None = None) -> tuple[bool, dict[str, object]]:
    """Clear the `x5`/`x10` IDT lock via explicit operator action, returning `(was_locked, previous_lock)`."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    prev = load_transmitter_multi_lock(ctx)
    was_locked = bool(prev.get("locked"))
    cleared: dict[str, object] = {
        "locked": False,
        "locked_ts": 0.0,
        "unlocked_ts": eff_now,
        "reason": "",
        "urplasma_before": None,
        "urplasma_after": None,
        "play_count": None,
    }
    ctx.transmitter_multi_lock_mem.clear()
    ctx.transmitter_multi_lock_mem.update(cleared)
    if ctx.db is not None:
        ctx.db.save_meta_json(TRANSMITTER_MULTI_LOCK_META_KEY, cleared, ts=eff_now)
    return was_locked, prev


def handle_transmitter_multi_postprocess_alerts(
    ctx: BridgeContext,
    tm_map: Mapping[str, object] | None,
    *,
    ts: float | None = None,
) -> None:
    """Lock 5/10 + notify `critical` if Urplasma changed, or emit `warning` on partial charge drop."""
    if tm_map is None:
        return
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    play_cnt = safe_api_int(tm_map.get("play_count"), 1)
    hw_coords = _hw_coords(ctx)

    if bool(tm_map.get("urplasma_changed")):
        ub = tm_map.get("urplasma_before")
        ua = tm_map.get("urplasma_after")
        lock_msg = (
            f"Urplasma balance changed during IDT x{play_cnt} activation ({ub} -> {ua}); "
            "x5/x10 path locked until operator runs unlock_transmitter_multi."
        )
        lock_transmitter_multi(
            ctx,
            reason=lock_msg,
            urplasma_before=int(ub) if isinstance(ub, int) and not isinstance(ub, bool) else None,
            urplasma_after=int(ua) if isinstance(ua, int) and not isinstance(ua, bool) else None,
            play_count=play_cnt,
            ts=eff_now,
        )
        if ctx.db is not None:
            ctx.db.create_or_bump_notification(
                title="CRITICAL: Urplasma balance changed on IDT activation (5/10 locked)",
                message=lock_msg,
                help_prompt="Inspect internalTransmitter in Chrome (:9222); run unlock_transmitter_multi to clear lock.",
                severity="critical",
                category="transmitter_urplasma_changed",
                action_kind="ACTIVATE_TRANSMITTER",
                planet_coords=hw_coords,
                target_name="Interdimensional Transmitter",
                dedupe_key=f"transmitter_urplasma_changed:{int(eff_now)}",
                details={
                    "play_count": play_cnt,
                    "urplasma_before": ub,
                    "urplasma_after": ua,
                    "multi_spin_locked": True,
                },
                ts=eff_now,
            )

    if bool(tm_map.get("partial_drop")) and ctx.db is not None:
        ch_b = safe_api_int(tm_map.get("charges_before"), 0)
        ch_a = safe_api_int(tm_map.get("charges_after"), 0)
        dropped = safe_api_int(tm_map.get("charges_dropped"), 0)
        raw_prizes = tm_map.get("prizes")
        prizes_list = list(raw_prizes) if isinstance(raw_prizes, list) else []
        msg = (
            f"IDT x{play_cnt} dropped {dropped} charge(s) instead of {play_cnt} "
            f"(charges {ch_b} -> {ch_a}); recorded actual drop."
        )
        ctx.db.create_or_bump_notification(
            title=f"IDT x{play_cnt} partial charge drop ({dropped}/{play_cnt})",
            message=msg,
            help_prompt="Check [data-idt-teil='unten'] prizes and hourly/daily caps before retrying.",
            severity="warning",
            category="transmitter_multi_partial",
            action_kind="ACTIVATE_TRANSMITTER",
            planet_coords=hw_coords,
            target_name="Interdimensional Transmitter",
            dedupe_key=f"transmitter_multi_partial:{play_cnt}:{ch_b}:{ch_a}:{int(eff_now)}",
            details={
                "play_count": play_cnt,
                "charges_before": ch_b,
                "charges_after": ch_a,
                "charges_dropped": dropped,
                "prizes": prizes_list,
            },
            ts=eff_now,
        )


def build_activate_transmitter_planned_action(
    *,
    planet_id: int,
    planet_coords: str,
    play_count: int = 1,
) -> PlannedAction:
    """Build the canonical P2 `ACTIVATE_TRANSMITTER` `PlannedAction` for API/guard responses."""
    cnt_lbl = f" x{play_count}" if play_count in (5, 10) else ""
    return PlannedAction(
        priority="P2",
        kind="ACTIVATE_TRANSMITTER",
        planet_id=planet_id,
        planet_coords=planet_coords,
        target_name="Interdimensional Transmitter",
        reason=(
            f"Collect Command Central daily bonus & activate daily free Interdimensional Transmitter spin{cnt_lbl} "
            f"on Homeworld [{planet_coords}] (0 Urplasma)"
        ),
        executable_now=True,
    )


def build_pre_lock_activate_transmitter_guard_response(
    ctx: BridgeContext,
    *,
    dry_run: bool,
    play_count: int,
    auto_batch: bool,
    planet_id: object,
    transmitter_status: dict[str, object],
) -> dict[str, object] | None:
    """Return immediate non-page guard response before `browser_lock` when live IDT cannot run."""
    if dry_run:
        return None
    msg: str | None = None
    val_err: str | None = None
    multi_locked = False
    if not bool(ctx.strategy_config.allow_transmitter):
        msg = "Guarded: live ACTIVATE_TRANSMITTER requires allow_transmitter=true in config."
    elif play_count in (5, 10):
        lock_info = load_transmitter_multi_lock(ctx)
        if bool(lock_info.get("locked")):
            multi_locked = True
            reason_code = f"multi_spin_locked:{str(lock_info.get('reason') or 'urplasma_balance_changed')}"
            val_err = reason_code
            msg = f"Aborted: IDT x{play_count} guard blocked click ({reason_code})."
    if msg is None:
        return None
    st = ctx.last_state
    hw_pid = homeworld_planet_id(st) if st is not None else None
    fallback_pid = planet_id if isinstance(planet_id, int) and not isinstance(planet_id, bool) else 0
    resolved_pid = hw_pid if hw_pid is not None else fallback_pid
    resolved_coords = _hw_coords(ctx)
    action_dict = asdict(
        build_activate_transmitter_planned_action(
            planet_id=resolved_pid,
            planet_coords=resolved_coords,
            play_count=play_count,
        )
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "activate_transmitter",
            "executed": False,
            "validated": False,
            "validation_error": val_err,
            "dry_run": False,
            "play_count": play_count,
            "multi_spin_locked": multi_locked,
            "message": msg,
            "action": action_dict,
            "next_action": None,
            "transmitter_status": transmitter_status,
        }
    )


def build_unlock_transmitter_multi_response(
    ctx: BridgeContext,
    *,
    transmitter_status: dict[str, object],
) -> dict[str, object]:
    """Clear the x5/x10 Urplasma safety lock lock-free, mark snapshot dirty, and return response payload."""
    was_locked, prev_lock = clear_transmitter_multi_lock(ctx)
    ctx.invalidate_dashboard_cache()
    ctx.snapshot_dirty = True
    msg = (
        "Cleared x5/x10 Interdimensional Transmitter Urplasma-change safety lock."
        if was_locked
        else "x5/x10 Interdimensional Transmitter path was not locked."
    )
    return {
        "ok": True,
        "command": "unlock_transmitter_multi",
        "unlocked": True,
        "was_locked": was_locked,
        "multi_spin_locked": False,
        "previous_lock": prev_lock,
        "transmitter_status": transmitter_status,
        "message": msg,
    }


__all__ = [
    "TRANSMITTER_MULTI_LOCK_META_KEY",
    "build_activate_transmitter_planned_action",
    "build_pre_lock_activate_transmitter_guard_response",
    "build_unlock_transmitter_multi_response",
    "clear_transmitter_multi_lock",
    "handle_transmitter_multi_postprocess_alerts",
    "load_transmitter_multi_lock",
    "lock_transmitter_multi",
]
