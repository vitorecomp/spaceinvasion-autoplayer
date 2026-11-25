"""Pure arrival-time reconciliation for SpaceInvasion's rolling 24-hour Bash window."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime
import json
import math
import re

from backend.core.coercion import coerce_finite_float
from backend.core.coords import extract_coords_from_text, normalize_coords

BASH_WINDOW_SECONDS: float = 86400.0
BASH_LOOKBACK_SECONDS: float = 48.0 * 3600.0
BASH_LAUNCH_SKEW_SECONDS: float = 60.0
BASH_MAX_ONE_WAY_SECONDS: float = 36.0 * 3600.0
BASH_RESET_SKEW_BUFFER_SECONDS: float = 3.0

_BATTLE_CLOCK_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%d.%m.%Y %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d.%m.%Y %H:%M",
)
_RETURNING_RE = re.compile(r"(?:↩|\breturn(?:ing)?\b|\brückkehr\b|\brueckkehr\b)", re.IGNORECASE)
_ATTACK_QUEUE_RE = re.compile(r"\b(?:attack|angriff)\b", re.IGNORECASE)


@dataclass(frozen=True)
class BashRaidInput:
    """One recorded raid launch fed into arrival-time bash reconciliation."""

    target_coords: str
    launch_ts: float
    is_exempt: bool = False
    stored_arrival_ts: float | None = None
    row_index: int = 0


@dataclass(frozen=True)
class ResolvedBashAttack:
    """One attack resolved to its server-matching `(launch_ts, arrival_ts)` bash window."""

    target_coords: str
    launch_ts: float
    arrival_ts: float
    is_exempt: bool = False
    row_index: int = -1
    source: str = "launch"


def extract_raid_arrival_ts(loot_json: object, launch_ts: float) -> float | None:
    """Extract persisted `arrival_ts` from a `raid_history.loot_json` dict or JSON string."""
    parsed: Mapping[object, object] | None = None
    if isinstance(loot_json, Mapping):
        parsed = loot_json
    elif isinstance(loot_json, str) and "arrival_ts" in loot_json:
        try:
            loaded = json.loads(loot_json)
        except ValueError:
            loaded = None
        if isinstance(loaded, Mapping):
            parsed = loaded
    if parsed is None:
        return None
    raw = parsed.get("arrival_ts")
    if raw is None:
        raw = parsed.get("expected_arrival_ts")
    val = coerce_finite_float(raw, 0.0)
    if val <= 0.0 or val < launch_ts or val > launch_ts + BASH_MAX_ONE_WAY_SECONDS:
        return None
    return round(val, 3)


def parse_battle_clock_utc_naive(text: object) -> float | None:
    """Parse a battle report `msg_date_text` timestamp as naive UTC epoch seconds."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for fmt in _BATTLE_CLOCK_FORMATS:
        try:
            dt = datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    return None


def infer_battle_tz_offset_seconds(samples: Sequence[tuple[str, float]]) -> float:
    """Infer the UTC offset (`read_utc - clock_naive`) of `battle_reports.msg_date_text`."""
    diffs: list[float] = []
    for date_text, read_ts in samples:
        if not math.isfinite(read_ts) or read_ts <= 0.0:
            continue
        clock_ts = parse_battle_clock_utc_naive(date_text)
        if clock_ts is None:
            continue
        diff = read_ts - clock_ts
        if -15.0 * 3600.0 <= diff <= 36.0 * 3600.0:
            diffs.append(diff)
    if not diffs:
        return 0.0
    # Messages are read after the battle; snap the freshest read to the nearest 30-min TZ step.
    min_diff = min(diffs)
    snapped = math.floor((min_diff + 120.0) / 1800.0) * 1800.0
    if -14.0 * 3600.0 <= snapped <= 14.0 * 3600.0:
        return float(snapped)
    return 0.0


def resolve_battle_impact_ts(msg_date_text: str, read_ts: float, tz_offset_s: float) -> float:
    """Convert a battle report `(msg_date_text, read_ts)` pair into UTC impact epoch seconds."""
    clock_ts = parse_battle_clock_utc_naive(msg_date_text)
    if clock_ts is not None:
        impact = clock_ts + tz_offset_s
        if math.isfinite(impact) and impact > 0.0 and (read_ts <= 0.0 or impact <= read_ts + 300.0):
            return round(impact, 3)
    return round(read_ts, 3) if (math.isfinite(read_ts) and read_ts > 0.0) else 0.0


def _queue_field(job: object, key: str) -> object:
    if isinstance(job, Mapping):
        return job.get(key)
    return getattr(job, key, None)


