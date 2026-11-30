# Night Hours Behaviour: Decision Record (Postponed)

**Status: decision record only — operator ruling (`2026-11-30 09:54` local `UTC-3` / `12:54 UTC`, board `#1749`): keep the night as it is for the moment, revisit later; this page changes nothing in the bot.** No code package may change night behaviour by default (`open-price`'s night price stays **OFF by default**, `night = day price`, behind an opt-in setting for future use, `#1749`).

All timestamps explicitly state **`UTC`** or **local (`UTC-3`)**. Every figure carries its source (board post, code location, or settings reference).

---

## 1. The question

**What should the bot do while the operator sleeps (`~23:00–08:00` local `UTC-3` = `02:00–11:00 UTC`; live quiet window `03:00–13:30 UTC` = `00:00–10:30` local) and nobody can clear an anti-bot check?**

While the operator is awake, a triggered check is cleared in ~`32 min` on average; while asleep, the bot sits paused until morning (`130 min` average, up to `12 h`, `#1740`). The trade-off is how much routine night fleet traffic (`TRANSPORT`, `STATION`, `ATTACK`, `RECYCLE`) is worth keeping active against the risk of freezing all fleet and build automation for the rest of the night.

---

## 2. What the night looks like today (verified from settings reference and code)

### 2.1 Active settings and hard-coded guards

| Control | Live value | Code default (bounds) | Source |
|---|---:|---|---|
| `operator_quiet_hours_utc` | **`03:00-13:30` UTC** (`00:00–10:30` local) | `""` off (`HH:MM-HH:MM` UTC) | `#1749`; `backend/core/config.py:201`; `docs/settings-reference.md:275,313` |
| `quiet_hours_galaxy_hit_budget` | `300` hits | `300` (`0..2000` hits since last gate) | `backend/core/config.py:202`; `docs/settings-reference.md:276,314` |
| `gate_probation_minutes` | `45` min | `45` (`0..240` min after `gate_cleared`) | `#1749`; `backend/core/config.py:203`; `docs/settings-reference.md:277,315` |
| Boot probation | **`10` min** (fixed) | `DEFAULT_BOOT_PROBATION_MINUTES = 10` | `#1749`; `backend/core/gate_probation.py:23`; `backend/runtime/bridge/_boot_probation.py:35` |
| `browser_restart_interval_hours` | **`4` h** | `8` h (`0..168` h) | `#1742`, `#1749`; `backend/core/config.py:194`; `docs/settings-reference.md:294,332` |
| `browser_restart_in_quiet_hours` | **`true`** (since `30 Nov 12:34:49 UTC`) | `true` (`true \| false`) | `#1742`, `#1749`; `backend/core/config.py:196`; `docs/settings-reference.md:296,334` |

### 2.2 Exactly what `operator_quiet_hours_utc` (`03:00–13:30 UTC`) holds, slows, or shifts

- **Held / suppressed inside `operator_quiet_hours_utc`:**
  1. **Automatic galaxy sweeps:** deferred completely (`backend/runtime/bridge/_sweep_guards.py:184-185`, `_sweep_modes.py:357`).
  2. **Espionage (`SPY`) — discovery and respy:** all non-tutorial discovery probes (`backend/combat/target_discovery.py:413-425`, `[Hold: Quiet hours]`) and all non-tutorial respy probes (`backend/planner/heuristics/_fleet_spy_respy.py:216-221`, `[Hold: Quiet hours UTC (...)]`) are held.
  3. **Daily ranking snapshot (`rank_watch` / toplist sync):** skipped during quiet hours (`backend/runtime/bridge/rank_watch.py:124-125`).
  4. **Hub raid-`s3` colony-to-Hub `STATION` deploys:** suppressed during quiet hours and `HUB_RAID_S3_NIGHT_WINDOW_UTC` (`23:00–06:00 UTC`, `backend/core/hub_drain.py:21`, `backend/planner/heuristics/_hub_raid_s3_station.py:52-56`).
  5. **Optional `RECYCLE` live `internalGalaxy` preflight lookups:** blocked once `galaxy_views_since_gate >= quiet_hours_galaxy_hit_budget` (`300` hits; `backend/runtime/bridge/_gate_page_floor.py:193-210`, `_exec_preflight.py:347-352`). `ATTACK` preflights are not blocked by this budget (`docs/settings-reference.md:314`). *(Automatic sweeps also enforce an independent `AUTO_SWEEP_GATE_VIEW_BRAKE = 300` cap, `_sweep_guards.py:150-153`.)*
- **Slowed, repriced, or time-shifted by `operator_quiet_hours_utc`:**
  1. **Commander filler wake interval:** slows from `60 s` (`FILLER_WAKE_SECONDS`) to **`300 s`** (`QUIET_FILLER_WAKE_SECONDS`) for non-high-value filler batches and filler spy-report waits; high-value batches still wake at `30 s` (`backend/runtime/commander/wakeup.py:208-210, 324-326, 333-335`).
  2. **Galaxy-hit `view_price` gate (`recycle_hit_price_enabled`):** switches from the daytime default (`4,000` res, `GALAXY_HIT_DAY_PRICE_RES`) to the quiet/night default (**`150,000` res**, `GALAXY_HIT_NIGHT_PRICE_RES`, dynamic once `>= 3` resolved gates exist, clamped `[1,500, 300,000]`) and holds unmeasured debris (`known_debris <= 0`) whenever the night price is `>= 20,000` res (`backend/core/_view_price.py:19-30, 146-160, 322-375`, `backend/core/galaxy_budget.py:10-11`, `docs/settings-reference.md:232`). Applies to non-event `RECYCLE`, 1-hit yellow `ATTACK`, and 2-hit galaxy-bar discovery probes — **not** `TRANSPORT`, `STATION`, or 0-hit fresh Spacia `ATTACK`.
  3. **Standing Starbase `SAVE` flights (`night-save`):** inside `operator_quiet_hours_utc` union `23:00–06:00 UTC` (`NIGHT_CHECK_LULL_WINDOW_UTC`), starting `2 h` ahead (`NIGHT_SAVE_LEAD_SECONDS`), selects the longest capped speed step/destination that returns after the window (`backend/core/_standing_save_night.py:44-47, 77-174`, `backend/core/quiet_hours.py:11-12`), and allows up to `1` extra wait round for an already-payable `s16` flush before departing (`backend/core/night_save_flush.py:26, 74-141`).
  4. **Research lab JIT builds:** pulls nominal lab-chain build starts ahead of `operator_quiet_hours_utc` (`backend/planner/ai/_lab_jit.py:104-106`).
- **Still fully active during `operator_quiet_hours_utc` (outside probation):** `P0` escapes and recalls, standing Starbase saves, `BUILD`, `BUILD_SHIP`, `RESEARCH`, **`TRANSPORT`**, **`STATION`** (non-raid-`s3`), **`ATTACK`**, qualifying **`RECYCLE`** (above night `view_price` and below `quiet_hours_galaxy_hit_budget`), `THROTTLE_BUILDING`, and `ACTIVATE_TRANSMITTER`. In practice, `TRANSPORT`, `STATION`, `ATTACK`, and `RECYCLE` keep opening `internalFleet` all night (`170` opens in the `6 h` before check `#39` on `30 Nov`, `#1740`).

### 2.3 Gate probation (`45 min`), boot probation (`10 min`), and `4 h` browser restarts

- **Gate probation (`45 min` after `gate_cleared`) & boot probation (`10 min` after `api_boot`):** both evaluate through `compute_gate_probation_status` (`backend/core/gate_probation.py:21-37, 195-355`):
  - *Allowed:* all `P0` actions, `ALERT_HOSTILE`, `ESCAPE_FLIGHT` (including standing saves), `RECALL_FLEET`, `RESEARCH`, and already-payable `BUILD` / `BUILD_SHIP` (`executable_now=True` and `missing.is_zero()`). An open hostile attack alert overrides probation for that target planet.
  - *Held:* `SPY` (unconditionally blocked), `ATTACK`, `RECYCLE`, `TRANSPORT`, `STATION`, `THROTTLE_BUILDING`, automatic galaxy sweeps (`_sweep_guards.py:169-176`), `rank_watch` (`rank_watch.py:103-105`), scheduled browser restarts (`browser_restart.py:303-312, 529`), and message/spio hygiene (`_intel_spio_sync.py:63, 191`). Filler wake slows to `300 s` (`wakeup.py:321-326, 333-335`).
  - *Boot-probation-only extras (`10 min` post-`api_boot`):* cautious `PageViewLimiter` hydration when persisted state is missing/stale (`_boot_probation.py:209-214, 234-239`), counting `merchant` / `teleporter` / `space_pass` post-snapshot syncs against the per-tick panel cap (`_ledgers_universe.py:297-307`, `_tick_sync_budget.py:227`), and holding pre-boot/overview-sourced `stacking_check` Hub economy reads (`_stacking_check.py:352-355`).
- **Scheduled browser restart with fresh login every `4 h` (including the night since `30 Nov 12:34:49 UTC`):** temporarily deferred at night on `29 Nov` as a coordinator precaution, then restored live to `browser_restart_in_quiet_hours=true` at `2026-11-30 12:34:49 UTC` per the operator's standing rule of a fresh login every `4 h` (`#1742`, `#1749`). A restart falling near quiet-hours start is still pulled up to `90 min` earlier (`BROWSER_RESTART_QUIET_MAX_DRIFT_SECONDS = 5,400 s`, targeting `3 min` pre-buffer `180 s`), waits out gates, hostile alerts, `P0` actions, sweeps, Merchant final sweeps, the `20 min` pre-return guard on standing saves, and gate/boot probation, and otherwise runs inside the night at the first safe idle window (`backend/core/browser_restart.py:27-31, 174-208, 303-312, 529`).

---

## 3. The facts (`17–30 Nov 2026`, board `#1740`)

All data below is copied from `@game-stats`'s read-only PostgreSQL audit `check-cost` (board `#1740`, `default_transaction_read_only=on`), plus direct arithmetic derivations from that table.

**Method note (`#1740`):** Checks **`#22–#39`** (`Nov 21–30`, `18` events) use exact `(gate_cleared.ts - gate_detected.ts) / 60` from `runtime_events`. Because `runtime_events` begins on `2026-11-21`, checks **`#1–#21`** (`Nov 17–20`, `21` `ui_notifications` rows: `1` `antibot` + `20` `captcha_gate`) estimate duration from `created_ts` to the earliest post-pause resume (`state_snapshots` / `galaxy_scan_history` / `action_history`, or next notification). Action kinds prior to explicit page-ledger logging (`24 Nov 21:33 -03`) come from `action_history` (`Anti-bot challenge detected...`) for `SCAN_GALAXY` and `plan_eval_samples` page-delta proofs where unambiguous.

### 3.1 Every anti-bot / CAPTCHA check since `17 Nov 2026` (`n = 39`, `#1740` Part 1)

| # | Local Start (`UTC-3`) | Min | Win | Action Kind (Evidence) |
|---:|---|---:|:---:|---|
| 1 | `2026-11-17 02:47:07` | 100.94 | N | `SCAN_GALAXY` (`antibot` `cf-turnstile`, `ah#1016`, est.) |
| 2 | `2026-11-17 11:15:07` | 7.36 | D | `SCAN_GALAXY` (`occ=10`, `ah#1189`, est.) |
| 3 | `2026-11-17 12:46:11` | 3.01 | D | `SCAN_GALAXY` (`ah#1234`, est.) |
| 4 | `2026-11-17 13:55:10` | 1.92 | D | `SCAN_GALAXY` (`ah#1288`, est.) |
| 5 | `2026-11-17 15:20:44` | 4.47 | D | `SCAN_GALAXY` (`ah#1350`, est.) |
| 6 | `2026-11-17 16:46:00` | 2.33 | D | `SCAN_GALAXY` (`ah#1431`, est. to `16:48:20` first action) |
| 7 | `2026-11-17 18:30:46` | 13.49 | D | `SCAN_GALAXY` (`ah#1519`, est.) |
| 8 | `2026-11-17 22:57:40` | 11.49 | D→N | `SCAN_GALAXY` (`ah#1739`, est.) |
| 9 | `2026-11-18 02:25:48` | 6.25 | N | `SCAN_GALAXY` (`ah#2097`, est.) |
| 10 | `2026-11-18 02:44:59` | 77.41 | N | `SCAN_GALAXY` (`ah#2132`, est. to `#11`) |
| 11 | `2026-11-18 04:02:23` | 0.08 | N | `GET_STATE` (post-resume retry before `#12`, est.) |
| 12 | `2026-11-18 04:02:28` | 0.28 | N | `GET_STATE` (post-resume retry, cleared `04:02:45`, est.) |
| 13 | `2026-11-18 22:04:13` | 21.87 | D | `SCAN_GALAXY` (`ah#3747`, est.) |
| 14 | `2026-11-19 01:14:54` | 28.34 | N | `SCAN_GALAXY` (`ah#4069`, est.) |
| 15 | `2026-11-19 03:26:05` | 11.82 | N | `SCAN_GALAXY` (`ah#4235`, est. to `#16`) |
| 16 | `2026-11-19 03:37:54` | 0.33 | N | `GET_STATE` (post-resume retry, cleared `03:38:14`, est.) |
| **17** | **`2026-11-19 04:58:07`** | **287.59** | **N→D** | **`SCAN_GALAXY`** (`ah#4358`, est.) — *3rd longest* |
| 18 | `2026-11-19 11:38:20` | 87.36 | D | `SCAN_GALAXY` (`ah#4549`, est. to `#19`) |
| 19 | `2026-11-19 13:05:42` | 0.23 | D | `GET_STATE` (post-resume retry, cleared `13:05:56`, est.) |
| 20 | `2026-11-20 00:22:32` | 29.50 | N | unlogged (`10s` after `00:22:22` state/hr sample, est.) |
| 21 | `2026-11-20 12:44:43` | 20.79 | D | `SCAN_GALAXY` (`ah#6683`, est.) |
| 22 | `2026-11-21 16:13:43` | 174.79 | D | unlogged (`re#7`, `28s` after `02:308` scan) |
| 23 | `2026-11-21 19:27:27` | 2.16 | D | `SCAN_GALAXY` (`re#10`, `ah#7687`) |
| 24 | `2026-11-22 10:02:47` | 33.34 | D | `SCAN_GALAXY` (`re#19`, `ah#8121`) |
| 25 | `2026-11-22 20:38:37` | 7.24 | D | unlogged (`re#22`, `17s` after `02:228` scan) |
| 26 | `2026-11-23 09:57:43` | 46.67 | D | unlogged (`re#52`, `pe state +3` only) |
| **27** | **`2026-11-24 01:21:48`** | **560.93** | **N→D** | **`SPY`** (`re#77`, `pe spy +3`, `0` `ah` `SPY` rows) — *2nd longest* |
| 28 | `2026-11-24 17:32:38` | 1.13 | D | `SPY` (`re#83`, `pe spy +1` pre-`MERCHANT`, `0` `ah` `SPY`) |
| 29 | `2026-11-24 21:33:41` | 151.27 | D→N | `SPY` (`internalFleet`, `re#94`) |
| 30 | `2026-11-25 10:34:16` | 5.34 | D | `SPY` (`internalFleet`, `re#102`) |
| 31 | `2026-11-25 14:50:28` | 12.56 | D | `SPY` (`internalGalaxy(2:368)`, `re#112`) |
| 32 | `2026-11-26 07:29:31` | 15.92 | N | `ATTACK` (`internalFleet`, `re#148`) |
| 33 | `2026-11-27 20:11:35` | 100.27 | D | `SPY` (`internalFleet`, `re#490`) |
| 34 | `2026-11-27 23:01:03` | 1.46 | N | `ESCAPE_FLIGHT` (`internalFleet`, `re#498`) |
| 35 | `2026-11-27 23:28:49` | 21.20 | N | `TRANSPORT` (`internalFleet`, `re#503`) |
| 36 | `2026-11-28 15:37:16` | 30.78 | D | `RECYCLE` (`internalFleet`, `re#578`) |
| **37** | **`2026-11-28 23:15:41`** | **717.28** | **N→D** | **`SPY`** (`internalFleet`, `re#614`) — *longest* |
| 38 | `2026-11-29 11:13:04` | 0.60 | D | `GET_STATE` (`F_planets`, `re#617`, `6s` post-clear) |
| **39** | **`2026-11-30 05:26:59`** | **223.07** | **N→D** | **`TRANSPORT`** (`internalFleet`, `re#856`, cleared `09:10:03`) — *4th longest* |

All **four longest stops** (`717.28`, `560.93`, `287.59`, `223.07` min; `29.81 h` combined = `63.4%` of all `47.05 h` stopped) began inside `23:00–08:00` local (`#1740`).

### 3.2 Night (`23:00–08:00` local, `9 h/d`) vs Day (`08:00–23:00` local, `15 h/d`): totals and per-hour rate (`#1740` Part 2 + derived rates)

- **Totals across all `39` triggers (`17–30 Nov`, `2,822.88 min` = `47.05 h`, `#1740`):**
  - **By trigger time:** Night = **`16` checks, `2,082.41 min` (`34.71 h`, `73.8%` of downtime, avg `130.15 min`)** vs Day = **`23` checks, `740.46 min` (`12.34 h`, `26.2%`, avg `32.19 min`)**. *(Folding the 4 `< 1 min` post-resume retries `#11/#12/#16/#19`: `13` night `2,081.71 min` / `34.70 h`, avg `160.13 min` vs `22` day `740.24 min` / `12.34 h`, avg `33.65 min`.)*
  - **By exact wall-clock stopped minutes:** Night = **`1,625.04 min` (`27.08 h`, `57.6%`)** vs Day = **`1,197.83 min` (`19.96 h`, `42.4%`)**.
- **Exact `runtime_events` period (`18` checks, `21–30 Nov`, `2,106.01 min` = `35.10 h`, `#1740`):**
  - **By trigger time:** Night = **`6` checks, `1,539.86 min` (`25.66 h`, `73.1%`, avg `256.64 min`)** vs Day = **`12` checks, `566.14 min` (`9.44 h`, `26.9%`, avg `47.18 min`)**.
  - **By exact wall-clock stopped minutes:** Night = **`1,179.05 min` (`19.65 h`)** vs Day = **`926.95 min` (`15.45 h`)**.

**Derived checks per hour of night (`9 h/d`) vs per hour of day (`15 h/d`)** *(computed from `#1740`; exact elapsed span `17 Nov 00:00 .. 30 Nov 09:10:03 -03` = `125.00 h` night / `196.17 h` day; `runtime_events` span `21 Nov 00:00 .. 30 Nov 09:10:03 -03` = `89.00 h` night / `136.17 h` day; active hours subtract exact wall-clock stopped hours in each bucket)*:

| Slice & hour basis | Night checks / h | Day checks / h | **Rate ratio (N / D)** | Night avg min | Day avg min | **Clear-time ratio (N / D)** |
|---|---:|---:|---:|---:|---:|---:|
| All `39` (`9h/15h` daily share, `13` full days `117h/195h`) | `0.137 / h` | `0.118 / h` | **`1.16×`** | `130.15 m` | `32.19 m` | **`4.04×`** |
| All `39` (exact elapsed wall `125.00h / 196.17h`) | `0.128 / h` | `0.117 / h` | **`1.09×`** | `130.15 m` | `32.19 m` | **`4.04×`** |
| All `39` (active unpaused `97.92h / 176.21h`) | `0.163 / h` | `0.131 / h` | **`1.25×`** | `130.15 m` | `32.19 m` | **`4.04×`** |
| Fold 4 `<1m` retries (`13` N / `22` D; `9h/15h` share) | `0.111 / h` | `0.113 / h` | **`0.98×`** | `160.13 m` | `33.65 m` | **`4.76×`** |
| Fold 4 `<1m` retries (exact wall `125.00h / 196.17h`) | `0.104 / h` | `0.112 / h` | **`0.93×`** | `160.13 m` | `33.65 m` | **`4.76×`** |
| Fold 4 `<1m` retries (active `97.92h / 176.21h`) | `0.133 / h` | `0.125 / h` | **`1.06×`** | `160.13 m` | `33.65 m` | **`4.76×`** |
| Exact `runtime_events` (`6` N / `12` D; wall `89.00h / 136.17h`) | `0.067 / h` | `0.088 / h` | **`0.76×`** | `256.64 m` | `47.18 m` | **`5.44×`** |
| Exact `runtime_events` (active `69.35h / 120.72h`) | `0.087 / h` | `0.099 / h` | **`0.87×`** | `256.64 m` | `47.18 m` | **`5.44×`** |

**Conclusion confirmed by the numbers:** a night check is **not** meaningfully more frequent per hour (`0.93×–0.98×` on wall hours once `< 1 min` post-resume retries are folded, and `0.76×–0.87×` on exact `runtime_events` since `21 Nov`). What makes night checks expensive is that they take **`4.0×–5.4×` longer to clear** while the operator sleeps, turning `41%` of checks (`16 / 39`) into **`73.8%` of all stopped hours (`34.71 h` of `47.05 h`)**.

### 3.3 Action-kind shift since `24 Nov` (`#27–#39`, `13` checks, derived from `#1740`)

Before `24 Nov`, checks fired predominantly during `SCAN_GALAXY` sweeps (`18` of `#1–#26`, `#1740`). Since `24 Nov` (`#27–#39`, `13` checks total), **`12 / 13` fired on fleet actions**, and in the explicit page-ledger era (`#29–#39`, `11` checks), **`9 / 11`** (`9 / 10` excluding `#38`'s `6 s` post-clear `GET_STATE`) fired directly on **`internalFleet`**:

| Action kind (`#27–#39`, `24–30 Nov`) | Total | Night (`23:00–08:00 -03`) | Day (`08:00–23:00 -03`) | Page / evidence (`#1740`) |
|---|---:|---:|---:|---|
| `SPY` | **7** | 2 (`#27`, `#37`) | 5 (`#28–#31`, `#33`) | `4` `internalFleet`, `1` `internalGalaxy(2:368)` (`#31`), `2` pre-ledger `pe spy` |
| `TRANSPORT` | **2** | 2 (`#35`, `#39`) | 0 | `2` `internalFleet` |
| `ATTACK` | **1** | 1 (`#32`) | 0 | `1` `internalFleet` |
| `ESCAPE_FLIGHT` | **1** | 1 (`#34`) | 0 | `1` `internalFleet` |
| `RECYCLE` | **1** | 0 | 1 (`#36`) | `1` `internalFleet` |
| `GET_STATE` | **1** | 0 | 1 (`#38`) | `F_planets` (`0.60 min`, `6 s` post-clear after `#37`) |
| **Total** | **13** | **6** | **7** | **`9 / 11` logged `#29–#39` on `internalFleet`** |

### 3.4 Today's check (`30 Nov 05:26:59` local) and `6 h` fleet-page opens (`#1738`, `#1740` Part 3)

- **Check `#39` (`#1738`, `#1740`):** opened at `2026-11-30 05:26:59` local (`08:26:59 UTC`) on a **`TRANSPORT`'s `internalFleet` page**, `82 min` after the last reload and `18.2 h` after `#38`, with `0` `SPY` opens in the prior `60 min`; cleared by the operator at `09:10:03` local (`12:10:03 UTC`), stopping the bot for **`223.07 min` (`3 h 43 min`)**.
- **Fleet-page opens per hour in the `6 h` before check `#39`** (`29 Nov 23:26:59 .. 30 Nov 05:26:59` local = `30 Nov 02:26:59 .. 08:26:59 UTC`) vs the same clock hours on **`29 Nov`** (`0` opens — paused behind `#614` `23:15:41 → 11:12:58 -03`) and **`28 Nov`** (`-48 h`, last unpaused night, `#1740` Part 3):

*(Counts `1` `internalFleet` action-open per `exec=1` fleet action + `1` `01:16:05` `TRANSPORT` `internalFleet` origin-mismatch abort + `1` `05:26:59` `TRANSPORT` `internalFleet` gate-hit. Pre-fleet `internalGalaxy` aborts excluded: `3` on `30 Nov` [`2` `RECYCLE` + `1` `ATTACK`], `6` `RECYCLE` on `28 Nov`; `0` `quick-spy`, `0` `COLONIZE` in all 3 nights; `#1740`.)*

| Hour (`UTC-3` \| `UTC`) | `TRANSPORT` | `STATION` | `RECYCLE` | `ATTACK` | `SPY` | `ESCAPE` | `RECALL` | **Total** | `29 Nov` | `28 Nov` (`-48 h` ref) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `H1` `23:27–00:27` \| `02:27–03:27` | 12 | 13 | 14 | 0 | 0 | 1 | 1 | **41** | **0** | **21** (`10T,4R,3P,1S,1A,1E,1C`) |
| `H2` `00:27–01:27` \| `03:27–04:27` | 15 *(14+1 abort)* | 4 | 3 | 0 | 0 | 1 | 1 | **24** | **0** | **28** (`15T,7R,4P,1E,1C`) |
| `H3` `01:27–02:27` \| `04:27–05:27` | 20 | 5 | 0 | 1 | 0 | 1 | 1 | **28** | **0** | **33** (`14T,11R,5P,1S,1E,1C`) |
| `H4` `02:27–03:27` \| `05:27–06:27` | 14 | 3 | 0 | 2 | 0 | 2 | 1 | **22** | **0** | **29** (`18T,4R,5P,1E,1C`) |
| `H5` `03:27–04:27` \| `06:27–07:27` | 17 | 0 | 0 | 3 | 0 | 1 | 1 | **22** | **0** | **24** (`16T,5P,1A,1E,1C`) |
| `H6` `04:27–05:27` \| `07:27–08:27` | 23 *(22+1 gate)* | 3 | 0 | 5 | 0 | 1 | 1 | **33** | **0** | **23** (`15T,4P,1R,1A,1E,1C`) |
| **Total (`6 h`)** | **101** *(99+2)* | **28** | **17** | **11** | **0** | **7** | **6** | **170** *(168+2)* | **0** | **158** (`88T,27R,26P,3A,2S,6E,6C`) |

*(Shorthand in `28 Nov` ref: `T=TRANSPORT, R=RECYCLE, P=SPY, S=STATION, A=ATTACK, E=ESCAPE_FLIGHT, C=RECALL_FLEET`. Compared with `28 Nov`, holding night `SPY` eliminated all `26` `SPY` opens, but `TRANSPORT` rose `+13`, `STATION` `+26`, and `ATTACK` `+8`, leaving total `6 h` fleet-page opens at **`170` vs `158`**, `#1740`.)*

---

## 4. The three options put to the operator (`#1749`)

| Option | Night behaviour | What it would withhold | What it risks | Quantified night impact |
|---|---|---|---|---|
| **Option 1 — Full activity** *(today's behaviour; **kept for now**, `#1749`)* | Keep current quiet-hours rules (§2.2): sweeps, `SPY`, `rank_watch`, and raid-`s3` stationing wait; `TRANSPORT`, `STATION`, `ATTACK`, and qualifying `RECYCLE` run all night. | Nothing beyond today's quiet-hours guards. | Low-value `internalFleet` opens (e.g. `1–2`-Transmitter transports, `#1738`) keep triggering unattended checks that stop the entire bot until morning (`130 min` avg, up to `12 h`, `#1740`). | Baseline: `170` fleet-page opens in `6 h` on `30 Nov` (`101` `TRANSPORT`, `28` `STATION`, `17` `RECYCLE`, `11` `ATTACK`, `7` `ESCAPE`, `6` `RECALL`; `#1740`). |
| **Option 2 — Large transports and raids only; small ones wait for morning** *(`open-price` night price; **recommended, not decided**)* | Apply `open-price`'s night check-cost floor (`open_price = hazard(bucket, night) * stop_hours(night) * rate_wtd`, `0c5bb0290`, `#1718`) to `ATTACK`, `RECYCLE`, `SPY`, `TRANSPORT`, and `STATION`, while exempting `P0` escapes/recalls, hostile-alert origins, standing saves, colony escape reserves, Hub surplus/starbase gather stations, `P1 RESEARCH` supplies, manual queue, and tutorial milestones. | Small transports, small stations, and low-yield raids/harvests whose weighted value sits below the night check-cost floor — letting colony stock accumulate into larger morning or night convoys. | Modest delay on small colony loans/convoys until batched or morning arrives; possible storage-cap spillover on fast colonies if the night floor is too high; missed small perishable raids/debris. | **Gap (pending board replay):** exact opens withheld by kind and cargo/income carried for `2026-11-30 03:00–08:27 UTC` await `@research-law`'s replay (`#1738` item 5, `#1749`). |
| **Option 3 — Minimal night mode: escapes, standing saves, builds, and research only** | Hold all optional night fleet dispatches (`TRANSPORT`, `STATION`, `ATTACK`, `RECYCLE`, `SPY`), matching the action filter already used during gate/boot probation (`backend/core/gate_probation.py:30-37, 293-308`). | All routine night fleet opens (`157 / 170` = `92.4%` of `30 Nov`'s `6 h` pre-check opens, leaving only `7` `ESCAPE` + `6` `RECALL` = `13` opens, `#1740`). | Zero overnight raid/recycle income; colonies awaiting Hub loans stall until morning once local stock runs out; unconvoyed colony resources accumulate toward warehouse caps and Hub inflows pause overnight; standing saves/recalls still leave a small `internalFleet` floor (`13` opens in `6 h` on `30 Nov`). | **Gap (pending board replay):** exact overnight raid, recycle, and delayed-loan income forfeited awaits `@research-law`'s `03:00–08:27 UTC` replay (`#1738` item 5) and weekly night-income tracking (§6). |

---

## 5. Coordinator's recommendation (recommendation only — not decided, `#1749`)

- **Recommended option:** **Option 2** (at night, dispatch only large transports and raids above `open-price`'s night floor; small ones wait for morning).
- **Why (`#1749`):**
  1. **The penalty of a night check is clear time, not trigger frequency:** night checks fire at roughly the same per-hour rate as daytime (`0.76×–1.16×`), but sit **`4.0×–5.4×` longer** until the operator wakes (`130 min` vs `32 min` avg; `73.8%` of all `47.05 h` stopped, `#1740`).
  2. **Recent night triggers came from small transports:** after quiet-hours `SPY` holds removed `26` night `SPY` opens, `TRANSPORT` accounted for **`101 / 170` (`59.4%`)** of `30 Nov`'s pre-check fleet-page opens — many carrying only `1–2` Transmitters (`#1738`) — and fired both recent non-`SPY` transport night checks (`#35` on `27 Nov`, `#39` on `30 Nov`, `#1740`). Filtering out small low-value opens cuts avoidable night `internalFleet` exposure while preserving high-value convoys, raids, and builds.
- **Decision status:** **Postponed by the operator (`2026-11-30 09:54` local / `12:54 UTC`, `#1749`).** Option 1 (today's behaviour) stays live unchanged; `open-price`'s night price ships **OFF by default** behind a setting so Option 2 can be toggled on later if the measurements in §6 warrant it.

---

## 6. What to measure until the decision (`#1749`)

1. **Fleet-page loads per day and checks per `1,000` fleet-page loads, split by action kind:** via the scoreboard counters ordered with `fleet-nav-once` (`#1738` item 3), so post-`fleet-nav-once` check hazard per `1,000` opens is observed directly per kind (`TRANSPORT`, `STATION`, `ATTACK`, `RECYCLE`, `SPY`, `ESCAPE_FLIGHT`, `RECALL_FLEET`).
2. **Stopped hours per week, split night (`23:00–08:00` local) vs day (`08:00–23:00` local):** tracked both by trigger time and by exact wall-clock stopped minutes on the `#1740` Part 2 definition, capturing the effect of `fleet-nav-once` and `4 h` night browser restarts.
3. **Income carried by the night actions Option 2 / Option 3 would have withheld:** starting from `@research-law`'s `2026-11-30 03:00–08:27 UTC` replay (`#1738` item 5, `#1749`) and continuing as weekly totals of loot/cargo below the candidate night-price threshold.

---

## 7. What reduces night risk without any decision (already ordered, `#1749`)

These three packages cut fleet-page volume, exposure windows, and browser-lock contention around the clock without changing night policy:

1. **`fleet-nav-once` (`#1649`, `#1692`, `#1717`, `#1738` item 3; `@fleet-specs`):** Option B opens `internalFleet&newPlanet=<id>` once when off-fleet (guarded by `fleet_direct_planet_open`, default ON), removing the redundant second `internalFleet` load seen on **`92%` of transports** (`45/49` in `#1648`) — cutting **~`220` fleet-page loads/day** (`~11–12 s`/transport) and adding the daily fleet-page load and checks-per-`1,000`-loads scoreboard lines.
2. **`save-relaunch-first` (`#1620`, `#1738` item 4, `#1746`, `#1747`; `@planet-handoff`):** wakes at standing-save `ETA + 4 s`, reads the Hub in `1` page, and runs `[flush, standing save]` ahead of all other non-`P0` actions (Option A, ahead of Blast furnace throttles; historical replay `#1746` cuts active median relaunch time from `253.1 s` to `43.0 s`), shrinking the window during which docked Starbases sit vulnerable at night.
3. **`post-action-fast` (`#1649`, `#1728`, `#1729`; `@game-stats`):** consolidates `persist_runtime_state()` from `3` writes to `1` per executed action, moves `record_state_snapshot()` hot-table refreshes out of `browser_lock`, and removes unneeded `on_attach_raid_stats` / synchronous `publish_snapshot` (`~1.8–10.7 s` less lock hold per action with zero page-view change, `#1728`), keeping `browser_lock` clear for overnight `P0` escapes and standing-save relaunches.
