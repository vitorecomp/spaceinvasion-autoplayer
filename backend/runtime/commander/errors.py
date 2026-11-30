"""Error classifiers, rate-limit backoff, API reconnect polling, and safe scalar helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import logging
import math
from pathlib import Path
import re
import time
from typing import Protocol, runtime_checkable

import requests

from backend.core.coercion import cap_json_int, coerce_int, coerce_optional_int
from backend.core.env import get_env
from backend.core.planet_switch_hold import is_p0_escape_action, parse_planet_switch_hold_active
from backend.core.redaction import format_clean_error, redact_sensitive
from backend.core.restart_priority import (
    is_restart_hold_error_message,
    is_restart_hold_exempt_action,
    is_scheduled_ready_loop_hold_active,
)
from backend.runtime._logs_helpers import safe_summary_text
from backend.runtime.commander._types import (
    CAPTCHA_STOP_MARKERS,
    CONNECTION_REFUSED_MARKERS,
    DEFAULT_COMMANDER_COMMAND_TIMEOUT_S,
    LOOP_BOUNDARY_ERRORS,
    RATE_LIMIT_MARKERS,
    BotControlSnapshot,
    CommanderApiLike,
    LoopRuntimeState,
)
from backend.runtime.commander_client import GameApiError
from backend.runtime.reloader import discover_watch_paths

_RETRY_AFTER_PATTERNS: tuple[str, ...] = (
    r"(?:retry[-_ ]?after|cooldown(?:\s+active)?|wait(?:ing)?)\D{0,24}(\d+(?:\.\d+)?)\s*s?",
    r"(\d+(?:\.\d+)?)\s*s(?:ec(?:onds?)?)?\b",
)


def safe_finite_float(val: object) -> float | None:
    """Return ``float(val)`` when ``val`` is a finite int/float (excluding ``bool``), else ``None``."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def safe_cmd_int(val: object, default: int = 0) -> int:
    """Coerce ``val`` to a JSON-safe bounded integer."""
    return cap_json_int(coerce_int(val, default))


def safe_cmd_opt_int(val: object) -> int | None:
    """Coerce ``val`` to an optional JSON-safe bounded integer."""
    parsed = coerce_optional_int(val, None)
    if parsed is None:
        return None
    return cap_json_int(parsed)


def safe_cmd_str(val: object, default: str = "", *, cap: int = 1024) -> str:
    """Coerce ``val`` into a redacted, length-bounded text string."""
    if val is None:
        return default
    raw = safe_summary_text(val, default)
    red = redact_sensitive(raw)
    txt = red if isinstance(red, str) else safe_summary_text(red, default)
    return txt[:cap] if len(txt) > cap else txt


def compute_rate_limit_backoff(
    error_text: object,
    health_payload: Mapping[str, object] | None = None,
    *,
    min_backoff: float = 45.0,
) -> float | None:
    """Return backoff seconds (>= ``min_backoff``) when ``error_text`` or ``health_payload`` signals throttling."""
    low = safe_cmd_str(error_text).lower()
    is_rl = any(marker in low for marker in RATE_LIMIT_MARKERS) or (
        isinstance(health_payload, Mapping) and bool(health_payload.get("rate_limited"))
    )
    if not is_rl:
        return None

    min_f = safe_finite_float(min_backoff)
    base_min = min_f if (min_f is not None and min_f > 0) else 45.0
    candidates: list[float] = [min(3600.0, max(1.0, base_min))]
    if isinstance(health_payload, Mapping):
        ra = safe_finite_float(health_payload.get("retry_after"))
        if ra is not None and ra > 0:
            candidates.append(min(3600.0, ra))

    for pat in _RETRY_AFTER_PATTERNS:
        for match in re.finditer(pat, low, re.ASCII):
            try:
                val = float(match.group(1))
            except (ValueError, OverflowError):
                val = 0.0
            if math.isfinite(val) and val > 0:
                candidates.append(min(3600.0, val))
    return min(3600.0, max(candidates))


def is_captcha_error(
    error_text: object = "",
    *,
    bot_ctrl: Mapping[str, object] | None = None,
) -> bool:
    """Return True when an error message or ``/bot_status`` payload indicates a CAPTCHA / anti-bot or universe gate."""
    if isinstance(bot_ctrl, Mapping) and (
        bool(bot_ctrl.get("captcha_blocked")) or bool(bot_ctrl.get("universe_mismatch_blocked"))
    ):
        return True
    low = safe_cmd_str(error_text).lower()
    if "this database belongs to universe" in low:
        return True
    return any(marker in low for marker in CAPTCHA_STOP_MARKERS)


