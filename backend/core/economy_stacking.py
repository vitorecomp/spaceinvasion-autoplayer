"""Pure mechanics & classification for the 1-minute multi-production stacking check (Page 18)."""

from __future__ import annotations

from collections.abc import Mapping
import re
from statistics import median
import time

from backend.core.catalog import cap_json_int
from backend.core.coercion import coerce_int, coerce_optional_finite_float
from backend.core.transmitter_hold import server_day_key

MULTI_PROD_CHECK_DELAY_SECONDS: float = 60.0
MULTI_PROD_RETRY_COOLDOWN_SECONDS: float = 120.0
MULTI_PROD_DETECTION_MAX_AGE_SECONDS: float = 24.0 * 3600.0
RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
_NON_METAL_KEYS: tuple[str, ...] = ("pig_iron", "kryptonite", "spice")

_MULTI_PROD_TEXT_RE = re.compile(
    r"(?:multi[\s_-]*production|multiple\s+production|mehrfach[\s_-]*produktion)",
    re.IGNORECASE,
)
_FACTOR_PREFIX_RE = re.compile(r"(?:^|[\s:(])(?:[x×]\s*(\d{1,2})|(\d{1,2})\s*[x×])(?=\b|\s|$)", re.IGNORECASE)
_DURATION_HOURS_RE = re.compile(r"\b(\d{1,3})\s*(?:h|std|hour|hours|stunde|stunden)\b", re.IGNORECASE)
_DURATION_DAYS_RE = re.compile(r"\b(\d{1,2})\s*(?:d|day|days|tag|tage)\b", re.IGNORECASE)
_TEXT_FACTOR_RE = re.compile(r"(?:[x×]\s*(\d{1,2})|(\d{1,2})\s*[x×]|(\d{1,2})-fold|(\d{1,2})-fach)", re.IGNORECASE)


def _opt_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
        return coerce_int(raw.strip(), 0)
    return None


def _clean_res_map(raw: object) -> dict[str, int]:
    src = raw if isinstance(raw, Mapping) else {}
    return {rk: cap_json_int(coerce_int(src.get(rk), 0)) for rk in RES_KEYS}


def parse_multi_production_win_text(text: object) -> tuple[bool, int | None, int | None]:
    """Return `(is_multi_prod, factor, duration_hours)` from an IDT/Space Pass/Shop reward string."""
    raw = str(text or "").strip()
    if not raw or _MULTI_PROD_TEXT_RE.search(raw) is None:
        return False, None, None
    factor: int | None = None
    m_fac = _FACTOR_PREFIX_RE.search(raw) or _TEXT_FACTOR_RE.search(raw)
    if m_fac is not None:
        for grp in m_fac.groups():
            if grp:
                val = coerce_int(grp, 0)
                if 2 <= val <= 20:
                    factor = val
                    break
    hours: int | None = None
    m_d = _DURATION_DAYS_RE.search(raw)
    if m_d is not None:
        d_val = coerce_int(m_d.group(1), 0)
        if d_val > 0:
            hours = d_val * 24
    m_h = _DURATION_HOURS_RE.search(raw)
    if m_h is not None:
        h_val = coerce_int(m_h.group(1), 0)
        if h_val > 0:
            hours = (hours or 0) + h_val
    return True, factor, hours


def is_timer_active(raw: object) -> bool:
    """Return True if an `SI_TPL.ecoOverview` `prodLeft` / `eventLeft` field indicates an active timer."""
    if raw is None or isinstance(raw, bool):
        return False
    if isinstance(raw, (int, float)):
        return float(raw) > 0.0
    txt = str(raw).strip()
    if not txt or txt.lower() in ("null", "none", "false", "0"):
        return False
    digits = re.findall(r"\d+", txt)
    return any(int(d) > 0 for d in digits) if digits else True


def reading_active_bucket_and_factor(reading: Mapping[str, object]) -> tuple[str | None, int | None]:
    """Extract active boost bucket (`normal` | `event`) and factor from a parsed `internalEconomy` reading."""
    eco = reading.get("eco_overview")
    eco_m = eco if isinstance(eco, Mapping) else {}
    prod_on = is_timer_active(eco_m.get("prod_left"))
    event_on = is_timer_active(eco_m.get("event_left"))
    multi_row = reading.get("multi_production_row")
    row_fac: int | None = None
    if isinstance(multi_row, Mapping):
        row_fac = _opt_int(multi_row.get("factor"))
    if prod_on:
        return "normal", row_fac
    if event_on:
        return "event", row_fac
    if isinstance(multi_row, Mapping):
        return "normal", row_fac
    return None, row_fac


