# Understand the game by 31 December, then start a new account

**Status: active plan (`2026-11-27`, updated `07:11` UTC; `main` = `a9b60f7e`).** This page replaces [page 15](15-the-week-to-first-december.md). The operator, at `06:01` UTC on `26 Nov`: "this universe will be kept running, it will not end by December 31; this date is our deadline to understand the game, and go to a new account. Maybe I will keep this account as well just for fun." On `27 Nov` (`06:52` UTC) he confirmed keeping this universe alive for the late game. A new test universe is planned for Q2 2027, and his instruction was "act as calm as you want to validate everything for the mid and end game". So **31 December is a deadline for understanding the game, not the end of this account**. Page `17` will follow the ranked `research-value` study. All times are UTC unless marked local (UTC−3).

## In short

- The account keeps running after 31 December, which is now the deadline for understanding the game.
- The coordinator first read the deadline as the end of the universe and corrected it three hours later.
- On 27 November the operator confirmed keeping this account alive for the late game alongside a second account.
- Each behaviour change lands alone and is judged for a day against a forecast its author posted before landing.
- Every enemy attack wave since crossing 500,000 points was recalled before impact, with zero defender losses.
- Escapes struggled overnight with message stalls and full colony slots until fast local dispatch landed on 27 November.
- Hub standing saves now carry surplus cargo in starbase holds, raising Kryptonite convoy supply and draining idle stocks.
- Hub ship spend over the checked twelve hours was corrected to 37.4M Kryptonite because the ledger stored unit costs.
- Optimizer run 31 unlocked all nine planets for a fifteen-year starbase plan with Accelerators and Teleporters everywhere.
- The Rubblefields week cut raid loot sharply while value ranking replaced tiny clears on 27 November.
- Operator decisions on 27 November cut urgent attack alerts, recall escapes after impact and target thirty percent Urplasma lab time.
- Verification gate 11 did not match the earlier galaxy-view count, and every hand change is listed below with its replacing rule.

## The horizon

1. **Deadline, not an end (operator, `26 Nov 06:01` UTC / `03:01` local; confirmed `27 Nov`):** this universe keeps running after `31 December` and is held open for late-game validation; `31 December` is the deadline to understand the game and move to a new account.
2. **Consequences**:
   - `account_end_utc` stays empty on this account for good. The `end-game` package (`5c3be5a9`) stays inert without a date and comes back only for an account that really has an end.
   - With no terminal date, what compounds counts (`co-horizon` Run `31`, long-horizon payback, Urplasma extraction, engine and lab speed). Late-game AI horizon findings (`#916`) and the ranked `research-value` study (`#917`) feed [page 17](README.md) once the ranking lands.
   - Page 15 ("the week to first December") is superseded.
3. **A second account in another universe** is on the table (the game allows one account per universe). `second-instance` (`a21cad65`, trimmed to `377` LOC in `lifecycle.py`) is live in `a9b60f7e` (inert while `SPACEINVASION_INSTANCE` is unset); `universe-profile` (`120b99a9` + `10cf2346`, inert on `RETRO`) prepares `400x` speed rules.
4. **Pace**: one behaviour change per landing, each alone, each judged for 24 h against the forecast its author posted before landing (`judge-board` in `scripts/mission_scoreboard.py --judge`). Fix packages and inert tools ride in batches.

## What carries over from page 15

- The galaxy-hit counter, quiet hours and the night sweep block (`commander-flow`), the galaxy budget for spies, recycles and attacks (`galaxy-budget-1`), target discovery and the hourly price of a galaxy hit are on `main`. The galaxy-view law that motivated them is in question after Gate 11 (see "What went wrong").
- Single-package behaviour landings, no landing while a verification gate is open, and no worker request to the live API (the `AGENTS.md` rule, live since batch B).
- The starbase program at the hub, the hub lender, the furnace rules (stage 1), the accelerator payback gate, starbase safety and the end-date setting (left empty).

## Landings of the local day `26 Nov` and `27 Nov`

### `26 Nov`

| # | UTC live | Hash | What |
|---|---|---|---|
| 1 | `03:16:37` | `d599a006` | Safety A = `escape-miss` (`9ce3fecd`) + `standing-save` (`294e4ec0`): attack alerts are kept until arrival, the escape goes first (`P0`), starbases stay in flight on a standing escape. `1526` + `198` tests. |
| 2 | `07:47:07` | `f01a9c61` | `alert-quiet`: setting `operator_alert_hostile_mode` (`all` / `landed` / `off`, default `landed`) — no phone message for enemy spies or attacks that do not land. `1532` + `198` tests. |
| 3 | `11:24:23` | `0af75c2e` | Batch B = `raid-colony-1`, `loot-split`, `event-alert`, `env-seeds`, `nav-stale-retry`, `agents-md-live-rule` (six packages). First validation failed on one stale helper name between `event-alert` and `alert-quiet`; rebased to `f01f8d74`. `1591` + `201` tests. |
| 4 | `12:26:43` | `1a5c721b` | Fix batch (`8` packages): `discovery-fresh`, `ticker-cache`, `alert-ttl`, `save-slot`, `co-fixes`, `escape-pack`, Synth reader fix, page 16 (`869ac3b7`). `1626` + `201` tests. |
| 5 | `13:04:40` | `a445504c` | `escape-recall`: guarded `recall_fleet` command + `N=2` auto-recall (`>= 30` s apart) when a wave recalls before arrival. `1636` + `202` tests. |
| 6 | `13:22:45` | `8b2db47e` | `save-cargo`: hub standing save carries surplus above working reserve (`K -> M -> S`, never Pig iron) and logs `escape_left_behind`. `1647` + `203` tests. |

