# The week to 1 December: steady starbases, page discipline, and the new-account rehearsal

**Status: active week plan set on 2026-11-25 at 03:29 UTC (`main` = `eca48cc`).** Black hole research 2 finished around `03:22` UTC (`~29` hours ahead of its 26 November mark), Microsystem accelerator 2 (`55` starbases/day at `x20`) is built at the hub, the first Imperial starbase squadron order is in the live plan, `14` planets are settled (`13` colonies at `300`–`337` fields), and Teleportation 1 started at `03:25:15` UTC. This page sets the rules, five measurable goals, and work order from `2026-11-25` to `2026-12-01` before moving to a fresh rehearsal account. All times are UTC.

## In short

- The new universe start moved to January, giving the current rehearsal account until 1 December to finish every rule.
- After that deadline the bot moves to a fresh account to prove full unattended play from the start.
- Code landings now run in at most 2 daily batches so repeated hot reloads stop triggering extra page reads.
- No live strategy setting may be changed by hand anymore, because every needed adjustment must come from a bot rule.
- The starbase goal requires steady daily output, 0 idle hours on funded shipyards, and no duplicate ship orders.
- The anti-bot goal tracks daily hours stopped, page views by purpose, and resuming within 60 seconds after any solved check.
- The builder goal caps resource-wait time per colony below 10 percent by pricing Pig iron as a real building input.
- During Rubblefields week the bot must harvest 100 full debris fields automatically to claim the free production and research rewards.
- The week also tests orbital Solar cells on a trial planet and measures particle charging and cargo jumps on Teleporters.
- An offline opening search must beat 64 hours to the initial colony ship and reach the planet cap faster.
- Before touching page limits, a database check tests whether anti-bot gates follow page count or elapsed play time.
- A daily mission scoreboard script will track starbases, loot, builder waits, page views, gates, slots, loans, and manual changes.

## Timeline and operating rules (`2026-11-25` to `2026-12-01`)

1. **Schedule**: the target new universe was postponed from December to **January**. Universe 31 remains the live testbed through **`2026-12-01`**, fixing every remaining gap found in live play; on **`2026-12-01`** the bot moves to a **new rehearsal account** to validate unattended cold-start opening through starbase production end to end.
2. **Batch landings (`<= 2` reloads per day)**: worker commits land in batches at approximately **`12:00` UTC** and **`22:00` UTC**, with **one hot reload per batch**. Eight individual landings between `20:40` and `00:28` UTC on `24`–`25 November` each forced a full game re-read and coincided with anti-bot gates arriving after `6.8` h and `4.0` h instead of the earlier `10`–`15` h spacing ([page 14](14-gates-alerts-and-the-starbase-unlock.md)).
3. **Zero manual live setting changes**: starting from the `starbase_first_squadron` `0 -> 3` restore at **`2026-11-24 21:28:28` UTC**, no strategy setting, pin, or manual trade is applied by hand. Anything the empire needs must be expressed as a tested rule in code.

## Five goals and marks for `2026-12-01`

### G1 — Starbases flow without shipyard stalls or duplicates

- **Why.** Unlock research (`r15 = 2`) and hub `Microsystem accelerator 2` (`b17 = 2`, `55` starbases/day at `x20`) are complete, `77.2M` Metal / `45.6M` Kryptonite / `16.4M` Spice sat at the hub at `03:08` UTC, and `128.7M`/day of raid loot (`33` attacks) plus mines feed the hub.
- **Marks for `2026-12-01`**:
  - Daily Imperial starbases (`s16`) ordered and finished tracked per UTC day on `scripts/mission_scoreboard.py`.
  - **`0` hours** with an idle qualified starbase shipyard (`b9 >= 13`) while its planet holds `>= 1` starbase of resources above `P0`/`P1` reserves and no `b9`/`b17` step is ready.
  - **`0` duplicate orders** (neither `starbase_first_squadron`, the `12` h horizon sink, `raid_cargo`, nor static `shipyard_targets` re-orders units already in the 72h shipyard ledger).

### G2 — Fewer hours lost to anti-bot checks and fast post-gate recovery

