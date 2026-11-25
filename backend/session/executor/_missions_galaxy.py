"""Galaxy scan, ecology grading, and quick-spy state update helpers for `MissionRunner`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import re
import time
from typing import Protocol, runtime_checkable

from backend.core import catalog
from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.parsing.models import GalaxySlot, GameState, QueueJob
from backend.session.executor._missions_helpers import find_origin_planet
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority, safe_str

_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)


@runtime_checkable
class _GalaxyStepClient(Protocol):
    def step_galaxy_system(
        self,
        *,
        galaxy: int,
        system: int,
        pace: bool = False,
        priority: str = "normal",
    ) -> tuple[str, int, int]: ...


@runtime_checkable
class _LegacyOpenGalaxyClient(Protocol):
    def open_galaxy(
        self,
        *,
        galaxy: int | None = None,
        system: int | None = None,
        priority: str = "interactive",
    ) -> str: ...


def _supports_step_galaxy(client: BrowserClientLike) -> bool:
    if not isinstance(client, _GalaxyStepClient):
        return False
    mod = type(client).__module__
    if "unittest.mock" in mod:
        return "step_galaxy_system" in vars(client)
    return mod.startswith("backend")


def scan_galaxy_system(
    client: BrowserClientLike,
    action: PlannedAction,
) -> tuple[ExecutionResult, list[GalaxySlot]]:
    """Scan a Galaxy `[GG:SSS]` system and return `(ExecutionResult, parsed_slots)`."""
    tname_s = safe_str(action.target_name)
    coords_s = safe_str(action.planet_coords)
    m = _GAL_SYS_RE.search(tname_s) or _GAL_SYS_RE.search(coords_s)
    gal, sys_num = (int(m.group(1)), int(m.group(2))) if m else (1, 1)
    call_with_interactive_priority(client.ensure_in_game)
    if _supports_step_galaxy(client) and isinstance(client, _GalaxyStepClient):
        html, gal, sys_num = client.step_galaxy_system(
            galaxy=gal,
            system=sys_num,
            pace=True,
            priority="interactive",
        )
    else:
        open_client: _LegacyOpenGalaxyClient = client
        html = open_client.open_galaxy(galaxy=gal, system=sys_num)
        actual_coords = client.last_galaxy_coords
        if isinstance(actual_coords, tuple) and len(actual_coords) == 2:
            c0, c1 = actual_coords
            if isinstance(c0, int) and isinstance(c1, int):
                gal, sys_num = c0, c1
    slots = list(parse_galaxy_system_html(html, galaxy=gal, system=sys_num))
    occupied = [s for s in slots if s.status_color != "free"]
    yellows = [s for s in slots if s.status_color == "yellow"]
    spacias = [s for s in slots if s.is_spacia]
    result = ExecutionResult(
        executed=True,
        dry_run=False,
        action=action,
        message=(
            f"Scanned Galaxy [{gal:02d}:{sys_num:03d}]: "
            f"{len(occupied)} occupied ({len(yellows)} inactive yellow, {len(spacias)} Spacia)."
        ),
    )
    return result, slots


def evaluate_free_slot_ecology(
    ctx: ExecutorContext,
    action: PlannedAction,
    parsed_q_slots: list[GalaxySlot],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
) -> ExecutionResult | None:
    """Return graded free-slot ecology result when 2D Galaxy slots cover `t_pos`."""
    matched = next(
        (
            sl
            for sl in parsed_q_slots
            if sl.position == t_pos
            and sl.status_color == "free"
            and (sl.uninhabited_fields is not None or sl.colonize_max_fields is not None)
        ),
        None,
    )
    if matched is None:
        return None
    ctx.executed_timestamps.append(ctx.clock())
    if matched.uninhabited_fields is not None:
        eco_desc = f"{matched.uninhabited_fields} fields"
    else:
        c_min_f = matched.colonize_min_fields or matched.colonize_max_fields
        eco_desc = f"{c_min_f}–{matched.colonize_max_fields} fields"
    if matched.temperature is not None:
        eco_desc += f" ({matched.temperature}°C)"
    free_cnt = sum(
        1
        for sl in parsed_q_slots
        if sl.status_color == "free" and (sl.uninhabited_fields is not None or sl.colonize_max_fields is not None)
    )
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=action,
        message=(
            f"Probed free slot [{t_gal:02d}:{t_sys:03d}:{t_pos:02d}] ecology via 2D Galaxy: "
            f"{eco_desc} ({free_cnt} free slot(s) graded in [{t_gal:02d}:{t_sys:03d}])."
        ),
        validated=True,
    )


def build_quick_spy_updated_state(
    state: GameState,
    action: PlannedAction,
    updated_state: GameState | None,
    qspy: Mapping[str, object],
    *,
    t_gal: int,
    t_sys: int,
    t_pos: int,
    probe_count: int,
) -> GameState | None:
    """Deduct dispatched `s10` locally on stale overviews and append synthetic outbound spy job."""
    if updated_state is None:
        return None
    prev_origin = find_origin_planet(state, action.planet_id)
    prev_s10 = catalog.safe_int(prev_origin.ships.get("s10", 0), 0) if prev_origin is not None else 0
    raw_rem = qspy.get("remaining_probes")
    rem_probes = int(raw_rem) if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) and raw_rem >= 0 else None
    planets_out = list(updated_state.planets)
    for idx, planet in enumerate(planets_out):
        if planet.planet_id != action.planet_id:
            continue
        cur_s10 = catalog.safe_int(planet.ships.get("s10", 0), 0)
        new_s10 = cur_s10
        if rem_probes is not None and (cur_s10 >= prev_s10 or rem_probes < cur_s10):
            new_s10 = max(0, rem_probes)
        elif cur_s10 >= prev_s10 and cur_s10 > 0:
            new_s10 = max(0, cur_s10 - probe_count)
        if new_s10 != cur_s10:
            new_ships = dict(planet.ships)
            new_ships["s10"] = new_s10
            planets_out[idx] = replace(planet, ships=new_ships)
        break
    orig_coords = normalize_coords(str(action.planet_coords or (prev_origin.coords if prev_origin is not None else "")))
    dest_coords = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
    synth_job = QueueJob(
        category="fleet",
        name=f"Spy → [{dest_coords}]",
        remaining_text="in transit",
        remaining_seconds=1800.0,
        finish_ts=round(time.time() + 1800.0, 3),
        queue_slot=1,
        detail=f"Outbound · {probe_count}x s10",
        origin_coords=orig_coords,
    )
    return replace(
        updated_state,
        planets=tuple(planets_out),
        active_queues=tuple(list(updated_state.active_queues or ()) + [synth_job]),
    )


_evaluate_free_slot_ecology = evaluate_free_slot_ecology
