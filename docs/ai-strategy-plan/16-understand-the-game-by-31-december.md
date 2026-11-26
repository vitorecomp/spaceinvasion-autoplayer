# Understand the game by 31 December, then start a new account

**Status: active plan (`2026-11-26`, updated `11:30` UTC; `main` = `0af75c2e`).** This page replaces [page 15](15-the-week-to-first-december.md). The operator, at `06:01` UTC on `26 Nov`: "this universe will be kept running, it will not end by December 31; this date is our deadline to understand the game, and go to a new account. Maybe I will keep this account as well just for fun." A new test universe is planned for Q2 2027, and his instruction was "act as calm as you want to validate everything for the mid and end game". So **31 December is a deadline for understanding the game, not the end of this account**. All times are UTC unless marked local (UTC−3).

## In short

- The account keeps running after 31 December, which is now the deadline for understanding the game.
- A new account in another universe follows that deadline, and this account may keep running beside it.
- The coordinator first read the deadline as the end of the universe and corrected it three hours later.
- Each behaviour change lands alone and is judged for a day against a forecast its author posted before landing.
- Every enemy attack wave since the account crossed the attack threshold was recalled by the attacker before arrival.
- Escape flights leave within about a minute of detection, but they lift little of the stock on the pads.
- Starbases now stay in flight on a standing escape, and those built afterwards wait docked for a free save slot.
- The hub is short of Kryptonite while Metal sits idle, and the live starbase weights still point the other way.
- The game showed a verification page this morning, and the operator cleared it in sixteen minutes.
- That check does not fit the earlier galaxy-view reading of the trigger, so the trigger is an open question again.
- Every setting and action changed by hand is listed below with the rule that must replace it.

## The horizon

1. **Deadline, not an end (operator, `26 Nov 06:01` UTC / `03:01` local)**: this universe keeps running after `31 December`; that date is the deadline to understand the game and move to a new account. The operator may keep this account "just for fun".
2. **Consequences**:
   - `account_end_utc` stays empty on this account for good. The `end-game` package (`5c3be5a9`) left the landing queue; it stays inert without a date and comes back for an account that really has an end.
   - With no terminal date, what compounds counts (payback of mines, furnaces, accelerators). No design is argued from "the account ends".
   - Page 15 ("the week to first December") is superseded.
3. **A second account in another universe** is on the table (the game allows one account per universe). It needs the bot to run a second instance beside the live one; the operator registers that account only on its start day. Not built yet; the package is not briefed.
4. **Pace**: one behaviour change per landing, each alone, each judged for 24 h against the forecast its author posted before landing. Fix packages ride in batches. `8` to `12` commits a day on `main`, one commit per landing.

## What carries over from page 15

- The galaxy-hit counter, quiet hours and the night sweep block (`commander-flow`), the galaxy budget for spies, recycles and attacks (`galaxy-budget-1`), target discovery and the hourly price of a galaxy hit are on `main`. The galaxy-view law that motivated them is in question after Gate 11 (see "What went wrong").
- Single-package landings, no landing while a verification gate is open, and no worker request to the live API (the `AGENTS.md` rule, live since batch B).
- The starbase program at the hub, the hub lender, the furnace rules (stage 1), the accelerator payback gate, starbase safety and the end-date setting (left empty).

## Landings of the local day `26 Nov`

| # | UTC live | Hash | What |
|---|---|---|---|
| 1 | `03:16:37` | `d599a006` | Safety A = `escape-miss` (`9ce3fecd`) + `standing-save` (`294e4ec0`): attack alerts are kept until arrival, the escape goes first (`P0`), starbases stay in flight on a standing escape. `1526` + `198` tests. |
| 2 | `07:47:07` | `f01a9c61` | `alert-quiet`: setting `operator_alert_hostile_mode` (`all` / `landed` / `off`, default `landed`) — no phone message for enemy spies or attacks that do not land. `1532` + `198` tests. |
| 3 | `11:24:23` | `0af75c2e` | Batch B = `raid-colony-1`, `loot-split`, `event-alert`, `env-seeds`, `nav-stale-retry`, `agents-md-live-rule` (six packages). The first run failed validation on one stale helper name between `event-alert` and `alert-quiet`; a rebase to `f01f8d74` fixed it, and nothing reached the bot. `1591` + `201` tests. |

