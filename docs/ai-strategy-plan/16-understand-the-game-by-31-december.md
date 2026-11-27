# Understand the game by 31 December, then start a new account

**Status: active plan (`2026-11-27`, updated `11:20` UTC; `main` = `40333eac`).** This page replaces [page 15](15-the-week-to-first-december.md). The operator, at `06:01` UTC on `26 Nov`: "this universe will be kept running, it will not end by December 31; this date is our deadline to understand the game, and go to a new account. Maybe I will keep this account as well just for fun." On `27 Nov` he confirmed keeping this universe alive for the late game and prioritizing the long run. A new test universe is planned for Q2 2027, and his instruction was "act as calm as you want to validate everything for the mid and end game". So **31 December is a deadline for understanding the game, not the end of this account**. Page `17` will follow the ranked `research-value` study. All times are UTC unless marked local (UTC−3).

## In short

- The account keeps running after 31 December, which is now the deadline for understanding the game.
- The coordinator first read the deadline as the end of the universe and corrected it three hours later.
- On 27 November the operator confirmed keeping this account alive for the late game alongside a second account.
- Each behaviour change lands alone and is judged for a day against a forecast its author posted before landing.
- Every enemy attack wave since crossing 500,000 points was recalled before impact, with zero defender losses.
- Escapes stabilized after fast local dispatch and colony slot reserves landed on 27 November.
- Hub standing saves carry surplus cargo in starbase holds, and hub weights flipped back to Metal-binding at midday.
- Hub ship spend over the checked twelve hours was corrected to 37.4M Kryptonite because the ledger stored unit costs.
- Optimizer run 32 unlocked all nine planets and polished shipyards for five million net starbases over fifteen years.
- The Rubblefields week cut raid loot sharply while value ranking replaced tiny clears on 27 November.
- Operator decisions on 27 November run a numbered never-idle lab queue, upgrade hub lab levels and allow spending earned Urplasma.
- Verification gate 11 did not match the earlier galaxy-view count, and every hand change is listed below with its replacing rule.

## The horizon

1. **Deadline, not an end (operator, `26 Nov 06:01` UTC / `03:01` local; confirmed `27 Nov`):** this universe keeps running after `31 December` and is held open for late-game validation; `31 December` is the deadline to understand the game and move to a new account.
2. **Consequences**:
   - `account_end_utc` stays empty on this account for good. The `end-game` package (`5c3be5a9`) stays inert without a date and comes back only for an account that really has an end.
   - With no terminal date, what compounds counts (`co-polish` Run `32`, hub lab `13–16`, `late-game-plan` staged payback, Urplasma extraction and engine speeds). The ranked `research-value` study (`#917`, `#928`) feeds [page 17](README.md) once complete.
   - Page 15 ("the week to first December") is superseded.
3. **A second account in another universe** is on the table (the game allows one account per universe). `second-instance` (`a21cad65`) is live in `a9b60f7e` (inert while `SPACEINVASION_INSTANCE` is unset); `universe-profile` (`120b99a9` + `10cf2346`, inert on `RETRO`) prepares `400x` speed rules.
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

### `27 Nov` (up to `11:20` UTC)

