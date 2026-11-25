# The week to 1 December: steady starbases, page discipline, and the new-account rehearsal

**Status: active week plan (`2026-11-25`, updated `17:18` UTC; `main` = `ae2e188`).** On `2026-11-25`, `Black hole research 2` finished around `03:22` UTC (`1` d `19.0` h after cancelling `Mining technology 14`), the first Imperial starbase docked by `04:09:56` UTC, and **`30` Imperial starbases are now docked at hub `02:380:12`** with **`6` more queued** (`36` ordered across `10` orders; `0` operator ship orders since `04:07` UTC). Fourteen code packages landed on `main` today (`8ff7e22` through `ae2e188`). At **`17:15:17` UTC**, the operator changed **`galaxy_block_max_age_minutes` `60 -> 720`** (`config_history` `id = 87`, first hand-changed setting since `24 Nov 21:28` UTC, **restarting the `G5` clean-settings streak at `0.00` d**) to halt a non-stop home-galaxy sweep (`39` blocks of `10` systems since `15:06` UTC = `~180` pages/h, starving `10` ready `P2` raids) while `commander-flow` is built. All times are UTC.

## In short

- The new universe start moved to January, giving this rehearsal account until 1 December to finish every rule.
- After that date the bot will move to a fresh rehearsal account to prove full unattended play.
- Thirty Imperial starbases are now docked at the hub, and six more are queued from automatic bot orders.
- Three rounds of page cuts landed today, dropping direct galaxy spies to 3 pages and trimming message reads.
- An anti-bot gate at midday lasted 5 minutes after thousands of pages, and faster post-gate recovery is now live.
- Fourteen code packages landed today across rubble events, page pricing, Teleporters, specialization, furnace hysteresis, slot caps, and hub lending.
- Five assistant errors occurred today, including a halted floor, a quota outage, furnace toggles, junk raids, and runaway sweeps.
- Across 400 systems the hourly galaxy sweep ran without pause, burning pages and starving ready raids.
- An emergency operator setting change raised that sweep age to 720 minutes and restarted the clean-settings clock.
- A commander flow package will turn galaxy sweeps into filler work and protect raid throughput once it lands.
- Raid ceiling packages will filter tiny raids, expand Transmitter shipyards, and spy distant targets once they land.
- Starbase safety and accelerator payback packages will guard docked hub starbases and cap speed upgrades once they land.

## Timeline, user decisions, and operating rules (`2026-11-25` to `2026-12-01`)

1. **Schedule (`25 Nov` operator decision)**: the target new universe was postponed to **January**. Universe 31 remains the live proving ground through **`2026-12-01`**; on **`2026-12-01`** the bot will move to a **new rehearsal account** to validate unattended cold start through starbase production end to end.
2. **Single-package landings (reload-batch hypothesis refuted)**: measured page-ledger data proved an API hot reload costs `0` pages at process boot and **`8`–`16` sync pages** on its first live tick (`< 8%` of `Span->G8`), while `Span->G7` (`6.83` h, `3,208` pages incl. `512` stepper loads = `470` pages/h) had **only `1` boot**. Verified packages land individually as they pass gates (`14` code landings today).
3. **No setting changed by hand to correct the bot (emergency overrides, experiment switches, & early `25 Nov` ship orders listed openly)**:
   - **Emergency setting override (`2026-11-25 17:15:17` UTC, `config_history` `id = 87`)**: `galaxy_block_max_age_minutes` was raised **`60 -> 720`** by hand to stop an unending `~180`-page/hour galaxy sweep loop (`15:06`–`17:15` UTC) that blocked `10` ready raids while `commander-flow` is built; once `commander-flow` lands with a value-based default, the live setting will be returned to the default. This override **restarts the `G5` clean-settings streak from `2026-11-25 17:15:17` UTC** (`50` boot-time schema hydrations ignored by `scripts/mission_scoreboard.py`). Planned experiment switches named on this page (such as `solar_cells_mode = "trial"`) are recorded separately.
   - **Starbase orders (`25 Nov`, `measured` in `action_history`)**: `10` executed `BUILD_SHIP s16` orders (`36` starbases total) — `03:42:34` `1x` by bot (`id = 9887`), `03:53:13` `2x` (`id = 9893`) and `04:07:32` `24x` (`id = 9907`) by the operator before `page-cut-1` ranked ship orders up, and **`7` automatic bot orders = `9` starbases** since `09:34:59` UTC (`id = 10145..10430`; `0` operator ship orders since `04:07:32` UTC).
