# AI strategy plans

This folder records the plans made for how the AI-Planner runs the live empire. For each plan it says what the plan set out to do, what it changed from the plan before, which decisions were taken and by whom, and what happened. There is one file per plan.

The plans were made between 2026-11-18 and 2026-11-21 in one working session between the operator and an AI coding assistant. "The assistant" below is that assistant. All times are UTC; the operator's local time is UTC-03:00.

## The plans

| # | Plan | When | Status | In one sentence |
|---|---|---|---|---|
| 0 | [The AI-Planner and its furnace control](00-baseline-ai-planner.md) | 2026-11-18 and 19 | Built | Two offline notebooks became live planners, and only the AI-Planner switches the Blast furnaces |
| 1 | [Plan v1: adaptive MPC](01-plan-v1-adaptive-mpc.md) | 2026-11-19, 06:39 to 07:45 | Dropped before any code | Re-run the planner's decision step on the live state every cycle |
| 2 | [Plan v2: the empire does what the plan says](02-plan-v2-execution-follows-the-plan.md) | 2026-11-19, switched on at 14:36:33 | Built | Furnaces per colony, research on time, ships in flight counted, a transport fleet sized by the plan |
| 3 | [Plan v3: plan on the income that arrives](03-plan-v3-real-income.md) | 2026-11-19, live at 18:26:36 | Built | Raid income is what was received, and ship budgets are hourly rates |
| 4 | [Plan v4: the empire as one pool](04-plan-v4-pooled-empire.md) | 2026-11-20, live at 07:51:42 | Built; judged after 24 hours: it worked (2.52 million of resources per hour into buildings against 1.38 million under plan v3; two of four marks passed) | Smelt for the empire, fill idle builders, lend savings in plan order |

[Check after the refactor](05-refactor-check.md) records how the rules of plans 2 to 4 were compared before and after the refactor of 2026-11-20 and 21.

[Measurement for the next plan](06-measurement-for-the-next-plan.md) records what the bot stores since 2026-11-21 so that the next plan can be judged from the database.

[Fleet plan: cargo space to the raids](07-fleet-plan-cargo-to-the-raids.md) records the fleet strategy review of 2026-11-21, the changes that followed, their readings, and the cargo fleets lost on 2026-11-22 to a planet whose defence the spy reports hide. It is not an AI-Planner plan: it changes the rule-based fleet planner.

[Idle stock: flight times and smelting ahead](08-idle-stock-flight-times-and-smelting.md) records why 34 million of Pig iron sat idle on 2026-11-21, the flight times the server really takes, the rule that keeps furnaces running on spare Pig iron, and the reading of 2026-11-23: Metal no longer holds the builders back, Kryptonite does.

[Mission: an automatic player that builds Imperial starbases](09-mission-automatic-starbase-player.md) records the mission the operator set on 2026-11-23, the 28 decisions of the two interviews that followed, the design in four phases (opening, hand-off, unlock, balance), the fleet in three roles around a resource hub, and the order of work. Nothing in it is built yet; each step gets its own page.

[Review: what the game offers and the bot does not use](10-wiki-review.md) records the review of 2026-11-23 that the operator asked for before any step of the mission was built: all 145 pages of the wiki and ten pages of the running game against the code. It found a research rule that has blocked the account until 11 December, three planets the bot never asked for, the rule of the speed bonus, a specialization the fleet rules ignore, and 22 things the game offers that the bot does not use. It proposes a new order of work.

[Build day one: repairs, fourteen planets, free gains](11-repairs-planets-and-free-gains.md) records what was built on 2026-11-23 from the review's first steps by a swarm of workers under the assistant's validation: the research law and the research program, the cancel of Mining technology 14 (Warp engine 7 started 14 seconds later), loot share and attack limit from the specialization, the speed-bonus block, fourteen planets with the AI-Planner kept running, free upgrade slots and spins, and tools for the alien wave. It lists the decisions and how to reverse them, the marks with their first readings, the assistant's errors, and the packages in work: the starbase program, raid cargo, solar cells, the Space Pass.

[Build day one, part two: starbase economy, payback rule, and the Merchant](12-starbase-economy-payback-and-merchant.md) records the rest of 2026-11-23: the starbase program (Weapons factory 13 reached at the hub), Transmitter blocks with 24-hour payback bands, the hub surplus convoy, orbital Solar cells across all three planners, Starbase bottleneck pricing with the 14-day payback gate, the Space Pass claim that unlocked the 24-hour Assistant pack and the Merchant conversion rule, the alien wave follow-ups, raid statistics from battle reports, and live menu navigation.

