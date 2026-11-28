"""Typed API payload dataclasses for battle-based raid statistics and game statistics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT, JsonDict
from backend.runtime.api.payloads.state import ResourceBundle


@dataclass(frozen=True)
class RaidSliceStatsPayload:
    """Overall or per-target raid statistics derived from launches and battle reports."""

    _ts_open_record: ClassVar[bool] = True

    attacks: int = field(default=0, metadata=OPT)
    attempts: int = field(default=0, metadata=OPT)
    battles: int = field(default=0, metadata=OPT)
    wins: int = field(default=0, metadata=OPT)
    attack_wins: int = field(default=0, metadata=OPT)
    losses: int = field(default=0, metadata=OPT)
    attack_losses: int = field(default=0, metadata=OPT)
    attacks_pending: int = field(default=0, metadata=OPT)
    success_rate: float = field(default=0.0, metadata=OPT)
    attack_success_rate: float = field(default=0.0, metadata=OPT)
    total_loot: ResourceBundle = field(default_factory=ResourceBundle, metadata=OPT)
    avg_loot: ResourceBundle = field(default_factory=ResourceBundle, metadata=OPT)
    total_loot_spice_eq: float = field(default=0.0, metadata=OPT)
    avg_loot_spice_eq: float = field(default=0.0, metadata=OPT)
    recency_weighted_loot_spice_eq: float = field(default=0.0, metadata=OPT)
    last_outcome: str = field(default="", metadata=OPT)
    last_attacked_ts: float = field(default=0.0, metadata=OPT)
    last_loot: ResourceBundle | None = field(default=None, metadata=OPT)
    last_loot_spice_eq: float = field(default=0.0, metadata=OPT)
    last_attack: JsonDict | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class RaidStatsPayload:
    """`raid_stats` object attached to `GameStatePayload` and `attack_results`."""

    _ts_open_record: ClassVar[bool] = True

    overall: RaidSliceStatsPayload = field(default_factory=RaidSliceStatsPayload, metadata=OPT)
    per_target: dict[str, RaidSliceStatsPayload] = field(default_factory=dict, metadata=OPT)
    history: list[JsonDict] = field(default_factory=list, metadata=OPT)
    battle_reports: list[JsonDict] = field(default_factory=list, metadata=OPT)
    hub_convoy: JsonDict = field(default_factory=dict, metadata=OPT)
    hub_lender: JsonDict = field(default_factory=dict, metadata=OPT)
    hub_truth: JsonDict = field(default_factory=dict, metadata=OPT)
    value_plan: JsonDict = field(default_factory=dict, metadata=OPT)
    starbase_value_weights: dict[str, float] = field(default_factory=dict, metadata=OPT)
    slot_yardstick_history: JsonDict = field(default_factory=dict, metadata=OPT)
    bash_blocks: list[JsonDict] = field(default_factory=list, metadata=OPT)
    blocked_targets: dict[str, JsonDict] = field(default_factory=dict, metadata=OPT)
    telemetry_summary: JsonDict = field(default_factory=dict, metadata=OPT)
    transmitter_status: JsonDict = field(default_factory=dict, metadata=OPT)
    total_24h: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class RaidTargetPayload:
    """Enriched per-target row inside `GameStatePayload.raid_targets` and espionage payloads."""

    _ts_open_record: ClassVar[bool] = True

    coords: str = field(default="", metadata=OPT)
    owner: str = field(default="", metadata=OPT)
    planet_name: str = field(default="", metadata=OPT)
    status_color: str = field(default="", metadata=OPT)
    is_inactive: bool = field(default=False, metadata=OPT)
    is_spacia: bool = field(default=False, metadata=OPT)
    has_debris: bool = field(default=False, metadata=OPT)
    has_spy_intel: bool = field(default=False, metadata=OPT)
    blocked_until_ts: float = field(default=0.0, metadata=OPT)
    block_reason: str = field(default="", metadata=OPT)
    bash_hits: int = field(default=0, metadata=OPT)
    last_blocked_ts: float = field(default=0.0, metadata=OPT)
    attacks: int = field(default=0, metadata=OPT)
    attack_attempts: int = field(default=0, metadata=OPT)
    battles: int = field(default=0, metadata=OPT)
    attack_wins: int = field(default=0, metadata=OPT)
    attack_losses: int = field(default=0, metadata=OPT)
    attacks_pending: int = field(default=0, metadata=OPT)
    attack_success_rate: float | None = field(default=None, metadata=OPT)
    avg_attack_loot: ResourceBundle | None = field(default=None, metadata=OPT)
    avg_attack_loot_spice_eq: float | None = field(default=None, metadata=OPT)
    total_attack_loot: ResourceBundle | None = field(default=None, metadata=OPT)
    total_attack_loot_spice_eq: float | None = field(default=None, metadata=OPT)
    recency_weighted_loot_spice_eq: float | None = field(default=None, metadata=OPT)
    last_attack_outcome: str = field(default="", metadata=OPT)
    last_attack_loot: ResourceBundle | None = field(default=None, metadata=OPT)
    last_attack_loot_spice_eq: float | None = field(default=None, metadata=OPT)
    last_attack_ts: float = field(default=0.0, metadata=OPT)


@dataclass(frozen=True)
class GameStatisticsPayload:
    """Persisted `action=internalStatistics` ("My Statistics", overall sheet) counters."""

    read_ts: float | None = field(default=None, metadata=OPT)
    start_date: str | None = field(default=None, metadata=OPT)
    fleet_points: int | None = field(default=None, metadata=OPT)
    building_points: int | None = field(default=None, metadata=OPT)
    research_points: int | None = field(default=None, metadata=OPT)
    total_points: int | None = field(default=None, metadata=OPT)
    pig_iron_mined: int | None = field(default=None, metadata=OPT)
    metal_produced: int | None = field(default=None, metadata=OPT)
    kryptonite_mined: int | None = field(default=None, metadata=OPT)
    spice_mined: int | None = field(default=None, metadata=OPT)
    non_battle_ships_built: int | None = field(default=None, metadata=OPT)
    battleships_built: int | None = field(default=None, metadata=OPT)
    fuel_costs: int | None = field(default=None, metadata=OPT)
    colonization_flights: int | None = field(default=None, metadata=OPT)
    transported_resources_spice: int | None = field(default=None, metadata=OPT)
    transported_resources: int | None = field(default=None, metadata=OPT)
    spy_missions: int | None = field(default=None, metadata=OPT)
    recycled_resources_spice: int | None = field(default=None, metadata=OPT)
    recycled_resources: int | None = field(default=None, metadata=OPT)
    captured_resources_spice: int | None = field(default=None, metadata=OPT)
    captured_resources: int | None = field(default=None, metadata=OPT)
    involved_battles: int | None = field(default=None, metadata=OPT)
    initiated_battles: int | None = field(default=None, metadata=OPT)
    battles_won: int | None = field(default=None, metadata=OPT)
    battles_lost: int | None = field(default=None, metadata=OPT)
    units_destroyed_attack: int | None = field(default=None, metadata=OPT)
    units_lost_attack: int | None = field(default=None, metadata=OPT)
    alien_attacks: int | None = field(default=None, metadata=OPT)
    war_emblems_received: int | None = field(default=None, metadata=OPT)
    synth_energy: int | None = field(default=None, metadata=OPT)
