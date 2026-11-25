# Strategy Settings Reference

Generated from `backend.core.settings`. Every surviving `StrategyConfig` field is listed below.

Removed legacy `ga_nn` keys (ignored on load, rejected on strict API patches): `ga_horizon_steps`, `ga_nn_weight`, `ga_seed`.

## Planner Engine & Empire Doctrine

Core planning engine selection, playstyle doctrine weighting, multi-planet scheduling scope, and colony expansion field thresholds.

| Setting | Type | Default | Bounds / Choices | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `autonomy_profile` | `enum` | `safe` | `safe` \| `autonomous` \| `custom` | Named automation capability preset ('safe', 'autonomous', or 'custom'). |
| `planner_mode` | `enum` | `priority` | `priority` \| `ai_planner` | Active autonomous planner engine (rule-based P0-P3 vs full-horizon AI-Planner). |
| `ai_adaptive_execution` | `bool` | `false` | `true` \| `false` | Enable Plan v2 adaptive smelting, remote lab starts, and drift re-tuning. |
| `ai_resource_spare_pct` | `float` | `10.0` | `0.0` .. `100.0` % | Soft spare resource share allocated to Fleet Planner hulls and tech unlocks. |
| `playstyle` | `enum` | `fleeter` | `fleeter` \| `hybrid` \| `miner` | Doctrine weighting for research ordering and shipyard hull quotas. |
| `allow_multi_planet` | `bool` | `true` | `true` \| `false` | Schedule buildings, power, warehouses, and fleets across all owned colonies. |
| `max_planets` | `int` | `11` | `1` .. `50` planets | Upper cap on normal colonies before halting autonomous colonization. |
| `planet_limit_from_universe` | `bool` | `true` | `true` \| `false` | Read max normal planets daily from internalUniverse; fallback to max_planets, capped on refusals. |
| `min_colony_fields` | `int` | `300` | `50` .. `600` fields | Minimum buildable field count required by the colony grader and COLONIZE selector. |
| `min_free_fields_warning` | `int` | `20` | `1` .. `1000` fields | Free-field buffer below which a non-executable colony space advisory fires. |

- **`autonomy_profile` (Autonomy Profile)**: Tracks whether strategy toggles follow a built-in profile ('autonomous' for full unattended play or 'safe' for conservative code defaults) or manual edits ('custom'). A fresh PostgreSQL database boots as 'autonomous'; existing stored databases without this field load as 'custom'. Switch via 'apply_profile'; manual 'update_config' changes on profiled keys flip this label to 'custom' while keeping values.
- **`planner_mode` (Planner Mode)**: Selects between the deterministic rule-based P0–P3 heuristic pipeline (priority) and the full-horizon sequential rollout optimizer (ai_planner, auto-unlocks for live bot execution at 11/11 colonies). Legacy 'ga_nn' profiles normalize to 'priority' on load.
- **`ai_adaptive_execution` (Adaptive AI-Planner Execution)**: Enables Plan v2 adaptive execution: per-colony Blast furnace (b2) 2:1 smelting control, immediate remote Research lab starts across colonies, in-flight ship hull ownership accounting, plan-sized transport fleet scaling up to 25% of hourly Metal and Kryptonite income, and drift-triggered background path re-tuning. Boolean toggle.
- **`ai_resource_spare_pct` (AI-Planner Spare Resource Budget (%))**: Percentage of surplus planetary resources (after reserving the next waiting P1 AI-Planner build or research step) that Fleet Planner may spend on shipyard hulls and fleet unlock research. Accepts floats from 0.0 to 100.0.
- **`playstyle` (Playstyle Doctrine)**: Weights P2 research ordering and shipyard hull quotas toward offensive warships and combat/drive technologies (fleeter), compound mine ROI payback (miner), or a balanced empire progression (hybrid). Applies whenever research or shipyard automation is enabled.
- **`allow_multi_planet` (Multi-Planet Empire Planning)**: Evaluates construction queues, energy balance, warehouse caps, and fleet dispatch across every owned colony and Asteroid instead of restricting planning to the currently active planet. Respects SpaceInvasion Classic slot rules for normal planets, solar-only Asteroids (1 build slot), and isolated [RK] raid colonies.
- **`max_planets` (Max Empire Planets Cap)**: Caps total normal planets (owned colonies plus outbound COLONIZE flights) before halting autonomous Colony ship (s8) dispatches; SpaceInvasion Classic permits 1 homeworld plus up to 10 normal colonies (11 total, excluding Asteroids and [RK] raid colonies). Accepts integers from 1 to 50.
- **`planet_limit_from_universe` (Read Planet Limit from Universe Page)**: Reads the universe base planet limit once per Europe/Berlin day from internalUniverse and falls back to max_planets when unknown, capped for 7 days after two consecutive refused colonization arrivals. Disable to use max_planets directly.
- **`min_colony_fields` (Minimum Colony Fields Target)**: Minimum buildable planet size required by the colony grader and P2 COLONIZE selector, favoring Prime Mid-Orbit positions 7–12 capable of rolling 300+ fields so late-game mines and Fusion plants never stall on slot exhaustion. Accepts integers from 50 to 600 fields.
- **`min_free_fields_warning` (Low Free Fields Advisory Threshold)**: Raises a P3 non-executable colony space advisory (executable_now=False) and steers power upgrades toward compact Fusion plant levels once remaining buildable slots (fields_max - fields_used) drop at or below this buffer. Accepts integers from 1 to 1000 fields.

## Economy, Power & Storage Automation

Blast furnace (b2) 2:1 Pig iron throttling, planetary power generation policy, warehouse overflow guards, research/shipyard queues, and free IDT spins.

