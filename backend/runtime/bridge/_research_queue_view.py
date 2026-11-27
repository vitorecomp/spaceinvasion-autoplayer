"""Serialized `research_queue` view and read-only command payload builder."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.coercion import cap_json_int, coerce_finite_float
from backend.core.model import GameState, Resources
from backend.planner.research_program import select_lab_planet
from backend.planner.research_queue import ResearchQueueEntry, build_research_queue
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge.urplasma_status import (
    get_active_co_planned_research_rows,
    get_urplasma_dashboard_status,
)


def _res_bundle(res: Resources) -> dict[str, int]:
    return {
        "pig_iron": cap_json_int(int(res.pig_iron)),
        "metal": cap_json_int(int(res.metal)),
        "kryptonite": cap_json_int(int(res.kryptonite)),
        "spice": cap_json_int(int(res.spice)),
    }


def serialize_research_queue_entry(entry: ResearchQueueEntry) -> dict[str, object]:
    """Convert one `ResearchQueueEntry` into JSON-safe dict matching `ResearchQueueItemData`."""
    row: dict[str, object] = {
        "position": int(entry.position),
        "research_key": str(entry.research_key),
        "target_id": int(entry.target_id),
        "research_name": str(entry.research_name),
        "target_level": cap_json_int(int(entry.target_level)),
        "lab_seconds": round(coerce_finite_float(entry.lab_seconds, 0.0), 1),
        "cost": _res_bundle(entry.cost),
        "value": round(coerce_finite_float(entry.value, 0.0), 2),
        "value_per_lab_hour": round(coerce_finite_float(entry.value_per_lab_hour, 0.0), 2),
        "entry_class": str(entry.entry_class),
        "state": str(entry.state),
        "missing": _res_bundle(entry.missing),
        "resource_eta_seconds": round(coerce_finite_float(entry.resource_eta_seconds, 0.0), 1)
        if entry.resource_eta_seconds is not None
        else None,
        "reason": str(entry.reason),
        "value_basis": str(entry.value_basis),
    }
    if entry.finish_ts is not None:
        row["finish_ts"] = round(coerce_finite_float(entry.finish_ts, 0.0), 3)
    return row


def build_research_queue_list(
    ctx: BridgeContext,
    state: GameState | None,
) -> list[dict[str, object]]:
    """Return ordered numbered queue entries for `/dashboard` or `research_queue`."""
    if state is None:
        return []
    co_rows = get_active_co_planned_research_rows(ctx)
    entries = build_research_queue(state, ctx.strategy_config, planned_research_rows=co_rows)
    return [serialize_research_queue_entry(e) for e in entries]


def build_research_queue_payload(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    space_pass_status: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build complete `research_queue` API command response."""
    lab = select_lab_planet(state) if state is not None else None
    max_idle = max(0.0, coerce_finite_float(ctx.strategy_config.research_max_idle_minutes, 10.0))
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "research_queue",
            "queue": build_research_queue_list(ctx, state),
            "ledger": get_urplasma_dashboard_status(ctx, state, space_pass_status=space_pass_status),
            "lab_planet_id": int(lab.planet_id) if lab is not None else None,
            "lab_planet_name": str(lab.name or "") if lab is not None else "",
            "lab_level": int(lab.building_level(8)) if lab is not None else 0,
            "max_idle_minutes": round(max_idle, 2),
        }
    )
