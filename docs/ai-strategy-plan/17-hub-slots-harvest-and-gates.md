# Hub slots, harvest reach, and gates

**Status: active plan extending [page 16](16-understand-the-game-by-31-december.md) (`2026-11-29`, `02:35` UTC; `main` = `45e3448c`).** This page **extends [page 16](16-understand-the-game-by-31-december.md)** rather than replacing it: the `31 December` horizon (`account_end_utc` empty, understand the game by `31 December` and then start a second account while keeping Universe 31 alive for the late game) and all standing decisions from page 16 **stay in effect**. All times below are **UTC** unless explicitly marked local (`UTC−3`); note that `daily_report_2026-11-28.md` (`19:00` / `22:40` / `00:10` local, covering the scoreboard to `21:05` UTC and events to `03:10` UTC `29 Nov`) recorded events in local time, converted here to UTC. Every rule, change, and open thread is marked **`LANDED (<hash>)`**, **`BUILT, NOT LANDED`**, **`ORDERED`**, or **`OPEN`**.

## In short

- **Horizon and page-16 decisions stay:** `account_end_utc` remains empty, the bot runs for the long run (Universe 31 stays open past `31 December`), earned Urplasma goes to colony slots then fields (`urplasma_shown = 0` today), and `×5` boost day is targeted for `16 December 14:00` UTC (prepared, never before).
- **Universe 31 milestone (`28 Nov`):** owned Imperial starbases climbed `86 -> 97` (`11` ordered, `0` lost), and all `21` enemy attack waves tracked through `01:40` UTC `29 Nov` escaped and recalled cleanly with `0` stolen or destroyed.
- **Debris reach (`rubble-reach`, `LANDED 42704bed`):** the planner previously ignored own planets and truncated at `scan_ts[:2000] -> linear[:200]`, seeing only `100.8M` of `1,187.7M` known debris (`#TB` `22.99M`, `#GG` `20.57M`, `#TT` `19.24M` missed); `~55M` was brought to the Hub in three hand-queued flights before `18:01` UTC, after which the bot harvested own-planet and wrapped `02:001..02:050` fields itself (`656.4M` in top `200`), though tiny `20`-`s11` flights, empty-origin `#TC` rows, and hub-raid priority still remain (`ORDERED`: `hub-drain` Landing 2).
- **Fleet-message blind spot (`LANDED be40aee0` + `sync-bound`, `BUILT, NOT LANDED`):** `fleet` folder reads stalled from `13:28:23` to `21:44:45` UTC (`20s` tick budget + permanently `batch_due` `battle` messages) and deletions had stalled since `27 Nov 08:21:58` UTC (`18s` timeout + `1,000+` checkbox RPCs); bounded `sync_messages` (`45s` cap) is ready behind `transmitter-ajax`.
- **The Hub's `14` fleet slots (`#1163`, `#1267`, `#1293`, `#1297`):** `61.9%` raids (`7.66` slots) + `22.8%` outgoing transports + `11.9%` `s16` saves + `1` permanent escape slot pinned the Hub at `12–13/14`, stranding `905` Recyclers for hours and blocking colony `escape_reserve` in `72%` (`31/43`) of post-Landing-Y samples; three `hub-drain` landings and `standing-save-sync` (`~14–17` slot-h/day saved across `77.4%` dual-save snapshots) close this gap.
- **Research lab `16` reserve stalled starbases (`lab-jit`, `BUILT, NOT LANDED`):** `Mining 14` (`13d 4h` / `316.1h` at lab `14`, ends `11 Dec 18:52` UTC) self-started at `14:49:02` UTC (`160.1s` idle), while Hub `Research lab` (`b8`) was already `L15`; reserving `26.21M M + 9.83M S` for `b8 L16` too early halted all Hub starbase orders after `19:20` UTC (`102.5–106.6` Starbase-days delayed) and leaked `77` Transmitters (`00:08–01:33` UTC). `lab-jit` (`021bf5a8`) frees the reserve until `09 Dec 02:59` UTC, releasing `9` starbases at once in replay.
- **Transmitter AJAX change (`v=1665`, `transmitter-ajax`, `BUILT, NOT LANDED`):** both free shop claims landed at `15:44–15:47` UTC (`25` gift games, `2.0M` Synth energy, `×5` 24h multi-prod, Spice cap buffs), but the game's `20:47–20:51` UTC `?v=1665` deploy switched `#tm.submit` to AJAX without frame reload, paying `21.4M` across `12` unrecorded spins while throwing `503`s (`allow_transmitter=false` by hand at `21:22:17` UTC; `10` charges left before Sunday `23:00` UTC).
- **Four anti-bot gates in `25` hours (`28 Nov 02:01`, `02:28`, `18:37:16`, and `29 Nov 02:15:41` UTC `OPEN`):** page counts do not predict a check (`92` to `8,320` pages between checks); what separates checks from controls in `25–29 Nov` is **`SPY` on `internalFleet`** (`10.31` vs `0.81` checks per `1,000` opens), a cold **`api_boot` in the `10` minutes before** (`3` of `9`), and the **`23:00–06:00` UTC night lull** (`6.0` vs `1.6` checks per `24` h). Status: `gate-probation` **`LANDED 45e3448c`**; `gate-triggers` analysis done (`#1303`); `boot-probation` and `spy-exposure` **`ORDERED`**; batched reload windows (`<= 3`/day, none `23:00–06:00` UTC) in force.
- **Operator console & safety tools (`01:45` UTC user rule):** non-action notifications move off modals to the header bell (`notif-bell` Steps `1–2`, `BUILT, NOT LANDED`), while `inventory-activate` (`89e04cd0`), `missions-overlay` Stage 0 (`17b252a5`), and `synth-upgrade` (`1b6c0ee8`) await the post-gate queue.

---

## Status legend and carry-over from [page 16](16-understand-the-game-by-31-december.md)

| Tag | Meaning on this page |
|---|---|
| **`LANDED (<hash>)`** | Live on `main` (for `28–29 Nov` commits, squashed into `45e3448c`; pre-squash hashes stay cited in `#9`). |
| **`BUILT, NOT LANDED`** | Implemented, committed on a worker branch, and passed full hermetic suite + gates on current `main`, awaiting its landing slot (`+60` min post-gate hold). |
| **`ORDERED`** | Approved specification / design accepted by the coordinator on the board and in implementation or active read-only design. |
| **`OPEN`** | Unresolved empirical question, live gate, deferred decision requiring user approval, or future phase. |

Carried over unchanged from [page 16](16-understand-the-game-by-31-december.md):
- Universe 31 keeps running past `31 December` (`account_end_utc` empty); late-game long-run value leads once `event-income-horizon` prevents temporary event boosts from distorting `> 30`-day payback builds.
- Colony `Transmitter` escape reserves (`25` `s3`/colony, `P0` local dispatch, recall after wave recall/landing) and Hub standing `s16` cargo saves remain core survival rules (`0` combat losses since `500,000` points).
- Earned universe Urplasma (`shop_inspect` `urplasma_shown = 0`) goes to `+1` colony slots (`1,200` UP, `0 / 3`) first, `+10` building fields (`300` UP, `0 / 20`) second.
- Boost day (`5x` 24h Multi-Production item in Bonus Inventory) stays scheduled for `16 December 14:00` UTC prepared (`+526–570` net starbases by `31 Dec` vs `+155–188` wasted at caps today — see `#3`).

---

## Day scoreboard (`27 Nov` vs `28 Nov` UTC)