def _safe_ratio(after_val: int | float, before_val: int | float) -> float | None:
    if before_val <= 0:
        return None
    return round(float(after_val) / float(before_val), 4)


def _resolve_speedup_multiplier(baseline: Mapping[str, object], after: Mapping[str, object]) -> int:
    for rec in (after, baseline):
        sp = _opt_int(rec.get("speedup_factor"))
        if sp is not None and sp >= 1:
            return 1 + sp
    return 20


def _classify_q3_subcheck(
    baseline: Mapping[str, object],
    after: Mapping[str, object],
    *,
    non_metal_ratio: float,
) -> str:
    if non_metal_ratio < 1.35:
        return "not_applicable"
    b_up = _clean_res_map(baseline.get("building_upgrades_bonus"))
    a_up = _clean_res_map(after.get("building_upgrades_bonus"))
    b_sy = _clean_res_map(baseline.get("synth_bonus"))
    a_sy = _clean_res_map(after.get("synth_bonus"))
    ratios: list[float] = []
    for rk in RES_KEYS:
        if b_up[rk] > 0 and a_up[rk] > 0:
            ratios.append(a_up[rk] / b_up[rk])
        if b_sy[rk] > 0 and a_sy[rk] > 0:
            ratios.append(a_sy[rk] / b_sy[rk])
    if not ratios:
        return "unknown"
    med = median(ratios)
    if med >= 0.5 * (non_metal_ratio + 1.0):
        return "scaled"
    if med <= 1.2:
        return "fixed"
    return "mixed"


def _validate_stacking_preconditions(
    base_out: Mapping[str, object],
    *,
    bucket: str | None,
    b_pid: int | None,
    a_pid: int | None,
    nm_ratios: list[float],
    b_pf_pct: int | None,
    a_pf_pct: int | None,
) -> dict[str, object] | None:
    if bucket is None:
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "summary": "No active multi-production timer or breakdown row found on internalEconomy.",
        }
    if b_pid is not None and a_pid is not None and b_pid != a_pid:
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "summary": f"Planet mismatch between baseline ({b_pid}) and post-boost reading ({a_pid}).",
        }
    if not nm_ratios:
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "summary": "Missing positive baseline Pig/Kryptonite/Spice Total Production rows.",
        }
    if (b_pf_pct is not None and b_pf_pct != 100) or (a_pf_pct is not None and a_pf_pct != 100):
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "summary": f"Production factor not 100% (baseline={b_pf_pct}%, after={a_pf_pct}%).",
        }
    return None


def _resolve_stacking_verdict(
    base_out: Mapping[str, object],
    baseline: Mapping[str, object],
    after: Mapping[str, object],
    *,
    nm_med: float,
    m_ratio: float | None,
    burn_ratio: float | None,
    factor: int | None,
    speedup_mult: int,
    b_bf_pct: int | None,
    a_bf_pct: int | None,
) -> dict[str, object]:
    eff_m = float(factor) if (factor is not None and factor >= 2) else 2.0
    exp_add = 1.0 + (eff_m - 1.0) / float(max(2, speedup_mult))
    add_vs_mult_cut = 0.5 * (eff_m + exp_add) if factor is not None else 1.45
    if nm_med < add_vs_mult_cut:
        if nm_med >= 1.015:
            return {
                **base_out,
                "outcome": "2",
                "decision": "NO_GO_ABORT_16_DEC_HOLD_5X",
                "subcheck_q3": "not_applicable",
                "summary": (
                    f"Outcome 2 (ADDITIVE on 1x base, non-metal ratio {nm_med:.2f}x): "
                    "NO-GO / ABORT 16 Dec and hold x5 until after 20x SpeedUp ends."
                ),
            }
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "summary": f"Post-boost non-metal ratio {nm_med:.2f}x showed no clear increase.",
        }
    q3 = _classify_q3_subcheck(baseline, after, non_metal_ratio=nm_med)
    if (b_bf_pct is not None and b_bf_pct != 100) or (a_bf_pct is not None and a_bf_pct != 100) or m_ratio is None:
        return {
            **base_out,
            "outcome": "inconclusive",
            "decision": "INCONCLUSIVE",
            "subcheck_q3": q3,
            "summary": (
                f"Multiplicative P/K/S ({nm_med:.2f}x) confirmed, but Blast furnace 100% check incomplete "
                f"(pct {b_bf_pct}->{a_bf_pct}, metal_ratio={m_ratio})."
            ),
        }
    b2_cut = 0.5 * (nm_med + 1.0)
    if m_ratio >= b2_cut and (burn_ratio is None or burn_ratio >= b2_cut):
        return {
            **base_out,
            "outcome": "1A",
            "decision": "GO_16_DEC_PREP_A",
            "subcheck_q3": q3,
            "summary": (
                f"Outcome 1A (MULTIPLICATIVE on SpeedUp, b2 SCALES {m_ratio:.2f}x, P/K/S {nm_med:.2f}x): "
                "GO 16 Dec 14:00 UTC with Prep-A (b11>=11) and all 14 b2=100%."
            ),
        }
    return {
        **base_out,
        "outcome": "1B",
        "decision": "GO_16_DEC_PREP_B",
        "subcheck_q3": q3,
        "summary": (
            f"Outcome 1B (MULTIPLICATIVE on SpeedUp, b2 stays 1x at {m_ratio:.2f}x vs P/K/S {nm_med:.2f}x): "
            "GO 16 Dec 14:00 UTC (or 12 Dec if b2<L29) with Prep-B (b11>=12)."
        ),
    }