### `27 Nov` (up to `07:11` UTC)

| # | UTC live | Hash | What |
|---|---|---|---|
| 1 | `05:03:19` | `a6831070` | Batch E (`5` packages): `hub-ledger`, `value-truth` (live 24 h behaviour test), `co-horizon` + `config_optimizer_activate_run`, `merchant-7`, `judge-board`. First run at `04:33` UTC failed on `lifecycle.py` `401 > 400` LOC so `second-instance` left the batch. `1695` + `203` tests. |
| 2 | `06:06:50` | `a13adb0d` | `msg-stall` (`eff878bd`, `checkTop` select-all + `18` s / `1` folder / `4` expand / `20` click cap) + `hub-ledger` nested `details_json.inspection.escape_cargo` & hub recall fix (`7bf1ce5e`) + `rubble-fix` (`06639200`, keep `Rubblefields event:` marker, value/slot-h ranking, Space Pass pace guard, `20` `s11` convoy reserve). `1703` + `203` tests. |
| 3 | `06:28:00` | `fa883645` | `escape-fast` (`73c8898c`, local P0 escape first from cached ships, snapshot short-circuit under `ATTACK`, `return_home=False`, shared `20` s / `1` panel budget) + `claim-hold-2` (`7305839e`, hold Space Pass `2x Multi-Production` + `3d` research reduction until `earliest_end - 36h`). `1717` + `203` tests. |
| 4 | `07:05:31` | `a9b60f7e` | `loss-alert` (`1297517d`, `low`-priority `> 1,000,000` defender loss alerts; urgent `<5` min moved to `all`) + `second-instance` (`a21cad65`, multi-instance & Universe Switch UI). `operator_alert_hostile_mode` restored to `landed` at `07:07` UTC. `1735` + `203` tests. |

## Measured on the live account

### Attacks after crossing 500,000 points

- The account crossed `500,000` points at the `17:00` UTC ranking check on `25 Nov`: attack zone `7 -> 8` (players two zones up or down may attack). First attack alert `19:24` UTC on `25 Nov`.
- Through `10:00` UTC on `26 Nov`: `16` attack waves, about one an hour (`16` to `20`-planet players probing from galaxy `02`). Overnight `13:00` to `03:50` UTC (`27 Nov`): `14` more waves, plus `04:55` hub and `05:59` `#TD` (`27` hostile alerts recorded on `26–27 Nov`). **Every wave was recalled by the attacker before arrival, with `0` losses.**
- Overnight escape reliability broke before `msg-stall` / `escape-fast`: of the `14` waves from `13:00` to `03:50` UTC, `4` escaped (`46.8` to `74.7` s) and `10` missed — `5` with `v1621` `fleet`/`spio`/`battle` message stalls (`104–363` s lock holds at `13:13` UTC), `4` pure slow snapshot/plan cycles (`71.9–93.5` s vs `64–73` s attacker recalls), and `1` full-slot abort (`03:50:56` `#OA`, `11/11` slots used, `escape_blocked_no_slot` logged at `497.1` s and `339.7` s to impact before attacker recall).
- Live escape lift and recall gains (`mission_scoreboard --judge --hours 24` ending `27 Nov 06:56` UTC vs 24 h earlier): `7` escapes lifted **`87.1 %`** of Metal + Kryptonite + Spice against `27.9 %` (`+59.15` pp after `escape-pack` and `save-cargo`), `5` `escape_recalled` events (`#163`, `#168`, `#173`, `#184`, `#196`) saved **`1,370.18` ship-hours** and **`8.59` slot-hours**, and hub escape `#193` (`04:57:46` UTC) lifted `12.38M` Metal, `7.15M` Kryptonite, `7.94M` Spice and `3.79M` Pig iron with **`0` Metal + Kryptonite + Spice left behind**.

### Phone alerts

- Operator, `26 Nov 06:38` UTC: "stop the attack notifications". `f01a9c61` (`07:47` UTC) silenced spy and recalled-wave spam (`runtime_events` rows stayed on), while missed short waves (`26 Nov 19:16` `02:378:08`, `27 Nov 03:55` `#OA`) still sent `"URGENT, <5 min, no escape"`.
- Operator, `27 Nov 04:25` and `04:41` UTC (`#885`, `#889`): drop urgent no-escape messages from `landed` (`all` only) and alert at priority `low` only when a defender battle loses `> 1,000,000` resources (`loss-alert`). Mode set to `off` at `04:41:55` UTC and restored to `landed` at `07:07` UTC after `a9b60f7e` went live.

### Standing save (starbases kept in flight)

