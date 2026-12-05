"""ChromeDriver process/timeout management and Selenium runtime fallbacks."""

from __future__ import annotations

from collections.abc import Callable
import ipaddress
import logging
import math
import os
from pathlib import Path
import socket
import subprocess
from typing import Any, Optional

from backend.core.redaction import redact_sensitive
from backend.session._driver_process import (
    build_managed_chrome_service as _build_managed_service,
)
from backend.session._driver_process import (
    reap_tracked_driver_procs,
    terminate_proc_bounded,
    tracked_driver_proc_count,
    untrack_driver_service_proc,
)
from backend.session.auth import SpaceInvasionAuthError

_LOGGER = logging.getLogger(__name__)
_REAL_POPEN = subprocess.Popen


class _FallbackNoSuchElementError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


class _FallbackWebDriverError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


class _FallbackInvalidSessionError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


class _FallbackNoSuchWindowError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


class _FallbackTimeoutError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


class _FallbackStaleElementError(RuntimeError):
    """Fallback exception when Selenium is not installed."""


try:
    from selenium import webdriver
    from selenium.common.exceptions import (
        ElementClickInterceptedException,
        ElementNotInteractableException,
        InvalidSessionIdException,
        JavascriptException,
        NoSuchElementException,
        NoSuchFrameException,
        NoSuchWindowException,
        StaleElementReferenceException,
        TimeoutException,
        UnexpectedAlertPresentException,
        WebDriverException,
    )
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.chrome.service import Service as ChromeService
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys

    _SELENIUM_AVAILABLE = True
except ImportError:  # pragma: no cover - guarded at runtime
    webdriver = None  # type: ignore[assignment]
    ChromeOptions = None  # type: ignore[assignment,misc]
    ChromeService = None  # type: ignore[assignment,misc]
    By = None  # type: ignore[assignment,misc]
    Keys = None  # type: ignore[assignment,misc]
    NoSuchElementException = _FallbackNoSuchElementError  # type: ignore[assignment,misc]
    NoSuchFrameException = _FallbackNoSuchElementError  # type: ignore[assignment,misc]
    WebDriverException = _FallbackWebDriverError  # type: ignore[assignment,misc]
    JavascriptException = _FallbackWebDriverError  # type: ignore[assignment,misc]
    InvalidSessionIdException = _FallbackInvalidSessionError  # type: ignore[assignment,misc]
    NoSuchWindowException = _FallbackNoSuchWindowError  # type: ignore[assignment,misc]
    TimeoutException = _FallbackTimeoutError  # type: ignore[assignment,misc]
    StaleElementReferenceException = _FallbackStaleElementError  # type: ignore[assignment,misc]
    ElementClickInterceptedException = _FallbackWebDriverError  # type: ignore[assignment,misc]
    ElementNotInteractableException = _FallbackWebDriverError  # type: ignore[assignment,misc]
    UnexpectedAlertPresentException = _FallbackWebDriverError  # type: ignore[assignment,misc]
    _SELENIUM_AVAILABLE = False


BROWSER_DOM_ERRORS: tuple[type[BaseException], ...] = (
    WebDriverException,
    NoSuchElementException,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    TimeoutError,
)


def _prepare_profile_dir(profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)
    if profile_dir.parent.name in (".browser_profile", "browser_profile"):
        os.chmod(profile_dir.parent, 0o700)


def _resolve_cdp_host(host: str, default_host: str = "127.0.0.1") -> str:
    """Resolve non-IP container hostnames (e.g. `browser`) to IPv4 so Chrome CDP accepts the `Host:` header."""
    raw = str(host or default_host).strip() or "127.0.0.1"
    if raw in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        return raw
    try:
        ipaddress.ip_address(raw)
        return raw
    except ValueError:
        pass
    try:
        return socket.gethostbyname(raw)
    except OSError:
        return raw


def finite_bounded_timeout(raw: object, *, default: float, min_val: float = 0.05, max_val: float = 300.0) -> float:
    if raw is None or isinstance(raw, (bool, dict, list, tuple, set, frozenset)):
        return default
    coerced: object = bytes(raw).decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    if isinstance(coerced, str):
        s = coerced.strip()
        if not s or not s.isascii():
            return default
        coerced = s
    if not isinstance(coerced, (int, float, str)):
        return default
    try:
        val = float(coerced)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(val):
        return default
    return max(min_val, min(max_val, val))


_finite_bounded_timeout = finite_bounded_timeout