| Setting | Type | Default | Bounds / Choices | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `auto_throttle_blast_furnace` | `bool` | `true` | `true` \| `false` | Automatically toggle Blast furnace (b2) 0%/100% to avoid Pig iron starvation. |
| `blast_pig_iron_max_share` | `float` | `0.7` | `0.1` .. `1.0` | Maximum share of gross Pig iron output that Blast furnace (b2) may smelt. |
| `merchant_mode` | `bool` | `false` | `true` \| `false` | Score mine payback with NPC Merchant ratios (6:2.5:3:1) and skip Blast furnace. |
| `forbid_planetary_solar` | `bool` | `false` | `true` \| `false` | Rely exclusively on Fusion plant (b5) on normal planets (Asteroids exempt). |
| `hot_planet_solar_temp_threshold` | `int` | `40` | `-273` .. `1000` °C | Minimum planet temperature before emergency power considers orbital Solar cells. |
| `storage_warn_ratio` | `float` | `0.85` | `0.1` .. `0.99` | Warehouse fill fraction triggering P1 storage upgrades (b11-b14). |
| `allow_research` | `bool` | `true` | `true` \| `false` | Enable P2 account-wide RESEARCH starts from the highest Research lab. |
| `allow_fleet_research` | `bool` | `true` | `true` \| `false` | Spend spare Fleet Planner budget on ship unlock prerequisites and r3-r15 targets. |
| `allow_shipyard` | `bool` | `true` | `true` \| `false` | Enable P2 Weapons factory (b9) ship builds toward shipyard_targets quotas. |
| `allow_transmitter` | `bool` | `false` | `true` \| `false` | Claim the daily login bonus and free IDT spins (up to 10 per Europe/Berlin day; never spends Urplasma). |
| `allow_free_building_upgrades` | `bool` | `false` | `true` \| `false` | Activate free +3% slots whenever Industry offers a free slot; stops for the day on failure. |
| `allow_synth_nodes` | `bool` | `false` | `true` \| `false` | Check the Synth network daily and automatically spend free Synth points on best economy nodes. |
| `shipyard_targets` | `int_map` | `11 entries` | `0` .. `1000000000` ships | Per-ship-slug target hull counts maintained by autonomous shipyard queues. |
| `fleet_research_targets` | `int_map` | `{}` | `0` .. `100` level | Per-research-key target levels pursued using Fleet Planner spare resources. |
| `starbase_program_enabled` | `bool` | `true` | `true` \| `false` | Enable the ordered Weapons factory L13, first squadron, and surplus sink Imperial starbase program. |
| `starbase_min_weapons_factory_level` | `int` | `13` | `1` .. `50` level | Minimum Weapons factory (b9) level built at the hub before Imperial starbase production begins. |
| `starbase_first_squadron` | `int` | `3` | `0` .. `1000` ships | Initial Imperial starbase (s16) garrison target prioritized at P1 once r15 >= 2 and b9 >= target. |
| `starbase_sink_enabled` | `bool` | `true` | `true` \| `false` | Build extra P2 Imperial starbases at the hub when own stock covers a full ship above next-step reserves. |
| `starbase_colony_shipyards_enabled` | `bool` | `true` | `true` \| `false` | Allow non-hub colonies with Weapons factory >= threshold to build P2 Imperial starbases locally. |
| `starbase_station_to_hub_enabled` | `bool` | `true` | `true` \| `false` | Automatically STATION newly built Imperial starbases from colonies to the hub. |
| `starbase_shipyard_max_planets` | `int` | `0` | `0` .. `50` planets | Maximum number of planets allowed to expand Weapons factory to build Imperial starbases (0 = auto). |
| `starbase_queue_horizon_hours` | `float` | `12.0` | `0.0` .. `48.0` h | Hours of Imperial starbase work to keep queued per eligible shipyard before topping up. |
| `solar_cells_mode` | `enum` | `off` | `off` \| `trial` \| `all` | Control whether cost-compared orbital Solar cells (s9) replace Fusion plant upgrades. |
| `solar_cells_trial_planet_id` | `planet_id` | `0` | `0` (auto) or colony `planet_id` | Target owned colony planet_id when solar_cells_mode is 'trial'. |
| `solar_vs_fusion_cost_ratio` | `float` | `0.5` | `0.05` .. `5.0` | Max Spice-eq ratio vs next Fusion plant before Solar cells (s9) win. |
| `solar_cells_max_per_planet` | `int` | `1000` | `0` .. `100000` cells | Maximum stationed plus queued Solar cells (s9) permitted on one planet. |

- **`auto_throttle_blast_furnace` (Auto-Throttle Blast Furnace (b2))**: Automatically throttles Blast furnace (b2) to 0% via P1 THROTTLE_BUILDING when 2:1 Pig iron smelting starves frontier Pig iron upgrades or when Metal storage is 98%+ full while Pig iron storage has headroom, then restores 100% when Metal is needed. In SpaceInvasion Classic, b2 consumes 2 Pig iron per 1 Metal and is not boosted by Mining technology (r1).
- **`blast_pig_iron_max_share` (Max Blast Furnace Pig Iron Share)**: Maximum share of gross Pig iron mine (b1) hourly output that Blast furnace (b2) may consume through its 2:1 smelting ratio before the planner holds further b2 levels or pauses smelting to preserve positive net Pig iron income. Accepts float ratios from 0.10 to 1.00.
- **`merchant_mode` (Merchant Exchange Mode (Skip b2))**: Evaluates mine payback ROI using NPC Merchant trade ratios (6 : 2.5 : 3 : 1 Pig iron / Metal / Kryptonite / Spice) instead of standard player ratios (4 : 2 : 2 : 1) and skips Blast furnace (b2) construction when Metal is sourced via trader swaps. Boolean toggle.
- **`forbid_planetary_solar` (Forbid Solar Power on Normal Planets)**: Forbids Thermosolar plant (b6) and combat-destructible orbital Solar cells (s9) on normal planets—relying exclusively on Fusion plant (b5) scaled by Energy technology (r2) and scheduling P1 step-down DEMOLISH_BUILDING of existing b6 levels when spare energy covers the loss. Asteroids remain exempt because SpaceInvasion Classic restricts Asteroids to solar power only.
- **`hot_planet_solar_temp_threshold` (Hot Planet Solar Temperature Threshold (°C))**: Minimum colony temperature in °C required before emergency power recovery considers orbital Solar cells (s9) on tight-field normal planets when forbid_planetary_solar is disabled; hot inner-orbit slots boost solar yield whereas cold outer slots boost Spice mine (b4) output. Accepts integers from -273 to 1000 °C.
- **`storage_warn_ratio` (Warehouse Overflow Warning Ratio)**: Schedules P1 warehouse upgrades (b11–b14: Pig iron, Metal, Kryptonite, or Spice warehouse) as soon as stored stock divided by warehouse capacity reaches this threshold, preventing SpaceInvasion mines from halting extraction at 100% cap. Accepts float ratios from 0.10 to 0.99.
- **`allow_research` (Autonomous Research Queue)**: Queues P2 account-wide RESEARCH upgrades (r1–r15) from the colony with the highest Research lab (b8) level whenever the global research slot is idle; research duration scales with max(1, b8) * speedup when base duration <= 100 days (8,640,000 s), or max(1, b8) without speedup above 100 days, and is unaffected by Microsystem (b17). Boolean toggle.
- **`allow_fleet_research` (Fleet & Ship Unlock Research (Spare Budget))**: Spends Fleet Planner soft spare resources (ai_resource_spare_pct, after reserving the next waiting P1 AI-Planner step) on P2 RESEARCH upgrades to auto-unlock recursive prerequisites for configured shipyard_targets hulls and reach fleet_research_targets levels (r3–r15). Holds the Research lab whenever AI-Planner has a ready or next-waiting P1 research step; requires allow_research enabled.
- **`allow_shipyard` (Autonomous Shipyard Construction)**: Enables P2 BUILD_SHIP orders at Weapons factory (b9) to maintain configured shipyard_targets quotas (Spy probe s10, Transports, Recycler s11, Colony ship s8, and combat hulls), where per-unit build time divides by b9 * 2^b17 * speedup. Boolean toggle.
- **`allow_transmitter` (Daily Free Interdimensional Transmitter Spin)**: Schedules P2 ACTIVATE_TRANSMITTER to collect the daily login bonus and spin every available free Interdimensional Transmitter charge (up to 10 spins per Europe/Berlin server day), strictly guarded by _freeSpins >= 1 and idtSrc == 1 so zero paid Urplasma is ever spent. Boolean toggle.
- **`allow_free_building_upgrades` (Free Building Upgrades (+3% Output))**: Schedules P2 ACTIVATE_BUILDING_UPGRADE across both modes whenever Industry offers a free (o=0) slot (max 5/day Europe/Berlin), in priority order (Kryptonite, Spice, Blast furnace, Fusion, Pig iron up to 5 each); only clicks o=0 links with ': 0' confirm, stops on failure.
- **`allow_synth_nodes` (Automatic Synth Network Node Placement)**: Refreshes the Synth network once per Europe/Berlin day and schedules P2 SYNTH_PLACE_NODES whenever free Synth points are available, picking the highest weighted daily Spice-equivalent connected extension. Never triggers resets, node upgrades, or core exchanges. Boolean toggle.
- **`shipyard_targets` (Shipyard Hull Quotas)**: Mapping of canonical hyphenated ship slugs (for example 'spy-probe', 'recycler', 'colony-ship', 'battleship') to desired empire hull counts. Accepts integer values from 0 to 1,000,000,000 per ship slug.
- **`fleet_research_targets` (Fleet Research Target Levels)**: Mapping of research keys (r3–r15) to desired minimum levels pursued when allow_fleet_research is enabled. Setting a key to 0 removes its target. Accepts integer levels from 0 to 100.
- **`starbase_program_enabled` (Imperial Starbase Program)**: Activates once normal planets reach max_planets and the research program is active or complete: raises the research hub's Weapons factory to starbase_min_weapons_factory_level at P1 (ranked right after the research program step), builds the starbase_first_squadron garrison at P1 with inter-planet transport support, and optionally converts hub surplus into additional starbases at P2.
- **`starbase_min_weapons_factory_level` (Starbase Hub Weapons Factory Level)**: Target Weapons factory (b9) level on the hub planet (and prerequisite buildings such as Development center 3) built at P1 by the Imperial starbase program. Imperial starbases require at least level 13.
- **`starbase_first_squadron` (Imperial Starbase First Squadron)**: Number of Imperial starbases (s16) counted across docked, in-flight, and Weapons factory queued ships before leaving P1 squadron build mode. Accepts integers from 0 to 1,000.
- **`starbase_sink_enabled` (Imperial Starbase Surplus Sink)**: After starbase_first_squadron is met, emits a P2 BUILD_SHIP s16 x1 order at the hub whenever the hub's own stock covers one Imperial starbase above the cost reserved for the hub's next build and research steps. Never requests inter-planet transports.
- **`starbase_colony_shipyards_enabled` (Colony Starbase Shipyards)**: Enables P2 BUILD_SHIP s16 x1 orders on non-hub colonies whose Weapons factory reaches starbase_min_weapons_factory_level, and unlocks colony b9 1->13 capacity expansion under Starbase payback when empire demand (income + 3-day stock backlog) exceeds hub shipyard capacity.
- **`starbase_station_to_hub_enabled` (Gather Colony Starbases to Hub)**: Emits P2 STATION flights carrying only Imperial starbases (s16) from colonies back to the hub once a colony has no starbase queued, at most once every 2 hours per colony. Leaves starbases_fly_missions false for raids and generic ship stationing.
- **`starbase_shipyard_max_planets` (Max Starbase Shipyard Planets)**: When 0, additional colony shipyards are unlocked automatically whenever capacity payback justifies them against hub Microsystem accelerator (b17). Values > 0 cap total active/expanded b9 >= threshold planets.
- **`starbase_queue_horizon_hours` (Starbase Shipyard Queue Horizon)**: When > 0 and queued starbase work falls below horizon/2 hours, emits one P2 BUILD_SHIP s16 batch topping the shipyard queue up to horizon hours from local stock above P0/P1 reserves (clamped to the 48 h package limit and capped before any planned/active b9 or b17 capacity upgrade). Set 0 for legacy single-ship idle ordering.
- **`solar_cells_mode` (Solar Cells Power Mode)**: Controls orbital Solar cells (s9) vs Fusion plant (b5) Merchant Spice-equivalent comparison (Pig iron 6 : Metal 2.5 : Kryptonite 3 : Spice 1). 'off' preserves legacy forbid_planetary_solar behavior; 'trial' enables Solar cells on solar_cells_trial_planet_id (overriding forbid_planetary_solar on that planet); 'all' enables cost-compared Solar cells across every colony. Updates take effect immediately in priority mode and trigger AI drift replanning when adaptive execution is active.
- **`solar_cells_trial_planet_id` (Solar Cells Trial Colony)**: Selects the single owned colony planet_id allowed to use cost-compared orbital Solar cells (s9) when solar_cells_mode is 'trial' (0 leaves all colonies on legacy power policy). Takes precedence over forbid_planetary_solar on the selected colony while unselected colonies follow 'off'.
- **`solar_vs_fusion_cost_ratio` (Solar vs Fusion Cost Ratio Threshold)**: Prefers orbital Solar cells (s9) over upgrading Fusion plant (b5) whenever the Spice-equivalent cost of cells supplying the Fusion energy delta (including Weapons factory level 1 once when b9 is 0) is at most this fraction of the Fusion upgrade cost. Accepts finite floats from 0.05 to 5.0.
- **`solar_cells_max_per_planet` (Max Solar Cells per Planet)**: Hard per-planet ceiling on stationed plus queued orbital Solar cells (s9). Once a solar-enabled planet reaches this cap, further energy demand falls back to Fusion plant (b5). Accepts integers from 0 to 100,000.