4. **Environment-only specialization & one-way alert privacy (`live` on `main`)**:
   - **Specialization (`91b2aab`, live)**: configured strictly via `.env` (`SPACEINVASION_SPECIALIZATION`), never by mutable runtime settings.
   - **Alerts (`4fc3a99` + `e7986e7`, live)**: strictly **one-way text alerts** — CAPTCHA images are never sent to the phone, and open-gate alerts now include the live `x20` speed-bonus deadline when points remain.

## Five goals and marks for `2026-12-01`

### G1 — Starbases flow without shipyard stalls or duplicates

- **Live status (`measured` at `17:17` UTC)**: **`30` Imperial starbases docked** at hub `02:380:12`, **`6` queued**, `0` duplicate orders, `0.00` h idle-funded shipyard time since `04:07` UTC, and `slot-saturation` + `furnace-flipflop` (`77e984b`, live `16:29` UTC) plus `low-cap-raids` (`b68dd77`, live `16:46` UTC) and `hub-lender-3` (`ae2e188`, live `17:17` UTC) now deployed.
- **Whole-order delivery mechanic (`measured` at `~15:29` UTC)**: all **`24` ships** of `id = 9907` docked at once (`sample 1072 -> 1073`: `docked 3 -> 27`) — SpaceInvasion's shipyard delivers a multi-ship batch only when the whole batch finishes, whereas the order ledger's `queued` estimate counts down ship by ship.
- **Next for G1**: protect the `30` docked hub starbases under incoming-hostile detection & `P0` escape (`starbase-safety-1`), cap `Microsystem accelerator` (`b17`) speed-weight over-spend (`accelerator-payback`), and expand raid throughput & cargo (`commander-flow`, `low-cap-raids-2`, `raid-cargo-2`, `target-discovery`).

### G2 — Cut page burn to `<= 220` pages/running hour and recover from gates in `< 60` s

- **Live status (`measured`)**:
  - **`page-cut-1` (`c18b6f0`, `06:46` UTC)** cut `06:46`–`13:34` UTC page burn `629 -> 310`/running h (`297`/h true; **Gate 9** `13:34:16`–`13:39:36` UTC lasted `5` min `20` s after `10.49` h and `3,743` pages, `93.4` s to action `#1`); **`page-cut-2` (`e7986e7`, `14:49` UTC)** cut flights to `3.0 / 3.3 / 5.0` pages (`spy / transport / recycle`); **`page-cut-3` (`97d6c1c`, `17:01` UTC)** eliminated injected `fetch`/`form.submit`, stopped `fleet_return`/`fleet_transport` body expands, batched deletes, persisted `pages_since_previous_gate`, fixed the `+90` scoreboard stepper double-count, and kept `fast_resume` armed until action `#1` (`< 60` s target).
  - **Runaway `60`-min galaxy sweep (`15:06`–`17:15` UTC, halted by `17:15:17` UTC override)**: `39` blocks of `10` systems loaded **`193` systems in hour `15`**, **`170` in hour `16`**, and **`68` in `17:00`–`17:15`** (vs `7`–`22`/h in hours `05`–`14`) because `400` systems at `10`/block and `60`-min max age never finishes before block `1` turns stale again (`~180` pages/h forever, deferring `15` consecutive commander ticks `22`–`36` at `17:05`–`17:10` and starving `10` ready `P2` raids). Once `commander-flow` lands, sweeps will run strictly as single-block `P2` fillers on a value-derived multi-hour cadence.

