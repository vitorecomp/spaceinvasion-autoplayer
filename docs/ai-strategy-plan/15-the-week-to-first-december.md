# The week to 1 December: steady starbases, page discipline, and the new-account rehearsal

**Status: active week plan (`2026-11-25`, updated `15:45` UTC; `main` = `d25e9f9`).** On `2026-11-25`, `Black hole research 2` finished around `03:22` UTC (`1` d `19.0` h after cancelling `Mining technology 14`), the first Imperial starbase docked by `04:09:56` UTC (`1` d `18.5` h after plan start), and the `24`-ship batch order arrived all at once around `15:29` UTC — **`27` Imperial starbases are now docked at hub `02:380:12`** with **`9` more queued** (`36` ships ordered across `10` orders: `1x` bot at `03:42`, `2x` + `24x` by hand at `03:53` and `04:07`, and `7` automatic bot orders = `9` ships since `09:34` UTC; `0` operator orders since `04:07` UTC). Nine code packages landed on `main` today (`8ff7e22` through `d25e9f9`), cutting page views from `629` to `310` per running hour (`page-cut-1`) and reducing initial `page-cut-2` flights to `3.0 / 3.3 / 5.0` pages (`spy / transport / recycle`). Gate 9 (`13:34:16`–`13:39:36` UTC) was cleared in `5` min `20` s after `3,743` pages (`10.49` h after Gate 8; `93.4` s to first action). Zero settings have been changed by hand since `24 Nov 21:28` UTC (`0.76` d). All times are UTC.

## In short

- The new universe start moved to January, giving this rehearsal account until 1 December to finish every rule.
- After that date the bot will move to a fresh rehearsal account to prove full unattended play.
- Twenty-seven Imperial starbases are now docked at the hub, and nine more are queued from automatic bot orders.
- First-round page cuts halved page views to 310 per running hour, and direct galaxy spies now take three pages.
- Message folder cuts will push hourly page views below 220 once the third page-cut package lands.
- An anti-bot gate at midday lasted 5 minutes after thousands of pages, while recovery still took over a minute.
- Nine code packages landed today, covering rubble events, page pricing, Teleporters, environment specialization, speed-bonus alerts, and opening search.
- Three assistant errors occurred today, including a halted harvest floor, a quota outage, and a live furnace toggle loop.
- A single furnace rule with a 60 minute cooldown will stop that toggle loop and smelt idle Pig iron once it lands.
- Slot saturation and hub lender updates will stop excess Fleet base builds and lend idle Kryptonite once those packages land.
- No setting is changed by hand to correct the bot, while named experiment switches are listed separately.
- New reviews will check hub starbase safety and raid limits before the fresh account starts on 1 December.

## Timeline, user decisions, and operating rules (`2026-11-25` to `2026-12-01`)

1. **Schedule (`25 Nov` operator decision)**: the target new universe was postponed to **January**. Universe 31 remains the live proving ground through **`2026-12-01`**; on **`2026-12-01`** the bot will move to a **new rehearsal account** to validate unattended cold start through starbase production end to end.
2. **Single-package landings (reload-batch hypothesis refuted)**: measured page-ledger data proved an API hot reload costs `0` pages at process boot and **`8`–`16` sync pages** on its first live tick (`< 8%` of `Span->G8`), while `Span->G7` (`6.83` h, `3,208` pages incl. `512` stepper loads = `470` pages/h) had **only `1` boot**. Verified packages land individually as they pass gates (`9` code landings today).
3. **No setting changed by hand to correct the bot (experiment switches & early `25 Nov` ship orders listed openly)**:
   - **Settings**: since restoring `starbase_first_squadron` `0 -> 3` at **`2026-11-24 21:28:26` UTC** (`config_history` `id = 76`, measured), **`0` settings have been changed by hand to correct the bot** (`0.76` d elapsed; `48` boot-time schema hydrations separated by `scripts/mission_scoreboard.py`). Planned experiment switches named on this page (such as switching `solar_cells_mode` to `"trial"`) will be recorded separately in the log rather than hidden.
   - **Starbase orders (`25 Nov`, `measured` in `action_history`)**: `10` executed `BUILD_SHIP s16` orders (`36` starbases total) — `03:42:34` `1x` by bot (`id = 9887`), `03:53:13` `2x` (`id = 9893`) and `04:07:32` `24x` (`id = 9907`) by the operator before `page-cut-1` ranked ship orders up, and **`7` automatic bot orders = `9` starbases** since `09:34:59` UTC (`2x, 1x, 1x, 1x, 2x, 1x, 1x` across `id = 10145..10430`; `0` operator orders since `04:07:32` UTC). Note: commander and operator `build_ship` rows share `source = "api"` in `action_history`; attribution of `9893` and `9907` is from the coordinator's live scratch log.
