"""Finite-horizon event-income window extraction and payback capping (stdlib + core only).

Every temporary event-class income stream — Rubblefields week debris, weekend `x3` Transmitter
bonuses, Spacia-Raid boosts, and any other `event_calendar` window — has a known end timestamp
in `Europe/Berlin` server time. Over any projection or payback horizon `H`, an event stream with
remaining life `E_rem = max(0, (end_ts - now_ts) / 3600)` contributes at most `min(H, E_rem) / H`
of its hourly rate (and `0.0` once `now_ts >= end_ts`, even while trailing 24h/48h/7d telemetry
still contains observations from the just-ended event).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re
import time
from zoneinfo import ZoneInfo

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.event_rules import (
    EVENT_RUBBLEFIELDS,
    EVENT_SPACIA_RAID,
    active_event_from_calendar,
    berlin_iso_date,
    extract_special_events,
    normalize_event_slug,
)
from backend.core.transmitter_hold import normalize_streak_history

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_RES4: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
_RECYCLE_TOKENS: tuple[str, ...] = ("rubble", "trümmer", "truemmer", "debris")
_TRANSMITTER_TOKENS: tuple[str, ...] = ("transmitter", "idt")
_RAID_TOKENS: tuple[str, ...] = ("spacia", "raid", "loot")
_PRIZE_MULT_RE = re.compile(r"\(\s*x(\d+)\b", re.IGNORECASE | re.ASCII)
_TEXT_MULT_RE = re.compile(r"(?:\bx\s*(\d+)|(\d+)\s*x)\b", re.IGNORECASE | re.ASCII)

Vec4 = tuple[float, float, float, float]


@dataclass(frozen=True)
class EventIncomeWindow:
    """One finite-horizon event-class income window (`[start_ts, end_ts)` in UTC epoch seconds)."""

    slug: str
    name: str
    income_class: str
    start_ts: float
    end_ts: float
    multiplier: float = 1.0

    @property
    def event_share(self) -> float:
        """Fraction of observed income inside this window attributable to the temporary event."""
        if self.multiplier > 1.0:
            return max(0.0, min(1.0, (self.multiplier - 1.0) / self.multiplier))
        return 1.0

    def remaining_hours(self, now_ts: float) -> float:
        """Return hours remaining until `end_ts` from `now_ts` (clamped at `0.0`)."""
        return max(0.0, (self.end_ts - float(now_ts)) / 3600.0)

    def matches_class(self, income_class: str) -> bool:
        """Return True when this window applies to `income_class`."""
        return self.income_class == income_class or self.income_class == "all"

    def to_dict(self, *, now_ts: float | None = None) -> dict[str, object]:
        """Serialize to a compact JSON-safe dict for telemetry and subprocess handoff."""
        out: dict[str, object] = {
            "slug": self.slug,
            "name": self.name,
            "income_class": self.income_class,
            "start_ts": round(self.start_ts, 3),
            "end_ts": round(self.end_ts, 3),
            "multiplier": round(self.multiplier, 4),
        }
        if now_ts is not None:
            out["remaining_hours"] = round(self.remaining_hours(now_ts), 4)
        return out

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> EventIncomeWindow | None:
        """Reconstruct an `EventIncomeWindow` from serialized telemetry/IPC mapping."""
        slug = str(raw.get("slug") or "").strip()
        ic = str(raw.get("income_class") or "").strip().lower()
        start_ts = coerce_finite_float(raw.get("start_ts"), 0.0)
        end_ts = coerce_finite_float(raw.get("end_ts"), 0.0)
        if not slug or not ic or end_ts <= start_ts:
            return None
        mult = max(1.0, coerce_finite_float(raw.get("multiplier"), 1.0))
        return cls(
            slug=slug,
            name=str(raw.get("name") or slug),
            income_class=ic,
            start_ts=start_ts,
            end_ts=end_ts,
            multiplier=mult,
        )


def _parse_iso_date(raw: object) -> date | None:
    s = str(raw or "").strip()
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _berlin_day_start_ts(day: date) -> float:
    return datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=_BERLIN_TZ).astimezone(timezone.utc).timestamp()


def _berlin_span_ts(start_day: date, end_day: date) -> tuple[float, float]:
    s_day = min(start_day, end_day)
    e_day = max(start_day, end_day)
    return _berlin_day_start_ts(s_day), _berlin_day_start_ts(e_day + timedelta(days=1))


def parse_transmitter_prize_multiplier(message: str) -> int:
    """Parse `(x3)` / `(x2)` multiplier tag from a Transmitter reward string (defaults to `1`)."""
    if not message:
        return 1
    m = _PRIZE_MULT_RE.search(message)
    if m is None:
        return 1
    return max(1, coerce_int(m.group(1), 1))


def _parse_text_multiplier(text: str) -> float:
    low = text.lower()
    m = _TEXT_MULT_RE.search(low)
    if m is not None:
        val = coerce_int(m.group(1) or m.group(2), 1)
        if val >= 2:
            return float(val)
    if "triple" in low or "3-fach" in low:
        return 3.0
    if "double" in low or "2-fach" in low:
        return 2.0
    return 1.0


def _infer_special_event_class(name: str, *, has_boost: bool) -> tuple[str | None, float]:
    low = name.lower()
    mult = _parse_text_multiplier(low)
    if any(tok in low for tok in _RECYCLE_TOKENS):
        return "recycle", mult
    if any(tok in low for tok in _TRANSMITTER_TOKENS):
        return "transmitter", mult
    if any(tok in low for tok in _RAID_TOKENS):
        return "raid", mult
    if has_boost or mult > 1.0:
        return "all", mult
    return None, 1.0


def _extract_calendar_windows(
    calendar: Mapping[str, object],
    *,
    now_ts: float,
    today_date: date,
) -> list[EventIncomeWindow]:
    out: list[EventIncomeWindow] = []
    raw_entries = calendar.get("entries")
    entries = (
        [e for e in raw_entries if isinstance(e, Mapping)]
        if isinstance(raw_entries, Sequence) and not isinstance(raw_entries, (str, bytes))
        else []
    )
    seen_active_slugs: set[str] = set()
    for entry in entries:
        slug = str(entry.get("slug") or "").strip() or (normalize_event_slug(entry.get("name")) or "")
        if not slug:
            continue
        has_boost = bool(entry.get("boost", False))
        ic = (
            "recycle"
            if slug == EVENT_RUBBLEFIELDS
            else ("raid" if slug == EVENT_SPACIA_RAID else ("all" if has_boost else None))
        )
        if ic is None:
            continue
        is_act = bool(entry.get("active", False))
        sd = _parse_iso_date(entry.get("start_date")) or (today_date if is_act else None)
        ed = _parse_iso_date(entry.get("end_date")) or (today_date if is_act else None)
        if sd is None or ed is None:
            continue
        start_ts, end_ts = _berlin_span_ts(sd, ed)
        if is_act:
            seen_active_slugs.add(slug)
        out.append(
            EventIncomeWindow(
                slug=slug,
                name=str(entry.get("name") or slug),
                income_class=ic,
                start_ts=start_ts,
                end_ts=end_ts,
                multiplier=1.0,
            )
        )

    cal_act = active_event_from_calendar(calendar, now_ts=now_ts)
    act_slug = str(cal_act.get("slug") or "").strip()
    if act_slug and act_slug not in seen_active_slugs:
        act_boost = bool(cal_act.get("has_boost", False))
        ic = (
            "recycle"
            if act_slug == EVENT_RUBBLEFIELDS
            else ("raid" if act_slug == EVENT_SPACIA_RAID else ("all" if act_boost else None))
        )
        if ic is not None:
            sd = _parse_iso_date(cal_act.get("start_date")) or today_date
            ed = _parse_iso_date(cal_act.get("end_date")) or today_date
            start_ts, end_ts = _berlin_span_ts(sd, ed)
            out.append(
                EventIncomeWindow(
                    slug=act_slug,
                    name=str(cal_act.get("name") or act_slug),
                    income_class=ic,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    multiplier=1.0,
                )
            )

    for sp in extract_special_events(calendar, now_ts=now_ts, include_past=True):
        name = str(sp.get("name") or "").strip()
        ic, mult = _infer_special_event_class(name, has_boost=bool(sp.get("boost", False)))
        if ic is None:
            continue
        is_act = bool(sp.get("active", False))
        sd = _parse_iso_date(sp.get("start_date")) or (today_date if is_act else None)
        ed = _parse_iso_date(sp.get("end_date")) or (today_date if is_act else None)
        if sd is None or ed is None:
            continue
        start_ts, end_ts = _berlin_span_ts(sd, ed)
        key = str(sp.get("key") or name.lower())
        out.append(
            EventIncomeWindow(
                slug=f"special:{key}",
                name=name or key,
                income_class=ic,
                start_ts=start_ts,
                end_ts=end_ts,
                multiplier=mult,
            )
        )
    return out


def _extract_transmitter_windows(
    transmitter_state: Mapping[str, object],
    *,
    today_date: date,
) -> list[EventIncomeWindow]:
    by_day: dict[date, int] = {}
    for entry in normalize_streak_history(transmitter_state.get("streak_multiplier_history")):
        day_d = _parse_iso_date(entry.get("day"))
        mult = coerce_int(entry.get("multiplier"), 1)
        if day_d is not None and mult >= 2:
            by_day[day_d] = max(by_day.get(day_d, 1), mult)
    today_mult = coerce_int(transmitter_state.get("yield_multiplier"), 1)
    if today_mult >= 2:
        mday = _parse_iso_date(transmitter_state.get("yield_multiplier_day")) or today_date
        by_day[mday] = max(by_day.get(mday, 1), today_mult)
    if not by_day:
        return []

    days_sorted = sorted(by_day)
    runs: list[list[date]] = []
    for d in days_sorted:
        if not runs or (d - runs[-1][-1]).days > 1:
            runs.append([d])
        else:
            runs[-1].append(d)

    out: list[EventIncomeWindow] = []
    for run in runs:
        sd, ed = run[0], run[-1]
        mult = max(by_day[d] for d in run)
        # Weekend x3 Transmitter runs Fri-Sun CET: if active on Fri/Sat, cap at that Sunday 23:59:59 CET.
        if sd <= today_date <= ed and any(d.weekday() >= 4 for d in run):
            sunday = ed + timedelta(days=6 - ed.weekday())
            if sunday >= today_date:
                ed = max(ed, sunday)
        start_ts, end_ts = _berlin_span_ts(sd, ed)
        out.append(
            EventIncomeWindow(
                slug="transmitter_multiplier",
                name=f"Transmitter x{mult}",
                income_class="transmitter",
                start_ts=start_ts,
                end_ts=end_ts,
                multiplier=float(mult),
            )
        )
    return out


def extract_event_income_windows(
    event_calendar: object,
    *,
    transmitter_state: object = None,
    now_ts: float | None = None,
    lookback_hours: float = 168.0,
) -> tuple[EventIncomeWindow, ...]:
    """Extract active and recently ended event-income windows overlapping `[now - lookback, now]`."""
    eff_now = float(now_ts) if now_ts is not None and float(now_ts) > 0.0 else time.time()
    today_date = _parse_iso_date(berlin_iso_date(eff_now)) or datetime.fromtimestamp(eff_now, tz=_BERLIN_TZ).date()
    cands: list[EventIncomeWindow] = []
    if isinstance(event_calendar, Mapping) and event_calendar:
        cands.extend(_extract_calendar_windows(event_calendar, now_ts=eff_now, today_date=today_date))
    if isinstance(transmitter_state, Mapping) and transmitter_state:
        cands.extend(_extract_transmitter_windows(transmitter_state, today_date=today_date))
    if not cands:
        return ()

    cutoff_ts = eff_now - max(0.0, float(lookback_hours)) * 3600.0
    dedup: dict[tuple[str, str, int, int], EventIncomeWindow] = {}
    for win in cands:
        if win.start_ts > eff_now + 60.0 or win.end_ts < cutoff_ts:
            continue
        k = (win.slug, win.income_class, int(round(win.start_ts)), int(round(win.end_ts)))
        prev = dedup.get(k)
        if prev is None or win.multiplier > prev.multiplier:
            dedup[k] = win
    return tuple(sorted(dedup.values(), key=lambda w: (w.end_ts, w.start_ts, w.slug, w.income_class)))


def extract_event_income_windows_from_state(
    state_or_raid_stats: object,
    *,
    now_ts: float | None = None,
    lookback_hours: float = 168.0,
) -> tuple[EventIncomeWindow, ...]:
    """Extract event-income windows directly from a `GameState` or its `raid_stats` mapping."""
    rs_obj = getattr(state_or_raid_stats, "raid_stats", state_or_raid_stats)
    rs = rs_obj if isinstance(rs_obj, Mapping) else {}
    st_ts = coerce_finite_float(getattr(state_or_raid_stats, "timestamp", 0.0), 0.0)
    eff_now = float(now_ts) if (now_ts is not None and float(now_ts) > 0.0) else (st_ts if st_ts > 0.0 else time.time())
    ev_cal = rs.get("event_calendar")
    if not isinstance(ev_cal, Mapping) or not ev_cal:
        uni = rs.get("universe_status")
        ev_cal = uni.get("event_calendar") if isinstance(uni, Mapping) else None
    tx_state = rs.get("transmitter_status")
    return extract_event_income_windows(
        ev_cal, transmitter_state=tx_state, now_ts=eff_now, lookback_hours=lookback_hours
    )


def window_for_timestamp(
    windows: Sequence[EventIncomeWindow],
    ts: float,
    *,
    income_class: str,
) -> EventIncomeWindow | None:
    """Return the shortest-ending event window matching `(ts, income_class)`, or `None`."""
    best: EventIncomeWindow | None = None
    for win in windows:
        if win.matches_class(income_class) and win.start_ts <= ts < win.end_ts:
            if best is None or win.end_ts < best.end_ts:
                best = win
    return best


def event_income_horizon_factor(
    *,
    remaining_hours: float,
    horizon_hours: float,
    clock_hours: float = 0.0,
    build_delay_hours: float = 0.0,
) -> float:
    """Fraction of an event stream's hourly rate earned across `[clock + build_delay, clock + horizon]`."""
    h_tot = coerce_finite_float(horizon_hours, 0.0)
    if h_tot <= 0.0:
        return 1.0
    delay = max(0.0, coerce_finite_float(build_delay_hours, 0.0))
    earn_h = h_tot - delay
    if earn_h <= 1e-9:
        return 0.0
    rem = max(0.0, coerce_finite_float(remaining_hours, 0.0) - max(0.0, coerce_finite_float(clock_hours, 0.0)) - delay)
    if rem <= 0.0:
        return 0.0
    return min(1.0, rem / earn_h)