### G3 — No idle builders (`< 10%` resource-wait share per colony)

- **Live on `main`**: `pig-iron-value` (`3afb56c`, `05:51` UTC), `furnace-flipflop` (`77e984b`, `16:29` UTC: single furnace decision with `60`-min hysteresis + surplus smelting `7 -> 9` of `14` furnaces on, rollout toggles `88 -> 1`), and `hub-lender-3` (`ae2e188`, `17:17` UTC: input-bound `12` h hub reserve unlocking idle hub K, per-resource `6` h convoy holdback, and `owned_s11` + `6` h cooldown stopping the `31`-flight `STATION` loop). Next 24h scoreboard reading measures post-`ae2e188` colony wait shares (`95%` of unloaned K waits in `#512` were `P2`/`P3` non-front steps; remaining `P1` wait is transit time).

### G4 — Weekly events, page-aware flights, Solar trial, and Teleporter experiment

- **Live on `main`**: `event-rubble` (`4a31351`), `price-per-page` (`304435f`), and `teleporter-experiment` (`944af57`). **Next**: `solar_cells_mode = "trial"` single-planet experiment and watched `1`-jump Teleporter test once `r14 = 6` + `b18` pair finish.

### G5 — Ready for the `2026-12-01` new rehearsal account (`<= 30` h first `s8`, `<= 60` h planet limit)

- **Live on `main`**: `specialization-env` (`91b2aab`), `opening-fixes` (`f434f31`), `opening-search` (`d25e9f9`: `5.5%`-error U31 replay, `16.9` h `s8` / `52.8` h `14` planets on `20x`), and `new-universe-checklist` + `scripts/opening_progress.py` (`d4ca62b` / `e932eb6`, landed `16:12:51` UTC).
- **Clean-settings streak**: restarted at **`2026-11-25 17:15:17` UTC** (`0.00` d) after the `galaxy_block_max_age_minutes` `60 -> 720` emergency override (`6.28` days remain to `2026-12-01 23:59` UTC; full `7.0`-day mark extends to `2026-12-02 17:15` UTC, plus `1` planned return to default when `commander-flow` lands).

## Landings of `2026-11-25` on `main` (UTC, in order)