## Galaxy Scanner & Sweep Pacing

3-mode galaxy scanner: scheduled Homeworld galaxy full-arrow sweeps (1-400), out-of-galaxy Strategic Spacia sector refreshes, manual Full Universe serpentine arrow scans, click pacing, and free-slot colonization.

| Setting | Type | Default | Bounds / Choices | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `allow_galaxy_scan` | `bool` | `false` | `true` \| `false` | Enable scheduled Home Galaxy sweeps and Strategic Spacia sector refreshes. |
| `galaxy_scan_block_other_actions` | `bool` | `true` | `true` \| `false` | Keep Chrome exclusively on internalGalaxy during multi-page sweeps (P0 SAVE exempt). |
| `home_galaxy_sweeps_per_day` | `int` | `2` | `0` .. `24` runs/day | Scheduled full 1–400 sequential arrow sweeps of the Homeworld galaxy per 24 hours. |
| `home_galaxy_min_page_delay_seconds` | `float` | `0.15` | `0.0` .. `60.0` s | Minimum elapsed seconds between consecutive arrow steps during Current Galaxy Sweep. |
| `home_galaxy_block_size` | `int` | `50` | `1` .. `400` systems | Maximum solar systems scanned per block before pausing to avoid anti-bot triggers. |
| `home_galaxy_block_interval_minutes` | `float` | `5.0` | `0.0` .. `1440.0` min | Cooldown interval in minutes between consecutive X-system scan blocks. |
| `strategic_sweep_budget` | `int` | `50` | `0` .. `400` systems | Maximum out-of-galaxy Spacia-rich systems refreshed per Strategic Sweep batch. |
| `strategic_sweep_min_interval_minutes` | `int` | `60` | `5` .. `1440` min | Minimum minutes between Strategic Sweep runs and minimum age per refreshed sector. |
| `strategic_sweep_min_spacia` | `int` | `2` | `1` .. `16` Spacia | Minimum Spacia NPC planets in an out-of-galaxy system to qualify for Strategic Sweep. |
| `galaxy_scan_click_delay_seconds` | `float` | `1.5` | `0.2` .. `60.0` s | Base delay in seconds between consecutive Galaxy page navigation clicks. |
| `galaxy_scan_click_jitter_seconds` | `float` | `0.6` | `0.0` .. `30.0` s | Uniform +/- jitter offset around the base Galaxy click delay. |
| `allow_colonize` | `bool` | `false` | `true` \| `false` | Launch Colony ships (s8) on verified 300+-field candidates up to max_planets. |
| `galaxy_sweep_pages` | `int` | `100` | `1` .. `400` pages | Legacy fallback page count for explicit custom galaxy_sweep calls. |
| `galaxy_sweep_interval_seconds` | `int` | `270` | `30` .. `86400` s | Legacy interval retained for backward-compatible profile loading. |
| `galaxy_scan_explore_first` | `bool` | `true` | `true` \| `false` | Legacy Phase-1 explore flag retained for tutorial/custom batch compatibility. |
| `galaxy_scan_refresh_pct` | `int` | `0` | `0` .. `100` % | Legacy refresh/discovery split retained for backward compatibility. |
| `galaxy_scan_all_galaxies` | `bool` | `false` | `true` \| `false` | Legacy all-galaxy flag retained for backward compatibility. |
| `galaxy_scan_near_weight` | `float` | `2.0` | `0.0` .. `20.0` | Legacy sector-scoring proximity weight. |
| `galaxy_scan_attack_weight` | `float` | `3.0` | `0.0` .. `20.0` | Legacy sector-scoring raid-affinity weight. |