4. **Environment-only specialization & one-way alert privacy (`live` on `main`)**:
   - **Specialization (`91b2aab`, live)**: configured strictly via `.env` (`SPACEINVASION_SPECIALIZATION`), never by mutable runtime settings.
   - **Alerts (`4fc3a99` + `e7986e7`, live)**: strictly **one-way text alerts** — CAPTCHA images are never sent to the phone, and open-gate alerts now include the live `x20` speed-bonus deadline when points remain.

## Five goals and marks for `2026-12-01`

### G1 — Starbases flow without shipyard stalls or duplicates

- **Live status (`measured` at `15:41` UTC, `plan_eval_samples` `id = 1076`)**: **`27` Imperial starbases docked** at hub `02:380:12`, **`9` queued** (`~4.0` h), `0` duplicate orders, `0.00` h idle-funded shipyard time after `04:07` UTC, and `7` consecutive autonomous top-up orders (`9` ships) placed by the bot since `09:34:59` UTC after `3afb56c` (single-order squadron) and `c18b6f0` (`BUILD_SHIP` pick rank) landed.
- **Whole-order delivery mechanic (`measured` at `~15:29` UTC)**: between `15:25:10` (`sample 1072`: `docked = 3, queued = 10`) and `15:30:30` UTC (`sample 1073`: `docked = 27, queued = 9`), all **`24` ships** of `id = 9907` docked at once — SpaceInvasion's shipyard delivers an entire multi-ship batch only when the whole batch finishes, whereas the order ledger's `queued` estimate counts down ship by ship (`near a deadline, smaller orders dock sooner than one large batch`).
- **Next for G1**: stop the `Fleet base` (`b10`) Metal leak (`slot-saturation`), smelt `46.8M`–`53.1M` idle colony Pig iron (`furnace-flipflop`, target `>= 1.8M` Metal/h) so hub Metal stops restricting orders to `1`–`2` ships at a time, and verify hub `P0` escape / defence rules (`starbase-safety`).

### G2 — Cut page burn to `<= 220` pages/running hour and recover from gates in `< 60` s

- **Live status (`measured`)**:
  - **`page-cut-1` (`c18b6f0`, live `06:46:47` UTC)**: cut page burn on `25 Nov` by **`51%`**, from **`629` pages/running hour** (`03:05`–`06:46` UTC; `galaxy` `135`/h) down to **`310` pages/running hour** (`06:46`–`13:34` UTC; `297`/h excluding `+90` preflight galaxy double-count; `galaxy` `< 16`/h; `0` sweeps before first post-gate action).
  - **Gate 9 (`13:34:16`–`13:39:36` UTC, `measured`)**: arrived **`10.49` h** and **`3,743` pages** after Gate 8 (vs `4.00` h before `page-cut-1`), lasted **`5` min `20` s** (`0.09` h), and ran its first action (`id = 10346` `TRANSPORT`) **`93.4` s** after `"Solved"` (down from `247` s on Gate 8, still above `< 60` s because `GET /state` cleared `fast_resume` early and triggered a `29.6` s `3`-page snapshot sync).
  - **`price-per-page` (`304435f`, live `14:35` UTC)** & **`page-cut-2` (`a90c97f` / `e7986e7`, live `14:49:47` UTC)**: first `21` minutes (`16` actions, `0` failures/fallbacks) cut per-flight pages to **`SPY = 3.0`** (was `5.6`, via 2D Galaxy spy bar; first probe `14:58:49` UTC -> `13.8M` Spice-eq report stored `15:03:23` UTC), **`TRANSPORT = 3.3`** (`20` pages / `6` flights; `3.67` over `12` flights by `15:35`, was `5.6`, switching planet directly on `internalFleet`), and **`RECYCLE = 5.0`** (was `6.5`).