[Build day one, night shift: throughput, fleet slots, shipyards, and a new universe](13-throughput-slots-and-a-new-universe.md) records the overnight landings of 2026-11-23 23:07 UTC to 2026-11-24 02:00 UTC and their 24 November readings: commander tick fairness, the completed Merchant window (99 trades, 139.5M Pig iron + 14.7M Spice + 0.2M Metal converted), active per-colony fleet-slot caps (24h raid loot 100.6M across 312 Transmitters), pre-unlock hub Microsystem accelerator selection at Graviton 8, unattended new-universe autonomy profiles and per-universe databases, and automatic alien black-hole class probing.

[Build day two: gates, operator alerts, and the starbase unlock](14-gates-alerts-and-the-starbase-unlock.md) records 2026-11-24 evening through the ~03:22 UTC 25 November starbase unlock: one-way phone push alerts (`4fc3a99`), the eight-gate ledger, the Merchant close (`99` trades) and `merchant-6/7/8/9` (`d251246`, `eca48cc`), the 72-hour shipyard order ledger and 12-hour starbase queue horizon (`a60e8d2`, `7b6493c`), post-gate resume feedback (`3880611`), the hub-as-lender rules and `TRANSPORT` slot class (`bb8466b`, `1e3abd4`, `d16ffe5`), and measured rollout travel times (`a03c646`).

[The week to 1 December: steady starbases, galaxy-view discipline, and the new-account rehearsal](15-the-week-to-first-december.md) is the living week plan and daily log from 2026-11-25 to 2026-12-01 after the new universe was postponed to January: `32` Imperial starbases docked at the hub (`3` more queued), fifteen code landings (`8ff7e22`–`edd2e766`), proof across all `26` anti-bot checks that the game counts galaxy views (`~487` mean / `~500` modal views/check) rather than total pages, two `25 Nov` operator `galaxy_block_max_age_minutes` overrides (`60 -> 720 -> 1440` at `18:08:43` UTC, restarting the clean-settings clock), seven assistant errors, `23`–`25 Nov` scoreboard readings, and the dated week log. Superseded on 2026-11-26 by page 16.

[Understand the game by 31 December, then start a new account](16-understand-the-game-by-31-december.md) is the living plan from 2026-11-26 (`account_end_utc` empty, universe kept open for the late game): attacks after 500,000 points (all recalled, `0` losses), standing starbase cargo saves, `hub-ledger` ship spend (`37.4M` Kryptonite over 12 h) and `value-truth` weights, `26–27 Nov` landings (`1a5c721b`–`40333eac`), Config Optimizer Run `32` (`15` years, `co-polish`, `5.01M` net, AI Run `85` with hub lab `13–16`), Urplasma shop prices (`300` / `1,200`), `27 Nov` operator decisions (`loss-alert`, post-impact escape recall, long run first, never-idle numbered lab queue, earned Urplasma spendable), and the forecast ledger.

[Hub slots, harvest reach, and gates](17-hub-slots-harvest-and-gates.md) extends [page 16](16-understand-the-game-by-31-december.md) (whose 31 December understanding horizon and standing decisions stay unchanged) through 2026-11-28 and 02:35 UTC 2026-11-29 (`main = 45e3448c`, ten squashed landings): Rubblefields own-planet and wrapped harvest reach (`62.8M` on own planets, `~55M` in three hand flights, tiny-hull/empty-origin gaps, and fleet-folder ingestion/deletion fixes), the Hub's `14` fleet slots (`hub-drain` Landings `1–3` and `standing-save-sync`), Research lab `16` reserve blocking starbases (`lab-jit` and `event-income-horizon`), the `?v=1665` Transmitter AJAX change (`transmitter-ajax`), four anti-bot checks in `25` hours (`gate-probation` and `gate-triggers`), the `01:45` UTC non-blocking notification rule (`notif-bell` Steps `1–2`) plus operator inspector tools, workstation/merge lessons, hand overrides, and the live landing and judgement queue.

