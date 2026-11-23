"""Read-only `page_frames` browser inspection command handler."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_json_dict
from backend.session.auth import SpaceInvasionAuthError


@dataclass(frozen=True)
class PageFramesParams:
    """Parameters for `page_frames`."""

    frame: str | None = field(
        default=None,
        metadata={"bounds": FieldBounds(strip=True, allow_empty=False, max_len=128)},
    )
    include_html: bool = False


def cmd_page_frames(bridge: BrowserBridgeFacade, params: PageFramesParams) -> dict[str, object]:
    """Handle `page_frames` command without loading any page."""
    if params.include_html and params.frame is None:
        raise ApiRequestError(
            "Command parameter 'frame' is required when 'include_html' is true.",
            field="frame",
        )

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        client = session.get_client()
        if client.driver is None:
            raise SpaceInvasionAuthError("Browser driver is not attached.")
        snap = client.read_page_frames(frame=params.frame, include_html=params.include_html)
        if params.frame is not None and snap.selected_frame is None:
            available = ", ".join(item.name for item in snap.frames) or "(none)"
            raise ApiRequestError(
                f"Unknown frame {params.frame!r}; available frames: {available}.",
                error_code="unknown_frame",
                field="frame",
            )
        frames_out: list[dict[str, object]] = [
            {
                "name": item.name,
                "url": redact_api_payload(item.url),
                "html_bytes": item.html_bytes,
            }
            for item in snap.frames
        ]
        res_payload: dict[str, object] = {
            "ok": True,
            "command": "page_frames",
            "frames": frames_out,
        }
        if snap.selected_frame is not None:
            res_payload["frame"] = snap.selected_frame
            res_payload["html_bytes"] = snap.selected_html_bytes
            if params.include_html:
                res_payload["html"] = redact_api_payload(snap.selected_html or "")
        return sanitize_json_dict(res_payload)

    return run_browser_command(
        bridge,
        "page_frames",
        {"frame": params.frame, "include_html": params.include_html},
        _run,
    )


def register_page_frames_handler(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the read-only `page_frames` browser inspection command."""
    registry.command(
        "page_frames",
        needs_browser=True,
        mutates=False,
        summary="Inspect open game-window frames without loading any page.",
        params=PageFramesParams,
    )(cmd_page_frames)