- First standing save `26 Nov 03:20:31` UTC (`51` starbases, `30 %` speed -> `02:380:08`, home `14:31` UTC) + second slot `03:22:12`; with both slots full, new starbases waited docked (`8` docked / `52` in flight at `10:30` UTC) until `save-slot` (`1a5c721b`).
- After `save-slot` and `save-cargo` (`8b2db47e`), owned starbases reached **`82`** (`80` in flight, `2` docked, `4` queued at `27 Nov 06:51` UTC), and standing saves lifted surplus Spice (`60.47M` at `02:41` UTC, `28.00M` at `04:34` UTC) with `0` Pig iron.

### Verification gate

- `26 Nov 10:29:38` UTC: the game showed its verification page at Step 2 of a raid dispatch. The bot paused, sent `"SpaceInvasion bot paused"` to the phone by itself, and waited. The operator solved it and pressed Resume at `10:45:32` (`16` minutes; `0.27` h stopped).
- Measured on read-only PostgreSQL (`runtime_events` `id = 148`, detected `10:29:31`): the check came on `internalFleet` during an `ATTACK`, `34.2` s after the last `galaxy_scan_history` row, with `galaxy_views_since_gate = 112`, `pages_since_previous_gate = 3,702`, and `106` `galaxy_scan_history` rows since the Gate 10 clear (`25 Nov 18:03:01`, `16.4` h earlier). See "What went wrong". Zero gates in the `20.2` h from resume to `27 Nov 06:56` UTC.

### Throughput and scoreboard (`25` to `27 Nov 06:56` UTC)

- `mission_scoreboard --days 4`: `25 Nov` / `26 Nov` / `27 Nov (06:56 UTC)`:
  - Starbases ordered `47` / `31` / `8`; owned `46` / `78` / `82`; funded idle hours `0.04` / `4.67` / `1.57` h.
  - Raids & loot: `49` wins `258.20M` (`5.27M`/win) -> `77` wins `250.01M` (`3.25M`/win) -> `19` wins `17.08M` (`899k`/win, Rubblefields week); `0` losses.
  - Builder waits: `16.5 %` / `36.5 %` / `44.3 %` (`missing`: Pig iron `17 -> 50 -> 46 %`, Metal `23 -> 10 -> 16 %`, Kryptonite `54 -> 37 -> 34 %`).
  - Game pages per running hour: `297` (`6,153` total) -> `229` (`5,217`) -> `211` (`1,464`).

### Furnaces, hub ledger (`12` h correction), and `value-truth`

- Stage 1 works: furnaces smelt when the colony's next build has Pig iron covered and stop when it does not (`30` switches in `12` h; `~1.95M` Metal/h by stock slopes vs the buggy ticker-cache reading fixed in `ticker-cache` `1a5c721b`).
- **Hub short of Kryptonite (`26 Nov 10:16–10:50` UTC) and ship-spend correction (`28.4M -> 37.4M`):** Hub stock in M (Metal / Kryptonite): `20:40` UTC `25 Nov` `1.3 / 14.2`; `05:01` `2.4 / 7.2`; `08:00` `8.3 / 4.1`; `10:00` `10.8 / 4.6`.
- Where the Kryptonite went in `12` h (`25 Nov 22:49 -> 26 Nov 10:49` UTC, re-measured cleanly with `scripts/hub_ledger_report.py`): colonies `20.57M` (`13.92M` `plan_trans` + `6.65M` `hub_lender`), hub builds `9.18M`, hub research `4.40M`, **ships `37.4M`** (`37.38M`: `17` Starbases = `34.00M`, `135` Transmitters = `3.38M`), while colonies -> hub by convoy delivered `6.68M` (`7.38M` dispatched, `47` convoys, `942` Recyclers, `97.31 %` fill, leaving `13.34M` M+K above step cost, `7.13M` of it Kryptonite). Unexplained `12` h ledger remainder across the whole hub closed to **`-0.0 %` Pig (`-4,434`), `+0.3 %` Metal (`+208.9k`), `+0.6 %` Kryptonite (`+426.8k`), `-1.3 %` Spice (`-425.1k`)**.
- **Why the earlier note said `28.4M` (`#840`/`#841`):** `action_history.details_json["cost"]` stores **unit** cost (`2M` Kryptonite per `s16`, `25k` per `s3`), not `unit * qty`; multiplying by quantity across `3` multi-ship Starbase orders and `135` Transmitters adds `+8.98M` Kryptonite.
- **`value-truth` (`a6831070`, live `27 Nov 05:03:19` UTC) & `judge --hours 24` (`26 Nov 06:56 -> 27 Nov 06:56`):** convoy delivered Kryptonite rose **`284.2k/h -> 372.6k/h` (`+31.1 %`)** across `83` convoys (`97.85 %` fill), while hub idle Kryptonite fell **`5.35u -> 0.60u` (`-88.8 %`**; `14.0` h Metal short, `10.0` h Kryptonite short). At `05:05` UTC, `hub-ledger`'s nested-key bug briefly caused `hub_truth.binding = "spice"` (`+96.41M` airborne Spice uncounted until fixed in `a13adb0d` at `06:06:50` UTC).

### Rubblefields week (`27 Nov -> 3 Dec`)

