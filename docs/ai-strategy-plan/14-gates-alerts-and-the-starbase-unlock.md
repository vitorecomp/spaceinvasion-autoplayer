# Build day two: gates, operator alerts, and the starbase unlock

**Status: built and live between 2026-11-24 20:39:31 UTC and 2026-11-25 00:28:08 UTC (`main` = `eca48cc`), with Black hole research 2 finished at ~03:22 UTC on 2026-11-25.** This page continues [page 13](13-throughput-slots-and-a-new-universe.md) through the starbase unlock: phone push alerts, the eight-gate ledger, the Merchant window close (`99` trades, `38.0M` Spice-eq) and `merchant-6/7/8/9`, the 72-hour shipyard order ledger and `12`-hour starbase queue horizon, post-gate resume feedback, the hub-as-lender rules (`hub-lender` and `hub-lender-2`), quota ledger + measured rollout travel times, and the unlock reading at `03:25` UTC. All times are UTC.

## In short

- The bot now sends plain text alerts to the operator's phone whenever an anti-bot check, login prompt, mismatch, or idle stall occurs.
- Alerts never include screenshots, links, or reply channels, because only the operator solves verification checks directly in the browser view.
- With the phone alert active, the operator cleared the evening anti-bot check in 68 seconds against hours lost on earlier checks.
- Frequent evening code reloads were followed by another anti-bot check after 4 hours, so future landings will batch.
- The Merchant window closed cleanly after 99 trades, and recipe balancing, early window cutoff, and upcoming Pig iron reserves are now live.
- Fleet-slot caps are now active on every colony, and own-planet cargo convoys are exempt from low-yield holds.
- Daily raid loot reached 100.6 million resources, up sharply from the day before as the Transmitter fleet grew.
- A shipyard order ledger and 12 hour starbase queue target are now live, fixing hidden shipyard queues and duplicate ship quotas.
- The research hub now lends surplus stock above its real starbase queue consumption to unblock waiting colony builders.
- The rollout planner now uses the measured ship travel-time law instead of the old short estimate.
- Post-gate resuming banners and gate diagnostics are live, though a queued galaxy sweep still delayed the latest post-gate action.
- Black hole research finished 29 hours ahead of its deadline, the hub accelerator is built, and the initial starbases are planned.

## What went live

| Live at (UTC) | Commits | What the bot does now |
|---|---|---|
| 2026-11-24 20:39:31 | `4fc3a99` | Sends one-way text webhooks (`ntfy` or JSON) on `captcha_gate`, `login_blocked`, `universe_mismatch`, periodic reminders (`operator_alert_repeat_minutes = 30`), clear duration, and idle watchdog (`operator_alert_idle_minutes = 60`), plus `operator_alert_test` (verified live `20:41:53` UTC) |
| 2026-11-24 21:23:12 | `a60e8d2` | Extracts `StrategyConfigData` into `backend/runtime/api/payloads/strategy_config.py`, builds a 72-hour `BUILD_SHIP` order ledger + serial FIFO queue model across all shipyard consumers, stamps `origin_coords` on `#sp-own-fleet` rows, and batches `P2` starbases to `starbase_queue_horizon_hours` (`12.0` h) |
| 2026-11-24 21:53:01 | `d251246` | Balances hub/shipyard convertible stock + 24h net inflow + origin-attributed raid loot toward `N* = V / 2,366,667` starbases (`merchant_recipe_balance = true`, `merchant_spice_reserve = 2,000,000`), unblocks `<= 10`-min free builders from any spare resource, stops trades `120` s before expiry, and runs one `menu_refresh` `60` s after expiry (`merchant-6+7+8`) |
| 2026-11-24 22:22:38 | `3880611` | Shows a disabled `"Resuming..."` state after `"Solved"` until the first action executes, skips non-essential syncs on the first post-gate snapshot, and records `latest_gate` diagnostics in `runtime_events.details_json` |
| 2026-11-24 22:49:22, 23:51:12 | `bb8466b`, `1e3abd4`, `d16ffe5` | Lends hub stock above `P0`/`P1` needs + time-integrated `starbase_queue_horizon_hours` consumption to waiting colony `P1` steps (`hub_lender_enabled = true`, `hub_lender_convoy_cooldown_seconds = 3600`), pauses reverse convoys during loans, and classifies all own-planet `TRANSPORT` flights as `"high"` slot class |
| 2026-11-24 23:23:29 | `7b6493c`, `a03c646` | Counts 72h ledger-queued and in-flight ships in static `shipyard_targets` quotas (`colony-ship` empire-wide), and switches AI-Planner rollouts to the measured `1/sqrt(v)` flight-time law (`ai_use_measured_travel_law = true`, drift replan run 68 at `23:25:26` UTC) |
| 2026-11-25 00:28:08 | `eca48cc` | Reserves upcoming `merchant_pig_keep_hours` (`24.0` h) of planned colony Pig iron needs net of smelting during bulk and final-sweep Merchant trades (`merchant-9`) |