def extract_outbound_attack_finishes(
    active_queues: Sequence[object] | None,
    *,
    now_ts: float,
    own_coords: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, float]]:
    """Extract live server outbound attack `(target_coords, finish_ts)` pairs from `active_queues`."""
    if not active_queues or not math.isfinite(now_ts) or now_ts <= 0.0:
        return []
    out: list[tuple[str, float]] = []
    for job in active_queues:
        cat = str(_queue_field(job, "category") or "").strip().lower()
        if cat != "fleet":
            continue
        name = str(_queue_field(job, "name") or "")
        detail = str(_queue_field(job, "detail") or "")
        if not _ATTACK_QUEUE_RE.search(name):
            continue
        if _RETURNING_RE.search(name) or _RETURNING_RE.search(detail):
            continue
        rem_txt = str(_queue_field(job, "remaining_text") or "").strip().lower()
        if rem_txt == "in transit":
            # Synthetic placeholder attached right on dispatch carries a fake 1800s ETA.
            continue
        coords = normalize_coords(extract_coords_from_text(name) or extract_coords_from_text(detail))
        if not coords or coords in own_coords:
            continue
        finish_ts = coerce_finite_float(_queue_field(job, "finish_ts"), 0.0)
        if finish_ts <= 0.0:
            rem_s = coerce_finite_float(_queue_field(job, "remaining_seconds"), 0.0)
            if rem_s > 0.0:
                finish_ts = now_ts + rem_s
        if (now_ts - 60.0) <= finish_ts <= (now_ts + BASH_MAX_ONE_WAY_SECONDS):
            out.append((coords, round(finish_ts, 3)))
    out.sort(key=lambda item: (item[0], item[1]))
    return out


def _pick_matching_battle(
    launch_ts: float,
    stored_arrival_ts: float | None,
    battles: Sequence[float],
    used: set[int],
) -> int | None:
    best_idx: int | None = None
    best_score: float | None = None
    tol_s = max(3600.0, 0.35 * max(0.0, stored_arrival_ts - launch_ts)) if stored_arrival_ts is not None else 0.0
    for idx, b_ts in enumerate(battles):
        if idx in used:
            continue
        if b_ts < launch_ts - 30.0 or b_ts > launch_ts + BASH_MAX_ONE_WAY_SECONDS:
            continue
        if stored_arrival_ts is not None:
            dist = abs(b_ts - stored_arrival_ts)
            if dist <= tol_s and (best_score is None or dist < best_score):
                best_idx, best_score = idx, dist
        else:
            return idx
    if best_idx is not None:
        return best_idx
    if stored_arrival_ts is not None:
        for idx, b_ts in enumerate(battles):
            if idx not in used and (launch_ts - 30.0) <= b_ts <= (launch_ts + BASH_MAX_ONE_WAY_SECONDS):
                return idx
    return None


def _reconcile_single_target(
    coords: str,
    raids: list[BashRaidInput],
    battles: list[float],
    outbound: list[float],
    *,
    ref_now: float,
    include_unmatched_outbound: bool,
) -> list[ResolvedBashAttack]:
    raids.sort(key=lambda r: (r.launch_ts, r.row_index))
    battles.sort()
    outbound.sort()

    resolved_by_pos: dict[int, ResolvedBashAttack] = {}
    used_battles: set[int] = set()
    for pos, raid in enumerate(raids):
        b_idx = _pick_matching_battle(raid.launch_ts, raid.stored_arrival_ts, battles, used_battles)
        if b_idx is not None:
            used_battles.add(b_idx)
            arr_ts = round(max(raid.launch_ts, battles[b_idx]), 3)
            resolved_by_pos[pos] = ResolvedBashAttack(
                target_coords=coords,
                launch_ts=raid.launch_ts,
                arrival_ts=arr_ts,
                is_exempt=raid.is_exempt,
                row_index=raid.row_index,
                source="battle",
            )

    # Pair remaining unpaired raids (newest first) with live outbound queue finish timestamps.
    used_outbound: set[int] = set()
    for pos in range(len(raids) - 1, -1, -1):
        if pos in resolved_by_pos:
            continue
        raid = raids[pos]
        q_idx: int | None = None
        best_dist: float | None = None
        for idx, f_ts in enumerate(outbound):
            if idx in used_outbound:
                continue
            if f_ts < raid.launch_ts - 30.0 or f_ts > raid.launch_ts + BASH_MAX_ONE_WAY_SECONDS:
                continue
            if raid.stored_arrival_ts is not None:
                dist = abs(f_ts - raid.stored_arrival_ts)
                if best_dist is None or dist < best_dist:
                    q_idx, best_dist = idx, dist
            else:
                q_idx = idx
                break
        if q_idx is not None:
            used_outbound.add(q_idx)
            arr_ts = round(max(raid.launch_ts, outbound[q_idx]), 3)
            resolved_by_pos[pos] = ResolvedBashAttack(
                target_coords=coords,
                launch_ts=raid.launch_ts,
                arrival_ts=arr_ts,
                is_exempt=raid.is_exempt,
                row_index=raid.row_index,
                source="queue",
            )
        elif raid.stored_arrival_ts is not None and raid.stored_arrival_ts >= raid.launch_ts:
            resolved_by_pos[pos] = ResolvedBashAttack(
                target_coords=coords,
                launch_ts=raid.launch_ts,
                arrival_ts=round(raid.stored_arrival_ts, 3),
                is_exempt=raid.is_exempt,
                row_index=raid.row_index,
                source="stored",
            )
        else:
            resolved_by_pos[pos] = ResolvedBashAttack(
                target_coords=coords,
                launch_ts=raid.launch_ts,
                arrival_ts=round(raid.launch_ts, 3),
                is_exempt=raid.is_exempt,
                row_index=raid.row_index,
                source="launch",
            )

    out = [resolved_by_pos[pos] for pos in range(len(raids))]
    if include_unmatched_outbound:
        for idx, f_ts in enumerate(outbound):
            if idx in used_outbound or f_ts < ref_now - 60.0:
                continue
            out.append(
                ResolvedBashAttack(
                    target_coords=coords,
                    launch_ts=round(min(ref_now, f_ts), 3),
                    arrival_ts=round(f_ts, 3),
                    is_exempt=False,
                    row_index=-1,
                    source="queue_unmatched",
                )
            )
    return out