- Spacia-Raid week ended `26 Nov` and Rubblefields week began `27 Nov`. Hourly raid income collapsed after `01:00` UTC (`12` wins = `2.35M`, `196k`/win = `34.1k`/slot-h); at `04:28` UTC only `7` fresh (`< 24` h) raid targets cleared `raid_R_hi = 354,175` res/h.
- `320/400` galaxy `02` systems were `24–48` h stale (`35.9` h median) after `0` home sweeps for `34+` h. Six incidental preflights found `8` empty-slot huge debris fields (`1.08–3.50M` each = `~286k`/slot-h, `~73–81 %` M+K), while `40` active recycle slots sat clogged on `1–2` `s11` junk (`<= 2.2k`/slot-h) and `246/274` event dispatches were refused because `_cmd_recycle` overwrote `"Rubblefields event:"` with `"API recycle command"` (fixed by `rubble-fix` in `a13adb0d` + `04:38` UTC settings).
- Space Pass `"Recycle 100 full rubblefields"` stood at `13/100` (`04:28` UTC); its reward pairs `2x Multi-Production (24h)` (`+137.9M` M+K at `04:30` UTC output, growing `+21.8M` M+K per day waited) with a `3`-day research reduction (`claim-hold-2` holds until `2026-12-02 10:59` UTC).

### Teleporter (first live test)

- Both level-1 Teleporters were started by hand on `26 Nov` (`05:03` hub, `05:04` `#GG`), Spice mines set `0 %` (`05:34`/`05:35`), reaching `23,240` (`~6,500`/h) and `12,808` (`~3,590`/h) by `08:58` UTC (`1:1` surplus energy; `50,000` particles to activate). Pair rule and `teleporter-fund` await follow-up.

### Config Optimizer (Run `31` & AI Run `83`)

- Baseline Run `30` (`23 Nov 23:01` UTC) kept `9` whole planets pinned in `manual_planet_configs` and had no horizon, projecting `129 -> 1,420` starbases/week against `87,907`/month steady state.
- **Watched Run `31` (`27 Nov 06:44:57` UTC `manual`, `16.90` s, active `06:45:05` UTC, `co-horizon` `a6831070`):** `horizon_years = 15`, `horizon_objective = "net_ships"`, `teleporter_all_planets = true`, `allow_demolition = false`, `manual_planet_configs = {}` (`0` pins; all `9` cleared), `reserved_floors_by_planet = {"12487": {"b17": 3, "b21": 6}}`.
  - Run `31` vs Run `30`: `fields_used = 4,408` (`24` free) vs `4,168` (`246` free); `warehouse_fields = 767` vs `1,191`; `levels_to_build = 1,872`, `0` demolitions (`39` in Run `30`), `0` field conflicts; Teleporter `1` on all `14` planets, Microsystem accelerator `>= 2` everywhere (`#GG` `327/327` with Quantum Array `6`, Accelerator `3`, Teleporter `1`).
  - Targets shift from specialized planets to balanced colonies (`42–48` Pig, `45–51` furnace, `40–47` K, `35–42` Spice, `44–50` Fusion), completing at **`10.51` years**, ending at **`5,797.12` starbases/week** (`24,844.82`/month, `metal`-bound; K `65.8 %` used, Spice `85.0 %`, shipyards `65.5 %`, steady Pig leftover `1.54 %` / `2.34B`/month vs `23.08B` in Run `30`), delivering **`3,920,975.1` net** (`4,057,580.5` gross) starbases over `15` years. Planned research: `Mining technology 13 -> 18` and `Energy technology 11 -> 17` (`191.3M` Spice-eq, `set_by = "horizon optimizer"`). Follow-up check (`#916`): `5,797`/wk vs the `6,167`/wk dry test came from `#PP` `fields_max` `236 -> 254` plus `19` h of built levels shifting Stage-1 seed (`#12 -> #02`); K `65.8 %` reflects `~2` excess K mine levels per colony, while shipyard `65.5 %` reflects the `min_weapons_factory_level = 13` floor.
- **AI Run `83` (`27 Nov 06:45:45` UTC `auto_replan:manual`, `25.84` s, active `06:45:51` UTC):** `256` accepted steps vs Run `82`'s `253` (`235` identical; `+8` K mines including `10` on `02:382:04`, `-3` Spice mines, Accelerator `2 -> 3` on `#GG` day `5.6` and `02:380:06` day `6.8`, `0` Teleporters/Quantum Arrays; 14d spend Pig `3,291.8M` vs `3,172.5M`, K `1,163.6M` vs `1,113.4M`, M `25.18M` vs `24.05M`, S `8.02M` vs `7.02M`). Zero rollback triggers fired. Offline late-game horizon study (`#916`): raising `weekly_discount` (`0.97`/`0.99`) and `reward_weeks` (`52`) changes `0` steps while `payback_window_days = 14` caps the filter; removing the `14`-day cutoff without GA weight distortion (`ga = 0`) projects `+46,944` net starbases at `1` year (`284.6`/day, breaking even `< 180` d for `-739` starbases in `30` d) after fixing static `w_pig = 0.49` and scoring the GA on net starbases (`min(M/3M, K/2M, S/0.5M)`).
- The hub yard can build `55` starbases a day; demand is `~19–47` a day (`income`-bound; `34.5 %` utilization at `06:45` UTC).

### Target discovery