Measured from `daily_report_2026-11-28.md` (`27 Nov` = full UTC day; `28 Nov` scoreboard snapshot = first **`21.1` hours** through `21:05` UTC):

| Metric | `27 Nov` (full UTC day) | `28 Nov` (`00:00–21:05` UTC) | Source & context |
|---|---|---|---|
| Starbases ordered | `8` | `11` (`3` @ `12:25–12:35`, `5` @ `16:02–17:16`, `3` @ `19:20` UTC) | `daily_report_2026-11-28.md` (`0` after `19:20` UTC) |
| Starbases owned (end) / lost | `86` / `0` | `97` / `0` (`~90 + 7` on hub saves by `02:15` UTC `29 Nov`) | `daily_report_2026-11-28.md`, `#1292` |
| Raid loot | `34.0M` (`54` wins / `0` losses) | `58.5M` (`26` wins / `0` losses) | `daily_report_2026-11-28.md` |
| Convoys to the hub | `56` (`17.2M`) | `42` (`27.9M`, `s3` on hub transports since `16:00` UTC) | `daily_report_2026-11-28.md`, `hull-order` |
| Debris flights | `99` | `148` (plus `03:00–08:30` local = `06:00–11:30` UTC stall earlier fixed) | `daily_report_2026-11-28.md` |
| Builders waiting for resources | `44.2 %` | `40.0 %` (`76 %` of wait = Pig iron) | `daily_report_2026-11-28.md` |
| Game pages per running hour | `228` | `194` (dropped further to `162`/h overnight before `02:15` UTC check) | `daily_report_2026-11-28.md`, `#1292` |
| Anti-bot checks / hours stopped | `1` / `0.81` h | `3` (`02:01`, `02:28`, `18:37` UTC) / `1.76` h *(4th opened `29 Nov 02:15:41` UTC)* | `daily_report_2026-11-28.md`, `#1292` |
| Enemy attack waves / missed | *(see page 16)* | `18/18` (`17` recalled; `42–98`s median `55`s) through `22:00` UTC -> `21/21` (`41–58`s) by `01:40` UTC `29 Nov`; `0` missed | `daily_report_2026-11-28.md` |
| Lab idle time | `90` min | `29` min (`160.1`s bot transition at `14:46 -> 14:49` UTC) | `daily_report_2026-11-28.md`, `#1180` |
| Settings changed by hand | `5` | `6` *(by `21:05` UTC; 7th at `21:22:17` UTC, 8th at `01:37` UTC `29 Nov`)* | `daily_report_2026-11-28.md`, `#1258`, `#1267` |

---

## 1. Debris reach, own-planet fields, and the message blind spot

### What the planner could not see (`28 Nov 13:51` UTC audit, `#1163`, `#1166`, `#1172`)

- **Baseline distortion (`scan_ts[:2000] -> linear[:200]`, own excluded):** Out of `6,949` `spy_targets` with `has_debris=1` in read-only PostgreSQL (`4,383` known `> 0` totaling **`1,187.7M` resources**), the planner's `[:2000]` SQL recency cap and `linear` system-distance sort left only **`200` fields / `100.8M` resources** (`31 >= R_hi` totaling `92.1M`), completely blind to:
  1. **Own-planet debris (`+14` fields, `+63.2M` resources):** The **three largest known fields in Universe 31** lay over our own colonies (`02:380:06 #TB` **`22.99M`**, `02:381:07 #GG` **`20.57M`**, `02:379:05 #TT` **`19.24M`** = `62.81M` / `2,513` `s11` loads, `~7.5` min same-origin round trip earning **`9.2M–18.7M res/h`** vs `0.22M/h` raid yardstick; `#1166`, `#1172`, `#1173`).
  2. **Galaxy wrap-around & `RPH`-first ranking (`+502.4M -> 656.4M` in top `200`):** Galaxy `02` wraps at `400` systems (`02:380 <-> 02:010`). Ranking all active rows by `res/slot-h` before slicing `[:200]` elevated `77` wrapped `02:001..02:050` fields (`234.9M` res), lifting visible top-`200` debris from **`100.8M` to `656.4M`** (`174 >= R_hi = 580.3M`; `#1172`).
  3. **Multi-wave `> 1`-fleet splits (`269` fields `> 1M`, `858.6M` res) & `row_cap = 12` (`99.8%` saturated):** The old `1`-wave-only check skipped fields larger than one planet's docked hulls plus `6` live partial flights leaving `11.78M` (`474` `s11`) uncollected (`#1172`), while `1,831 / 1,834` (`99.8%`) of `plan_eval_samples` hit the `12`-row fleet plan cap (`256` `RECYCLE` + `48` `ATTACK` collapsed into `12` without recording dropped candidates).

### The three hand-queued harvest flights (`+55M` to hub, `daily_report_2026-11-28.md`, `#1167`, `#1190`, `#1242`)

Coordinator sent `12` manual queue orders (incl. hub and colony shuttles `#37..#40`) while `rubble-reach` was built; three hub flights brought **`~55M`** directly to `02:380:12`:
1. **`#TB` (`02:380:06`, `860` `s11`, `63`-min RT, arrived `15:09:03 -> 15:10:07` UTC):** **`+21.5M`** measured on the Hub pad (Metal `+3.56M`, Pig iron `+6.69M`, Kryptonite `+5.80M`, Spice `+5.47M`, leaving `1.45M` Metal remainder -> `0.99M` preflight at `18:10` UTC), matching 16-hour-old scan data to the unit for P/K/S (`#1190`).
2. **`#GG` (`02:381:07`, `595` `s11`, launched `17:13:48` UTC, arrived `19:08:05 -> 19:11:12` UTC):** **`+14.97M`** measured on the Hub pad (M `5.92 -> 9.64M`, P `9.49 -> 13.28M`, K `12.29 -> 16.03M`, S `8.22 -> 11.94M`; `#1218`, `#1242`).
3. **`02:381:16` (`905` `s11`, manual `19:47:39` UTC -> arrived `21:43` UTC [`18:43` local]):** **`~+18.5M`** to Hub pad (`daily_report_2026-11-28.md`, `#1251`). *(Separately, `310` `s11 -> 02:380:10` and `#TT` shuttles landed unread while `fleet` message ingestion was down.)*

### Fixes landed and remaining harvest defects

- **`rubble-reach` — `LANDED 42704bed` (`18:01` UTC, pre-squash `83db72a9`):** Enables own-planet debris (`include_own=True` strictly blocked for `ATTACK`/`SPY`/`COLONIZE`, `0` age discount on own fields, same-origin shuttle priority), circular `400`-system scoring, `RPH`-first SQL/ranking before `debris_limit=200`, `heapq` multi-wave dispatch (outbound-only `s11` residual, `_rubble_event` 1-wave intact), live preflight refresh + partial `recycle_report` 4-resource subtraction, and `plan_eval.empire["rubble_harvest"]` funnel telemetry (`#1203`, `#1206`). First live `18:10` UTC check (`#1221`): funnel `seen=7,246, kept=12, dropped={row-cap: 275, limit: 984, dist: 5,975, own: 0}`; autonomously queued `02:381:16` (`18.93M`, `9.26M/h`), `02:380:10` (`21.5M`), and wrapped `02:004`, `02:011`, `02:012`, `02:018` (`#1242`, `#1254`).
- **Two harvest defects still open after `Landing Y` (`22:44:42` UTC, `#1267(4–5)`, `#1268`):**
  1. **Tiny flights (`15 / 18` harvests `23:10–01:38` UTC):** `12` carried exact `20` `s11` and `2` carried `2` `s11` on `6–7h` trips (`20` `s11` = `0.5M` on `~3M` fields) because `avail_now` fragmented fleets; once `#TB` held `920` `s11` at `~02:10` UTC it immediately self-dispatched **`148x s11 -> 02:332:05`** at `02:13:57` UTC (`#1285(1)`).
  2. **Rows without hulls (`01:30` UTC `29 Nov`):** All `12` `RECYCLE` plan rows targeted `#TC` (`134–142` `s11`, `0` docked) while `#TD` (`101`), `#TA` (`59`), and `02:379:05` (`40`) sat idle with `0` rows. Both fixed in **`hub-drain` Landing 2 `(e)+(c)` — `ORDERED` (`#1268`, `#1300`)**.