- **Remaining gap (`page-cut-3` + `furnace-flipflop`, in build)**: in `06:46`–`13:34` UTC, `messages` still burned **`75` pages/running h** (`511` pages: `216` `fleet_return` + `21` `fleet_transport` expands with zero consumers) and `throttle_building` burned **`32` pages/running h** (`363` pages today). Once `page-cut-3` and `furnace-flipflop` land, `messages <= 25/h`, `throttle <= 3`/planet/day, persisted `pages_since_previous_gate`, and `< 60` s post-gate resume will target **`<= 220` pages/running hour**.

### G3 — No idle builders (`< 10%` resource-wait share per colony)

- **Live status (`measured`)**: `pig-iron-value` (`8b14051`, live `05:51` UTC) cut Pig-iron shortfalls from `50%` (`00:00`–`04:11` UTC) down to **`6%`** (`06:46`–`13:34` UTC; `18%` full-day), but `06:46`–`13:34` UTC builder wait stood at **`18.9%`** (`15.6%` full-day, `8` colonies `>= 10%`) with **`66%` waiting on Kryptonite** and `19%` on Metal while `17.0M` K sat unlendable at the hub and furnaces left `46.8M`–`53.1M` Pig iron unsmelted.
- **Next (`hub-lender-3` + `furnace-flipflop`, in build)**: once `hub-lender-3` lands, hub reserves will scale to actual `12` h Metal-bound consumption (`24` h replay: `+5.65M` K lent, `+45.2` builder-hours unblocked, `0` starbases delayed); once `furnace-flipflop` lands, colonies will smelt all Pig iron above upcoming build needs whenever `w_1 > 2 * w_0`.

### G4 — Weekly events, page-aware flights, Solar trial, and Teleporter experiment

- **Live on `main`**: `event-rubble` (`4a31351`: `internalUniverse` weekly calendar, `<= 24` h outbound cap, `Rubblefields` `100`-full-field mode ready for `27 Nov`–`3 Dec`, `harvest_floor_r_hi_share = 0.0` default), `price-per-page` (`304435f`: rolling `7` d page-cost floor on non-event `RECYCLE`), and `teleporter-experiment` (`944af57`: `teleporter_pair_auto = true`, daily particle charge status, dry-run-default `teleporter_inspect` / `teleporter_jump`, spy alias `Teleporter -> b18`; `Teleportation` research progressing toward `L6`).
- **Next**: run the named `solar_cells_mode = "trial"` single-planet experiment once `page-cut-3` / `furnace-flipflop` settle, and run the watched `1`-jump Teleporter test once `r14 = 6` + `b18` pair finish.

### G5 — Ready for the `2026-12-01` new rehearsal account (`<= 30` h first `s8`, `<= 60` h planet limit)

- **Live on `main`**: `specialization-env` (`91b2aab`), Stage A `opening-fixes` (`f434f31`: tutorial never suppresses economy/research, `r4 -> 8` lock before non-prereqs, positive-energy & `Metal >= 5,000` homeworld guards, fleet-slot hardening), and Stage B `opening-search` (`d25e9f9`: `0`–`96` h Universe 31 replay within **`5.5%`** error, `opening_table.json` projecting **`17.1` h / `54.6` h** at `11` planets and **`16.9` h / `52.8` h** at `14` planets on `20x`, inert on Universe 31 and enabled automatically on fresh `autonomous` DBs).
- **In landing queue**: `new-universe-checklist` (`c5a5ae1`: updated `docs/manual.md` §3 operator checklist + honest unproven-items list + read-only `scripts/opening_progress.py`). Clean-settings streak: **`0.76` / `7.0` days** (`0` hand changes since `24 Nov 21:28:26` UTC).

