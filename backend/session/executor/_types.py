"""Shared result dataclass and safe coercion helpers for `exec_ops`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import functools
import math
import os

from backend.core import catalog
from backend.core.model import PlannedAction, is_raid_colony_action
from backend.parsing import format_station_ships_spec, parse_station_ships_spec
from backend.parsing.models import GameState
from backend.session.client._protocols import call_with_optional_priority

call_with_interactive_priority: Callable[..., object] = functools.partial(
    call_with_optional_priority, priority="interactive"
)


def safe_optional_wait_limit(raw: object, default: float = 60.0) -> float | None:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw.bit_length() > 128:
        return 3600.0 if raw > 0 else 0.0
    val = float(raw)
    if not math.isfinite(val):
        return default
    return max(0.0, min(3600.0, val))


_SAFE_STR_ERRORS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OSError,
    RuntimeError,
    AttributeError,
    LookupError,
    OverflowError,
    RecursionError,
)


def safe_str(
    val: object,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
    _budget: list[int] | None = None,
) -> str:
    if val is None:
        return ""
    if isinstance(val, os.PathLike):
        try:
            val = os.fspath(val)
        except _SAFE_STR_ERRORS:
            return f"<{type(val).__name__}>"
        if val is None:
            return ""
        if isinstance(val, os.PathLike):
            return f"<{type(val).__name__}>"
    if isinstance(val, str):
        return val
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    if isinstance(val, int) and not isinstance(val, bool):
        return catalog.fmt_compact_int(val) if abs(val).bit_length() >= 12_000 else str(val)
    if isinstance(val, BaseException):
        return _safe_exception_str(val, depth=_depth, seen=_seen, budget=_budget)
    if isinstance(val, (tuple, list, set, frozenset, Mapping)):
        try:
            return catalog.safe_key(val)
        except _SAFE_STR_ERRORS:
            return f"<{type(val).__name__}>"
    try:
        return str(val)
    except _SAFE_STR_ERRORS:
        return f"<{type(val).__name__}>"


def _safe_exception_str(
    val: BaseException,
    *,
    depth: int,
    seen: set[int] | None,
    budget: list[int] | None,
) -> str:
    try:
        str_fn: object = type(val).__str__
    except (AttributeError, TypeError):
        str_fn = BaseException.__str__
    if str_fn not in (BaseException.__str__, KeyError.__str__):
        try:
            return str(val)[:4096]
        except (TypeError, ValueError, RecursionError):
            pass
    try:
        args: object = val.args
    except (AttributeError, TypeError):
        args = ()
    if not isinstance(args, (tuple, list)) or not args:
        return "" if str_fn is BaseException.__str__ else type(val).__name__
    eff_seen = seen if seen is not None else set()
    eff_budget = budget if budget is not None else [256]
    vid = id(val)
    if vid in eff_seen or depth >= 16 or eff_budget[0] <= 0:
        return f"<{type(val).__name__}>"
    eff_budget[0] -= 1
    eff_seen.add(vid)
    try:
        if len(args) == 1:
            a0 = args[0]
            if isinstance(a0, str):
                return (repr(a0) if isinstance(val, KeyError) else a0)[:4096]
            return safe_str(a0, _depth=depth + 1, _seen=eff_seen, _budget=eff_budget)[:4096]
        parts: list[str] = []
        for a in args[:8]:
            if eff_budget[0] <= 0:
                parts.append("...")
                break
            parts.append(
                repr(a) if isinstance(a, str) else safe_str(a, _depth=depth + 1, _seen=eff_seen, _budget=eff_budget)
            )
        if len(args) > 8:
            parts.append(f"...+{len(args) - 8}")
        return ("(" + ", ".join(parts) + ")")[:4096]
    finally:
        eff_seen.discard(vid)


def safe_hourly_cap(raw: object, default: int = 30) -> int:
    cap = catalog.safe_int(raw, default)
    return max(0, min(1_000_000, cap))


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of attempting one planned action."""

    executed: bool
    dry_run: bool
    action: PlannedAction
    message: str
    updated_state: GameState | None = None
    observed_active_planet_id: int | None = None
    observed_active_planet_confirmed: bool | None = None
    target_cooldown_seconds: float | None = None
    target_block_reason: str | None = None
    target_is_bash_block: bool = False
    clear_target_debris: bool = False
    validated: bool = True
    validation_error: str | None = None
    observed_fleet_slots_available: int | None = None
    observed_fleet_slots_filled: int | None = None
    details: dict[str, object] | None = None