- **Fleet message blind spot (`13:28:23–21:44:45` UTC) & `sync_messages` lock (`#1221`, `#1226`, `#1243`, `#1248`, `#1262`, `#1275`):**
  - Deletion stopped at `27 Nov 08:21:58` UTC (`0 / 389` messages deleted on `28 Nov`) because `18s` tick timeouts and `~1,024–1,600` per-checkbox Selenium RPCs (`~112ms/RPC`) aborted `delete_persisted_messages_on_page`, letting `battle` (`62–67 >= 10` `batch_due`, `5m` cooldown) monopolize the single `max_non_urgent_folders = 1` slot while `read_snapshot_fn()` burned the shared `20s` `TickSyncBudget` before messages ran.
  - **`fleet-folder-floor` + deletion fix — `LANDED be40aee0` (`21:44:45` UTC, pre-squash `4ed662c5`):** stalest-first non-urgent folder rotation, `30m` bounded `12s` peaceful overdue-`fleet` catch-up floor, and pre-expand known-ID deletion (`604968bf` + `53be5a9a`).
  - **`sync-bound` — `BUILT, NOT LANDED` (`2a24e36a`, `#1275`):** after `21:53:03` UTC hand `sync_messages` held Chrome `> 9` min (`180` deleted, `~21`/min, `home_obs > 620s`), `2a24e36a` adds `max_seconds=45` (`1..120`) + `max_pages=2` + `home_observation_stale > 150s` / hostile yield + BS4 O(1) `checkTop` / `20`-click lookup (`<= 10` `find_elements`), clearing the `1,579`-`fleet` backlog in `~35–50` tick passes (`18–25h` at `30m`) or bounded manual bursts.

---

## 2. The Hub's `14` fleet slots, Recyclers, and `standing-save-sync`

### Who holds the Hub's `14` slots (`#1163`, `#1267`, `#1293`, `#1297`)

Two live measurements prove the Hub's `14` slots — unlike the `13` colonies' `~1,740` free slot-h/day (`~72.5` free slots avg out of `122`) — are the primary bottleneck for both colony survival reserves and harvest throughput:

1. **24-hour Hub slot-hour audit (`28 Nov` to `13:42` UTC, `#1163`, `plan_eval_samples` `22.81h` = `319.39` slot-h, `88.4%` used):**
   - `ATTACK` raids: **`61.9%` of used (`174.70h` / `7.66` slots**; interval-clipped `action_history` `210.12h = 67.4%` across `23` flights: `80.05h` `>=500k/h`, `42.49h` `219k–500k/h`, `87.58h` `<219k/h`).
   - Outgoing `TRANSPORT`: **`22.8%` (`64.20h` / `2.81` slots**; AH `68.11h = 21.8%` across `40` flights: `56.13h` `hub_lender`, `11.98h` AI supply; `25/40` used `s11`).
   - `ESCAPE_FLIGHT` (`s16` saves + recalls): **`11.9%` (`33.57h` / `1.47` slots**; AH `24.74h` `s16` saves + `0.98h` tactical).
   - `SPY`: `2.0%` (`5.78h`); `STATION`: `1.4%` (`3.95h`, `0h` `s11`); `RECYCLE`: `0.0%`; Free: `37.20h` (`1.63` slots avg incl. the `1` permanent idle escape slot = `~0.63` launchable).
2. **Post-`Landing Y` (`22:44:42 -> 02:15:41` UTC `29 Nov`, `211.0m` / `43` `plan_eval_samples`, `#1267`, `#1293`):**
   - Six long `6.1–13.1h` `ATTACK`s (`18:34–21:24` UTC), **`2` concurrent `s16` standing saves (`90` at `23:01` UTC, `7` at `00:00` UTC)**, `3–4` P1 hub transports (`10` since `22:27` UTC), and `P1` spies pinned the Hub at `12–13/14`.
   - **`fleet slot reserved for starbase escape`** blocked Hub `905x s11` `P2 STATION` for `2h 50m` (moved only by hand `#49` at `01:38:21` UTC -> `#TB`) AND held `colony escape_reserve` in **`31 / 43` (`72%`)** samples (`37` items + all `3/3` Hub `STATION` aborts; `4` colonies `#TD`, `#TB` `deficit=17`, `02:378:08`, `02:382:04` stayed uncovered all `211m`; `#1293`).

### Fleet and slot fixes (landed, built, and ordered)