[Boost day (`×5` 24 h Multi-Production) and the one-minute stacking check](18-boost-day-5x-multi-production-plan.md) is the draft preparation plan (`2026-11-29`, docs only) for the stored `×5` `1 D 00:00:00` Normal Multi Production item (`enableProd=195721`): the one-minute `internalEconomy` stacking check on a smaller multi-production item (`×2` multiplicative on `×20` `+100%` vs additive on `1×` base `+5%`, plus Blast furnace Case A `b2 ×M` vs Case B `b2 1×` and the IDT auto-start alert / `#setting-multi` hold rule), the dated `16 Dec 14:00 UTC` (fallback `12 Dec 14:00 UTC`) preparation schedule (T-24h 1-day-ROI warehouses `Prep-A`/`Prep-B`, T-4h colony emptying and Hub Spice offload, furnaces `100%`, hour-by-hour hauling needs, and Hub `55–220 SB/day` sinks), and the bot readiness checklist including `inventory_activate`.

[New-account readiness across universes and speed-ups](19-new-account-readiness.md) is the readiness audit and implementation plan (`2026-11-29`, docs only) for running a fresh `1`-planet, `0`-ship second account side-by-side with Universe `31`: Day-0 manual operator steps (`signup`, `2FA`, `[JOIN]`, `SPACEINVASION_SPECIALIZATION`), all hardcoded `U31`/`20×`/`11`-planet/cold-prior assumptions, the autonomous cold-start path and human-wait gates (including the post-colony `AUTONOMOUS_SHIPYARD_TARGETS` research trap), the proposed `new_account` Day-1 profile with unlock-keyed `14 -> 30 -> 90` payback transitions, remaining `second-instance` isolation gaps handed to `@menu-dump`, and the `FakeSpaceInvasionServer` multi-day smoke test (`20×` Colony -> Starbase and `7`-day `1×` companion) before code fixes.

[Blast furnace duty (`furnace-duty`) and the stage-2 `payback_window_days = 30` plan](20-furnace-duty-and-payback-30.md) records the `22–29 Nov` Blast furnace audit (`39.2–43.7%` duty, `64/65` net-negative JIT saves costing `88.06M Metal` = `29.4 SB`, and the `29 Nov 00:02Z` `5.0%` stop + `ai_pig_build_value_enabled=false` stopgap), the three `furnace-duty` commits (`1.5×` priced save gate `4e87cd477` lifting 7-day non-exempt duty `64.0% -> 98.8%` / `+42.5 SB`, `60m` low-duty watchdog + scoreboard line `e72820a1e`, and `24 h` new-account starvation bound `e8f0b7796`), the stage-2 `14 -> 30 / 60 / 90` forecast including the telemetry-grounded pessimistic row (`~2,539 SB` Day 60, `~14,098 SB/yr`, `2.30×`, break-even `16 Jan 2027`), the four blockers fixed in `stage2-ready` (`19d77d3a8`), and the unlock-keyed `14 -> 30 -> 90` new-account schedule.

[Economy Focus (`economy_focus`): `Starbases` vs `Growth` (Row 5b-168h) and Account Points forecast](21-economy-focus.md) records the `2026-11-29` `economy_focus` design and measurements: the live Row 2 deadlock caught under `_late_game_policy.py`'s `2 h` cap (`92–109 / 604` steps), the full Row 1–5 sweep selecting **Row 5b-168h** for `growth` (`1,111` Pess / `1,885` Clean owned SB at `31 Dec`, break-even `11–12 Dec`, `13,371–20,422/yr`, `504 / 604` Pess steps at Day 31, `812–885M` wh-cap Hub pad peak; Row 4a/4b recorded and rejected), the Config Optimizer building-level cap (`6 / 604` extra Hub steps eliminated on CO run `#32`; research uncapped; `598`-strip and `542`-step re-solve impacts), the existing Merchant `Metal -> Kryptonite` finding (no code change needed), the live-calibrated Account Points law (`1.0 pt / 2,000` Pig+Metal+Kryptonite, Spice excluded; `17.3–23.7M` vs `54.6–72.2M` Year-1 points and endogenous Speed-Up cliffs), and the Scanner HUD `EconomyFocusToggle`, build-out visibility (`growth steps done / total`, per-planet `optimizer goals reached`, `90%`/`100%` non-action bells without auto-switch), events, immediate replan, and daily scoreboard checks.