def classify_stacking_reading(
    baseline: Mapping[str, object],
    after: Mapping[str, object],
    *,
    expected_factor: int | None = None,
) -> dict[str, object]:
    """Classify `internalEconomy` baseline vs post-boost reading into Outcome `1A`, `1B`, `2`, or `inconclusive`."""
    b_tot, a_tot = _clean_res_map(baseline.get("total_production")), _clean_res_map(after.get("total_production"))
    ratios = {rk: _safe_ratio(a_tot[rk], b_tot[rk]) for rk in RES_KEYS}
    nm_ratios = [r for rk in _NON_METAL_KEYS if (r := ratios[rk]) is not None]
    b_pid, a_pid = _opt_int(baseline.get("planet_id")), _opt_int(after.get("planet_id"))
    b_bf_pct, a_bf_pct = _opt_int(baseline.get("blast_furnace_pct")), _opt_int(after.get("blast_furnace_pct"))
    b_pf_pct, a_pf_pct = _opt_int(baseline.get("production_factor_pct")), _opt_int(after.get("production_factor_pct"))
    burn_ratio = _safe_ratio(
        abs(coerce_int(after.get("blast_furnace_pig_burn"), 0)),
        abs(coerce_int(baseline.get("blast_furnace_pig_burn"), 0)),
    )
    bucket, row_fac = reading_active_bucket_and_factor(after)
    factor = row_fac or (_opt_int(expected_factor) if _opt_int(expected_factor) not in (None, 0, 1) else None)
    speedup_mult = _resolve_speedup_multiplier(baseline, after)
    base_out: dict[str, object] = {
        "bucket": bucket or "normal",
        "factor": factor,
        "speedup_multiplier": speedup_mult,
        "planet_id": a_pid,
        "baseline_planet_id": b_pid,
        "ratios": ratios,
        "non_metal_ratio": round(median(nm_ratios), 4) if nm_ratios else None,
        "metal_ratio": ratios["metal"],
        "bf_pig_burn_ratio": burn_ratio,
        "subcheck_q3": "unknown",
        "baseline_total": b_tot,
        "after_total": a_tot,
        "after_per_hour": _clean_res_map(after.get("production_per_hour")),
    }
    pre_err = _validate_stacking_preconditions(
        base_out, bucket=bucket, b_pid=b_pid, a_pid=a_pid, nm_ratios=nm_ratios, b_pf_pct=b_pf_pct, a_pf_pct=a_pf_pct
    )
    if pre_err is not None:
        return pre_err
    return _resolve_stacking_verdict(
        base_out,
        baseline,
        after,
        nm_med=float(median(nm_ratios)),
        m_ratio=ratios["metal"],
        burn_ratio=burn_ratio,
        factor=factor,
        speedup_mult=speedup_mult,
        b_bf_pct=b_bf_pct,
        a_bf_pct=a_bf_pct,
    )