- **Why.** Gates ate `14.4` hours (`20%`) over `21`–`24 Nov`, Gate 8 (`00:33:41`–`03:04:57` UTC on `25 Nov`) came `4.0` h after Gate 7 following `8` reloads, and a due `50`-page home galaxy sweep delayed the first post-gate action to `247` s (`4` min `07` s).
- **Marks for `2026-12-01`**:
  - **Hours stopped per UTC day** reduced through phone push alerts (`4fc3a99`), twice-daily batch reloads, and snapshot reuse on hot reload.
  - **Time from clicking `"Solved"` / Resume to first executed action `< 60` seconds** even when a galaxy sweep is due (`10`-minute post-gate sweep hold + `5` s gate poll + staggered post-gate syncs).
  - **Pages per UTC day by purpose** and **pages per API boot** measured from `plan_eval_samples.empire_json->'pages'`, grounded on whether the 8-gate ledger supports a page-count threshold or an elapsed-time clock.

### G3 — No idle builders (`< 10%` resource-wait share per colony)

- **Why.** [Page 09](09-mission-automatic-starbase-player.md) measured `26%` builder time waiting on Kryptonite; after Starbase bottleneck pricing (`w_0 = 0` under furnace saturation) and Pig-iron bulk swaps, three colonies (`02:381:04`, `02:381:07`, `02:381:10`) waited `8.9`–`9.5` hours each for `~3M` Pig iron on `0.7`–`1.5`-day payback `Fusion plant 27` upgrades while Pig iron mines stayed unoffered (`w_0 = 0`).
- **Marks for `2026-12-01`**:
  - **Builder time waiting for resources `< 10%` on every settled normal colony** (measured from `plan_eval_samples` idle diagnostics).
  - **Unified Pig iron building-input valuation** driving `b1` mine payback, `b2` Blast furnace throttle share, and `merchant_pig_keep_hours` from one price signal without starving hub Metal for starbases, paired with a calibrated `dispatch_delay_hours` on measured travel times.

### G4 — Weekly events and free / low-slot gains used by rule

- **Why.** Rubblefields week runs **`2026-11-27` to `2026-12-03`**, offering a Space Pass task (`"recycle 100 full rubblefields"`) that pays **24-hour double production** and a **3-day research time cut**, while outside the event `55` of `133` fleet slots (`41%`) sit on `21`-hour recycle runs earning `1.65M`/day (`~1.8k`–`6k` res/slot-h). Meanwhile `solar_cells_mode` is still `"off"` and `Teleportation` (`r14` L1 started `03:25:15` UTC toward L6) unlocks zero-slot inter-planet Teleporters (`b18`).
- **Marks for `2026-12-01`**:
  - **Rubblefields week (`27 Nov`–`3 Dec`)**: weekly event parsed from `internalUniverse`, `100` full rubblefields recycled automatically (single-flight-emptied nearest fields first), Space Pass reward claimed under a safe timing rule, and an **opportunity-cost harvest floor** active outside Rubblefields week so `21`-hour `60k`-rubble runs stop taking slots.
  - **Orbital Solar-cell single-planet trial** run (`solar_cells_mode = "trial"`) with Kryptonite spent per unit of energy measured against Fusion plant upgrades.
  - **Teleporter (`b18`) experiment** completed on hub + first `b17 = 2` colony (`02:381:07`): `50,000`-particle charge hours from surplus energy and one loaded jump measured, with a keep/drop rule decision for slot-free hub logistics.

### G5 — Ready for the new rehearsal account on `2026-12-01`