def reconcile_bash_arrivals(
    raids: Sequence[BashRaidInput],
    battles: Sequence[tuple[str, float]],
    *,
    outbound_finishes: Sequence[tuple[str, float]] = (),
    ref_now: float,
    include_unmatched_outbound: bool = True,
) -> list[ResolvedBashAttack]:
    """Reconcile recorded launches with battle impacts and live outbound attacks per target."""
    raids_by_coord: dict[str, list[BashRaidInput]] = {}
    for raid in raids:
        norm_c = normalize_coords(raid.target_coords)
        if not norm_c or not math.isfinite(raid.launch_ts) or raid.launch_ts <= 0.0:
            continue
        raids_by_coord.setdefault(norm_c, []).append(
            BashRaidInput(
                target_coords=norm_c,
                launch_ts=round(raid.launch_ts, 3),
                is_exempt=bool(raid.is_exempt),
                stored_arrival_ts=raid.stored_arrival_ts,
                row_index=raid.row_index,
            )
        )

    battles_by_coord: dict[str, list[float]] = {}
    for raw_c, b_ts in battles:
        norm_c = normalize_coords(raw_c)
        if norm_c and math.isfinite(b_ts) and b_ts > 0.0:
            battles_by_coord.setdefault(norm_c, []).append(round(b_ts, 3))

    outbound_by_coord: dict[str, list[float]] = {}
    for raw_c, f_ts in outbound_finishes:
        norm_c = normalize_coords(raw_c)
        if norm_c and math.isfinite(f_ts) and f_ts > 0.0:
            outbound_by_coord.setdefault(norm_c, []).append(round(f_ts, 3))

    all_coords = sorted(raids_by_coord.keys() | (outbound_by_coord.keys() if include_unmatched_outbound else set()))
    resolved: list[ResolvedBashAttack] = []
    for coords in all_coords:
        resolved.extend(
            _reconcile_single_target(
                coords,
                raids_by_coord.get(coords, []),
                battles_by_coord.get(coords, []),
                outbound_by_coord.get(coords, []),
                ref_now=ref_now,
                include_unmatched_outbound=include_unmatched_outbound,
            )
        )
    resolved.sort(key=lambda item: (item.arrival_ts, item.launch_ts, item.row_index))
    return resolved


__all__ = [
    "BASH_LAUNCH_SKEW_SECONDS",
    "BASH_LOOKBACK_SECONDS",
    "BASH_MAX_ONE_WAY_SECONDS",
    "BASH_RESET_SKEW_BUFFER_SECONDS",
    "BASH_WINDOW_SECONDS",
    "BashRaidInput",
    "ResolvedBashAttack",
    "extract_outbound_attack_finishes",
    "extract_raid_arrival_ts",
    "infer_battle_tz_offset_seconds",
    "parse_battle_clock_utc_naive",
    "reconcile_bash_arrivals",
    "resolve_battle_impact_ts",
]
