"""Shared read-only battle stub resolution helper for mission scoreboard and judge scripts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from backend.core.battle_loot_fallback import (
    has_unsplit_battle_loot,
    is_missing_detail_battle_win,
    resolve_battle_loot_counts,
    select_target_reference_counts,
)
from backend.core.coords import normalize_coords


@runtime_checkable
class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


@runtime_checkable
class _ConnLike(Protocol):
    def execute(self, query: str, params: tuple[object, ...] = ..., /) -> _CursorLike: ...


def _f(v: object, default: float = 0.0) -> float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return default
    return default


def _i(v: object, default: int = 0) -> int:
    return int(round(_f(v, float(default))))


def load_target_battle_refs(
    conn: object,
    stub_coords: set[str],
) -> dict[str, list[tuple[float, tuple[int, int, int, int]]]]:
    """Fetch chronological full-battle loot mixes for coordinates with collapsed stubs."""
    if not stub_coords:
        return {}
    if not isinstance(conn, _ConnLike):
        return {}
    cur = conn.execute(
        "SELECT target_coords, ts, pig_iron, metal, kryptonite, spice FROM battle_reports "
        "WHERE target_coords != '' AND rounds > 0 AND (pig_iron > 0 OR metal > 0 OR kryptonite > 0 OR spice > 0) "
        "ORDER BY ts, id",
    )
    rows: Sequence[tuple[object, ...]] = cur.fetchall()
    out: dict[str, list[tuple[float, tuple[int, int, int, int]]]] = {}
    for r in rows:
        nc = normalize_coords(str(r[0] or ""))
        if not nc or nc not in stub_coords:
            continue
        counts = (
            max(0, _i(r[2], 0)),
            max(0, _i(r[3], 0)),
            max(0, _i(r[4], 0)),
            max(0, _i(r[5], 0)),
        )
        if sum(counts) > 0:
            out.setdefault(nc, []).append((_f(r[1], 0.0), counts))
    return out


def collect_stub_coords(raw_battles: Sequence[tuple[object, ...]]) -> set[str]:
    """Identify normalized coordinates present in collapsed stub rows (`rounds = 0`, 4-res = 0, `speq > 0`)."""
    out: set[str] = set()
    for r in raw_battles:
        if len(r) < 10:
            continue
        if has_unsplit_battle_loot(
            rounds=_i(r[7], 0),
            pig_iron=_f(r[2], 0.0),
            metal=_f(r[3], 0.0),
            kryptonite=_f(r[4], 0.0),
            spice=_f(r[5], 0.0),
            loot_spice_eq=_f(r[9], 0.0),
        ):
            nc = normalize_coords(str(r[8] or ""))
            if nc:
                out.add(nc)
    return out


def resolve_scoreboard_battles(
    conn: object,
    raw_battles: Sequence[tuple[object, ...]],
    loot_map: dict[float, tuple[float, float]] | None = None,
) -> tuple[
    list[tuple[float, str, float, float, float, float, float]],
    list[tuple[float, float]],
]:
    """Resolve collapsed stub splits cleanly and overlay missing hourly gaps onto `loot_map`."""
    stub_coords = collect_stub_coords(raw_battles)
    ref_map = load_target_battle_refs(conn, stub_coords) if stub_coords else {}
    battles: list[tuple[float, str, float, float, float, float, float]] = []
    missing_detail: list[tuple[float, float]] = []
    hb_booked_and_stubs: dict[int, list[float]] = {}
    for r in raw_battles:
        ts_v = _f(r[0], 0.0)
        out_s = str(r[1] or "")
        p_raw, m_raw, k_raw, s_raw = _f(r[2], 0.0), _f(r[3], 0.0), _f(r[4], 0.0), _f(r[5], 0.0)
        att_l = _f(r[6], 0.0)
        rnd = _i(r[7], 0) if len(r) >= 8 else 1
        tc = normalize_coords(str(r[8] or "")) if len(r) >= 9 else ""
        speq = _f(r[9], 0.0) if len(r) >= 10 else 0.0
        raw_t = str(r[10] or "") if len(r) >= 11 else ""
        ref_c = select_target_reference_counts(ref_map.get(tc, ()), before_ts=ts_v) if (tc and tc in ref_map) else None
        ep, em, ek, es, _eq, used_fb = resolve_battle_loot_counts(
            rounds=rnd,
            pig_iron=p_raw,
            metal=m_raw,
            kryptonite=k_raw,
            spice=s_raw,
            loot_spice_eq=speq,
            reference_counts=ref_c,
        )
        raw_est = float(ep + em + ek + es)
        battles.append((ts_v, out_s, float(ep), float(em), float(ek), float(es), att_l))
        if len(r) >= 8 and is_missing_detail_battle_win(
            outcome=out_s, rounds=rnd, pig_iron=p_raw, metal=m_raw, kryptonite=k_raw, spice=s_raw, raw_text=raw_t
        ):
            missing_detail.append((ts_v, raw_est))
        if loot_map is not None and ts_v > 0.0:
            hb = int(ts_v // 3600.0) * 3600
            acc = hb_booked_and_stubs.setdefault(hb, [0.0, 0.0])
            if used_fb:
                acc[1] += raw_est
            else:
                acc[0] += max(0.0, p_raw) + max(0.0, m_raw) + max(0.0, k_raw) + max(0.0, s_raw)
    if loot_map is not None:
        for hb, (booked_raw, stub_raw) in hb_booked_and_stubs.items():
            if stub_raw <= 0.0:
                continue
            cur_stolen, cur_rec = loot_map.get(float(hb), (0.0, 0.0))
            gap = max(0.0, (booked_raw + stub_raw) - cur_stolen)
            if gap > 1.0:
                loot_map[float(hb)] = (cur_stolen + min(stub_raw, gap), cur_rec)
    return battles, missing_detail


__all__ = [
    "collect_stub_coords",
    "load_target_battle_refs",
    "resolve_scoreboard_battles",
]