def classify_loot_recycle_buckets(
    buckets: Sequence[Mapping[str, object]],
    windows: Sequence[EventIncomeWindow],
    *,
    now_ts: float,
    window_hours: float = 24.0,
) -> dict[str, object]:
    """Split hourly `loot_recycle_hourly` buckets into permanent baseline and finite event streams."""
    win_h = max(1.0, coerce_finite_float(window_hours, 24.0))
    base = [0.0, 0.0, 0.0, 0.0]
    by_stream: dict[tuple[str, str, int], tuple[EventIncomeWindow, list[float]]] = {}
    for row in buckets:
        raw_hb = coerce_finite_float(row.get("hour_bucket"), 0.0)
        b_start = raw_hb if raw_hb >= 1e8 else raw_hb * 3600.0
        b_mid = b_start + 1800.0
        for prefix, ic in (("stolen", "raid"), ("recycled", "recycle")):
            vals = [max(0.0, coerce_finite_float(row.get(f"{prefix}_{rk}"), 0.0)) for rk in _RES4]
            if sum(vals) <= 0.0:
                continue
            win = window_for_timestamp(windows, b_mid, income_class=ic)
            if win is None:
                for i in range(4):
                    base[i] += vals[i]
                continue
            share = win.event_share
            rem_share = 1.0 - share
            sk = (win.slug, ic, int(round(win.end_ts)))
            slot = by_stream.get(sk)
            if slot is None:
                slot = (win, [0.0, 0.0, 0.0, 0.0])
                by_stream[sk] = slot
            for i in range(4):
                slot[1][i] += vals[i] * share
                base[i] += vals[i] * rem_share

    streams = [
        {
            **win.to_dict(now_ts=now_ts),
            "income_class": ic,
            "hourly_loot": {rk: round(acc[i] / win_h, 4) for i, rk in enumerate(_RES4)},
        }
        for (_slug, ic, _end), (win, acc) in sorted(by_stream.items(), key=lambda item: (item[1][0].end_ts, item[0]))
        if sum(acc) > 0.0
    ]
    return {
        "baseline_hourly_loot": {rk: round(base[i] / win_h, 4) for i, rk in enumerate(_RES4)},
        "event_streams": streams,
    }