## Decisions

### 1. Out-of-band operator webhook alerts and single-container `.env` reload (`4fc3a99`, live 2026-11-24 20:39:31 UTC; manual §"Get a phone alert")

- **What the bot does now.** `backend/runtime/bridge/operator_alerts.py` and `backend/runtime/webhook_sender.py` (stdlib `urllib.request`, `5` s timeout, daemon thread, never raises, never blocks the bridge lock, state persisted in `meta['operator_alerts_state']` so `--reload` restarts never double-send) deliver short plain-text alerts whenever automation stops or recovers:
  - **Triggers**: (1) block detected (`captcha_gate`, `login_blocked`, or `universe_mismatch` with zero DB writes while mismatched); (2) reminder every `operator_alert_repeat_minutes` (default `30` min, range `0`..`720`, `0` disables; evaluated passively on `GET /bot_status` and sweep loops with **zero browser calls**); (3) block cleared with elapsed outage (`"resumed after 2 h 31 min"`); and (4) idle watchdog after `operator_alert_idle_minutes` (default `60` min, range `0`..`1440`, `0` disables) with zero executed actions and no active gate while not paused by the operator, followed by `"active again"` on the next executed action. Manual operator pauses in the console never alert.
  - **Two `.env`-only variables**: `SPACEINVASION_ALERT_WEBHOOK_URL` (unset = feature off, zero network calls; scrubbed as a secret by `backend/core/redaction.py`, exposing only `operator_alerts: {configured, format, last_sent_ts, last_error (<class name>)}`) and optional `SPACEINVASION_ALERT_WEBHOOK_FORMAT` (unset auto-selects `ntfy` when the host is `ntfy.sh` or `ntfy.*` with `Title`, `Priority: urgent` and `Tags: warning` headers, otherwise `json` `{"text": "<message>"}` for Google Chat or Slack). Verified live via `operator_alert_test` at `20:41:53` UTC (`configured: true`, `format: "ntfy"`, `sent: true`, `last_error: null`), and `4fc3a99` sent its live `"resumed"` webhook at `03:05:00` UTC after Gate 8 cleared.
  - **Scope fence — one-way text only (operator image/reply request declined).** At `~20:06` UTC the operator asked whether the captcha image could be sent to his phone so he could answer it there. **That was declined.** Under `AGENTS.md` Rule 1 and environment safety rules, the bot makes zero browser calls while gated and never relays challenge images, links, session tokens, or two-way answers; the operator opens noVNC (`http://127.0.0.1:7900`), solves the check in Chrome, and clicks Resume.
  - **Single-container `.env` reload command.** Because `game_api` already declares `env_file: .env`, `podman-compose.yml` required no edits. On a running stack, `.env` edits must be applied **only** to `game_api`:
    ```bash
    podman-compose up -d --no-build --no-deps --force-recreate game_api
    ```
    (run live at `20:02:16` UTC: healthy in `42` s while `browser`, `postgres`, `commander`, and `frontend` stayed untouched). **Never run a bare `podman-compose up -d`** on a running bot: `podman-compose` `1.5.0` tears down and recreates **every** container — including the live Chromium session in `browser` — whenever `podman-compose.yml`'s config hash is stale.
- **Why.** Six anti-bot gates in 72 hours cost `14.4` hours (`20%` of play time) strictly because the operator had no out-of-band notice when automation paused.
- **How to reverse.** Blank or remove `SPACEINVASION_ALERT_WEBHOOK_URL` in `.env` and run `podman-compose up -d --no-build --no-deps --force-recreate game_api`, or set `{"config": {"operator_alert_repeat_minutes": 0, "operator_alert_idle_minutes": 0}}` via `update_config`, or revert `4fc3a99`.

