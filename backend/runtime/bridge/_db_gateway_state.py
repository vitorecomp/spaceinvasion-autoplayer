"""State snapshots, rank history, economy rates, hourly production, and action history mixin."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
import time

from backend.combat._points_helpers import estimate_hourly_economy
from backend.combat.points import estimate_account_points
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, game_state_from_dict, normalize_planet_type
from backend.db import queries as _dbq
from backend.db.dto import LatestStateHotRecord, StateSnapshotRecord
from backend.db.dto.serializers import (
    hourly_production_to_dict,
    loot_recycle_window_to_dict,
    rank_sample_to_dict,
    recent_action_to_dict,
    tutorial_progress_to_dict,
)
from backend.db.repos import (
    PlanetSnapshotInput,
    RankSnapshotInput,
    StateSnapshotInput,
    refresh_colony_candidates_hot,
    refresh_galaxy_sectors_hot,
)
from backend.runtime.bridge._db_gateway_common import (
    _clean_str,
    _GatewayCore,
    _loads_dict,
    _loads_list,
    _safe_float,
    _safe_int,
    attach_escape_snapshot_hwm,
    sync_snapshot_tutorial_progress,
)


def _to_planet_inputs(state: GameState) -> list[PlanetSnapshotInput]:
    return [
        PlanetSnapshotInput(
            planet_id=int(p.planet_id),
            coords=str(p.coords),
            name=str(p.name),
            planet_type=normalize_planet_type(p),
            temperature=int(p.temperature),
            fields_used=int(p.fields_used),
            fields_max=int(p.fields_max),
            pig_iron=int(p.resources.pig_iron),
            metal=int(p.resources.metal),
            kryptonite=int(p.resources.kryptonite),
            spice=int(p.resources.spice),
            energy_produced=int(p.energy.produced),
            energy_used=int(p.energy.used),
            buildings={str(k): int(v) for k, v in p.buildings.items()},
            ships={str(k): int(v) for k, v in p.ships.items()},
            defense={str(k): int(v) for k, v in p.defense.items()},
            economy_rates={str(k): int(v) for k, v in p.economy_rates.items()},
        )
        for p in state.planets
    ]


class _StateGatewayMixin(_GatewayCore):
    """Empire snapshots, rank progression, economy rates, hourly production, and actions."""

    def record_state_snapshot(
        self,
        state: GameState,
        *,
        planet_min_interval_seconds: float = 120.0,
        rank_min_interval_seconds: float = 300.0,
    ) -> list[dict[str, object]]:
        """Persist rank, planet, economy, tutorial, hot empire, and latest GameState atomically."""
        est = estimate_account_points(state)
        econ = estimate_hourly_economy(state)
        now_ts = _safe_float(state.timestamp, 0.0)
        if now_ts <= 0.0:
            now_ts = time.time()
        planet_inputs = _to_planet_inputs(state)
        own_coords = [nc for p in state.planets if (nc := normalize_coords(str(p.coords).strip()))]
        latest_meta = asdict(state)
        latest_meta.pop("raid_stats", None)
        latest_meta.pop("raid_targets", None)

        with self._store.repositories() as repos:
            rk_res = repos.snapshots.record_rank_snapshot(
                RankSnapshotInput(
                    universe_id=int(state.universe_id),
                    nickname=str(state.nickname),
                    server_points=state.account_points,
                    server_rank=state.account_rank,
                    estimated_points=_safe_float(est.get("estimated_points"), 0.0),
                    pts_per_hr=_safe_float(econ.get("pts_per_hr_steady"), 0.0),
                    spice_value=_safe_float(est.get("spice_value"), 0.0),
                    planets=len(state.planets),
                    ts=now_ts,
                ),
                min_interval_seconds=rank_min_interval_seconds,
            )
            ps_count = repos.snapshots.record_planet_snapshots(
                planet_inputs,
                researches={str(k): int(v) for k, v in state.researches.items()},
                universe_id=int(state.universe_id),
                planet_min_interval_seconds=planet_min_interval_seconds,
                ts=now_ts,
            )
            sync_snapshot_tutorial_progress(repos.telemetry, state.tutorial, now_ts)
            own_set = frozenset(own_coords)
            own_changed = self._last_own_planet_coords is None or own_set != self._last_own_planet_coords
            marked_own = repos.intel.mark_own_planets(own_coords) if own_coords else 0
            touched = repos.snapshots.sync_empire_planets_hot(
                planet_inputs, universe_id=int(state.universe_id), ts=now_ts
            )
            if own_coords and (own_changed or touched or marked_own > 0):
                refresh_colony_candidates_hot(repos.session, own_coords, ts=now_ts)
            if touched:
                refresh_galaxy_sectors_hot(repos.session, touched, ts=now_ts)
            attach_escape_snapshot_hwm(repos.telemetry, latest_meta, self._last_recorded_exec_action_id, now_ts)
            repos.settings.upsert_meta_json("latest_game_state", latest_meta, ts=now_ts)
            did_tel = bool(rk_res is not None or ps_count > 0 or touched or own_changed or marked_own > 0)
            did_raid = bool(own_changed or touched or marked_own > 0)
            self._record_tx_own_xids(repos)
        self._last_own_planet_coords = own_set
        self._bump_change(telemetry=did_tel, raid_targets=did_raid)
        return self.get_rank_samples()

    def record_full_state_snapshot(
        self,
        state: GameState,
        plan: Sequence[object] = (),
        *,
        source: str = "advisor",
        min_interval_seconds: float = 0.0,
    ) -> int:
        """Persist a full `GameState` + action `plan` snapshot into `state_snapshots` and `latest_state_hot`."""
        now_ts = max(0.0, _safe_float(state.timestamp, 0.0)) or time.time()
        skip_id = self._skip_full_snapshot_if_recent(
            state, source=source, now_ts=now_ts, min_interval_seconds=min_interval_seconds
        )
        if skip_id is not None:
            return skip_id
        plan_payload: list[object] = [
            asdict(a)
            if (is_dataclass(a) and not isinstance(a, type))
            else (dict(a) if isinstance(a, Mapping) else str(a))
            for a in plan
        ]
        snap_in = StateSnapshotInput(
            source=source,
            universe_id=int(state.universe_id),
            user_id=int(state.user_id),
            nickname=str(state.nickname),
            active_planet_id=int(state.active_planet_id or 0),
            planet_count=len(state.planets),
            state_payload=asdict(state),
            plan_payload=plan_payload,
            ts=now_ts,
        )
        with self._store.repositories() as repos:
            row_id = repos.snapshots.record_full_state_snapshot(snap_in, min_interval_seconds=min_interval_seconds)
            self._note_full_snapshot_result(
                repos,
                state,
                source=source,
                now_ts=now_ts,
                row_id=row_id,
                min_interval_seconds=min_interval_seconds,
            )
            self._record_tx_own_xids(repos)
        self._bump_change(telemetry=False, raid_targets=False)
        return row_id

    @staticmethod
    def _snap_to_dict(
        rec: LatestStateHotRecord | StateSnapshotRecord,
        *,
        row_id: int,
        include_payload: bool,
    ) -> dict[str, object]:
        out: dict[str, object] = {
            "id": game_data.cap_json_int(row_id),
            "ts": rec.ts,
            "source": rec.source,
            "universe_id": game_data.cap_json_int(rec.universe_id),
            "user_id": game_data.cap_json_int(rec.user_id),
            "nickname": rec.nickname,
            "active_planet_id": game_data.cap_json_int(rec.active_planet_id),
            "planet_count": game_data.cap_json_int(rec.planet_count),
            "planned_action_count": game_data.cap_json_int(rec.planned_action_count),
        }
        if include_payload:
            out.update({"state": _loads_dict(rec.state_json or "{}"), "plan": _loads_list(rec.plan_json or "[]")})
        return out

    def get_latest_state_hot(self, *, include_payload: bool = True) -> dict[str, object] | None:
        """Read latest operational state snapshot from `latest_state_hot` (fallback `state_snapshots`)."""
        with self._read_repositories() as repos:
            rec = repos.snapshots.get_latest_state_hot(include_payload=include_payload)
        if rec is None:
            return None
        return self._snap_to_dict(rec, row_id=rec.source_snapshot_id, include_payload=include_payload)

    def get_state_snapshots(self, *, limit: int = 20, include_payload: bool = False) -> list[dict[str, object]]:
        """List recent full state/plan snapshots newest first."""
        with self._read_repositories() as repos:
            rows = repos.snapshots.list_state_snapshots(limit=limit, include_payload=include_payload)
        return [self._snap_to_dict(rec, row_id=rec.id, include_payload=include_payload) for rec in rows]

    def get_recent_actions(self, limit: int = 25) -> list[dict[str, object]]:
        """Return recent commander action audit records ordered newest first."""
        with self._store.repositories() as repos:
            rows = repos.telemetry.list_recent_actions(limit=limit)
        return [recent_action_to_dict(r) for r in rows]

    def get_tutorial_history(self) -> list[dict[str, object]]:
        """Return persisted tutorial milestone progression ordered by step."""
        with self._read_repositories() as repos:
            rows = repos.telemetry.list_tutorial_progress()
        return [tutorial_progress_to_dict(r) for r in rows]

    def load_latest_game_state(self) -> GameState | None:
        """Load the latest persisted `GameState` from `meta['latest_game_state']`."""
        raw = self.load_meta_json("latest_game_state")
        if not isinstance(raw, Mapping):
            return None
        try:
            return game_state_from_dict({str(k): v for k, v in raw.items()})
        except (KeyError, TypeError, ValueError):
            return None

    def get_rank_samples(self, *, limit: int = 240) -> list[dict[str, object]]:
        """Return chronological rank history samples (without PII)."""
        with self._read_repositories() as repos:
            rows = repos.snapshots.list_rank_history(limit=limit)
        return [rank_sample_to_dict(r) for r in rows]

    def save_economy_rates(
        self, planet_id: int, coords: str, rates: Mapping[str, int], ts: float | None = None
    ) -> None:
        """Persist cached building production throttle percentages for one planet."""
        if not rates:
            return
        clean = {game_data.safe_key(k): _safe_int(v, 0) for k, v in rates.items()}
        with self._read_repositories() as repos:
            repos.telemetry.upsert_economy_rates(planet_id, coords, clean, ts=ts)
            self._record_tx_own_xids(repos)
        self._bump_change(telemetry=True, raid_targets=False)

    def get_all_economy_rates(self) -> dict[int, dict[str, int]]:
        """Return `{planet_id: {building_key: pct}}` across all cached planets."""
        with self._read_repositories() as repos:
            records = repos.telemetry.get_all_economy_rates()
        return {
            game_data.cap_json_int(pid): {
                _clean_str(game_data.safe_key(k)): game_data.cap_json_int(v) for k, v in rec.rates.items()
            }
            for pid, rec in records.items()
        }

    def record_hourly_production(
        self,
        pig_iron_per_hour: float = 0.0,
        metal_per_hour: float = 0.0,
        kryptonite_per_hour: float = 0.0,
        spice_per_hour: float = 0.0,
        total_per_hour: float = 0.0,
        speq_per_hour: float = 0.0,
        planet_count: int = 0,
        active_builders: int = 0,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Record at most one empire production sample per UTC minute bucket."""
        with self._store.repositories() as repos:
            rec, inserted = repos.telemetry.record_hourly_production(
                pig_iron_per_hour=pig_iron_per_hour,
                metal_per_hour=metal_per_hour,
                kryptonite_per_hour=kryptonite_per_hour,
                spice_per_hour=spice_per_hour,
                total_per_hour=total_per_hour,
                speq_per_hour=speq_per_hour,
                planet_count=planet_count,
                active_builders=active_builders,
                ts=ts,
            )
            if inserted:
                self._record_tx_own_xids(repos)
        if inserted:
            self._bump_change(telemetry=True, raid_targets=False)
        out = hourly_production_to_dict(rec)
        out.pop("id", None)
        out["inserted"] = inserted
        return out

    def get_hourly_production_history(self, limit: int = 120) -> list[dict[str, object]]:
        """Return chronological per-minute empire production snapshots."""
        with self._store.repositories() as repos:
            rows = repos.telemetry.list_hourly_production(limit=limit)
        out: list[dict[str, object]] = []
        for rec in rows:
            item = hourly_production_to_dict(rec)
            item.pop("id", None)
            out.append(item)
        return out

    def get_loot_recycle_hourly(self, *, hours: int = 24, now_ts: float | None = None) -> dict[str, object]:
        """Return continuous chronological hourly loot + recycle series and KPI summary."""
        with self._store.repositories() as repos:
            if _dbq.query_needs_loot_recycle_backfill(repos.session):
                repos.telemetry.refresh_loot_recycle_hourly(ts=now_ts)
            history, summary = repos.telemetry.get_loot_recycle_hourly(hours=hours, now_ts=now_ts)
        return loot_recycle_window_to_dict(history, summary)

    def get_last_throttle_timestamps(self, *, building_id: int = 2) -> dict[int, float]:
        """Return `{planet_id: last_ts}` for live executed `THROTTLE_BUILDING` actions."""
        with self._store.session() as session:
            return _dbq.query_last_throttle_timestamps(session, building_id=building_id)

    def get_last_throttle_events(self, *, building_id: int = 2) -> dict[int, dict[str, object]]:
        """Return `{planet_id: {'ts', 'target_pct', 'reason'}}` for newest executed live throttle."""
        with self._store.session() as session:
            return _dbq.query_last_throttle_events(session, building_id=building_id)

    def get_furnace_toggles_24h(
        self, *, now_ts: float | None = None, window_seconds: float = 86_400.0, building_id: int = 2
    ) -> dict[int, int]:
        """Return `{planet_id: count}` of executed live Blast furnace toggles within `window_seconds`."""
        eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
        with self._store.session() as session:
            return _dbq.query_furnace_toggles_24h(
                session, since_ts=eff_now - max(0.0, float(window_seconds)), building_id=building_id
            )

    def get_recent_executed_action_kinds(self, *, limit: int = 5) -> list[str]:
        """Return up to `limit` newest executed non-dry-run action kinds (newest first)."""
        with self._store.session() as session:
            return list(_dbq.query_recent_executed_action_kinds(session, limit=limit))

    def count_spy_fleet_opens_since(self, *, since_ts: float, until_ts: float | None = None) -> int:
        """Count non-dry-run `SPY` rows in `[since_ts, until_ts]` that opened `internalFleet`."""
        with self._store.session() as s:
            return int(_dbq.query_spy_fleet_opens_since(s, since_ts=since_ts, until_ts=until_ts))

    def record_action(
        self,
        *,
        source: str,
        command: str,
        action: object = None,
        executed: bool = False,
        dry_run: bool = False,
        message: str = "",
        details: Mapping[str, object] | None = None,
        ts: float | None = None,
    ) -> None:
        """Append one commander action audit record to `action_history`."""
        if is_dataclass(action) and not isinstance(action, type):
            act_map: dict[str, object] = asdict(action)
        elif isinstance(action, Mapping):
            act_map = {str(k): v for k, v in action.items()}
        else:
            act_map = {}

        act_kind = (_clean_str(act_map.get("kind")) or _clean_str(command)).upper()
        with self._store.repositories() as repos:
            row_dto = repos.telemetry.record_action(
                source=source,
                command=command,
                priority=_clean_str(act_map.get("priority")),
                kind=act_kind,
                planet_id=_safe_int(act_map.get("planet_id")) if act_map.get("planet_id") is not None else None,
                planet_coords=_clean_str(act_map.get("planet_coords")),
                target_id=_safe_int(act_map.get("target_id")) if act_map.get("target_id") is not None else None,
                target_name=_clean_str(act_map.get("target_name")),
                target_level=_safe_int(act_map.get("target_level"))
                if act_map.get("target_level") is not None
                else None,
                executed=executed,
                dry_run=dry_run,
                reason=_clean_str(act_map.get("reason")),
                message=message,
                details=details,
                ts=ts,
            )
            self._record_tx_own_xids(repos)
        if executed and not dry_run:
            self._last_recorded_exec_action_id = max(self._last_recorded_exec_action_id, int(row_dto.id))
        is_raid_kind = act_kind in {"ATTACK", "SPY", "COLONIZE", "RECYCLE", "SCAN_GALAXY", "EXPEDITION"}
        self._bump_change(telemetry=True, raid_targets=is_raid_kind)


__all__ = ["_StateGatewayMixin"]