[The road to #1 in Universe 31 (RETRO): long-run points model](22-road-to-first.md) is the long-run strategic study (`2026-11-30`, docs only) for maximizing account points `(P + M + K) / 2,000`: exact point and Speed-Up efficiency of every sink (proving `2:1` smelting + `s16` starbases forfeit `55–85%` of 10-year points vs direct Pig+Kryptonite mines), the `account_points` Config Optimizer proposal rejected by the operator on `30 Nov` (`§1.3`: optimizer stays tuned to Starbases in every mode) alongside the exact cost of Starbase-tuned CO goals under a planner-only `rank` mode (`§1.4`: `-4.4%` at `1y` / `-5.7%` at `2y` when `b1/b3/b5` precede `b2/b4`, vs `-40.9%` at `10y` primarily from Run `#32`'s `20×` `b17=3–4` cap, and `-28%` post-Year-5 with Merchant), `1 / 2 / 5 / 10`-year trajectories under the exact `+1%/24h` Speed-Up renewal conservation law and `t^1.513` power law (`129M / 200M / 417M / 843M` Base vs `303M / 558M / 1.40B / 2.99B` Realistic Combo and `526M / 1.04B / 2.68B / 5.83B` Strong Combo), lever-by-lever gains `(a)`–`(g)` (including coordinate-exact `367`-Spacia `G1–G8` deployment, Space Pass 24h Merchant rebalancing, `×5` Outcome 1 vs 2, and `16.52% -> 3%` uptime), the forensic Rank 1 (`pitbull`, `14.42B`, live `+1.05B SpEq/d` normal -> `799M/h` Black Friday) crossing-year verdict (Rank 100 in `1.5–3.3 y`, Rank 10 in `10–18 y` static, Rank 1 **never** while `pitbull` stays active), and the three highest-leverage actions to take first.

[The three economy positions: `Starbases`, `Growth`, and `Rank`](23-three-positions.md) is the operator decision table (`2026-11-30`, docs only, refreshed from the unified `rank-focus` `e57a1fe44` replay) required before `Rank` is ever switched on: Starbases owned and account points at `31 Dec 2026`, Day `60`, and `1 Year` under Pessimistic and Clean Endogenous regimes (`+1%/24h` Speed-Up renewal) with Config Optimizer Run `#32` goals as the hard cap in all three positions, one line per position on what it costs, why Row 5b-`168h` `Growth` beats `Starbases` on Starbases already by `31 Dec`, and short reconciliation with Page 22's pooled model.

[Night hours behaviour: decision record (postponed)](24-night-hours-decision.md) records the postponed operator decision (`2026-11-30 09:54` local / `12:54 UTC`, docs only — changes nothing in the bot) on what automation should run while the operator sleeps: verified current quiet-hours (`operator_quiet_hours_utc = 03:00-13:30 UTC`), `quiet_hours_galaxy_hit_budget`, gate (`45 min`) and boot (`10 min`) probation, and `4 h` night browser restart rules; all `39` anti-bot checks (`17–30 Nov`, `47.05 h` stopped: `16` night = `34.71 h`, `130 min` avg vs `23` day = `12.34 h`, `32 min` avg — proving night checks fire at roughly the same per-hour rate `0.76×–1.16×` but clear `4.0×–5.4×` slower), the post-`24 Nov` shift to `internalFleet` (`9/11` logged), and `30 Nov`'s `05:26:59` local `TRANSPORT` check (`170` fleet-page opens in the `6 h` prior vs `158` on `28 Nov`); the three options put to the operator plus the `03:00–08:27 UTC` replay (`#1792`: `open-price`'s computed night price `59,416` wtd withholds only `7 / 144` = `4.9%` of opens, showing Option 2 does not meaningfully reduce exposure and that real reduction comes from `fleet-nav-once` [live since `14:27 UTC`] or Option 3; not decided / postponed); the measurements to track until revisited; and the three landed non-policy risk reductions (`fleet-nav-once`, `save-relaunch-first`, `post-action-fast`).

[Raid colonies (`[RK]`) and their impact on the Config Optimizer](25-raid-colonies-and-optimizer-impact.md) is the design and live-audit plan (`2026-12-02`, docs only) answering how Fleeter Tier 3's `3` newly unlocked `[RK]` raid-colony slots affect the Config Optimizer and surrounding automation: `56`-combo `G1..G8` placement optimization (`G1`/`G3` covered flat in `6.06h` RT from `G2` at `Δgal = 1`, `G4..G8` `100% > 7d` stale from `_intel_sectors.py` & `_scanner_modes.py` `max_galaxy_delta = 1` blindspots, **`(G5, G6, G7)`** winning at `5.43h` Spacia / `5.60h` yellow mean RT with `97% <= 6.2h` and `<2%` haul-back fuel), measured loot split (`21.5%` Spacia Spice vs `4.4%` net mines = `4.9×`), controlled 15-year Config Optimizer external-loot ablation (`+85M..+200M/d` flipping the empire bottleneck **`spice -> metal`**, trimming `b3`/`b4`, shifting `b10` staging out of low-utilization G2 colonies, and compounding `+6.8%` to `+24.7%` more Starbases), four exact codebase integration gaps (`Config Optimizer` missing external loot & `[RK]` `b7`/`b10` targets, `G4..G8` scanner blindspot, missing `[RK]` logistics/`s10` probe/`s3` haul-back & Fleeter `+3`/`+20%` speeds, and zero-Spice P0 escape stall), four Phase-0 live-probe unknowns (`fields_max`, storage cap/overflow without `b11..b14`, `[RK]` lifetime/cooldown, `s9` + `b18` Teleporter power), and the phased rollout ahead of `18–24 Dec` Spacia-Raid week.