def split_aggregate_loot_by_events(
    raid_hourly: Mapping[str, object] | None,
    recycle_hourly: Mapping[str, object] | None,
    windows: Sequence[EventIncomeWindow],
    *,
    now_ts: float,
    window_hours: float = 24.0,
) -> dict[str, object]:
    """Split aggregate 24h raid & recycle hourly vectors by window overlap with `[now - win_h, now]`."""
    win_h = max(1.0, coerce_finite_float(window_hours, 24.0))
    span_s = win_h * 3600.0
    t0, t1 = float(now_ts) - span_s, float(now_ts)
    base = [0.0, 0.0, 0.0, 0.0]
    streams: list[dict[str, object]] = []
    for src, ic in ((raid_hourly, "raid"), (recycle_hourly, "recycle")):
        if not isinstance(src, Mapping):
            continue
        vec = [max(0.0, coerce_finite_float(src.get(rk), 0.0)) for rk in _RES4]
        if sum(vec) <= 0.0:
            continue
        rem_frac = 1.0
        for win in sorted((w for w in windows if w.matches_class(ic)), key=lambda w: (w.end_ts, w.start_ts)):
            ov = min(t1, win.end_ts) - max(t0, win.start_ts)
            if ov <= 0.0 or rem_frac <= 0.0:
                continue
            take = min(rem_frac, ov / span_s)
            rem_frac -= take
            ev_share = take * win.event_share
            base_part = take * (1.0 - win.event_share)
            if ev_share > 0.0:
                streams.append(
                    {
                        **win.to_dict(now_ts=now_ts),
                        "income_class": ic,
                        "hourly_loot": {rk: round(vec[i] * ev_share, 4) for i, rk in enumerate(_RES4)},
                    }
                )
            for i in range(4):
                base[i] += vec[i] * base_part
        for i in range(4):
            base[i] += vec[i] * rem_frac
    return {
        "baseline_hourly_loot": {rk: round(base[i], 4) for i, rk in enumerate(_RES4)},
        "event_streams": streams,
    }