- "This user can't be attacked!" meant despawned Spacias (refusal `1.7 %` `< 6` h, `10 %` `6–24` h, `57 %` `1–3` d, `100 %` `3–7` d). Fixed in `discovery-fresh` (`1a5c721b`, `24` h scan cap + `3`-refusal breaker); `discovery_spies_per_hour` restored to `10` at `26 Nov 12:28:53` UTC.

## Changed by hand (each must become a rule or a default)

### Settings

| Date & UTC | Setting | From -> to | Why | Restore / replacing rule |
|---|---|---|---|---|
| `26 Nov 01:51` | `discovery_spies_per_hour` | `10 -> 0` | probes were wasted on stale scans | restored to `10` at `26 Nov 12:28:53` UTC (`discovery-fresh` live) |
| `26 Nov 02:10` | `operator_quiet_hours_utc` | `03:30-13:30 -> 03:00-13:30` | coordinator's assumption of the operator's sleep; unconfirmed | when the operator answers |
| `26 Nov 07:47` | `operator_alert_hostile_mode` | (new) `landed` | operator's request (`f01a9c61`) | changed below on `27 Nov` |
| `27 Nov 04:38` | `rubble_event_max_concurrent_slots` | `0 -> 12` | Rubblefields week (`27 Nov -> 3 Dec`) | reset / automated after Rubblefields week (`rubble-fix` in `a13adb0d`) |
| `27 Nov 04:38` | `galaxy_block_max_age_minutes` | `4320 -> 720` | unblock `13:30` UTC home galaxy sweep (`34+` h stale) | keep day-only fresh sweeps via config |
| `27 Nov 04:41` | `operator_alert_hostile_mode` | `landed -> off` | stop urgent `<5` min phone alerts until `loss-alert` lands | restored to `landed` at `27 Nov 07:07` UTC (`a9b60f7e` live) |
| — | `account_end_utc` | stays empty | no account end | — |

### Actions on the live bot

| Action | Replacing rule |
|---|---|
| Stopgap escape watcher on the host (`26 Nov 02:39:42` UTC on `#GG`; stopped after landing A) | the `P0` escape of landing A (`d599a006`) + `escape-fast` (`fa883645`) |
| Backup gate watcher stopped `26 Nov 02:49` UTC | the bot's own phone alerts (they work) |
| `build` Teleporter on the hub and `#GG` (`26 Nov 05:03` / `05:04` UTC) | the Teleporter pair rule, which never fired by itself — `teleporter-fund` queued |
| `throttle_building` Spice mine `0 %` on the hub and `#GG` (`26 Nov 05:34` / `05:35` UTC) | `teleporter-fund` (designed, waits for the first jump) |
| `teleporter_inspect` twice; fleet and economy pages fetched through `sync_economy` + `navigate` | `teleporter_inspect` reading the fleet page — part of `teleporter-fund` |
| `config_optimizer_yearly_projection` (`26 Nov`, read-only) & `config_optimizer_run` Run `31` (`27 Nov 06:44:57` UTC) | automated `co-horizon` Run `31` (`0` pins, `#GG` floor kept) + AI Run `83` |
| Start Diffusion engine `9` (`07:08` UTC) & chain Diffusion/Rocket `9–12` by hand (`<= 2.6` h each, `6.4M` total) | shortest-lab-time-first valued queue + `urplasma-research` + `research-value` study |

## The operator's decisions

### `26 Nov`

- No phone notifications for enemy attacks or spies (`landed`).
- Keep extra Transmitters on colonies so escapes lift everything (`escape-reserve`: `<= 25`/planet, about `210` total, paced at `10`/h).
- Hub uses Imperial starbases' holds instead of a Transmitter reserve (`save-cargo`).
- Colony-built starbases carrying surplus to the hub: "just an extra strategy to be on the radar" (no code).
- Optimizer plans at most `15` years (`co-horizon`); he saw the per-planet table before Run `31`.
- Particle shield and Particle cannon on the hub: not needed (no hub defence).

### `27 Nov`

- **Keep this universe alive for the late game (`06:52` UTC, `#913`):** confirmed `account_end_utc` stays empty; triggered Run `31` (`15`-year horizon); coordinator opened offline studies on longer AI-Planner horizons (`#916`) and a ranked `15`-year research queue (`research-value`, `#917`) feeding page `17`.
- **Stop urgent no-escape alerts; alert low priority on losses `> 1M` (`04:25`, `04:41` UTC, `#885`, `#889`):** "send a non priority notification when an attacker does a successful attack that stole more than 1 million resources", and dropped `"URGENT, <5 min, no escape"` from mode `landed` (`all` only). Live since `07:05:31` UTC (`a9b60f7e`, mode back to `landed` at `07:07`).
- **Recall escape flights after landed or expired attacks (`04:25` UTC, `#885`):** "you can cancel a flee flight after the attack; this frees the flee slot sooner" -> implemented in `escape-slot` (`6defa1dd`).
- **Restart the browser container every `8` h (`26 Nov` / `browser-restart` `b7c98622`):** Chromium container had `"Up 6 days"` -> automated restart cadence (`browser_restart_interval_hours = 8`, `4–5` pages, away from standing saves and Merchant sweeps).
- **Urplasma research `30 %` of lab time, never spend Urplasma (`06:29`, `06:45` UTC, `#909`, `#913`):** "don't spend the Urplasma, but prioritize the earning of it with the research of Urplasma production", refined to "make a balance, 30 % of the lab time in Urplasma. Make it a parameter so we can fine-tune it later depending on the Urplasma benefits" -> `urplasma-research` (`research_urplasma_lab_share = 0.30` cumulative busy-time ratio; `70 %` takes valued researches shortest-lab-time first while reserving pad cost so standing saves keep it on the hub, never idling when `share > 0`, with strict invariant forbidding any shop purchase or Urplasma-spending path).
- **Read-only look into the Urplasma shop (`06:59` UTC, `#914`):** "open the shop and see if there is anything of worth there; I believe the most worth things are the increment of the number of fields in a planet and the number of colonies" -> inert operator command `shop_inspect` (one menu click + one `sid`-redacted read, zero internal clicks, `navigate internalShop` stays denylisted; nothing ever bought).
- **Engine and research strategy for the `15`-year plan (`07:03` UTC, `#917`):** "research of engines should also be considered, it will increase our attacks; make a plan to understand the best research strategy for the best result in our 15-year plan" -> live capture showed short engine steps (`Diffusion 9` `15m33s`, `Rocket 9` `19m16s` on hub lab `12`) sitting next to `16d11h` `Mining 14`; `research-value` study assigned (`fleet-specs` + `cancel-research`) ahead of page `17`.