| # | UTC live | Hash | What |
|---|---|---|---|
| 1 | `05:03:19` | `a6831070` | Batch E (`5` packages): `hub-ledger`, `value-truth` (live 24 h behaviour test), `co-horizon` + `config_optimizer_activate_run`, `merchant-7`, `judge-board`. First run at `04:33` UTC failed on `lifecycle.py` `401 > 400` LOC so `second-instance` left the batch. `1695` + `203` tests. |
| 2 | `06:06:50` | `a13adb0d` | `msg-stall` (`eff878bd`, `checkTop` select-all + `18` s / `1` folder / `4` expand / `20` click cap) + `hub-ledger` nested `details_json.inspection.escape_cargo` & hub recall fix (`7bf1ce5e`) + `rubble-fix` (`06639200`, keep `Rubblefields event:` marker, value/slot-h ranking, Space Pass pace guard, `20` `s11` convoy reserve). `1703` + `203` tests. |
| 3 | `06:28:00` | `fa883645` | `escape-fast` (`73c8898c`, local P0 escape first from cached ships, snapshot short-circuit under `ATTACK`, `return_home=False`, shared `20` s / `1` panel budget) + `claim-hold-2` (`7305839e`, hold Space Pass `2x Multi-Production` + `3d` research reduction until `earliest_end - 36h`). `1717` + `203` tests. |
| 4 | `07:05:31` | `a9b60f7e` | `loss-alert` (`1297517d`, `low`-priority `> 1,000,000` defender loss alerts; urgent `<5` min moved to `all`) + `second-instance` (`a21cad65`, multi-instance & Universe Switch UI). `operator_alert_hostile_mode` restored to `landed` at `07:07` UTC. `1735` + `203` tests. |
| 5 | `08:08:44` | `28cca63b` | `escape-slot` + recall-after-impact (`0c3c87b1`, `colony_escape_reserved_slots = 1`) + `hub-truth-guard` (`2972fad1`, live airborne escape queue cargo) + page 16 docs (`3bc44292`). `1740` + `204` tests. |
| 6 | `08:28:54` | `48049ddf` | `shop-read` (`d6e74149`, operator-only read-only `shop_inspect` command; `navigate internalShop` remains denied). `1747` + `204` tests. |
| 7 | `10:09:43` | `daaff78d` | `pad-reserve`: labeled `extra_reserves` and hub P1 manual-queue Metal/P/K/S pad protection against standing saves and starbase sinks. `1751` + `204` tests. |
| 8 | `10:29:57` | `359f4329` | `late-game-plan` (`715843c7`, inert at default `payback_window_days = 14.0`: dynamic rollout `w(t)`, net-SB GA, `2` h colony reserve cap behind staged horizons) + `shop-read-2` (`7a17249c`, `urplasma_shown`, `parse_shop_upgrades`, free offers). `1760` + `204` tests. |
| 9 | `10:53:43` | `40333eac` | `deflake-1` (`52a8f92e`, cancel/join planner threads on `bridge.close()`, frozen TTL clock) + `co-polish` (`35c7c75f`, full-planet swaps, top-2 seed polish, variable shipyard count, hub `b8 >= 16` reserve). `1767` + `204` tests. |

## Measured on the live account

### Attacks after crossing 500,000 points

- The account crossed `500,000` points at the `17:00` UTC ranking check on `25 Nov`: attack zone `7 -> 8` (players two zones up or down may attack). First attack alert `19:24` UTC on `25 Nov`.
- Through `10:00` UTC on `26 Nov`: `16` attack waves, about one an hour (`16` to `20`-planet players probing from galaxy `02`). Overnight `13:00` to `03:50` UTC (`27 Nov`): `14` more waves (`4` escaped, `10` missed from `v1621` `fleet`/`spio`/`battle` stalls, slow snapshot/plan cycles, and `03:50:56` `#OA` `escape_blocked_no_slot` at `11/11` slots).
- **After `escape-fast` (`06:28` UTC) and `escape-slot` (`08:08` UTC):** every hourly attack wave (`07:01` `[02:379:04]` `25` ships in `50.3` s; `08:02` hub `585` ships in `60` s; `09:04` `#TD` `36` ships; `10:04` hub `602` ships in `63` s; `11:06` hub `642` ships in `65` s) escaped cleanly and auto-recalled (`0` losses; hub escapes `#193`, `#208`, `#217`, `#224` all logged **`0` Metal + Kryptonite + Spice left behind**, and recalls `#210`, `#220`, `#226` saved `1,416.7`, `1,365.2`, and `1,356.4` ship-hours). **Across all waves since crossing `500,000` points, every attack recalled before arrival with `0` losses.**
- Live escape lift (`mission_scoreboard --judge`): `7` escapes in `24` h to `06:56` UTC lifted **`87.1 %`** M+K+S against `27.9 %` a day earlier (`+59.15` pp); `4` escapes in `05:03 -> 11:03` UTC lifted **`76.8 %`** vs `33.1 %` (`+43.66` pp, `no_slot = 0`).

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
- **Midday flip & `05:03 -> 11:03` UTC `judge-board` (`#962`, `#964`):** at `10:32` UTC hub weights flipped back to Metal-binding (`Metal 1.0, Kryptonite 0.14, Pig 0.49`; hub pad `1.6M` Metal, Research lab `13` waiting for `3.28M` before `pad-reserve` landed at `10:09:43` UTC). Comparing `05:03 -> 11:03` UTC against the same hours on `26 Nov`: convoy delivered Kryptonite `203.8k/h` vs `727.8k/h` (`-72.0 %`) and Metal `252.2k/h` vs `1.41M/h` (`-82.1 %`), `18` convoys at `96.7 %` fill (`28` s1, `99` s11, `19` s2), hub idle Metal `0.00u` / Kryptonite `2.23u` (`6.0` h Metal short), `6` starbases ordered vs `7`, `6` researches started vs `2`, Transmitters `532 / 0 / 85` (`617`) vs `54 / 0 / 400` (`454`), and raid loot `1.16M/h` (`15` raids) vs `13.93M/h` (`-91.7 %`); `@speed-bonus` is separating Rubblefields-week drop vs `value-truth` weight flips vs save-hull availability before judging `value-truth` tomorrow.

