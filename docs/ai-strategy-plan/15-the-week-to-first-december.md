# The week to 1 December: steady starbases, page discipline, and the new-account rehearsal

**Status: active week plan (`2026-11-25`, updated `04:26` UTC; `main` = `8ff7e22`).** On `2026-11-25`, `Black hole research 2` finished around `03:22` UTC (**`1` d `19.0` h** after cancelling `Mining technology 14` on `23 Nov 08:21:56` UTC, beating the `3`-day mark by `29` hours), `Teleportation 1` started at `03:25:15` UTC (`Teleportation 2` at `03:54:12` UTC toward `L6`), `27` Imperial starbases were queued at hub `02:380:12` (`1` by the bot and `26` by hand while ship-order priority fixes are in build; `55.01`/day = `26.18` min/starbase at `Microsystem accelerator 2`), and the **first Imperial starbase docked by `04:09:56` UTC** (**`1` d `18.5` h** after the [page 09](09-mission-automatic-starbase-player.md) mission start, beating the `7`-day mark by `5.2` days, with `26` more queued = `11.32` h). `mission-scoreboard` (`8ff7e22`) is live on `main`; all rule packages below are in build or landing validation. This page is the living plan and daily log from `2026-11-25` to `2026-12-01`. All times are UTC.

## In short

- The new universe start moved to January, giving this rehearsal account until 1 December to finish every rule.
- After that date the bot will move to a fresh rehearsal account to prove full unattended play.
- The initial Imperial starbase finished within 2 days of the mission start, and two dozen more are queued.
- Database checks proved that anti-bot gates follow page volume rather than hot reloads, so finished packages land right away.
- Each loaded page costs thousands of resources in lost raid time, so the page-cut package will halve hourly page burn.
- Ship orders will move ahead of routine galaxy sweeps and minor actions once the page-cut package lands.
- No setting is changed by hand to correct the bot, while named experiment switches are listed separately.
- Builder wait time per colony will stay below 10 percent once the Pig-iron pricing package lands.
- During Rubblefields week the bot will clear 100 full debris fields automatically once the rubble event package lands.
- Planned trials will test orbital Solar cells on one planet and measure Teleporter jumps once the Teleporter package lands.
- The next account will target a colony ship within 30 hours once the opening fixes and search packages land.
- A landed daily scoreboard tracks every goal, and specialization will come from the environment once its package lands.

## Timeline, user decisions, and operating rules (`2026-11-25` to `2026-12-01`)