[Pause handoff, non-git backup, and resume plan (2026-12-06)](26-pause-handoff-and-resume-plan.md) is the durable pause handoff and resume runbook (`2026-12-06 05:06 UTC` / `02:06` local, docs only, baseline `main @ 777e0d750` after `sprint/15`'s 11 merges `b68`–`b77`, `2,954/2,954` tests PASS, all 5 Podman containers cleanly stopped after quiesced `pg_dump` snapshots): live Universe 31 RETRO snapshot at pause (Rank `#308`, `4,334,466` pts, `×20`, `14 / 14` normal planets, `479` Starbases owned + `35` queued with `0` lost, `economy_focus = "growth"` `177 / 474` steps, `Urplasma-extraction` `#2` active, `175` Gold + `G:2,213 / B:1,252 / Y:610 / R:251` gifts held under `b70`, and Phase-0 test `[RK]` in flight `02:380:08 -> 05:370:08` settling `2026-12-06 ~15:10 UTC`), milestone ledger of everything landed in `sprint/12`–`sprint/15` (`b42`–`b77`), the `7` prioritized resume workstreams (Phase-0 `[RK]` measurements, `3-[RK]` rollout + Phase-2 Config Optimizer re-run, 24h `b74`/`b77` scoreboard verification, `/dashboard` `5.04 MB` payload diet, Synth over-budget audit, Boost Day / optional `15–17` manual Urplasma planets, and deferred items), plus the `./backup` (`scripts/backup.py`) non-git backup/restore guide and step-by-step resume checklist.

## The thread through them

The goal has not changed since plan v1: **colonies advance as fast as the planner intends, without hand fixes.** When asked which bottleneck to fix first, the operator answered that the point was not to fix one bottleneck but to have planners that solve such situations by themselves.

The idea that shaped plans 2 to 4: **the planner can only adapt to what its model sees.** Each plan started from measurements of the plan before it.

| Plan | What the measurements showed | What the plan did about it |
|---|---|---|
| v1 | About 3 of 11 builders busy | Proposed to re-run the planner's decision step every cycle. Tested on a live snapshot before any code: it started 1 build while 8 idle colonies could pay for 44 steps |
| v2 | The plan said every furnace on, and all 11 were off. The simulator ships any amount of cargo, and the empire owned 14 Small transports. Research started late. Shipyards refused to build while a fleet was away | Made the live empire do what the plan already said, gave it the cargo the plan assumes, and measured before deciding more |
| v3 | The plan's raid income was 20 times what the empire received, so the plan needed almost no smelting. Ship budgets had no memory | Planned and budgeted on received income |
| v4 | Builders were not busier (1.76 of 11, against 2.10 before any change). The empire was limited by Metal income, each colony saved alone, furnaces made 245,400 Metal per hour of up to 427,100, and most transports were on raids | Treated the empire as one pool: empire smelting, a fill rule, loans in plan order, a fleet target that leaves out raiding hulls |

## Who decided what

| Plan | The operator | The assistant |
|---|---|---|
| 0 | Chose four furnace-control options in an interview. On the first one the operator chose a narrower scope than the recommended one | Recommended an option for each question |
| 1 | Chose six design options in an interview, each time the recommended one. Then asked for a review of the plan | Wrote the plan, then reviewed it and advised against building it |
| 2 | Approved the re-scope, had it built by a team of agents, and asked for the switch to be turned on | The order of the steps, the single switch, the formulas and thresholds |
| 3 | Asked to fix what could be fixed already and to rewrite the plan | Five decisions (D1 to D5). Five questions were left to the operator |
| 4 | Asked for the best result without being asked for decisions | Every decision. Each one is listed in the plan with how to reverse it |

## What is live

Everything plans 2 to 4 built sits behind one setting, `ai_adaptive_execution`. It is off by default and has been on since 14:36:33 on 2026-11-19.

To turn it off: the toggle in the AI-Planner tab of the Action Graph, or the `update_config` command with `{"ai_adaptive_execution": false}`. The behaviour of plan 0 takes over on the next planning cycle. A plan already computed on received income stays active until the planner runs again.

## Where the rules live in the code

Paths are the ones after the refactor. The older note linked at the end of this page uses the names from before it.

| Rule | Plan | Function | File |
|---|---|---|---|
| The switch | v2 step 0 | setting `ai_adaptive_execution` | `backend/core/settings/specs_core.py` |
| Saved plan reconciled with the live state | 0 | `reconcile_live_ai_actions` | `backend/planner/ai/live_reconcile.py` |
| Research starts when affordable | v2 step 2 | `reconcile_research_step` | `backend/planner/ai/_reconcile_steps.py` |
| Why a colony is idle | v2 step 0 | `diagnose_ai_colony_idle_states` | `backend/planner/ai/diagnostics.py`; 10-minute buckets in `backend/runtime/bridge/_ledgers_adaptive.py` |
| Furnaces per colony; furnaces for the empire | v2 step 1, v4 E1 | `plan_ai_blast_furnace_throttles`, `_adaptive_colony_smelt_decision` | `backend/planner/heuristics/blast_furnace.py`, `_furnace_ai_adaptive.py` |
| Ships in flight count as owned | v2 step 3 | `count_in_flight_ships_by_planet` | `backend/core/_inflight.py` |
| Transport fleet sized by the plan, raiding hulls left out, ceiling | v2 step 4a, v3 D5, v4 E4 | `compute_infra_transport_targets`, `_transport_hulls_on_raids` | `backend/planner/heuristics/_cargo_helpers.py` |
| Plan-sized transport orders in batches | v3 D4 | `_plan_planet_shipyard_targets` | `backend/planner/heuristics/_shipyard_targets.py` |
| Ship budgets as hourly rates | v3 D3 | `compute_spare_ship_budget`, `filter_shipyard_actions_by_spare_budget` | `backend/planner/heuristics/_shipyard_budget_calc.py`, `_shipyard_budget_filter.py`; spend ledgers in `backend/runtime/bridge/_ledgers_budgets.py` |
| Raid income as received | v3 D1 | `compute_attack_telemetry`, `get_realized_loot_hourly`, `overlay_realized_loot` | `backend/planner/ai/telemetry.py`, `backend/runtime/bridge/_ledgers_production.py` |
| Background re-tune | v2 step 6, v3 D2 | `evaluate_ai_drift_replan` | `backend/runtime/bridge/_planner_jobs_telemetry.py` |
| Fill rule | v4 E2 | `plan_live_fill_actions` | `backend/planner/ai/live_fill.py`, `_fill_helpers.py` |
| Loans in plan order | v4 E3 | `plan_interplanet_transports` | `backend/planner/heuristics/transport_station.py`, `_transport_dispatch.py`, `_transport_helpers.py` |
| One cycle's plan put together | 0 | `plan_hybrid_ai_actions` | `backend/runtime/bridge/_plan_hybrid.py`, `_plan_helpers.py` |
| Tuning constants | v2 to v4 | | `backend/planner/heuristics/_types.py`, `backend/planner/ai/live_fill.py`, `backend/planner/ai/_fill_helpers.py`, `backend/runtime/bridge/_context_init.py` |
| Tests written for these plans | v3, v4 | | `tests/unit/planner/test_adaptive_followup.py` (11 tests), `tests/unit/planner/test_adaptive_v4.py` (30 tests) |

## How plan v4 was judged

At 07:52 on 2026-11-21, 24 hours after the landing, with:

```bash
python3 scripts/validate_adaptive_execution.py
```

The script only reads the local bridge and prints the four pass marks. The marks and what they mean are in [plan v4](04-plan-v4-pooled-empire.md#how-it-was-judged), and the result is in its [verdict](04-plan-v4-pooled-empire.md#verdict-after-24-hours). The full procedure, the baseline and every reading taken so far are in the measurement record below.

## Related

- [Adaptive execution: measurement record and validation procedure](../notes/adaptive-execution-plan-v2.md). Written while plans 2 to 4 ran. It holds the baseline, the timeline and the readings.
- [Heuristic strategy](../heuristic-strategy.md): the rule-based planner that runs when the AI-Planner is not active.
- [Strategy settings reference](../settings-reference.md): every setting, generated from the code.