- **`allow_galaxy_scan` (Autonomous Galaxy Scanner & Background Sweep)**: Enables the background 3-mode Galaxy Scanner worker: Type 1 full-arrow sweeps of your Homeworld galaxy (1–400) N times per day and Type 2 Strategic Sector refreshes of out-of-galaxy Spacia-dense systems within your configured budget and cooldown. Manual sweeps (including Type 3 Full Universe Scan) remain available on demand. Boolean toggle.
- **`galaxy_scan_block_other_actions` (Block Other Browser Actions During Galaxy Scan)**: Keeps Chrome exclusively on internalGalaxy during multi-page Galaxy sweeps so step_galaxy_system arrow chains are never interrupted by Commander ticks, economy syncs, or manual live page jumps. Defers autonomous ticks until the sweep finishes, warns on manual live browser actions mid-scan, and still lets Pause, disabling Galaxy Scan, or P0 emergency Escape Flights (SAVE) interrupt immediately. Boolean toggle.
- **`home_galaxy_sweeps_per_day` (Current Galaxy Sweep Frequency (Runs / Day))**: Type 1 (Current Galaxy Sweep): number of times per 24 hours the background scanner walks all 400 systems (1–400) of your Homeworld galaxy sequentially via single-click arrows (spaced evenly every 86400 / N seconds). Set to 0 to disable scheduled Home Galaxy sweeps while keeping manual triggers active. Accepts integers from 0 to 24.
- **`home_galaxy_min_page_delay_seconds` (Current Galaxy Sweep Min Time Between Pages (s))**: Type 1 (Current Galaxy Sweep): minimum elapsed wall-clock seconds between consecutive in-place arrow steps across systems 1–400 (measured from the start of the previous page step so AJAX and DB time is already subtracted, reusing a single attached ChromeDriver session across the entire sweep). Set to 0.0 for unthrottled arrow speed (server rate-limit guards remain active). Accepts floats from 0.0 to 60.0 seconds.
- **`home_galaxy_block_size` (Galaxy Scan Block Size (Systems / Block))**: Chunk size X (systems per block) for sequential arrow scans (Current Galaxy Sweep 1–400 and Full Universe Scan). After scanning X systems, the scanner releases Chrome and waits home_galaxy_block_interval_minutes before resuming at the saved cursor. Set to 400 to scan an entire galaxy in a single block. Accepts integers from 1 to 400.
- **`home_galaxy_block_interval_minutes` (Galaxy Scan Interval Between Blocks (min))**: Cooldown interval Y (in minutes) waited between consecutive blocks of home_galaxy_block_size systems during Current Galaxy Sweep and Full Universe Scan so rapid arrow bursts never trigger server anti-bot gates. Normal bot actions continue freely during the interval. Set to 0 to disable inter-block cooldowns. Accepts numbers from 0 to 1440 minutes.
- **`strategic_sweep_budget` (Strategic Sector Sweep Budget (Systems / Run))**: Type 2 (Strategic Sector Sweep): maximum number of previously scanned solar systems outside your Homeworld galaxy with high Spacia concentration refreshed per batch, ranked by Spacia count × staleness and ordered along a smooth walk. Set to 0 to disable automatic Strategic Sweeps. Accepts integers from 0 to 400 systems.
- **`strategic_sweep_min_interval_minutes` (Strategic Sweep Min Interval & Sector Cooldown (min))**: Type 2 cooldown in minutes enforced on both the minimum interval between consecutive Strategic Sector Sweep batches and the minimum staleness age required before any individual out-of-galaxy Spacia sector is eligible for refresh again. Accepts integers from 5 to 1440 minutes.
- **`strategic_sweep_min_spacia` (Strategic Sweep Min Spacia Planets per System)**: Minimum number of Spacia NPC planets observed in a solar system outside your Homeworld galaxy for that sector to enter the Type 2 Strategic Sector Sweep pool. Accepts integers from 1 to 16.
- **`galaxy_scan_click_delay_seconds` (Time Between Galaxy Scan Clicks (s))**: Base delay in seconds waited between consecutive step_galaxy_system / si.navigate page clicks during multi-page Galaxy sweeps to stay safely under SpaceInvasion's 30-page-view rate-limit cooldown. Accepts floats from 0.2 to 60.0 seconds.
- **`galaxy_scan_click_jitter_seconds` (Random Jitter Between Galaxy Scan Pages (s))**: Uniform random +/-jitter offset in seconds added around galaxy_scan_click_delay_seconds on each Galaxy sweep page step (floored at 0.2s total wait) so page navigation cadence stays organic rather than fixed-interval. Accepts floats from 0.0 to 30.0 seconds.
- **`allow_colonize` (Autonomous Free-Slot Colonization)**: Probes non-discarded free slots (Prime Mid-Orbit 7–12 first) until qualified 300+-field candidates cover max_planets minus allocated colonies, then launches stationed Colony ships (s8) on verified 300+-field candidates when 1 + b10 fleet slots permit. Boolean toggle.
- **`galaxy_sweep_pages` (Legacy Galaxy Sweep Pages per Cycle)**: Retained for backward compatibility when custom explicit-page sweeps omit `mode`.
- **`galaxy_sweep_interval_seconds` (Legacy Max Background Galaxy Sweep Interval (s))**: Superseded by `home_galaxy_sweeps_per_day` and `strategic_sweep_min_interval_minutes`.
- **`galaxy_scan_explore_first` (Legacy Smart Scan Explore First)**: Superseded by the 3-mode Galaxy Scanner (`home`, `strategic`, `universe`).
- **`galaxy_scan_refresh_pct` (Legacy Smart Scan Refresh Split (%))**: Superseded by the 3-mode Galaxy Scanner (`home`, `strategic`, `universe`).
- **`galaxy_scan_all_galaxies` (Legacy Smart Scan All Galaxies Scope)**: Superseded by Type 2 Strategic Sector Sweep and Type 3 Manual Full Universe Scan.
- **`galaxy_scan_near_weight` (Legacy Smart Scan Proximity Weight)**: Retained for sector table distance/affinity scoring and backward compatibility.
- **`galaxy_scan_attack_weight` (Legacy Smart Scan Attack Affinity Weight)**: Retained for sector table raid-affinity scoring and backward compatibility.

## Espionage, Raiding & Fleet Safety

Reserved spy probe flight seats, spy origin colony selection, zero-rapidfire 1:1 combat simulator gates, 3/24h Bash tracking, and P0 SAVE Escape flights.

