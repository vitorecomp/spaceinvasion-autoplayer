"""Atomic local-file marker for in-flight browser commands and `unclean_shutdown` boot detection."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from backend.core.browser_restart import sanitize_account_filename
from backend.core.model import PlannedAction
from backend.core.redaction import redact_text
from backend.runtime.bridge._helpers import (
    SERVER_BOOT_ID,
    bounded_api_str,
    safe_api_float,
    safe_api_int,
)
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge._shutdown_state import get_shutdown_state
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

if TYPE_CHECKING:
    from backend.runtime.bridge._context import BridgeContext

_LOGGER = logging.getLogger(__name__)

EVENT_UNCLEAN_SHUTDOWN: str = "unclean_shutdown"
INFLIGHT_BROWSER_CMD_MARKER_PREFIX: str = ".inflight_browser_cmd_"


@runtime_checkable
class _MarkerPathCtx(Protocol):
    account: str
    sessions_dir: Path
    resolved_postgres_url: str
    db: object
    db_closed: bool


def resolve_inflight_marker_path(ctx: object) -> Path | None:
    """Return the per-account/per-DB atomic marker file path (never writing inside repo working tree)."""
    if not isinstance(ctx, _MarkerPathCtx) or ctx.db is None:
        return None
    acct = sanitize_account_filename(ctx.account)
    db_key = str(ctx.resolved_postgres_url or "")
    db_hash = hashlib.sha256(db_key.encode("utf-8")).hexdigest()[:12]
    sess_dir = Path(ctx.sessions_dir)
    base_dir = sess_dir if sess_dir.is_absolute() else (Path(tempfile.gettempdir()) / "spaceinvasion_inflight")
    return base_dir / f"{INFLIGHT_BROWSER_CMD_MARKER_PREFIX}{acct}_{db_hash}.json"


def persist_marker_best_effort(ctx: object, payload: Mapping[str, object] | None) -> None:
    """Atomically write or unlink the local in-flight browser command marker without touching PG `meta`."""
    path = resolve_inflight_marker_path(ctx)
    if path is None:
        return
    if payload is None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.debug("Failed to remove inflight browser command marker", exc_info=True)
        return
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    except (OSError, ValueError, TypeError):
        _LOGGER.debug("Failed to persist inflight browser command marker", exc_info=True)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_marker_file(path: Path) -> dict[str, object] | None:
    try:
        if not path.is_file():
            return None
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        loaded = json.loads(raw_text)
    except (ValueError, TypeError):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    if not isinstance(loaded, Mapping):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return {str(k): v for k, v in loaded.items()}


def clean_marker_field(raw: object, *, max_len: int = 160) -> str:
    """Return a bounded, redacted string suitable for shutdown telemetry."""
    txt = bounded_api_str(raw, default="")
    red = redact_text(txt) if txt else ""
    return red[:max_len]


def build_marker_payload(
    *,
    command: str,
    action_kind: str = "",
    planet_coords: str = "",
    target_name: str = "",
    dry_run: bool = False,
    started_ts: float | None = None,
) -> dict[str, object]:
    """Build the redacted JSON marker persisted while a browser command is in flight."""
    now_ts = round(time.time(), 3) if started_ts is None else round(float(started_ts), 3)
    out: dict[str, object] = {
        "command": clean_marker_field(command or "unknown", max_len=64),
        "boot_id": SERVER_BOOT_ID,
        "pid": os.getpid(),
        "started_ts": now_ts,
        "dry_run": bool(dry_run),
    }
    if action_kind:
        out["action_kind"] = clean_marker_field(action_kind, max_len=64)
    if planet_coords:
        out["planet_coords"] = clean_marker_field(planet_coords, max_len=32)
    if target_name:
        out["target_name"] = clean_marker_field(target_name, max_len=160)
    return out


def _format_unclean_marker_label(marker: Mapping[str, object]) -> str:
    cmd = clean_marker_field(marker.get("command") or "unknown", max_len=64)
    kind = clean_marker_field(marker.get("action_kind") or "", max_len=64)
    coords = clean_marker_field(marker.get("planet_coords") or "", max_len=32)
    target = clean_marker_field(marker.get("target_name") or "", max_len=160)
    parts = [p for p in (kind, f"[{coords}]" if coords else "", target) if p]
    return f"{cmd} ({' '.join(parts)})" if parts else cmd


def check_and_emit_unclean_shutdown_event(ctx: BridgeContext) -> bool:
    """On boot, emit one `unclean_shutdown` runtime event if the prior process left a browser marker."""
    if ctx.db is None or ctx.db_closed or is_universe_mismatch_blocked(ctx):
        return False
    path = resolve_inflight_marker_path(ctx)
    if path is None:
        return False
    raw = _read_marker_file(path)
    if raw is None or not str(raw.get("command") or "").strip():
        return False

    now_ts = time.time()
    started_ts = safe_api_float(raw.get("started_ts"), 0.0)
    age_s = round(max(0.0, now_ts - started_ts), 3) if started_ts > 0.0 else None
    label = _format_unclean_marker_label(raw)
    details: dict[str, object] = {
        "command": clean_marker_field(raw.get("command") or "unknown", max_len=64),
        "action_kind": clean_marker_field(raw.get("action_kind") or "", max_len=64),
        "planet_coords": clean_marker_field(raw.get("planet_coords") or "", max_len=32),
        "target_name": clean_marker_field(raw.get("target_name") or "", max_len=160),
        "dry_run": bool(raw.get("dry_run", False)),
        "previous_boot_id": clean_marker_field(raw.get("boot_id") or "", max_len=32),
        "previous_pid": safe_api_int(raw.get("pid"), 0) or None,
        "started_ts": started_ts or None,
        "age_seconds": age_s,
    }
    msg = f"Previous API process ended uncleanly while executing {label}"
    recorded = record_runtime_event(
        ctx,
        EVENT_UNCLEAN_SHUTDOWN,
        source="bridge",
        message=msg,
        details=details,
        ts=now_ts,
    )
    persist_marker_best_effort(ctx, None)
    return recorded


def update_inflight_browser_command(
    ctx: BridgeContext,
    *,
    command: str | None = None,
    action_kind: str = "",
    planet_coords: str = "",
    target_name: str = "",
    dry_run: bool | None = None,
) -> None:
    """Enrich the active browser command marker with concrete action details before Selenium executes."""
    st = get_shutdown_state(ctx, create=True)
    if st is None:
        return
    cur_tid = threading.get_ident()
    with st.lock:
        if st.active_browser_cmd is not None and st.active_browser_tid == cur_tid:
            started_ts = safe_api_float(st.active_browser_cmd.get("started_ts"), time.time())
            eff_cmd = command or str(st.active_browser_cmd.get("command") or "unknown")
            eff_dry = bool(st.active_browser_cmd.get("dry_run", False)) if dry_run is None else bool(dry_run)
        else:
            started_ts = time.time()
            eff_cmd = command or "execute_action"
            eff_dry = bool(dry_run) if dry_run is not None else False
        payload = build_marker_payload(
            command=eff_cmd,
            action_kind=action_kind,
            planet_coords=planet_coords,
            target_name=target_name,
            dry_run=eff_dry,
            started_ts=started_ts,
        )
        st.active_browser_cmd = payload
        st.active_browser_tid = cur_tid
        st.active_marker_cleared = False
        st.active_done_ev.clear()
    persist_marker_best_effort(ctx, payload)


def update_inflight_browser_action(
    ctx: BridgeContext,
    command: str,
    planned: PlannedAction,
    *,
    dry_run: bool,
) -> None:
    """Update the active browser marker from a concrete `PlannedAction` before Selenium dispatch."""
    update_inflight_browser_command(
        ctx,
        command=command,
        action_kind=planned.kind,
        planet_coords=planned.planet_coords,
        target_name=planned.target_name,
        dry_run=dry_run,
    )


def clear_browser_command_marker(
    ctx: object,
    *,
    persist_clear: bool = True,
    release_active: bool = False,
) -> None:
    """Remove the local marker file once recorded, and optionally release the in-flight drain latch."""
    st = get_shutdown_state(ctx, create=False)
    if st is None:
        return
    cur_tid = threading.get_ident()
    need_clear = False
    with st.lock:
        if st.active_browser_tid not in (None, cur_tid):
            return
        if persist_clear and not st.active_marker_cleared:
            st.active_marker_cleared = True
            need_clear = True
        if release_active:
            st.active_browser_cmd = None
            st.active_browser_tid = None
            st.active_marker_cleared = True
            st.active_done_ev.set()
    if need_clear:
        persist_marker_best_effort(ctx, None)


@contextmanager
def browser_command_marker_scope(
    ctx: object,
    *,
    command: str,
    dry_run: bool = False,
) -> Iterator[None]:
    """Track one active browser command on `ctx`, persisting an atomic local marker until cleared/done."""
    st = get_shutdown_state(ctx, create=True)
    if st is None:
        yield
        return
    cur_tid = threading.get_ident()
    with st.lock:
        if st.active_browser_cmd is not None and st.active_browser_tid == cur_tid:
            nested = True
        else:
            nested = False
            payload = build_marker_payload(command=command, dry_run=dry_run)
            st.active_browser_cmd = payload
            st.active_browser_tid = cur_tid
            st.active_marker_cleared = False
            st.active_done_ev.clear()
    if nested:
        yield
        return
    persist_marker_best_effort(ctx, payload)
    try:
        yield
    finally:
        clear_browser_command_marker(ctx, persist_clear=True, release_active=True)


__all__ = [
    "EVENT_UNCLEAN_SHUTDOWN",
    "INFLIGHT_BROWSER_CMD_MARKER_PREFIX",
    "browser_command_marker_scope",
    "build_marker_payload",
    "check_and_emit_unclean_shutdown_event",
    "clean_marker_field",
    "clear_browser_command_marker",
    "persist_marker_best_effort",
    "resolve_inflight_marker_path",
    "update_inflight_browser_action",
    "update_inflight_browser_command",
]