| # | Hash (`main`) | Reload / Land UTC | Package (`owner`) | Live effect verified |
|---|---|---|---|---|
| 1 | `81e0e88` | `~03:45` (docs) | `docs-page-15` (`game-stats`) | Initial week plan + page 14 post-unlock updates |
| 2 | `8ff7e22` | `04:21` (CLI) | `mission-scoreboard` (`game-stats`) | Read-only `scripts/mission_scoreboard.py` (`G1`–`G5` + gate/page cost) |
| 3 | `d00d863` | `04:32` (docs) | `docs-page-15-log-1` (`game-stats`) | First starbase dock (`04:09:56`), per-page hazard, `log-1` |
| 4 | `91b2aab` | `04:45:34` (`031651ed`) | `specialization-env` (`synth-nodes`) | `.env` `SPACEINVASION_SPECIALIZATION` + guarded `specialization_spend` |
| 5 | `4a31351` | `05:14:50` (`2166d7c3`) | `event-rubble` (`fleet-specs`) | `internalUniverse` calendar, `24` h recycle cap, `Rubblefields` mode (`floor = 0.0`) |
| 6 | `3afb56c` (`+8b14051`) | `05:51:45` (`f85bf79e`) | `pig-iron-value` + `1`-order squadron (`research-law`) | Pig shortfalls `50% -> 6%`, `30` m dispatch delay, `1`-batch squadron; **caused furnace flip-flop** |
| 7 | `f434f31` | `06:06:43` (`5749c5d5`) | `opening-fixes` Stage A (`planet-handoff`) | Non-blocking tutorial, `r4 -> 8` first, HW energy/Metal guards, parallel `s8` |
| 8 | `c18b6f0` | `06:46:47` (`a8305c94`) | `page-cut-1` (`speed-bonus`) | Pages/run h `629 -> 310` (`-51%`), `7` bot starbase orders; **`60` m sweep age looped after `15:06`** |
| 9 | `10438c0` (`+944af57`, `304435f`) | `14:35:36` (`7a0548c9`) | `teleporter-experiment` + `price-per-page` + `test-clock-fix` (`alien-wave`, `fleet-specs`, `planet-handoff`) | Auto `b18` L1 pair rule & tools, rolling `7` d recycle page floor, `9` test clock fixes |
| 10 | `e7986e7` (`+a90c97f`) | `14:49:47` (`0d380d89`) | `page-cut-2` + `speed-bonus-phone` (`menu-dump`, `synth-nodes`) | `SPY` `3.0`, `TRANSPORT` `3.3`, `RECYCLE` `5.0` pages/flight (`0` fallbacks); `x20` phone alerts |
| 11 | `d25e9f9` | `15:37:48` (`d0efd422`) | `opening-search` Stage B (`planet-handoff`) | `5.5%`-error U31 replay + `opening_table.json` (`16.9` h `s8`, `52.8` h `14` planets; inert on U31) |
| 12 | `6df3134` | `15:54:46` (docs) | `docs-page-15-log-2` (`game-stats`) | `27`-starbase batch dock, Gate 9, errors & Wave 2 review |
| 13 | `e932eb6` (`+d4ca62b`) | `16:12:51` | `new-universe-checklist` + `scoreboard-gate-loss` (`planet-handoff`, `game-stats`) | `docs/manual.md` §3 `1 Dec` checklist, `opening_progress.py`, window-income gate-loss fix |
| 14 | `77e984b` (`+e47cd45`) | `16:29:31` | `slot-saturation` + `furnace-flipflop` (`research-law`) | `0` non-binding `b10` builds (`867M` horizon M saved); `60` m furnace lock + surplus smelting |
| 15 | `b68dd77` | `16:46:07` | `low-cap-raids` (`alien-wave`) | Released `6` good held raids (`945k` @ `398k`/h); **also released `6k`–`36k` micro-raids (`A2` next)** |
| 16 | `97d6c1c` | `17:01:33` | `page-cut-3` (`speed-bonus`) | Pure WebDriver messages, `0` return-note opens, batched deletes, persisted gate pages, fast resume |
| 17 | `ae2e188` | `~17:17` | `hub-lender-3` (`fleet-specs`) | Input-bound `12` h hub reserve, per-resource `6` h convoy lock, bounded `s11` `STATION` (`57/d -> 0–3`) |

## Assistant errors and live findings of `2026-11-25`

### Assistant errors today