### Rubblefields week (`27 Nov -> 3 Dec`)

- Spacia-Raid week ended `26 Nov` and Rubblefields week began `27 Nov`. Hourly raid income collapsed after `01:00` UTC (`12` wins = `2.35M`, `196k`/win = `34.1k`/slot-h); at `04:28` UTC only `7` fresh (`< 24` h) raid targets cleared `raid_R_hi = 354,175` res/h.
- `320/400` galaxy `02` systems were `24–48` h stale (`35.9` h median) after `0` home sweeps for `34+` h. Six incidental preflights found `8` empty-slot huge debris fields (`1.08–3.50M` each = `~286k`/slot-h, `~73–81 %` M+K), while `40` active recycle slots sat clogged on `1–2` `s11` junk (`<= 2.2k`/slot-h) and `246/274` event dispatches were refused because `_cmd_recycle` overwrote `"Rubblefields event:"` with `"API recycle command"` (fixed by `rubble-fix` in `a13adb0d` + `04:38` UTC settings).
- Space Pass `"Recycle 100 full rubblefields"` stood at `13/100` (`04:28` UTC); its reward pairs `2x Multi-Production (24h)` (`+137.9M` M+K at `04:30` UTC output, growing `+21.8M` M+K per day waited) with a `3`-day research reduction (`claim-hold-2` holds until `2026-12-02 10:59` UTC).

### Urplasma Shop (`08:31` UTC) and Research Speed-Up Cliff (`07:08` UTC)

- **`shop_inspect` capture (`08:31` UTC, `1` page view, `0` internal clicks):** displays a single Urplasma balance (`urplasma_shown = 0`). Key upgrade prices (`cat=upgrade`): `"More planet fields"` (`+10` building fields on all planets, `id=1`) **`300` Urplasma** (`0 / 20`); `"Expand your empire"` (`+1` colony slot, `id=2`) **`1,200` Urplasma** (`0 / 3`); `"More asteroid fields"` (`id=3`) **`300` Urplasma** (`0 / 10`); assistants `200–1,000` (`30` d); cosmetic skins `500` (`0 / 1`). Two unclaimed free offers sit on the Offers tab (`"Gift for everyone"`: `25` Transmitter free games, `5x` Multi-Production `24` h, `+10 %` Alien Spice cap, expiry `2026-12-06 23:00` UTC; `"Expansion Tier I · Outpost · FREE"`: `2,000,000` Synth energy, `+30 %` Alien Spice cap, expiry `~2026-12-09 23:00` UTC).
- **Urplasma 15-year value vs Mining (`#944`, Run `32` `5.03M` base with `b8 = 16`, `10` UP / `26` h = `1.083` lab-days):** `+10` fields on all `14` planets (`300` UP, `32.5` lab-days) gives **`+733,996` net starbases** (`+2,447`/UP, **`+22,585`/lab-day**), beating `Mining 14` (`+6,628`/lab-day) by `3.4x`, a `15th` planet (`1,200` UP, `130.0` lab-days, `330f` = `+517k` / `+3,980`/lab-day) by `5.7x` per UP, and `Mining 15–16` (`+3,081` / `+1,562`/lab-day).
- **Live hub research cliff (`07:08` UTC, Research lab `12`):** `"The speed-up bonus is no longer applied to research with a basic duration of over 100 days"` (`20x` bonus now; research time = base / lab `12`, while `Urplasma-extraction` is flat `24–48` h, `26` h next run). Under the cliff (`<= 10` h): `Diffusion 9` (`15m 33s`, `76.8k M + 76.8k K + 51.2k S`), `Rocket 9` (`19m 16s`), `Engine research 9` (`17m 47s`), `Energy 12` (`~4` h), `Graviton 11` (`4h 24m`), plus `Diffusion -> 14`, `Rocket -> 13`, `Energy 12–13`, `Weapons/Shield -> 12`. Over the cliff: `Mining 14` (`16d 11h`, failed at `07:08` for `379,518` Pig iron short on pad), `Warp 11` (`9d 11h`), `Spy 13` (`15d 15h`), `Black hole 3` (`8d 20h`), `Energy 14` (`14.5` d). Hub `Research lab 13–16` was queued (`07:38–07:39` UTC) and coordinator started chaining `Diffusion 9–14` / `Rocket 9–13` / `Energy 12–13` at `07:12:56` UTC (`Rocket 11/11` and `Diffusion 11/11` already active in `AI Run 84` by `10:49` UTC).

### Teleporter (first live test)

- Both level-1 Teleporters were started by hand on `26 Nov` (`05:03` hub, `05:04` `#GG`), Spice mines set `0 %` (`05:34`/`05:35`), reaching `23,240` (`~6,500`/h) and `12,808` (`~3,590`/h) by `08:58` UTC (`1:1` surplus energy; `50,000` particles to activate). Pair rule and `teleporter-fund` await follow-up.