| Setting | Type | Default | Bounds / Choices | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `allow_raids` | `bool` | `false` | `true` \| `false` | Enable P1 SPY scouting and P2 ATTACK/RECYCLE waves against farms and debris. |
| `allow_transport` | `bool` | `false` | `true` \| `false` | Dispatch P1 TRANSPORT flights strictly between owned planets for shortages. |
| `reserved_spy_slots` | `int` | `1` | `0` .. `10` slots | Fleet base (1 + b10) concurrent flight slots held exclusively for SPY missions. |
| `spy_reserved_slots_only` | `bool` | `false` | `true` \| `false` | Cap SPY launches per planet to reserved_spy_slots without spilling into extra seats. |
| `starbases_fly_missions` | `bool` | `false` | `true` \| `false` | Allow Imperial starbases (s16) to fly in automatic raid fleets and inter-planet stationing. |
| `spy_dispatch_planet_id` | `planet_id` | `0` | `0` (auto) or colony `planet_id` | Lock SPY probe launches to one owned colony planet_id (0 = auto-select). |
| `allow_pvp_in_az` | `bool` | `false` | `true` \| `false` | Permit SPY/ATTACK against active players in your AZ with 3/24h Bash enforcement. |
| `combat_safety_margin` | `float` | `1.4` | `1.0` .. `1000.0` x | Minimum attacker-to-defender effective power ratio in the 1:1 combat simulator. |
| `raid_min_loot_spice_eq` | `float` | `1500.0` | `0.0` .. `1000000000000.0` SpEq | Minimum expected raid plunder in Spice-equivalent units (50% base, up to 70% with Fleeter). |
| `attack_min_res_per_hour` | `float` | `0.0` | `0.0` .. `1000000000000.0` res/h | Minimum expected raid plunder per round-trip flight hour (0 disables filter). |
| `recycle_min_res_per_hour` | `float` | `0.0` | `0.0` .. `1000000000000.0` res/h | Minimum expected debris recovery per round-trip Recycler flight hour (0 disables). |
| `slot_yardstick_enabled` | `bool` | `true` | `true` \| `false` | Cap low-value slots per colony using 24h high-yield flight concurrency. |
| `slot_reserve_sigma` | `float` | `2.0` | `0.0` .. `5.0` sigma | Poisson burst safety factor (sigma) for high-value fleet slot concurrency. |
| `harvest_floor_raid_share` | `float` | `0.0` | `0.0` .. `5.0` share | Optional minimum RECYCLE res/h expressed as a fraction of recent raid yield (0 disables). |
| `harvest_floor_r_hi_share` | `float` | `0.0` | `0.0` .. `5.0` share | Optional RECYCLE res/h floor as a share of R_hi for slot-bound regimes (0 disables). |
| `event_calendar_enabled` | `bool` | `true` | `true` \| `false` | Read weekly events from internalUniverse and expose event rules on raid_stats/dashboard. |
| `rubble_event_enabled` | `bool` | `true` | `true` \| `false` | Prioritize nearest single-flight full rubblefield clears during Rubblefields event weeks. |
| `rubble_event_bypass_low_cap` | `bool` | `true` | `true` \| `false` | Let Space-Pass-qualifying single-shot Rubblefields clears bypass low_cap during the event. |
| `rubble_event_max_concurrent_slots` | `int` | `0` | `0` .. `100` slots | Maximum simultaneous single-shot Rubblefields event flights across the empire (0 = remaining goal). |
| `raid_cargo_auto` | `bool` | `true` | `true` \| `false` | Automatically build Transmitters (s3) in blocks when payback qualifies and raid loot exceeds cargo room. |
| `raid_cargo_fill_share` | `float` | `0.5` | `0.05` .. `1.0` | Target fraction of current lootable raid stock covered by empire s1+s2+s3 capacity. |
| `raid_cargo_max_transmitters` | `int` | `600` | `0` .. `1000000` ships | Maximum empire Transmitter (s3) fleet size for automatic raid cargo expansion. |
| `raid_cargo_fast_payback_hours` | `float` | `6.0` | `0.0` .. `336.0` h | Maximum block payback hours to promote auto raid-cargo Transmitters to P1 with transports. |
| `allow_alien_attacks` | `bool` | `false` | `true` \| `false` | Dispatch P1 ALIEN_ATTACK missions against scanned Alien Black Holes using the assembled wave fleet. |
| `alien_warship_auto` | `bool` | `true` | `true` \| `false` | Automatically order Warships (s5) from local surplus to meet scanned Black Hole ship quotas. |
| `alien_warship_max` | `int` | `150` | `0` .. `100000` ships | Maximum empire Warship (s5) fleet target for the automatic Alien Wave shipyard rule. |
| `hub_convoy_enabled` | `bool` | `true` | `true` \| `false` | Send P2 TRANSPORT convoys of excess colony Metal/Kryptonite/Spice to the hub planet. |
| `hub_convoy_spice_floor` | `int` | `100000` | `0` .. `1000000000000` Spice | Minimum Spice retained for fleet fuel on a colony before computing hub convoy surplus. |
| `hub_convoy_min_load` | `int` | `400000` | `0` .. `1000000000000` res | Minimum Metal + Kryptonite + Spice colony surplus required to plan a hub convoy. |
| `hub_lender_enabled` | `bool` | `true` | `true` \| `false` | Lend hub surplus above the starbase queue horizon to waiting colony builds. |
| `hub_lender_convoy_cooldown_seconds` | `int` | `3600` | `0` .. `86400` s | Seconds after a hub loan lands during which the destination colony pauses hub convoys. |
| `allow_fleetsave` | `bool` | `false` | `true` \| `false` | Launch immediate P0 SAVE Escape flights when incoming hostile attacks are detected. |
| `fleet_save_fuel_reserve_spice` | `int` | `500` | `0` .. `1000000000000` Spice | Planetary Spice held back as propellant before packing ESCAPE_FLIGHT cargo. |

