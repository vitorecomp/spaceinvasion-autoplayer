"""Phase 4.2 & 4.3 lock-free bridge snapshot publication and versioned dashboard deltas."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import threading
import time
from types import MappingProxyType
from typing import Any

from backend.core.catalog.coercion import safe_int
from backend.core.catalog.json_sanitize import PreSanitizedJsonDict as PreSanitizedJsonDict
from backend.core.catalog.json_sanitize import sanitize_json_tree
from backend.runtime.bridge._helpers import SERVER_BOOT_ID, sanitize_finite_json
from backend.runtime.bridge._helpers_sig import compute_ui_assets_state


class SnapshotBackedDashboardDict(PreSanitizedJsonDict):
    """Legacy full dashboard dict backed by an immutable `PublishedBridgeSnapshot`."""

    def __init__(
        self,
        payload: Mapping[str, object],
        snapshot: PublishedBridgeSnapshot,
        *,
        on_http_meta: Callable[[Mapping[str, str], Mapping[str, object] | None], None] | None = None,
    ) -> None:
        super().__init__(payload)
        self._snapshot = snapshot
        self._on_http_meta = on_http_meta

    def encode_http_response_bytes(
        self,
        ui_assets: Mapping[str, str],
        instance_meta: Mapping[str, object] | None,
    ) -> bytes:
        """Return pre-serialized UTF-8 JSON bytes for `(ui_assets, instance_meta)` cleanly."""
        if self._on_http_meta is not None:
            self._on_http_meta(ui_assets, instance_meta)
        return self._snapshot.encode_full_dashboard_bytes(ui_assets, instance_meta)


def _sanitize_once(val: object) -> object:
    return val if isinstance(val, PreSanitizedJsonDict) else sanitize_finite_json(val)


def _sanitize_mapping_once(raw: Mapping[str, object]) -> dict[str, object]:
    if isinstance(raw, PreSanitizedJsonDict):
        return dict(raw)
    clean = sanitize_finite_json(dict(raw))
    return dict(clean) if isinstance(clean, Mapping) else {}


def _freeze_mapping(raw: Mapping[str, object], *, pre_sanitized: bool = False) -> Mapping[str, object]:
    return MappingProxyType(dict(raw) if pre_sanitized else sanitize_json_tree(dict(raw)))


def _freeze_series(
    items: Sequence[Mapping[str, object]], *, pre_sanitized: bool = False
) -> tuple[Mapping[str, object], ...]:
    return tuple(_freeze_mapping(row, pre_sanitized=pre_sanitized) for row in items)


def compute_section_version(value: object, *, pre_sanitized: bool = False) -> str:
    """Compute a deterministic 16-hex-char content token for a dashboard section payload."""
    sanitized = value if pre_sanitized else sanitize_json_tree(value)
    encoded = json.dumps(sanitized, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _extract_cursor(row: Mapping[str, object], key: str) -> int:
    return safe_int(row.get(key, 0), 0)


@dataclass(frozen=True)
class PublishedBridgeSnapshot:
    """Immutable snapshot published by the bridge after each state change (zero-lock reads)."""

    generation: int
    published_at: float
    health: Mapping[str, object]
    bot_control: Mapping[str, object]
    state: Mapping[str, object]
    sections: Mapping[str, object]
    section_versions: Mapping[str, str]
    hourly_production_history: tuple[Mapping[str, object], ...] = ()
    loot_recycle_hourly: tuple[Mapping[str, object], ...] = ()
    full_payload: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))
    bot_control_published_at: float = 0.0
    bot_control_seq: int = 0
    _encode_lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)
    _full_json_cache: dict[tuple[object, ...], bytes] = field(default_factory=dict, compare=False, repr=False)

    @property
    def effective_bot_control_published_at(self) -> float:
        """Timestamp of the last `bot_control` refresh (preserved across unrelated section updates)."""
        return self.bot_control_published_at if self.bot_control_published_at > 0.0 else self.published_at

    @property
    def latest_minute_bucket(self) -> int | None:
        rows = self.hourly_production_history
        return max(_extract_cursor(row, "minute_bucket") for row in rows) if rows else None

    @property
    def latest_loot_hour(self) -> int | None:
        rows = self.loot_recycle_hourly
        return max(_extract_cursor(row, "hour_bucket") for row in rows) if rows else None

    def encode_full_dashboard_bytes(
        self, ui_assets: Mapping[str, str], instance_meta: Mapping[str, object] | None
    ) -> bytes:
        """Return cached or freshly JSON-encoded bytes for full `/dashboard?refresh=0` responses."""
        meta_key: tuple[object, ...] = (
            tuple(instance_meta.get(k) for k in ("api_port", "novnc_url", "universe_id", "universe_name"))
            if isinstance(instance_meta, Mapping)
            else ()
        )
        cache_key = (
            ui_assets.get("ui_version", ""),
            ui_assets.get("code_version", ""),
            ui_assets.get("css_version", ""),
            meta_key,
        )
        with self._encode_lock:
            cached = self._full_json_cache.get(cache_key)
        if cached is not None:
            return cached
        payload_out: dict[str, object] = {**self.full_payload, **ui_assets}
        if instance_meta is not None:
            payload_out["instance_meta"] = dict(instance_meta)
        encoded = json.dumps(payload_out, allow_nan=False).encode("utf-8")
        with self._encode_lock:
            if len(self._full_json_cache) >= 8:
                self._full_json_cache.clear()
            self._full_json_cache[cache_key] = encoded
        return encoded

    def clone_full_payload(self) -> PreSanitizedJsonDict:
        """Return an isolated deep copy of `full_payload` for in-process Python callers."""
        return PreSanitizedJsonDict(json.loads(self.encode_full_dashboard_bytes({}, None)))


class SnapshotPublisher:
    """Thread-safe lock-free publisher for `PublishedBridgeSnapshot` (atomic reads, serialized writes)."""

    def __init__(self, initial: PublishedBridgeSnapshot | None = None) -> None:
        self._write_lock = threading.Lock()
        self._current: PublishedBridgeSnapshot | None = initial

    def current(self) -> PublishedBridgeSnapshot | None:
        """Return the latest published snapshot without acquiring any lock."""
        return self._current

    def health_payload(self) -> dict[str, object]:
        """Return a lock-free `/health` response payload from the latest snapshot."""
        snap = self._current
        if snap is None:
            return {"ok": False, "ready": False, "snapshot_generation": 0}
        return {"ok": True, **snap.health, "snapshot_generation": snap.generation, "published_at": snap.published_at}

    def bot_status_payload(self) -> dict[str, object]:
        """Return a lock-free `/bot_status` response payload from the latest snapshot."""
        snap = self._current
        if snap is None:
            return {"ok": True, "paused": False, "captcha_blocked": False, "snapshot_generation": 0}
        return {
            "ok": True,
            **snap.bot_control,
            "snapshot_generation": snap.generation,
            "published_at": snap.published_at,
        }

    def publish(
        self,
        *,
        health: Mapping[str, object],
        bot_control: Mapping[str, object],
        state: Mapping[str, object],
        sections: Mapping[str, object] | None = None,
        section_versions: Mapping[str, str] | None = None,
        hourly_production_history: Sequence[Mapping[str, object]] = (),
        loot_recycle_hourly: Sequence[Mapping[str, object]] = (),
        full_payload: Mapping[str, object] | None = None,
        pre_warm_http: tuple[Mapping[str, str], Mapping[str, object] | None] | None = None,
        published_at: float | None = None,
        bot_control_seq: int | None = None,
    ) -> PublishedBridgeSnapshot:
        """Build a new immutable snapshot and atomically swap it into `_current`."""
        ts = time.time() if published_at is None else float(published_at)
        clean_health, clean_bot = _sanitize_mapping_once(health), _sanitize_mapping_once(bot_control)
        raw_sections: dict[str, object] = dict(sections or {})
        raw_sections.setdefault("state", dict(state))
        sanitized_sections: dict[str, object] = {
            k: (dict(v) if isinstance(v, PreSanitizedJsonDict) else _sanitize_once(v)) for k, v in raw_sections.items()
        }
        sanitized_sections.setdefault("bot_control", clean_bot)
        provided_versions = section_versions or {}
        computed_versions = {
            k: str(provided_versions[k]) if k in provided_versions else compute_section_version(v, pre_sanitized=True)
            for k, v in sanitized_sections.items()
        }
        clean_state, section_keys = sanitized_sections.get("state"), set(sections or ())
        if isinstance(full_payload, Mapping):
            clean_full: dict[str, object] = {
                str(k): sanitized_sections[str(k)] if str(k) in section_keys else _sanitize_once(v)
                for k, v in full_payload.items()
            }
        else:
            clean_full = {
                **sanitized_sections,
                "ok": True,
                "health": clean_health,
                "bot_control": clean_bot,
                "state": clean_state,
            }

        with self._write_lock:
            prev = self._current
            next_gen = (prev.generation + 1) if prev is not None else 1
            if prev is not None and bot_control_seq is not None and prev.bot_control_seq > bot_control_seq:
                eff_bot, eff_bot_ts, eff_bot_seq = (
                    prev.bot_control,
                    prev.effective_bot_control_published_at,
                    prev.bot_control_seq,
                )
                if "bot_control" in prev.sections:
                    sanitized_sections["bot_control"] = prev.sections["bot_control"]
                if "bot_control" in prev.section_versions:
                    computed_versions["bot_control"] = prev.section_versions["bot_control"]
                if "bot_control" in prev.full_payload:
                    clean_full["bot_control"] = prev.full_payload["bot_control"]
            else:
                eff_bot, eff_bot_ts = MappingProxyType(clean_bot), ts
                eff_bot_seq = max(prev.bot_control_seq if prev is not None else 0, bot_control_seq or 0)
            snap = PublishedBridgeSnapshot(
                generation=next_gen,
                published_at=ts,
                health=MappingProxyType(clean_health),
                bot_control=eff_bot,
                state=MappingProxyType(clean_state if isinstance(clean_state, Mapping) else {}),
                sections=MappingProxyType(sanitized_sections),
                section_versions=MappingProxyType(computed_versions),
                hourly_production_history=_freeze_series(hourly_production_history),
                loot_recycle_hourly=_freeze_series(loot_recycle_hourly),
                full_payload=MappingProxyType(clean_full),
                bot_control_published_at=eff_bot_ts,
                bot_control_seq=eff_bot_seq,
            )
            if pre_warm_http is not None:
                snap.encode_full_dashboard_bytes(pre_warm_http[0], pre_warm_http[1])
            self._current = snap
            return snap

    def publish_section(
        self,
        section_name: str,
        value: object,
        *,
        version: str | None = None,
        published_at: float | None = None,
    ) -> PublishedBridgeSnapshot:
        """Atomically update a single named section while preserving all other section tokens."""
        return self.publish_sections(
            {section_name: value}, versions={section_name: version} if version else None, published_at=published_at
        )

    def publish_sections(
        self,
        updates: Mapping[str, object],
        *,
        versions: Mapping[str, str] | None = None,
        health_status: Mapping[str, object] | None = None,
        full_overrides: Mapping[str, object] | None = None,
        pre_warm_http: tuple[Mapping[str, str], Mapping[str, object] | None] | None = None,
        published_at: float | None = None,
        bot_control_seq: int | None = None,
    ) -> PublishedBridgeSnapshot:
        """Atomically update named sections while keeping `full_payload` synchronized."""
        ts = time.time() if published_at is None else float(published_at)
        sanitized_map: dict[str, Any] = {str(k): _sanitize_once(v) for k, v in updates.items()}
        clean_full_ov = {str(k): _sanitize_once(v) for k, v in (full_overrides or {}).items()}
        provided_versions = versions or {}
        token_map = {
            k: str(provided_versions[k]) if k in provided_versions else compute_section_version(v, pre_sanitized=True)
            for k, v in sanitized_map.items()
        }
        with self._write_lock:
            prev = self._current
            if prev is None:
                raise RuntimeError("Cannot update sections before publishing an initial snapshot.")
            next_sections, next_versions, next_full = (
                dict(prev.sections),
                dict(prev.section_versions),
                dict(prev.full_payload),
            )
            next_state, next_bot_control = prev.state, prev.bot_control
            next_bot_ts, next_bot_seq = prev.effective_bot_control_published_at, prev.bot_control_seq
            next_health = (
                _freeze_mapping(_sanitize_mapping_once(health_status), pre_sanitized=True)
                if health_status is not None
                else prev.health
            )
            for sname, sval in sanitized_map.items():
                if sname == "bot_control" and bot_control_seq is not None and prev.bot_control_seq > bot_control_seq:
                    continue
                next_sections[sname] = sval
                next_versions[sname] = token_map[sname]
                next_full[sname] = clean_full_ov.get(sname, sval)
                if sname == "state" and isinstance(sval, Mapping):
                    next_state = _freeze_mapping(sval, pre_sanitized=True)
                elif sname == "bot_control" and isinstance(sval, Mapping):
                    next_bot_control = _freeze_mapping(sval, pre_sanitized=True)
                    next_bot_ts, next_bot_seq = ts, max(prev.bot_control_seq, bot_control_seq or 0)
                elif sname == "health" and health_status is None and isinstance(sval, Mapping):
                    next_health = _freeze_mapping(sval, pre_sanitized=True)
            snap = PublishedBridgeSnapshot(
                generation=prev.generation + 1,
                published_at=ts,
                health=next_health,
                bot_control=next_bot_control,
                state=next_state,
                sections=MappingProxyType(next_sections),
                section_versions=MappingProxyType(next_versions),
                hourly_production_history=prev.hourly_production_history,
                loot_recycle_hourly=prev.loot_recycle_hourly,
                full_payload=MappingProxyType(next_full),
                bot_control_published_at=next_bot_ts,
                bot_control_seq=next_bot_seq,
            )
            if pre_warm_http is not None:
                snap.encode_full_dashboard_bytes(pre_warm_http[0], pre_warm_http[1])
            self._current = snap
            return snap


def build_dashboard_delta_response(
    snapshot: PublishedBridgeSnapshot,
    *,
    client_section_versions: Mapping[str, str] | None = None,
    since_minute_bucket: int | None = None,
    since_loot_hour: int | None = None,
    ui_dir: Path | None = None,
) -> PreSanitizedJsonDict:
    """Assemble a Phase 4.3 versioned dashboard response omitting unchanged sections."""
    client_versions = client_section_versions or {}
    unchanged: list[str] = []
    section_versions = dict(snapshot.section_versions)
    ui_assets = compute_ui_assets_state(ui_dir)
    payload: PreSanitizedJsonDict = PreSanitizedJsonDict(
        {
            "ok": True,
            "delta": bool(client_versions) or since_minute_bucket is not None or since_loot_hour is not None,
            "snapshot_generation": snapshot.generation,
            "published_at": snapshot.published_at,
            "server_boot_id": SERVER_BOOT_ID,
            **ui_assets,
            "health": dict(snapshot.health),
            "section_versions": section_versions,
            "unchanged_sections": unchanged,
        }
    )

    for sec_name in sorted(snapshot.sections):
        sec_ver = section_versions.get(sec_name, "")
        if client_versions.get(sec_name) == sec_ver:
            unchanged.append(sec_name)
        else:
            sec_val = snapshot.sections[sec_name]
            payload[sec_name] = dict(sec_val) if isinstance(sec_val, MappingProxyType) else sec_val

    if "bot_control" not in snapshot.sections:
        bot_ver = section_versions.get("bot_control") or compute_section_version(
            dict(snapshot.bot_control), pre_sanitized=True
        )
        section_versions.setdefault("bot_control", bot_ver)
        if client_versions.get("bot_control") == bot_ver:
            unchanged.append("bot_control")
        else:
            payload["bot_control"] = dict(snapshot.bot_control)

    payload["hourly_production_mode"] = "full" if since_minute_bucket is None else "delta"
    payload["hourly_production_history"] = [
        dict(row)
        for row in snapshot.hourly_production_history
        if since_minute_bucket is None or _extract_cursor(row, "minute_bucket") > since_minute_bucket
    ]
    payload["latest_minute_bucket"] = snapshot.latest_minute_bucket

    payload["loot_recycle_mode"] = "full" if since_loot_hour is None else "delta"
    payload["loot_recycle_hourly"] = [
        dict(row)
        for row in snapshot.loot_recycle_hourly
        if since_loot_hour is None or _extract_cursor(row, "hour_bucket") > since_loot_hour
    ]
    payload["latest_loot_hour"] = snapshot.latest_loot_hour
    return payload