## Landings of `2026-11-25` on `main` (UTC, in order)

| # | Hash (`main`) | Reload / Land UTC | Package (`owner`) | Live effect verified |
|---|---|---|---|---|
| 1 | `81e0e88` | `~03:45` (docs) | `docs-page-15` (`game-stats`) | Initial week plan + page 14 post-unlock updates |
| 2 | `8ff7e22` | `04:21` (CLI) | `mission-scoreboard` (`game-stats`) | Read-only `scripts/mission_scoreboard.py` (`G1`–`G5` + gate/page cost) |
| 3 | `d00d863` | `04:32` (docs) | `docs-page-15-log-1` (`game-stats`) | First starbase dock (`04:09:56`), per-page hazard, `log-1` |
| 4 | `91b2aab` | `04:45:34` (`031651ed`) | `specialization-env` (`synth-nodes`) | `.env` `SPACEINVASION_SPECIALIZATION` + guarded `specialization_spend` |
| 5 | `4a31351` | `05:14:50` (`2166d7c3`) | `event-rubble` (`fleet-specs`) | `internalUniverse` calendar, `24` h recycle cap, `Rubblefields` mode (`floor = 0.0`) |
| 6 | `3afb56c` (`+8b14051`) | `05:51:45` (`f85bf79e`) | `pig-iron-value` + `1`-order squadron (`research-law`) | Pig-iron shortfalls `50% -> 6%`, `30` m dispatch delay, `1`-batch squadron; **caused furnace flip-flop** |
| 7 | `f434f31` | `06:06:43` (`5749c5d5`) | `opening-fixes` Stage A (`planet-handoff`) | Non-blocking tutorial, `r4 -> 8` first, HW energy/Metal guards, parallel `s8` |
| 8 | `c18b6f0` | `06:46:47` (`a8305c94`) | `page-cut-1` (`speed-bonus`) | Pages/run h **`629 -> 310` (`-51%`)**, `galaxy` `135 -> < 16`/h, `7` bot starbase orders placed |
| 9 | `10438c0` (`+944af57`, `304435f`) | `14:35:36` (`7a0548c9`) | `teleporter-experiment` + `price-per-page` + `test-clock-fix` (`alien-wave`, `fleet-specs`, `planet-handoff`) | Auto `b18` L1 pair rule & tools, rolling `7` d non-event recycle page floor, `9` test clock fixes |
| 10 | `e7986e7` (`+a90c97f`) | `14:49:47` (`0d380d89`) | `page-cut-2` + `speed-bonus-phone` (`menu-dump`, `synth-nodes`) | `SPY` `3.0`, `TRANSPORT` `3.3`, `RECYCLE` `5.0` pages/flight (`0` fallbacks); `x20` phone alerts |
| 11 | `d25e9f9` | `15:37:48` (`d0efd422`) | `opening-search` Stage B (`planet-handoff`) | `5.5%`-error U31 replay + `opening_table.json` (`16.9` h `s8`, `52.8` h `14` planets; inert on U31) |

## Assistant errors and live findings of `2026-11-25`

### Assistant errors today

