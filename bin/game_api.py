#!/usr/bin/env python3
"""Persistent SpaceInvasion Game API server (`http://127.0.0.1:8787`).

Keeps Chrome open on `--debug-port` (default `9222`), turns the live browser
session into a thread-safe JSON API (`/health`, `/state`, `/command`), and
supports `--reload` so API/parser edits restart the server without closing Chrome.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import signal
import sys
import threading
import time

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.runtime.cli_support import (  # noqa: E402
    maybe_reexec_venv,
    resolve_api_reload_grace_seconds,
    safe_cli_str,
)

maybe_reexec_venv(_REPO_ROOT)

from backend.core.browser_restart import fresh_login_flag_path  # noqa: E402
from backend.core.env import get_env  # noqa: E402
from backend.core.instances import (  # noqa: E402
    resolve_account_name,
    resolve_env_file_path,
    resolve_novnc_port,
)
from backend.core.redaction import redact_sensitive  # noqa: E402
from backend.runtime.api.http_server import create_api_server  # noqa: E402
from backend.runtime.bridge import GameApiBridge, ensure_debug_browser_ready  # noqa: E402
from backend.runtime.bridge._session_relogin import record_startup_browser_login  # noqa: E402
from backend.runtime.bridge._shutdown import wait_for_inflight_http_responses  # noqa: E402
from backend.runtime.postgres_ctl import is_container_runtime  # noqa: E402
from backend.runtime.reloader import (  # noqa: E402
    RELOAD_CHILD_ENV,
    current_python_cmd,
    discover_watch_paths,
    should_spawn_reloader,
    watch_and_run,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError  # noqa: E402
from backend.session.browser import (  # noqa: E402
    DEFAULT_DEBUG_HOST,
    DEFAULT_DEBUG_PORT,
    is_debug_port_open,
)

WATCH_PATHS = discover_watch_paths(_REPO_ROOT, entrypoints=(Path(__file__).resolve(),))
_STARTUP_ERRORS = (SpaceInvasionAuthError, OSError, RuntimeError, ValueError)


def _configure_api_logging() -> None:
    """Enable `backend.*` INFO/WARNING logs (`frame_wait.slow`, `frame_wait.timeout`) to stdout."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(format="[%(levelname)s] %(name)s: %(message)s", level=logging.INFO, stream=sys.stdout)
    elif logging.getLogger("backend").getEffectiveLevel() > logging.INFO:
        logging.getLogger("backend").setLevel(logging.INFO)
    for noisy_name in ("urllib3", "selenium", "sqlalchemy", "werkzeug"):
        logging.getLogger(noisy_name).setLevel(logging.WARNING)