_TERMINATE_GRACE_SECONDS: float = 5.0


def _terminate_or_kill_process(proc: Optional[subprocess.Popen[Any]]) -> None:
    """Terminate a child process and escalate to SIGKILL + wait so no orphan/ResourceWarning leaks."""
    terminate_proc_bounded(proc, grace_seconds=float(_TERMINATE_GRACE_SECONDS))


def safe_browser_err(exc: BaseException) -> str:
    res = redact_sensitive(exc)
    if isinstance(res, str):
        return res
    return f"<{type(exc).__name__}>"


_safe_browser_err = safe_browser_err


def configure_driver_timeouts(driver: Any, timeout: float) -> None:
    """Apply finite page-load, script, and WebDriver HTTP command timeouts."""
    bounded = finite_bounded_timeout(timeout, default=25.0, min_val=15.0, max_val=300.0)
    driver.set_page_load_timeout(bounded)
    set_script = getattr(driver, "set_script_timeout", None)
    if callable(set_script):
        try:
            set_script(bounded)
        except BROWSER_DOM_ERRORS as exc:
            _LOGGER.debug("set_script_timeout failed: %s", exc)
    executor = getattr(driver, "command_executor", None)
    if executor is not None and "unittest.mock" not in type(executor).__module__:
        cmd_timeout = max(20.0, min(60.0, bounded + 10.0))
        client_cfg = getattr(executor, "_client_config", None)
        if client_cfg is not None and hasattr(client_cfg, "timeout"):
            try:
                client_cfg.timeout = cmd_timeout
                old_conn = getattr(executor, "_conn", None)
                get_mgr = getattr(executor, "_get_connection_manager", None)
                if callable(get_mgr):
                    clear_fn = getattr(old_conn, "clear", None)
                    if old_conn is not None and callable(clear_fn):
                        try:
                            clear_fn()
                        except BROWSER_DOM_ERRORS as exc:
                            _LOGGER.debug("Failed clearing old urllib3 pool: %s", exc)
                    executor._conn = get_mgr()
            except BROWSER_DOM_ERRORS as exc:
                _LOGGER.debug("Failed applying command_executor timeout: %s", exc)


_configure_driver_timeouts = configure_driver_timeouts


