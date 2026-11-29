"""Launch-window and fleet open-price gating policy for colony-to-hub convoys."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import time

from backend.core.quiet_hours import (
    NIGHT_CHECK_LULL_WINDOW_UTC,
    is_timestamp_in_utc_windows,
)

NIGHT_CONVOY_ARRIVAL_WINDOWS_UTC: tuple[str, ...] = (NIGHT_CHECK_LULL_WINDOW_UTC,)
NIGHT_CONVOY_HOLD_REASON: str = f"Night lull arrival ({NIGHT_CHECK_LULL_WINDOW_UTC} UTC)"


@dataclass(frozen=True, slots=True)
class HubConvoyLaunchDecision:
    """Decision from hub convoy arrival-window / open-price launch gating."""

    allowed: bool
    hold_reason: str = ""
    arrival_ts: float = 0.0


def evaluate_hub_convoy_launch_window(
    *,
    now_ts: float,
    one_way_seconds: float,
    cargo_total: int,
    relieves_capped_storage: bool,
    open_cost: float | None = None,
    convoy_value: float | None = None,
    night_windows: Sequence[object] = NIGHT_CONVOY_ARRIVAL_WINDOWS_UTC,
) -> HubConvoyLaunchDecision:
    """Gate colony-to-hub convoys on night arrival window or marginal ``open_cost`` unless relieving capped storage."""
    eff_now = float(now_ts)
    eff_one_way = max(0.0, float(one_way_seconds))
    arrival_ts = eff_now + eff_one_way
    if relieves_capped_storage:
        return HubConvoyLaunchDecision(allowed=True, arrival_ts=arrival_ts)
    if open_cost is not None:
        eff_value = float(convoy_value) if convoy_value is not None else float(max(0, int(cargo_total)))
        eff_cost = float(open_cost)
        if eff_value < eff_cost:
            return HubConvoyLaunchDecision(
                allowed=False,
                hold_reason=f"Fleet open-price ({eff_value:,.0f} < {eff_cost:,.0f})",
                arrival_ts=arrival_ts,
            )
        return HubConvoyLaunchDecision(allowed=True, arrival_ts=arrival_ts)
    if night_windows and is_timestamp_in_utc_windows(night_windows, ts=arrival_ts):
        win_label = ", ".join(str(w) for w in night_windows if str(w).strip()) or NIGHT_CHECK_LULL_WINDOW_UTC
        reason_txt = (
            NIGHT_CONVOY_HOLD_REASON
            if tuple(str(w) for w in night_windows) == NIGHT_CONVOY_ARRIVAL_WINDOWS_UTC
            else f"Night lull arrival ({win_label} UTC)"
        )
        return HubConvoyLaunchDecision(
            allowed=False,
            hold_reason=reason_txt,
            arrival_ts=arrival_ts,
        )
    return HubConvoyLaunchDecision(allowed=True, arrival_ts=arrival_ts)


def resolve_convoy_launch_reason(
    reason: str,
    now_ts: float | None,
    state_ts: float | None,
    round_trip_seconds: float,
    cargo_total: int,
    relieves_capped_storage: bool,
    *,
    open_cost: float | None = None,
    convoy_value: float | None = None,
    quiet_hours_utc: str = "",
) -> tuple[bool, str]:
    """Return `(executable_now, annotated_reason)` for a colony-to-hub convoy."""
    eff_now = float(now_ts) if now_ts is not None else (float(state_ts) if state_ts is not None else time.time())
    q_win = str(quiet_hours_utc or "").strip()
    eff_windows = (q_win,) if q_win else NIGHT_CONVOY_ARRIVAL_WINDOWS_UTC
    decision = evaluate_hub_convoy_launch_window(
        now_ts=eff_now,
        one_way_seconds=(float(round_trip_seconds) / 2.0) if round_trip_seconds > 0.0 else 0.0,
        cargo_total=cargo_total,
        relieves_capped_storage=relieves_capped_storage,
        open_cost=open_cost,
        convoy_value=convoy_value,
        night_windows=eff_windows,
    )
    if decision.allowed:
        return True, reason
    return False, f"{reason} [Hold: {decision.hold_reason}]" if decision.hold_reason else reason


__all__ = [
    "NIGHT_CONVOY_ARRIVAL_WINDOWS_UTC",
    "NIGHT_CONVOY_HOLD_REASON",
    "HubConvoyLaunchDecision",
    "evaluate_hub_convoy_launch_window",
    "resolve_convoy_launch_reason",
]