### 2. Eight anti-bot gates (`21`–`25 Nov`): `14.4` h lost before alerts, `68` s at Gate 7, and reload-heavy Gate 8 (`00:33:41` UTC)

- **What the measurements showed.** Across 72 hours (`2026-11-21` to `2026-11-24` afternoon), six anti-bot gates came every `10`–`15` hours of active play regardless of action count, costing **`14.4` hours (`20%` of play time)** waiting to be noticed. Then on the evening of `24`–`25 November`, Gates 7 and 8 came only **`6.8` hours** and **`4.0` hours** apart — across an evening with **eight API hot reloads** (`20:40` to `00:28` UTC), each triggering a full game re-read:

  | # | Gate open → cleared (UTC) | Outage | Active span before gate | Notes |
  |---|---|---|---|---|
  | 1–2 | `2026-11-21 19:13:43` → `22:08:31` (plus `22:27:27` → `22:29:37` stop, and earlier `21 Nov` stops totaling `14.4` h across gates 1–6) | `2` h `54` m `48` s (`+ 2` m `10` s) | — | Recorded in [page 07](07-fleet-plan-cargo-to-the-raids.md#reading-after-24-hours) |
  | 3 | `2026-11-22 13:02:47` → `13:36:07` | `33` m `20` s | `14.6` h (`428` actions) | Normal fleet dispatches beforehand |
  | 4 | `2026-11-22 23:38:37` → `23:45:52` | `7` m `15` s | `10.0` h (`207` actions) | Shortest pre-alert gate |
  | 5 | `2026-11-23 12:57:43` → `13:44:23` | `46` m `40` s | `13.2` h (`287` actions) | Cleared during quota pause |
  | 6 | `2026-11-24 04:21:48` → `13:42:44` | `9` h `20` m `56` s | `14.6` h (`545` actions) | Ate `9` of `24` Merchant hours and `~8` h of lab time (Warp 10 ended `~05:38`; Graviton 1 started `13:51:46`) |
  | **7** | **`2026-11-24 20:32:38` → `20:33:46`** | **`1` m `08` s (`68` s)** | **`6.8` h** | **Phone push sent `20:33:08`, cleared `20:33:46` (`38` s after alert).** Detected inside `navigate_menu("internalTrade")` `54` s after Merchant expiry (**one data point** as a possible stale-link trigger) |
  | **8** | **`2026-11-25 00:33:41` → `03:04:57`** | **`2` h `31` m `16` s** | **`4.0` h** | `latest_gate` ledger: `command = spy`, `page = internalFleet`, `7` views in last `60` s, normal actions beforehand, after `8` API reloads (`20:40`–`00:28`); backup alert `00:34:10`, `4fc3a99` `"resumed"` sent `03:05:00` |

### 3. Merchant window close (`99` trades), inflow-aware recipe balance, `-120` s close, and 24-hour Pig iron keep (`d251246`, `eca48cc`, live 21:53 and 00:28 UTC)

- **Window close (`2026-11-24 20:31:44` UTC).** Closed with **`99` executed trades** (`87` by the bot including `8` `P1` final-sweep trades `19:02`–`20:29` UTC, plus `12` by hand): given `139,472,621` Pig iron + `14,669,989` Spice + `214,800` Metal, received `67,722,626` Metal + `29,557,681` Kryptonite + `1,448,940` Pig iron + `818,229` Spice (`V_in = V_out = 38.0M` Spice-eq conserved).
- **What the Pig-iron-only rule missed & what is now live (`d251246` at `21:53:01` UTC, `eca48cc` at `00:28:08` UTC):**
  1. **Inflow-aware starbase recipe balance (`merchant-6` + `merchant-7` in `d251246`)**: on the hub and any `b9 >= 13` colony, computes `N* = V / 2,366,667` on `convertible stock + 24h net production + 24h origin-attributed raid loot` (`merchant_recipe_balance = true`, `merchant_spice_reserve = 2,000,000`, `95%` storage guard, `N_after - N_before >= 1`, never trading Metal/Kryptonite into a resource whose 24h inflow covers 24h shipyard demand), and generalizes `P1` unblock trades to **any** spare resource when the planet's builder/lab/shipyard is free within `10` minutes (`<= 600` s).
  2. **Clean window close (`merchant-8` in `d251246`)**: stops planning and executing trades at `ends_ts_estimate - 120` s, refuses opening `internalTrade` past that cutoff with zero clicks, runs one `menu_refresh` at `ends + 60` s, and suppresses post-end failure alerts/cooldowns.
  3. **24-hour Pig iron lookahead reserve (`merchant-9`, `eca48cc`)**: `12`–`20` hours after the colony bulk swaps, three colonies (`02:381:04`, `02:381:07`, `02:381:10`) sat waiting `8.9`–`9.5` hours for `~3M` Pig iron each (`Fusion plant 27`, payback `0.7`–`1.5` d) because the bulk rule kept Pig iron only for the *current* step + `500k` floor. `merchant_pig_keep_hours` (`24.0` h default, `0` = legacy) now retains each planet's upcoming `24`h AI-plan Pig iron needs net of Blast furnace smelting, including during the final sweep.
- **How to reverse.** `update_config` with `{"config": {"merchant_recipe_balance": false, "merchant_pig_keep_hours": 0.0}}` restores legacy Pig-iron-only rules, or revert `eca48cc` and `d251246`.

### 4. Shipyard order ledger, `12`-hour starbase queue horizon, and quota ledger (`a60e8d2`, `7b6493c`, live 21:23 and 23:23 UTC)

- **What the bot does now.** Auditing `state_snapshots` (`#374`) proved `GameState.active_queues` missed `4` of `5` snapshots during active Transmitter production, dropped `origin_coords` on `#sp-own-fleet` rows (assigning hub builds to whichever colony was active), and hid queued batches and unit counts. Commit `a60e8d2` (`21:23:12` UTC) extracted `StrategyConfigData` into `backend/runtime/api/payloads/strategy_config.py`, built a 72-hour `BUILD_SHIP` **order ledger + serial FIFO queue model** (`backend/core/shipyard_ledger.py`, re-anchored when a live shipyard job is visible on the active planet), stamped `origin_coords` on `#sp-own-fleet` parses (`is_in_flight_fleet_job` keeping shipyard rows out of flight-slot counts), and wired `starbase_queue_horizon_hours` (`12.0` h default, `0`..`48` h) with a conservative `b9`/`b17` upgrade guard across all starbase and `raid_cargo` rules. Commit `7b6493c` (`23:23:29` UTC) extended the same ledger + in-flight accounting to static `shipyard_targets` quotas and made `colony-ship` (`s8`) empire-wide, eliminating the duplicate `"0/1 Colony ship"` lines seen at `21:26` UTC.
- **Why.** Without the ledger, `12`-hour batching, `P1` first-squadron orders, `raid_cargo`, and `shipyard_targets` all re-ordered blind every tick while ships were already queued.
- **How to reverse.** `update_config` with `{"config": {"starbase_queue_horizon_hours": 0.0}}` restores 1-at-a-time ordering; or revert `7b6493c` and `a60e8d2`.

### 5. Hub as a lender, `TRANSPORT` slot class, and measured rollout travel law (`bb8466b`, `a03c646`, `1e3abd4`, `d16ffe5`, live 22:49–23:51 UTC)

- **What the bot does now.**
  - **Hub lender + piecewise horizon reserve (`bb8466b`, `d16ffe5`)**: when `hub_lender_enabled` (`true`) is on, the hub lends surplus stock above its `P0`/`P1` needs and integrated `starbase_queue_horizon_hours` consumption (`0` rate until running Black hole research 2 finishes, built `b9`/`b17` level until an active upgrade completes, unstarted planned levels ignored; exposed as `reserve_starbases` and `reserve_basis`) to idle-within-10m colony `P1` steps (`Starbase capacity:` first, then payback ascending, skipping `RT >= wait`, sizing `ceil(missing * 1.03)` with no spare fill), while pausing reverse `Hub convoy:` trips for `hub_lender_convoy_cooldown_seconds` (`3600` s) and keeping `P0`/`P1` `TRANSPORT` ahead of `P2 [Large raid]`.
  - **Own-planet `TRANSPORT` is always `"high"` slot class (`1e3abd4`)**: restricts `is_low_value_flight` (`slot_yardstick.py`) to `RECYCLE` and `P2 ATTACK < R_hi` so hub convoys, supply runs and hub loans are never held by `low_cap` (`23:56` UTC live reading: reserve `20` starbases, lendable `16.2M` M / `5.1M` K / `6.0M` S / `1.2M` Pig, `3` ready hub convoys launching unheld).
  - **Measured rollout travel law (`a03c646`)**: `ai_use_measured_travel_law` (`true` default, included in the AI drift key) switches AI-Planner rollouts from the `2.5`–`5x` understated legacy travel formula (`~1,166` s one-way on the late-game fixture) to `estimate_fleet_flight_seconds(..., round_trip=False)` (`~3,411` s one-way, rebuilding the matrix when `r4`/`r5` finishes; triggered automatic replan run 68 at `23:25:26` UTC).
- **Why.** At `21:28` UTC the hub held `20` starbases of stock while colony `P1` builds waited `4.3`–`12.8` h because hub `P1` needs zeroed donor spare; at `22:57` UTC `4` hub convoys (`205k`–`242k` res/h) sat blocked by `low_cap` while `58` recycle flights (`~1.8k` res/h) held `45%` of slots.
- **How to reverse.** `update_config` with `{"config": {"hub_lender_enabled": false, "ai_use_measured_travel_law": false}}`, or revert `d16ffe5`, `1e3abd4`, `a03c646` and `bb8466b`.

### 6. Post-gate resume feedback and gate ledger (`3880611`, live 2026-11-24 22:22:38 UTC; follow-up briefed #406)

- **What the bot does now.** Shows `"Resuming — the bot first reads the game again; the first action follows in about a minute"` with the button disabled until the first action executes (or `300` s), skips full building/research/shipyard/alien/merchant/space_pass syncs on the first post-gate snapshot, and records `latest_gate` diagnostics (`command_kind`, `requested_page`, `seconds_since_previous_gate_cleared`, `page_views_last_60s`, `last_executed_action_kinds`) in `runtime_events.details_json`.
- **Live Gate 8 reading (`03:04:57` → `03:09:04` UTC, `247` s)**: after Gate 8 cleared, a due `50`-page home galaxy sweep grabbed the first execution slot at `03:09:04` UTC (`4` min after clear, blocking other actions while it ran, and leaving cached research time stale because fast-resume skipped the research sync); `reload-light + after-gate hygiene` (`#406`, [page 15](15-the-week-to-first-december.md)) holds galaxy sweeps for `10` minutes after a gate, restores the `5` s gate poll (`3880611` had raised `5` s → `10` s), and staggers skipped syncs `1` per tick.
- **How to reverse.** Revert `3880611`.

## Live settings changed on 2026-11-24

| # | Time (UTC) | Setting | Old → new | Reason | Status / reversal |
|---|---|---|---|---|---|
| 7a | 20:18:37 | `starbase_first_squadron` | `3` → `0` | Temporary safety net before `a60e8d2` landed so `P1` squadron orders could not loop on invisible shipyard queues | Reversed at `21:28:28` UTC (row 7b) |
| 7b | 21:28:28 | `starbase_first_squadron` | `0` → `3` | Restored `6` minutes after `a60e8d2` (`72`h shipyard order ledger) went live | Active (`3`); last manual setting change before the 7-day freeze ([page 15](15-the-week-to-first-december.md)) |

## Operator actions by the agent on 2026-11-24

1. **Three hub Spice Merchant swaps (`19:24:07`–`19:25:27` UTC at `#PP` `02:380:12`, `planet_id = 12476`, dry run first)**: `500,000` Spice → `1,500,000` K (`19:24:07`), `8,000,000` Spice → `20,000,000` M (`19:24:47`), and `6,000,000` Spice → `18,000,000` K (`19:25:27`), lifting hub stock from `32.30M` M / `12.27M` K / `20.86M` S (`6.1` payable) to `52.46M` M / `32.19M` K / `6.49M` S (`16.1` payable by M/K).
2. **Three colony builder-unblock Merchant swaps (`19:30:37`–`19:35:08` UTC, dry run first)**: `214,800` M → `515,520` Pig at `02:381:10` (`19:30:37`, Blast furnace 25 started `19:36:00`), and `155,570` S → `933,420` Pig (`19:32:53`) + `14,419` S → `43,257` K (`19:35:08`) at `02:381:05` (Blast furnace 24 started `19:36:23` after `12.3` h wait).
3. **Single-container `game_api` recreate (`20:02:16` UTC)** (`podman-compose up -d --no-build --no-deps --force-recreate game_api`, `42` s to healthy) and **`operator_alert_test` (`20:41:53` UTC)**.
4. **Interim host alert watcher (`scratch/gate_watch.py`)**: started at `20:05` UTC (`task-24549`, sent `20:33:08` UTC alert on Gate 7) and rewritten at `20:30` UTC (`task-24602`, v2 backup mode active since `20:41:09` UTC).

## Errors made by the agent

- **Merchant rule sold only Pig iron while `20.86M` Spice piled up at the hub, and sold colony Pig iron needed within 24 hours.** Required six manual swaps (`19:24`–`19:35` UTC), `merchant-6/7` (`d251246`), and `merchant-9` (`eca48cc`) after three colonies waited `8.9`–`9.5` h for `~3M` Pig iron each (`23:56` UTC).
- **`merchant-2`'s `"+5 minutes"` passive expiry let the bot click an expired `internalTrade` menu link (`20:32:38` and `20:35:53` UTC).** Replaced by `merchant-8` (`-120` s close + `+60` s `menu_refresh` in `d251246`).
- **Shipyard-queue blindness was missed when `raid-cargo` and `starbase-program` were reviewed on `2026-11-23`.** Caught in `#374` before `3d0c5b5` landed; fixed by `a60e8d2` and `7b6493c`.
- **Two design errors caught on first live readings (`22:53`–`22:57` UTC, fixed in `1e3abd4` + `d16ffe5`):** (1) `#323`'s `"any P2 flight below R_hi is low-value"` rule caught `P2` `TRANSPORT` hub convoys (`4` convoys held while `58` recycles flew); and (2) `#385`'s `"under construction or planned"` `hub_lender` reserve rule reserved `28` starbases (`84M / 56M / 14M`) at planned `b17 L2` (`55/day`) hours before `b17 L1` or `r15 L2` finished, leaving `0` lendable Metal/Kryptonite.
- **Eight hot reloads in one evening (`20:40`–`00:28` UTC) each triggered a full game re-read, and `resume-feedback` raised the gate poll from `5` s to `10` s.** Gate 8 followed only `4.0` h after Gate 7; landings are now batched twice daily (`#406`).
- **`pkill -f` killed the agent's own shell a second time (`20:29` UTC).**

## Marks and readings through the starbase unlock (`2026-11-25 03:25` UTC)

| Mark | Deadline / read at (UTC) | Baseline / live at start | Reading | Verdict |
|---|---|---|---|---|
| Black hole research 2 finished (`r15 = 2`) | 2026-11-26 08:22 | Mining 14 cancelled `2026-11-23 08:21:50`; BHR 1 started `2026-11-24 19:15:33` | Finished **`2026-11-25 ~03:22` UTC** (`~29` h ahead of deadline; despite `12.6` h of gates on 23–25 Nov). Hub `b17 = 2` (`55` starbases/day) built; `Teleportation 1` started `03:25:15` UTC | **Met** |
| First Imperial starbase ordered & first finished (`s16`) | 2026-11-30 | `0` built; `starbase_first_squadron = 3` restored `21:28:28` on 24 Nov; hub stock `77.2M` M / `45.6M` K / `16.4M` S at `03:08` UTC | At `03:25` UTC: `P1` first-squadron order is in the live plan; execution and first completion pending ([page 15](15-the-week-to-first-december.md)) | In progress |
| Next anti-bot gate cleared `<= 10` min after `4fc3a99` alert | Gate 8 (`2026-11-25 00:33:41`) | Pre-alert: `7` m `15` s – `9` h `20` m `56` s; Gate 7 (daytime): `68` s | Gate 8 (`00:33:41` → `03:04:57`, `2` h `31` m `16` s overnight; `4fc3a99` `"resumed"` sent `03:05:00`) | Not met overnight (`2` h `31` m) |
| `"Solved"` / Resume to first executed action `< 60` s | Gate 8 (`2026-11-25 03:04:57`) | Gate 7: `166` s (`2` m `46` s) before `3880611` | `247` s (`03:04:57` → `03:09:04`): a due `50`-page home galaxy sweep ran first (`4` min); `reload-light + after-gate hygiene` briefed (`#406`) | Not met when sweep due |

## Open items

All open items carry forward into the 1 December week plan on [page 15](15-the-week-to-first-december.md).