1. **Wrong `0.10 * R_hi` harvest-floor design (`#408`/`#409`, stopped before landing)**: would have rejected `138/139` recycles (`~4M` res/day); shipped `4a31351` with `0.0` default.
2. **Coordinator offline `06:47`–`13:41` UTC (`~7` h model quota exhaustion)**: `5` finished packages waited on the board.
3. **`pig-iron-value` (`3afb56c`) landed without furnace hysteresis**: `30` toggles on `02:379:06`, `20` on `02:380:12`, `371` `throttle_building` pages on `25 Nov`; fixed in `77e984b` (`16:29` UTC).
4. **Over-broad `"ATTACK is never low-value"` simplification in `low-cap-raids` (`b68dd77`, `#500`/`#522`)**: released `945k` (`398k`/h) raids as intended, but also marked `~6,000` res (`23` h `22` m RT, `257` res/h) and `~36,000` res (`17` h `48` m RT, `2,022` res/h) junk Spacia raids ready; `low-cap-raids-2` (`A2`) adds page-cost & `48` h median-recycle-yield floors.
5. **Unending `60`-min home-galaxy sweep + coordinator's `2x`-max-age override (`c18b6f0`, `#450`/`#525`/`#531`/`#532`)**: the `"sweep anyway past 2x max age"` `P1` override was **requested by the coordinator in `#450`**; combined with `galaxy_block_max_age_minutes = 60`, it made an infinite loop. Sweeps stayed silent `06:46`–`15:06` UTC behind a persisted `12` h `next_home_sweep_due_ts = 15:06` UTC, woke at `15:06` with `365 / 400` systems `618`–`720` min old (`>= 120` min -> `2x` override fired), and took `125` min per `40`-block pass (`> 120` min, so block `1` was `> 2x` overdue again on wrap: `39` blocks = `~180` pages/h, `0.00M` debris found, deferring ticks `22`–`36` and starving `10` ready raids). Stopped at `17:15:17` UTC (`60 -> 720`); `commander-flow` deletes the `2x` override and raises default to `1440` min (`24` h; `48` h re-scan yield measured at `230` res/page vs `1,500`–`1,900` res/page cost).

### Live findings in work

- **Raid ceiling & `400 <-> 1` wrap proof (`#497` / `#500` / `#529`)**: cargo was the limit on **`82`–`91%` of raids** (`116.6M` left behind in `24` h; `0.5 * lootable_now` capped `s3` at `319`, all at the hub), and **`681` of `717` (`95%`) eligible targets were never spied** (`limit = 100` + linear `abs(p_sys - t_sys)` hiding east-G2 `02:008..02:151` + `87%` `4` h stale re-spies). `js_internalGalaxy.js` (`min(distance1, distance2)`) and `71` live wrap flights exact to `0.1` s confirmed `400 <-> 1` wrapping (`02:008:06` is `28` systems / `3.27` h RT from hub, not `372` / `43.4` h) -> `low-cap-raids-2`, `raid-cargo-2`, `target-discovery`.
- **Hub starbase safety (`#498` / `#501`)**: `P0` escape previously checked only `state.active_planet()` (leaving hub `02:380:12` unprotected **`79%` of snapshots**) and skipped `type: "enemy"` rows in `faData` on `internalHome` -> `starbase-safety-1`.
- **`Microsystem accelerator` (`b17`) over-spend (`#517` / `#518`)**: `7` levels planned on a single colony (`254M` M / `508M` K = `38.7%` of horizon spend) while `11` colonies sat at `b17 = 0` where L1–2 pay back hundreds of times over -> `accelerator-payback`.
- **Commander throughput, raid starvation, & `120` s wake bug (`#525` / `#531` / `#532`)**: over `24` h, ready raids (`3.75` ready in `97.5%` of snapshots) waited **median `32.3` min, mean `89.2` min, p90 `373` min (`6.2` h)** behind `P1:THROTTLE`/`P1:SPY` and `P2` tie-order while hulls stood idle, and `loop.py:198` read default `120` s wake before DB `action_batch_interval_seconds = 60` (`"Wake: in 121s"` stuck all day). Meanwhile `page-cut-3`'s first live reading already cut `messages` from `77` down to **`~6`–`10` pages/running h** -> `commander-flow`.

## Scoreboard readings (`2026-11-23` to `2026-11-25 17:17` UTC)

Measured read-only via `scripts/mission_scoreboard.py` on `main = ae2e188` (with both the window-income gate-loss fix `e932eb6` and post-`06:46` stepper de-duplication `97d6c1c`). Across the `5`-gate ledger window (`G5`–`G9`, `15,125` pages incl. `+1,560` pre-`06:46` stepper = `3,025` pages/gate; `n = 4` complete spans = **`3,112` pages/gate**; `2.55` h mean / **`0.78` h median** stop): `1` page = `6,923` fleet / `14,275` total res at mean stop (`2,052` fleet / `4,231` total at `0.78` h median stop).

