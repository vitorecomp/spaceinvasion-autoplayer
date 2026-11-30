"""Low-level CDP shutdown, sentinel files, and container reopen helpers for browser restarts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import logging
from pathlib import Path
import time
import urllib.error
import urllib.request

from backend.core.bounded_poll import run_bounded_poll
from backend.core.browser_restart import sanitize_account_filename
from backend.parsing.models import GameState
from backend.session._browser_driver import BROWSER_DOM_ERRORS, _resolve_cdp_host, finite_bounded_timeout
from backend.session.auth import SpaceInvasionAuthError
from backend.session.browser import DEFAULT_DEBUG_HOST, DEFAULT_DEBUG_PORT, is_debug_port_open
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    call_with_optional_priority,
    invalidate_client_shell_cache,
)

_LOGGER = logging.getLogger(__name__)


def restart_sentinel_paths(sessions_dir: Path, account: str) -> tuple[Path, Path]:
    """Return `(req_path, boot_id_path)` inside per-instance `sessions_dir`."""
    safe_acct = sanitize_account_filename(account)
    return (
        sessions_dir / f".browser_restart_{safe_acct}.req",
        sessions_dir / f".browser_container_boot_id_{safe_acct}",
    )


def read_browser_container_boot_id(boot_id_path: Path) -> str | None:
    """Read the entrypoint's current container boot UUID if present."""
    try:
        if not boot_id_path.is_file():
            return None
        val = boot_id_path.read_text(encoding="utf-8").strip()
        return val or None
    except OSError:
        return None


def write_browser_restart_sentinel(
    req_path: Path,
    *,
    account: str,
    reason: str,
    boot_id_before: str | None,
    ts: float,
) -> None:
    """Write the per-instance restart sentinel consumed by `docker/browser-entrypoint.sh`."""
    req_path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(
        {
            "account": sanitize_account_filename(account),
            "reason": str(reason or "scheduled"),
            "boot_id_before": boot_id_before,
            "requested_at": round(float(ts), 3),
        },
        sort_keys=True,
        allow_nan=False,
    )
    req_path.write_text(f"{body}\n", encoding="utf-8")


def clear_browser_restart_sentinel(req_path: Path) -> None:
    """Remove any unconsumed `.browser_restart_*.req` sentinel cleanly."""
    try:
        req_path.unlink(missing_ok=True)
    except OSError:
        _LOGGER.debug("Failed removing stale restart sentinel %s", req_path, exc_info=True)


def read_cdp_version_info(
    port: int = DEFAULT_DEBUG_PORT,
    host: str = DEFAULT_DEBUG_HOST,
    timeout: float = 2.0,
) -> dict[str, str] | None:
    """Fetch Chrome DevTools `/json/version` metadata or return `None` when unreachable."""
    if isinstance(port, bool) or not isinstance(port, int) or port <= 0 or port > 65535:
        return None
    safe_timeout = finite_bounded_timeout(timeout, default=2.0, min_val=0.1, max_val=30.0)
    resolved_host = _resolve_cdp_host(host, DEFAULT_DEBUG_HOST)
    try:
        with urllib.request.urlopen(f"http://{resolved_host}:{port}/json/version", timeout=safe_timeout) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    return {str(k): str(v) for k, v in parsed.items() if v is not None}


def close_browser_via_client_cdp(client: object) -> bool:
    """Close Chromium cleanly via DevTools `Browser.close` on an attached `GameBrowserClient`."""
    close_cdp_fn = getattr(client, "close_browser_via_cdp", None)
    if callable(close_cdp_fn):
        if bool(close_cdp_fn()):
            return True
    driver = getattr(client, "driver", None)
    exec_cdp = getattr(driver, "execute_cdp_cmd", None)
    if callable(exec_cdp):
        try:
            exec_cdp("Browser.close", {})
        except (*SELENIUM_NAV_ERRORS, *BROWSER_DOM_ERRORS) as exc:
            _LOGGER.debug("CDP Browser.close terminated socket during shutdown: %s", exc)
        return True
    raise SpaceInvasionAuthError("Attached browser driver does not support CDP Browser.close.")