def is_galaxy_scan_busy_error(
    error_text: object = "",
    *,
    bot_ctrl: Mapping[str, object] | None = None,
) -> bool:
    """Return True when ``/bot_status`` or an API response indicates an active galaxy scan is blocking actions."""
    if (
        isinstance(bot_ctrl, Mapping)
        and bool(bot_ctrl.get("galaxy_scan_blocking"))
        and not bool(bot_ctrl.get("p0_escape_flight_ready", False))
    ):
        return True
    low = safe_cmd_str(error_text).lower()
    return "galaxy scan in progress" in low or "galaxy sweep in progress" in low


def is_restart_hold_error(error_text: object = "") -> bool:
    """Return True when an API error indicates a scheduled-restart priority hold rejection."""
    return is_restart_hold_error_message(safe_cmd_str(error_text))


def is_connection_refused_error(exc: BaseException, exc_txt: str = "") -> bool:
    """Return True when an error indicates the local API server is restarting or unreachable."""
    if isinstance(exc, requests.exceptions.ConnectionError):
        return True
    low = (exc_txt or safe_cmd_str(exc)).lower()
    return any(marker in low for marker in CONNECTION_REFUSED_MARKERS)


def wait_for_api_reconnect(
    api: CommanderApiLike,
    *,
    max_wait_s: float = 6.0,
    poll_s: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Poll ``api.health()`` briefly while the local API restarts (e.g. hot-reload)."""
    step_s = max(0.05, min(1.0, float(poll_s)))
    bounded_wait = max(0.1, min(15.0, float(max_wait_s)))
    max_attempts = max(1, min(20, int(math.ceil(bounded_wait / step_s))))
    deadline = monotonic_fn() + bounded_wait
    for attempt in range(max_attempts):
        if attempt > 0:
            sleep_fn(step_s)
        try:
            health_payload = api.health()
            if isinstance(health_payload, Mapping):
                return True
        except StopIteration:
            return False
        except LOOP_BOUNDARY_ERRORS:
            health_payload = {}
        if monotonic_fn() >= deadline:
            break
    return False


def resolve_commander_command_timeout(
    cli_value: object = None,
    *,
    default: float = DEFAULT_COMMANDER_COMMAND_TIMEOUT_S,
) -> float:
    """Resolve action command timeout from CLI flag, env override, or safe default."""
    cli_f = safe_finite_float(cli_value)
    if cli_f is not None and cli_f > 0.0:
        return max(5.0, min(3600.0, cli_f))
    raw_env = get_env("SPACEINVASION_COMMANDER_COMMAND_TIMEOUT", "").strip()
    if raw_env and raw_env.isascii():
        try:
            env_f = float(raw_env)
        except (TypeError, ValueError, OverflowError):
            env_f = 0.0
        if math.isfinite(env_f) and env_f > 0.0:
            return max(5.0, min(3600.0, env_f))
    return max(5.0, min(3600.0, float(default)))


def recover_alive_api_timeout(
    api: CommanderApiLike,
    rt_state: LoopRuntimeState,
    *,
    exc_txt: str,
    tick_s: str,
    eff_min_interval_s: float,
    logger: logging.Logger,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> bool:
    """Confirm the API process is alive after a client read timeout and wait briefly for lock release."""
    try:
        h_raw = api.health()
    except LOOP_BOUNDARY_ERRORS:
        return False
    if not isinstance(h_raw, Mapping) or not bool(h_raw.get("ok")):
        return False
    deadline = monotonic_fn() + min(30.0, max(15.0, float(eff_min_interval_s)))
    for _ in range(60):
        if not bool(h_raw.get("busy")) or monotonic_fn() >= deadline:
            break
        sleep_fn(0.5)
        try:
            h_raw = api.health()
        except LOOP_BOUNDARY_ERRORS:
            return False
        if not isinstance(h_raw, Mapping) or not bool(h_raw.get("ok")):
            return False
    rt_state.fast_recovery_after_timeout = True
    logger.warning(
        "[CMD tick %s] API request timed out (%s), but API is alive; resuming next tick without full resync.",
        tick_s,
        format_clean_error(exc_txt),
    )
    return True


def discover_commander_watch_paths(repo_root: Path, entrypoint: Path) -> tuple[Path, ...]:
    """Return all watched files and package directories for commander hot-reload."""
    discovered = discover_watch_paths(
        repo_root,
        entrypoints=(entrypoint.resolve(),),
        packages=("core", "combat", "planner"),
        extra_files=(
            repo_root / "backend/__init__.py",
            repo_root / "backend/runtime/commander_client.py",
            repo_root / "backend/runtime/logs.py",
            repo_root / "backend/runtime/reloader.py",
        ),
    )
    watch_dirs = (
        repo_root / "backend/core",
        repo_root / "backend/combat",
        repo_root / "backend/planner",
        repo_root / "backend/runtime/commander",
    )
    return (*discovered, *watch_dirs)


@runtime_checkable
class _BotControlProvider(Protocol):
    def get_bot_control(self) -> Mapping[str, object]: ...


@runtime_checkable
class _AutomationScopeProvider(Protocol):
    def automation_scope(self) -> contextlib.AbstractContextManager[None]: ...


def is_bot_control_stopped(bot_ctrl: Mapping[str, object]) -> bool:
    """Return True when `/bot_status` shows pause, CAPTCHA, login, or restart gating."""
    br_raw = bot_ctrl.get("browser_restart")
    br_busy = bool(bot_ctrl.get("browser_restart_in_progress", False)) or (
        isinstance(br_raw, Mapping) and bool(br_raw.get("in_progress"))
    )
    return (
        bool(bot_ctrl.get("paused"))
        or is_captcha_error(bot_ctrl.get("captcha_message"), bot_ctrl=bot_ctrl)
        or bool(bot_ctrl.get("login_blocked"))
        or br_busy
    )


def is_browser_restart_priority_holding(bot_ctrl: Mapping[str, object] | None) -> bool:
    """Return True when `/bot_status` signals a due scheduled restart holds non-exempt admission."""
    if not isinstance(bot_ctrl, Mapping) or is_bot_control_stopped(bot_ctrl):
        return False
    br = bot_ctrl.get("browser_restart")
    if not isinstance(br, Mapping):
        return False
    if bool(br.get("priority_hold_active")):
        return True
    return bool(is_scheduled_ready_loop_hold_active() and br.get("enabled") and br.get("scheduled_ready"))


def classify_control_stop(
    api: object,
    *,
    logger: logging.Logger | None = None,
    action: object | None = None,
) -> str | None:
    """Return `'paused'` or `'restart_hold'` when automation is stopped, gated, or held, else `None`."""
    if not isinstance(api, _BotControlProvider):
        return None
    bot_ctrl = api.get_bot_control()
    if not isinstance(bot_ctrl, Mapping):
        return None
    if is_bot_control_stopped(bot_ctrl):
        if logger is not None:
            logger.info("[CMD] Pause or control gate active; stopping before next browser action.")
        return "paused"
    if action is not None and not is_p0_escape_action(action):
        hold_active, hold_kind, _rem = parse_planet_switch_hold_active(bot_ctrl)
        if hold_active:
            if logger is not None:
                logger.info("[CMD] Planet switch hold (%s) active; deferring non-P0 action.", hold_kind)
            return "paused"
    if is_browser_restart_priority_holding(bot_ctrl) and not is_restart_hold_exempt_action(action):
        if logger is not None:
            logger.info("[CMD] Scheduled browser restart priority hold active; deferring non-exempt browser action.")
        return "restart_hold"
    return None


def is_automation_paused_or_gated(
    api: object,
    *,
    logger: logging.Logger | None = None,
    action: object | None = None,
) -> bool:
    """Poll `/bot_status` and return True if automation is paused, gated, or held (non-P0)."""
    return classify_control_stop(api, logger=logger, action=action) is not None


def enter_automation_scope(api: object) -> contextlib.AbstractContextManager[None]:
    """Return a context manager tagging outbound client commands when supported by `api`."""
    if isinstance(api, _AutomationScopeProvider):
        return api.automation_scope()
    return contextlib.nullcontext()


def maybe_run_hold_hostile_home_check(
    api: CommanderApiLike,
    snapshot: BotControlSnapshot,
    rt_state: LoopRuntimeState,
    *,
    run_loop: bool,
    monotonic_fn: Callable[[], float],
    logger: logging.Logger,
) -> tuple[bool, float | None]:
    """Run periodic `home_check` during a pure planet-switch hold; return `(saw_attack, sleep_cap)`."""
    blocked_other = (
        snapshot.p0_escape_flight_ready
        or snapshot.captcha_blocked
        or snapshot.login_blocked
        or snapshot.browser_restart_in_progress
        or (run_loop and snapshot.paused)
        or snapshot.galaxy_scan_blocking
        or not snapshot.home_observation_known
    )
    if not snapshot.planet_switch_hold_active or blocked_other:
        return False, None
    cadence = 55.0 if snapshot.enemy_spy_watch_active else 60.0
    obs_age = snapshot.seconds_since_last_valid_home_observation
    now_m = monotonic_fn()
    if (obs_age is None or obs_age >= cadence) and (
        rt_state.last_hold_home_check_at <= 0.0 or (now_m - rt_state.last_hold_home_check_at) >= cadence
    ):
        rt_state.last_hold_home_check_at = now_m
        try:
            home_res = api.send_command({"command": "home_check"})
        except (requests.RequestException, GameApiError) as hc_exc:
            if is_captcha_error(safe_cmd_str(hc_exc)):
                raise
            logger.debug("Hold hostile-watch home_check failed: %s", format_clean_error(hc_exc))
            return False, None
        return isinstance(home_res, Mapping) and bool(home_res.get("hostile_attack")), None
    if obs_age is not None and obs_age < cadence:
        return False, max(2.0, cadence - obs_age)
    return False, None