| Metric / Goal mark | `2026-11-23` (`24.0` h, `17.3` h run) | `2026-11-24` (`24.0` h, `14.1` h run) | `2026-11-25` (`00:00`–`17:17`, `14.2` h run) | `1 Dec` mark & status |
|---|---|---|---|---|
| **G1 — Starbases** (`ordered / finished / docked`, queue, idle-funded h) | `0 / 0 / 0` (`waiting_research`), `0.00` h | `0 / 0 / 0` (`waiting_research`), `0.00` h | **`36 / 30 / 30`** (`queued 6`, `sink`), `0.04` h (`0.00` h since `04:07`) | **`30` docked**; `77e984b` + `ae2e188` live; `starbase-safety-1` next |
| **Raids & loot** (won loot, `W / L`, `ATTACK` launches) | `17.93M` (`35W / 6L`, `38` launches) | `117.03M` (`38W / 0L`, `45` launches) | **`198.22M`** (`34W / 0L`, `27` launches; `5.83M`/win) | `raid-cargo-2` + `target-discovery` + `commander-flow` next |
| **G3 — Builder waits** (`wait_share`, `+inbound`, colonies `>= 10%`, worst colony & top shortfall) | `26.7%` (`+11.8%`), `11` cols `>= 10%`, `02:381:05` `55%` (`K 63%`) | **`4.0%`** (`+14.4%`), `2` cols `>= 10%`, `02:381:08` `18%` (`Pig 34%`) | `16.5%` (`+12.3%`), `9` cols `>= 10%`, `02:381:07` `47%` (`K 57%, M 23%, Pig 15%`) | `77e984b` (`16:29`) + `ae2e188` (`17:17`) now live -> measure `26 Nov` |
| **G2 — Pages by purpose** (total, `/run h`, `+stepper`, top consumers) | `4,509` (`261`/run h, `+960` stepper): `galaxy 970, state 879, messages 746, build 427` | `6,168` (`438`/run h, `+882` stepper): `messages 973, build 913, transport 900, galaxy 896` | `4,792` (**`338`/run h** day blend, `+62` pre-`06:46` stepper): `messages 1,082, transport 904, spy 467, galaxy 451, state 440, build 378, throttle 371` | `97d6c1c` (`17:01`) + `17:15` sweep stop live -> `commander-flow` for **`<= 220`/run h** |
| **G2 — Gates & stops** (`det / clr`, stopped h, `"Solved" -> 1st act`, window-rate lost fleet / total) | `1 / 1`, `0.78` h, `290` s, `5.86M / 12.51M` | `2 / 2`, `9.37` h (incl. `9.35` h G6), `255` s, `70.54M / 150.62M` | `2 / 2`, `2.61` h (`G8` `2.52` h / `247` s; **`G9` `0.09` h / `93` s**), `19.65M / 41.97M` | `97d6c1c` fast-resume live -> verify `< 60` s on next gate |
| **Slots by class** (`high / low` of `max_slots`, `low_cap`, top mission means) | pre-yardstick (`recycle 84.2, attack 11.0, transport 8.0`) | `15.8` (pk `26`) / `60.1` (pk `88`, cap `81`) of `122` (`rec 44.5, tr 18.2, att 10.7`) | `15.3` (pk `24`) / `74.2` (pk `88`, cap `60`) of `137` (`rec 51.4, tr 23.2, att 11.1, st 2.5`) | `b68dd77` + `ae2e188` live; `low-cap-raids-2` (`A2`) next |
| **Hub loans & convoys** (`loans` + `<= 6` h returns, `convoys`, `other` transports) | `0` loans, `2` convoys (`2.30M`), `96` other | `0` loans, `60` convoys (`48.45M`), `104` other | `5` loans (`1.05M`, `2` `< 6` h), `45` convoys (`25.52M`), `134` other | `ae2e188` (`17:17`) live -> measure K loans & `0`–`3` `STATION`/d |
| **G5 — Settings changed by hand to correct the bot** | `5` (`merchant_auto`, `alien_warship_auto`, `allow_synth_nodes`, ...) | `2` (`starbase_first_squadron` `3 -> 0 -> 3`) | **`1` (`galaxy_block_max_age_minutes` `60 -> 720` at `17:15:17`; `50` boot hydrations ignored)** | **Streak restarted at `0.00` d (`25 Nov 17:15` UTC)**; reset to new default on `commander-flow` |