1. **Wrong `0.10 * R_hi` harvest-floor design (`#408`/`#409`, caught by `#425` replay before landing)**: at empire `R_hi = 297,847` res/h, `0.10 * R_hi` would have rejected **`138` of `139` recycle launches** (`~4M` res/day lost for `~19` pages/h saved in a page-bound, not slot-bound, regime). Landing of `56a9dd4` was stopped and replaced by `4a31351` (`harvest_floor_r_hi_share = 0.0` default).
2. **Coordinator offline `06:47`–`13:41` UTC (`~7` hours, model quota exhaustion)**: five completed worker packages (`944af57`, `304435f`, `f435fa2`, `8410ad4`, `61ff86a`) waited unmerged while live play ran unmonitored.
3. **`pig-iron-value` (`3afb56c`, `05:51` UTC) landed without a furnace dead band or unified precedence**: `THROTTLE_BUILDING` jumped from `2`–`8`/h to bursts up to `26`/h, toggling `02:379:06`'s Blast furnace **`30` times** in `4.4` h (`06:22`–`10:45` UTC), hub `02:380:12` **`20` times** (`16` in `10:00`–`13:32`), and `02:381:05` **`13` times** (`363` `throttle_building` pages on `25 Nov`), alternating `"step already has enough Metal -> 0%"` with `"surplus Pig iron -> 100%"`. Fix in build (`furnace-flipflop`).

### Live findings in work

- **Fleet base (`b10`) proportional-loot leak (`slot-saturation`, in build)**: AI-Planner rollout scaled raid loot linearly with fleet slots (`attacks_per_slot_per_hour = 0.0303`), building **`31` `Fleet base` levels = `30.7M` Metal + `7.7M` K + `12.3M` S** (`~10`–`11` starbases; `34` builds = `51.2M` Metal through `15:44` UTC) even though `0` of `13` colonies ever hit high-value slot saturation (`high` mean `15.7`–`17.2`, peak `24`–`26` of `122`–`136` slots). Next proportional assumption queued for design after `slot-saturation`: `Microsystem accelerator` (`b17`) speed-weight spend (`38.7%` of new plan = `255M` M / `510M` K) vs `55`/day existing hub shipyard capacity against `~31`–`33`/day income.
- **Metal-bound empire & underused Blast furnaces (`furnace-flipflop`, in build)**: `46.8M`–`53.1M` Pig iron sat idle across colonies while empire Metal fell to `5.1M`–`5.6M` (hub `1.3M` M vs `17.0M` K and `25.0M` S, shrinking hub orders to `1`–`2` starbases) and furnaces used only `0.57M`–`1.55M` of `1.6M`–`2.27M` Metal/h (`3.4`–`8` of `14` on = `7`–`12` starbases/day of unsmelted Metal while `w_1 = 1.0 > 2 * w_0 = 0.49`).
- **Hub Kryptonite & Spice locked by static `28`-starbase reserve (`hub-lender-3`, in build)**: `combat.hub_lender` held `84M` M / `56M` K / `14M` S (`lendable K = 0` on `17.0M` hub K) while `1.3M` Metal bound `12` h starbase output, raids delivered `4x` more K per Metal than `3:2:0.5`, and colonies waited `18.9%` of builder time (`66%` on K). Also `2` of `5` loans saw a convoy within `6` h (`1` h cooldown mismatch).
- **One-way recycler (`s11`) `STATION` loop (`hub-lender-3`, in build)**: `31` `STATION` flights in `12` h (`18`–`70x s11`, `110` pages in `6.8` h; `02:379:04` received `6` and sent `3`, `76%` re-stationed `< 4` h, `25k` res earned) because `transport_station.py` checked docked `s11 < 2` while ignoring `s11` in flight.
- **Messages = `75` pages/running hour (`511` pages in `6.8` h; `page-cut-3`, in build)**: `216` `fleet_return` + `21` `fleet_transport` expands had zero consumers; header year `2026` misparsed as `unread.fleet`; `pages_since_previous_gate` reset across reloads (`2,043` vs `3,743`); `+90` preflight `open_galaxy` rows double-counted in scoreboard stepper add-on; post-gate `fast_resume` cleared before action `#1` (`93.4` s).
- **Wall-clock date-bomb test (`10438c0`, landed)** & **speed-bonus (`x20`) phone alerts (`e7986e7`, landed)**: fixed `9` expiry tests (`±365` d verified) and wired `< 8` h `x20` alarms + gate deadline reminders to the phone.

