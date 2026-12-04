"""Bridge persistence, shutdown, anti-bot CAPTCHA gate, and notification lifecycle collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import math
import time

from backend.core import notifications as _notif_core
from backend.core.alien_status import is_attack_zone_issue_text
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.runtime.bridge._boot_probation import hydrate_boot_and_limiter_payload
from backend.runtime.bridge._browser_restart_state import hydrate_browser_restart_state
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants, sync_executor_action_delay_range
from backend.runtime.bridge._economy_rates import merge_economy_rates_with_heal
from backend.runtime.bridge._escape_fuel_runtime import record_starbase_escape_abort_notification
from backend.runtime.bridge._fresh_login import seed_initial_browser_boot_id, sync_fresh_login_disk_state
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, redact_api_payload
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._hostile_watch import hydrate_hostile_watch_payload
from backend.runtime.bridge._lifecycle_gates import ack_gate_notifications_locked, record_gate_pause
from backend.runtime.bridge._lifecycle_hydrate import (
    hydrate_adaptive_idle_buckets,
    hydrate_bot_control_and_scalars,
    hydrate_db_auxiliary_caches,
    hydrate_galaxy_meta_caches,
    hydrate_strategy_config_from_db,
    hydrate_timers_and_slots,
    hydrate_transport_and_spend_ledgers,
)
from backend.runtime.bridge._lifecycle_instance import build_runtime_state_payload, record_login_pause_for_ctx
from backend.runtime.bridge._merchant_window import should_skip_merchant_validation_notif
from backend.runtime.bridge._notif_autoclose import (
    prune_expired_info_notifications_locked as _prune_info_notifs,
)
from backend.runtime.bridge._notif_autoclose import (
    reconcile_action_aborted_notifications_locked as _reconcile_aborted_notifs,
)
from backend.runtime.bridge._p0_deferred_persist import defer_or_flush_runtime_persist, reconcile_post_crash_hydrate
from backend.runtime.bridge._planet_switch_hold import should_suppress_planet_mismatch_validation_notif
from backend.runtime.bridge._shutdown import close_bridge_safely
from backend.runtime.bridge._speed_bonus_alarm import sync_speed_bonus_alarm_for_db
from backend.runtime.bridge.merchant_status import get_merchant_status
from backend.runtime.bridge.operator_alerts import notify_speed_bonus_state
from backend.runtime.bridge.universe_guard import (
    UniverseMismatchError,
    is_universe_mismatch_blocked,
    merge_universe_mismatch_notifications,
)
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)
_PROTECTION_KEYWORDS: tuple[str, ...] = tuple(
    "can't be attacked|cannot be attacked|nicht angegriffen|vacation|urlaubsmodus|"
    "protection|attack zone|attackzone|angriffszone|forbidden|newbie|noob|bash".split("|")
)


def _should_skip_transmitter_validation_notif(res: ExecutionResult, msg_l: str) -> bool:
    if res.action.kind != "ACTIVATE_TRANSMITTER":
        return False
    combined = f"{msg_l} {bounded_api_str(res.validation_error or '', default='').lower()}"
    return not any(tok in combined for tok in ("urplasma", "idtsrc", "active planet mismatch"))


class BridgeLifecycleService:
    """Handles bridge boot hydration, runtime persistence, CAPTCHA pause, notifications, and close."""

    def __init__(
        self,
        ctx: BridgeContext,
        *,
        prune_ledgers_fn: Callable[[float], None] | None = None,
        recompute_transport_util_fn: Callable[[float], None] | None = None,
        merge_economy_fn: Callable[[GameState], GameState] | None = None,
        stop_sweep_fn: Callable[[], None] | None = None,
    ) -> None:
        self._ctx = ctx
        self._prune_ledgers_fn = prune_ledgers_fn
        self._recompute_transport_util_fn = recompute_transport_util_fn
        self._merge_economy_fn = merge_economy_fn
        self._stop_sweep_fn = stop_sweep_fn

    def bind_callbacks(
        self,
        *,
        prune_ledgers_fn: Callable[[float], None] | None = None,
        recompute_transport_util_fn: Callable[[float], None] | None = None,
        merge_economy_fn: Callable[[GameState], GameState] | None = None,
        stop_sweep_fn: Callable[[], None] | None = None,
    ) -> None:
        """Bind post-construction collaborator hooks explicitly without circular imports."""
        if prune_ledgers_fn is not None:
            self._prune_ledgers_fn = prune_ledgers_fn
        if recompute_transport_util_fn is not None:
            self._recompute_transport_util_fn = recompute_transport_util_fn
        if merge_economy_fn is not None:
            self._merge_economy_fn = merge_economy_fn
        if stop_sweep_fn is not None:
            self._stop_sweep_fn = stop_sweep_fn

    def hydrate_persisted_bridge_state(self, *, defer_noncritical: bool = False) -> None:
        """Hydrate strategy config, runtime state, last game state, and auxiliary DB caches."""
        ctx, db = self._ctx, self._ctx.db
        if db is None:
            sync_executor_action_delay_range(ctx, force=True)
            return
        ctx.rank_samples = [dict(r) for r in db.get_rank_samples() if isinstance(r, Mapping)]
        ctx.economy_rates.update(db.get_all_economy_rates())
        ctx.scanned_systems.update(db.get_galaxy_scans())
        ctx.throttle_timestamps.update(db.get_last_throttle_timestamps())
        ctx.throttle_events.update(db.get_last_throttle_events())
        hydrate_strategy_config_from_db(ctx, db)
        sync_executor_action_delay_range(ctx, force=True)
        now_wall, now_mono = time.time(), time.monotonic()
        rt = db.load_runtime_state()
        rt_map = rt if isinstance(rt, Mapping) else {}
        if rt_map:
            hydrate_bot_control_and_scalars(ctx, rt_map)
            hydrate_timers_and_slots(ctx, rt_map, now_wall=now_wall, now_mono=now_mono)
            hydrate_transport_and_spend_ledgers(ctx, rt_map)
            hydrate_adaptive_idle_buckets(ctx, rt_map)
            if self._prune_ledgers_fn is not None:
                self._prune_ledgers_fn(now_wall)
            if self._recompute_transport_util_fn is not None:
                self._recompute_transport_util_fn(now_wall)
        hydrate_galaxy_meta_caches(ctx, db)
        persisted_gs, eff_rt_map = reconcile_post_crash_hydrate(ctx, db.load_latest_game_state(), rt_map)
        has_gs = isinstance(persisted_gs, GameState)
        if isinstance(persisted_gs, GameState):
            if defer_noncritical:
                ctx.last_state, _ = merge_economy_rates_with_heal(ctx, persisted_gs)
                if persisted_gs.raid_targets:
                    ctx.raid_targets = tuple(dict(r) for r in persisted_gs.raid_targets if isinstance(r, Mapping))
            else:
                ctx.last_state = (
                    self._merge_economy_fn(persisted_gs) if self._merge_economy_fn is not None else persisted_gs
                )
            ctx.last_recorded_state_obj = ctx.last_state
            ctx.active_planet_confirmed = False
            ap0 = ctx.last_state.active_planet() if ctx.last_state is not None else None
            ctx.last_buildings_fetched = bool(ap0 is not None and ap0.building_offers)
        hydrate_boot_and_limiter_payload(
            ctx, eff_rt_map, now_wall=now_wall, now_mono=now_mono, has_persisted_state=has_gs
        )
        if rt_map:
            hydrate_hostile_watch_payload(ctx, rt_map)
        hydrate_browser_restart_state(ctx, rt_map)
        sync_fresh_login_disk_state(
            ctx.sessions_dir,
            ctx.account,
            enabled=bool(ctx.strategy_config.browser_fresh_login_on_restart),
        )
        seed_initial_browser_boot_id(ctx)
        hydrate_db_auxiliary_caches(ctx, db)
        from backend.runtime.bridge._inbox_sweep_ops import load_inbox_sweep_state

        load_inbox_sweep_state(ctx)
        if not defer_noncritical:
            from backend.runtime.bridge.rank_watch import get_rank_watch_status

            get_rank_watch_status(ctx)

    def persist_runtime_state(self) -> None:
        """Persist in-memory runtime control flags, cooldowns, and adaptive ledgers to PostgreSQL."""
        ctx, db = self._ctx, self._ctx.db
        sync_executor_action_delay_range(ctx)
        if (
            db is None
            or is_universe_mismatch_blocked(ctx)
            or defer_or_flush_runtime_persist(ctx, self.persist_runtime_state)
        ):
            return
        now_wall, now_mono = time.time(), time.monotonic()
        with ctx.state_lock:
            if self._prune_ledgers_fn is not None:
                self._prune_ledgers_fn(now_wall)
            payload = build_runtime_state_payload(ctx, now_wall=now_wall, now_mono=now_mono)
        db.save_runtime_state(payload, ts=now_wall)

    def record_antibot_pause(self, exc: BaseException) -> None:
        """Auto-pause automation on CAPTCHA/anti-bot detection and raise a persistent UI alert."""
        ctx = self._ctx
        if isinstance(exc, UniverseMismatchError) or is_universe_mismatch_blocked(ctx):
            return
        msg = bounded_api_str(exc, default="CAPTCHA / anti-bot challenge detected.")
        if not any(tok in msg.lower() for tok in ("captcha", "anti-bot", "antibot", "turnstile", "sicherheitspr")):
            msg = f"CAPTCHA / anti-bot challenge: {msg}" if msg else "CAPTCHA / anti-bot challenge detected."
        record_gate_pause(
            self._ctx,
            self.persist_runtime_state,
            flag_key="captcha_blocked",
            msg_key="captcha_message",
            message=msg,
            title="CAPTCHA / Security Verification Required",
            help_prompt=(
                "Page refreshes and automation are completely frozen so the CAPTCHA is not interrupted. "
                "Solve the verification check manually in Chrome (:9222), then click "
                "'Solved in Chrome — Resume Bot' in the UI."
            ),
            severity="error",
            category="captcha_gate",
            action_kind="SECURITY_CHECK",
            dedupe_key="captcha:gate",
        )

    def record_login_pause(self, exc: BaseException | str, *, account: str | None = None) -> None:
        """Auto-pause automation when manual browser login / universe selection is required."""
        record_login_pause_for_ctx(self._ctx, self.persist_runtime_state, exc, account=account)

    def ack_captcha_notifications_locked(self) -> None:
        """Soft-delete active CAPTCHA/anti-bot notifications after operator resume."""
        ack_gate_notifications_locked(
            self._ctx.db,
            dedupe_keys=("captcha:gate", "antibot:captcha_challenge"),
            categories=("captcha_gate", "antibot"),
            who="bot:gate_resume",
            why="CAPTCHA / anti-bot gate cleared and bot resumed",
            now_ts=resolve_bridge_now_wall(self._ctx, self._ctx.last_state),
        )

    def ack_login_notifications_locked(self) -> None:
        """Soft-delete active manual login / universe notifications after operator resume."""
        ack_gate_notifications_locked(
            self._ctx.db,
            dedupe_keys=("login:gate",),
            categories=("login_gate",),
            who="bot:gate_resume",
            why="Login / universe gate cleared and bot resumed",
            now_ts=resolve_bridge_now_wall(self._ctx, self._ctx.last_state),
        )

    def prune_expired_info_notifications_locked(
        self,
        *,
        state: GameState | None = None,
        now_ts: float | None = None,
        max_age_seconds: float = _notif_core.INFO_NOTIFICATION_TTL_SECONDS,
        force: bool = False,
    ) -> int:
        """Soft-delete non-action `info` notifications older than 24h."""
        return _prune_info_notifs(
            self._ctx,
            state=state,
            now_ts=now_ts,
            max_age_seconds=max_age_seconds,
            force=force,
        )

    def sync_periodic_notifications_locked(self, state: GameState, *, now_ts: float | None = None) -> None:
        """Sync state-driven alarms and auto-dismiss expired `info` notifications."""
        self.sync_speed_bonus_alarm_locked(state, now_ts=now_ts)
        self.prune_expired_info_notifications_locked(state=state, now_ts=now_ts)

    def reconcile_notifications_after_action_locked(
        self,
        cmd: str,
        res: ExecutionResult,
        *,
        state: GameState | None = None,
        source: str = "api",
    ) -> int:
        """Auto soft-delete prior matching `action_aborted` / escape alerts on clean execution."""
        return _reconcile_aborted_notifs(self._ctx, cmd=cmd, state=state, res=res, source=source)

    def sync_speed_bonus_alarm_locked(self, state: GameState, *, now_ts: float | None = None) -> str:
        """Raise, keep, or clear the persistent speed-bonus alarm notification from ``state``."""
        try:
            res = sync_speed_bonus_alarm_for_db(self._ctx.db, state.speed_bonus, now_ts=now_ts)
            notify_speed_bonus_state(self._ctx, speed_bonus=state.speed_bonus, now_ts=now_ts)
            return res
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to sync speed bonus alarm notification", exc_info=True)
            return "noop"

    def get_notifications_summary_locked(self, *, limit: int = 30) -> dict[str, object]:
        """Return active notifications and unread count."""
        db = self._ctx.db
        items = db.get_notifications(status="active", limit=limit) if db is not None else []
        unread_cnt = db.unread_notification_count() if db is not None else 0
        merged_items, merged_unread = merge_universe_mismatch_notifications(
            self._ctx, items, int(unread_cnt), status="active", limit=limit
        )
        return {"unread_count": merged_unread, "items": redact_api_payload(merged_items)}

    def record_action_validation_notification_locked(
        self,
        cmd: str,
        res: ExecutionResult,
    ) -> dict[str, object] | None:
        """Create a persistent notification on unexpected action failures (never on target protection)."""
        db = self._ctx.db
        if db is None or res.dry_run or (res.executed and res.validated) or res.action.kind == "SPECIALIZATION_SPEND":
            return None
        sb_err = record_starbase_escape_abort_notification(
            self._ctx,
            cmd=cmd,
            action=res.action,
            message=res.message,
            validation_error=res.validation_error or "",
            executed=res.executed,
            validated=res.validated,
            dry_run=res.dry_run,
            details=res.details if isinstance(res.details, Mapping) else None,
        )
        if sb_err is not None:
            return sb_err
        if should_suppress_planet_mismatch_validation_notif(res):
            return None
        if res.action.kind == "MERCHANT_TRADE" and should_skip_merchant_validation_notif(
            get_merchant_status(self._ctx), res, now_ts=time.time()
        ):
            return None
        if res.action.kind == "ALIEN_ATTACK" and isinstance(res.details, Mapping):
            raw_fe = res.details.get("last_alien_flight_error")
            if (isinstance(raw_fe, str) and raw_fe.strip()) or any(
                is_attack_zone_issue_text(x) for x in (res.details.get("issue"), res.validation_error, res.message)
            ):
                return None
        msg_s = bounded_api_str(res.message, default="")
        msg_l = msg_s.lower()
        if _should_skip_transmitter_validation_notif(res, msg_l):
            return None
        quiet_markers = (
            "hourly action rate cap",
            "no free fleet slot",
            "too many fleets",
            *BridgeConstants.FLEET_SLOT_BUSY_MARKERS,
        )
        if (
            msg_l.startswith("no-op:")
            or (res.validated and msg_l.startswith("skipped:"))
            or any(m in msg_l for m in quiet_markers)
        ):
            return None
        if res.action.kind == "SYNTH_PLACE_NODES" and res.validated and msg_l.startswith("checked synth network:"):
            _LOGGER.info("%s", redact_text(f"[API] SYNTH_PLACE_NODES: {msg_s}"))
            return None

        act = res.action
        kind_s = bounded_api_str(act.kind if act is not None else cmd, default=cmd).upper()
        pcoords_s = bounded_api_str(act.planet_coords if act is not None else "", default="")
        tname_s = bounded_api_str(act.target_name if act is not None else kind_s, default=kind_s)
        val_err = bounded_api_str(res.validation_error or "", default="")
        raw_tcd = res.target_cooldown_seconds
        has_tcd = raw_tcd is not None and math.isfinite(raw_tcd) and raw_tcd > 0.0
        if has_tcd or any(kw in f"{msg_l} {val_err.lower()}" for kw in _PROTECTION_KEYWORDS):
            cd_h = round(float(raw_tcd) / 3600.0, 2) if (has_tcd and raw_tcd is not None) else 6.0
            _LOGGER.info(
                "%s",
                redact_text(f"[API] {kind_s} target protected ({tname_s}): {val_err or msg_s} (cooldown={cd_h:g}h)"),
            )
            return None
        payload = _notif_core.build_action_validation_notification_payload(
            cmd=cmd,
            kind=kind_s,
            planet_coords=pcoords_s,
            target_name=tname_s,
            message=msg_s,
            validation_error=val_err,
            executed=res.executed,
            validated=res.validated,
        )
        try:
            created = db.create_or_bump_notification(
                title=str(payload["title"]),
                message=str(payload["message"]),
                help_prompt=str(payload["help_prompt"]),
                severity=str(payload["severity"]),
                category=str(payload["category"]),
                action_kind=str(payload["action_kind"]),
                planet_coords=str(payload["planet_coords"]),
                target_name=str(payload["target_name"]),
                dedupe_key=str(payload["dedupe_key"]),
                details=payload["details"] if isinstance(payload["details"], Mapping) else None,
                dedupe_window_seconds=_notif_core.ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
            )
            return dict(created) if isinstance(created, Mapping) else None
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to record action validation notification", exc_info=True)
            return None

    def close(
        self,
        *,
        browser_drain_timeout_s: float | None = None,
        persist_lock_timeout_s: float | None = None,
    ) -> None:
        """Stop background workers, drain one in-flight browser command, flush state boundedly, and close DB."""
        close_bridge_safely(
            self._ctx,
            persist_fn=self.persist_runtime_state,
            stop_sweep_fn=self._stop_sweep_fn,
            browser_drain_timeout_s=browser_drain_timeout_s,
            persist_lock_timeout_s=persist_lock_timeout_s,
        )