## Packages in build (`2026-11-25 17:18` UTC)

| Package | Owner | Target mark | Stage |
|---|---|---|---|
| **`low-cap-raids-2` (`A2`)** | `alien-wave` | Hold `ATTACK`s below `est_pages[ATTACK] * page_price_res` (`~12k`) or `48` h median `RECYCLE` slot-hour yield (`6k`/`36k` micro-raids held, real raids free) | In build (`#522` GO) |
| **`commander-flow`** | `speed-bonus` | `1440` m (`24` h) default `1`-block `P2` sweeps (`2x` override deleted), raids + pre-raid spy ranked above `P1` fillers (`1` reserved raid slot), wake load-order fix (`30` s busy / `60` s filler / `300` s+ idle), optional `operator_quiet_hours_utc`; **marks: raid wait med `<= 5` m / p90 `<= 20` m, `<= 330` pages/run h** | In build (`#532` GO) |
| **`starbase-safety-1`** | `planet-handoff` | `faData` `"enemy"` group parser, `<= 5` m (`30` s under attack) home check while starbases exist, phone alert, cross-planet hub-first `P0` escape (`1` reserved hub slot) + dry-run inspect tool | In build (`#501` GO) |
| **`accelerator-payback`** | `research-law` | Gate + expand `b17` levels strictly by measured shipyard-binding + queue/funding-paced builder payback (ending `254M` M / `508M` K single-colony `b17` stack while `L0 -> L1/L2` colonies pay back) | In build (`#518` GO) |
| **`raid-cargo-2` (`B`)** | `alien-wave` | `12` h shortfall-payback Transmitter (`s3`) sizing, build at idle `b9 >= 8` colony shipyards (not behind hub starbases), launch raids from multi-planet origins | In build after `A2` (`#500`/`#526`) |
| **`target-discovery` (`C`)** | `fleet-specs` | Proven `400 <-> 1` wrap distance (`71` flights exact to `0.1` s), remove `limit = 100`, allocate `>= 50%` of spies to `681` never-spied targets across `G1`–`G8` (`<= 24` h leg) | In build in parallel (`#526`/`#530` GO) |

## Log of the week (UTC, newest last)