### Config Optimizer (Runs `31–32` & AI Runs `83–85`)

- Baseline Run `30` (`23 Nov 23:01` UTC) kept `9` whole planets pinned in `manual_planet_configs` and had no horizon, projecting `129 -> 1,420` starbases/week against `87,907`/month steady state.
- **Watched Run `31` (`27 Nov 06:44:57` UTC `manual`, `16.90` s, active `06:45:05` UTC, `co-horizon` `a6831070`):** cleared all `9` pins (`horizon_years = 15`, `net_ships`, Teleporter `1` on all `14` planets, Accelerator `>= 2` everywhere, `#GG` `b21=6, b17=3` in `327/327`), reaching **`5,797.12` starbases/week** (`24,844.82`/month, `metal`-bound, completion `10.51` y, **`3,920,975.1` net** over `15` y; `fields_used = 4,408` / `24` free, `levels_to_build = 1,872`, `Mining 13 -> 18`, `Energy 11 -> 17`). AI Run `83` (`06:45:45` UTC, `25.84` s) scheduled `256` steps vs Run `82`'s `253` (`+8` K mines, `0` Teleporters/QAs).
- **Watched Run `32` (`27 Nov 11:14:23` UTC -> active `11:16:27` UTC `manual`, `137.18` s, `co-polish` `40333eac`):** same command (`15` y, `0` pins, `0` field conflicts, `0` demolitions, `#GG` Quantum Array `6`), now polishing full planets, variable shipyard planets, and reserving hub `Research lab 16` (`b8 = 16`):
  - **Run `32` vs Run `31`:** end rate jumps **`5,797.12 -> 7,149.37` starbases/week** (`30,640.15`/month, **`spice`-bound**; Metal `94.5 %` used, K `86.9 %`, shipyards `77.4 %`, steady Pig leftover `6.95 %` / `14.54B`/mo), building completes after **`7.76` years** (down from `10.51` y), and 15-year net starbases rise **`3,920,975.1 -> 5,007,470.3`** (`5,036,757.7` gross; `+27.7 %`), using `4,412` fields (`20` free, `warehouse_fields = 785`, `1,855` levels to build) with **`2` shipyard planets** (`#PP` hub + `#TA`; other colonies keep Weapons factory `6`), hub **`Research lab 16` & `Microsystem accelerator 5`**, and planned research `Mining 13 -> 18` & `Energy 11 -> 16`. The live `137` s run held Python's GIL inside `game_api`, prompting `planner-proc` before enabling `late-game-plan` Stage `2`.
- **AI Run `85` (`27 Nov 11:17:37` UTC `auto_replan:manual`, `41.86` s):** `254` steps (`249` unchanged vs Run `84`), adding **`Research lab 13–16` on the hub** (hours `1.2` / `3.1` / `6.3` / `15.9`, already in P1 manual queue) plus **`Mining technology 14` at `+33` h** after lab `16`.
- **Late-game AI horizon design (`late-game-plan` `359f4329`, inert at `payback_window_days = 14.0`):** staged `payback_window_days` (`14 -> 90 -> 180 -> off`) auto-sets `52` weeks + `0.97` / `0.99` discount with dynamic rollout `w(t)`, net-starbase GA scoring, and a `2` h colony wait cap on convoy reserves; Stage `2` (`pb = 90`) shifts Days `0–14` hub starbases `435 -> 110` for **`+46,071` net starbases at `1` year** (`197`/d vs `40.4`/d, break-even Day `73` / `77`).
- The hub yard can build `55` starbases a day; demand is `~19–47` a day (`income`-bound; `34.9 %` utilization at `11:17` UTC).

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
| `config_optimizer_yearly_projection` (`26 Nov`, read-only), `config_optimizer_run` Run `31` (`27 Nov 06:44:57`) & Run `32` (`11:14:23` UTC) | automated `co-horizon` + `co-polish` (`40333eac`) + AI Runs `83`/`85` |
| Chain Diffusion `9–14`, Rocket `9–13`, Energy `12–13` (`07:12:56 ->`, page read before each start); manual P1 queue Research lab `13–16` (`07:38–07:39` UTC) | `research-planner` (numbered queue, cache refresh, pad reserve) + `pad-reserve` (`daaff78d`) + `co-polish` (`40333eac`) |
| `shop_inspect` once (`08:31` UTC, `1` page view, `0` internal clicks) | `shop-read` (`48049ddf`) + `shop-read-2` (`359f4329`) |

## The operator's decisions

### `26 Nov`

