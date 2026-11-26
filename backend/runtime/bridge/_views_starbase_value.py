"""Dashboard Starbase value summary and Metal-equivalent weighted telemetry annotations."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.starbase_value import NEUTRAL_RESOURCE_WEIGHTS, weighted_resource_value
from backend.planner._starbase_value_state import compute_state_starbase_value


def build_dashboard_starbase_value(
    dash_state: GameState | None,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Compute `/dashboard` `starbase_value` summary block from live state and config."""
    if dash_state is None:
        return {
            "active": False,
            "weights": dict(NEUTRAL_RESOURCE_WEIGHTS),
            "smeltable_share": 1.0,
            "window_hours": 168.0,
            "binding_resource": None,
            "reason": "no_state",
        }
    eff_now = now_ts if now_ts is not None else (dash_state.timestamp if dash_state.timestamp > 0 else None)
    sb_val = compute_state_starbase_value(dash_state, cfg, now_ts=eff_now)
    meta = sb_val.meta if isinstance(sb_val.meta, Mapping) else {}
    return {
        "active": bool(sb_val.active),
        "weights": sb_val.weights.as_mapping(),
        "smeltable_share": round(float(sb_val.smeltable_share), 4),
        "window_hours": round(float(sb_val.window_hours), 2),
        "binding_resource": str(meta.get("binding_resource")) if meta.get("binding_resource") else None,
        "reason": str(meta.get("reason")) if meta.get("reason") else None,
    }


def annotate_hourly_prod_weighted(
    prod: Mapping[str, object],
    starbase_value: Mapping[str, object],
) -> dict[str, object]:
    """Attach `weighted_meq_per_hour` alongside raw hourly production totals."""
    out = dict(prod)
    raw_w = starbase_value.get("weights")
    weights: Mapping[str, float] | None = (
        {str(k): coerce_finite_float(v, 0.0) for k, v in raw_w.items()} if isinstance(raw_w, Mapping) else None
    )
    bundle = {
        "pig_iron": max(0.0, coerce_finite_float(out.get("pig_iron_per_hour"), 0.0)),
        "metal": max(0.0, coerce_finite_float(out.get("metal_per_hour"), 0.0)),
        "kryptonite": max(0.0, coerce_finite_float(out.get("kryptonite_per_hour"), 0.0)),
        "spice": max(0.0, coerce_finite_float(out.get("spice_per_hour"), 0.0)),
    }
    out["weighted_meq_per_hour"] = round(weighted_resource_value(bundle, weights), 1)
    return out


def annotate_loot_recycle_summary_weighted(
    summary: Mapping[str, object],
    starbase_value: Mapping[str, object],
) -> dict[str, object]:
    """Attach Metal-equivalent weighted totals alongside raw raid/recycle totals."""
    out = dict(summary)
    raw_w = starbase_value.get("weights")
    weights: Mapping[str, float] | None = (
        {str(k): coerce_finite_float(v, 0.0) for k, v in raw_w.items()} if isinstance(raw_w, Mapping) else None
    )
    has_stolen_parts = any(k in out for k in ("stolen_pig_iron", "stolen_metal", "stolen_kryptonite", "stolen_spice"))
    has_rec_parts = any(
        k in out for k in ("recycled_pig_iron", "recycled_metal", "recycled_kryptonite", "recycled_spice")
    )
    if has_stolen_parts:
        stolen_b = {
            "pig_iron": max(0.0, coerce_finite_float(out.get("stolen_pig_iron"), 0.0)),
            "metal": max(0.0, coerce_finite_float(out.get("stolen_metal"), 0.0)),
            "kryptonite": max(0.0, coerce_finite_float(out.get("stolen_kryptonite"), 0.0)),
            "spice": max(0.0, coerce_finite_float(out.get("stolen_spice"), 0.0)),
        }
        w_stolen = weighted_resource_value(stolen_b, weights)
    else:
        w_stolen = max(0.0, coerce_finite_float(out.get("total_stolen"), 0.0))
    if has_rec_parts:
        rec_b = {
            "pig_iron": max(0.0, coerce_finite_float(out.get("recycled_pig_iron"), 0.0)),
            "metal": max(0.0, coerce_finite_float(out.get("recycled_metal"), 0.0)),
            "kryptonite": max(0.0, coerce_finite_float(out.get("recycled_kryptonite"), 0.0)),
            "spice": max(0.0, coerce_finite_float(out.get("recycled_spice"), 0.0)),
        }
        w_recycled = weighted_resource_value(rec_b, weights)
    else:
        w_recycled = max(0.0, coerce_finite_float(out.get("total_recycled"), 0.0))
    out["total_stolen_weighted_meq"] = round(w_stolen, 1)
    out["total_recycled_weighted_meq"] = round(w_recycled, 1)
    out["grand_total_weighted_meq"] = round(w_stolen + w_recycled, 1)
    return out


def prepare_dashboard_economy_and_weighted_views(
    envelope: Mapping[str, object],
    static_val: Mapping[str, object],
    current_hourly_prod: Mapping[str, object],
    loot_rec: Mapping[str, object],
    toggles_raw: Mapping[int, int],
) -> tuple[dict[str, int], dict[str, dict[str, object]], dict[str, object], dict[str, object]]:
    """Combine furnace 24h toggle counts with Starbase weighted production and loot/recycle summaries."""
    toggles_24h = {str(int(k)): max(0, int(v)) for k, v in sorted(toggles_raw.items()) if int(k) > 0 and int(v) > 0}
    raw_econ = static_val.get("planet_economies", {})
    planet_economies = (
        {
            str(pid_k): {**dict(econ_v), "furnace_toggles_24h": toggles_24h.get(str(pid_k), 0)}
            for pid_k, econ_v in raw_econ.items()
            if isinstance(econ_v, Mapping)
        }
        if isinstance(raw_econ, Mapping)
        else {}
    )
    raw_sb_val = envelope.get("starbase_value")
    sb_val_map: Mapping[str, object] = raw_sb_val if isinstance(raw_sb_val, Mapping) else {}
    cur_prod_out = annotate_hourly_prod_weighted(current_hourly_prod, sb_val_map)
    raw_lr_sum = loot_rec.get("summary")
    lr_sum_out = annotate_loot_recycle_summary_weighted(
        raw_lr_sum if isinstance(raw_lr_sum, Mapping) else {}, sb_val_map
    )
    return toggles_24h, planet_economies, cur_prod_out, lr_sum_out


__all__ = [
    "annotate_hourly_prod_weighted",
    "annotate_loot_recycle_summary_weighted",
    "build_dashboard_starbase_value",
    "prepare_dashboard_economy_and_weighted_views",
]