## What went wrong

1. **The timeline was misread.** Board post `#723` (`26 Nov 02:52` UTC) said the universe ends on `31 December`. Corrected in `#749` (`06:04` UTC); `end-game` left the queue.
2. **"One attack" when there were seven.** The coordinator first reported one attack on `25 Nov`; the phone log already showed seven. Corrected.
3. **The Teleporter pair rule was dead for six hours** before anyone noticed. Both Teleporters were started by hand.
4. **Eight planets pinned in the optimizer by the coordinator.** On `23 Nov 11:18` UTC `config_optimizer_update_planet` (`lock_for_ga` default `True`) pinned `8` planets plus `#GG`; `co-fixes` (`1a5c721b`) fixed the default and Run `31` (`27 Nov 06:45`) cleared all `9` pins.
5. **Starbase weights favoured Metal while Kryptonite was short (`26 Nov 05:30 -> 27 Nov 05:03` UTC).** Resolved by `value-truth` (`a6831070`).
6. **The stage-1 furnace reading was an artefact.** "`11` of `14` furnaces, `1.07` to `1.49M` Metal per hour" came from the ticker cache; stock slopes gave `~1.95M`, fixed in `ticker-cache` (`1a5c721b`).
7. **The galaxy-view count of page 15 does not hold for Gate 11 (game-stats).** Page 15 said checks follow `~487` galaxy views. Gate 11 (`26 Nov 10:29:31` UTC) still followed a galaxy view (`34.2` s), but after `106` `galaxy_scan_history` rows (`112` counted views; Gate 8 was `58`). Across Gates `6` to `11` total pages has CV `0.40` (mean `2,944`; Gate 11 `3,680`) vs galaxy views `0.61`. None of the counters is fixed; game-stats also predicted Gate 11 six hours late.
8. **Two wrong figures from game-stats on the board (`#788`).** Reported `911.9` s and missing scan samples due to a truncated `02:29` query window; corrected to `34.2` s and an unbroken series.
9. **Clean merge replays missed integration bugs twice.** Batch B (`f01f8d74`) failed first validation on a helper name between `event-alert` and `alert-quiet`; Batch E's first validation (`27 Nov 04:33` UTC, `#886`) failed when `second-instance` (`400` LOC) + `merchant-7` (`398` LOC) pushed `backend/runtime/bridge/lifecycle.py` to `401 > 400` LOC (`second-instance` left Batch E and was trimmed to `377` LOC in `a21cad65`).
10. **Hub ship Kryptonite spend read from unit cost (`#840`/`#841`).** Summing `action_history.details_json["cost"]` without multiplying by quantity reported `28.4M` instead of `37.38M` (`37.4M`) Kryptonite over `12` h; `hub-ledger` fixed it and closed unexplained `12` h hub flow to `<= 1.3 %`.
11. **Standing-save cargo key mismatch (`#880`, `#895`).** `hub-ledger` (`a6831070`) read `escape_cargo` at top level instead of `details_json["inspection"]["escape_cargo"]` and failed to filter recalls to `hub_planet_id`, causing `value-truth` at `05:05` UTC (`27 Nov`) to read `hub_truth.binding = "spice"` (`+96.41M` airborne Spice uncounted). Fixed at `06:06:50` UTC (`a13adb0d`), plus `hub-truth-guard` (`2972fad1`) reading live queue cargo.
12. **Overnight escapes failed on `v1621` checkboxes + slow sync + full colony slots (`#857`, `#871`, `#879`).** `msgTopBar.css?v=1621` renamed select-all to `checkTop` / `.js-msg-all-top`, forcing `91–100` slow checkbox clicks (`104–363` s lock holds) and `19` stretches of `>= 3` commander timeouts (`50` in a row from `18:14` UTC), while `11/11` colony slots blocked `03:50` `#OA`; `10` of `14` waves (`13:00 -> 03:50` UTC) missed an escape (`0` losses). Fixed by `msg-stall` (`a13adb0d`), `escape-fast` (`fa883645`), and `escape-slot` (`6defa1dd`).
13. **Rubblefields event reason wiped + tiny nearest-first clog (`#887`).** `_cmd_recycle` replaced `"Rubblefields event:"` with `"API recycle command"`, rejecting `246/274` event dispatches under night hit-prices (`0` home sweeps for `34+` h), while nearest-first filled `40` low slots with `<= 2.2k/slot-h` junk instead of `1.0–3.5M` fields. Fixed by `rubble-fix` (`a13adb0d`) + `04:38` UTC settings.

