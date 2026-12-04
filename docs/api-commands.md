# SpaceInvasion Game API Command Reference

Generated automatically from `CommandRegistry`.

| Command | Browser Lock | Mutates | Parameters | Summary |
| --- | :---: | :---: | --- | --- |
| `abandon_colony` | Yes | Yes | `AbandonColonyParams` | Safely delete an undersized newly settled colony. |
| `action_graph` | No | No | `ActionGraphParams` | Build the Kahn dependency DAG for current or simulated strategy settings. |
| `activate_transmitter` | Yes | Yes | `ActivateTransmitterParams` | Collect daily login bonus and inspect or activate free Interdimensional Transmitter spins (`play_count` 1, 5, or 10). |
| `ai_planner_get` | No | No | `AiPlannerGetParams` | Read active AI-Planner graph, steps, and adaptive status. |
| `ai_planner_run` | No | Yes | `AiPlannerRunParams` | Start or synchronously execute an AI-Planner run. |
| `alien_attack` | Yes | Yes | `AlienAttackParams` | Inspect, plan, or launch one guarded Alien Wave Black Hole attack (dry_run defaults to true). |
| `alien_explore` | Yes | Yes | `AlienExploreParams` | Safely inspect or execute one guarded click/form step across Alien Wave pages (dry_run defaults to true). |
| `alien_scan` | Yes | No | `AlienScanParams` | Open internalAlien + internalAlienScan and return assembled fleet stats and Black Holes. |
| `alien_wave_setup` | Yes | Yes | `AlienWaveSetupParams` | Validate or compose the weekly Alien Wave fleet on internalAlien (dry_run defaults to true). |
| `apply_profile` | No | Yes | `ApplyProfileParams` | Apply a named autonomy profile ('safe' or 'autonomous') to StrategyConfig. |
| `attack` | Yes | Yes | `AttackParams` | Dispatch an attack fleet after protection, bash, and 1:1 combat safety checks. |
| `attack_results` | No | No | `AttackResultsParams` | Return battle reports, raid stats, and active target blocks. |
| `bot_control` | No | Yes | `BotControlParams` | Pause/resume automation, clear CAPTCHA gates on resume, or update mode_override. |
| `build` | Yes | Yes | `BuildParams` | Queue or start a building upgrade on the specified planet. |
| `build_ship` | Yes | Yes | `BuildShipParams` | Commission ships in the planet's Weapons Factory. |
| `building_upgrade` | Yes | Yes | `BuildingUpgradeParams` | Activate a free (+0 Urplasma) Building Upgrade slot on internalEconomy. |
| `buildings_eta` | No | No | `PlanetViewParams` | Compute building upgrade ETAs and Config Optimizer goals for a planet. |
| `buy_christmas_offer` | Yes | Yes | `BuyChristmasOfferParams` | Preview or purchase one free-gift Event Shop offer on internalEventShop (dry_run defaults to true; zero Urplasma). |
| `buy_gold_market_offer` | Yes | Yes | `BuyGoldMarketOfferParams` | Preview or purchase one Gold Market offer on internalGoldShop via #gs-overlay confirmation (dry_run defaults to true; zero Urplasma). |
| `cancel_research` | Yes | Yes | `CancelResearchParams` | Inspect or safely cancel the currently running research (dry_run defaults to true). |
| `claim_tutorial` | Yes | Yes | `ClaimTutorialParams` | Claim a completed SpaceInvasion tutorial step reward. |
| `colonize` | Yes | Yes | `ColonizeParams` | Send a colony ship to settle target coordinates. |
| `colony_candidates` | No | No | `ColonyCandidatesParams` | List graded uninhabited colony candidates and colonization attempt stats. |
| `combat_overview` | No | No | `PlanetViewParams` | Summarize planet fleet/defense combat strength and raid targets. |
| `commander_telemetry` | No | No | `CommanderTelemetryParams` | Record live Commander wake schedule and sweep-deferred tick events without Chrome lock. |
| `config` | No | No | `ConfigParams` | Return the active StrategyConfig snapshot. |
| `config_optimizer_activate_run` | No | Yes | `ConfigOptimizerActivateRunParams` | Preview (dry_run=true default) or re-activate a stored Config Optimizer run with its pins and trigger AI replan. |
| `config_optimizer_get` | No | No | `ConfigOptimizerGetParams` | Read active Config Optimizer result and run history. |
| `config_optimizer_run` | No | Yes | `ConfigOptimizerRunParams` | Start or synchronously execute a Config Optimizer run. |
| `config_optimizer_set_specializations` | No | Yes | `ConfigOptimizerSetSpecializationsParams` | Update or replace per-planet Config Optimizer specializations. |
| `config_optimizer_update_planet` | No | Yes | `ConfigOptimizerUpdatePlanetParams` | Apply manual target building overrides on a planet. |
| `config_optimizer_yearly_projection` | No | No | `ConfigOptimizerYearlyProjectionParams` | Compute multi-year ships/week ramp projection. |
| `db_summary` | No | No | `DbSummaryParams` | Return database row counts, table tiers, and recent action/intel summaries. |
| `db_verify` | No | No | `DbVerifyParams` | Verify database schema migrations and optional full integrity. |
| `demolish_building` | Yes | Yes | `DemolishBuildingParams` | Safely demolish one level of a building to reclaim planet fields. |
| `discard_colony_candidate` | No | Yes | `DiscardColonyCandidateParams` | Mark a colony candidate coordinate as discarded. |
| `ensure_session` | Yes | No | `EnsureSessionParams` | Verify Chrome debug port and logged-in SpaceInvasion game session. |
| `escape_flight` | Yes | Yes | `EscapeFlightParams` | Dispatch an invisible Escape Flight to save fleet and resources. |
| `espionage_intel` | No | No | `EspionageIntelParams` | List enriched espionage targets and reports. |
| `event_flight` | Yes | Yes | `EventFlightParams` | Dispatch spy probe(s) via 2D Galaxy #flight-event (Santa / Treasure Hunt) to an event planet. |
| `fleet_planner_get` | No | No | `FleetPlannerGetParams` | Evaluate Fleet & Attack Planner graph and spare ship budget. |
| `fleetsave_plan` | Yes | No | `FleetsavePlanParams` | Compute an Escape Flight packing plan for a planet. |
| `galaxy_sweep` | No | Yes | `GalaxySweepParams` | Start, stop, reset, inspect, or dry-run the background galaxy sweep. |
| `home_check` | Yes | No | `HomeCheckParams` | Reload only internalHome once to check hostile alerts and active queues without full state sync. |
| `inbox_sweep` | Yes | Yes | `InboxSweepParams` | Run one resumable slice across spio, battle, fleet, normal, alliance, and admin folders. |
| `inventory_activate` | Yes | Yes | `InventoryActivateParams` | Inspect or click 'activate' on one uniquely matched Bonus Inventory item in internalEconomy (#setting-multi; dry_run defaults to true). |
| `inventory_inspect` | Yes | No | `InventoryInspectParams` | Read-only operator inspection of internalEconomy Bonus Inventory (#setting-multi stock & SI_TPL.ecoOverview timers; never clicks activation/conversion/use controls). |
| `menu_refresh` | Yes | No | `MenuRefreshParams` | Reload only the Navi menu frame once and return its current and diffed links. |
| `merchant_trade` | Yes | Yes | `MerchantTradeParams` | Inspect (dry_run=true default) or execute one guarded Offer-mode Merchant trade on internalTrade. |
| `missions_inspect` | Yes | No | `MissionsInspectParams` | Open internalUniverse by Navi menu, click Missions tab once, wait up to 15s for #uni-quests, and return redacted panel HTML/text plus Events Pioneer Path data (optional open_card='Debris Harvest'). |
| `navigate` | Yes | Yes | `NavigateParams` | Navigate to an allowlisted, live Navi menu, or allowlisted tool-link page and harvest intel side effects. |
| `notification_ack` | No | Yes | `NotificationAckParams` | Acknowledge, dismiss, or annotate a single operator notification. |
| `notification_get` | No | No | `NotificationGetParams` | Fetch a single operator notification by numeric ID or NTF-XXXX code. |
| `notifications_ack_all` | No | Yes | `NotificationsAckAllParams` | Mark active notifications in scope ('unread', 'read', 'all') as read or dismissed. |
| `notifications_list` | No | No | `NotificationsListParams` | List persisted operator notifications (active by default) and unread count. |
| `open_advent_door` | Yes | Yes | `OpenAdventDoorParams` | Inspect or open one free Advent Calendar door on internalHome (dry_run defaults to true). |
| `open_gold_chests` | Yes | Yes | `OpenGoldChestsParams` | Inspect or open a batch (1, 5, or 10) of free Gold Chests on internalGoldShop (dry_run defaults to true). |
| `operator_alert_test` | No | No | `OperatorAlertTestParams` | Send a test alert to the configured operator webhook without blocking Chrome. |
| `page_frames` | Yes | No | `PageFramesParams` | Inspect open game-window frames without loading any page. |
| `plan` | Yes | No | `PlanParams` | Compute prioritized next actions for the active planner mode. |
| `planner_jobs_status` | No | No | `PlannerJobsStatusParams` | Inspect planner background jobs and field conflicts. |
| `queue_add` | No | Yes | `QueueAddParams` | Enqueue a manual command into the persistent priority queue. |
| `queue_cancel` | No | Yes | `QueueCancelParams` | Cancel a pending manual queue item. |
| `queue_clear` | No | Yes | `QueueClearParams` | Clear all pending commands from the manual queue. |
| `queue_update` | No | Yes | `QueueUpdateParams` | Update priority, ordering, target level, or note on a pending queue item. |
| `recall_fleet` | Yes | Yes | `RecallFleetParams` | Verify one outbound fleet row on internalFleet and click its Recall button (dry_run=True default). |
| `recycle` | Yes | Yes | `RecycleParams` | Dispatch recyclers to harvest a rubble field. |
| `recycler_results` | No | No | `RecyclerResultsParams` | Return recycle reports, active debris targets, and inbox messages. |
| `rename_planet` | No | Yes | `RenamePlanetParams` | Set or clear custom display names for one or more owned planets. |
| `research` | Yes | Yes | `ResearchParams` | Start a research upgrade on the specified planet. |
| `research_queue` | No | No | `ResearchQueueParams` | Return the ordered, numbered Class A/B research queue and Urplasma lab-share ledger. |
| `resolve_field_conflict` | No | Yes | `ResolveFieldConflictParams` | Resolve a pending colony field-capacity conflict. |
| `restart_browser` | No | Yes | `RestartBrowserParams` | Inspect the 4 preconditions or safely restart the browser container via CDP Browser.close. |
| `run_gift_o_mat` | Yes | Yes | `RunGiftOMatParams` | Inspect Event Shop or collect/start one free Gift-O-Mat cycle on internalEventShop (dry_run defaults to true). |
| `scan_galaxy` | Yes | Yes | `ScanGalaxyParams` | Scan a single galaxy sector and persist slots and debris fields. |
| `scanned_sectors` | No | No | `ScannedSectorsParams` | List scanned sectors, galaxy stats, and smart sweep queue. |
| `ship_ledger` | No | No | `ShipLedgerParams` | List chronological Built, Combat-Lost, and Settled ships with per-hull totals. |
| `shop_claim_free` | Yes | Yes | `ShopClaimFreeParams` | Inspect or claim one strictly free internalShop Offers item ('black_friday_gift' or 'expansion_tier_1'; dry_run defaults to true). |
| `shop_inspect` | Yes | No | `ShopInspectParams` | Open Navi internalShop with one click, read main frame once, and return redacted HTML, balance, and upgrades. |
| `simulate_combat` | No | No | `SimulateCombatParams` | Run the 1:1 zero-rapidfire combat simulator. |
| `space_pass_claim` | Yes | Yes | `SpacePassClaimParams` | Inspect or safely claim one completed Space Pass free reward (dry_run defaults to true). |
| `specialization_spend` | Yes | Yes | `SpecializationSpendParams` | Inspect or safely spend one free specialization point on internalSpecs (dry_run defaults to true). |
| `specialization_status` | Yes | No | `SpecializationStatusParams` | Read internalSpecs to inspect specialization tiers, free points, and clickable candidates. |
| `spy` | Yes | Yes | `SpyParams` | Dispatch spy probe(s) to target coordinates. |
| `station` | Yes | Yes | `StationParams` | Rebase ships permanently to another owned non-raid planet. |
| `sync_economy` | Yes | Yes | `SyncEconomyParams` | Read live internalEconomy production percentages for a planet. |
| `sync_messages` | Yes | Yes | `SyncMessagesParams` | Ingest spy, battle, fleet, and inbox messages into PostgreSQL and clean processed pages. |
| `sync_planet_names` | Yes | Yes | `SyncPlanetNamesParams` | Sync custom planet display names to SpaceInvasion internalSettings. |
| `synth_place` | Yes | Yes | `SynthPlaceParams` | Inspect the Synth network and place free Synth points onto highest-value production nodes. |
| `synth_upgrade` | Yes | Yes | `SynthUpgradeParams` | Inspect internalSynth Upgrades tab or buy affordable Node Upgrade tiers (1..30, dry_run defaults to true) and place restored/free Synth nodes. |
| `teleporter_inspect` | Yes | Yes | `TeleporterInspectParams` | Inspect Teleporter (b18) status, redacted DOM HTML, or activate a >=50k free portal (dry_run defaults to true). |
| `teleporter_jump` | Yes | Yes | `TeleporterJumpParams` | Dry-run or execute one Teleporter fleet jump between two portals (dry_run defaults to true). |
| `throttle_building` | Yes | Yes | `ThrottleBuildingParams` | Adjust a mine or power plant production percentage (0..100 in steps of 10). |
| `tick_once` | Yes | Yes | `TickOnceParams` | Refresh live state and execute the highest-priority ready action once. |
| `toplist_read` | Yes | No | `ToplistReadParams` | Read internalToplist via GET (point_type 1/2/3/4/6, place offset, <=4 page views, dry_run defaults to true) and store rows in toplist_snapshots. |
| `transport` | Yes | Yes | `TransportParams` | Transport resources between own planets. |
| `universe_research_max` | No | No | `UniverseResearchMaxParams` | Return universe-wide max research levels. |
| `unlock_transmitter_multi` | No | Yes | `UnlockTransmitterMultiParams` | Clear the x5/x10 Interdimensional Transmitter safety lock after operator inspection. |
| `update_config` | No | Yes | `UpdateConfigParams` | Validate, persist, and propagate a StrategyConfig patch. |

## `abandon_colony`

Safely delete an undersized newly settled colony.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `target_coords` | `object` | No | `None` | — |
| `min_colony_fields` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `action_graph`

Build the Kahn dependency DAG for current or simulated strategy settings.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `config` | `object` | No | `None` | — |
| `planner_mode` | `object` | No | `None` | — |
| `simulated` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `refresh` | `object` | No | `False` | — |

## `activate_transmitter`

Collect daily login bonus and inspect or activate free Interdimensional Transmitter spins (`play_count` 1, 5, or 10).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |
| `play_count` | `int` | No | `1` | min=1, max=10 |
| `auto_batch` | `bool` | No | `False` | — |
| `include_frames` | `bool` | No | `False` | — |

## `ai_planner_get`

Read active AI-Planner graph, steps, and adaptive status.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `window_size` | `int` | No | `40` | min=5, max=200 |
| `week` | `int | None` | No | `None` | min=1, max=520 |
| `planet_id` | `object` | No | `None` | — |
| `page` | `int` | No | `1` | min=1, max=100000 |
| `page_size` | `int` | No | `50` | min=5, max=500 |
| `search` | `object` | No | `''` | — |
| `limit` | `int` | No | `20` | min=1, max=200 |

## `ai_planner_run`

Start or synchronously execute an AI-Planner run.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `params` | `object` | No | `None` | — |
| `sync` | `object` | No | `False` | — |
| `refresh` | `object` | No | `False` | — |
| `auto_run_config_if_missing` | `object` | No | `True` | — |
| `trigger_source` | `object` | No | `'manual'` | — |

## `alien_attack`

Inspect, plan, or launch one guarded Alien Wave Black Hole attack (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `galaxy` | `int` | Yes | — | min=1 |
| `system` | `int` | Yes | — | min=1 |
| `planet_id` | `int | None` | No | `None` | min=1 |
| `ships` | `dict[str, int] | None` | No | `None` | — |
| `dry_run` | `bool` | No | `True` | — |
| `probe` | `bool` | No | `False` | — |

## `alien_explore`

Safely inspect or execute one guarded click/form step across Alien Wave pages (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `page` | `str` | Yes | — | choices=internalAlien/internalAlienScan/internalAlienShop/internalAlienBossRanking, non-empty |
| `href_contains` | `str | None` | No | `None` | non-empty |
| `form_id` | `str | None` | No | `None` | non-empty |
| `fields` | `dict[str, object] | None` | No | `None` | — |
| `dry_run` | `bool` | No | `True` | — |

## `alien_scan`

Open internalAlien + internalAlienScan and return assembled fleet stats and Black Holes.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `alien_wave_setup`

Validate or compose the weekly Alien Wave fleet on internalAlien (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `ships` | `dict[str, int]` | Yes | — | — |
| `dry_run` | `bool` | No | `True` | — |

## `apply_profile`

Apply a named autonomy profile ('safe' or 'autonomous') to StrategyConfig.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `profile` | `object` | No | `None` | — |
| `include_action_graph` | `object` | No | `None` | — |
| `planet_id` | `int | None` | No | `None` | min=1, max=9223372036854775807 |

## `attack`

Dispatch an attack fleet after protection, bash, and 1:1 combat safety checks.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `attack_results`

Return battle reports, raid stats, and active target blocks.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `150` | min=1, max=1000 |
| `coords` | `object` | No | `None` | — |

## `bot_control`

Pause/resume automation, clear CAPTCHA gates on resume, or update mode_override.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `paused` | `bool | _UnsetType` | No | `UNSET` | — |
| `action` | `str | None` | No | `None` | — |
| `mode_override` | `str | None | _UnsetType` | No | `UNSET` | — |

## `build`

Queue or start a building upgrade on the specified planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `building_id` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `build_ship`

Commission ships in the planet's Weapons Factory.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `ship_id` | `object` | No | `None` | — |
| `quantity` | `object` | No | `1` | — |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `building_upgrade`

Activate a free (+0 Urplasma) Building Upgrade slot on internalEconomy.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `building_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `True` | — |
| `refresh` | `bool` | No | `False` | — |

## `buildings_eta`

Compute building upgrade ETAs and Config Optimizer goals for a planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `refresh` | `bool` | No | `False` | — |

## `buy_christmas_offer`

Preview or purchase one free-gift Event Shop offer on internalEventShop (dry_run defaults to true; zero Urplasma).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `tier` | `int` | Yes | — | min=1, max=4 |
| `idx` | `int` | Yes | — | min=0, max=99 |
| `amount` | `int` | No | `1` | min=1, max=50 |
| `dry_run` | `bool` | No | `True` | — |
| `allow_counter_trap` | `bool` | No | `False` | — |

## `buy_gold_market_offer`

Preview or purchase one Gold Market offer on internalGoldShop via #gs-overlay confirmation (dry_run defaults to true; zero Urplasma).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `idx` | `int` | Yes | — | min=0, max=99 |
| `amount` | `int` | No | `1` | min=1, max=50 |
| `dry_run` | `bool` | No | `True` | — |

## `cancel_research`

Inspect or safely cancel the currently running research (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `research_id` | `int` | Yes | — | min=1, max=2147483647 |
| `level` | `int` | Yes | — | min=1, max=2147483647 |
| `dry_run` | `bool` | No | `True` | — |

## `claim_tutorial`

Claim a completed SpaceInvasion tutorial step reward.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `colonize`

Send a colony ship to settle target coordinates.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `raid_colony` | `bool` | No | `False` | — |
| `ships` | `object` | No | `None` | — |
| `cargo` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `inspect` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `colony_candidates`

List graded uninhabited colony candidates and colonization attempt stats.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `200` | min=1, max=1000 |
| `include_discarded` | `bool` | No | `False` | — |
| `min_fields` | `int | None` | No | `None` | min=50, max=600 |

## `combat_overview`

Summarize planet fleet/defense combat strength and raid targets.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `refresh` | `bool` | No | `False` | — |

## `commander_telemetry`

Record live Commander wake schedule and sweep-deferred tick events without Chrome lock.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `wake_seconds` | `float | None` | No | `None` | min=0.0, max=86400.0 |
| `wake_reason` | `str` | No | `''` | — |
| `sweep_deferred` | `bool` | No | `False` | — |

## `config`

Return the active StrategyConfig snapshot.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `config_optimizer_activate_run`

Preview (dry_run=true default) or re-activate a stored Config Optimizer run with its pins and trigger AI replan.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `run_id` | `int` | Yes | — | min=1, max=9223372036854775807 |
| `dry_run` | `bool` | No | `True` | — |
| `auto_replan_ai` | `bool` | No | `True` | — |
| `sync` | `bool` | No | `False` | — |
| `trigger_source` | `object` | No | `'manual_rollback'` | — |

## `config_optimizer_get`

Read active Config Optimizer result and run history.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `20` | min=1, max=200 |

## `config_optimizer_run`

Start or synchronously execute a Config Optimizer run.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `params` | `object` | No | `None` | — |
| `auto_replan_ai` | `object` | No | `True` | — |
| `sync` | `object` | No | `False` | — |
| `trigger_source` | `object` | No | `'manual'` | — |

## `config_optimizer_set_specializations`

Update or replace per-planet Config Optimizer specializations.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_specializations` | `object` | No | `None` | — |
| `replace` | `object` | No | `False` | — |

## `config_optimizer_update_planet`

Apply manual target building overrides on a planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_buildings` | `object` | No | `None` | — |
| `slot` | `int | None` | No | `None` | min=1, max=100 |
| `planet_id` | `int | None` | No | `None` | min=-1000, max=9223372036854775807 |
| `coords` | `object` | No | `None` | — |
| `fields_max_override` | `int | None` | No | `None` | min=1, max=2000 |
| `locked_specialization` | `object` | No | `None` | — |
| `planet_name` | `object` | No | `None` | — |
| `lock_for_ga` | `object` | No | `False` | — |
| `auto_warehouses` | `object` | No | `False` | — |
| `auto_replan_ai` | `object` | No | `True` | — |

## `config_optimizer_yearly_projection`

Compute multi-year ships/week ramp projection.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `horizon_years` | `object` | No | `5` | — |

## `db_summary`

Return database row counts, table tiers, and recent action/intel summaries.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `db_verify`

Verify database schema migrations and optional full integrity.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `full_integrity` | `bool` | No | `False` | — |

## `demolish_building`

Safely demolish one level of a building to reclaim planet fields.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `building_id` | `object` | No | `6` | — |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `discard_colony_candidate`

Mark a colony candidate coordinate as discarded.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `coords` | `object` | No | `None` | — |

## `ensure_session`

Verify Chrome debug port and logged-in SpaceInvasion game session.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `escape_flight`

Dispatch an invisible Escape Flight to save fleet and resources.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `target_coords` | `object` | No | `None` | — |
| `target_name` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `ships` | `object` | No | `None` | — |
| `speed_pct` | `object` | No | `None` | — |
| `pack_cargo` | `bool` | No | `True` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `espionage_intel`

List enriched espionage targets and reports.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `150` | min=1, max=1000 |
| `coords` | `object` | No | `None` | — |

## `event_flight`

Dispatch spy probe(s) via 2D Galaxy #flight-event (Santa / Treasure Hunt) to an event planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `quantity` | `object` | No | `1` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `fleet_planner_get`

Evaluate Fleet & Attack Planner graph and spare ship budget.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `config` | `object` | No | `None` | — |

## `fleetsave_plan`

Compute an Escape Flight packing plan for a planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `fuel_reserve_spice` | `object` | No | `None` | — |
| `target_coords` | `object` | No | `None` | — |
| `refresh` | `bool` | No | `False` | — |

## `galaxy_sweep`

Start, stop, reset, inspect, or dry-run the background galaxy sweep.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `action` | `str | None` | No | `None` | — |
| `mode` | `str | None` | No | `None` | — |
| `reset_cursor` | `bool` | No | `False` | — |
| `pages` | `int | None` | No | `None` | min=1, max=5600 |
| `galaxy` | `int | None` | No | `None` | min=1, max=14 |
| `start_galaxy` | `int | None` | No | `None` | min=1, max=14 |
| `start_system` | `int | None` | No | `None` | min=1, max=400 |
| `system` | `int | None` | No | `None` | min=1, max=400 |
| `delay_min_ms` | `int | None` | No | `None` | min=0, max=60000 |
| `delay_max_ms` | `int | None` | No | `None` | min=0, max=60000 |
| `dry_run` | `bool` | No | `False` | — |

## `home_check`

Reload only internalHome once to check hostile alerts and active queues without full state sync.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `inbox_sweep`

Run one resumable slice across spio, battle, fleet, normal, alliance, and admin folders.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `True` | — |

## `inventory_activate`

Inspect or click 'activate' on one uniquely matched Bonus Inventory item in internalEconomy (#setting-multi; dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `item` | `str` | Yes | — | — |
| `dry_run` | `bool` | No | `True` | — |

## `inventory_inspect`

Read-only operator inspection of internalEconomy Bonus Inventory (#setting-multi stock & SI_TPL.ecoOverview timers; never clicks activation/conversion/use controls).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `menu_refresh`

Reload only the Navi menu frame once and return its current and diffed links.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `merchant_trade`

Inspect (dry_run=true default) or execute one guarded Offer-mode Merchant trade on internalTrade.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `int` | Yes | — | min=1, max=9223372036854775807 |
| `from` | `int | str` | Yes | — | — |
| `to` | `int | str` | Yes | — | — |
| `amount` | `int` | Yes | — | min=1, max=1000000000000 |
| `dry_run` | `bool` | No | `True` | — |

## `missions_inspect`

Open internalUniverse by Navi menu, click Missions tab once, wait up to 15s for #uni-quests, and return redacted panel HTML/text plus Events Pioneer Path data (optional open_card='Debris Harvest').

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `open_card` | `str | None` | No | `None` | max_len=80 |

## `navigate`

Navigate to an allowlisted, live Navi menu, or allowlisted tool-link page and harvest intel side effects.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `action` | `object` | No | `None` | — |
| `galaxy` | `object` | No | `None` | — |
| `system` | `object` | No | `None` | — |
| `message_type` | `object` | No | `None` | — |
| `building_detail_id` | `object` | No | `None` | — |
| `include_html` | `bool` | No | `False` | — |
| `return_home` | `bool` | No | `False` | — |

## `notification_ack`

Acknowledge, dismiss, or annotate a single operator notification.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `notification_id` | `int | str | None` | No | `None` | — |
| `notification_code` | `str | None` | No | `None` | — |
| `status` | `str | None` | No | `'read'` | — |
| `note` | `str | None` | No | `None` | max_len=500 |
| `who` | `str | None` | No | `None` | max_len=64 |

## `notification_get`

Fetch a single operator notification by numeric ID or NTF-XXXX code.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `notification_id` | `int | str | None` | No | `None` | — |
| `notification_code` | `str | None` | No | `None` | — |
| `id` | `int | str | None` | No | `None` | — |

## `notifications_ack_all`

Mark active notifications in scope ('unread', 'read', 'all') as read or dismissed.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `status` | `str | None` | No | `'read'` | — |
| `scope` | `str | None` | No | `'unread'` | — |
| `note` | `str | None` | No | `None` | max_len=500 |
| `who` | `str | None` | No | `None` | max_len=64 |

## `notifications_list`

List persisted operator notifications (active by default) and unread count.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `50` | min=1, max=200 |
| `status` | `str | None` | No | `'active'` | — |

## `open_advent_door`

Inspect or open one free Advent Calendar door on internalHome (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `door` | `object` | No | `None` | min=1, max=24 |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `True` | — |
| `refresh` | `bool` | No | `False` | — |
| `auto` | `bool` | No | `False` | — |

## `open_gold_chests`

Inspect or open a batch (1, 5, or 10) of free Gold Chests on internalGoldShop (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `batch_size` | `int` | No | `10` | min=1, max=10 |
| `dry_run` | `bool` | No | `True` | — |

## `operator_alert_test`

Send a test alert to the configured operator webhook without blocking Chrome.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `page_frames`

Inspect open game-window frames without loading any page.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `frame` | `str | None` | No | `None` | max_len=128, non-empty |
| `include_html` | `bool` | No | `False` | — |

## `plan`

Compute prioritized next actions for the active planner mode.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planner_mode` | `object` | No | `None` | — |
| `refresh` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |

## `planner_jobs_status`

Inspect planner background jobs and field conflicts.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `queue_add`

Enqueue a manual command into the persistent priority queue.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `kind` | `object` | No | `None` | — |
| `priority` | `object` | No | `'P1'` | — |
| `position` | `object` | No | `'top'` | — |
| `planet_id` | `int | None` | No | `0` | min=0, max=9223372036854775807 |
| `target_id` | `int | None` | No | `None` | min=1, max=2147483647 |
| `target_level` | `object` | No | `None` | — |
| `quantity` | `object` | No | `None` | — |
| `percentage` | `object` | No | `None` | — |
| `target_name` | `object` | No | `''` | — |
| `target_coords` | `object` | No | `''` | — |
| `note` | `object` | No | `''` | — |
| `deduplicate_pending` | `bool` | No | `False` | — |

## `queue_cancel`

Cancel a pending manual queue item.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `queue_id` | `object` | No | `None` | — |

## `queue_clear`

Clear all pending commands from the manual queue.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `queue_update`

Update priority, ordering, target level, or note on a pending queue item.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `queue_id` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `move` | `object` | No | `None` | — |
| `sort_rank` | `int | None` | No | `None` | min=-1000000, max=1000000 |
| `target_level` | `object` | No | `UNSET` | — |
| `note` | `object` | No | `UNSET` | — |

## `recall_fleet`

Verify one outbound fleet row on internalFleet and click its Recall button (dry_run=True default).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `flight_id` | `object` | No | `None` | — |
| `expected_mission` | `object` | No | `'Escape flight'` | — |
| `expected_origin` | `object` | No | `None` | — |
| `expected_dest` | `object` | No | `None` | — |
| `expected_ships` | `object` | No | `None` | — |
| `min_remaining_seconds` | `object` | No | `60.0` | — |
| `alert_key` | `object` | No | `None` | — |
| `launched_ts` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `True` | — |
| `refresh` | `bool` | No | `False` | — |

## `recycle`

Dispatch recyclers to harvest a rubble field.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `quantity` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `recycler_results`

Return recycle reports, active debris targets, and inbox messages.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `150` | min=1, max=1000 |
| `category` | `object` | No | `None` | — |

## `rename_planet`

Set or clear custom display names for one or more owned planets.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `name` | `object` | No | `''` | — |
| `planet_names` | `object` | No | `None` | — |

## `research`

Start a research upgrade on the specified planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `research_id` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `research_queue`

Return the ordered, numbered Class A/B research queue and Urplasma lab-share ledger.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `refresh` | `bool` | No | `False` | — |

## `resolve_field_conflict`

Resolve a pending colony field-capacity conflict.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `conflict_key` | `object` | No | `None` | — |
| `decision` | `object` | No | `None` | — |
| `action` | `object` | No | `None` | — |
| `sync` | `object` | No | `False` | — |
| `candidate_building_key` | `object` | No | `None` | — |
| `building_key` | `object` | No | `None` | — |

## `restart_browser`

Inspect the 4 preconditions or safely restart the browser container via CDP Browser.close.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `True` | — |
| `background` | `bool` | No | `False` | — |
| `reason` | `str` | No | `'manual'` | — |
| `ignore_boot_cooldown` | `bool` | No | `False` | — |

## `run_gift_o_mat`

Inspect Event Shop or collect/start one free Gift-O-Mat cycle on internalEventShop (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `hours` | `object` | No | `None` | min=2, max=12 |
| `dry_run` | `bool` | No | `True` | — |
| `refresh` | `bool` | No | `False` | — |
| `auto` | `bool` | No | `False` | — |

## `scan_galaxy`

Scan a single galaxy sector and persist slots and debris fields.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `galaxy` | `object` | No | `None` | — |
| `system` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `scanned_sectors`

List scanned sectors, galaxy stats, and smart sweep queue.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `galaxy` | `int | None` | No | `None` | min=0, max=14 |
| `include_unscanned` | `object` | No | `None` | — |
| `limit` | `int` | No | `5600` | min=1, max=5600 |
| `planet_id` | `int | None` | No | `None` | min=1, max=9223372036854775807 |
| `preview_refresh_pct` | `int | None` | No | `None` | min=0, max=100 |
| `preview_sweep_pages` | `int | None` | No | `None` | min=1, max=400 |
| `preview_all_galaxies` | `object` | No | `None` | — |
| `queue_mode` | `str | None` | No | `None` | — |
| `preview_strategic_budget` | `int | None` | No | `None` | min=0, max=400 |
| `preview_min_interval_minutes` | `int | None` | No | `None` | min=5, max=1440 |
| `preview_min_spacia` | `int | None` | No | `None` | min=1, max=16 |
| `preview_home_sweeps_per_day` | `int | None` | No | `None` | min=0, max=24 |

## `ship_ledger`

List chronological Built, Combat-Lost, and Settled ships with per-hull totals.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `limit` | `int` | No | `500` | min=1, max=2000 |

## `shop_claim_free`

Inspect or claim one strictly free internalShop Offers item ('black_friday_gift' or 'expansion_tier_1'; dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `item` | `str` | Yes | — | — |
| `dry_run` | `bool` | No | `True` | — |

## `shop_inspect`

Open Navi internalShop with one click, read main frame once, and return redacted HTML, balance, and upgrades.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `simulate_combat`

Run the 1:1 zero-rapidfire combat simulator.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `attacker_ships` | `object` | No | `None` | — |
| `defender_ships` | `object` | No | `None` | — |
| `defender_defense` | `object` | No | `None` | — |
| `defender_researches` | `object` | No | `None` | — |
| `target_resources` | `object` | No | `None` | — |
| `target_coords` | `object` | No | `None` | — |
| `safety_margin` | `object` | No | `UNSET` | — |

## `space_pass_claim`

Inspect or safely claim one completed Space Pass free reward (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `task` | `int | str` | Yes | — | — |
| `planet_id` | `int | None` | No | `None` | min=1, max=9223372036854775807 |
| `dry_run` | `bool` | No | `True` | — |

## `specialization_spend`

Inspect or safely spend one free specialization point on internalSpecs (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `path` | `str | None` | No | `None` | choices=miner/fleeter/researcher/alien |
| `candidate_index` | `int | None` | No | `None` | min=0, max=1000 |
| `dry_run` | `bool` | No | `True` | — |

## `specialization_status`

Read internalSpecs to inspect specialization tiers, free points, and clickable candidates.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `spy`

Dispatch spy probe(s) to target coordinates.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `quantity` | `object` | No | `1` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `station`

Rebase ships permanently to another owned non-raid planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `dest_planet_id` | `object` | No | `None` | — |
| `ships` | `object` | No | `None` | — |
| `ships_spec` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `sync_economy`

Read live internalEconomy production percentages for a planet.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `object` | No | `None` | — |
| `refresh` | `bool` | No | `False` | — |

## `sync_messages`

Ingest spy, battle, fleet, and inbox messages into PostgreSQL and clean processed pages.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `max_seconds` | `float` | No | `45.0` | min=1.0, max=120.0 |
| `max_pages` | `int` | No | `2` | min=1, max=20 |

## `sync_planet_names`

Sync custom planet display names to SpaceInvasion internalSettings.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_names` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `name` | `object` | No | `None` | — |
| `force` | `bool` | No | `False` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `synth_place`

Inspect the Synth network and place free Synth points onto highest-value production nodes.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `True` | — |
| `refresh` | `bool` | No | `False` | — |

## `synth_upgrade`

Inspect internalSynth Upgrades tab or buy affordable Node Upgrade tiers (1..30, dry_run defaults to true) and place restored/free Synth nodes.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `True` | — |
| `max_tiers` | `int` | No | `30` | min=1, max=30 |

## `teleporter_inspect`

Inspect Teleporter (b18) status, redacted DOM HTML, or activate a >=50k free portal (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `planet_id` | `int | None` | No | `None` | min=1, max=9223372036854775807 |
| `activate` | `bool` | No | `False` | — |
| `include_economy` | `bool` | No | `False` | — |
| `dry_run` | `bool` | No | `True` | — |

## `teleporter_jump`

Dry-run or execute one Teleporter fleet jump between two portals (dry_run defaults to true).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `from_planet_id` | `int` | Yes | — | min=1, max=9223372036854775807 |
| `to_planet_id` | `int` | Yes | — | min=1, max=9223372036854775807 |
| `ships` | `object` | No | `None` | — |
| `cargo` | `object` | No | `None` | — |
| `activate_missing` | `bool` | No | `False` | — |
| `dry_run` | `bool` | No | `True` | — |

## `throttle_building`

Adjust a mine or power plant production percentage (0..100 in steps of 10).

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `building_id` | `object` | No | `2` | — |
| `percentage` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `tick_once`

Refresh live state and execute the highest-priority ready action once.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `dry_run` | `bool` | No | `False` | — |

## `toplist_read`

Read internalToplist via GET (point_type 1/2/3/4/6, place offset, <=4 page views, dry_run defaults to true) and store rows in toplist_snapshots.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `point_type` | `str | int` | No | `'1'` | choices=1/2/3/4/6 |
| `place` | `int` | No | `0` | min=0, max=100000 |
| `dry_run` | `bool` | No | `True` | — |

## `transport`

Transport resources between own planets.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `target_coords` | `object` | No | `None` | — |
| `dest_planet_id` | `object` | No | `None` | — |
| `resources` | `object` | No | `None` | — |
| `ships` | `object` | No | `None` | — |
| `planet_id` | `object` | No | `None` | — |
| `reason` | `object` | No | `None` | — |
| `priority` | `object` | No | `None` | — |
| `manual_queue_id` | `object` | No | `None` | — |
| `dry_run` | `bool` | No | `False` | — |
| `refresh` | `bool` | No | `False` | — |

## `universe_research_max`

Return universe-wide max research levels.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `sync` | `bool` | No | `False` | — |
| `dry_run` | `bool` | No | `False` | — |

## `unlock_transmitter_multi`

Clear the x5/x10 Interdimensional Transmitter safety lock after operator inspection.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |

## `update_config`

Validate, persist, and propagate a StrategyConfig patch.

| Parameter | Type | Required | Default | Constraints |
| --- | --- | :---: | --- | --- |
| `config` | `object` | No | `None` | — |
| `include_action_graph` | `object` | No | `None` | — |
| `planet_id` | `int | None` | No | `None` | min=1, max=9223372036854775807 |