- **`allow_raids` (Autonomous Espionage & Inactive/Spacia Raids)**: Enables P1 SPY scouting (s10 on inhabited planets and Spacia, refreshing intel older than 4h) and P2 ATTACK/RECYCLE harvest waves against yellow inactives, Spacia NPC planets, and rubble fields ranked by total resources per round-trip flight time (res/h), bounded by 1 + b10 concurrent fleet slots. Boolean toggle.
- **`allow_transport` (Autonomous Inter-Planet Resource Transport)**: Dispatches P1 TRANSPORT flights (s3/s2/s1) strictly between your own planets to supply P1/P2 resource shortfalls and bootstrap young colonies from surplus planets (respecting Spice fuel reserves and 85% recipient storage caps). Runs at Fleet Priority #2: after SPY (#1) and ahead of COLONIZE (#3) and ATTACK/RECYCLE (#4). Boolean toggle.
- **`reserved_spy_slots` (Reserved Spy Fleet Slots)**: Number of Fleet base (1 + b10) concurrent flight seats held exclusively for SPY probe missions (#1) whenever ready spy targets and stationed s10 probes exist, enforcing the 4-tier fleet priority SPY (#1) → TRANSPORT (#2) → COLONIZE (#3) → ATTACK & RECYCLE (#4). Accepts integers from 0 to 10.
- **`spy_reserved_slots_only` (Restrict Spy Probes to Reserved Slot(s) Only)**: When enabled, SPY probe launches on each planet are strictly capped to the Reserved Spy Fleet Slots count (reserved_spy_slots) and will never spill into extra unreserved fleet slots—keeping remaining Fleet base (1 + b10) slots free for TRANSPORT, COLONIZE, ATTACK, and RECYCLE flights. Boolean toggle.
- **`starbases_fly_missions` (Allow Starbases on Raids & Stationing)**: By default, Imperial starbases stay docked as the hub garrison and are excluded from automatic ATTACK raids and inter-planet STATION transfers (escape flights still include them). Enable to allow starbases to join raids and stationing flights. Boolean toggle.
- **`spy_dispatch_planet_id` (Designated Spy Dispatch Colony)**: Locks all SPY probe launches to a specific owned non-raid colony planet_id (holding SPY and prioritizing s10 construction there if its probe stock hits zero), or set 0 to automatically select the active or closest colony carrying stationed Spy probes (s10). Accepts 0 (Auto) or an owned colony ID.
- **`allow_pvp_in_az` (Allow Active-Player PvP Raids Inside Attack Zone)**: Permits P2 SPY and ATTACK missions against active (light_red) players within your SpaceInvasion Attack Zone (AZ) tier, strictly enforcing the 3 attacks per 24 hours Bash rule per target planet and 6-hour cooldowns on newbie, vacation, or out-of-attackzone targets. Boolean toggle.
- **`combat_safety_margin` (1:1 Combat Simulator Safety Margin)**: Minimum attacker-to-defender effective power ratio required in SpaceInvasion Classic's zero-rapidfire 1:1 combat simulator (incorporating Weapons r11, Shield r12, and Defense r13 tech multipliers) before authorizing any ATTACK wave. Accepts floats from 1.0 to 1000.0.
- **`raid_min_loot_spice_eq` (Minimum Raid Plunder Threshold (Spice Eq))**: Minimum expected raid plunder (50% base, or 53%/57%/65%/70% with Fleeter tier 1–4) converted into Spice-equivalent units (4 : 2 : 2 : 1 standard value) required before committing cargo hulls, Spice flight fuel, and a 1 + b10 fleet slot to an ATTACK mission. Accepts floats of 0 or higher.
- **`attack_min_res_per_hour` (Min Attack Yield (res/h))**: Minimum expected total plunder throughput per round-trip flight hour (Pig iron + Metal + Kryptonite + Spice divided by round-trip hours) required from a candidate origin planet before triggering an ATTACK mission. Origins below this threshold are skipped so closer colonies can qualify; set to 0 to disable. Tutorial fight missions remain exempt.
- **`recycle_min_res_per_hour` (Min Recycle Yield (res/h))**: Minimum expected debris recovery throughput per round-trip Recycler flight hour (expected collectible rubble divided by round-trip hours) required from a candidate origin planet before triggering a RECYCLE mission. Distant origins below this threshold are skipped so closer Recycler hubs can qualify; set to 0 to disable. Tutorial recycle missions remain exempt.
- **`slot_yardstick_enabled` (Fleet-Slot Yardstick & Reserve)**: Uses unified value per round-trip slot-hour (res/h) across ATTACK, RECYCLE, and TRANSPORT. Computes each colony's high-value concurrency L_hi = lambda_hi * H_hi and reserve peak_hi = ceil(L_hi + sigma * sqrt(L_hi)), capping RECYCLE and below-median P2 flights at low_cap = max(0, max_slots - reserved_spy_slots - peak_hi) unless their own res/h >= R_hi. Quiet colonies and colonies without >= 5 recent rows remain uncapped. Disable for exact legacy behavior.
- **`slot_reserve_sigma` (Fleet-Slot Reserve Sigma)**: Standard-deviation multiplier used in peak_hi = ceil(L_hi + slot_reserve_sigma * sqrt(L_hi)) to reserve burst headroom on active raid and transport colonies. Higher values keep more slots open for raids and convoys; 0 reserves only mean concurrency L_hi. Accepts 0 to 5.
- **`harvest_floor_raid_share` (Harvest Floor (Raid Yield Share))**: When > 0, sets an effective harvest throughput floor of max(recycle_min_res_per_hour, harvest_floor_raid_share * raid_R_hi) from recent won/executed ATTACK value per slot-hour. Default 0.0 leaves uncontested harvest slots uncapped so free slots still collect rubble.
- **`harvest_floor_r_hi_share` (Harvest Floor (Colony High-Yield Share))**: For a slot-bound regime: derives a per-colony RECYCLE floor equal to harvest_floor_r_hi_share * R_hi(colony) (falling back to empire R_hi), where R_hi is median res/h of recent ATTACK/TRANSPORT flights. Default 0.0 (replay rejected 138/139 recycles at 0.10 under R_hi=297,847 when pages, not slots, were scarce).
- **`event_calendar_enabled` (Weekly Event Calendar Dispatch)**: Parses the Event Rotation block during the existing daily internalUniverse read and maps the active event week to rule overrides without extra page requests.
- **`rubble_event_enabled` (Rubblefields Event Week Optimization)**: When Rubblefields week is active and the Space Pass 'Recycle 100 full rubblefields' task is below goal, ranks debris fields emptyable in one flight nearest-first, counts finished clears from recycle reports, and reverts automatically once the goal is reached.
- **`rubble_event_bypass_low_cap` (Rubblefields Event Bypasses Low Cap)**: When true during an active Rubblefields week below Space Pass goal, single-flight full rubble clears up to the remaining goal bypass the colony low-value slot cap and harvest floor.
- **`rubble_event_max_concurrent_slots` (Rubblefields Event Max Concurrent Slots)**: Caps concurrent Rubblefields event harvests across all colonies when > 0. Default 0 allows up to the remaining Space Pass goal within free colony fleet slots.
- **`raid_cargo_auto` (Auto-Grow Raid Transmitter Fleet)**: When enabled, measures total lootable stock across eligible undefended raid targets and compares total empire s1+s2+s3 cargo capacity against raid_cargo_fill_share * lootable_now. Uses 24h won-raid loot rate (or fallback excess-loot rate) to compute block payback hours: <= raid_cargo_fast_payback_hours promotes a P1 order ahead of research/starbase with transportable missing resources; <= 336h keeps a P2 local-surplus order; > 336h places no order.
- **`raid_cargo_fill_share` (Raid Cargo Target Share of Lootable Stock)**: Fraction of current lootable stock across undefended raid targets to match with empire cargo capacity (s1 + s2 + s3, docked and in flight), capped at the capacity of raid_cargo_max_transmitters Transmitters plus existing s1/s2 hulls. Accepts 0.05 to 1.00.
- **`raid_cargo_max_transmitters` (Max Auto-Built Raid Transmitters)**: Upper bound on empire-wide Transmitters (s3, 250k cargo each) targeted by the automatic raid cargo rule. Stops ordering once owned plus queued Transmitters reach this cap. Accepts integers >= 0.
- **`raid_cargo_fast_payback_hours` (Raid Cargo Fast-Payback Hours)**: When the candidate Transmitter (s3) block pays back its Metal + Kryptonite cost within this many hours (measured from 24h won battle_reports loot or fallback excess loot), the order becomes P1, ignores the hub build reserve, pulls missing resources via transports, and ranks before Research and Starbase program steps. Accepts 0 to 336 hours.
- **`allow_alien_attacks` (Autonomous Alien Black Hole Attacks)**: When enabled and the weekly Alien Wave fleet is assembled with remaining attacks, picks one P1 ALIEN_ATTACK at a time for the highest-emblem affordable Black Hole whose required ship types and power fit remaining wave capacity (white l1 below 25M points, l2+ at 25M+ points). Queued for fleet slots identically to a ready Large raid. Boolean toggle.
- **`alien_warship_auto` (Auto-Build Warships for Alien Wave)**: When enabled and a recent Alien scanner lists white l1 Black Holes requesting Warships (s5) whose required power fits within the 25% tactical wave cap including the target Warships, orders missing Warships at P2 (minimum 10, clamped to 48h queue) from surplus above the origin colony's next build reserve, up to alien_warship_max. Boolean toggle.
- **`alien_warship_max` (Max Auto-Built Alien Warships)**: Upper bound on total empire Warships (s5, docked + in-flight + queued) targeted by the automatic Alien Wave Warship rule when sizing up to scanned Black Hole requirements. Accepts 0 to 100000.
- **`hub_convoy_enabled` (Hub Surplus Convoy)**: Active once the starbase program unlocks. For each non-hub normal colony holding Metal, Kryptonite, and Spice above its P0/P1 plan reserve plus hub_convoy_spice_floor, dispatches one P2 TRANSPORT carrying what fits when that surplus reaches hub_convoy_min_load, preferring Transmitters, Large transports, Small transports, and Recyclers only when no other hull is docked. Pig iron is never shipped. Boolean toggle.
- **`hub_convoy_spice_floor` (Hub Convoy Spice Floor)**: Extra Spice reserve kept on each non-hub colony on top of its P0/P1 action reserve so stationed fleets retain fuel after a hub convoy departs. Accepts integers >= 0.
- **`hub_convoy_min_load` (Hub Convoy Minimum Surplus)**: Threshold on spare colony Metal + Kryptonite + Spice above its P0/P1 build reserve and Spice floor before a P2 hub convoy TRANSPORT is scheduled. Accepts integers >= 0.
- **`hub_lender_enabled` (Hub Resource Lender)**: Once the hub Weapons factory reaches starbase_min_weapons_factory_level, reserves one full starbase_queue_horizon_hours of ship production plus P0/P1 hub needs and lends excess Pig iron, Metal, Kryptonite, and Spice as P1 TRANSPORT flights to colonies whose builder is idle (or free within 10 minutes), prioritizing Starbase capacity steps then payback ascending when round-trip time is shorter than the wait removed. Boolean toggle.
- **`hub_lender_convoy_cooldown_seconds` (Hub Lender Convoy Cooldown)**: Prevents P2 hub convoys from hauling lent resources back to the hub while a colony has an inbound hub loan, a P1 hub loan planned this tick, or received a hub loan within this many seconds. Set to 0 to disable the post-landing cooldown while keeping in-flight protection.
- **`allow_fleetsave` (P0 Automatic Hostile Escape Flight (SAVE))**: Launches an immediate P0 ESCAPE_FLIGHT (SAVE mission) whenever an incoming hostile fleet targets a colony, evacuating stationed ships and packing cargo in Spice → Kryptonite → Metal → Pig iron priority order; SpaceInvasion Classic Escape flights are invisible to Asteroid Galaxy scanners. Boolean toggle.
- **`fleet_save_fuel_reserve_spice` (Escape Flight Spice Fuel Reserve)**: Quantity of planetary Spice held back on the origin colony before loading ESCAPE_FLIGHT cargo holds so stationed fleets always retain sufficient propellant to launch the SAVE flight and follow-up missions. Accepts integers of 0 or higher.

## Runtime Pacing & Evolutionary Search

Autonomous Commander tick cadence, rolling hourly DOM mutation budget, page-view rate ceiling, and evolutionary search hyperparameters.

| Setting | Type | Default | Bounds / Choices | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `action_batch_interval_seconds` | `int` | `120` | `5` .. `86400` s | Minimum pause in seconds between autonomous Commander tick batches. |
| `max_actions_per_hour` | `int` | `60` | `1` .. `100000` ops/hr | Rolling 60-minute cap on live browser mutations executed by GameApiBridge. |
| `tick_build_streak_max` | `int` | `2` | `0` .. `10` builds | Consecutive parallel builds per tick before prioritizing the best ready non-build action. |
| `page_view_limit_per_minute` | `int` | `60` | `6` .. `600` views/min | Rolling 60-second local browser page-view budget enforced by PageViewLimiter. |
| `operator_alert_repeat_minutes` | `int` | `30` | `0` .. `720` min | Minutes between reminder webhooks while an anti-bot, login, or mismatch gate persists (0 disables reminders). |
| `operator_alert_idle_minutes` | `int` | `60` | `0` .. `1440` min | Minutes with no executed action and no active gate before sending one idle webhook alert (0 disables). |
| `space_pass_status_enabled` | `bool` | `true` | `true` \| `false` | Read internalSpacePass once per Europe/Berlin day (never more than once per 6h) for status and ready-reward alerts. |
| `space_pass_auto_claim` | `bool` | `true` | `true` \| `false` | Automatically claim completed Space Pass tasks that have exactly one free, non-forbidden control. |
| `merchant_auto` | `bool` | `false` | `true` \| `false` | Enable autonomous Merchant Assistant trades when active and fee-free. |
| `merchant_pig_floor` | `int` | `500000` | `0` .. `1000000000000` Pig iron | Minimum Pig iron kept per planet above P0/P1 needs during bulk Merchant trades. |
| `merchant_min_trade` | `int` | `3000000` | `1` .. `1000000000000` Pig iron | Minimum spare Pig iron (or Spice-value equivalent) before emitting a bulk/recipe Merchant trade. |
| `merchant_recipe_balance` | `bool` | `true` | `true` \| `false` | Balance hub and qualified starbase shipyards toward the starbase recipe and unblock from any spare resource. |
| `merchant_spice_reserve` | `int` | `2000000` | `0` .. `1000000000000` Spice | Minimum Spice reserved for fuel and research at the hub and qualified starbase shipyards. |
| `merchant_pig_keep_hours` | `float` | `24.0` | `0.0` .. `168.0` h | Hours of upcoming planned Pig iron needs kept per colony (net of smelting) during bulk trades. |
| `ga_population_size` | `int` | `24` | `4` .. `200` genomes | Candidate chromosomes maintained per evolutionary search generation. |
| `ga_generations` | `int` | `12` | `1` .. `200` cycles | Number of selection, crossover, and mutation cycles per evolutionary search pass. |
| `ga_mutation_rate` | `float` | `0.25` | `0.0` .. `1.0` | Per-gene mutation probability during evolutionary offspring reproduction. |
| `planner_valuation` | `enum` | `starbase` | `merchant` \| `starbase` | How the AI-Planner prices resources when ranking builds and payback. |
| `payback_window_days` | `float` | `14.0` | `0.0` .. `365.0` d | Maximum allowed payback from order time for AI-Planner economy upgrades (0 disables). |
| `ai_use_measured_travel_law` | `bool` | `true` | `true` \| `false` | Use the measured flight-time law (1000 * F / sqrt(speed)) in AI-Planner transport rollouts. |

- **`action_batch_interval_seconds` (Minimum Batch & Snapshot Refresh Interval (s))**: Minimum pause in seconds between autonomous Commander execution batches and full Chrome DOM snapshot refreshes when no active building or fleet timer completes sooner, pacing navigation under SpaceInvasion page-view limits. Accepts integers from 5 to 86400 seconds.
- **`max_actions_per_hour` (Max Live Actions per Rolling Hour)**: Rolling 60-minute action cap limiting total live browser mutations (BUILD, RESEARCH, BUILD_SHIP, THROTTLE_BUILDING, and fleet dispatches) executed by GameApiBridge to prevent runaway click loops. Accepts integers from 1 to 100000 actions/hour.
- **`tick_build_streak_max` (Max Consecutive Builds Before Other Actions)**: Caps consecutive PARALLEL_BUILD_KINDS picks (BUILD, DEMOLISH_BUILDING) inside one Commander general tick batch when a ready non-build action (Merchant trade, transport, espionage, raid, recycle, or research) is waiting, preventing fast mine upgrades from starving fleet and trade actions. P0 actions keep precedence and are not counted. Set to 0 to disable rotation. Accepts integers from 0 to 10.
- **`page_view_limit_per_minute` (Max Page Views per Rolling Minute)**: Rolling 60-second local browser page-view budget enforced by PageViewLimiter across Commander ticks and interactive commands (reserving up to 6 slots for interactive bursts and scaling inter-page pacing delay proportionally). BitMeUp's game server enforces its own server-side throttle around 30–35 views/min with a 45s cooldown if exceeded. Accepts integers from 6 to 600 views/minute.
- **`operator_alert_repeat_minutes` (Operator Alert Gate Reminder Interval (min))**: Interval in minutes between repeat operator webhook notifications while an active anti-bot, login, or database universe-mismatch pause remains unresolved (when SPACEINVASION_ALERT_WEBHOOK_URL is set). Set to 0 to disable gate reminders. Accepts integers from 0 to 720 minutes.
- **`operator_alert_idle_minutes` (Operator Alert Idle Watchdog (min))**: Sends a single operator webhook alert if no live game action has executed and no gate has occurred for this many minutes while automation is not paused by the operator, plus a follow-up recovery alert when an action executes again. Set to 0 to disable. Accepts integers from 0 to 1440 minutes.
- **`space_pass_status_enabled` (Daily Space Pass Status Check)**: Visits internalSpacePass read-only at normal priority once per Europe/Berlin calendar day (and never more than once every 6 hours) under page purpose 'space_pass' to track weekly Space Pass task progress and notify when a free reward is ready to claim. Never clicks any booster, VIP, or reward control automatically. Boolean toggle.
- **`space_pass_auto_claim` (Auto-Claim Free Space Pass Rewards)**: When enabled, emits a P2 SPACE_PASS_CLAIM action whenever a Space Pass task has done >= goal and exactly one free, non-forbidden control (at most one attempt per task per Europe/Berlin day), then refreshes the Navi menu frame once so newly unlocked entries such as the Merchant appear immediately. Boolean toggle.
- **`merchant_auto` (Auto Merchant Trades)**: When enabled and the Merchant Assistant is active in the navigation menu without fee or urplasma markers, emits P1 unblock trades and P2 bulk Pig iron splits into Metal and Kryptonite. Disabled by default so operators opt in explicitly. Boolean toggle.
- **`merchant_pig_floor` (Merchant Pig Iron Reserve Floor)**: Minimum Pig iron stock reserved on each planet above its P0/P1 plan needs before bulk Merchant conversions to Metal and Kryptonite are scheduled. Accepts integers from 0 to 1,000,000,000,000.
- **`merchant_min_trade` (Merchant Minimum Bulk Trade)**: Minimum spare Pig iron above P0/P1 needs and the Pig iron floor (or equivalent Spice value on hub/shipyard recipe-balance trades, 500,000 Spice at default rates) required before emitting a bulk or recipe-balance Merchant conversion. Drops to 100,000 Pig-iron equivalent during the final-sweep window before expiry. Accepts integers from 1 to 1,000,000,000,000.
- **`merchant_recipe_balance` (Merchant Starbase Recipe Balance)**: When enabled alongside merchant_auto, balances the hub and any planet with a qualified starbase shipyard (b9 >= starbase_min_weapons_factory_level) toward the Imperial starbase recipe from any surplus resource above P0/P1 needs and floors whenever payable starbases rise by at least 1, and generalizes P1 unblock trades to use the largest spare resource when the step's builder, lab, or shipyard is free within 10 minutes. Turn Off to restore legacy Pig-iron-only Merchant behaviour. Boolean toggle.
- **`merchant_spice_reserve` (Merchant Spice Reserve)**: Minimum Spice kept above P0/P1 plan needs on the hub and qualified starbase shipyards during starbase recipe-balance trades, and at the hub during multi-resource P1 unblock trades. Accepts integers from 0 to 1,000,000,000,000.
- **`merchant_pig_keep_hours` (Merchant Pig Iron Lookahead Keep)**: Before selling colony Pig iron in bulk (including during the final sweep), keeps the Pig iron required by planned steps starting within this horizon beyond the planet's net-of-smelting Pig iron output over the same hours (AI plan per-planet steps, or the next two listed steps in heuristic mode). Set 0 to keep only the current P0/P1 step plus merchant_pig_floor. Accepts 0–168 hours.
- **`ga_population_size` (Evolutionary Population Size)**: Number of candidate chromosomes maintained per evolutionary generation in offline/batch planner search; larger populations explore broader mine, Fusion power, and tech orders at higher CPU cost. Accepts integers from 4 to 200.
- **`ga_generations` (Evolutionary Generations)**: Number of tournament-selection, crossover, and mutation cycles executed per evolutionary search pass to converge on lower-wait, higher-throughput build plans. Accepts integers from 1 to 200.
- **`ga_mutation_rate` (Evolutionary Genome Mutation Rate)**: Per-gene mutation probability applied during evolutionary offspring reproduction to diversify build-order search and escape local optima such as warehouse or power bottlenecks. Accepts floats from 0.00 to 1.00.
- **`planner_valuation` (AI-Planner Resource Valuation)**: Controls how the AI-Planner values resources. 'starbase' prices Metal, Kryptonite, and Spice against the 3M / 2M / 500k Imperial Starbase bottleneck (with Pig iron headroom) and blends 50% with the previous run; 'merchant' keeps static Merchant trade ratios (6:4:3:1).
- **`payback_window_days` (AI-Planner Economy Payback Window (days))**: Rejects mines, Blast furnaces, power plants, solar cells, warehouses, and Mining/Energy research whose payback (step duration + cost / marginal hourly value) exceeds this window in days. Set to 0 to disable the payback cutoff.
- **`ai_use_measured_travel_law` (AI-Planner Measured Travel Law)**: When enabled (default), AI-Planner inter-planet transport rollouts and demand estimates use the measured SpaceInvasion flight-time law (1000 * F / sqrt(speed)) with drive technologies rebuilt when Rocket/Diffusion engine finishes. Turn off to restore the legacy linear formula (10 + 4765 * dist / speed).

## Autonomy Profiles

Named presets (`safe` | `autonomous`) applied via `apply_profile` (a fresh PostgreSQL database boots as `autonomous`; existing databases without `autonomy_profile` load as `custom`). Manual `update_config` edits to any profiled key switch `autonomy_profile` to `custom` while preserving values. Safety delays (`galaxy_scan_click_delay_seconds`, `home_galaxy_min_page_delay_seconds`) keep code defaults; `allow_alien_attacks`, `allow_pvp_in_az`, and `solar_cells_mode` stay off in every profile.

| Setting | `safe` | `autonomous` |
| :--- | :--- | :--- |
| `planner_mode` | `priority` | `ai_planner` |
| `ai_adaptive_execution` | `false` | `true` |
| `allow_colonize` | `false` | `true` |
| `allow_galaxy_scan` | `false` | `true` |
| `allow_raids` | `false` | `true` |
| `allow_transport` | `false` | `true` |
| `allow_fleetsave` | `false` | `true` |
| `allow_transmitter` | `false` | `true` |
| `allow_free_building_upgrades` | `false` | `true` |
| `allow_synth_nodes` | `false` | `true` |
| `merchant_auto` | `false` | `true` |
| `spy_reserved_slots_only` | `false` | `true` |
| `forbid_planetary_solar` | `false` | `true` |
| `max_actions_per_hour` | `60` | `2000` |
| `action_batch_interval_seconds` | `120` | `60` |
| `shipyard_targets` | `{'small-fighter': 12, 'small-transport': 6, 'spy-probe': 10, 'colony-ship': 1, 'recycler': 4, 'starcruiser': 6, 'phoenix': 10, 'transmitter': 6, 'battleship': 8, 'stealth-bomber': 4, 'destroyer': 4}` | `{'small-fighter': 12, 'small-transport': 6, 'spy-probe': 10, 'colony-ship': 1, 'recycler': 4, 'starcruiser': 6, 'phoenix': 10, 'transmitter': 6, 'battleship': 8, 'stealth-bomber': 0, 'destroyer': 0}` |
| `galaxy_sweep_pages` | `100` | `20` |
| `home_galaxy_block_interval_minutes` | `5.0` | `10.0` |
| `strategic_sweep_min_interval_minutes` | `60` | `230` |
| `allow_alien_attacks` | `false` | `false` |
| `allow_pvp_in_az` | `false` | `false` |
| `solar_cells_mode` | `off` | `off` |