## Scoreboard readings (`2026-11-23` to `2026-11-25 15:45` UTC)

Measured read-only via `scripts/mission_scoreboard.py` (with per-day gate losses valued at the 3-day window's running income rather than partial-day loot landing spikes). Across the `5`-gate page-ledger window (`G5`–`G9`, `15,105` pages incl. `+2,057` stepper = `3,021` pages/gate; `n = 4` complete spans = **`3,134` pages/gate**; `2.55` h mean / **`0.78` h median** stop): `1` page = `6,778` fleet / `14,096` total res at mean stop (`1,992` fleet / `4,142` total at `0.78` h median stop).

| Metric / Goal mark | `2026-11-23` (`24.0` h, `17.3` h run) | `2026-11-24` (`24.0` h, `14.1` h run) | `2026-11-25` (`00:00`–`15:45`, `12.7` h run) | `1 Dec` mark & status |
|---|---|---|---|---|
| **G1 — Starbases** (`ordered / finished / docked`, queue, idle-funded h) | `0 / 0 / 0` (`waiting_research`), `0.00` h | `0 / 0 / 0` (`waiting_research`), `0.00` h | **`36 / 27 / 27`** (`queued 9`, `sink`), `0.04` h (`0.00` h since `04:07`) | **`27` docked**, `7` bot orders (`9` ships) since `09:34`; Metal inflow next |
| **Raids & loot** (won loot, `W / L`, `ATTACK` launches) | `17.93M` (`35W / 6L`, `38` launches) | `117.03M` (`38W / 0L`, `45` launches) | **`184.46M`** (`32W / 0L`, `24` launches; `5.76M`/win) | Main starbase income -> `raid-ceiling` review |
| **G3 — Builder waits** (`wait_share`, `+inbound`, colonies `>= 10%`, worst colony & top shortfall) | `26.7%` (`+11.8%`), `11` cols `>= 10%`, `02:381:05` `55%` (`K 63%`) | **`4.0%`** (`+14.4%`), `2` cols `>= 10%`, `02:381:08` `18%` (`Pig 34%`) | `15.6%` (`+12.2%`), `8` cols `>= 10%`, `02:381:07` `42%` (`K 55%, M 23%, Pig 18%`) | `< 10%` per colony -> `hub-lender-3` + `furnace-flipflop` |
| **G2 — Pages by purpose** (total, `/run h`, `+stepper`, top consumers) | `4,509` (`261`/run h, `+960` stepper): `galaxy 970, state 879, messages 746, build 427` | `6,168` (`438`/run h, `+882` stepper): `messages 973, build 913, transport 900, galaxy 896` | `4,772` (`376`/run h day blend; **`629 -> 310`/run h** after `06:46`): `messages 1,006, transport 837, galaxy 692, spy 452, state 390, throttle 363` | **`<= 220`/run h** -> `page-cut-2` (live `14:49`) + `page-cut-3` + `furnace-flipflop` |
| **G2 — Gates & stops** (`det / clr`, stopped h, `"Solved" -> 1st act`, window-rate lost fleet / total) | `1 / 1`, `0.78` h, `290` s, `5.71M / 12.32M` | `2 / 2`, `9.37` h (incl. `9.35` h G6), `255` s, `68.77M / 148.36M` | `2 / 2`, `2.61` h (`G8` `2.52` h / `247` s; **`G9` `0.09` h / `93` s**), `19.16M / 41.34M` | G9 solved in `5m 20s`; `< 60` s resume -> `page-cut-3` |
| **Slots by class** (`high / low` of `max_slots`, `low_cap`, top mission means) | pre-yardstick (`recycle 84.2, attack 11.0, transport 8.0`) | `15.8` (pk `26`) / `60.1` (pk `88`, cap `81`) of `122` (`rec 44.5, tr 18.2, att 10.7`) | `15.7` (pk `24`) / `75.1` (pk `88`, cap `61`) of `136` (`rec 52.4, tr 23.1, att 11.4, st 2.8`) | `price-per-page` live (`14:35`); `s11` station loop -> `hub-lender-3` |
| **Hub loans & convoys** (`loans` + `<= 6` h returns, `convoys`, `other` transports) | `0` loans, `2` convoys (`2.30M`), `96` other | `0` loans, `60` convoys (`48.45M`), `104` other | `5` loans (`1.05M`, `2` `< 6` h), `40` convoys (`23.12M`), `120` other | K lending + per-resource `6` h guard -> `hub-lender-3` |
| **G5 — Settings changed by hand to correct the bot** (streak from `24 Nov 21:28:26` UTC) | `5` (`merchant_auto`, `alien_warship_auto`, `allow_synth_nodes`, ...) | `2` (`starbase_first_squadron` `3 -> 0 -> 3`) | **`0` (`0.76` d clean streak; `48` boot hydrations ignored)** | **`7.0` clean days** by `2026-12-01 21:28` UTC |

## Packages in build (`2026-11-25 15:45` UTC)

| Package | Owner | Target mark | Stage |
|---|---|---|---|
| **`slot-saturation` + `furnace-flipflop`** | `research-law` | `0` non-binding `b10` builds (`867M` horizon Metal saved); single furnace rule (`w_1 > 2 * w_0` + Pig look-ahead, `60` m cooldown) -> `<= 3` toggles/planet/day & `>= 1.8M` Metal/h | Final gates on `d25e9f9` (`#489`/`#490`) |
| **`new-universe-checklist`** | `planet-handoff` | Updated `docs/manual.md` §3 `1 Dec` operator checklist + honest unproven list + `scripts/opening_progress.py` (`4` replay checkpoints) | DONE (`c5a5ae1`), in landing queue |
| **`hub-lender-3` + `s11` station fix** | `fleet-specs` | Input-bound `12` h hub reserve (`+5.65M` K lent in `24` h replay, `0` starbases delayed), per-resource `6` h convoy holdback, and `owned_s11` + `6` h cooldown ending the `31`-flight `STATION` loop | In build (`#477` GO) |
| **`page-cut-3`** | `speed-bonus` | Ordinary-click messages (`<= 25` pages/run h, `0` `fleet_return`/`fleet_transport` opens, batched deletes, `2026` year parse fix), persisted `pages_since_previous_gate`, scoreboard `+90` stepper fix, and `< 60` s post-gate resume | In build (`#479` GO) |
| **`scoreboard-gate-loss`** | `game-stats` | Value per-day gate stop losses at window running income instead of partial-day raid landing spikes | Ready (separate commit with `log-2`) |
| **`starbase-safety`** | `planet-handoff` | Evidence + design (`<= 25` lines): incoming-hostile detection delay, hub `P0` escape fuel/capacity/timing for `27+` starbases, attack-zone & shipyard-queue combat rules | Design (`#493`) |
| **`raid-ceiling`** | `alien-wave` | Evidence + design (`<= 30` lines): `48`–`72` h raid limits (cargo vs lootable, bash/risk/stale/range blocks, refill curve) and Fleeter 2 `[RK]` raid-colony valuation | Design (`#493`) |
| **`b17` speed-weight spend review** | `research-law` | Measure marginal starbases gained per `Microsystem accelerator` (`b17`) level (`38.7%` of horizon spend vs `55`/day hub capacity & `~31`–`33`/day income) | Queued after `furnace-flipflop` (`#471`) |

## Log of the week (UTC, newest last)

- **`2026-11-24 21:28` UTC (`measured`)** — Operator restored `starbase_first_squadron` `0 -> 3` (`config_history` `id = 76` at `21:28:26` UTC), starting the `7`-day zero-hand-changed-settings clock (`G5`).
- **`2026-11-25 00:33`–`03:09` UTC (`measured`)** — Gate 8 stopped automation from `00:33:41` to `03:04:57` UTC (`151.3` min, `4.00` h after Gate 7); a due `50`-system home sweep delayed the first post-gate action by `247` s (`03:09:04` UTC).
- **`2026-11-25 03:22`–`03:29` UTC (`measured` + `estimated` finish minute)** — `Black hole research 2` finished `~03:22` UTC (`1` d `19.0` h after `23 Nov 08:21:56` cancel; `<= 3` d mark met); `Teleportation 1` started `03:25:15` UTC (`id = 9871`; `L2` at `03:54:12`, `id = 9895`); hub `02:380:12` entered `phase = "squadron"` at `55.01` starbases/day (`26.18` min/ship). Operator set January new-universe postponement, `1 Dec` rehearsal account, `.env` specialization, and text-only alert rules.
- **`2026-11-25 03:37`–`04:10` UTC (`measured`)** — `0`–`96` h U31 opening audit (`#412`) and `8`-gate hazard audit (`#416`/`#418`) refuted the reload-batch claim (`8`–`16` sync pages/boot) and measured `~2,932` pages/gate (`~4,000` fleet res/page). Bot ordered `1x s16` (`03:42:34`, `id = 9887`), operator ordered `2x` (`03:53:13`, `id = 9893`) and `24x` (`04:07:32`, `id = 9907`), and the **first Imperial starbase docked by `04:09:56` UTC** (`1` d `18.5` h from `23 Nov 09:38`; `<= 7` d mark met).
- **`2026-11-25 04:21`–`15:45` UTC (`log-2`, `measured`)** — Full day review:
  - **Nine code packages landed on `main`**: `mission-scoreboard` (`8ff7e22`, `04:21`), `specialization-env` (`91b2aab`, `04:45`), `event-rubble` (`4a31351`, `05:14`), `pig-iron-value` + `1`-order squadron (`3afb56c`, `05:51`), `opening-fixes` (`f434f31`, `06:06`), `page-cut-1` (`c18b6f0`, `06:46`), `teleporter-experiment` + `price-per-page` + `test-clock-fix` (`10438c0`, `14:35`), `page-cut-2` + `speed-bonus-phone` (`e7986e7`, `14:49`), and `opening-search` (`d25e9f9`, `15:37`).
  - **Starbase milestone**: the bot placed **`7` autonomous sink orders (`9` starbases)** between `09:34:59` and `15:15:30` UTC (`0` operator orders after `04:07`), and at **`~15:29` UTC** (`sample 1073` at `15:30:30` UTC) all `24` ships of `id = 9907` delivered together — **`27` Imperial starbases docked** at hub `02:380:12` with **`9` queued** (`36` ordered total).
  - **Pages & Gate 9**: `page-cut-1` cut page rate **`629 -> 310`/running h** (`-51%`); **Gate 9** (`13:34:16`–`13:39:36` UTC, `5` min `20` s) arrived after `10.49` h and `3,743` pages (`93.4` s to first action); `page-cut-2`'s first `21` minutes (`0` fallbacks) hit **`3.0 / 3.3 / 5.0` pages/flight** (`spy / transport / recycle`). Raid loot on `25 Nov` (`00:00`–`15:45` UTC) reached **`184.46M`** (`32W / 0L`).
  - **Errors & Wave 2**: stopped the `0.10 * R_hi` harvest floor before landing (`138/139` recycles rejected in replay), lost `06:47`–`13:41` UTC (`~7` h) to coordinator model-quota exhaustion, and caught a `pig-iron-value` Blast furnace flip-flop (`30` toggles on `02:379:06`); launched `furnace-flipflop` + `slot-saturation` (`31` `b10` levels = `30.7M` Metal leak, `46.8M`–`53.1M` Pig iron idle), `hub-lender-3` (`17.0M` hub K locked, `31` `s11` `STATION` flights in a loop), `page-cut-3` (`messages` `75`/run h, `< 60` s resume), `starbase-safety`, and `raid-ceiling`. Hand-changed settings: **`0`** (`0.76` d since `24 Nov 21:28:26` UTC).