## Verified vs forecast, and the queue after `a9b60f7e`

### Landed since batch B (`1a5c721b`–`a9b60f7e`): forecast vs observed

| Package (hash) | Author's forecast (abridged) | Live status / first proof (`27 Nov 07:11` UTC) |
|---|---|---|
| `discovery-fresh` (`1a5c721b`, `#727`) | `0` refused G1 targets kept, `20/20` G2 kept; `3`-refusal hourly breaker | **Live** (`12:26` UTC `26 Nov`); `discovery_spies_per_hour = 10` restored `12:28` UTC without breaker churn |
| `ticker-cache` (`1a5c721b`, `#736`) | `#TF`/`02:382:04` heal in `2–4` min; `0` false zero flips | **Live** (`12:26` UTC `26 Nov`); healed false zero metal rates |
| `alert-ttl` (`1a5c721b`, `#764`) | untimed alerts expire & release locks; phone in `all` only | **Live** (`12:26` UTC `26 Nov`); superseded urgent `<5` min scope moved to `all` in `a9b60f7e` |
| `save-slot` (`1a5c721b`, `#740`) | starbase-h docked night `110.2 -> 35.9` (`37.4 -> 10.9` funded); `1` hub P0 slot | **Live** (`12:26` UTC `26 Nov`); `80/82` starbases kept in flight (`06:51` UTC), `0` `left_behind_mks` (`no_slot=2` on colonies before `escape-slot`) |
| `co-fixes` (`1a5c721b`, `#766`) | inert on live (`0/22` accel steps), non-undercutting pins, clear conflict note | **Live** (`12:26` UTC `26 Nov`); cleared path for Run `31` (`0` conflicts) |
| `escape-pack` (`1a5c721b`, `#778`) + `escape-recall` (`a445504c`, `#763`) | M+K+S lifted `28.1 % -> 48.2 %`; feint ship-h `279.8 -> 3.2` (`-98.8 %`) | **Proven** (`judge --hours 24`): M+K+S lifted **`27.9 % -> 87.1 %`** (`7` escapes); `5` `escape_recalled` cut **`1,370.18` ship-h** / `8.59` slot-h (`#163..#196`) |
| `save-cargo` (`8b2db47e`, `#781`) | `0` Pig waits; hub exposed M+K+S `69.1M -> 24.7M` | **Proven**: carried `60.47M` (`02:41`) & `28.00M` (`04:34`) Spice; hub escape `#193` lifted `12.38M M, 7.15M K, 7.94M S, 3.79M P` (`0` left behind) |
| `value-truth` (`a6831070`, `#856`) | K convoy `0.62 -> ~1.4M/h`, idle M growth `~0`, SB `~25 -> 33–36/day` | **In `24` h eval** (`05:03` UTC): `judge --hours 24` shows convoy K `+31.1 %` (`284.2 -> 372.6k/h`), idle K **`5.35u -> 0.60u` (`-88.8 %`)** |
| `co-horizon` (`a6831070`, `#766`/`#911`) | Run `31` (watched): `6,167/wk` dry test, `0` pins, `0` conflicts | **Ran at `06:45` UTC (`Run 31` + `AI 83`)**: **`5,797.12`/wk** (`10.51y`, `3.92M` net s16), `0` pins/conflicts, AI `256` steps (`+8` K mines), `0` rollbacks |
| `msg-stall` + `rubble-fix` (`a13adb0d`) | `< 18s` msg sync, `checkTop` 1-click; `246` refused recycles -> `0/h`, `+31–67M` M+K/day after `13:30` sweep | **Live `06:07` UTC**; judging `05:03 -> 11:03` UTC & post-`13:30` UTC sweeps |
| `escape-fast` + `claim-hold-2` (`fa883645`) | detection -> escape `< 30` s (`0` side syncs under `ATTACK`); hold `2x + 3d` until `2 Dec 10:59` UTC | **Live `06:28` UTC**; evaluating from `06:58+` UTC attack waves & Rubblefields claim hold |
| `loss-alert` (`1297517d`) + `second-instance` (`a21cad65` -> `a9b60f7e`) | `low`-priority alert only above `1,000,000` stolen; urgent `<5` min in `all` only; multi-instance switch inert while unset | **Live `07:05:31` UTC**; `operator_alert_hostile_mode` back to `landed` at `07:07` UTC (`1735` + `203` tests, `0` tracebacks) |

### Queue after `a9b60f7e`