## Measured on the live account

### Attacks after crossing 500,000 points

- The account crossed `500,000` points at the `17:00` UTC ranking check on `25 Nov`: attack zone `7 -> 8` (players two zones up or down may attack). First attack alert `19:24` UTC on `25 Nov`.
- From then to `10:00` UTC on `26 Nov`: `16` attack waves, about one an hour, each by a different strong player (`16` to `20` planets), with spy probes sent from freshly founded colonies in galaxy `02`. **Every wave was recalled by the attacker `64` to `180` s after the bot first saw it.** Nothing was lost: no defender battle report, and planet stocks before and after each arrival match (`0` unexplained drops in `884` snapshot pairs over `2.5` h at the last check).
- Under landing A the `P0` escape leaves `46` to `66` s after detection. Cost of a feint: the colony's hulls are away for a `2.19` h round trip (`83` and `197` ship-hours in two measured waves; replay of waves `9` and `11`: `279.8` ship-hours, `3.2` with the queued `escape-recall`).
- Escapes lift little of what is on the pads: the last `7` escapes lifted `28.1 %` of Metal + Kryptonite + Spice (`17.9M` on the pads). Causes: colonies hold no Transmitters (cargo `250k` each), and escape packing loaded Pig iron first.

### Phone alerts

- Operator, `06:38` UTC: "stop the attack notifications". Since `f01a9c61` (`07:47` UTC) waves produce no phone message; `runtime_events` rows are still written. Verified on the waves of `08:54` and `09:56` UTC.

### Standing save (starbases kept in flight)