1. **Schedule (`25 Nov` operator decision)**: the target new universe was postponed to **January**. Universe 31 remains the live proving ground through **`2026-12-01`**, fixing every gap exposed under 14-planet late-game load; on **`2026-12-01`** the bot will move to a **new rehearsal account** to validate unattended cold start through starbase production end to end.
2. **Single-package landings restored (earlier batch hypothesis refuted)**: the `03:29` UTC draft briefly scheduled twice-daily batch landings (`12:00` / `22:00` UTC) on the suspicion that `8` evening hot reloads caused Gates 7 and 8 (`6.83` h and `4.00` h spacing). Measured page-ledger data refuted that suspicion: an API hot reload costs `0` pages at process boot and **`8`–`16` sync pages** on its first live tick (`< 8%` of `Span->G8`'s `1,481` ledger pages), while `Span->G7` (`6.83` h, `2,696` ledger pages + `512` galaxy stepper loads = `3,208` pages, `470` pages/h) had **only `1` boot**. Verified packages therefore land **one at a time as they finish**.
3. **No setting changed by hand to correct the bot (named experiment switches & `25 Nov` ship orders listed openly)**:
   - **Settings**: since restoring `starbase_first_squadron` `0 -> 3` at **`2026-11-24 21:28:26` UTC** (`config_history` `id = 76`, measured), **`0` settings have been changed by hand to correct the bot** (`43` boot-time schema hydrations separated by `scripts/mission_scoreboard.py`). Planned experiment switches named on this page (such as enabling the single-planet `solar_cells_mode = "trial"` run after `page-cut-1` lands) will be listed explicitly in a separate log note rather than hidden or counted as ad-hoc fixes.
   - **Manual starbase orders during unlock watch (`25 Nov`)**: while watching the unlock, the bot placed `1x s16` at `03:42:34` UTC (`id = 9887`, after a `13`-minute wait), and the operator manually issued `2x s16` at `03:53:13` UTC (`id = 9893`, finishing the `3`-ship squadron) and `24x s16` at `04:07:32` UTC (`id = 9907`, matching the exact `24x` `P2` sink batch the bot had listed unexecuted for `14` minutes since `03:53:45`). Note on database provenance: both commander and operator ship orders record `source = "api", command = "build_ship"` in `action_history` (row `9893` lacks `details_json.plan`, whereas row `9907` matched the active `P2` sink plan entry on execution); operator attribution comes from the coordinator's live scratch log.
4. **Environment-only specialization & one-way alert privacy (`25 Nov` operator decisions)**:
   - **Specialization**: will be configured strictly via `.env` (`SPACEINVASION_SPECIALIZATION`, e.g. `fleeter` or `fleeter,miner`) once `specialization-env` lands, never by manual page clicks or mutable runtime settings.
   - **Alert privacy**: anti-bot / CAPTCHA challenge images or screenshots are **never** sent to the phone — notifications remain strictly **one-way text alerts** (`4fc3a99`, live).

## Five goals and marks for `2026-12-01`

### G1 — Starbases flow without shipyard stalls or duplicates

- **What happened at unlock (`measured` in PostgreSQL)**:
  - `Black hole research 2` finished **`~03:22` UTC** (estimated within `03:20`–`03:25` UTC; measured `plan_eval_samples` `id = 924` flipped `waiting_research -> squadron` at `03:25:17` UTC, **`1` d `19.0` h** after `Mining technology 14` was cancelled at `2026-11-23 08:21:56` UTC, `id = 8525` — **mark `<= 3` days MET**).
  - Hub `02:380:12` (`Weapons factory 13`, `Microsystem accelerator 2`) builds at **`55.01` starbases/day** (`26.18` min/ship, measured). The **first Imperial starbase docked by `04:09:56` UTC** (measured `docked = 1, queued = 26, queued_hours = 11.32` h in `plan_eval_samples` `id = 933` at `04:10:05` UTC, **`1` d `18.5` h** after `23 Nov 09:38` UTC — **page 09 mark `<= 7` days MET**).
  - **Three commander/program flaws exposed live**: (a) commander action ranking placed `P1` `BUILD_SHIP` behind every ready `P1` build, research, trade, transport, spy, and throttle, and `P2` `BUILD_SHIP` behind everything else; (b) `50`-system home galaxy sweeps blocked all actions **`~4` of every `~14` minutes** (`13`-min delay on `id = 9887`); (c) `starbase_first_squadron` only listed `1` ship while the hub shipyard was idle, listing nothing from `03:44`–`03:53` UTC while `1` ship sat in the queue.
- **Marks for `2026-12-01`**:
  - Starbases ordered/finished/docked tracked daily; **`0` hours** with an idle qualified shipyard while its planet can fund `>= 1` starbase above `P0`/`P1` reserves; **`0` duplicate orders**; once `page-cut-1` and `pig-iron-value` land, `P1`/`P2` `BUILD_SHIP` will rank ahead of routine fleet/sweep churn and missing squadron ships will be ordered in **one** batch.

### G2 — Cut page burn in half (`~440 -> <= 220` pages/running hour) and recover from gates in `< 60` s

- **Gate-law & page-cost findings (`measured` vs `estimated`)**:
  - **Per-page hazard (`measured` across `8` gates since `21 Nov`, `4` in the page-ledger era)**: pure wall-clock timing is ruled out (`Gate 2` fired `19` min after `Gate 1` during an unthrottled `207`-system sweep burst with `0` actions; doubling page rate from `261`/run h on `23 Nov` to `438`–`611`/run h on `24`–`25 Nov` compressed inter-gate runtime from `13.2`–`14.6` h down to `6.83` h and `4.00` h). Folding in `1,760` previously uncounted `GalaxyStepper` in-place AJAX system loads (`_galaxy_step.py:92`), complete inter-gate spans averaged **`2,932` pages/gate** (`n = 3`: `G6 = 4,090`, `G7 = 3,208`, `G8 = 1,539`; 4-gate ledger window = `2,803` pages/gate across `11,213` pages; **moderate certainty** between memoryless `p ≈ 1/2,900` per page and burst-weighted hazard).
  - **Resource cost of `1` page (`measured` income × stop duration / pages)**: across the ledger window (`7.09M`/run h fleet raids+recycles that halt `100%` during a gate; `15.32M`/run h total incl. mines), gate stops averaged `3.17` h/gate (skewed by pre-webhook `9.35` h overnight `Gate 6`) with a **`1.65` h/gate median** (`2.04` h 8-gate mean; `1.27` h post-webhook `G7`–`G8` mean). At the `1.65` h median stop and `2,932` span pages/gate (operational estimate with mobile push alerts active), each gate loses **`11.7M` fleet resources (`25.3M` total)**, so **`1` page costs `3,995`–`4,003` resources in stopped fleet income (`8,631`–`8,633` in total income)** (raw 4-gate mean incl. `Gate 6`: `8,022` fleet / `17,329` total).
- **Marks for `2026-12-01`**:
  - **Ledger pages per running hour (with every galaxy system load counted) cut from `~440` (`438` on `24 Nov`) to `<= 220`** at the same executed actions/hour (`page-cut-1`: unread-header-gated `messages <= 15/h` vs `54`–`78/h`, action-header-reused `state <= 20/h` vs `42/h`, `galaxy` swept only when system age `> 60` min at `<= 10` systems/tick and never while `P0`/`P1` is ready; plus `price-per-page` flight filter).
  - **`"Solved"` -> first executed action `< 60` s** (`247` s measured after Gate 8), `10`-min post-gate sweep hold, `5` s gate poll, and `pages_since_previous_gate` / `pages_last_hour` shown on the console.

### G3 — No idle builders (`< 10%` resource-wait share per colony)

- **Live baseline (`measured`)**: `24 Nov` cut empire builder resource-wait share from **`26.7%`** (`11` colonies `>= 10%`, Kryptonite `63%` of shortfalls on `23 Nov`) down to **`4.0%`** (`2` colonies `>= 10%`), but Pig iron became `#1` (`34%` of shortfalls on `24 Nov`, **`50%` on `25 Nov` `00:00`–`04:11` UTC** where `02:381:07` waited `56.7%` on Pig iron while `w_0 = 0` under furnace saturation).
- **Marks for `2026-12-01`**:
  - **Builder resource-wait share `< 10%` on every normal colony**.
  - **Once `pig-iron-value` lands**: single Pig iron price `w_0 = max(w_0_smelt, w_0_build)` from builder-hours unblocked (blended across runs and capped whenever `hub_lender.horizon_reserve` needs Metal for starbases) will drive `b1` payback, live + rollout `b2` furnace pause (`2 * w_0 >= w_1`), and Merchant Pig keep, with `transport_dispatch_delay_minutes` lowered `120 -> 30`.

### G4 — Weekly events, page-aware flights, Solar trial, and Teleporter experiment

- **Marks for `2026-12-01`**:
  - **Rubblefields week (`27 Nov`–`3 Dec`, once `event-rubble` lands)**: parse weekly event from `internalUniverse`, clear **`100` full rubblefields** (`<= 24` h outbound leg, single-flight-clearable nearest fields first, Space Pass re-read `<= 1 / 3` h), and enforce `harvest_floor_r_hi_share = 0.10` (`~20k`–`30k` res/h floor) outside the event.
  - **Flight page price (once `price-per-page` lands)**: require non-exempt flights to earn more than their measured page cost (`~6`–`9` pages × `4,003`–`8,633` res/page = `~24k`–`78k` res) alongside slot-hour value, consolidating `~0.5M` convoys into fewer, larger loads.
  - **Orbital Solar-cell trial** (planned experiment switch `solar_cells_mode = "trial"`, to be enabled and logged separately after `page-cut-1` lands) and **Teleporter (`b18`) pair experiment** (once `teleporter-experiment` lands and `Teleportation 6` finishes: auto-build `b18` L1 pair, read daily `50,000`-particle charge rate automatically, and run `1` watched dry-run-default loaded jump).

### G5 — Ready for the `2026-12-01` new rehearsal account (`<= 30` h first `s8`, `<= 60` h planet limit)

- **Universe 31 first `96` h anatomy (`measured` from PostgreSQL, `T0 = 2026-11-15 01:08:33` UTC)**:
  1. Tutorial step `6/11` (`"fight 1/1"`) suppressed economy and research for **`28.4` hours** (`2.38` h -> `30.74` h);
  2. Non-prerequisite research (`Diffusion 1–7`, `Mining 1–8`, `Spy 1–4`) delayed `Rocket engine 8` by **`22.0` hours** (`25.5` h -> `48.0` h);
  3. A free Colony ship (`s8`) sat from **`39.7` h** (`r4 = 8` at `48.0` h) until **`62.7` h** (**`14.6` h lost** across **`32` `internalFleet` aborts** and `4` rate-cap holds), and **`43` Colony ships** were launched (`34` `< 300`-field colonies deleted) to settle `11` planets at **`83.7` h**;
  4. Homeworld held **`Metal < 5,000` for `49.1%` (`21.1` h)** of online `0`–`64` h while Kryptonite piled up (`661k`), and ran **`energy < 0` for `37.6%` (`16.1` h)**.
- **Marks for `2026-12-01` (planning for `14` planets read from `internalUniverse`)**:
  - **First Colony ship launched `<= 30` hours** (vs `62.7` h measured in Universe 31; fight step cleared `<= 6` h once `opening-fixes` lands).
  - **Planet limit reached `<= 60` hours** (vs `83.7` h for `11` planets in Universe 31), once **Stage A `opening-fixes`** and **Stage B `opening-search`** (`EmpirePathSimulator` `0`–`96` h replay within `<= 10%` error by `30 Nov`, else `opening_table_enabled` stays off and Stage A carries `1 Dec`) land.
  - **Cold start with `0` operator API commands** (once `specialization-env` lands, `SPACEINVASION_SPECIALIZATION` in `.env` will spend free points automatically) and **`7` days (`24 Nov 21:28` -> `1 Dec 21:28` UTC) with `0` settings changed by hand to correct the bot** (named experiment switches listed separately).

## Scoreboard readings (`2026-11-23` to `2026-11-25 04:11` UTC)

Measured read-only via `scripts/mission_scoreboard.py` (`8ff7e22`). Galaxy stepper system loads are folded into `galaxy` (`max(0, galaxy_scan_rows - ledger_galaxy)`).

| Metric / Goal mark | `2026-11-23` (`24.0` h, `17.3` h run) | `2026-11-24` (`24.0` h, `14.1` h run) | `2026-11-25` partial (`00:00`–`04:11`, `1.4` h run) | `1 Dec` mark & status |
|---|---|---|---|---|
| **G1 — Starbases** (`ordered / finished / docked`, queue, idle-funded h) | `0 / 0 / 0` (`waiting_research`), `0.00` h | `0 / 0 / 0` (`waiting_research`), `0.00` h | **`27 / 1 / 1`** (`queued 26 = 11.32` h, `sink`), `0.04` h (`13` m wait) | `1`st docked in **`1` d `18.5` h** (`<= 7` d **MET**); `0` h idle -> `page-cut-1` + `1`-order squadron |
| **Raids & loot** (won loot, `W / L`, `ATTACK` launches) | `17.93M` (`35W / 6L`, `38` launches) | **`117.03M`** (`38W / 0L`, `45` launches) | **`63.66M`** (`12W / 0L`, `2` launches) | Supporting hub Metal/Kryptonite/Spice inflow |
| **G3 — Builder waits** (`wait_share`, `+inbound`, colonies `>= 10%`, worst colony & top shortfall) | `26.7%` (`+11.8%`), `11` cols `>= 10%`, `02:381:05` `55%` (`K 63%`) | **`4.0%`** (`+14.4%`), `2` cols `>= 10%`, `02:381:08` `18%` (`Pig 34%`) | `11.4%` (`+11.0%`), `4` cols `>= 10%`, `02:381:07` `57%` (`Pig 50%`) | `< 10%` on **every** colony -> `pig-iron-value` |
| **G2 — Pages by purpose** (total, `/run h`, `+stepper` loads, top consumers) | `4,509` (`261`/run h, `+960` stepper): `galaxy 970, state 879, messages 746, build 427` | `6,168` (**`438`/run h**, `+882` stepper): `messages 973, build 913, transport 900, galaxy 896` | `880` (**`611`/run h**, `+262` stepper): `galaxy 267, messages 155, build 135, transport 122` | **`<= 220`/run h** (galaxy incl.) -> `page-cut-1` + `price-per-page` |
| **G2 — Gates & stops** (`det / clr`, stopped h, `"Solved" -> 1st act`, lost fleet / total) | `1 / 1`, `0.78` h, `290` s, `1.00M / 6.62M` | `2 / 2`, `9.37` h (incl. `9.35` h pre-alert G6), `255` s, `79.42M / 163.21M` | `1 / 1`, `2.52` h, `247` s, `113.76M / 137.92M` | Resume **`< 60` s**; `1` page = **`3,995`–`4,003` fleet / `8,631`–`8,633` total res** (est. at `1.65` h median stop) |
| **Slots by class** (`high / low` of `max_slots`, `low_cap`, top mission means) | pre-yardstick (`recycle 84.2, attack 11.0, transport 8.0`) | `15.8` (pk `26`) / `60.1` (pk `88`, cap `81`) of `122` (`rec 44.5, tr 18.2, att 10.7`) | `17.2` (pk `21`) / `69.2` (pk `82`, cap `67`) of `134` (`rec 53.1, tr 18.1, att 13.5`) | Harvest floor (`0.10 * R_hi`) + Rubblefields mode -> `event-rubble` |
| **Hub loans & convoys** (`loans` + `<= 6` h churn, `convoys`, `other` transports) | `0` loans, `2` convoys (`2.30M`), `96` other | `0` loans, `60` convoys (`48.45M`), `104` other | **`1` loan (`0.04M`, `0` churn)**, **`0` convoys**, `17` other | Low-value convoy spam stopped after `hub-lender-2` |
| **G5 — Settings changed by hand to correct the bot** (count & keys; clean streak from `24 Nov 21:28:26` UTC) | `5` (`merchant_auto`, `alien_warship_auto`, `allow_synth_nodes`, ...) | `2` (`starbase_first_squadron` `3 -> 0 -> 3`) | **`0` (`0.28` d clean streak; `43` boot hydrations ignored)** | **`7.0` clean days** by `2026-12-01 21:28` UTC (named experiment switches listed separately) |

## Packages in build (`2026-11-25`)

| Package | Owner | Target mark | Status / Wanted UTC |
|---|---|---|---|
| **`mission-scoreboard`** | `game-stats` | Read-only daily CLI scoreboard (`G1`–`G5`), galaxy-stepper fold-in, and gate/page resource cost (`8ff7e22`) | **Landed (`8ff7e22`, `25 Nov 04:21` UTC)** |
| **`page-cut-1`** | `speed-bonus` | Ledger pages/run h (galaxy incl.) `~440 -> <= 220` (`messages <= 15/h`, `state <= 20/h`, age-gated sweeps `<= 10`/tick & never when `P0`/`P1` ready); `"Solved" -> 1st act < 60` s; `P1`/`P2` `BUILD_SHIP` ranked first | In build (`25 Nov`) |
| **`pig-iron-value`** (+ squadron in `1` order) | `research-law` | Colony builder wait `< 10%` via unified `w_0` (`b1` payback, live/rollout `b2` pause, Merchant keep, `hub_lender` Metal guard), `dispatch_delay 120 -> 30` min, and `3x s16` squadron in **one** order | In build (`25 Nov` midday) |
| **`event-rubble`** | `fleet-specs` | `internalUniverse` weekly calendar + Rubblefields `100` full fields (`<= 24` h leg, `1`-flight clear, `3` h Space Pass sync) + `harvest_floor_r_hi_share = 0.10` + rejected-candidate counter | DONE (`56a9dd4`, landing; wanted `26 Nov 10:00` UTC) |
| **`price-per-page`** | `fleet-specs` | Flight value/page vs rolling `4,003`–`8,633` res/page cost (48–72 h DB replay & per-flight page sequence first; `< 5%` rejected kinds left untouched) | GO — DB replay first (`#422`) |
| **`opening-fixes` (Stage A)** | `planet-handoff` | Fight tutorial cleared `<= 6` h without suppressing economy/research; `r4 -> 8` first; fix `32` fleet aborts; HW positive energy & `Metal >= 5,000`; parallel `s8` + position `>= 300`-field share (`1st s8 <= 30` h, cap `<= 60` h) | In build — **wanted `27 Nov 10:00` UTC** |
| **`opening-search` (Stage B)** | `planet-handoff` | `EmpirePathSimulator` `0`–`96` h U31 replay (`<= 10%` error on `4` checkpoints) + offline search -> `opening_table.json` (`opening_table_enabled`) | After Stage A — **wanted `30 Nov` UTC** |
| **`teleporter-experiment`** | `alien-wave` | `teleporter_pair_auto` (`b18` L1 on hub + first `b17 >= 2` colony once `r14 >= 6`), daily `50,000`-particle charge reading, dry-run-default `teleporter_inspect` / `teleporter_jump`, spy alias fix (`Teleporter -> b18`) | In build (`25 Nov`) |
| **`specialization-env`** | `synth-nodes` | `.env` `SPACEINVASION_SPECIALIZATION` ordered path list, daily/milestone `internalSpecs` read, single-candidate verified `SPECIALIZATION_SPEND` (`0` manual clicks on `1 Dec`) | In build (`25 Nov`) |

## Log of the week (UTC, newest last)

- **`2026-11-24 21:28` UTC (`measured`)** — Operator restored `starbase_first_squadron` `0 -> 3` (`config_history` `id = 76` at `21:28:26` UTC), starting the `7`-day zero-hand-changed-settings clock (`G5`). Subsequent `config_history` rows (`77`–`80`) were boot-time default hydrations only.
- **`2026-11-25 00:33`–`03:09` UTC (`measured`)** — Gate 8 stopped automation from `00:33:41` to `03:04:57` UTC (`151.3` min, `4.00` h after Gate 7). Immediately after Resume, a due `50`-system home sweep ran for `4` minutes and delayed the first executed action to `03:09:04` UTC (`247` s post-clear).
- **`2026-11-25 03:22`–`03:29` UTC (`measured` + `estimated` finish minute)** — `Black hole research 2` completed around `~03:22` UTC (estimated within `03:20`–`03:25` UTC; measured **`1` d `19.0` h** after cancelling `Mining technology 14` on `23 Nov 08:21:56` UTC, `id = 8525`, beating the `3`-day mark). `Teleportation 1` started at `03:25:15` UTC (`id = 9871`; `Teleportation 2` followed at `03:54:12` UTC, `id = 9895`), and `plan_eval_samples` `id = 924` (`03:25:17` UTC) entered `phase = "squadron"` at hub `02:380:12` (`b9 = 13, b17 = 2`, measured `55.01` starbases/day = `26.18` min/ship). Operator set the week's boundaries: new universe postponed to January, Universe 31 until `1 December` then a new rehearsal account, specialization in `.env`, and never send CAPTCHA images to the phone.
- **`2026-11-25 03:37`–`04:04` UTC (`measured` + `estimated` hazard/page cost)** — Two database investigations reshaped the week:
  1. **U31 `0`–`96` h opening audit (`planet-handoff`, `#412`, `measured`)**: tutorial fight step `6/11` blocked builds/research `28.4` h, other research delayed `Rocket engine 8` by `22.0` h, `32` fleet-page aborts held the first `s8` `14.6` h (`39.7` h -> `62.7` h), `43` `s8` launches were needed for `11` `300+`-field planets (`83.7` h), and homeworld Metal stayed `< 5,000` for `49.1%` of online time -> launched `opening-fixes` (`<= 30` h / `<= 60` h marks) + `opening-search`.
  2. **8-gate hazard & page-cost audit (`game-stats`, `#416` & `#418`)**: measured boot sync cost is only `8`–`16` pages (`< 8%` of `Span->G8`) while 1-boot `Span->G7` burned `3,208` pages (`470`/h incl. `512` uncounted `GalaxyStepper` system loads), refuting the reload-batch hypothesis and establishing a probabilistic per-page hazard (`2,932` measured pages/gate across `n = 3` complete spans; estimated **`3,995`–`4,003` fleet res/page** and **`8,631`–`8,633` total res/page** at `1.65` h median gate stop) -> single-package landings restored and `speed-bonus` pivoted to `page-cut-1` (`~440 -> <= 220` pages/run h).
- **`2026-11-25 03:42`–`04:10` UTC (`measured` DB rows + coordinator scratch-log attribution)** — Hub `02:380:12` queued **`27` Imperial starbases** and **docked the first**:
  - `03:42:34` UTC (`action_history` `id = 9887`): bot ordered `1x Imperial starbase` (`P1` squadron `0/3`), `13` minutes after becoming ready (`~03:29` UTC) due to lower `BUILD_SHIP` pick priority and a `4`-minute galaxy sweep;
  - `03:53:13` UTC (`id = 9893`): operator ordered `2x Imperial starbase` by hand (completing the first squadron -> `phase = "sink"` at `03:55:39` UTC, `sample 930`, after the 1-by-1 squadron rule listed nothing during `03:44`–`03:53` while `1` ship was building);
  - `04:07:32` UTC (`id = 9907`): operator ordered `24x Imperial starbase` by hand — the exact `24x` batch the bot's `P2` sink rule had listed since `03:53:45` UTC (`0.9 h -> 11.4 h of 12 h horizon`) without executing for `14` minutes behind higher-ranked actions;
  - **`04:09:56` UTC (`measured` in `plan_eval_samples` `id = 933` at `04:10:05` UTC)**: **first Imperial starbase docked** at hub `02:380:12` (`docked = 1`, `queued = 26` = `11.32` h, `stock_starbases = 0.0`), meeting the `7`-day mission mark in **`1` d `18.5` h**; shipyard pick-order and single-order squadron fixes folded into `page-cut-1` and `pig-iron-value`.