def split_battle_reports_24h_by_events(
    rows: Sequence[Mapping[str, object]],
    windows: Sequence[EventIncomeWindow],
    *,
    now_ts: float,
    income_class: str = "raid",
) -> tuple[dict[str, float], list[dict[str, object]]]:
    """Split trailing-24h won battle report loot/h into permanent baseline and event-window streams."""
    cutoff, skew_max = float(now_ts) - 86_400.0, float(now_ts) + 60.0
    base = [0.0, 0.0, 0.0, 0.0]
    by_stream: dict[tuple[str, int], tuple[EventIncomeWindow, list[float]]] = {}
    for row in rows:
        ts = coerce_finite_float(row.get("ts", row.get("ingested_ts")), 0.0)
        if ts <= 0.0 or ts < cutoff or ts > skew_max:
            continue
        won_val = row.get("won")
        is_win = bool(won_val) if won_val is not None else str(row.get("outcome") or "").strip().lower() == "win"
        if not is_win:
            continue
        raw_l = row.get("loot")
        lmap: Mapping[str, object] = raw_l if isinstance(raw_l, Mapping) else row
        vals = [max(0.0, coerce_finite_float(lmap.get(rk), 0.0)) for rk in _RES4]
        win = window_for_timestamp(windows, ts, income_class=income_class)
        if win is None:
            for i in range(4):
                base[i] += vals[i]
            continue
        share = win.event_share
        sk = (win.slug, int(round(win.end_ts)))
        slot = by_stream.get(sk)
        if slot is None:
            slot = (win, [0.0, 0.0, 0.0, 0.0])
            by_stream[sk] = slot
        for i in range(4):
            slot[1][i] += vals[i] * share
            base[i] += vals[i] * (1.0 - share)
    streams = [
        {
            **win.to_dict(now_ts=now_ts),
            "income_class": income_class,
            "hourly_loot": {rk: round(acc[i] / 24.0, 4) for i, rk in enumerate(_RES4)},
        }
        for (_slug, _end), (win, acc) in sorted(by_stream.items(), key=lambda item: (item[1][0].end_ts, item[0]))
        if sum(acc) > 0.0
    ]
    return {rk: round(base[i] / 24.0, 4) for i, rk in enumerate(_RES4)}, streams