| Package | Status | What it measured and changed |
|---|---|---|
| `hull-order` | **`LANDED e39b984e`** (`16:00:42` UTC, pre-squash `6d1a63ec`) | Loads `s1 -> s2 -> unreserved s3 -> s11` on `TRANSPORT`/`hub_lender` while ready rubble exists (`1.87x` faster `2x s3` vs `19x s11` on `465k` K loan; `22/41` Hub + `44/235` colony 24h transports switched; `#1169`–`#1191`). |
| `recycler-spread` + `escape-reserve-2` (`Landing Y`) | **`LANDED 6693ebeb`** (`22:44:42` UTC, pre-squash `5c59e0b3` + `6a60b76d`) | Promoted colony `escape_reserve` `STATION` (`s3`) to `P1` tied with P1 transports (first live dispatches `01:12` `#TT 25`, `01:57` `#TD 25`, `01:58` `#TB 8`, `#1285`/`#1293`), and attempted hub `s11` spread + `P1` withhold — **acceptance NOT met (`#1267`)** because hub `STATION` stayed `P2` at `13/14` slots, `13/15` hub-bound `Hub convoy`s skipped withhold (`00:54–01:03` sent `5×20 s11` to Hub), and `30` colony transports bypassed `MAX_P1_RUBBLE_WITHHOLD_RT = 2700s` (`#1268`). |
| `hub-drain` Landing 1 `(a)+(b)` | **`BUILT, NOT LANDED` (`ce2a1c23`, `#1299`)** | `(a)` Hub surplus `>= 100 s11` emits `STATION` at **`P1`** ahead of P1 Hub transports (`dest_free_slots * wave`, zero extra page views); `(b)` **`0` `s11`** on any Hub-bound transport/convoy and **`0` `s11`** from colonies with ready harvest + planner drops zero-usable-hull transports (**eliminates `#1285(3)`'s `7` `"no cargo hulls stationed"` aborts in `25` min**). |
| `reserve-from-stock` | **`BUILT, NOT LANDED` (`f27f4285`, `#1291`)** | Fixed all **`3 / 3`** Hub `escape_reserve` `BUILD_SHIP` orders (`02:01:09` UTC `3x s3` while `360–363 s3` docked, `#1285(2)`) caused by stale `hub_raid_keep_s3 = 335`; trailing 12h launch peak minus live `ATTACK s3` frees idle docked `s3` first (`0` unnecessary `s3` builds in `3/3` replays; rebases onto `ce2a1c23` `#1300`). |
| `hub-drain` Landing 2 `(e)+(c)` | **`ORDERED` (`#1267`, `#1300`)** | `#1251` unified value order for ready `ATTACK` vs `RECYCLE >= R_hi` pricing Hub slot-hours (`6/6` attack ticks `18:01–01:38` UTC chose `189k–607k/h` raids ahead of ready `831k–9.26M/h` harvests `#1268`), plus harvest wave sizing and hull-origin-only row placement (`#1267(4–5)`). |
| `hub-drain` Landing 3 `(d)` | **`ORDERED` (`#1267`, `#1273`)** | Stop `raid_cargo` `s3` builds when docked idle `s3` exceed the order or Hub slots are saturated (`8` orders / `77` `s3` costing `1.75M M + 1.75M K` fired `00:08–01:33` UTC while `356–388` `s3` sat docked; `raid_cargo_auto=false` by hand at `01:37` UTC `#1267`). |
| `standing-save-sync` | **`ORDERED` (`#1294`, `#1297`, `#1298`)** | Across `72.00h` (`26–29 Nov 02:16` UTC), Hub ran `2` concurrent `s16` saves for `55.61h` (`302/390 = 77.4%` of snapshots), burning **`18.61` extra slot-h/day** (`100%` speed forced infinite desync loops `#1297`). Stateless sync within `starbase_save_round_trip_hours = 8.0h` (`k=0` `<= 2m` new batch first, `k=1` rare fallback, zero extra page views, `600s` merge window & fuel/escape-slot preserved `#1298`) returns **`~13.9–16.9` slot-h/day**. |

---

## 3. Research lab `16` reserve, `lab-jit`, and boost-day plan

### Why Hub starbase orders stopped after `19:20` UTC (`#1180`, `#1193`, `#1272`, `#1290`)

- **Lab self-start (`lab-expire` / `lab-start` accepted `#1180`, `#1181`):** `Diffusion engine 14` (`vph=255.6`) finished at `14:46:22.713` UTC `28 Nov`; the bot started **`Mining technology 14`** (`316.1h`, `196.06/h`, ends **`2026-12-11 18:51:59` UTC**) at `14:49:02.829` UTC (`160.1s` idle; `0` manual lab script runs after `04:39` local = `07:39` UTC).
- **Root cause of the evening starbase halt & `s3` leak (`#1272`):** Hub `02:380:12` had **already** completed `Research lab 15` (`11:10–14:06` UTC `28 Nov`, `2h 55m` at `b7=12, b17=2, 20x`). Only **`b8 L16`** (`26,214,400` Metal + `9,830,400` Spice; exact build **`5h 50m 05s`**) remained in `CO Run 32`. `_strategy_scan.py:166` gave `b8` immediate `speed_weight/(L+1)` urgency even though a new lab cannot accelerate already-running `Mining 14` (`12.7` days remaining), locking **`26.21M M` (`8.74` starbases) + `9.83M S`** in `P1 WAIT_RESOURCES`. Once Hub Metal crossed `26.21M` at `00:07:26` UTC (`26.55M`) while Spice stayed below `9.83M` (`5.51–7.45M`), all Hub `s16` orders froze (`0` ordered after `19:20` UTC), while `0`-Spice `raid_cargo` saw positive Metal surplus and spent `1.75M M + 1.75M K` on `77` unneeded `s3` (`#1272`). Keeping that reserve early would delay **`102.5–106.6` Starbase-days** (`11.7–12.2d`).

### Just-in-time schedule, event horizon, Synth energy, and `16 Dec` boost day

- **`lab-jit` — `BUILT, NOT LANDED` (`021bf5a8`, `#1290`, `#1292`):** Computes `nominal_start = research_end - b8_chain_build - 6h`, rolls clear of `operator_quiet_hours_utc = 03:00–13:30` UTC to **`2026-12-11 02:59` UTC** (finishing `08:49:05` UTC, `10h 02m` before `Mining 14` ends), and suppresses Hub `b8` builds/reserves until `reserve_start = 2026-12-09 02:59` UTC (`48h` lead, sized to fill from zero even at half 7d Hub inflow `1.025M M/h` + quiet wait + `-12h` early end = `0s` lab idle). Offline replay on `29 Nov 02:12` UTC snapshot immediately frees Hub's `26.21M M / 9.83M S` reserve (`b3 L29` + **`9` Imperial starbases** `BUILD_SHIP` `executable_now=True`) and restores `b8 L16` automatically on `09 Dec`. *(Coordinator accepted `#1292`; the `4` sibling non-payback urgent heuristics in `_strategy_scan.py` & `path_strategy.py` listed in `#1290` stay untouched until separately ordered.)*
- **`event-income-horizon` — `ORDERED` (`#1272`, `#1273(2)`, `#1292`):** With `value-plan` (**`LANDED 6693ebeb`**, `23:14:34` UTC `28 Nov`, `7`-day weights `{K: 1.0, M: 0.8737, P: 0.5709, S: 0.0297}` & `realized_furnace_duty = 0.4689`) + `7.45M/h` post-`rubble-reach` harvest (`#1272`), enabling `payback_window_days = 90` (`Stage 2`) would prematurely buy **`Hub b10 L15`** (`32.77M M + 8.19M K + 13.11M S`, `45.8d` payback) by projecting Rubblefields income past `3 Dec 22:59` UTC (`account_end_utc` stays empty). `Stage 2` toggle remains **`OPEN`** behind `lab-jit` + `event-income-horizon`.
- **`synth-upgrade` (`2,000,000` energy -> `1,709,926` for Tiers `1..11`) — `BUILT, NOT LANDED` (`1b6c0ee8` + `e84cd7c2`, `#1276`, `#1280`, `#1282`):** Confirmed against `?v=1665` (`synth_v1665_29nov.html` `02:08` UTC `29 Nov`): `30` tiers unchanged (`T1=10,000 .. T11=576,640`), upgrades `+11` permanent points (`8 -> 19`), turning back on all `6` off-nodes `[129..134]` plus `5` new nodes = **`~+3.92M` Spice-eq/day**, while blacklisting `activateSynthAssi` (`1.0M` temporary point). Rebases onto post-`sync-bound` `main` to keep `_exec_nav_pages.py <= 400` LOC (`1b6c0ee8` dry/live `max_tiers=11` lands first, then `e84cd7c2` P2 rule; `#1278`).
- **Boost day (`5x` 24h Multi-Production in inventory) — decision `16 Dec 14:00` UTC, `OPEN` (`#1204`, `#1205`):** Firing unprepared today loses **`47.4%` (Case A `b2 ×5`) to `56.6%` (Case B `b2 1×`)** of the `+4x` gain at warehouse caps (`100%` Hub Spice overflow on minute `1` from `106.2M / 25.6M`), delivering `+155–188` net starbases by `31 Dec` vs `+396` on `4 Dec`, `+526` on `12 Dec`, and **`+570` on `16 Dec 14:00` UTC** (`T-24h` 1-day-payback warehouses `5.8–10.0` SB save `121–179` SB + `18.2M` S; `T-4h` empty young colonies + Hub Spice; `b2=100%`; `#1204`). `1`-min stacking test on any minor multi drop before `16 Dec` remains **`ORDERED`** behind `lab-jit`/`event-income-horizon` (`#1273(4)`).

---

## 4. The Interdimensional Transmitter (`?v=1665` AJAX break)

- **Claims & weekend `x3` spins (`#1194`, `#1254`, `daily_report_2026-11-28.md`):** Guarded `shop_claim_free` claimed both offers (`15:44:32` UTC `expansion_tier_1`, `15:47:23` UTC `black_friday_gift`: `25` `idtSrc=1` charges, `2.0M` Synth energy, `5x` 24h Multi-Production, `+10%`/`+30%` Alien Spice cap) at `0` Urplasma spent. By `22:00` UTC, `20` weekend `x3` spins had won **`840` Recyclers + `30.0M` resources + `1` extra game**. After `transmitter-hold` (**`LANDED 42704bed`**, `18:30:42` UTC, pre-squash `18f05adb`), `P2` spins initially starved for `49` min under `ATTACK`/rubble queues (`20:21–20:47` UTC spun `25 -> 22` charges), fixed by **`transmitter-priority` (`LANDED be40aee0`**, `21:11:59` UTC, pre-squash `fb2afeb8`).
- **The `20:47:30–20:50:58` UTC game deploy (`?v=1621 -> ?v=1665`, `#1258`, `#1259`, `#1260`):** BitMeUp replaced `internalTransmitter` with `idtAjax.js` + `idtMachine.js` and `data-idt-teil` containers, turning `#tm.submit` into an AJAX call with **no frame reload** (plus adding `#tm.submit.1` `"FREE x5"` and `#tm.submit.2` `"FREE x10"`). `_wait_frame_ready` timed out after `20s` -> HTTP `503` -> `35–44s` lock holds + commander `ensure_session`, while **`12` spins paid `21.4M` unrecorded** (`20:50:58–21:22:20` UTC + `21:50:21` UTC capture; charges `22 -> 10`). Coordinator disabled **`allow_transmitter=false`** at `21:22:17` UTC (`10` charges left; `x3` ends Sunday `23:00` UTC).
- **`transmitter-ajax` — `BUILT, NOT LANDED` (`73cf4db8`, `#1274`, `#1292`):** First package queued after gate clear (`allow_transmitter=true` restored; fallback `18:00` UTC Sunday if still held `#1258`). Polls `F_Hauptframe` in place (`0.3s`, `<= 20s`) for `[data-idt-teil="k-frei"]`, `#winning`/`gewinn`, or `[data-idt-teil="unten"]` `tr.hover-gray` without reloading, degrades failures to non-`503` `ExecutionResult`s (`30m` cooldown -> UTC day lock on 2nd fail), backfills the `12` missed CET rows idempotently (`21.4M`), and documents `#tm.submit.1/.2` (`x5`/`x10`) batch safeguards for a follow-up (`OPEN`).

---

## 5. Anti-bot gates: `4` in `25` hours, `gate-probation`, and `gate-triggers`

### Four checks in `25` hours (`#1230`, `#1292`, `#1296`, `daily_report_2026-11-28.md`)

| # | Check opened (UTC) | Duration & status | Where & what ran before it | Exposure & trigger observation |
|---|---|---|---|---|
| 1 | `2026-11-28 02:01` | Cleared | Late `27 Nov` local (`23:01`) | Counted in `28 Nov` scoreboard (`3` checks / `1.76h` up to `21:05` UTC) |
| 2 | `2026-11-28 02:28` | Cleared | Late `27 Nov` local (`23:28`) | `27` min after Gate #1 |
| 3 | `2026-11-28 18:37:16` | `31` min (`cleared 19:08:03`, `0.52` h) | `si-captcha-gate` on `internalFleet` (`RECYCLE` dispatch) | `3,145` pages / `79` galaxy views since Gate #2; `181` pages/h (`#1230`) |
| 4 | `2026-11-29 02:15:41` | **`OPEN`** at `02:35` UTC | `si-captcha-gate` on `internalFleet` (`SPY` dispatch) | `1,296` pages since Gate #3 (`162` pages/h), `SPY` on `internalFleet` inside the `23:00–06:00` UTC night lull (the `4` preceding `02:11:18–02:11:54` aborts exited preflight and opened no page, `#1303`); **`~90` SB (`02:26` UTC) + `7` SB (`03:25` UTC) + `~66M` resources exposed on Hub pad while halted** (`#1292`, `#1296`, `daily_report_2026-11-28.md`). |

Phone push alerts fired reliably on the new checks (`02:15` & `02:45` UTC `#1292`). Because plain page counts (`1,296` vs `3,145` vs `3,702`) and galaxy views fail to separate check from non-check windows, **`gate-probation`** **LANDED (`45e3448c`, `23:44:56` UTC, `45`-min post-clear rate throttle — unproven yet)** while **`gate-triggers` (`#1296`, analysis delivered `#1303` — rule choice `OPEN`)** analyzed all `37` gates (`33` fresh + `4` `3s` Resume retries) vs `391` running controls since `17 Nov` (`10`/`30`/`60`-min windows), finding:
- **`0/16`** gates since `21 Nov` (`0/9` in Era `3`, `Nov 25–29`) had a post-`internalFleet` abort in the prior `10` min, and tonight's `4` pre-gate aborts (`02:11:18–02:11:54`) exited preflight with **`0` browser opens** (`#1303`).
- In Era `3` (`88.7h`, `2,480` fleet opens), **`8/9` (`88.9%`)** fired on `internalFleet` (`p = 2.9e-7`): **`SPY` (`4/8` = `10.31/1k` opens vs `TRANSPORT` `0.81/1k`, `p=0.013`)**, **`api_boot <= 10m` (`3/9` vs `8.2%`, `OR=5.84, p=0.042`)**, and **`00:00–07:00` Berlin lull (`6.00/24h` vs `1.61/24h`)** separate checks from controls.
- Ranked candidates (`#1303`) & `#1304` decisions:
  1. **`boot-probation` — `ORDERED` (`#1304`):** persist `PageViewLimiter` rolling state and cooldown/state caches across `api_boot` (missing/old record starts cautious, not fresh), treat `10` min after any `api_boot` like `gate-probation` (no `SPY`, no optional `internalFleet`, `P0`/`P1` only, paced reads), and log `seconds_since_api_boot` + `spy_opens_last_60m` in `gate_detected`.
  2. **`spy-exposure` — `ORDERED` (`#1304`, design post first):** audit `70` `SPY` flights vs `23` raids on `28 Nov` (useful pre-raid intel vs stale refreshes yielding no raid within `6h` vs predictable post-page aborts `"can't be attacked"` / `"attack zone"` / bash = Rank #1 pre-check), then propose a `23:00–06:00` UTC night floor, daily `SPY` budget tied to flown raids, and `spy_via_galaxy_bar` trade-offs. *(Post-abort cooldown and `<= 6/10m` `internalFleet` caps were dropped per `#1303`/`#1304`.)*

---

## 6. Operator console (`01:45` UTC notification rule) and safe UI tools

- **Non-blocking notification bell (`01:45` UTC user directive, `#1271`):** User ordered *"notification that dont need my action should not open as modal, just as a notification alert in bell icon. Start fixing them"* after non-action warnings (`83` `action_aborted` / `128` occurrences incl. `34` today) and `info` logs (`inventory_inspect`, `missions_inspect`) repeatedly hijacked `#notif-help-modal`.
  - **`notif-bell` Step 1 — `BUILT, NOT LANDED` (`142a4944`, `#1286`, frontend-only, zero bot reload):** Shared `needsOperatorAction(n)` keeps `#notif-help-modal` strictly for `captcha_gate`/`antibot`/`login_gate` (and `requires_action: true`); all other notifications show only on `#btn-notifications` (`has-unread`, `sev-info`/`sev-warning`/`sev-error`, sorted center with `NEEDS YOUR ACTION` pinned). *(Live on Vite `:5173`; `:8787` needs `game_api` container rebuild `#1286`.)*
  - **`notif-bell` Step 2 — `BUILT, NOT LANDED` (`aebd989c`, `#1295`):** Exposes `requires_action` in `backend/core/notifications.py` (no DB migration), marks `info` operator logs (`inventory_inspect`, `missions_inspect`, `shop_claim_free`, `<1M` `attack_loss`) as `status="read"` (keeping `space_pass` & `warning+` `unread`), and dedupes `action_aborted` by `(kind, planet, target, reason_class)` over `6h` preserving `"read"` unless severity increases (`captcha:gate` exempt so post-Resume gates stay `"unread"`).
- **Operator capture & inspection suite (`missions` -> `shop` -> `inventory`):**
  - `missions-card-safe` + `shop-claim` (**`LANDED e39b984e`**), `shop-planet-select-fix` + `inventory_inspect` (**`LANDED be40aee0`**, `#planet-chooser` verified `12476->12453->12476` `#1254`; captured `1x x5 1 D 00:00:00` `enableProd=195721` + `+10%`/`+30%` Alien Spice cap on both `?v=1621` & `?v=1665` `#1270`, `#1279`).
  - **`inventory-activate` — `BUILT, NOT LANDED` (`89e04cd0`, `#1279`):** Fixes `#setting-multi` `15->3` row-header noise & `x5` parsing (`?v=1665` fixture tested) and adds dry-run-default `inventory_activate(item, dry_run=True)`.
  - **`missions-overlay` Stage 0 — `BUILT, NOT LANDED` (`17b252a5`, `#1301`):** Adds top-level portal selectors (`#bmu-q-overlay`, `.bmu-q-win`, `.bmu-q-win-x`, `#bmu-q-confirm`, `.bmu-q-cf-no`), captures `default_content()` (`top_raw_redacted_html`) beside `F_Hauptframe`, dismisses confirm-over-overlay (`top_reload` fallback), proves `overlay_gone=True` in both contexts, and confirms **no Bits balance element appears anywhere in static `F_Hauptframe` captures** (`bits_shown: null`, only `.bmu-q-strip-bits` badges; live Bits balance renders client-side inside `QuestList.js` `#bmu-q-overlay`). Weekly bar click and `mission_choose` Stage 1 remain **`OPEN`** until user permission (`#1284`, `#1302`).
  - **`pause-now` — `LANDED 45e3448c` (`00:15:17` UTC, pre-squash `97290078`):** Stops queued batches mid-cycle immediately on Pause (`untested live` until user presses Pause at console `#1266`).

---

## 7. Workstation, sandbox, and landing-chain lessons

Summarized from `daily_report_2026-11-28.md` and `#1215`–`#1266`:

1. **Expired `/google/bin` credential & `PATH` sanitization (`#1264`–`#1266`):** When the user's corp credential expired (`~22:00–01:25` UTC), `/google/bin/...` in `PATH` returned `Required key not available` (`ENOKEY`) inside `glibc` `execvp` (`unshare`, `node`/`tsc`, `nft`/`netavark`), breaking the `22:10` UTC landing, one API restart, and all model calls for `3h`. **Rule:** prefix test/tool shells with `export PATH=$HOME/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` inside the unchanged `podman unshare unshare -n` sandbox; the lander checks sandbox viability before testing, and container restarts run local tools only (`daily_report_2026-11-28.md`).
2. **Merge cleanliness `!=` runtime/gate cleanliness (`#1215`, `#1218`, `#1241`, `#1245`):** Clean `git merge-tree` still failed twice in gates — once on a semantic conflict (`rubble-reach` remainder math vs `sweep-value` test) and once on combined `_views_cache.py` hitting `403 > 400` LOC (`dash-cache-race-fix` + `gate-probation`), plus a concurrent check-then-read `None[4]` race in `_views_assembly.py` (`dash-cache-race-fix`, **`LANDED be40aee0`**). **Rules:** replay and test the stacked landing tree directly, name the exact `main` hash in every `[done]`, re-run 1–3 failed tests deterministically twice before blaming/waiving flakes, extract files (`_exec_nav_pages.py`, `_views_*`, `_assembly_rank.py`) below `<= 396` LOC upfront, and read cache attributes once into locals.
3. **Unbounded manual locks, wave windows, & batched reloads (`#1241`, `#1249`, `#1262`, `#1265`, `#1304`):** Manually triggered unbounded `sync_messages` held Chrome `21` min (`21:53:03 -> 22:14` UTC, `21:51 -> 22:16` attack-check gap ended via `game_api` restart), and `28 Nov` saw **`31` cold `api_boot`s**, which `#1303` identified as a significant Era-3 gate hazard (`OR = 5.84`). **Rules:** retire host fallback scripts once bot paths go live (`home_check` & `lab_watchdog` retired `#1178`, `#1181`); bound operator commands (`sync-bound` `2a24e36a`); **batch validated landings into at most `3` reload windows/day** (one squashed commit per window) with **zero reloads during the `23:00–06:00` UTC night lull** (`#1304`); keep reloads outside `[wave - 12m, wave + 3m]` around the drifted `~63.5`-min wave (`#1241`); keep monitor stall checks active; and keep hand browser calls to the bare minimum (`#1304`).

---

## 8. Hand settings and actions (each paired with its replacing rule)

### Settings changed by hand (`daily_report_2026-11-28.md`, `#1258`, `#1267`)

| UTC (approx) | Setting | Value now | Why changed by hand | Replacing rule & status |
|---|---|---|---|---|
| `28 Nov` (`daily_report`) | `escape_fuel_pad_floor_spice` | `150,000` | Stopgap until computed escape-fuel pad floor proven | Dynamic pad floor calibration (`OPEN`) |
| `28 Nov` (`daily_report`) | `fleet_save_fuel_reserve_spice` | `150,000` | Stopgap matching pad floor | Dynamic standing-save fuel floor (`OPEN`) |
| `28 Nov` (`daily_report`) | `shipyard_targets` | combat ships `0` | Starbases & cargo only | Permanent operator choice (stays) |
| `28 Nov` (`daily_report`) | `slot_reserve_sigma` | `1.0` | Tighter slot buffer during event week | Re-measure after `hub-drain` + `standing-save-sync` (`OPEN`) |
| `27–28 Nov` (`daily_report`) | `rubble_event_max_concurrent_slots` | `12` | Rubblefields week (`27 Nov -> 3 Dec`) | Reset / auto-tune when Rubblefields ends `3 Dec 22:59` UTC (`OPEN`) |
| `27–28 Nov` (`daily_report`) | `galaxy_block_max_age_minutes` | `720` | Keep fresh daytime sweeps | Stays at `720` (`sweep-value` `LANDED 4ec3c1c7` / `e39b984e`) |
| `28 Nov 21:22:17` | `allow_transmitter` | `false` *(toggled `on` `21:31` & `21:49–21:51` UTC for capture)* | `#tm.submit` switched to AJAX on `?v=1665` (`12` unrecorded spins, `503`s) | **`transmitter-ajax` (`BUILT, NOT LANDED 73cf4db8`)** -> re-enabled right after landing |
| `29 Nov 01:37` | `raid_cargo_auto` | `false` | `77` Hub `s3` ordered `00:08–01:33` UTC while `356–388 s3` docked & `b8 L16` stalled `s16` | **`lab-jit` (`BUILT, NOT LANDED 021bf5a8`)** + **`hub-drain` Landing 3 `(d)` (`ORDERED`)** |

### Manual bot / UI actions (`28 Nov`–`29 Nov 02:35` UTC, `daily_report_2026-11-28.md`)

| Hand action (`28–29 Nov` UTC) | Why performed | Replacing rule & status |
|---|---|---|
| `2` manual research starts (`Diffusion 13` `07:29`, `Diffusion 14` `07:39`) + retired `lab_watchdog` | Bridge old lab gaps before `lab-expire` | `lab-expire` / `lab-start` (**`LANDED 6cd7004c`**; bot auto-started `Mining 14` `14:49:02` UTC `#1180`) |
| Retired host `home_check` watcher (`14:38` UTC) | Bridge old attack-check gap before `home-obs-truth` | `home-obs-truth` (**`LANDED 056fff4b`**, `14:31:03` UTC `#1178`) |
| `12` manual queue fleet orders (`#37..#40`, `#TB`/`#GG`/`#TT`/wrap, `272 s11 -> #GG`, `+55M` to hub) & `300` hub `s11` order | Harvest own-planet mega debris before `rubble-reach` & feed colonies | `rubble-reach` (**`LANDED 42704bed`**) + `recycler-spread` (**`LANDED 6693ebeb`**) + **`hub-drain` Landings `1–2`** (`ce2a1c23` / `ORDERED`) |
| Stopgap manual queue `#49`: `905x s11` hub -> `#TB` (`01:38:21` UTC `29 Nov`) | `905 s11` stranded `2h 50m` on `P2 STATION` behind `13/14` slots | **`hub-drain` Landing 1 `(a)` (`BUILT, NOT LANDED ce2a1c23`)** |
| Guarded `"Debris Harvest"` test click (`12:42:40` UTC) + `browser_restart` (`12:48` UTC) | BS4 crash left top `#bmu-q-overlay` blocking frame (`#1161`) | `missions-card-safe` (**`LANDED 93c7cbf6` / `e39b984e`**) + **`missions-overlay` Stage 0 (`BUILT, NOT LANDED 17b252a5`)** |
| `2` live `shop_claim_free` runs (`15:44:32` & `15:47:23` UTC) | Claim free expansion & Black Friday gifts safely | `shop-claim` (**`LANDED e39b984e`**) |
| Read-only `shop` / `inventory` / `missions` / `internalSynth` / `idt` / `messages(spio)` captures (`#1255`, `#1259`, `#1262`, `#1270`, `#1278`) | Freeze exact `?v=1665` & `#setting-multi` / `#panel-upgrades` / `idtAjax` DOMs | Operator inspectors (**`LANDED be40aee0` / `e39b984e`**) + pending `inventory-activate` / `missions-overlay` / `synth-upgrade` |
| Manual `sync_messages` (`21:53:03 -> 22:14` UTC `28 Nov`, `21` min, ended via `game_api` restart `31s`) | Clear `1,600`-message backlog & read harvest reports | `fleet-folder-floor` (**`LANDED be40aee0`**) + **`sync-bound` (`BUILT, NOT LANDED 2a24e36a`)** |

---

## 9. Complete landing ledger (`28–29 Nov`) and landing queue

### `LANDED` on `main = 45e3448c` (the `10` squashed `28 Nov` commits, `af68ca6b..45e3448c`)

| UTC live (`28–29 Nov`) | Squashed hash (`main`) | Pre-squash batch / packages |
|---|---|---|
| `03:21`–`07:32` (`28 Nov`) | `af68ca6b`, `1bb64507`, `6cd7004c`, `0a4a3238` | `hub-escape`, `idle-lab-start`, `planner-proc`, `escape-reserve`, `shipyard-quotas`, `missions_inspect`, `lab-expire`, `debris-rank`, `home-check-1p`, `missions-card`, `dashboard-snapshot` (`#1180`, `daily_report_2026-11-28.md`). |
| `12:00:13`–`15:00` (`28 Nov`) | `d0b9c9f6` | `dynamic-recycler-reserve`, `rubble-B6`, `home-obs-truth` (`056fff4b`), `storage-truth` (`9c52dc3d`). |
| `15:31:44`–`16:41:15` (`28 Nov`) | `e39b984e` | `missions-card-safe`, `shop-claim-free`, `lock-light`, `escape-reserve-telemetry`, console Commit 2 (`93c7cbf6`), `hull-order` (`6d1a63ec`), `sweep-value` (`4ec3c1c7`). |
| `18:01:00`–`18:30:42` (`28 Nov`) | `42704bed` | `rubble-reach` (`83db72a9`), `transmitter-hold` (`18f05adb`). |
| `21:11:59`–`21:44:45` (`28 Nov`) | `be40aee0` | Landing X (`bb87154e`: `shop-planet-select-fix`, `lock-light-flake`, `dash-cache-race-fix`, `inventory_inspect`), `transmitter-priority` (`fb2afeb8`), `fleet-folder-floor` + deletion fix (`4ed662c5`). |
| `22:44:42`–`23:14:34` (`28 Nov`) | `6693ebeb` | Landing Y (`5c59e0b3` `recycler-spread` + `6a60b76d` `escape-reserve-2`), `value-plan` (`a68d472d`). |
| `23:44:56` (`28 Nov`)–`00:15:17` (`29 Nov`) | `45e3448c` | `gate-probation` (`13dda407`), `pause-now` (`97290078`). *(Squash at `01:29` UTC `29 Nov`; pre-squash tree preserved in `refs/backup/pre-squash-main-20261128`.)* |

### Ordered landing queue and judgement schedule after Gate #4 clears (`#1292`, `#1300`, `#1302`, `#1304`, `#1306`)

**Hold & batch rule (`#1292`, `#1304`, `#1306`):** Every code landing holds until **both `60` minutes after Gate #4 clears AND after `06:00` UTC** (`#1304`), stays outside `[wave - 12m, wave + 3m]` (`#1241`), and ships **batched at most `3` reload windows a day** (zero reloads `23:00–06:00` UTC).

| Window / Order | Item | Branch / hash | Status | When & what is judged |
|---|---|---|---|---|
| `0` (fast path) | Plan page 17 docs (`README.md` + `17-*.md`) | `swarm/plan-page-17` | **`BUILT, NOT LANDED`** (`#1302`, `#1306`) | Docs-only landing (zero bot reload). |
| **Batch #1 (ONE landing)** | `transmitter-ajax` + `lab-jit` + `hub-drain` L1 `(a)+(b)` + `notif-bell` Step 1 + `sync-bound` | `73cf4db8`, `021bf5a8`, `ce2a1c23`, `142a4944` (FE), `2a24e36a` | **`BUILT, NOT LANDED`** (`#1274`, `#1275`, `#1286`, `#1290`, `#1299`, `#1304`, `#1306`) | First post-`06:00` UTC reload (`allow_transmitter=true` restored; check immediately: `12` missing CET spins reconciled `21.4M`, `10` remaining charges spend cleanly, `0` HTTP `503`s; Hub `b8 L16` reserve drops & `s16` orders resume; non-gate warnings move to bell `:5173` & `game_api` image rebuild for `:8787`); judge first `6–24h` for `s11` drain `P1`, `0` Hub `s11` convoys / `"no cargo hulls"` aborts, and bounded `45s / 2p` backlog drain. |
| `2` (batched next) | `reserve-from-stock` | `swarm/reserve-from-stock` `f27f4285` *(rebase onto `ce2a1c23` `#1300`)* | **`BUILT, NOT LANDED`** (`#1291`) | Judge next `escape_reserve` dispatches (`0` Hub `s3` `BUILD_SHIP`s while idle unreserved `s3` sit docked; colony coverage post-`hub-drain`). |
| `3` (batched next) | `notif-bell` Step 2 | `swarm/notif-bell-step2` `aebd989c` | **`BUILT, NOT LANDED`** (`#1295`, `#1296`) | Judge right after reload: `requires_action` field, `info` logs written `read`, `6h` abort dedupe preserving `read`, gate modals unchanged. |
| `4` (batched pair) | Operator tools pair (`#1302`, `#1306`) | `inventory-activate` `89e04cd0` *(1-line `_exec_inventory_log.py` rebase after Step 2 `#1296`)* + `missions-overlay` `17b252a5` | **`BUILT, NOT LANDED`** (`#1279`, `#1301`, `#1302`) | Zero bot behaviour change; dry-run checks ready; `x5` held for `16 Dec 14:00` UTC; weekly mission bar stays **untouched / `OPEN`** until user says yes. |
| `5` (two landings) | `synth-upgrade` (`1b6c0ee8` cmd -> live `11` tiers -> `e84cd7c2` rule) | `swarm/synth-upgrade` *(rebase onto post-Batch-#1 `main` `#1278`)* | **`BUILT, NOT LANDED`** (`#1276`, `#1280`) | Landing A: `dry -> live max_tiers=11` (`1.71M` energy -> `[129..134]` back ON + `5` new nodes `+3.92M` Spice-eq/d); Landing B: auto-buy rule (`e84cd7c2`) after live run (`#1278`, `#1306`). |
| `6` (next batch) | `standing-save-sync` -> `event-income-horizon` (`Stage 2` `pb=90` `OPEN`) -> `boot-probation` -> `hub-drain` L2 `(e+c)` & L3 `(d)` | `@planet-handoff` (`#1298`), `@speed-bonus` (`#1273(2)`), `@research-law` (`#1304`), `@fleet-specs` (`#1300`) | **`ORDERED`** (`Stage 2` hold **`OPEN`**) | Judge as each lands (batched `<= 3`/day): `~14–17` Hub slot-h/day returned, Hub `b10 L15` pruned past `3 Dec` before flipping `pb=90`, persisted limiter/post-boot probation + telemetry, and unified `ATTACK`/`RECYCLE >= R_hi` slot pricing + `raid_cargo` guard. |
| `7` (`ORDERED` / `OPEN`) | `spy-exposure` (`#1304`), boost-day prep/stacking test (`#1205`), `mission_choose` S1 (`#1283`), `teleporter-fund` (`23.2k`/`12.8k -> 50k`), plus live reads of `gate-probation`, `pause-now`, `value-truth` | `gate-probation` & `pause-now` & `value-truth` **`LANDED`**; rest **`ORDERED` / `OPEN`** | **`LANDED` / `ORDERED` / `OPEN`** | `spy-exposure` PG design (`#1304`); `gate-probation` (next gate/`24h`), `pause-now` (at console with user), `16 Dec` boost stacking check on any free daily/Advent multi item. |

---

## Log (`UTC`, newest last)

- **`2026-11-28 02:01` / `02:28`** — Gate #1 and Gate #2 (`27 Nov 23:01` / `23:28` local).
- **`2026-11-28 03:21`–`15:00`** — Landings `af68ca6b..d0b9c9f6` (`idle-lab-start`, `planner-proc`, `escape-reserve`, `shipyard-quotas`, `lab-expire`, `debris-rank`, `home-obs-truth` `056fff4b`, `storage-truth` `9c52dc3d`); host `home_check` (`14:38`) and `lab_watchdog` retired as bot took over (`Mining 14` started `14:49:02` UTC `160.1s` after `Diffusion 14`; `#1180`, `#1181`).
- **`2026-11-28 12:42:40` / `15:09` / `15:31:44`–`15:47:23`** — Guarded `"Debris Harvest"` test click hit BS4 hidden-tag crash (`12:42:40`); first manual own-planet shuttle (`860 s11 -> 02:380:06`) landed **`+21.5M`** (`15:09:03 -> 15:10:07`); `e39b984e` (`93c7cbf6` -> `4ec3c1c7`) landed `shop_claim_free`, `missions-card-safe`, `lock-light`, `hull-order` (`16:00:42`), `sweep-value` (`16:41:15`); both free shop claims succeeded at `15:44:32` and `15:47:23` (`25` gift charges, `2.0M` Synth energy, `×5` 24h Multi-Production, Spice cap buffs; `#1194`).
- **`2026-11-28 18:01:00`–`19:11:12`** — `rubble-reach` (`42704bed` / `83db72a9`, `18:01:00`) & `transmitter-hold` (`18f05adb`, `18:30:42`) landed after semantic conflict test fixed; Gate #3 stopped bot **`18:37:16 -> 19:08:03` UTC** (`31` min, `3,145` pages); `#GG` `595 s11` returned **`+14.97M`** at `19:08–19:11`; `Research lab 16` reserve froze Hub `s16` orders after `19:20` (`#1193`, `#1272`).
- **`2026-11-28 20:41:55`–`22:14`** — Landing X (`be40aee0` / `bb87154e`: `inventory_inspect`, `dash-cache-race-fix`, `shop-planet-select-fix`), `transmitter-priority` (`fb2afeb8` `21:11:59`), and `fleet-folder-floor` (`4ed662c5` `21:44:45`) landed; `?v=1665` deploy (`20:47:30–20:50:58`) switched Transmitter to AJAX -> `12` unrecorded wins (`21.4M`), `allow_transmitter=false` (`21:22:17`); `02:381:16` `~18.5M` landed (`21:43`); unbounded `sync_messages` (`21:53:03 -> 22:14`) held Chrome `21` min (`21:51 -> 22:16` attack-check gap, ended via `game_api` restart); `/google/bin` credential expired (`~22:00`), stalling `22:10` landing & pausing coordinator/workers `22:21–01:25` UTC (`#1264`–`#1266`).
- **`2026-11-28 22:44:42`–`2026-11-29 03:45`** — Autonomous chain landed `Landing Y` (`6693ebeb` `22:44:42`), `value-plan` (`23:14:34`), `gate-probation` (`45e3448c` `23:44:56`), and `pause-now` (`00:15:17`); corp login renewed (`01:25`), commits squashed cleanly (`45e3448c` at `01:29`); `77` `s3` `raid_cargo` leak (`00:08–01:33`, `raid_cargo_auto=false` `01:37`) & `#49` `905x s11 -> #TB` stopgap (`01:38:21` -> `#TB` self-launched `148x s11` at `02:13:57`); user ordered `notif-bell` (`01:45`); **Gate #4 opened `02:15:41` UTC on `internalFleet` (`SPY` in night lull, `1,296` pages since Gate #3; preflight aborts opened `0` pages `#1303`)**, keeping `~90+7` SB and `~66M` exposed while `#1303`/`#1304` shifted landings to batched post-`06:00` UTC windows (`<= 3`/day) and Batch #1 (`transmitter-ajax` + `lab-jit` + `hub-drain` L1 + `notif-bell` Step 1 + `sync-bound`) entered pre-validation.