def apply_baseline_reading_to_state(
    cur_state: Mapping[str, object] | None,
    reading: Mapping[str, object],
    *,
    hub_planet_id: int | None,
    ts: float | None = None,
) -> tuple[bool, dict[str, object]]:
    """Store at most one normal pre-boost `internalEconomy` baseline per UTC day (no extra pages)."""
    eff_now = round(coerce_optional_finite_float(ts) or time.time(), 3)
    state: dict[str, object] = dict(cur_state) if isinstance(cur_state, Mapping) else {}
    bucket, _ = reading_active_bucket_and_factor(reading)
    if bucket is not None:
        return False, state
    pid = _opt_int(reading.get("planet_id"))
    if pid is None or pid <= 0:
        return False, state
    if hub_planet_id is not None and pid != hub_planet_id:
        return False, state
    if not any(_clean_res_map(reading.get("total_production")).values()):
        return False, state
    today = server_day_key(eff_now)
    prev = state.get("baseline")
    if isinstance(prev, Mapping) and str(prev.get("day_key") or "") == today:
        prev_pid = _opt_int(prev.get("planet_id"))
        prev_bf = _opt_int(prev.get("blast_furnace_pct"))
        cur_bf = _opt_int(reading.get("blast_furnace_pct"))
        if prev_pid == pid and not (prev_bf != 100 and cur_bf == 100):
            return False, state
    entry = dict(reading)
    entry["recorded_ts"] = eff_now
    entry["day_key"] = today
    state["baseline"] = entry
    return True, state


def upsert_active_detection(
    cur_state: Mapping[str, object] | None,
    *,
    source: str,
    bucket: str = "normal",
    factor: int | None = None,
    duration_hours: int | None = None,
    reward_text: str = "",
    started_ts: float | None = None,
    ts: float | None = None,
) -> tuple[bool, dict[str, object]]:
    """Record a newly observed multi-production boost if none is already tracked for this run."""
    eff_now = round(coerce_optional_finite_float(ts) or time.time(), 3)
    eff_start = round(coerce_optional_finite_float(started_ts) or eff_now, 3)
    state: dict[str, object] = dict(cur_state) if isinstance(cur_state, Mapping) else {}
    raw_act = state.get("active_detection")
    if isinstance(raw_act, Mapping):
        prev_completed = bool(raw_act.get("completed", False))
        prev_start = coerce_optional_finite_float(raw_act.get("started_ts")) or 0.0
        prev_rew = str(raw_act.get("reward_text") or "").strip()
        same_event = abs(eff_start - prev_start) <= 120.0 and reward_text.strip() == prev_rew
        same_window = (eff_now - prev_start) < MULTI_PROD_DETECTION_MAX_AGE_SECONDS and (
            not prev_completed or same_event or source == "eco_overview"
        )
        if same_window:
            if factor is not None and _opt_int(raw_act.get("factor")) is None:
                upd = dict(raw_act)
                upd["factor"] = factor
                state["active_detection"] = upd
                return True, state
            return False, state
    det_id = f"{server_day_key(eff_start)}:{int(eff_start)}:{bucket}"
    state["active_detection"] = {
        "detection_id": det_id,
        "source": str(source or "unknown").strip(),
        "bucket": "event" if bucket == "event" else "normal",
        "factor": factor,
        "duration_hours": duration_hours,
        "reward_text": str(reward_text or "")[:180],
        "started_ts": eff_start,
        "detected_ts": eff_now,
        "last_attempt_ts": 0.0,
        "attempts": 0,
        "completed": False,
    }
    return True, state


def is_stacking_check_due(cur_state: Mapping[str, object] | None, *, now_ts: float | None = None) -> bool:
    """Return True when an active detection has aged >= 60s and has not yet been read on the Hub."""
    if not isinstance(cur_state, Mapping):
        return False
    raw_act = cur_state.get("active_detection")
    if not isinstance(raw_act, Mapping) or bool(raw_act.get("completed", False)):
        return False
    eff_now = coerce_optional_finite_float(now_ts) or time.time()
    started = coerce_optional_finite_float(raw_act.get("started_ts")) or 0.0
    if started <= 0.0 or (eff_now - started) < MULTI_PROD_CHECK_DELAY_SECONDS:
        return False
    if (eff_now - started) > MULTI_PROD_DETECTION_MAX_AGE_SECONDS:
        return False
    attempts = coerce_int(raw_act.get("attempts"), 0)
    last_att = coerce_optional_finite_float(raw_act.get("last_attempt_ts")) or 0.0
    if attempts >= 2:
        return False
    return last_att <= 0.0 or (eff_now - last_att) >= MULTI_PROD_RETRY_COOLDOWN_SECONDS
