"""Phase 4 modular local HTTP JSON API and static Web Operator Console server."""

from __future__ import annotations

from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlparse

from backend.core.instances import build_runtime_instance_meta, resolve_api_port
from backend.core.redaction import format_clean_error
from backend.runtime._arrival_timing import command_request_timing_scope, state_request_timing_scope
from backend.runtime._lock_timing import (
    bot_command_summary_scope,
    format_state_timing_note,
    http_raw_dashboard_scope,
    log_slow_browser_cmd,
    log_slow_http_get,
    timed_cmd_phase,
    timed_state_phase,
    timing_perf_counter,
)
from backend.runtime.api._http_helpers import (
    HttpApiBridge,
    RequestTooLargeError,
    build_antibot_response,
    build_rate_limit_response,
    build_shutting_down_response,
    encode_json_response_bytes,
    is_client_disconnect_error,
    parse_dashboard_delta_query,
    read_post_body_json,
    resolve_asset_file,
)
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._after_state_delta import bot_compact_state_scope
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    SERVER_BOOT_ID,
    UI_ASSETS,
    UI_DIR,
    GalaxyScanInProgressError,
    redact_api_payload,
    resolve_ui_dir,
    sanitize_finite_json,
    sanitize_json_dict,
)
from backend.runtime.bridge._helpers_sig import automation_caller_scope, compute_ui_assets_state
from backend.runtime.bridge._runtime_persist_scope import synchronous_state_snapshot_scope
from backend.runtime.bridge._shutdown_state import BridgeShuttingDownError, inflight_http_request_scope
from backend.runtime.bridge.snapshot import PreSanitizedJsonDict, SnapshotBackedDashboardDict
from backend.runtime.logs import append_api_log
from backend.runtime.postgres_ctl import is_container_runtime
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import RateLimitError

_LOGGER = logging.getLogger(__name__)


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        exc = sys.exc_info()[1]
        if is_client_disconnect_error(exc):
            return
        super().handle_error(request, client_address)  # type: ignore[arg-type]


