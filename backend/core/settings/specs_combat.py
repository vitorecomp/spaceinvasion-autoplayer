"""Canonical setting specs for the `combat` and `runtime` groups (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec
from backend.core.settings.specs_convoy import CONVOY_SPECS
from backend.core.settings.specs_inactive_raids import INACTIVE_RAID_SPECS
from backend.core.settings.specs_runtime import RUNTIME_SPECS
from backend.core.settings.specs_slot_yardstick import SLOT_YARDSTICK_SPECS
from backend.core.settings.specs_standing_save import ESCAPE_FUEL_SPECS, STANDING_SAVE_SPECS

COMBAT_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="allow_raids",
        title="Autonomous Espionage & Inactive/Spacia Raids",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Enable P1 SPY scouting and P2 ATTACK/RECYCLE waves against farms and debris.",
        mechanics_help=(
            "Enables P1 SPY scouting (s10 on inhabited planets and Spacia, refreshing intel older "
            "than 4h) and P2 ATTACK/RECYCLE harvest waves against yellow inactives, Spacia NPC "
            "planets, and rubble fields ranked by total resources per round-trip flight time (res/h), "
            "bounded by 1 + b10 concurrent fleet slots. Boolean toggle."
        ),
    ),
    *INACTIVE_RAID_SPECS,
    SettingSpec(
        key="allow_transport",
        title="Autonomous Inter-Planet Resource Transport",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Dispatch P1 TRANSPORT flights strictly between owned planets for shortages.",
        mechanics_help=(
            "Dispatches P1 TRANSPORT flights (s3/s2/s1) strictly between your own planets to supply "
            "P1/P2 resource shortfalls and bootstrap young colonies from surplus planets (respecting "
            "Spice fuel reserves and 85% recipient storage caps). Runs at Fleet Priority #2: after "
            "SPY (#1) and ahead of COLONIZE (#3) and ATTACK/RECYCLE (#4). Boolean toggle."
        ),
    ),
    SettingSpec(
        key="reserved_spy_slots",
        title="Reserved Spy Fleet Slots",
        group="combat",
        kind="int",
        default=1,
        min_value=0,
        max_value=10,
        step=1,
        unit="slots",
        control="number",
        bounds_label="default: 1 · 0–10 slots",
        summary="Fleet base (1 + b10) concurrent flight slots held exclusively for SPY missions.",
        mechanics_help=(
            "Number of Fleet base (1 + b10) concurrent flight seats held exclusively for SPY probe "
            "missions (#1) whenever ready spy targets and stationed s10 probes exist, enforcing the "
            "4-tier fleet priority SPY (#1) → TRANSPORT (#2) → COLONIZE (#3) → ATTACK & RECYCLE (#4). "
            "Accepts integers from 0 to 10."
        ),
    ),
    SettingSpec(
        key="spy_reserved_slots_only",
        title="Restrict Spy Probes to Reserved Slot(s) Only",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Cap SPY launches per planet to reserved_spy_slots without spilling into extra seats.",
        mechanics_help=(
            "When enabled, SPY probe launches on each planet are strictly capped to the Reserved Spy "
            "Fleet Slots count (reserved_spy_slots) and will never spill into extra unreserved fleet "
            "slots—keeping remaining Fleet base (1 + b10) slots free for TRANSPORT, COLONIZE, ATTACK, "
            "and RECYCLE flights. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="starbases_fly_missions",
        title="Allow Starbases on Raids & Stationing",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Allow Imperial starbases (s16) to fly in automatic raid fleets and inter-planet stationing.",
        mechanics_help=(
            "By default, Imperial starbases stay docked as the hub garrison and are excluded from automatic "
            "ATTACK raids and inter-planet STATION transfers (escape flights still include them). Enable to "
            "allow starbases to join raids and stationing flights. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="station_combat_hulls_enabled",
        title="Station Combat Hulls to Colonies",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Allow one-way STATION transfers of combat hulls to colonies without combat ships.",
        mechanics_help=(
            "Disabled by default under escape-everything doctrine: stationed colony fighters cannot defend an "
            "uncontested raid, consume fleet slots and Spice escaping, and split combat mass. Enable to restore "
            "legacy combat hull stationing alongside Recycler work transfers. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="spy_dispatch_planet_id",
        title="Designated Spy Dispatch Colony",
        group="combat",
        kind="planet_id",
        default=0,
        min_value=0,
        max_value=2**63 - 1,
        step=1,
        control="planet-select",
        bounds_label="default: 0 (Auto) · colony planet_id",
        summary="Lock SPY probe launches to one owned colony planet_id (0 = auto-select).",
        mechanics_help=(
            "Locks all SPY probe launches to a specific owned non-raid colony planet_id (holding SPY "
            "and prioritizing s10 construction there if its probe stock hits zero), or set 0 to "
            "automatically select the active or closest colony carrying stationed Spy probes (s10). "
            "Accepts 0 (Auto) or an owned colony ID."
        ),
    ),
    SettingSpec(
        key="allow_pvp_in_az",
        title="Allow Active-Player PvP Raids Inside Attack Zone",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Permit SPY/ATTACK against active players in your AZ with 3/24h Bash enforcement.",
        mechanics_help=(
            "Permits P2 SPY and ATTACK missions against active (light_red) players within your "
            "SpaceInvasion Attack Zone (AZ) tier, strictly enforcing the 3 attacks per 24 hours Bash "
            "rule per target planet and 6-hour cooldowns on newbie, vacation, or out-of-attackzone "
            "targets. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="combat_safety_margin",
        title="1:1 Combat Simulator Safety Margin",
        group="combat",
        kind="float",
        default=1.4,
        min_value=1.0,
        max_value=1000.0,
        step=0.1,
        unit="x",
        control="number",
        bounds_label="default: 1.4 · 1.0–1000.0x",
        summary="Minimum attacker-to-defender effective power ratio in the 1:1 combat simulator.",
        mechanics_help=(
            "Minimum attacker-to-defender effective power ratio required in SpaceInvasion Classic's "
            "zero-rapidfire 1:1 combat simulator (incorporating Weapons r11, Shield r12, and Defense "
            "r13 tech multipliers) before authorizing any ATTACK wave. Accepts floats from 1.0 to 1000.0."
        ),
    ),
    SettingSpec(
        key="raid_min_loot_spice_eq",
        title="Minimum Raid Plunder Threshold (Spice Eq)",
        group="combat",
        kind="float",
        default=1500.0,
        min_value=0.0,
        max_value=1e12,
        step=100.0,
        unit="SpEq",
        control="number",
        bounds_label="default: 1500 · >= 0 SpEq",
        summary="Minimum expected raid plunder in Spice-equivalent units (50% base, up to 70% with Fleeter).",
        mechanics_help=(
            "Minimum expected raid plunder (50% base, or 53%/57%/65%/70% with Fleeter tier 1–4) "
            "converted into Spice-equivalent units (4 : 2 : 2 : 1 standard value) required before "
            "committing cargo hulls, Spice flight fuel, and a 1 + b10 fleet slot to an ATTACK mission. "
            "Accepts floats of 0 or higher."
        ),
    ),
    SettingSpec(
        key="attack_min_res_per_hour",
        title="Min Attack Yield (res/h)",
        group="combat",
        kind="float",
        default=0.0,
        min_value=0.0,
        max_value=1e12,
        step=100.0,
        unit="res/h",
        control="number",
        bounds_label="default: 0 (off) · >= 0 res/h",
        summary="Minimum expected raid plunder per round-trip flight hour (0 disables filter).",
        mechanics_help=(
            "Minimum expected total plunder throughput per round-trip flight hour (Pig iron + Metal "
            "+ Kryptonite + Spice divided by round-trip hours) required from a candidate origin "
            "planet before triggering an ATTACK mission. Origins below this threshold are skipped so "
            "closer colonies can qualify; set to 0 to disable. Tutorial fight missions remain exempt."
        ),
    ),
    SettingSpec(
        key="recycle_min_res_per_hour",
        title="Min Recycle Yield (res/h)",
        group="combat",
        kind="float",
        default=0.0,
        min_value=0.0,
        max_value=1e12,
        step=100.0,
        unit="res/h",
        control="number",
        bounds_label="default: 0 (off) · >= 0 res/h",
        summary="Minimum expected debris recovery per round-trip Recycler flight hour (0 disables).",
        mechanics_help=(
            "Minimum expected debris recovery throughput per round-trip Recycler flight hour "
            "(expected collectible rubble divided by round-trip hours) required from a candidate "
            "origin planet before triggering a RECYCLE mission. Distant origins below this threshold "
            "are skipped so closer Recycler hubs can qualify; set to 0 to disable. Tutorial recycle "
            "missions remain exempt."
        ),
    ),
    *SLOT_YARDSTICK_SPECS,
    SettingSpec(
        key="raid_cargo_auto",
        title="Auto-Grow Raid Transmitter Fleet",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Automatically build Transmitters (s3) in small batches across idle yards when 12h marginal payback qualifies.",
        mechanics_help=(
            "When enabled, evaluates the 12h marginal payback of the next Transmitter (s3) from measured 24h "
            "per-raid shortfalls (lootable share minus cargo sent, when hulls were the limit) or cold-start "
            "target excess. Orders small batches at every idle non-raid yard with Weapons factory >= 8 using only "
            "stock above listed P0/P1 steps and protected hub starbase Metal orders."
        ),
    ),
    SettingSpec(
        key="raid_cargo_fill_share",
        title="Raid Cargo Target Share of Lootable Stock",
        group="combat",
        kind="float",
        default=0.5,
        min_value=0.05,
        max_value=1.0,
        step=0.05,
        control="number",
        bounds_label="default: 0.50 · 0.05–1.00",
        summary="Target fraction of current lootable raid stock covered by empire s1+s2+s3 capacity.",
        mechanics_help=(
            "Fraction of current lootable stock across undefended raid targets to match with empire cargo "
            "capacity (s1 + s2 + s3, docked and in flight), capped at the capacity of "
            "raid_cargo_max_transmitters Transmitters plus existing s1/s2 hulls. Accepts 0.05 to 1.00."
        ),
    ),
    SettingSpec(
        key="raid_cargo_max_transmitters",
        title="Max Auto-Built Raid Transmitters",
        group="combat",
        kind="int",
        default=600,
        min_value=0,
        max_value=1_000_000,
        step=20,
        unit="ships",
        control="number",
        bounds_label="default: 600 · 0–1000000 ships",
        summary="Maximum empire Transmitter (s3) fleet size for automatic raid cargo expansion.",
        mechanics_help=(
            "Upper bound on empire-wide Transmitters (s3, 250k cargo each) targeted by the automatic raid cargo "
            "rule. Stops ordering once owned plus queued Transmitters reach this cap. Accepts integers >= 0."
        ),
    ),
    SettingSpec(
        key="raid_cargo_fast_payback_hours",
        title="Raid Cargo Fast-Payback Hours",
        group="combat",
        kind="float",
        default=6.0,
        min_value=0.0,
        max_value=336.0,
        step=0.5,
        unit="h",
        control="number",
        bounds_label="default: 6.0 · 0–336 h",
        summary="Maximum block payback hours to promote auto raid-cargo Transmitters to P1 with transports.",
        mechanics_help=(
            "When the candidate Transmitter (s3) block pays back its Metal + Kryptonite cost within this many "
            "hours (measured from 24h won battle_reports loot or fallback excess loot), the order becomes P1, "
            "ignores the hub build reserve, pulls missing resources via transports, and ranks before Research "
            "and Starbase program steps. Accepts 0 to 336 hours."
        ),
    ),
    SettingSpec(
        key="allow_alien_attacks",
        title="Autonomous Alien Black Hole Attacks",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Dispatch P1 ALIEN_ATTACK missions against scanned Alien Black Holes using the assembled wave fleet.",
        mechanics_help=(
            "When enabled and the weekly Alien Wave fleet is assembled with remaining attacks, picks one P1 "
            "ALIEN_ATTACK at a time for the highest-emblem affordable Black Hole whose required ship types and power "
            "fit remaining wave capacity (white l1 below 25M points, l2+ at 25M+ points). Queued for fleet slots "
            "identically to a ready Large raid. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="alien_warship_auto",
        title="Auto-Build Warships for Alien Wave",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Automatically order Warships (s5) from local surplus to meet scanned Black Hole ship quotas.",
        mechanics_help=(
            "When enabled and a recent Alien scanner lists white l1 Black Holes requesting Warships (s5) whose "
            "required power fits within the 25% tactical wave cap including the target Warships, orders missing "
            "Warships at P2 (minimum 10, clamped to 48h queue) from surplus above the origin colony's next build "
            "reserve, up to alien_warship_max. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="alien_warship_max",
        title="Max Auto-Built Alien Warships",
        group="combat",
        kind="int",
        default=150,
        min_value=0,
        max_value=100_000,
        step=10,
        unit="ships",
        control="number",
        bounds_label="default: 150 · 0–100000 ships",
        summary="Maximum empire Warship (s5) fleet target for the automatic Alien Wave shipyard rule.",
        mechanics_help=(
            "Upper bound on total empire Warships (s5, docked + in-flight + queued) targeted by the automatic "
            "Alien Wave Warship rule when sizing up to scanned Black Hole requirements. Accepts 0 to 100000."
        ),
    ),
    *CONVOY_SPECS,
    SettingSpec(
        key="allow_fleetsave",
        title="P0 Automatic Hostile Escape Flight (SAVE)",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Launch immediate P0 SAVE Escape flights when incoming hostile attacks are detected.",
        mechanics_help=(
            "Launches an immediate P0 ESCAPE_FLIGHT (SAVE mission) whenever an incoming hostile fleet "
            "targets a colony, evacuating stationed ships and packing cargo in Spice → Kryptonite → "
            "Metal → Pig iron priority order; SpaceInvasion Classic Escape flights are invisible to "
            "Asteroid Galaxy scanners. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="fleet_save_fuel_reserve_spice",
        title="Fleet Hold Fuel Headroom Reserve",
        group="combat",
        kind="int",
        default=500,
        min_value=0,
        max_value=1_000_000_000_000,
        step=50,
        unit="Spice",
        control="number",
        bounds_label="default: 500 · >= 0 Spice",
        summary="Minimum cargo-hold fuel headroom floor used alongside the 3% hold-headroom rule.",
        mechanics_help=(
            "Minimum Spice capacity held back inside transport, hub convoy, and planned ESCAPE_FLIGHT cargo holds "
            "alongside the 3% capacity rule (`min(cap // 10, max(reserve, 3%))`). Separate from the planetary "
            "pad fuel floor (`escape_fuel_pad_floor_spice`), so this can stay at 500 while the pad keeps "
            "1.5x escape fuel. Accepts integers of 0 or higher."
        ),
    ),
    *ESCAPE_FUEL_SPECS,
    *STANDING_SAVE_SPECS,
)

__all__ = ["COMBAT_SPECS", "RUNTIME_SPECS"]