def _emit(line: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    stream.write(f"{line}\n")
    stream.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Expose live SpaceInvasion Classic browser session as a local HTTP JSON API."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8787, help="API HTTP port (default: 8787).")
    parser.add_argument(
        "--debug-host",
        default=DEFAULT_DEBUG_HOST,
        help=f"Chrome DevTools debug host (default: {DEFAULT_DEBUG_HOST}).",
    )
    parser.add_argument(
        "--debug-port",
        type=int,
        default=DEFAULT_DEBUG_PORT,
        help=f"Chrome debug port (default: {DEFAULT_DEBUG_PORT}).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=resolve_env_file_path(),
        help="Path to .env file (default: SPACEINVASION_ENV_FILE or .env).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional strategy config JSON path (defaults to active PostgreSQL database).",
    )
    parser.add_argument(
        "--db-backend",
        choices=("auto", "postgres"),
        default=None,
        help="Database backend to use ('postgres' via Podman, or 'auto').",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="Explicit PostgreSQL DSN (e.g. postgresql://user:pass@127.0.0.1:5433/spaceinvasion).",
    )
    parser.add_argument(
        "--account",
        default=resolve_account_name(),
        help="Account profile in .env (default: SPACEINVASION_ACCOUNT or default).",
    )
    parser.add_argument(
        "--max-per-hour",
        type=int,
        default=None,
        help="Optional hourly live action cap override (defaults to config max_actions_per_hour).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Directory for API command logs (default: logs).",
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(ui_dir_env) if (ui_dir_env := get_env("SPACEINVASION_UI_DIR").strip()) else None,
        help="Optional directory serving the compiled Web Operator Console bundle (defaults to SPACEINVASION_UI_DIR or backend/ui).",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Hot-reload the API server whenever backend Python files change (Chrome stays open).",
    )
    return parser


def _safe_err_text(exc: BaseException) -> str:
    return safe_cli_str(exc, redact_fn=redact_sensitive)


def _resolve_sessions_dir() -> Path:
    """Resolve the configured session directory from the environment."""
    return Path(get_env("SPACEINVASION_SESSIONS_DIR", "data/sessions"))


def _prepare_browser_or_defer(args: argparse.Namespace) -> tuple[bool, BaseException | None]:
    sessions_dir = _resolve_sessions_dir()
    fresh_mode = fresh_login_flag_path(sessions_dir, args.account).exists()
    try:
        # Check live session health first (`expect_login_form=False`) so API reloads never
        # skip `ensure_in_game()` and trigger unnecessary portal logins; only fallback on auth loss
        # uses `fresh_login=True` + login-form expectations.
        if args.debug_host == "127.0.0.1":
            ensure_debug_browser_ready(
                debug_port=args.debug_port,
                env_file=args.env_file,
                account=args.account,
                sessions_dir=sessions_dir,
                fresh_login=fresh_mode,
                expect_login_form=False,
            )
        else:
            ensure_debug_browser_ready(
                debug_port=args.debug_port,
                debug_host=args.debug_host,
                env_file=args.env_file,
                account=args.account,
                sessions_dir=sessions_dir,
                fresh_login=fresh_mode,
                expect_login_form=False,
            )
        return True, None
    except _STARTUP_ERRORS as exc:
        if not isinstance(exc, SpaceInvasionAuthError) and not is_container_runtime():
            raise
        if is_container_runtime() and is_debug_port_open(args.debug_port, args.debug_host):
            novnc_port = resolve_novnc_port()
            _emit(
                f"[API] Browser requires operator login/CAPTCHA in noVNC (:{novnc_port}) "
                f"({redact_sensitive(_safe_err_text(exc))}); starting API in paused state...",
                err=True,
            )
            return True, exc
        _emit(f"[API] Browser startup error: {redact_sensitive(_safe_err_text(exc))}", err=True)
        return False, exc


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if should_spawn_reloader(args.reload):
        raw_argv = sys.argv[1:] if argv is None else argv
        return watch_and_run(
            label="API",
            cmd=current_python_cmd(Path(__file__).resolve(), raw_argv),
            watch_paths=(*WATCH_PATHS, _REPO_ROOT / "backend"),
            grace_seconds=resolve_api_reload_grace_seconds(),
        )

    _configure_api_logging()
    t_boot0 = time.monotonic()
    sessions_dir = _resolve_sessions_dir()
    is_reload_child = get_env(RELOAD_CHILD_ENV) == "1"
    skipped_browser_prepare = is_reload_child and is_debug_port_open(args.debug_port, args.debug_host)
    if skipped_browser_prepare:
        ok_ready, startup_auth_exc = True, None
    else:
        ok_ready, startup_auth_exc = _prepare_browser_or_defer(args)
    browser_boot_s = time.monotonic() - t_boot0
    if not ok_ready:
        return 1

    t_bridge0 = time.monotonic()
    bridge = GameApiBridge(
        debug_port=args.debug_port,
        debug_host=args.debug_host,
        env_file=args.env_file,
        account=args.account,
        sessions_dir=sessions_dir,
        config_path=args.config,
        max_actions_per_hour=args.max_per_hour,
        log_dir=args.log_dir,
        db_backend=args.db_backend,
        db_url=args.db_url,
        defer_initial_snapshot=True,
    )
    if startup_auth_exc is not None:
        if isinstance(startup_auth_exc, AntiBotChallengeError):
            bridge.record_antibot_pause(startup_auth_exc)
        else:
            bridge.record_login_pause(startup_auth_exc)
    elif not skipped_browser_prepare:
        record_startup_browser_login(bridge.ctx, bridge.lifecycle)
    bridge_boot_s = time.monotonic() - t_bridge0

    server = None
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main else None

    def _shutdown_handler(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    try:
        server = create_api_server(bridge, host=args.host, port=args.port, ui_dir=args.ui_dir)
        bridge.start_galaxy_sweep_worker()
        if is_main:
            signal.signal(signal.SIGTERM, _shutdown_handler)
        total_boot_s = time.monotonic() - t_boot0
        _emit(
            f"[API] Listening on http://{args.host}:{args.port} "
            f"(Control UI: http://{args.host}:{args.port}/ | Chrome debug: {args.debug_host}:{args.debug_port} | "
            f"boot={total_boot_s:.2f}s browser={browser_boot_s:.2f}s bridge={bridge_boot_s:.2f}s)"
        )
        bridge.schedule_initial_snapshot_rebuild()
        server.serve_forever()
    except KeyboardInterrupt:
        _emit("\n[API] Shutting down (Chrome remains open on debug port).")
    finally:
        t_close0 = time.monotonic()
        bridge.begin_shutdown()
        if server is not None:
            server.server_close()
        bridge.close()
        wait_for_inflight_http_responses(bridge.ctx)
        _emit(f"[API] Shutdown complete in {time.monotonic() - t_close0:.2f}s.")
        if is_main and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
