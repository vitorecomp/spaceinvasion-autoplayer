"""Setting specs for browser restart fresh-login and quiet-hours policies (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

BROWSER_RESTART_POLICY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="browser_fresh_login_on_restart",
        title="Fresh Login on Browser Restart",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · Boolean toggle",
        summary="Wipe the Chromium profile on every browser restart, skip cookie persistence, and sign in fresh.",
        mechanics_help=(
            "When disabled (default), Chromium keeps its profile and .sessions cookies across restarts. "
            "When enabled, .sessions cookie persistence is disabled and deleted for the account, the browser "
            "entrypoint empties the Chromium profile directory before launch, the login form leaves 'stay logged in' "
            "unchecked, and every restart runs a single automated login under the browser lock (stopping immediately on "
            "2FA, CAPTCHA/Turnstile, or rejected credentials)."
        ),
    ),
    SettingSpec(
        key="browser_restart_in_quiet_hours",
        title="Allow Scheduled Restarts in Quiet Hours",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary="Allow scheduled browser restarts to run inside operator_quiet_hours_utc.",
        mechanics_help=(
            "When enabled (default), scheduled browser restarts still prefer pulling up to 90m before quiet hours "
            "but may run during operator_quiet_hours_utc if due inside the window. When disabled, no scheduled restart "
            "starts inside operator_quiet_hours_utc and any restart falling due inside the window waits until the "
            "first safe moment after quiet hours end."
        ),
    ),
)

__all__ = ["BROWSER_RESTART_POLICY_SPECS"]