1. **Next batch (rebasing onto `a9b60f7e`):** `escape-slot` + recall-after-impact (`6defa1dd`), `hub-truth-guard` (`2972fad1`, live queue cargo in stock term), `shop-read` (`shop_inspect`, read-only shop command), this docs update.
2. **Queued ahead:** `urplasma-research` (`research_urplasma_lab_share = 0.30` + shortest-lab-time valued research queue + cost pad reserve + never-spend invariant), `escape-reserve` (`e5747b81`, `>= 12` h after `value-truth`: `<= 25` s3/colony, `10` s3/h, `100 %` M+K+S forecast, `>= 3.0` raids/h guard), `value-plan` (`dd9b9359`, not before `28 Nov 05:00` UTC: `72` h log-EMA all 4 weights + realized furnace duty, `< 5 %` churn), `browser-restart` (`b7c98622`, `8` h interval, `4–5` pages), `universe-profile` (`120b99a9` + `10cf2346`, `400x` inert on `RETRO`), `second-wave` (`202f1c81`), `slot-cap-value` (`50fd2647`), `teleporter-fund`, planner side of stage 2, `merchant-8` (`#884`), `bonus-inventory` (`#892`), and the `research-value` study (`#917`, feeding page `17`).

## Process facts worth keeping

- Audit of the live command log (`26 Nov`): `6` of `9` workers had used the live API, `5` had sent `plan`. Rule since batch B (`AGENTS.md`): workers make zero requests to live ports (`127.0.0.1:8787`, `5433`, `9222`, `7900`, `5173`); only explicitly granted read-only PostgreSQL (`default_transaction_read_only=on`) is allowed.
- Module line-count ceiling (`<= 396` LOC in `runtime/api` & `runtime/bridge`, `#886`) added after Batch E collided at `401 > 400` LOC in `lifecycle.py`.
- Any test seeding DB rows by hand (`action_history.details_json`) must copy the exact schema of a live row (`#882` lesson from the nested `inspection.escape_cargo` miss).

## Log (UTC, newest last)

- **`2026-11-25 17:00`** — Account crossed `500,000` points (attack zone `7 -> 8`). First attack alert `19:24` UTC.
- **`2026-11-26 01:51` / `02:10`** — `discovery_spies_per_hour` `10 -> 0`; `operator_quiet_hours_utc` start `03:30 -> 03:00` (by hand).
- **`2026-11-26 02:52` -> `06:04`** — `#723` misread `31 December` as universe end; `#749` corrected it after the operator's `06:01` UTC message.
- **`2026-11-26 03:16:37`** — Landing A (`d599a006`). First standing save `03:20:31` (`51` starbases), second slot `03:22:12`.
- **`2026-11-26 05:03`–`05:35`** — Teleporters started by hand on hub and `#GG`; Spice mines set to `0 %` by hand.
- **`2026-11-26 07:47:07`** — `alert-quiet` live (`f01a9c61`).
- **`2026-11-26 10:29:38` -> `10:45:32`** — Verification gate (Gate 11) cleared by operator in `16` minutes (`0.27` h stopped).
- **`2026-11-26 10:16`–`10:50`** — Hub short of Kryptonite; ship Kryptonite spend corrected from `28.4M` to `37.4M` (`37.38M`, unit-cost bug in `#841`).
- **`2026-11-26 11:24:23`** — Batch B live (`0af75c2e`).
- **`2026-11-26 12:26:43`–`13:22:45`** — Fix batch (`1a5c721b`, `discovery_spies_per_hour -> 10` at `12:28:53`), `escape-recall` (`a445504c` at `13:04:40`), and `save-cargo` (`8b2db47e` at `13:22:45`) live. Coordinator out of quota `13:40 -> 04:15` UTC (`27 Nov`).
- **`2026-11-27 00:00`–`04:38`** — Rubblefields week starts; `04:25`/`04:41` UTC operator orders `loss-alert` (drop urgent `<5` min alert from `landed`) and post-impact recall; `04:38` UTC `rubble_event_max_concurrent_slots -> 12`, `galaxy_block_max_age_minutes -> 720`; `04:41:55` `operator_alert_hostile_mode -> off`.
- **`2026-11-27 05:03:19`** — Batch E live (`a6831070`: `hub-ledger`, `value-truth`, `co-horizon`, `merchant-7`, `judge-board`; `second-instance` dropped at `04:33` on `401 > 400` LOC). `05:05` `hub_truth.binding = "spice"` cargo-key defect surfaced.
- **`2026-11-27 06:06:50` / `06:28:00`** — `msg-stall` + `hub-ledger` fix + `rubble-fix` (`a13adb0d`), then `escape-fast` + `claim-hold-2` (`fa883645`) live. `06:29`/`06:45` operator sets `30 %` Urplasma lab time share & never-spend rule (`#909`/`#913`).
- **`2026-11-27 06:44:57`–`06:45:51`** — Watched Config Optimizer Run `31` (`15y`, `0` pins, `#GG` Quantum Array `6` + Accelerator `3`, `5,797` s16/wk at `10.51y`) and AI Run `83` (`256` steps) activated live with `0` rollbacks.
- **`2026-11-27 06:59`–`07:08`** — `loss-alert` + `second-instance` live (`a9b60f7e` at `07:05:31`; `operator_alert_hostile_mode -> landed` at `07:07`); operator requests `shop_inspect` (`06:59`) and the `15`-year `research-value` study (`07:03`); coordinator begins chaining Diffusion/Rocket `9–12` by hand (`07:08`).