- **`2026-11-24 21:28` UTC (`measured`)** — Operator restored `starbase_first_squadron` `0 -> 3` (`config_history` `id = 76` at `21:28:26` UTC), starting the `7`-day zero-hand-changed-settings clock (`G5`).
- **`2026-11-25 00:33`–`03:09` UTC (`measured`)** — Gate 8 stopped automation from `00:33:41` to `03:04:57` UTC (`151.3` min, `4.00` h after Gate 7); a due `50`-system home sweep delayed the first post-gate action by `247` s (`03:09:04` UTC).
- **`2026-11-25 03:22`–`03:29` UTC (`measured` + `estimated` finish minute)** — `Black hole research 2` finished `~03:22` UTC (`1` d `19.0` h after `23 Nov 08:21:56` cancel; `<= 3` d mark met); `Teleportation 1` started `03:25:15` UTC (`id = 9871`; `L2` at `03:54:12`, `id = 9895`); hub `02:380:12` entered `phase = "squadron"` at `55.01` starbases/day (`26.18` min/ship). Operator set January new-universe postponement, `1 Dec` rehearsal account, `.env` specialization, and text-only alert rules.
- **`2026-11-25 03:37`–`04:10` UTC (`measured`)** — `0`–`96` h U31 opening audit (`#412`) and `8`-gate hazard audit (`#416`/`#418`) refuted the reload-batch claim (`8`–`16` sync pages/boot) and measured `~2,932` pages/gate (`~4,000` fleet res/page). Bot ordered `1x s16` (`03:42:34`, `id = 9887`), operator ordered `2x` (`03:53:13`, `id = 9893`) and `24x` (`04:07:32`, `id = 9907`), and the **first Imperial starbase docked by `04:09:56` UTC** (`1` d `18.5` h from `23 Nov 09:38`; `<= 7` d mark met).
- **`2026-11-25 04:21`–`15:45` UTC (`log-2`, `measured`)** — Nine morning/early-afternoon code packages landed (`8ff7e22`..`d25e9f9`); `7` bot sink orders (`9` ships) ran after `09:34`; all `24` ships of `id = 9907` docked together at `~15:29` UTC (`27` docked, `9` queued); `page-cut-1` cut `06:46`–`13:34` pages/run h `629 -> 310` (`-51%`); Gate 9 (`13:34:16`–`13:39:36` UTC, `5` m `20` s) arrived after `3,743` pages (`93.4` s to first action); `page-cut-2` hit `3.0 / 3.3 / 5.0` pages/flight (`spy / transport / recycle`).
- **`2026-11-25 15:54`–`17:17` UTC (`log-2b`, operator setting override & afternoon landings, `measured`)**:
  - **Five more code packages landed (`main = ae2e188`)**: `new-universe-checklist` + `scoreboard-gate-loss` (`e932eb6`, `16:12:51`), `slot-saturation` + `furnace-flipflop` (`77e984b`, `16:29:31`), `low-cap-raids` (`b68dd77`, `16:46:07` — released `945k` raids plus `6k`/`36k` micro-raids, `low-cap-raids-2` in build), `page-cut-3` (`97d6c1c`, `17:01:33`), and `hub-lender-3` (`ae2e188`, `~17:17`). Hub reached **`30` docked Imperial starbases** (`6` queued) and **`198.22M`** `25 Nov` raid loot (`34W / 0L`).
  - **Operator emergency setting change at `17:15:17` UTC (`config_history` `id = 87` at `17:15:14` UTC)**: **`galaxy_block_max_age_minutes` `60 -> 720`** (first hand-changed setting since `24 Nov 21:28:26` UTC; **clean-settings streak restarted at `0.00` d**). Root cause (`#531`/`#532`, `measured`): the `"sweep anyway at 2x max age"` `P1` override **requested by the coordinator in `#450`** + the `60`-min default woke at `15:06` UTC (when persisted `12` h `next_home_sweep_due_ts` expired with `365 / 400` systems `>= 120` min old) and looped forever (`40 × 10`-system blocks took `125` min > `120` min: `39` blocks, `193` systems in hour `15`, `170` in hour `16`, `68` in `17:00`–`17:15`, `~180` pages/h, `0.00M` debris; `48` h re-scan yield = `230` res/page vs `1,500`–`1,900` page cost), deferring ticks `22`–`36` (`17:05`–`17:10`) and leaving **`10` ready `P2` `ATTACK`s unlaunched at `17:12` UTC** (`24` h raid ready->launch wait measured at **median `32.3` min, mean `89.2` min, p90 `373` min**, compounded by a `loop.py:198` `120` s wake load-order bug). Meanwhile `page-cut-3`'s first live reading already dropped `messages` from `77` to **`~6`–`10` pages/h**. `commander-flow` (`#532` GO: `1440` min default, `2x` override deleted, raid + pre-raid spy ranked above `P1` fillers, `30` s busy wake; marks `<= 5` m med / `<= 20` m p90 raid wait, `<= 330` pages/run h) will replace the rule, after which the live setting returns to the new default.
