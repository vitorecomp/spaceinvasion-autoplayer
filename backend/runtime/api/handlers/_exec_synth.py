"""Synth network placement (`synth_place`) browser command handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.core.model import PlannedAction
from backend.parsing import parse_synth_page
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.bridge._helpers import sanitize_json_dict


@dataclass(frozen=True)
class SynthPlaceParams:
    """Parameters for `synth_place`."""

    dry_run: bool = True
    refresh: bool = False


def _cmd_synth_place(bridge: BrowserBridgeFacade, params: SynthPlaceParams) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        ctx = bridge.ctx
        if ctx.last_state is not None and ctx.last_snapshot_at >= 0.0 and not session.force_refresh:
            state = ctx.last_state
        else:
            live_client = session.get_client()
            snap = bridge.state_cache.read_snapshot(
                live_client,
                include_buildings=False,
                include_research=False,
                include_shipyard=False,
                include_home=False,
                priority="interactive",
            )
            try:
                obs_active = bool(live_client.last_snapshot_observed_active_planet)
            except AttributeError:
                obs_active = False
            state = bridge.state_cache.record_state(snap, fetched_home=False, observed_active_planet=obs_active)

        planet = state.active_planet() or (state.planets[0] if state.planets else None)
        pid = planet.planet_id if planet is not None else 0
        pcoords = planet.coords if planet is not None else ""
        planned = PlannedAction(
            priority="P2",
            kind="SYNTH_PLACE_NODES",
            planet_id=pid,
            planet_coords=pcoords,
            target_name="Synth Network",
            reason="Inspect Synth network and place free Synth nodes",
            executable_now=True,
        )
        # Dry runs still visit the live Synth page so the chooser runs on live state.
        exec_client = session.get_client() if params.dry_run else session.exec_client(planned)
        res_out = bridge.execute_and_summarize_browser(
            "synth_place", exec_client, state, planned, dry_run=params.dry_run
        )
        executor = ctx.pick_executor(params.dry_run)
        try:
            synth_info: object = executor.last_synth_info
        except AttributeError:
            synth_info = None
        if isinstance(synth_info, Mapping):
            raw_chosen = synth_info.get("chosen")
            res_out["chosen"] = list(raw_chosen) if isinstance(raw_chosen, list) else []
            res_out["total_value"] = synth_info.get("total_value", 0.0)
            raw_prod = synth_info.get("production_per_day")
            if isinstance(raw_prod, Mapping):
                res_out["production_per_day"] = dict(raw_prod)
        else:
            res_out["chosen"] = []
            res_out["total_value"] = 0.0
        res_out["synth_status"] = bridge.get_synth_status_locked()
        return sanitize_json_dict(res_out)

    return run_browser_command(bridge, "synth_place", {"dry_run": params.dry_run, "refresh": params.refresh}, _run)


def record_synth_nav_html(bridge: BrowserBridgeFacade, html: str) -> None:
    """Parse and persist `internalSynth` page state observed during passive `navigate`."""
    synth_st = parse_synth_page(html)
    if synth_st is None:
        return
    bridge.record_synth_state_locked(
        points=synth_st.points.points,
        used=synth_st.points.used,
        free=synth_st.points.free,
        active_ids=synth_st.active_ids,
        inactive_ids=synth_st.inactive_ids,
        synth_tier=synth_st.points.synth,
        energy=synth_st.energy,
        deleted=synth_st.points.deleted,
    )
    bridge.ctx.invalidate_dashboard_cache()


def register_synth_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register `synth_place` onto `registry`."""
    registry.command(
        "synth_place",
        needs_browser=True,
        mutates=True,
        summary="Inspect the Synth network and place free Synth points onto highest-value production nodes.",
        params=SynthPlaceParams,
    )(_cmd_synth_place)


__all__ = ["SynthPlaceParams", "record_synth_nav_html", "register_synth_handlers"]
