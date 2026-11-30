"""Per-UTC-day Blast furnace duty, Metal smelting rate, and JIT-off hours for `mission_scoreboard.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math

from scripts._plan_outcomes_metrics import Period

FurnaceSampleRow = tuple[float, float, float, float]  # (ts, furnaces_on, furnace_capacity_per_hour, metal_per_hour)
FurnaceThrottleRow = tuple[float, int, int, str]  # (ts, planet_id, target_level, reason)


def safe_float(value: object, default: float = float("nan")) -> float:
    """Coerce `value` to a finite float, returning `default` otherwise."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(str(value))
    except ValueError:
        return default
    return out if math.isfinite(out) else default


def fmt_num(value: object, *, scale: float = 1.0, digits: int = 0, suffix: str = "") -> str:
    """Format a finite numeric value with optional scaling and suffix, or `-` when NaN."""
    val = safe_float(value)
    return "-" if val != val else f"{val / scale:,.{digits}f}{suffix}"


def json_list(value: object) -> list[object]:
    """Decode a JSON array or pass through a list/tuple, returning `[]` on invalid input."""
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return parsed
    return []


def json_safe(value: object) -> object:
    """Recursively replace non-finite floats with `None` for strict JSON serialization."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


_f = safe_float
_num = fmt_num


def _classify_b2_off_reason(reason: str) -> str:
    txt = (reason or "").lower()
    if "jit save" in txt:
        return "jit_save"
    if "energy" in txt:
        return "energy"
    if "warehouse" in txt or "storage" in txt or "overflow" in txt or "full" in txt:
        return "metal_full"
    if "unprofitable" in txt or "2*w0" in txt:
        return "unprofitable"
    if "pig iron" in txt or "needs " in txt or "waits for" in txt:
        return "pig_save"
    return "other"


def unpack_furnace_samples_and_actions(
    empire_rows: Sequence[tuple[object, ...]],
    action_rows: Sequence[tuple[object, ...]],
) -> tuple[list[FurnaceSampleRow], list[FurnaceThrottleRow]]:
    """Extract per-sample furnace columns and executed `THROTTLE_BUILDING` (`b2`) rows."""
    samples: list[FurnaceSampleRow] = []
    for erow in empire_rows:
        if len(erow) < 12:
            continue
        ts = _f(erow[0], 0.0)
        f_on = _f(erow[9], float("nan"))
        f_cap = _f(erow[10], float("nan"))
        m_hr = _f(erow[11], float("nan"))
        if math.isfinite(f_cap) and math.isfinite(m_hr):
            samples.append((ts, f_on if math.isfinite(f_on) else 0.0, max(0.0, f_cap), max(0.0, m_hr)))

    b2_actions: list[FurnaceThrottleRow] = []
    for row in action_rows:
        if len(row) < 8:
            continue
        if str(row[1] or "") != "THROTTLE_BUILDING":
            continue
        if int(_f(row[4], 0.0)) != 2:
            continue
        pid = int(_f(row[2], 0.0))
        if pid <= 0:
            continue
        b2_actions.append((_f(row[0], 0.0), pid, int(_f(row[5], 0.0)), str(row[7] or "")))
    return samples, b2_actions


def furnace_duty_for_day(
    samples: Sequence[FurnaceSampleRow],
    b2_actions: Sequence[FurnaceThrottleRow],
    day: Period,
) -> dict[str, object]:
    """Compute UTC-day furnace duty %, real vs installed Metal/h, and JIT-off hours."""
    in_day = [s for s in samples if day.start <= s[0] < day.end]
    n = len(in_day)
    if n > 0:
        f_on_mean = sum(s[1] for s in in_day) / float(n)
        inst_mean = sum(s[2] for s in in_day) / float(n)
        real_mean = sum(s[3] for s in in_day) / float(n)
        duty_pct = (100.0 * real_mean / inst_mean) if inst_mean > 0.0 else float("nan")
    else:
        f_on_mean = inst_mean = real_mean = duty_pct = float("nan")

    by_pid: dict[int, list[tuple[float, int, str]]] = {}
    for ts, pid, tgt_lvl, reason in sorted(b2_actions, key=lambda r: r[0]):
        if ts < day.end:
            by_pid.setdefault(pid, []).append((ts, tgt_lvl, reason))

    jit_off_h = 0.0
    total_off_h = 0.0
    for evs in by_pid.values():
        cur_pct = 100
        off_start: float | None = None
        off_cat = "other"
        for ts, tgt_lvl, reason in evs:
            if tgt_lvl == 0:
                if cur_pct > 0 or off_start is None:
                    off_start = ts
                    off_cat = _classify_b2_off_reason(reason)
                cur_pct = 0
            else:
                if cur_pct == 0 and off_start is not None:
                    ov = min(ts, day.end) - max(off_start, day.start)
                    if ov > 0.0:
                        hrs = ov / 3600.0
                        total_off_h += hrs
                        if off_cat == "jit_save":
                            jit_off_h += hrs
                cur_pct = tgt_lvl
                off_start = None
        if cur_pct == 0 and off_start is not None:
            ov = day.end - max(off_start, day.start)
            if ov > 0.0:
                hrs = ov / 3600.0
                total_off_h += hrs
                if off_cat == "jit_save":
                    jit_off_h += hrs

    return {
        "samples": n,
        "duty_pct": duty_pct,
        "furnaces_on_mean": f_on_mean,
        "metal_per_hour": real_mean,
        "installed_metal_per_hour": inst_mean,
        "jit_off_hours": jit_off_h,
        "total_off_hours": total_off_h,
    }


def format_furnace_duty_line(furnace: Mapping[str, object]) -> str:
    """Render one scoreboard line for daily furnace duty %, Metal/h (real vs installed), and JIT-off hours."""
    duty = _num(furnace.get("duty_pct"), digits=1, suffix="%")
    f_on = _num(furnace.get("furnaces_on_mean"), digits=1)
    real_m = _num(furnace.get("metal_per_hour"), scale=1e6, digits=2, suffix="M/h")
    inst_m = _num(furnace.get("installed_metal_per_hour"), scale=1e6, digits=2, suffix="M/h")
    jit_h = _num(furnace.get("jit_off_hours"), digits=1, suffix=" h")
    return (
        f"  furnace duty                 {duty} ({f_on} ON), Metal {real_m} real vs {inst_m} installed; JIT off {jit_h}"
    )


__all__ = [
    "FurnaceSampleRow",
    "FurnaceThrottleRow",
    "fmt_num",
    "format_furnace_duty_line",
    "furnace_duty_for_day",
    "json_list",
    "json_safe",
    "safe_float",
    "unpack_furnace_samples_and_actions",
]