- First standing save `03:20:31` UTC: `51` starbases left the hub at `30 %` speed to `02:380:08`, turned at `08:55:55`, home about `14:31` UTC. Starbase `#52` left on the second save slot at `03:22:12` (home about `14:33`).
- Both save slots busy, so the starbases built since then sit docked: `8` docked, `52` in flight, `60` owned at `10:30` UTC. Fixes queued: `save-slot` (last unattacked slot, fast second fleet) and `save-cargo` (the save carries the hub's surplus above a working reserve).

### Verification gate

- `10:29:38` UTC: the game showed its verification page at Step 2 of a raid dispatch. The bot paused, sent "SpaceInvasion bot paused" to the phone by itself, and waited. The operator solved it and pressed Resume at `10:45:32` (`16` minutes). First gate in the `7.2` h run since `03:17` UTC. Nobody but the operator ever touches a gate.
- Measured on read-only PostgreSQL (`runtime_events` `id = 148`, detected `10:29:31`): the check came on `internalFleet` during an `ATTACK`, `34.2` s after the last `galaxy_scan_history` row, with `galaxy_views_since_gate = 112`, `pages_since_previous_gate = 3,702`, and `106` `galaxy_scan_history` rows since the Gate 10 clear (`25 Nov 18:03:01`, `16.4` h earlier). See "What went wrong".

### Throughput since landing A (`03:17 -> 09:00` UTC, `5.7` h)

- `218` game pages per running hour (baseline `211` to `260`), `33.6` executed actions per hour, `3.0` raids per hour, loot `70.6M`.
- Starbases ordered: `47` on `25 Nov` (`16` orders); `15` in the first `10.5` h of `26 Nov`. All on the hub.

### Furnaces (stage 1, landed `25 Nov`) and the resource that is short

- Stage 1 works: furnaces smelt when the colony's next build has its Pig iron covered and stop when it does not (`30` furnace switches in `12` h). Metal smelted about `1.95M` per hour by stock slopes at `03:00` UTC. `hourly_production_history.metal_per_hour` under-reports (ticker cache defect, fix `ticker-cache` queued).
- **New, `10:16` to `10:50` UTC: since about `05:30` UTC the hub is short of Kryptonite, not Metal.** Hub stock in M (Metal / Kryptonite): `20:40` UTC `25 Nov` `1.3 / 14.2`; `05:01` `2.4 / 7.2`; `08:00` `8.3 / 4.1`; `10:00` `10.8 / 4.6`. What the hub had for ships `23:31 -> 10:16`: Metal about `5.2M` per hour, Kryptonite about `2.5M` per hour = `1.74` against `1.23` starbases per hour.
- Where the Kryptonite went in `12` h: hub -> colonies `20.6M` (for colony builds), hub builds `9.2M`, hub research `4.4M`, ships `28.4M`; colonies -> hub by convoy `7.4M`. Colony Kryptonite stock `9.4M -> 18.2M` in ten hours. Hub convoys fly with `17` to `24` Recyclers (`0.42` to `0.60M` per trip, `2` h `22` m round trip, holds full).
- The live starbase weights still say Metal `1.0`, Kryptonite `0.268`, Pig `0.488`, Spice `0.215` — the opposite of what is short. Packages that extend these weights (`weights-live`, planner side of stage 2) are on hold; `value-truth` (weights from what is left for starbases after the build program) and `hub-ledger` (a report) are ordered.
- The hub ordered `135` Transmitters in tens between `05:15` and `09:40` UTC (`3.4M` Metal + `3.4M` Kryptonite).

### Teleporter (first live test)

- The pair rule never fired by itself (`P2`, paid from stock above `P0`/`P1` needs). Both level-1 Teleporters were started by hand: hub `05:03` UTC, `#GG` `05:04` UTC.
- Charge law measured: particles per hour = the planet's surplus energy, `1:1`; `50,000` particles to activate. With the Spice mines set to `0 %` by hand (hub `05:34`, `#GG` `05:35`): hub `786 -> 23,240` between `05:27` and `08:57` (about `6,500` per hour, full about `13:05` UTC); `#GG` `502 -> 12,808` between `05:29` and `08:58` (about `3,590` per hour, full `19:20` to `20:40` UTC).
- The bot's `teleporter_inspect` reads the wrong page (building detail instead of the fleet page). Package `teleporter-fund` is designed and waits for the first jump.

### Config Optimizer

- Run 30 (`23 Nov 23:01` UTC) is still in force and has not been re-run. A bare `config_optimizer_run` would crash today (the hub's forced warehouse levels give `248` fields against `236`).
- `9` planets were pinned in `manual_planet_configs`: `8` by the coordinator's own `config_optimizer_update_planet` calls of `23 Nov 11:18` UTC (the `lock_for_ga` default pins the whole planet), `#GG` by a console edit of `21 Nov 17:05` UTC.
- The optimizer has no notion of time. Run 30's own 15-year projection: `129 -> 1,420` starbases a week against a target of `20,512` (never completes). Package `co-horizon` (`8a71d7c3`, not landed): horizon `15` years (the operator's number), Microsystem accelerator allowed on every planet, a Teleporter on every planet, pins cleared: `4,239,705` net starbases in `15` years against `83,011`; next `14` days `404 -> 444` planner steps and `125.4 -> 154.0` orderable starbases (no dip). The longer the horizon, the fewer starbases in year 1.
- The hub yard can build `55` starbases a day; demand is about `20` to `47` a day (income-bound). No colony builds starbases (colony Weapons factory `0` to `7`) and none will in the next `14` days.

### Target discovery

- "This user can't be attacked!" means the Spacia despawned. Refusal rate by age of the scan: under `6` h `1.7 %`, `6` to `24` h `10 %`, `1` to `3` days `57 %`, `3` to `7` days `100 %`. Fix `discovery-fresh` queued.

## Changed by hand (each must become a rule or a default)

### Settings

| UTC | Setting | From -> to | Why | Restore / replacing rule |
|---|---|---|---|---|
| `01:51` | `discovery_spies_per_hour` | `10 -> 0` | probes were wasted on stale scans | back to `10` when `discovery-fresh` is live |
| `02:10` | `operator_quiet_hours_utc` | `03:30-13:30 -> 03:00-13:30` | the coordinator's assumption of the operator's sleep; unconfirmed | when the operator answers |
| `07:47` | `operator_alert_hostile_mode` | (new) `landed` | operator's request | — (the default of `f01a9c61`) |
| — | `account_end_utc` | stays empty | no account end | — |

### Actions on the live bot

| Action | Replacing rule |
|---|---|
| Stopgap escape watcher on the host (fired once, `02:39:42` UTC on `#GG`; stopped after landing A) | the `P0` escape of landing A (`d599a006`) |
| Backup gate watcher stopped `02:49` UTC | the bot's own phone alerts (they work) |
| `build` Teleporter on the hub and `#GG` (`05:03` / `05:04` UTC) | the Teleporter pair rule, which never fired by itself — not fixed yet |
| `throttle_building` Spice mine `0 %` on the hub and `#GG` (`05:34` / `05:35` UTC) to charge the Teleporters faster | `teleporter-fund` (designed, waits for the first jump) |
| `teleporter_inspect` twice; fleet and economy pages fetched through `sync_economy` + `navigate` | `teleporter_inspect` reading the fleet page — part of `teleporter-fund` |
| `config_optimizer_yearly_projection` (read-only) | none needed |

## The operator's decisions of `26 Nov`

- No phone notifications for enemy attacks or spies (done, mode `landed`).
- Keep a set of extra Transmitters on the colonies so an escape can lift everything (`escape-reserve`: about `210` Transmitters = `5.25M` Metal + `5.25M` Kryptonite, built gradually; the coordinator owes him the pacing before it is live).
- The hub uses the Imperial starbases' holds instead of a Transmitter reserve (`save-cargo`).
- Colony-built starbases carrying the surplus to the hub: "just an extra strategy to be on the radar" (no code).
- The optimizer may plan for at most `15` years (`co-horizon`); he sees the per-planet before/after before the one run.
- Particle shield and Particle cannon on the hub: not needed (the shield protects only defence units and solar cells from the cannon; the cannon only destroys defence; the hub has no defence).

## What went wrong

1. **The timeline was misread.** Board post `#723` (`02:52` UTC) said the universe ends on `31 December`. The operator meant a deadline to understand the game; the coordinator corrected it in `#749` (`06:04` UTC). The `end-game` package left the queue.
2. **"One attack" when there were seven.** The coordinator first told the operator about one attack on `25 Nov`; the phone log already showed seven. Corrected.
3. **The Teleporter pair rule was dead for six hours** before anyone noticed. Both Teleporters were then started by hand.
4. **Eight planets pinned in the optimizer by the coordinator.** On `23 Nov 11:18` UTC the coordinator's `config_optimizer_update_planet` calls (meant to cut the Pig iron mine target) pinned the whole planet each time, because `lock_for_ga` is the default. Under a 15-year horizon, keeping those pins plus `#GG`'s costs most of the gain (`co-horizon`'s table: `113,290` net starbases with pins kept against `4,239,705` with pins cleared). `co-fixes` changes the default.
5. **The starbase weights point the wrong way since about `05:30` UTC.** They still rank Metal far above Kryptonite while Kryptonite is the short resource at the hub. Everything that extends them is on hold behind `value-truth`.
6. **The stage-1 furnace reading was an artefact.** "`11` of `14` furnaces, `1.07` to `1.49M` Metal per hour" came from the ticker cache; stock slopes gave about `1.95M`.
7. **The galaxy-view count of page 15 does not hold for Gate 11 (game-stats).** Page 15 said checks come right after a galaxy view, about every `487` views. Gate 11 (`10:29:31` UTC) still came right after a galaxy view (`34.2` s), as all eleven recorded checks did, but after only `106` `galaxy_scan_history` rows (`112` counted views) since the previous check, against `459` to `553` before four of the five checks before it (Gate 8: `58`). Across the six checks with a complete page ledger (Gates 6 to 11), total pages since the previous check has the smallest spread (coefficient of variation `0.40`, mean `2,944`; Gate 11 `3,680`, Gate 9 `3,743`) and galaxy views the largest (`0.61`); none of the counters is fixed. So "budget galaxy hits, not pages" is not proven, and neither is the galaxy-hit price used by `view-price` and the sweep and recycle rules. Game-stats also predicted the next check for `16:00`–`18:30` UTC on `26 Nov`; it came about six hours earlier.
8. **Two wrong figures from game-stats on the board.** In `#788` game-stats posted that Gate 11 came `911.9` s after the last galaxy view and that the galaxy-hit counter had no samples from `02:25` to `10:45` UTC. Both came from a wrong timestamp in its own query (a window ending at `02:29` instead of `10:29`); the measured values are `34.2` s and an unbroken series. Corrected on the board.
9. **A clean merge replay was taken for a clean integration.** Batch B was measured clean by replaying each branch on top of the others, but its first validation run failed on one stale helper name between `event-alert` and `alert-quiet`; a rebase to `f01f8d74` fixed it before anything reached the bot. When two packages touch the same file, the authors say so on the board before the batch is assembled.

## The queue after batch B, and what each package must prove on its first day

Order of landing:

1. Fix batch (one commit): `discovery-fresh`, `ticker-cache`, `alert-ttl`, `save-slot`, `co-fixes`, `escape-pack`.
2. Alone, each watched: `escape-recall` -> `save-cargo` -> `co-horizon` (then one watched optimizer run) -> `value-truth` -> `weights-live` -> `second-wave` -> `escape-reserve` -> `teleporter-fund` -> planner side of stage 2 -> `slot-cap-value`.
3. Inert, in any batch: `hub-ledger`, this page.
4. Not briefed yet: the second-instance package.

Forecasts are the authors' own, from their posts on the board:

| Package (hash) | Behaviour it changes | Number that will be checked (author's forecast) | When |
|---|---|---|---|
| `discovery-fresh` (`e6fef187`, `#727`) | discovery spies only targets whose slot scan is at most `24` h old; a "can't be attacked" refusal blocks the target until a newer scan shows an attackable owner; `3` refusals in an hour pause discovery for the rest of the hour | replay of the `00:51` UTC run: `0` of the `11` refused galaxy-`01` targets chosen, `20` of `20` fresh galaxy-`02` targets kept; breaker would have tripped at `01:05:25` UTC | first day after the fix batch, with `discovery_spies_per_hour` back at `10` |
| `ticker-cache` (`bd735ecd`, `#736`) | a page without a furnace ticker no longer writes a zero Metal rate; wrong zeros heal from normal reads | `#TF` and `02:382:04` heal within about `2` to `4` min of boot; `0` false `{"resource2": 0}` flips (`17` in `9` h before) | first day after the fix batch |
| `alert-ttl` (`b83c7b39`, `#764`) | unseen untimed alerts expire and release planet locks; the phone message only in mode `all` | none posted | first day after the fix batch |
| `save-slot` (`ed20461f`, `#740`) | a standing save may take the last unattacked slot; one hub slot always reserved for `P0`; the second save fleet flies at `100 %` also in quiet hours; `escape_blocked_no_slot` counter | starbase-hours docked in the first night: `110.24 -> 35.86` on the observed pace, `37.36 -> 10.91` at the funded pace; `+0` hub slots; `-7.9` / `-2.2` net pages a night | first full night after the fix batch |
| `co-fixes` (`60ab9089`, `#766` / `#768`) | a pin never undercuts built, reserved or prerequisite levels; single-building edits pin only the edited buildings; one quiet phone note per new `field_conflict`; a clear message instead of the `248/236` crash | inert on the live plan: `0` of `22` live accelerator steps affected | first day after the fix batch |
| `escape-pack` (`244bfa93`, `#780`; forecast in `#778`) | escape packing loads Metal, Kryptonite and Spice first, Pig iron only if hold is left | share of Metal + Kryptonite + Spice lifted over the last seven escapes: `28.1 % -> 48.2 %` | next escapes after the fix batch |
| `escape-recall` (`39128802`, `#763`) | a `P0` escape is recalled once the attacker recalled and two home reads `>= 30` s apart show no attack on that planet | ship-hours of a feint: waves `9` and `11` replayed `0.99` and `2.24` against `83.06` and `196.72` (`3.23` against `279.78`, `-98.8 %`) | first live feint after it lands |
| `save-cargo` (`a9657024`, `#781`) | the hub's standing saves carry its surplus above a working reserve, Kryptonite then Metal then Spice, never Pig iron | `0` waits on every resource; hub exposed Metal + Kryptonite + Spice on the first night: average `69.06M -> 24.66M` (`64 %`) | first loaded flight and first night after it lands |
| `co-horizon` (`8a71d7c3`, `#766`) | the optimizer plans over `15` years with accelerators and Teleporters on every planet; landing changes nothing until one watched run | after the watched run: next `14` days `404 -> 444` planner steps, `125.4 -> 154.0` orderable starbases, no dip | after the watched optimizer run |
| `escape-reserve` (`#778`, not frozen) | `25` per planet at most of Transmitters kept on each colony for the escape only, built on the hub and stationed, flying the hub convoy under a coverage guard | Metal + Kryptonite + Spice lifted over the last seven escapes: `17.90M` of `17.90M` (`100 %`) with `217` Transmitters at the old cap of `30` (`210` at `25`); raids per hour stay at `3.17` | first escapes after it lands |

## Process facts worth keeping

- Audit of the live command log: `6` of `9` workers had used the live API, `5` had sent `plan`. Rule since then (`AGENTS.md`, live with batch B): workers make zero requests to the live ports; the coordinator fetches snapshots and pages.
- The stage-1 reading "`11` of `14` furnaces, `1.07` to `1.49M` Metal per hour" was an artefact of the ticker cache; stock slopes gave about `1.95M`.
- The Teleporter pair rule was dead for six hours before anyone noticed.

## Log (UTC, newest last)

- **`2026-11-25 17:00`** — The account crossed `500,000` points (attack zone `7 -> 8`). First attack alert `19:24` UTC.
- **`2026-11-26 01:51` / `02:10`** — `discovery_spies_per_hour` `10 -> 0`; `operator_quiet_hours_utc` start `03:30 -> 03:00` (both by hand, see the table above).
- **`2026-11-26 02:52` -> `06:04`** — `#723` read `31 December` as the end of the universe; `#749` corrected it after the operator's message of `06:01` UTC.
- **`2026-11-26 03:16:37`** — Landing A (`d599a006`). First standing save `03:20:31` (`51` starbases), second slot `03:22:12`.
- **`2026-11-26 05:03`–`05:35`** — Teleporters started by hand on the hub and `#GG`; their Spice mines set to `0 %` by hand.
- **`2026-11-26 07:47:07`** — `alert-quiet` live (`f01a9c61`); no phone message on the waves of `08:54` and `09:56` UTC.
- **`2026-11-26 10:29:38` -> `10:45:32`** — Verification gate at Step 2 of a raid dispatch, cleared by the operator in `16` minutes.
- **`2026-11-26 10:16`–`10:50`** — The hub found short of Kryptonite, not Metal, since about `05:30` UTC; `value-truth` and `hub-ledger` ordered, `weights-live` and stage 2 on hold.
- **`2026-11-26 11:24:23`** — Batch B live (`0af75c2e`), after a first validation run failed on one stale helper name and was fixed by a rebase to `f01f8d74`.
