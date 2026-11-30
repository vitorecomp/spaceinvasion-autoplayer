"""Thread-local fresh-login recovery scope and browser readiness helper implementation."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import inspect
from pathlib import Path
import threading
import time
from typing import Protocol

from backend.core.bounded_poll import run_bounded_poll
from backend.core.model import GameState
from backend.session._browser_restart import verify_client_game_ready
from backend.session.auth import (
    DEFAULT_SESSIONS_DIR,
    AntiBotChallengeError,
    Credentials,
    LoginRejectedError,
    SpaceInvasionAuthError,
    TwoFactorRequiredError,
)
from backend.session.browser import DEFAULT_DEBUG_HOST, DEFAULT_PROFILE_ROOT, BrowserConfig, BrowserLoginResult
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.limiter import PageViewLimiter

_EXPECT_LOGIN_FORM_LOCAL = threading.local()
_LAST_LOGIN_OUTCOME_LOCAL = threading.local()
_VERIFIED_READY_LOCAL = threading.local()


class _EnsureVerifyCtxProto(Protocol):
    @property
    def debug_port(self) -> int: ...
    @property
    def page_limiter(self) -> PageViewLimiter: ...
    @property
    def max_limiter_wait(self) -> float | None: ...
    @property
    def ensure_session_fn(self) -> Callable[[], None]: ...
    @property
    def client_factory(self) -> Callable[[int], AbstractContextManager[GameBrowserClient]]: ...


@dataclass
class _VerifiedReadyBox:
    page_limiter: PageViewLimiter
    max_limiter_wait: float | None
    monotonic_fn: Callable[[], float]
    captured: bool = False
    snapshot: GameState | None = None
    current_url: str | None = None
    verify_seconds: float = 0.0


def _supports_kw(fn: object, kw_name: str) -> bool:
    if not callable(fn):
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kw_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _capture_verified_client(box: _VerifiedReadyBox, client: object) -> None:
    t0 = box.monotonic_fn()
    snap, cur_url = verify_client_game_ready(client)
    box.captured = True
    box.snapshot = snap
    box.current_url = cur_url
    box.verify_seconds = max(0.0, box.monotonic_fn() - t0)


def _verify_ready_driver_into_box(box: _VerifiedReadyBox, driver: object) -> None:
    client = GameBrowserClient(
        driver,  # type: ignore[arg-type]
        detach_on_close=True,
        page_limiter=box.page_limiter,
        max_limiter_wait=box.max_limiter_wait,
    )
    _capture_verified_client(box, client)


def ensure_verified_game_session(
    ctx: _EnsureVerifyCtxProto,
    *,
    fresh_login: bool = False,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[GameState, str | None, float | None]:
    """Ensure game session and verify frames/planets on the same attached driver when possible."""
    box = _VerifiedReadyBox(
        page_limiter=ctx.page_limiter,
        max_limiter_wait=ctx.max_limiter_wait,
        monotonic_fn=monotonic_fn,
    )
    prev = _VERIFIED_READY_LOCAL.__dict__.get("box")
    _VERIFIED_READY_LOCAL.box = box
    login_seconds: float | None = None
    try:
        t0 = monotonic_fn()
        ctx.ensure_session_fn()
        if fresh_login:
            verify_s = box.verify_seconds if box.captured else 0.0
            login_seconds = round(max(0.0, monotonic_fn() - t0 - verify_s), 3)
    finally:
        _VERIFIED_READY_LOCAL.box = prev

    if box.captured and box.snapshot is not None:
        return box.snapshot, box.current_url, login_seconds
    with ctx.client_factory(ctx.debug_port) as client:
        snap, cur_url = verify_client_game_ready(client)
    return snap, cur_url, login_seconds


@contextmanager
def capture_browser_login_outcome() -> Iterator[dict[str, object]]:
    """Track whether the enclosed `ensure_session_fn()` ran `login_with_browser` and how."""
    bucket: dict[str, object] = {"performed": False, "already_logged_in": None, "ts": 0.0}
    prev = _LAST_LOGIN_OUTCOME_LOCAL.__dict__.get("bucket")
    _LAST_LOGIN_OUTCOME_LOCAL.bucket = bucket
    try:
        yield bucket
    finally:
        _LAST_LOGIN_OUTCOME_LOCAL.bucket = prev


def consume_last_browser_login_outcome() -> dict[str, object] | None:
    """Return and clear the latest login outcome recorded outside `capture_browser_login_outcome`."""
    val = _LAST_LOGIN_OUTCOME_LOCAL.__dict__.pop("last", None)
    return dict(val) if isinstance(val, dict) else None


def _record_login_outcome(res: object) -> None:
    already = bool(res.already_logged_in) if isinstance(res, BrowserLoginResult) else None
    info: dict[str, object] = {"performed": True, "already_logged_in": already, "ts": time.time()}
    _LAST_LOGIN_OUTCOME_LOCAL.last = dict(info)
    bucket = _LAST_LOGIN_OUTCOME_LOCAL.__dict__.get("bucket")
    if isinstance(bucket, dict):
        bucket.update(info)


def is_expect_login_form_scope() -> bool:
    """Return True inside an explicit restart recovery scope expecting the portal login form."""
    return bool(_EXPECT_LOGIN_FORM_LOCAL.__dict__.get("active", False))


@contextmanager
def expect_login_form_scope(*, enabled: bool = True) -> Iterator[None]:
    """Thread-local marker telling default `ensure_session_fn` to expect portal login form."""
    prev = bool(_EXPECT_LOGIN_FORM_LOCAL.__dict__.get("active", False))
    _EXPECT_LOGIN_FORM_LOCAL.active = bool(prev or enabled)
    try:
        yield
    finally:
        _EXPECT_LOGIN_FORM_LOCAL.active = prev


def _run_browser_login_attach(
    *,
    eff_host: str,
    debug_port: int,
    env_file: Path,
    account: str,
    sessions_dir: Path,
    attach: bool,
    fresh_login: bool,
    expect_login_form: bool,
    load_credentials_fn: Callable[..., Credentials],
    login_fn: Callable[..., object],
    record_universe_fn: Callable[[str, int, object], None],
) -> None:
    creds = load_credentials_fn(env_path=env_file, account=account)
    cfg = BrowserConfig(
        profile_dir=DEFAULT_PROFILE_ROOT / creds.account_name,
        debug_port=debug_port,
        debug_host=eff_host,
        attach=attach,
        detach=True,
    )
    login_kwargs: dict[str, object] = {
        "creds": creds,
        "config": cfg,
        "session_dir": sessions_dir,
        "require_in_game": True,
        "fresh_login": fresh_login,
        "expect_login_form": expect_login_form,
    }
    box = _VERIFIED_READY_LOCAL.__dict__.get("box")
    if isinstance(box, _VerifiedReadyBox) and _supports_kw(login_fn, "on_session_ready"):
        login_kwargs["on_session_ready"] = lambda drv, _res: _verify_ready_driver_into_box(box, drv)
    res = login_fn(**login_kwargs)
    _record_login_outcome(res)
    record_universe_fn(eff_host, debug_port, res)


def run_ensure_debug_browser_ready(
    *,
    debug_port: int,
    debug_host: str,
    env_file: Path,
    account: str,
    sessions_dir: Path | None,
    fresh_login: bool,
    expect_login_form: bool,
    port_open_fn: Callable[..., bool],
    attach_fn: Callable[..., AbstractContextManager[object]],
    load_credentials_fn: Callable[..., Credentials],
    login_fn: Callable[..., object],
    record_universe_fn: Callable[[str, int, object], None],
) -> None:
    """Ensure Chrome stays open on `debug_host:debug_port` and logged into the configured universe."""
    eff_host = str(debug_host or DEFAULT_DEBUG_HOST).strip() or "127.0.0.1"
    is_remote = eff_host not in ("127.0.0.1", "localhost", "::1")
    eff_sessions = sessions_dir if sessions_dir is not None else DEFAULT_SESSIONS_DIR
    if is_remote:
        _, timed_out = run_bounded_poll(
            lambda: (bool(port_open_fn(debug_port, eff_host)), None),
            timeout_s=30.0,
            poll_s=0.5,
            wait_label="bridge.remote_browser_port",
            clock_fn=time.monotonic,
            sleep_fn=time.sleep,
            emit_timeout_event=True,
        )
        if timed_out:
            raise SpaceInvasionAuthError(f"Remote browser container at {eff_host}:{debug_port} is not reachable.")
    elif not port_open_fn(debug_port):
        _run_browser_login_attach(
            eff_host=eff_host,
            debug_port=debug_port,
            env_file=env_file,
            account=account,
            sessions_dir=eff_sessions,
            attach=False,
            fresh_login=fresh_login,
            expect_login_form=expect_login_form,
            load_credentials_fn=load_credentials_fn,
            login_fn=login_fn,
            record_universe_fn=record_universe_fn,
        )
        return
    if expect_login_form:
        _run_browser_login_attach(
            eff_host=eff_host,
            debug_port=debug_port,
            env_file=env_file,
            account=account,
            sessions_dir=eff_sessions,
            attach=True,
            fresh_login=fresh_login,
            expect_login_form=True,
            load_credentials_fn=load_credentials_fn,
            login_fn=login_fn,
            record_universe_fn=record_universe_fn,
        )
        return
    try:
        attach_ctx = (
            attach_fn(port=debug_port) if eff_host == "127.0.0.1" else attach_fn(port=debug_port, host=eff_host)
        )
        with attach_ctx as client:
            box = _VERIFIED_READY_LOCAL.__dict__.get("box")
            if isinstance(box, _VerifiedReadyBox):
                _capture_verified_client(box, client)
            else:
                client.ensure_in_game()  # type: ignore[attr-defined]
    except (RateLimitError, AntiBotChallengeError, TwoFactorRequiredError, LoginRejectedError):
        raise
    except SpaceInvasionAuthError:
        _run_browser_login_attach(
            eff_host=eff_host,
            debug_port=debug_port,
            env_file=env_file,
            account=account,
            sessions_dir=eff_sessions,
            attach=True,
            fresh_login=fresh_login,
            expect_login_form=fresh_login,
            load_credentials_fn=load_credentials_fn,
            login_fn=login_fn,
            record_universe_fn=record_universe_fn,
        )


__all__ = [
    "capture_browser_login_outcome",
    "consume_last_browser_login_outcome",
    "ensure_verified_game_session",
    "expect_login_form_scope",
    "is_expect_login_form_scope",
    "run_ensure_debug_browser_ready",
]