def _close_driver_executor(driver: Any) -> None:
    """Release urllib3 pools on Selenium's command executor so sockets do not linger in CLOSE-WAIT."""
    executor = getattr(driver, "command_executor", None)
    if executor is None or "unittest.mock" in type(executor).__module__:
        return
    close_fn = getattr(executor, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except BROWSER_DOM_ERRORS as exc:
            _LOGGER.debug("command_executor.close() failed: %s", exc)


def _stop_service_process(service: Any) -> None:
    """Stop a ChromeDriver service and force-reap its child process if it ignores shutdown."""
    if service is None:
        return
    proc = getattr(service, "process", None)
    stop_fn = getattr(service, "stop", None)
    if callable(stop_fn):
        try:
            stop_fn()
        except BROWSER_DOM_ERRORS as exc:
            _LOGGER.debug("ChromeService.stop() failed: %s", exc)
    if isinstance(proc, _REAL_POPEN):
        _terminate_or_kill_process(proc)
        untrack_driver_service_proc(proc)


_RECOVERABLE_DOM_ERRORS: tuple[type[BaseException], ...] = (
    NoSuchElementException,
    NoSuchFrameException,
    StaleElementReferenceException,
    ElementClickInterceptedException,
    ElementNotInteractableException,
    UnexpectedAlertPresentException,
    JavascriptException,
    TimeoutException,
)
_FATAL_TRANSPORT_MARKERS: tuple[str, ...] = (
    "invalid session id",
    "session deleted",
    "not connected to devtools",
    "chrome not reachable",
    "unable to discover open window",
    "target window already closed",
    "disconnected",
    "connection refused",
    "connection reset",
    "connection aborted",
    "maxretryerror",
    "remotedisconnected",
    "protocolerror",
    "broken pipe",
    "eof occurred in violation",
)


def build_chrome_service_managed(executable_path: Optional[str] = None, *, service_cls: Any = None) -> Any:
    """Return a `ChromeService` guarded by `si-driver-owner` `PR_SET_PDEATHSIG` and fast shutdown."""
    eff_cls = ChromeService if service_cls is None else service_cls
    return _build_managed_service(eff_cls, executable_path, grace_seconds=min(1.0, float(_TERMINATE_GRACE_SECONDS)))


def is_attached_driver_alive(driver: object) -> bool:
    """Return True when the attached WebDriver subprocess and browser session are still responsive."""
    if driver is None:
        return False
    svc = getattr(driver, "service", None)
    proc = getattr(svc, "process", None) if svc is not None else None
    if isinstance(proc, _REAL_POPEN) and proc.poll() is not None:
        return False
    try:
        handles = driver.window_handles  # type: ignore[attr-defined]
    except AttributeError:
        try:
            _ = driver.current_url  # type: ignore[attr-defined]
            return True
        except BROWSER_DOM_ERRORS:
            return False
    except BROWSER_DOM_ERRORS:
        return False
    return not (isinstance(handles, (list, tuple)) and len(handles) == 0)


def _has_fatal_transport_marker(exc: BaseException) -> bool:
    low = str(exc or "").lower()
    return any(marker in low for marker in _FATAL_TRANSPORT_MARKERS)


def is_fatal_driver_error(exc: BaseException, driver: object = None) -> bool:
    """Return True when `exc` signals dead ChromeDriver/CDP transport requiring fresh re-attach."""
    if isinstance(exc, SpaceInvasionAuthError) and type(exc) is not SpaceInvasionAuthError:
        return False
    svc = getattr(driver, "service", None) if driver is not None else None
    proc = getattr(svc, "process", None) if svc is not None else None
    if isinstance(proc, _REAL_POPEN) and proc.poll() is not None:
        return True
    if isinstance(exc, _RECOVERABLE_DOM_ERRORS):
        return False
    if isinstance(exc, (InvalidSessionIdException, NoSuchWindowException, ConnectionError)):
        return True
    if isinstance(exc, (WebDriverException, OSError, TimeoutError)) or type(exc) is SpaceInvasionAuthError:
        return _has_fatal_transport_marker(exc)
    return False


def close_or_detach_driver(
    driver: Any,
    launched_proc: Optional[subprocess.Popen[Any]] = None,
    *,
    keep_running: bool,
) -> None:
    """Detach from Chrome (leaving it open) or shut down WebDriver and Chrome."""
    if keep_running:
        _close_driver_executor(driver)
        _stop_service_process(getattr(driver, "service", None))
        return

    service = getattr(driver, "service", None)
    service_proc = getattr(service, "process", None)
    try:
        driver.quit()
    except BROWSER_DOM_ERRORS as exc:
        _LOGGER.debug("driver.quit() failed during cleanup: %s", exc)
    _close_driver_executor(driver)
    if isinstance(service_proc, _REAL_POPEN):
        _terminate_or_kill_process(service_proc)
    _terminate_or_kill_process(launched_proc)


def start_and_configure_driver(
    chrome_factory: Callable[..., Any], options: Any, service: Any, timeout: float, err_prefix: str
) -> Any:
    """Instantiate Chrome WebDriver, configure timeouts, and clean up partially started services on error."""
    driver: Any = None
    driver_ready = False
    try:
        try:
            driver = (
                chrome_factory(options=options, service=service)
                if service is not None
                else chrome_factory(options=options)
            )
        except WebDriverException as exc:
            raise SpaceInvasionAuthError(f"{err_prefix}: {safe_browser_err(exc)}") from exc
        configure_driver_timeouts(driver, timeout)
        driver_ready = True
        return driver
    finally:
        if not driver_ready:
            if driver is not None:
                _close_driver_executor(driver)
                _stop_service_process(getattr(driver, "service", None) or service)
            else:
                _stop_service_process(service)


__all__ = [
    "BROWSER_DOM_ERRORS",
    "By",
    "ChromeOptions",
    "ChromeService",
    "ElementClickInterceptedException",
    "Keys",
    "NoSuchElementException",
    "StaleElementReferenceException",
    "WebDriverException",
    "_SELENIUM_AVAILABLE",
    "_close_driver_executor",
    "_configure_driver_timeouts",
    "_finite_bounded_timeout",
    "_prepare_profile_dir",
    "_resolve_cdp_host",
    "_safe_browser_err",
    "_stop_service_process",
    "_terminate_or_kill_process",
    "build_chrome_service_managed",
    "close_or_detach_driver",
    "configure_driver_timeouts",
    "finite_bounded_timeout",
    "is_attached_driver_alive",
    "is_fatal_driver_error",
    "reap_tracked_driver_procs",
    "safe_browser_err",
    "start_and_configure_driver",
    "tracked_driver_proc_count",
    "webdriver",
]
