"""Canonical fallback loot splitting and collapsed-stub classification for SpaceInvasion battle reports."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from backend.core.catalog.data_buildings import MERCHANT_RATES_IN_SPICE
from backend.core.catalog.formulas import spice_equivalent
from backend.core.coercion import coerce_finite_float, coerce_int

DETAIL_EXPAND_MAX_FAILURES: int = 3
WATCHDOG_WINDOW_SECONDS: float = 6.0 * 3600.0
WATCHDOG_MIN_ZERO_LOOT_WINS: int = 3
WATCHDOG_DEDUPE_SECONDS: float = 6.0 * 3600.0

# Empirical Pig iron, Metal, Kryptonite, Spice loot shares across 333 full live Spacia wins.
SPACIA_DEFAULT_LOOT_SHARES: tuple[float, float, float, float] = (0.1005, 0.3243, 0.3566, 0.2187)
BATTLE_LOOT_RESOURCE_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")

_EMPTY_BATTLE_TEXT_TOKENS: tuple[str, ...] = (
    "found no more enemy",
    "keinen feind mehr",
    "no more enemy when arriving",
)


def _norm_nonneg_int(value: object) -> int:
    return max(0, coerce_int(value, 0))


def _norm_nonneg_float(value: object) -> float:
    return max(0.0, coerce_finite_float(value, 0.0))


def is_empty_planet_battle_text(raw_text: str) -> bool:
    """Return True when battle text explicitly reports no defending fleet/planet encounter."""
    low = str(raw_text or "").strip().lower()
    return any(tok in low for tok in _EMPTY_BATTLE_TEXT_TOKENS)


def is_missing_detail_battle_win(
    *,
    outcome: str = "win",
    rounds: int = 0,
    pig_iron: int | float = 0,
    metal: int | float = 0,
    kryptonite: int | float = 0,
    spice: int | float = 0,
    raw_text: str = "",
) -> bool:
    """Return True for a won battle report that lacks full round/per-resource detail."""
    out_norm = str(outcome or "win").strip().lower()
    if out_norm not in ("", "win"):
        return False
    if int(rounds) > 0:
        return False
    if is_empty_planet_battle_text(raw_text):
        return False
    raw_sum = (
        _norm_nonneg_float(pig_iron)
        + _norm_nonneg_float(metal)
        + _norm_nonneg_float(kryptonite)
        + _norm_nonneg_float(spice)
    )
    return raw_sum <= 0.0


def has_unsplit_battle_loot(
    *,
    rounds: int = 0,
    pig_iron: int | float = 0,
    metal: int | float = 0,
    kryptonite: int | float = 0,
    spice: int | float = 0,
    loot_spice_eq: float | None = 0.0,
) -> bool:
    """Return True when a battle row carries only headline `loot_spice_eq` with 0 per-resource columns."""
    if int(rounds) > 0:
        return False
    if (
        _norm_nonneg_float(pig_iron) > 0.0
        or _norm_nonneg_float(metal) > 0.0
        or _norm_nonneg_float(kryptonite) > 0.0
        or _norm_nonneg_float(spice) > 0.0
    ):
        return False
    return _norm_nonneg_float(loot_spice_eq) > 0.0


def extract_reference_counts_from_mapping(raw: Mapping[str, object] | None) -> tuple[int, int, int, int] | None:
    """Extract positive `(pig_iron, metal, kryptonite, spice)` counts from a mapping, if non-zero."""
    if not isinstance(raw, Mapping):
        return None
    counts = (
        _norm_nonneg_int(raw.get("pig_iron")),
        _norm_nonneg_int(raw.get("metal")),
        _norm_nonneg_int(raw.get("kryptonite")),
        _norm_nonneg_int(raw.get("spice")),
    )
    return counts if sum(counts) > 0 else None


def split_spice_eq_into_resources(
    loot_spice_eq: float,
    *,
    reference_counts: tuple[int | float, int | float, int | float, int | float] | None = None,
) -> tuple[int, int, int, int]:
    """Split a Spice-equivalent loot headline into integer `(pig, metal, kry, spice)` counts."""
    target_speq = _norm_nonneg_float(loot_spice_eq)
    if target_speq <= 0.0:
        return (0, 0, 0, 0)

    weights = SPACIA_DEFAULT_LOOT_SHARES
    if reference_counts is not None:
        cand = tuple(_norm_nonneg_float(v) for v in reference_counts[:4])
        if len(cand) == 4 and sum(cand) > 0.0:
            weights = cand

    total_w = sum(weights)
    if total_w <= 0.0:
        weights = SPACIA_DEFAULT_LOOT_SHARES
        total_w = sum(weights)

    rates = tuple(max(0.1, float(MERCHANT_RATES_IN_SPICE[k])) for k in BATTLE_LOOT_RESOURCE_KEYS)
    eq_per_raw = sum((w / total_w) / r for w, r in zip(weights, rates, strict=True))
    if eq_per_raw <= 0.0:
        return (0, 0, 0, int(round(target_speq)))

    total_raw = target_speq / eq_per_raw
    split = tuple(max(0, int(round(total_raw * (w / total_w)))) for w in weights)
    if sum(split) == 0 and target_speq >= 1.0:
        max_idx = max(range(4), key=lambda idx: weights[idx])
        vals = [0, 0, 0, 0]
        vals[max_idx] = max(1, int(round(target_speq * rates[max_idx])))
        return (vals[0], vals[1], vals[2], vals[3])
    return (split[0], split[1], split[2], split[3])


def resolve_battle_loot_counts(
    *,
    rounds: int = 0,
    pig_iron: int | float = 0,
    metal: int | float = 0,
    kryptonite: int | float = 0,
    spice: int | float = 0,
    loot_spice_eq: float | None = 0.0,
    reference_counts: tuple[int | float, int | float, int | float, int | float] | None = None,
) -> tuple[int, int, int, int, float, bool]:
    """Return `(pig, metal, kry, spice, spice_eq, used_fallback)` resolving collapsed headline stubs."""
    p = _norm_nonneg_int(pig_iron)
    m = _norm_nonneg_int(metal)
    k = _norm_nonneg_int(kryptonite)
    s = _norm_nonneg_int(spice)
    speq = _norm_nonneg_float(loot_spice_eq)
    if p > 0 or m > 0 or k > 0 or s > 0:
        eff_speq = speq if speq > 0.0 else spice_equivalent({"pig_iron": p, "metal": m, "kryptonite": k, "spice": s})
        return (p, m, k, s, round(eff_speq, 3), False)
    if has_unsplit_battle_loot(
        rounds=rounds,
        pig_iron=p,
        metal=m,
        kryptonite=k,
        spice=s,
        loot_spice_eq=speq,
    ):
        sp, sm, sk, ss = split_spice_eq_into_resources(speq, reference_counts=reference_counts)
        return (sp, sm, sk, ss, round(speq, 3), True)
    return (0, 0, 0, 0, round(speq, 3), False)


def select_target_reference_counts(
    target_history: Iterable[tuple[float, tuple[int, int, int, int]]],
    *,
    before_ts: float | None = None,
) -> tuple[int, int, int, int] | None:
    """Select the closest prior (or latest available) full battle loot mix for a target coordinate."""
    prior_best: tuple[float, tuple[int, int, int, int]] | None = None
    latest_any: tuple[float, tuple[int, int, int, int]] | None = None
    cutoff = float(before_ts) if before_ts is not None and before_ts > 0.0 else None
    for row_ts, counts in target_history:
        if sum(counts) <= 0:
            continue
        if latest_any is None or row_ts > latest_any[0]:
            latest_any = (row_ts, counts)
        if cutoff is not None and row_ts <= cutoff and (prior_best is None or row_ts > prior_best[0]):
            prior_best = (row_ts, counts)
    if prior_best is not None:
        return prior_best[1]
    return latest_any[1] if latest_any is not None else None


def format_detail_missing_note(*, loot_spice_eq: float, target_reference_used: bool) -> str:
    """Format canonical audit note appended to `body_text` / `raw_text` on failed-expand fallback."""
    source_label = "target last full report mix" if target_reference_used else "Spacia default mix"
    return (
        f"[detail_missing: estimated from Looted {round(_norm_nonneg_float(loot_spice_eq), 3):g} using {source_label}]"
    )


__all__ = [
    "BATTLE_LOOT_RESOURCE_KEYS",
    "DETAIL_EXPAND_MAX_FAILURES",
    "SPACIA_DEFAULT_LOOT_SHARES",
    "WATCHDOG_DEDUPE_SECONDS",
    "WATCHDOG_MIN_ZERO_LOOT_WINS",
    "WATCHDOG_WINDOW_SECONDS",
    "extract_reference_counts_from_mapping",
    "format_detail_missing_note",
    "has_unsplit_battle_loot",
    "is_empty_planet_battle_text",
    "is_missing_detail_battle_win",
    "resolve_battle_loot_counts",
    "select_target_reference_counts",
    "split_spice_eq_into_resources",
]
