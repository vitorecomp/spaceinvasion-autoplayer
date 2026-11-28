"""Runtime state, strategy config, custom planet names, sweep, transmitter, and notifications mixin."""

from __future__ import annotations

from collections.abc import Mapping
import re
import time

from backend.core.catalog import cap_json_int
from backend.core.coords import normalize_coords
from backend.core.transmitter_hold import TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC
from backend.db.dto import NotificationRecord
from backend.db.queries.gateway_reads import query_latest_shop_claim_free_ts
from backend.parsing.statistics import normalize_game_statistics_record
from backend.runtime.bridge import _transmitter_common as _tx_meta
from backend.runtime.bridge._building_upgrade_common import (
    build_building_upgrade_attempt_payload,
    build_building_upgrade_observed_payload,
    build_building_upgrade_status,
)
from backend.runtime.bridge._db_gateway_common import (
    _clean_str,
    _GatewayCore,
    _loads_dict,
    _safe_float,
    _safe_int,
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _notification_to_dict(rec: NotificationRecord) -> dict[str, object]:
    return {
        "id": cap_json_int(rec.id),
        "notification_code": rec.notification_code,
        "created_ts": rec.created_ts,
        "updated_ts": rec.updated_ts,
        "severity": rec.severity,
        "category": rec.category,
        "title": rec.title,
        "message": rec.message,
        "help_prompt": rec.help_prompt,
        "action_kind": rec.action_kind,
        "planet_coords": rec.planet_coords,
        "target_name": rec.target_name,
        "dedupe_key": rec.dedupe_key,
        "occurrence_count": max(1, cap_json_int(rec.occurrence_count)),
        "status": rec.status,
        "acknowledged_ts": rec.acknowledged_ts,
        "details": _loads_dict(rec.details_json),
    }


def _sanitize_custom_planet_name(raw: object, *, max_len: int = 48) -> str:
    if raw is None or isinstance(raw, (bool, Mapping, list, tuple, set, frozenset)):
        return ""
    text = " ".join(_CTRL_RE.sub(" ", _clean_str(raw)).split())
    return text[: max(1, min(128, _safe_int(max_len, 48)))].strip()


def _normalize_custom_planet_names(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for raw_pid, raw_name in raw.items():
        pid = _safe_int(raw_pid, 0)
        if pid > 0 and (clean := _sanitize_custom_planet_name(raw_name)):
            out[str(pid)] = clean
    return out


class _MetaGatewayMixin(_GatewayCore):
    """Runtime state, strategy config, custom names, galaxy sweep, transmitter, and notifications."""

    def save_runtime_state(self, runtime_state: Mapping[str, object], *, ts: float | None = None) -> None:
        """Persist bridge runtime status snapshot into `meta['bridge_runtime_state']`."""
        if isinstance(runtime_state, Mapping):
            self.save_meta_json("bridge_runtime_state", dict(runtime_state), ts=ts)

    def load_runtime_state(self) -> dict[str, object]:
        """Load bridge runtime status snapshot from `meta['bridge_runtime_state']`."""
        raw = self.load_meta_json("bridge_runtime_state")
        return {str(k): v for k, v in raw.items()} if isinstance(raw, Mapping) else {}

    def save_strategy_config_snapshot(
        self,
        config_payload: Mapping[str, object],
        *,
        ts: float | None = None,
        source: str = "sqlite",
    ) -> None:
        """Upsert active strategy config in `strategy_config_store`, `meta`, and `config_history`."""
        if not isinstance(config_payload, Mapping):
            return
        with self._store.repositories() as repos:
            repos.settings.save_strategy_config(config_payload, ts=ts, source=source)
        self._bump_change()

    def load_strategy_config_snapshot(self) -> dict[str, object] | None:
        """Load persisted strategy config from `strategy_config_store` with `meta` fallback."""
        with self._store.repositories() as repos:
            rec = repos.settings.load_strategy_config()
        if rec is None or not rec.config_json.strip():
            return None
        parsed = _loads_dict(rec.config_json)
        return parsed if parsed or rec.config_json.strip() == "{}" else None

    def get_custom_planet_names(self) -> dict[str, str]:
        """Return persisted custom planet display names (`{str(planet_id): name}`)."""
        return _normalize_custom_planet_names(self.load_meta_json("custom_planet_names"))

    def set_custom_planet_name(self, planet_id: int, name: object, *, ts: float | None = None) -> dict[str, str]:
        """Persist or clear (`name=''`) a custom display name for `planet_id`."""
        pid = _safe_int(planet_id, 0)
        names = self.get_custom_planet_names()
        if pid <= 0:
            return dict(names)
        clean = _sanitize_custom_planet_name(name)
        if clean:
            names[str(pid)] = clean
        else:
            names.pop(str(pid), None)
        self.save_meta_json("custom_planet_names", names, ts=ts)
        return dict(names)

    def set_custom_planet_names(
        self,
        updates: Mapping[object, object],
        *,
        replace: bool = False,
        ts: float | None = None,
    ) -> dict[str, str]:
        """Batch-update custom display names in `meta['custom_planet_names']`."""
        names = {} if replace else self.get_custom_planet_names()
        if isinstance(updates, Mapping):
            for raw_pid, raw_name in updates.items():
                pid = _safe_int(raw_pid, 0)
                if pid <= 0:
                    continue
                clean = _sanitize_custom_planet_name(raw_name)
                if clean:
                    names[str(pid)] = clean
                else:
                    names.pop(str(pid), None)
        self.save_meta_json("custom_planet_names", names, ts=ts)
        return dict(names)

    def get_galaxy_sweep_state(self, *, now_ts: float | None = None) -> dict[str, object]:
        """Return persisted periodic galaxy sweep cursor and telemetry."""
        eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
        raw = self.load_meta_json("galaxy_sweep_state")
        data = raw if isinstance(raw, Mapping) else {}
        next_due = _safe_float(data.get("next_sweep_due_ts"), 0.0)
        return {
            "cursor_galaxy": cap_json_int(max(1, min(14, _safe_int(data.get("cursor_galaxy"), 1)))),
            "cursor_system": cap_json_int(max(1, min(400, _safe_int(data.get("cursor_system"), 1)))),
            "active_sweep_mode": _clean_str(data.get("active_sweep_mode"), 32).strip(),
            "last_sweep_mode": _clean_str(data.get("last_sweep_mode"), 32).strip(),
            "home_galaxy": cap_json_int(max(1, min(14, _safe_int(data.get("home_galaxy"), 1)))),
            "home_cursor_system": cap_json_int(max(1, min(400, _safe_int(data.get("home_cursor_system"), 1)))),
            "home_pages_done": cap_json_int(max(0, min(400, _safe_int(data.get("home_pages_done"), 0)))),
            "home_cycle_started_ts": _safe_float(data.get("home_cycle_started_ts"), 0.0),
            "home_manual_active": bool(data.get("home_manual_active", False)),
            "last_home_sweep_ts": _safe_float(data.get("last_home_sweep_ts"), 0.0),
            "next_home_sweep_due_ts": _safe_float(data.get("next_home_sweep_due_ts"), 0.0),
            "last_strategic_sweep_ts": _safe_float(data.get("last_strategic_sweep_ts"), 0.0),
            "next_strategic_sweep_due_ts": _safe_float(data.get("next_strategic_sweep_due_ts"), 0.0),
            "universe_cursor_galaxy": cap_json_int(max(1, min(14, _safe_int(data.get("universe_cursor_galaxy"), 1)))),
            "universe_cursor_system": cap_json_int(max(1, min(400, _safe_int(data.get("universe_cursor_system"), 1)))),
            "universe_pages_done": cap_json_int(max(0, min(5600, _safe_int(data.get("universe_pages_done"), 0)))),
            "universe_total_pages": cap_json_int(
                max(400, min(5600, _safe_int(data.get("universe_total_pages"), 5600)))
            ),
            "universe_manual_active": bool(data.get("universe_manual_active", False)),
            "next_universe_sweep_due_ts": _safe_float(data.get("next_universe_sweep_due_ts"), 0.0),
            "last_sweep_started_ts": _safe_float(data.get("last_sweep_started_ts"), 0.0),
            "last_sweep_completed_ts": _safe_float(data.get("last_sweep_completed_ts"), 0.0),
            "next_sweep_due_ts": next_due,
            "due": eff_now >= next_due,
            "last_pages_scanned": cap_json_int(max(0, _safe_int(data.get("last_pages_scanned"), 0))),
            "last_arrow_steps": cap_json_int(max(0, _safe_int(data.get("last_arrow_steps"), 0))),
            "last_players_found": cap_json_int(max(0, _safe_int(data.get("last_players_found"), 0))),
            "last_colonies_found": cap_json_int(max(0, _safe_int(data.get("last_colonies_found"), 0))),
            "last_debris_found": cap_json_int(max(0, _safe_int(data.get("last_debris_found"), 0))),
            "total_sweeps": cap_json_int(max(0, _safe_int(data.get("total_sweeps"), 0))),
            "total_pages_scanned": cap_json_int(max(0, _safe_int(data.get("total_pages_scanned"), 0))),
            "click_delay_seconds": round(max(0.0, min(60.0, _safe_float(data.get("click_delay_seconds"), 1.5))), 3),
            "click_jitter_seconds": round(max(0.0, min(30.0, _safe_float(data.get("click_jitter_seconds"), 0.6))), 3),
        }

    def save_galaxy_sweep_state(self, updates: Mapping[str, object], *, ts: float | None = None) -> dict[str, object]:
        """Update and persist galaxy sweep cursor/telemetry in `meta`."""
        eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
        merged = dict(self.get_galaxy_sweep_state(now_ts=eff_now))
        merged.pop("due", None)
        for k, v in updates.items():
            if k != "due":
                merged[str(k)] = v
        self.save_meta_json("galaxy_sweep_state", merged, ts=eff_now)
        return self.get_galaxy_sweep_state(now_ts=eff_now)

    def get_transmitter_status(
        self,
        *,
        now_ts: float | None = None,
        deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
        boot_recheck: bool = False,
    ) -> dict[str, object]:
        """Return persisted Interdimensional Transmitter daily free-spin and gift-hold status."""
        raw = self.load_meta_json("transmitter_state")
        with self._store.session() as session:
            claim_ts = query_latest_shop_claim_free_ts(session)
        return _tx_meta.build_transmitter_status(
            raw if isinstance(raw, Mapping) else {},
            now_ts=now_ts,
            deadline_utc=deadline_utc,
            recheck_after_ts=claim_ts,
            boot_recheck=boot_recheck,
        )

    def record_transmitter_state(
        self, *, ts: float | None = None, deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC, **kwargs: object
    ) -> dict[str, object]:
        """Persist Interdimensional Transmitter check or activation outcome into `meta`."""
        cur = self.get_transmitter_status(now_ts=ts, deadline_utc=deadline_utc)
        eff_now, payload = _tx_meta.build_transmitter_record_payload(cur, ts=ts, deadline_utc=deadline_utc, **kwargs)  # type: ignore[arg-type]
        self.save_meta_json("transmitter_state", payload, ts=eff_now)
        return self.get_transmitter_status(now_ts=eff_now, deadline_utc=deadline_utc)

    def add_transmitter_hold_reserve_spins(
        self,
        added_spins: int,
        *,
        expiry_ts: float | None = None,
        ts: float | None = None,
        deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    ) -> dict[str, object]:
        """Raise `transmitter_hold_reserve_spins` and `free_spins_remaining` after claiming gift spins."""
        cur = self.get_transmitter_status(now_ts=ts, deadline_utc=deadline_utc)
        eff_now, payload = _tx_meta.build_transmitter_reserve_payload(
            cur, added_spins, expiry_ts=expiry_ts, ts=ts, deadline_utc=deadline_utc
        )
        self.save_meta_json("transmitter_state", payload, ts=eff_now)
        return self.get_transmitter_status(now_ts=eff_now, deadline_utc=deadline_utc)

    def note_daily_login_bonus_seen(
        self,
        *,
        present: bool,
        login_streak_day: int | None = None,
        yield_multiplier: int | None = None,
        ts: float | None = None,
        deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    ) -> dict[str, object]:
        """Record passive observation of the Daily Login Bonus popup without overwriting checks."""
        cur = self.get_transmitter_status(now_ts=ts, deadline_utc=deadline_utc)
        eff_now, changed, payload = _tx_meta.apply_daily_bonus_seen_payload(
            cur,
            present=present,
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            ts=ts,
            deadline_utc=deadline_utc,
        )
        if not changed:
            return payload
        self.save_meta_json("transmitter_state", payload, ts=eff_now)
        return self.get_transmitter_status(now_ts=eff_now, deadline_utc=deadline_utc)

    def get_building_upgrade_status(self, *, now_ts: float | None = None) -> dict[str, object]:
        """Return persisted free Building Upgrade slot status and daily attempt ledger."""
        raw = self.load_meta_json("building_upgrade_state")
        return build_building_upgrade_status(raw if isinstance(raw, Mapping) else {}, now_ts=now_ts)

    def record_building_upgrades_observed(
        self,
        upgrades: Mapping[str, object] | Mapping[int, dict[str, object]],
        *,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Persist freshly parsed `internalEconomy` building upgrade slots into `meta`."""
        cur = self.get_building_upgrade_status(now_ts=ts)
        eff_now, payload = build_building_upgrade_observed_payload(cur, upgrades, ts=ts)
        self.save_meta_json("building_upgrade_state", payload, ts=eff_now)
        return self.get_building_upgrade_status(now_ts=eff_now)

    def record_building_upgrade_attempt(
        self,
        *,
        succeeded: bool,
        building_id: int | None = None,
        reason: str = "",
        upgrades: Mapping[str, object] | Mapping[int, dict[str, object]] | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Persist daily free Building Upgrade attempt outcome into `meta`."""
        cur = self.get_building_upgrade_status(now_ts=ts)
        eff_now, payload = build_building_upgrade_attempt_payload(
            cur,
            succeeded=succeeded,
            building_id=building_id,
            reason=reason,
            upgrades=upgrades,
            ts=ts,
        )
        self.save_meta_json("building_upgrade_state", payload, ts=eff_now)
        return self.get_building_upgrade_status(now_ts=eff_now)

    def get_game_statistics(self) -> dict[str, object] | None:
        """Return latest persisted `internalStatistics` snapshot from `meta`, or `None` if unread."""
        return normalize_game_statistics_record(self.load_meta_json("game_statistics"))

    def record_game_statistics(
        self,
        stats: Mapping[str, object],
        *,
        ts: float | None = None,
    ) -> dict[str, object] | None:
        """Persist parsed `internalStatistics` counters and `read_ts` into `meta`."""
        eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
        payload = normalize_game_statistics_record(stats, read_ts=eff_now)
        if payload is None:
            return self.get_game_statistics()
        self.save_meta_json("game_statistics", payload, ts=eff_now)
        return dict(payload)

    def create_or_bump_notification(
        self,
        *,
        title: str,
        message: str,
        help_prompt: str = "",
        severity: str = "warning",
        category: str = "action_validation",
        action_kind: str = "",
        planet_coords: str = "",
        target_name: str = "",
        dedupe_key: str = "",
        details: Mapping[str, object] | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Create an unread notification or increment `occurrence_count` on an identical unread key."""
        with self._store.repositories() as repos:
            rec = repos.notifications.create_or_bump(
                title=title,
                message=message,
                help_prompt=help_prompt,
                severity=severity,
                category=category,
                action_kind=action_kind,
                planet_coords=normalize_coords(planet_coords) if planet_coords.strip() else "",
                target_name=target_name,
                dedupe_key=dedupe_key,
                details=details,
                ts=ts,
            )
        self._bump_change()
        return _notification_to_dict(rec)

    def get_notification(self, notification_id: int | str) -> dict[str, object] | None:
        """Fetch one notification by integer ID or `NTF-XXXX` code."""
        with self._store.repositories() as repos:
            rec = repos.notifications.get_by_id(notification_id)
        return _notification_to_dict(rec) if rec is not None else None

    def get_notifications(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, object]]:
        """List persistent notifications ordered newest first."""
        with self._store.repositories() as repos:
            rows = repos.notifications.list_notifications(status=status, limit=limit)
        return [_notification_to_dict(r) for r in rows]

    def unread_notification_count(self) -> int:
        """Return count of unread UI notifications."""
        with self._store.repositories() as repos:
            return repos.notifications.unread_count()

    def acknowledge_notification(
        self, notification_id: int | str, *, status: str = "read", ts: float | None = None
    ) -> dict[str, object] | None:
        """Mark one notification `read`, `dismissed`, or `unread`."""
        with self._store.repositories() as repos:
            rec = repos.notifications.acknowledge(notification_id, status=status, ts=ts)
        if rec is not None:
            self._bump_change()
            return _notification_to_dict(rec)
        return None

    def acknowledge_all_notifications(self, *, status: str = "read", ts: float | None = None) -> int:
        """Acknowledge all unread notifications and return the updated count."""
        with self._store.repositories() as repos:
            cnt = repos.notifications.acknowledge_all(status=status, ts=ts)
        if cnt > 0:
            self._bump_change()
        return cnt


__all__ = ["_MetaGatewayMixin"]