def format_dry_run_suffix(action: PlannedAction) -> str:
    tgt_lvl_opt = catalog.safe_optional_int(action.target_level, None)
    if action.kind == "THROTTLE_BUILDING" and tgt_lvl_opt is not None:
        return f" -> {catalog.fmt_compact_int(tgt_lvl_opt)}%"
    if action.kind == "BUILD_SHIP" and tgt_lvl_opt:
        return f" x{catalog.fmt_compact_int(tgt_lvl_opt)}"
    if action.kind in ("SPY", "EVENT_FLIGHT"):
        return f" ({max(1, catalog.cap_json_int(catalog.safe_int(action.target_level, 1)))}x s10)"
    if action.kind == "RECYCLE":
        return f" ({max(1, catalog.cap_json_int(catalog.safe_int(action.target_level, 1)))}x s11)"
    if action.kind in ("COLONIZE", "COLONIZE_INSPECT"):
        escorts = {
            k: v
            for k, v in (
                parse_station_ships_spec(safe_str(action.target_name))
                or parse_station_ships_spec(safe_str(action.reason))
            ).items()
            if k not in ("s8", "s9") and v > 0
        }
        c_col = action.cost
        c_col_tot = c_col.pig_iron + c_col.metal + c_col.kryptonite + c_col.spice
        is_rk = is_raid_colony_action(action)
        if not escorts and c_col_tot <= 0 and not is_rk:
            return " (1x s8)"
        ship_txt = format_station_ships_spec({"s8": 1, **escorts})
        parts = [*(["Raid-Colony"] if is_rk else []), ship_txt]
        if c_col_tot > 0:
            parts.append(f"{catalog.fmt_compact_int(c_col_tot, grouped=True)} res")
        return f" ({'; '.join(parts)})"
    if action.kind == "TRANSPORT":
        c = action.cost
        c_tot = c.pig_iron + c.metal + c.kryptonite + c.spice
        return f" ({catalog.fmt_compact_int(c_tot, grouped=True)} res)"
    if action.kind == "STATION":
        st_ships = parse_station_ships_spec(safe_str(action.target_name)) or parse_station_ships_spec(
            safe_str(action.reason)
        )
        st_tot = sum(st_ships.values())
        return f" ({catalog.fmt_compact_int(st_tot, grouped=True)} ships)" if st_tot > 0 else ""
    if action.kind == "ABANDON_COLONY":
        min_f_dry = max(50, catalog.safe_int(action.target_level, 300))
        return f" (< {catalog.fmt_compact_int(min_f_dry)} fields)"
    if tgt_lvl_opt is not None and action.kind == "DEMOLISH_BUILDING":
        return f" -> L{catalog.fmt_compact_int(tgt_lvl_opt)}"
    if tgt_lvl_opt:
        return f" -> L{catalog.fmt_compact_int(tgt_lvl_opt)}"
    return ""


SUPPORTED_EXECUTOR_KINDS: frozenset[str] = frozenset(
    {
        "BUILD",
        "DEMOLISH_BUILDING",
        "ABANDON_COLONY",
        "CLAIM_TUTORIAL",
        "ACTIVATE_TRANSMITTER",
        "ACTIVATE_BUILDING_UPGRADE",
        "SYNTH_PLACE_NODES",
        "SPACE_PASS_CLAIM",
        "SPECIALIZATION_SPEND",
        "MERCHANT_TRADE",
        "TELEPORTER_INSPECT",
        "TELEPORTER_JUMP",
        "RESEARCH",
        "CANCEL_RESEARCH",
        "ALIEN_WAVE_SETUP",
        "ALIEN_ATTACK",
        "ALIEN_PROBE",
        "BUILD_SHIP",
        "THROTTLE_BUILDING",
        "ESCAPE_FLIGHT",
        "RECALL_FLEET",
        "SCAN_GALAXY",
        "SPY",
        "EVENT_FLIGHT",
        "TRANSPORT",
        "STATION",
        "RECYCLE",
        "COLONIZE",
        "COLONIZE_INSPECT",
        "ATTACK",
    }
)
DRY_INSPECT_KINDS: frozenset[str] = frozenset(
    {
        "CANCEL_RESEARCH",
        "ALIEN_WAVE_SETUP",
        "SYNTH_PLACE_NODES",
        "ALIEN_ATTACK",
        "ALIEN_PROBE",
        "ESCAPE_FLIGHT",
        "RECALL_FLEET",
        "COLONIZE_INSPECT",
        "SPACE_PASS_CLAIM",
        "SPECIALIZATION_SPEND",
        "MERCHANT_TRADE",
        "TELEPORTER_INSPECT",
        "TELEPORTER_JUMP",
    }
)
TARGET_ID_REQUIRED_KINDS: frozenset[str] = frozenset(
    {
        "BUILD",
        "DEMOLISH_BUILDING",
        "RESEARCH",
        "CANCEL_RESEARCH",
        "BUILD_SHIP",
        "THROTTLE_BUILDING",
        "ACTIVATE_BUILDING_UPGRADE",
    }
)


def is_dry_inspect_dispatch(dry_run: bool, action: PlannedAction, state: GameState, *, has_client: bool) -> bool:
    """Return True when a dry-run action should still inspect the live page without clicking."""
    if not (dry_run and has_client):
        return False
    if action.kind in DRY_INSPECT_KINDS:
        return True
    if action.kind == "ACTIVATE_TRANSMITTER":
        req = state.raid_stats.get("transmitter_request") if isinstance(state.raid_stats, Mapping) else None
        if isinstance(req, Mapping):
            play = req.get("play_count", 1)
            inc_fr = bool(req.get("include_frames", False))
            return (isinstance(play, int) and not isinstance(play, bool) and play in (5, 10)) or inc_fr
    return False