- **Why.** Universe 31 needed **`64` hours** to launch its first Colony ship (`s8`) and **`84` hours** to reach `11` planets under generic heuristics, specialization (`Fleeter 2`) was clicked by hand, and several settings were flipped manually on 23–24 November.
- **Marks for `2026-12-01`**:
  - **Offline-searched opening plan** (validated on a replay of Universe 31's first `96` hours within `10%`) beats **`64` h to first Colony ship** and **`84` h to the planet limit**, applied via a switched heuristic opening table until hand-off.
  - **Cold start on `2026-12-01` requires `0` operator API commands** (only manual browser `[JOIN]` + two `.env` lines `SPACEINVASION_UNIVERSE` and `SPACEINVASION_DB_NAME`, including an automatic specialization rule).
  - **`7` consecutive days (`2026-11-24 21:28:28` to `2026-12-01 21:28:28` UTC) with `0` hand-changed live settings** on Universe 31.

### Readings (target `2026-12-01`)

| Goal | Mark | Baseline (`2026-11-25 03:25` UTC) | Reading | Verdict |
|---|---|---|---|---|
| **G1** | Starbases/day; `0` h idle funded shipyard; `0` duplicate orders | `r15 = 2` & hub `b17 = 2` (`55/day`) done; first `3x s16` in plan; `0` built yet | | |
| **G2** | Hours stopped/day; `"Solved"` → first action `< 60` s; pages/day & pages/boot | `14.4` h / 72 h pre-alert; Gate 8 resume `247` s behind due sweep | | |
| **G3** | Builder resource-wait share `< 10%` on every colony | `26%` K-wait ([page 09](09-mission-automatic-starbase-player.md)); `8.9`–`9.5` h Pig waits on `3` colonies (`24 Nov`) | | |
| **G4** | `100` full rubblefields recycled (`27 Nov`+); non-event harvest floor; Solar trial; Teleporter jump | `55 / 133` slots in low-yield recycles (`1.65M`/d); `solar_cells_mode = "off"`; `r14` L1 started `03:25:15` | | |
| **G5** | Opening `< 64` h first `s8` & `< 84` h planet cap; `0` operator cmds; `7` d `0` manual settings | U31: `64` h / `84` h; last manual setting `2026-11-24 21:28:28` UTC | | |

## Order of work

| # | Package | Owner | Stage | Scope |
|---|---|---|---|---|
| 1 | **Gate page-vs-time check & `scripts/mission_scoreboard.py`** | `game-stats` | In work (`#406`) | Read-only SQL test of pages vs active hours across the `8` gates since `21 Nov` (`plan_eval_samples` page ledger + `runtime_events` + `action_history`), plus read-only daily CLI scoreboard + hermetic tests |
| 2 | **`reload-light` & after-gate hygiene** | `speed-bonus` | In build (`#406`) | Reuse `< 30`-min stored snapshot across API hot reloads; hold galaxy sweeps `10` min after gate clear; run skipped syncs (`research`, `shipyard`, `merchant`, `space_pass`) `1`/tick; restore `5` s gate poll; log `pages_since_previous_gate` and `pages_last_hour` in `latest_gate` |
| 3 | **`pig-iron-value` & rollout `dispatch_delay_hours`** | `research-law` | Design note (`#407`) | Value Pig iron from builder-hours unblocked across `b1` payback, `b2` throttle and `merchant_pig_keep_hours` without cutting starbase Metal; re-tune `2.0` h `dispatch_delay_hours` on measured travel law |
| 4 | **Event calendar, Rubblefields week & harvest floor** | `fleet-specs` | Design note (`#407`, land before `27 Nov`) | Weekly `internalUniverse` event state + rule table; Rubblefields `100`-full-field nearest single-flight mode + Space Pass counter; derived opportunity-cost harvest floor outside Rubblefields week |
| 5 | **Teleporter (`b18`) experiment** | `alien-wave` | Design note (`#407`) | Build `b18` at hub + `02:381:07` after `r14 = 6`; dry-run-default tools to read `50,000`-particle charge rate from surplus energy and run one watched cargo jump |
| 6 | **Offline opening search, auto-specs & `1 Dec` checklist** | `planet-handoff` | Design note (`#407`) | Replay U31's first `96` h within `10%`, search early build/ship/colonize/research order offline into a switched heuristic opening table, add automatic specialization rule (`internalSpecs`), and write the `1 December` operator checklist |

## Open items not yet scheduled in Wave 1

- **Static combat-hull quotas (`shipyard_targets`)**: `small-fighter: 12`, `starcruiser: 6`, `phoenix: 10`, and `battleship: 8` still exist in `AUTONOMOUS_PROFILE_VALUES`; measure their 72h ledger spend and decide whether to zero them per [page 09](09-mission-automatic-starbase-player.md) Decision 12.
- **Quantum Array experiment** ([page 10](10-wiki-review.md) step 6) and **active-player recommendation menu / starbase heavy strikes / fleet recall** ([page 09](09-mission-automatic-starbase-player.md) step 10): deferred until G1–G5 are green.