class _BaseApiRequestHandler(BaseHTTPRequestHandler):
    """Module-level HTTP handler bound to a concrete `bridge` and `ui_dir` via subclass attributes."""

    bridge: HttpApiBridge
    ui_dir: Path
    _last_sent_status: int = 0
    _last_sent_bytes: int = 0
    _last_state_timing_note: str = ""

    def _send_bytes(
        self,
        status: int,
        raw: bytes,
        *,
        content_type: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self._last_sent_status = int(status)
        self._last_sent_bytes = len(raw)
        try:
            self.send_response(status)
            if content_type is not None:
                self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(str(hk), str(hv))
            if raw or content_type is not None:
                self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)
        except OSError as exc:
            if is_client_disconnect_error(exc):
                self.close_connection = True
                return
            raise

    def _send_json(
        self,
        status: int,
        body: Mapping[str, object],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        raw = encode_json_response_bytes(body, sanitize_fn=sanitize_finite_json)
        self._send_bytes(status, raw, content_type="application/json; charset=utf-8", extra_headers=extra_headers)

    def _send_static(self, filename: str, content_type: str) -> None:
        asset_path = self.ui_dir / filename
        if not asset_path.exists():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Missing UI asset {filename}"})
            return
        self._send_bytes(HTTPStatus.OK, asset_path.read_bytes(), content_type=content_type)

    def log_message(self, format: str, *args: object) -> None:
        return

    def _build_dashboard_instance_meta(self, dash_body: Mapping[str, object]) -> dict[str, object] | None:
        state_obj = dash_body.get("state")
        uni_obj = dash_body.get("universe_status")
        health_obj = dash_body.get("health")
        raw_uid = state_obj.get("universe_id") if isinstance(state_obj, Mapping) else None
        uid = int(raw_uid) if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) and raw_uid > 0 else None
        uname = str(uni_obj.get("universe_name") or "").strip() if isinstance(uni_obj, Mapping) else ""
        novnc_raw = dash_body.get("novnc_url") or (
            health_obj.get("novnc_url") if isinstance(health_obj, Mapping) else None
        )
        novnc_url = str(novnc_raw).strip() if novnc_raw else None
        bound_port = int(self.server.server_address[1]) if isinstance(self.server, ThreadingHTTPServer) else 8787
        return build_runtime_instance_meta(
            api_port=resolve_api_port(fallback=bound_port),
            novnc_url=novnc_url,
            universe_id=uid,
            universe_name=uname,
        )

    def _dispatch_get(self, path: str, query: str) -> None:
        if path in UI_ASSETS:
            filename, ctype = UI_ASSETS[path]
            self._send_static(filename, ctype)
            return
        if path == "/assets" or path.startswith("/assets/"):
            cand, status, msg_or_ctype = resolve_asset_file(self.ui_dir, path)
            if cand is None:
                self._send_json(status, {"ok": False, "error": msg_or_ctype})
            else:
                self._send_bytes(HTTPStatus.OK, cand.read_bytes(), content_type=msg_or_ctype)
            return
        if path == "/favicon.ico":
            if (self.ui_dir / "favicon.ico").is_file():
                self._send_static("favicon.ico", "image/x-icon")
            elif (self.ui_dir / "favicon.svg").is_file():
                self._send_static("favicon.svg", "image/svg+xml")
            else:
                self._send_bytes(HTTPStatus.NO_CONTENT, b"")
            return
        if path == "/ui-version":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "server_boot_id": SERVER_BOOT_ID,
                    "ts": round(time.time(), 3),
                    **compute_ui_assets_state(self.ui_dir),
                },
            )
            return
        if path == "/health":
            self._send_json(HTTPStatus.OK, self.bridge.health())
            return
        if path == "/bot_status":
            self._send_json(HTTPStatus.OK, self.bridge.get_bot_control())
            return
        if path == "/dashboard":
            qs = parse_qs(query)
            ref = qs.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
            delta_args = parse_dashboard_delta_query(qs) if not ref else None
            ui_assets = compute_ui_assets_state(self.ui_dir)
            if delta_args is not None:
                c_ver, s_min, s_loot = delta_args
                dash_body = self.bridge.dashboard_delta(
                    client_section_versions=c_ver, since_minute_bucket=s_min, since_loot_hour=s_loot
                )
            else:
                with http_raw_dashboard_scope(not ref):
                    dash_body = self.bridge.dashboard(refresh=ref)
            extra_meta = self._build_dashboard_instance_meta(dash_body)
            if isinstance(dash_body, SnapshotBackedDashboardDict):
                raw = dash_body.encode_http_response_bytes(ui_assets, extra_meta)
                self._send_bytes(HTTPStatus.OK, raw, content_type="application/json; charset=utf-8")
                return
            payload_out: dict[str, object] = (
                PreSanitizedJsonDict({**dash_body, **ui_assets})
                if isinstance(dash_body, PreSanitizedJsonDict)
                else {**dash_body, **ui_assets}
            )
            if extra_meta is not None:
                payload_out["instance_meta"] = extra_meta
            self._send_json(HTTPStatus.OK, payload_out)
            return
        if path == "/state":
            qs = parse_qs(query)
            inc = qs.get("include_buildings", ["1"])[0].lower() not in ("0", "false", "no")
            ref = qs.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
            with inflight_http_request_scope(self.bridge), state_request_timing_scope() as st_timing:
                try:
                    with synchronous_state_snapshot_scope(ref):
                        state_body = self.bridge.get_state(include_buildings=inc)
                    with timed_state_phase("send_json_s"):
                        self._send_json(HTTPStatus.OK, state_body)
                finally:
                    self._last_state_timing_note = format_state_timing_note(st_timing)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": redact_api_payload(f"Unknown route {path}")})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        t0 = timing_perf_counter()
        self._last_sent_status = 0
        self._last_sent_bytes = 0
        self._last_state_timing_note = ""
        try:
            self._dispatch_get(parsed.path, parsed.query)
        except (ValueError, ApiRequestError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": redact_api_payload(exc)})
        except GalaxyScanInProgressError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "sweep_in_progress": True,
                    "sweep_blocked": True,
                    "error": format_clean_error(redact_api_payload(exc), max_chars=1024),
                },
            )
        except RateLimitError as exc:
            body, headers = build_rate_limit_response(self.bridge, exc)
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, body, extra_headers=headers)
        except BridgeShuttingDownError as exc:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, build_shutting_down_response(exc))
        except AntiBotChallengeError as exc:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, build_antibot_response(self.bridge, exc))
        except SpaceInvasionAuthError as exc:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)},
            )
        except OSError as exc:
            if is_client_disconnect_error(exc):
                self.close_connection = True
                return
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)},
            )
        except BRIDGE_RUNTIME_ERRORS as exc:
            _LOGGER.exception("Unhandled GET error on %s", parsed.path)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)},
            )
        finally:
            log_slow_http_get(
                parsed.path,
                status=self._last_sent_status,
                elapsed_s=timing_perf_counter() - t0,
                size_bytes=self._last_sent_bytes,
                note=self._last_state_timing_note,
            )

    def _log_post_command(self, path: str, status: int, payload: object, body: Mapping[str, object]) -> None:
        log_dir = self.bridge.log_dir
        if not (isinstance(log_dir, (str, Path)) or is_container_runtime()):
            return
        log_payload: dict[str, object] | None = (
            sanitize_json_dict({str(k): v for k, v in payload.items()})
            if isinstance(payload, Mapping)
            else (sanitize_json_dict({"raw_payload": payload}) if payload is not None else None)
        )
        try:
            append_api_log(
                Path(log_dir) if isinstance(log_dir, (str, Path)) else None,
                method="POST",
                path=path,
                status=int(status),
                payload=log_payload,
                response=body if isinstance(body, PreSanitizedJsonDict) else sanitize_json_dict(body),
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to append API log entry", exc_info=True)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/command":
            self._send_json(
                HTTPStatus.NOT_FOUND, {"ok": False, "error": redact_api_payload(f"Unknown route {parsed.path}")}
            )
            return
        payload: object = None
        status_code = HTTPStatus.OK
        body: dict[str, object] = {}
        extra_headers: dict[str, str] | None = None
        bot_summary = (self.headers.get("X-SpaceInvasion-Summary") or "").strip().lower() == "bot"
        compact_state = (self.headers.get("X-SpaceInvasion-State") or "").strip().lower() == "delta"
        t0 = timing_perf_counter()
        with inflight_http_request_scope(self.bridge), command_request_timing_scope() as cmd_timing:
            try:
                payload = read_post_body_json(self.rfile, self.headers.get("Content-Length"))
                with (
                    bot_command_summary_scope(bot_summary),
                    bot_compact_state_scope(compact_state),
                    automation_caller_scope(self.headers.get("X-SpaceInvasion-Automation")),
                ):
                    body = self.bridge.handle_command(payload)
            except RequestTooLargeError as exc:
                status_code = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                body = {"ok": False, "error": redact_api_payload(exc)}
            except GalaxyScanInProgressError as exc:
                status_code = HTTPStatus.CONFLICT
                body = {
                    "ok": False,
                    "sweep_in_progress": True,
                    "sweep_blocked": True,
                    "error": format_clean_error(redact_api_payload(exc), max_chars=1024),
                }
            except (ValueError, ApiRequestError) as exc:
                status_code = HTTPStatus.BAD_REQUEST
                body = {"ok": False, "error": redact_api_payload(exc)}
            except RateLimitError as exc:
                body, extra_headers = build_rate_limit_response(self.bridge, exc)
                status_code = HTTPStatus.TOO_MANY_REQUESTS
            except BridgeShuttingDownError as exc:
                status_code = HTTPStatus.SERVICE_UNAVAILABLE
                body = build_shutting_down_response(exc)
            except AntiBotChallengeError as exc:
                status_code = HTTPStatus.SERVICE_UNAVAILABLE
                body = build_antibot_response(self.bridge, exc)
            except SpaceInvasionAuthError as exc:
                status_code = HTTPStatus.SERVICE_UNAVAILABLE
                body = {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)}
            except OSError as exc:
                if is_client_disconnect_error(exc):
                    self.close_connection = True
                    return
                status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                body = {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)}
            except BRIDGE_RUNTIME_ERRORS as exc:
                _LOGGER.exception("Unhandled POST /command error")
                status_code = HTTPStatus.INTERNAL_SERVER_ERROR
                body = {"ok": False, "error": format_clean_error(redact_api_payload(exc), max_chars=1024)}

            self._log_post_command(parsed.path, int(status_code), payload, body)
            with timed_cmd_phase("post_serialize_s"):
                self._send_json(status_code, body, extra_headers=extra_headers)
            log_slow_browser_cmd(
                cmd_timing,
                status=int(status_code),
                elapsed_s=timing_perf_counter() - t0,
                bot_summary=bot_summary,
            )


def create_modular_api_server(
    bridge: HttpApiBridge,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    ui_dir: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a local `ThreadingHTTPServer` bound to `host:port` for `bridge` with optional `ui_dir`."""
    effective_ui_dir = resolve_ui_dir(ui_dir, default_dir=UI_DIR)

    class _BoundApiHandler(_BaseApiRequestHandler):
        pass

    _BoundApiHandler.bridge = bridge
    _BoundApiHandler.ui_dir = effective_ui_dir
    return _ReusableThreadingHTTPServer((host, port), _BoundApiHandler)


create_api_server = create_modular_api_server