def cap_income_streams_for_horizon(
    baseline_vec4: Sequence[float],
    event_streams: Sequence[Mapping[str, object]],
    *,
    horizon_hours: float,
    clock_hours: float = 0.0,
    build_delay_hours: float = 0.0,
    income_classes: Sequence[str] | None = None,
) -> Vec4:
    """Return horizon-capped effective hourly `Vec4` = baseline + sum(stream * cap_factor)."""
    acc = [max(0.0, coerce_finite_float(baseline_vec4[i], 0.0)) if i < len(baseline_vec4) else 0.0 for i in range(4)]
    allowed = {str(c).strip().lower() for c in income_classes} if income_classes is not None else None
    for stream in event_streams:
        ic = str(stream.get("income_class") or "").strip().lower()
        if allowed is not None and ic not in allowed and ic != "all":
            continue
        rem_h = max(0.0, coerce_finite_float(stream.get("remaining_hours"), 0.0))
        factor = event_income_horizon_factor(
            remaining_hours=rem_h,
            horizon_hours=horizon_hours,
            clock_hours=clock_hours,
            build_delay_hours=build_delay_hours,
        )
        if factor <= 0.0:
            continue
        raw_hl = stream.get("hourly_loot")
        if isinstance(raw_hl, Mapping):
            for i, rk in enumerate(_RES4):
                acc[i] += max(0.0, coerce_finite_float(raw_hl.get(rk), 0.0)) * factor
        elif isinstance(raw_hl, Sequence) and not isinstance(raw_hl, (str, bytes)) and len(raw_hl) >= 4:
            for i in range(4):
                acc[i] += max(0.0, coerce_finite_float(raw_hl[i], 0.0)) * factor
    return (acc[0], acc[1], acc[2], acc[3])


def cap_battle_reports_24h_per_hour(
    rows: Sequence[Mapping[str, object]],
    windows: Sequence[EventIncomeWindow],
    *,
    now_ts: float,
    horizon_hours: float,
    income_class: str = "raid",
) -> Vec4:
    """Return horizon-capped trailing-24h won battle loot per hour as `(pig, metal, kry, spice)`."""
    base_map, streams = split_battle_reports_24h_by_events(rows, windows, now_ts=now_ts, income_class=income_class)
    base_vec: Vec4 = (base_map["pig_iron"], base_map["metal"], base_map["kryptonite"], base_map["spice"])
    return cap_income_streams_for_horizon(base_vec, streams, horizon_hours=horizon_hours)


__all__ = [
    "EventIncomeWindow",
    "Vec4",
    "cap_battle_reports_24h_per_hour",
    "cap_income_streams_for_horizon",
    "classify_loot_recycle_buckets",
    "event_income_horizon_factor",
    "extract_event_income_windows",
    "extract_event_income_windows_from_state",
    "parse_transmitter_prize_multiplier",
    "split_aggregate_loot_by_events",
    "split_battle_reports_24h_by_events",
    "window_for_timestamp",
]