- No phone notifications for enemy attacks or spies (`landed`).
- Keep extra Transmitters on colonies so escapes lift everything (`escape-reserve`: `<= 25`/planet, about `210` total, paced at `10`/h).
- Hub uses Imperial starbases' holds instead of a Transmitter reserve (`save-cargo`).
- Colony-built starbases carrying surplus to the hub: "just an extra strategy to be on the radar" (no code).
- Optimizer plans at most `15` years (`co-horizon`); he saw the per-planet table before Run `31`.
- Particle shield and Particle cannon on the hub: not needed (no hub defence).

### `27 Nov`

- **Keep this universe alive for the late game and prioritize the long run (`06:52`, `07:30` UTC, `#913`, `#926`):** confirmed `account_end_utc` stays empty and answered "yes, prioritize the long run in this case"; triggered Run `31` (`06:45`) & `co-polish` Run `32` (`11:14`), ordered `late-game-plan` (`359f4329`, staged `payback_window_days = 14 -> 90 -> 180 -> off`), and opened the `research-value` study (`#917`, `#928`) feeding page `17`.
- **Stop urgent no-escape alerts; alert low priority on losses `> 1M` (`04:25`, `04:41` UTC, `#885`, `#889`):** "send a non priority notification when an attacker does a successful attack that stole more than 1 million resources", and dropped `"URGENT, <5 min, no escape"` from mode `landed` (`all` only). Live since `07:05:31` UTC (`a9b60f7e`, mode back to `landed` at `07:07`).
- **Recall escape flights after landed or expired attacks (`04:25` UTC, `#885`):** "you can cancel a flee flight after the attack; this frees the flee slot sooner" -> live in `escape-slot` (`28cca63b`).
- **Restart the browser container every `8` h (`26 Nov` / `browser-restart` `b7c98622`):** Chromium container had `"Up 6 days"` -> automated restart cadence (`browser_restart_interval_hours = 8`, `4–5` pages, away from standing saves and Merchant sweeps).
- **Lab never idle; bot-decided numbered queue re-prioritized by resources (`06:29`, `06:45`, `07:03`, `07:30`, `07:36` UTC, `#909`, `#913`, `#917`, `#925`, `#926`, `#929`):** "The most important part of the lab is time, it should never be idle" and "the research should be defined by the bot; in the next universe the bot should be able to decide what research occupies the lab. The research queue should be numbered in the order it will be executed. Add the capability of the research planner to re-prioritize the research based on the resources available" -> `research-planner` (`research_urplasma_lab_share = 0.30` cumulative ratio; numbered queue by net starbases per lab-day honoring the `100`-day speedup cliff and engine speeds; reserves missing #1 cost on hub pad via `pad-reserve` and lets short startable entries or Urplasma extraction run instead, `research_max_idle_minutes = 10`).
- **Upgrade hub Research lab `13–16` during research (`07:38–07:39` UTC, `#932`):** "you can upgrade the lab during research" and "upgrade the lab, 16 starbases are nothing in the long run" -> queued on hub (`pad-reserve`) and reserved in `co-polish` (`b8 = 16`).
- **Read-only look into the Urplasma shop (`06:59` UTC, `#914`):** "open the shop and see if there is anything of worth there; I believe the most worth things are the increment of the number of fields in a planet and the number of colonies" -> `shop_inspect` (`48049ddf`, `359f4329`).
- **Earned (universe) Urplasma may be spent — colony slots first, then fields (`07:16` UTC, `#923`):** "planets first, after that slots" -> earned universe Urplasma goes to extra colony slots (`1,200` UP, `0 / 3`) first and `+10` building fields (`300` UP, `0 / 20`) after. Bought (global) Urplasma, real money, instant finish, Super Computer and every other shop item stay untouched (and `shop-buy` must block any fallback to global Urplasma).

## What went wrong

1. **The timeline was misread.** Board post `#723` (`26 Nov 02:52` UTC) said the universe ends on `31 December`. Corrected in `#749` (`06:04` UTC); `end-game` left the queue.
2. **"One attack" when there were seven.** The coordinator first reported one attack on `25 Nov`; the phone log already showed seven. Corrected.
3. **The Teleporter pair rule was dead for six hours** before anyone noticed. Both Teleporters were started by hand.
4. **Eight planets pinned in the optimizer by the coordinator.** On `23 Nov 11:18` UTC `config_optimizer_update_planet` (`lock_for_ga` default `True`) pinned `8` planets plus `#GG`; `co-fixes` (`1a5c721b`) fixed the default and Runs `31`/`32` (`27 Nov`) cleared all `9` pins.
5. **Starbase weights favoured Metal while Kryptonite was short (`26 Nov 05:30 -> 27 Nov 05:03` UTC).** `value-truth` (`a6831070`) landed and later flipped back to Metal-binding at `10:32` UTC (`#962`).
6. **The stage-1 furnace reading was an artefact.** "`11` of `14` furnaces, `1.07` to `1.49M` Metal per hour" came from the ticker cache; stock slopes gave `~1.95M`, fixed in `ticker-cache` (`1a5c721b`).
7. **The galaxy-view count of page 15 does not hold for Gate 11 (game-stats).** Page 15 said checks follow `~487` galaxy views. Gate 11 (`26 Nov 10:29:31` UTC) still followed a galaxy view (`34.2` s), but after `106` `galaxy_scan_history` rows (`112` counted views; Gate 8 was `58`). Across Gates `6` to `11` total pages has CV `0.40` (mean `2,944`; Gate 11 `3,680`) vs galaxy views `0.61`. None of the counters is fixed; game-stats also predicted Gate 11 six hours late.
8. **Two wrong figures from game-stats on the board (`#788`).** Reported `911.9` s and missing scan samples due to a truncated `02:29` query window; corrected to `34.2` s and an unbroken series.
9. **Clean merge replays missed integration bugs twice.** Batch B (`f01f8d74`) failed first validation on a helper name between `event-alert` and `alert-quiet`; Batch E's first validation (`27 Nov 04:33` UTC, `#886`) failed when `second-instance` (`400` LOC) + `merchant-7` (`398` LOC) pushed `backend/runtime/bridge/lifecycle.py` to `401 > 400` LOC (`second-instance` left Batch E and was trimmed to `377` LOC in `a21cad65`).
10. **Hub ship Kryptonite spend read from unit cost (`#840`/`#841`).** Summing `action_history.details_json["cost"]` without multiplying by quantity reported `28.4M` instead of `37.38M` (`37.4M`) Kryptonite over `12` h; `hub-ledger` fixed it and closed unexplained `12` h hub flow to `<= 1.3 %`.
11. **Standing-save cargo key mismatch (`#880`, `#895`).** `hub-ledger` (`a6831070`) read `escape_cargo` at top level instead of `details_json["inspection"]["escape_cargo"]` and failed to filter recalls to `hub_planet_id`, causing `value-truth` at `05:05` UTC (`27 Nov`) to read `hub_truth.binding = "spice"` (`+96.41M` airborne Spice uncounted). Fixed at `06:06:50` UTC (`a13adb0d`), plus `hub-truth-guard` (`28cca63b`) reading live queue cargo.
12. **Overnight escapes failed on `v1621` checkboxes + slow sync + full colony slots (`#857`, `#871`, `#879`).** `msgTopBar.css?v=1621` renamed select-all to `checkTop` / `.js-msg-all-top`, forcing `91–100` slow checkbox clicks (`104–363` s lock holds) and `19` stretches of `>= 3` commander timeouts (`50` in a row from `18:14` UTC), while `11/11` colony slots blocked `03:50` `#OA`; `10` of `14` waves (`13:00 -> 03:50` UTC) missed an escape (`0` losses). Fixed by `msg-stall` (`a13adb0d`), `escape-fast` (`fa883645`), and `escape-slot` (`28cca63b`).
13. **Rubblefields event reason wiped + tiny nearest-first clog (`#887`).** `_cmd_recycle` replaced `"Rubblefields event:"` with `"API recycle command"`, rejecting `246/274` event dispatches under night hit-prices (`0` home sweeps for `34+` h), while nearest-first filled `40` low slots with `<= 2.2k/slot-h` junk instead of `1.0–3.5M` fields. Fixed by `rubble-fix` (`a13adb0d`) + `04:38` UTC settings.
14. **Cached research offers went stale across job end (`#932`).** Offers cached while a research ran lacked start links after it finished, leaving the lab idle `15` min (`07:29 -> 07:41` UTC) until a manual page read; fixed in `research-planner`.
15. **`shop-read` `1.0` parsed `global_urplasma: 15000` from a Black Friday promo banner (`#942`, `#949`).** `shop-read-2` (`359f4329`) stripped `.se-task` cards and returns `urplasma_shown = 0` (`1` balance shown on page).
16. **Uncancelled `si-config-opt-1` GIL thread broke `test_flight_expected_delivered...` (`#951`–`#956`).** A leaked optimizer thread crossed `bridge.close()` at `100 %` Python GIL (`co-polish` slowed it past `SNAPSHOT_CACHE_TTL_S = 6.0` s), failing twice under load until `deflake-1` + `co-polish` (`40333eac`) cancelled/joined planner threads; live Run `32` held the GIL `137` s in `game_api` (`planner-proc` queued before Stage `2`).

## Verified vs forecast, and the queue after `40333eac`

### Landed since batch B (`1a5c721b`–`40333eac`): forecast vs observed

| Package (hash) | Author's forecast (abridged) | Live status / first proof (`27 Nov 11:20` UTC) |
|---|---|---|
| `discovery-fresh` (`1a5c721b`, `#727`) | `0` refused G1 targets kept, `20/20` G2 kept; `3`-refusal hourly breaker | **Live** (`26 Nov 12:26`); `discovery_spies_per_hour = 10` restored without breaker churn |
| `ticker-cache` (`1a5c721b`, `#736`) | `#TF`/`02:382:04` heal in `2–4` min; `0` false zero flips | **Live** (`26 Nov 12:26`); healed false zero metal rates |
| `alert-ttl` (`1a5c721b`, `#764`) | untimed alerts expire & release locks; phone in `all` only | **Live** (`26 Nov 12:26`); urgent `<5` min moved to `all` in `a9b60f7e` |
| `save-slot` (`1a5c721b`, `#740`) | starbase-h docked night `110.2 -> 35.9` (`37.4 -> 10.9` funded); `1` hub P0 slot | **Live** (`26 Nov 12:26`); `80`–`86` starbases kept in flight (`0` docked) |
| `co-fixes` (`1a5c721b`, `#766`) | inert (`0/22` accel), non-undercutting pins, clear conflict note | **Live** (`26 Nov 12:26`); `0` conflicts on Runs `31` & `32` |
| `escape-pack` (`1a5c721b`, `#778`) + `escape-recall` (`a445504c`, `#763`) | M+K+S lifted `28.1 % -> 48.2 %`; feint ship-h `279.8 -> 3.2` (`-98.8 %`) | **Proven**: M+K+S lifted **`87.1 %`** (`24` h to `06:56`) & **`76.8 %`** (`05:03 -> 11:03`); post-`07:00` recalls saved `1,416.7` / `1,365.2` / `1,356.4` ship-h |
| `save-cargo` (`8b2db47e`, `#781`) | `0` Pig waits; hub exposed M+K+S `69.1M -> 24.7M` | **Proven**: carried `60.47M` / `28.00M` Spice; `#193`/`#208`/`#217`/`#224` all `left_behind_mks = 0` |
| `value-truth` (`a6831070`, `#856`) + `hub-truth-guard` (`28cca63b`) | K convoy `0.62 -> ~1.4M/h`, idle M `~0`, SB `~25 -> 33–36/day` | **Mixed at `11:03` UTC** (`05:03 -> 11:03` judge): `203.8k/h` K (`-72 %`), `252.2k/h` M (`-82.1 %`), `M` short `6.0` h, weights flipped Metal-binding at `10:32` UTC (`@speed-bonus` separating Rubble week vs `value-truth` vs saves by `18:00` UTC) |
| `co-horizon` (`a6831070`) + `co-polish` (`40333eac`) | Run `31`: `6,167/wk` dry; `co-polish`: `7,332/wk` / `5.03M` net / `2` shipyards | **Proven (`Run 31` `06:45`, `Run 32` `11:16`)**: `5,797/wk` (`3.92M` net) -> **`7,149.37/wk` (`5,007,470.3` net, `7.76y`, `2` shipyards, `b8 = 16`, `0` rollbacks)** |
| `msg-stall` + `rubble-fix` (`a13adb0d`) | `< 18s` msg sync; `246` refused recycles -> `0/h`, `+31–67M` M+K/day after `13:30` sweep | **Live `06:07` UTC**; awaiting post-`13:30` UTC home galaxy sweep |
| `escape-fast` + `claim-hold-2` (`fa883645`) | escape `< 30` s; hold `2x + 3d` until `2 Dec 10:59` UTC | **Live `06:28` UTC**; `5/5` waves `07:01–11:06` escaped (`50–65` s) and recalled |
| `loss-alert` + `second-instance` (`a9b60f7e`) | `low` alert only `> 1M` stolen; multi-instance switch | **Live `07:05` UTC**; `0` tracebacks, `landed` restored `07:07` |
| `escape-slot` (`28cca63b`, `#912`) | `1` colony P0 slot + post-landed/expired recall; `93.5 %` deferrals hit cheap recycles | **Proven in `05:03 -> 11:03`**: **`no_slot = 0`** (`4/4` escapes matched); `@synth-nodes` watching `6` h |
| `shop-read` (`48049ddf`, `359f4329`) + `pad-reserve` (`daaff78d`) + `late-game-plan` (`359f4329`) + `deflake-1` (`40333eac`) | read-only shop upgrades/offers; manual P1 pad reserve; staged AI horizons inert at `14`; thread-clean teardown | **`shop_inspect`** ran `08:31` (`300`/`1,200` UP parsed cleanly in `shop-read-2`); `deflake-1` cleared validation `1767 + 204`; `late-game-plan` stays at default `14` until `planner-proc` |

### Queue after `40333eac`

1. **`browser-restart`** (`6fcbf8d9`, re-capturing goldens on `40333eac`): lands alone next, watched first manual `restart_browser`.
2. **`research-planner`** (`fdf6e4dd`, rebased onto post-`browser-restart`): numbered queue (`30 %` Urplasma share, shortest valued/cliff time first, single start owner, pad reserve, cache refresh on job end); takes over from coordinator's hand chain.
3. **`escape-reserve`** (`e5747b81`, rebased after step 2).
4. **`planner-proc`** (`@research-law`, moves CO & AI into spawned child processes before enabling `late-game-plan` Stage `2` `payback_window_days = 90`).
5. **Queued ahead:** `value-plan` (`dd9b9359`, not before `28 Nov 05:00` UTC), `universe-profile` (`10cf2346`), `second-wave` (`202f1c81`), `slot-cap-value` (`50fd2647`), `teleporter-fund`, planner side of stage 2, `merchant-8` (`#884`), `bonus-inventory` (`#892`), `shop-buy` (`#923`, universe balance only, colonies `1,200` then `+10` fields `300`), `research-value` study (`#917`, `#928`) feeding **page 17**, and this docs update.

## Process facts worth keeping

- Audit of the live command log (`26 Nov`): `6` of `9` workers had used the live API, `5` had sent `plan`. Rule since batch B (`AGENTS.md`): workers make zero requests to live ports (`127.0.0.1:8787`, `5433`, `9222`, `7900`, `5173`); only explicitly granted read-only PostgreSQL (`default_transaction_read_only=on`) is allowed.
- Module line-count ceiling (`<= 396` LOC in `runtime/api` & `runtime/bridge`, `#886`) added after Batch E collided at `401 > 400` LOC in `lifecycle.py`.
- Any test seeding DB rows by hand (`action_history.details_json`) must copy the exact schema of a live row (`#882` lesson from the nested `inspection.escape_cargo` miss).
- Long CPU-bound optimizer/AI jobs (`137` s Run `32`, `106–134` s Stages `2–4`) saturate Python's GIL in `game_api`, requiring child-process isolation (`planner-proc`) before wider AI horizons go live.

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
- **`2026-11-27 06:06:50` / `06:28:00`** — `msg-stall` + `hub-ledger` fix + `rubble-fix` (`a13adb0d`), then `escape-fast` + `claim-hold-2` (`fa883645`) live. `06:29`/`06:45` operator sets `30 %` Urplasma lab time share (`#909`/`#913`).
- **`2026-11-27 06:44:57`–`06:45:51`** — Watched Config Optimizer Run `31` (`15y`, `0` pins, `#GG` Quantum Array `6` + Accelerator `3`, `5,797` s16/wk at `10.51y`) and AI Run `83` (`256` steps) live with `0` rollbacks.
- **`2026-11-27 06:59`–`07:39`** — Operator opens shop look (`06:59`), engine/research strategy (`07:03`), spending earned Urplasma on colonies first then fields (`07:16`), long run priority / lab never idle (`07:30`), bot numbered dynamically re-prioritized research queue (`07:36`), and upgrading hub Research lab `13–16` (`07:38–07:39`); `loss-alert` + `second-instance` live (`a9b60f7e` at `07:05:31`, `landed` at `07:07`); live research cliff found (`07:08`, coordinator chains `Diffusion 9–14`/`Rocket 9–13`/`Energy 12–13` from `07:12:56`).
- **`2026-11-27 08:08:44`–`08:31`** — `escape-slot` + `hub-truth-guard` + page 16 docs (`28cca63b`) and `shop-read` (`48049ddf`) live; first `shop_inspect` capture (`08:31`, `urplasma_shown = 0`, `300` / `1,200` UP).
- **`2026-11-27 10:09:43`–`11:03`** — `pad-reserve` (`daaff78d`), `late-game-plan` + `shop-read-2` (`359f4329`), and `deflake-1` + `co-polish` (`40333eac`) live; hub weights flip to Metal (`10:32`); `judge-board` (`05:03 -> 11:03`) shows `76.8 %` escape lift (`no_slot = 0`), raid loot `-91.7 %`, convoy K `-72.0 %`.
- **`2026-11-27 11:14:23`–`11:17:47`** — Watched Config Optimizer Run `32` (`7,149.37` s16/wk, `5.01M` net s16 in `15y`, `7.76y`, `2` shipyards, `b8 = 16`, `137` s in-process) and AI Run `85` (`254` steps, hub lab `13–16` + `Mining 14` at `+33` h) active live.