def wait_for_browser_restart_reopen(
    *,
    host: str,
    port: int,
    pre_ws_url: str,
    pre_boot_id: str | None,
    req_path: Path,
    boot_id_path: Path,
    pre_port_open: bool = True,
    timeout_s: float = 90.0,
    poll_s: float = 0.5,
    port_open_fn: Callable[[int, str], bool] | None = None,
    version_fn: Callable[[int, str], dict[str, str] | None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, bool, str]:
    """Wait for Chromium/container bounce after `Browser.close` and detect whether container restarted."""
    eff_port_fn = port_open_fn or (lambda p, h: is_debug_port_open(p, h, timeout=1.0))
    eff_ver_fn = version_fn or (lambda p, h: read_cdp_version_info(p, h, timeout=1.5))
    saw_drop = [not pre_port_open]

    def _step() -> tuple[bool, tuple[bool, bool, str]]:
        cur_boot = read_browser_container_boot_id(boot_id_path)
        boot_changed = bool(cur_boot and cur_boot != pre_boot_id)
        ver = eff_ver_fn(port, host)
        port_up = bool(eff_port_fn(port, host)) if port_open_fn is not None else (ver is not None)
        if not port_up:
            saw_drop[0] = True
            return False, (False, False, "")
        cur_ws = str(ver.get("webSocketDebuggerUrl") or "") if isinstance(ver, Mapping) else ""
        ws_changed = bool(pre_ws_url and cur_ws and cur_ws != pre_ws_url)
        if saw_drop[0] or ws_changed or boot_changed:
            return True, (True, (not req_path.exists()) and boot_changed, "")
        return False, (False, False, "")

    res, timed_out = run_bounded_poll(
        _step,
        timeout_s=max(1.0, float(timeout_s)),
        poll_s=max(0.01, float(poll_s)),
        min_timeout_s=1.0,
        max_timeout_s=120.0,
        wait_label="browser_restart.wait_port_reopen",
        clock_fn=monotonic_fn,
        sleep_fn=sleep_fn,
        emit_timeout_event=True,
    )
    if not timed_out and res is not None:
        return res
    return False, False, f"Timed out after {int(timeout_s)}s waiting for browser debug port {host}:{port} to reopen."


def verify_client_game_ready(client: object) -> tuple[GameState, str | None]:
    """Confirm game frames (`ensure_in_game`) and non-empty `planets` after browser recovery."""
    invalidate_client_shell_cache(client)
    ensure_fn = getattr(client, "ensure_in_game", None)
    if callable(ensure_fn):
        call_with_optional_priority(ensure_fn, priority="interactive")
    read_planets_fn = getattr(client, "read_planets_overview", None)
    if callable(read_planets_fn):
        snap = call_with_optional_priority(read_planets_fn, refresh=False, priority="interactive")
    else:
        read_full_fn = getattr(client, "read_full_snapshot", None)
        if not callable(read_full_fn):
            raise SpaceInvasionAuthError("Attached browser client cannot verify planets after restart.")
        snap = call_with_optional_priority(
            read_full_fn,
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            return_home=False,
            priority="interactive",
        )
    if not isinstance(snap, GameState) or not snap.planets:
        raise SpaceInvasionAuthError("Browser restart recovery returned empty planet list.")
    cur_url: str | None = None
    driver = getattr(client, "driver", None)
    raw_url = getattr(driver, "current_url", None) if driver is not None else getattr(client, "current_url", None)
    if isinstance(raw_url, str) and raw_url.strip():
        cur_url = raw_url.strip()
    return snap, cur_url


__all__ = [
    "clear_browser_restart_sentinel",
    "close_browser_via_client_cdp",
    "read_browser_container_boot_id",
    "read_cdp_version_info",
    "restart_sentinel_paths",
    "verify_client_game_ready",
    "wait_for_browser_restart_reopen",
    "write_browser_restart_sentinel",
]
