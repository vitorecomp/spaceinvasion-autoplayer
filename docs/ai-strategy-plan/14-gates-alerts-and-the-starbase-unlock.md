# Build day two: gates, operator alerts, and the starbase unlock

**Status: operator alerts live on 2026-11-24 at 20:39:31 UTC (`main` = `4fc3a99`); shipyard order ledger, inflow-aware Merchant recipe balance (`merchant-6/7/8`), and post-gate resume feedback in work ahead of the ~03:13–03:23 UTC 2026-11-25 starbase unlock.** This page continues [page 13](13-throughput-slots-and-a-new-universe.md) through the evening of 2026-11-24: the 72-hour anti-bot gate ledger and phone push alerts, the Merchant window close (`99` trades, `38.0M` Spice-eq) and recipe-balance follow-ups, the discovery that `GameState` cannot see queued shipyard batches, and post-gate resume UX. All times are UTC.

## In short

- The bot now sends plain text alerts to the operator's phone whenever an anti-bot check, login prompt, mismatch, or idle stall occurs.
- Alerts never include screenshots, links, or reply channels, because only the operator solves verification checks directly in the browser view.
- Repeated anti-bot checks stopped the bot for 14.4 hours across recent play only because nobody knew a check was waiting.
- With the phone alert active, the operator cleared tonight's anti-bot check in 68 seconds.
- Tonight's check fired right after the bot clicked an expired Merchant menu link, so a cutoff before expiry is now briefed.
- Resuming after that check took nearly 3 minutes without screen feedback, so a resuming banner and faster wakeup are briefed.
- The Merchant window closed cleanly after 99 trades, turning idle Pig iron and surplus Spice into Metal and Kryptonite for starbases.
- Because the automatic Merchant rule sold only Pig iron, the agent ran 6 manual swaps from Spice and Metal and built recipe balancing.
- Fleet-slot caps are now active on every colony, lifting daily raid loot to 100.6 million resources while freeing slots for convoys.
- Database checks showed the home page hides queued shipyard batches and mislabels their planet, which would cause duplicate ship orders.
- A shipyard order ledger with a 12 hour starbase queue target is in work, while priority squadron orders are temporarily turned off.
- Black hole research finishes early tomorrow morning ahead of schedule, leaving the shipyard ledger, Merchant upgrades, and resume feedback to land.

## What went live and what is in work (2026-11-24 20:55 UTC)

| Status | Commit / branch | What it does |
|---|---|---|
| **Live (`20:39:31` UTC)** | `4fc3a99` (`swarm/operator-alert`) | Sends one-way text webhooks (`ntfy` or JSON) on `captcha_gate`, `login_blocked`, `universe_mismatch`, periodic reminders (`operator_alert_repeat_minutes = 30`), clear duration, and idle watchdog (`operator_alert_idle_minutes = 60`), plus `operator_alert_test` (verified live `20:41:53` UTC) |
| **In work (urgent, lands first)** | `swarm/starbase-queue-horizon` | Extracts `StrategyConfigData` out of the full 400-line `backend/runtime/api/payloads/state.py` into `strategy_config.py`, adds a 72-hour `BUILD_SHIP` order ledger + FIFO queue model, and batches `P2` starbases to `starbase_queue_horizon_hours` (`12.0` h) before Black hole research 2 finishes (`~03:13` UTC 25 Nov) |
| **Built, not landed (`6+7`); briefed (`8`)** | `5c67767`, `fbffdbb` + `swarm/merchant-8` | Balances hub/shipyard convertible stock + 24h net inflow toward `N* = V / 2,366,667` starbases (`merchant_recipe_balance`, `merchant_spice_reserve = 2,000,000`), unblocks `<= 10`-min free builders from any spare resource, stops trades `120` s before expiry, and refreshes `Navi` `60` s after expiry (stacks onto `strategy_config.py` as one commit) |
| **Briefed (in work)** | `swarm/resume-feedback` | Shows a disabled `"Resuming..."` state after `"Solved"` until the first action runs, polls `GET /bot_status` every `10` s during gates, trims the `2` min `46` s post-gate `plan` delay, and logs gate-trigger diagnostics in `runtime_events.details_json` |

## Decisions

### 1. Out-of-band operator webhook alerts and single-container `.env` reload (`4fc3a99`, live 2026-11-24 20:39:31 UTC; manual §"Get a phone alert")

- **What the bot does now.** `backend/runtime/bridge/operator_alerts.py` and `backend/runtime/webhook_sender.py` (stdlib `urllib.request`, `5` s timeout, daemon thread, never raises, never blocks the bridge lock, state persisted in `meta['operator_alerts_state']` so `--reload` restarts never double-send) deliver short plain-text alerts whenever automation stops or recovers:
  - **Triggers**: (1) block detected (`captcha_gate`, `login_blocked`, or `universe_mismatch` with zero DB writes while mismatched); (2) reminder every `operator_alert_repeat_minutes` (default `30` min, range `0`..`720`, `0` disables; evaluated passively on `GET /bot_status` and sweep loops with **zero browser calls**); (3) block cleared with elapsed outage (`"resumed after 9 h 21 min"`); and (4) idle watchdog after `operator_alert_idle_minutes` (default `60` min, range `0`..`1440`, `0` disables) with zero executed actions and no active gate while not paused by the operator, followed by `"active again"` on the next executed action. Manual operator pauses in the console never alert.
  - **Two `.env`-only variables**: `SPACEINVASION_ALERT_WEBHOOK_URL` (unset = feature off, zero network calls; scrubbed as a secret by `backend/core/redaction.py`, exposing only `operator_alerts: {configured, format, last_sent_ts, last_error (<class name>)}`) and optional `SPACEINVASION_ALERT_WEBHOOK_FORMAT` (unset auto-selects `ntfy` when the host is `ntfy.sh` or `ntfy.*` with `Title`, `Priority: urgent` and `Tags: warning` headers, otherwise `json` `{"text": "<message>"}` for Google Chat or Slack). Verified live via `operator_alert_test` at `20:41:53` UTC (`configured: true`, `format: "ntfy"`, `sent: true`, `last_error: null`).
  - **Scope fence — one-way text only (operator image/reply request declined).** At `~20:06` UTC the operator asked whether the captcha image could be sent to his phone so he could answer it there. **That was declined.** Under `AGENTS.md` Rule 1 and environment safety rules, the bot makes zero browser calls while gated and never relays challenge images, links, session tokens, or two-way answers; the operator opens noVNC (`http://127.0.0.1:7900`), solves the check in Chrome, and clicks Resume.
  - **Single-container `.env` reload command.** Because `game_api` already declares `env_file: .env`, `podman-compose.yml` required no edits. On a running stack, `.env` edits must be applied **only** to `game_api`:
    ```bash
    podman-compose up -d --no-build --no-deps --force-recreate game_api
    ```
    (run live at `20:02:16` UTC: healthy in `42` s while `browser`, `postgres`, `commander`, and `frontend` stayed untouched). **Never run a bare `podman-compose up -d`** on a running bot: `podman-compose` `1.5.0` tears down and recreates **every** container — including the live Chromium session in `browser` — whenever `podman-compose.yml`'s config hash is stale.
- **Why.** Six anti-bot gates in 72 hours cost `14.4` hours (`20%` of play time) strictly because the operator had no out-of-band notice when automation paused.
- **How to reverse.** Blank or remove `SPACEINVASION_ALERT_WEBHOOK_URL` in `.env` and run `podman-compose up -d --no-build --no-deps --force-recreate game_api`, or set `{"config": {"operator_alert_repeat_minutes": 0, "operator_alert_idle_minutes": 0}}` via `update_config`, or revert `4fc3a99`.

### 2. The 72-hour anti-bot gate ledger (`14.4` h lost) and the 7th gate (`68` s with phone alert)

- **What the measurements showed.** Across 72 hours on Universe 31 (`2026-11-21` to `2026-11-24`), six anti-bot gates paused the bot every **`10`–`15` hours of active play** regardless of action rate, costing **`14.4` hours in total (`20%` of all play time, `7` minutes to `9` h `21` min per gate)** solely waiting to be noticed, with normal fleet dispatches `11`–`63` s beforehand and no shared error pattern:

  | # | Gate open → cleared (UTC) | Outage | Active span before gate | Notes |
  |---|---|---|---|---|
  | 1–2 | `2026-11-21 19:13:43` → `22:08:31` (plus `22:27:27` → `22:29:37` stop, and earlier `21 Nov` window stops totaling `14.4` h across gates 1–6) | `2` h `54` m `48` s (`+ 2` m `10` s) | — | Recorded in [page 07](07-fleet-plan-cargo-to-the-raids.md#reading-after-24-hours) |
  | 3 | `2026-11-22 13:02:47` → `13:36:07` | `33` m `20` s | `14.6` h (`428` actions) | Normal fleet dispatches beforehand |
  | 4 | `2026-11-22 23:38:37` → `23:45:52` | `7` m `15` s | `10.0` h (`207` actions) | Shortest pre-alert gate |
  | 5 | `2026-11-23 12:57:43` → `13:44:23` | `46` m `40` s | `13.2` h (`287` actions) | Cleared during quota pause |
  | 6 | `2026-11-24 04:21:48` → `13:42:44` | `9` h `20` m `56` s | `14.6` h (`545` actions) | Ate `9` of `24` Merchant hours and `~8` h of lab time (Warp 10 ended `~05:38`; Graviton 1 started `13:51:46`) |
  | **7** | **`2026-11-24 20:32:38` → `20:33:46`** | **`1` m `08` s (`68` s)** | **`6.8` h** | **Phone push sent `20:33:08`, cleared `20:33:46` (`38` s after alert).** Detected inside `navigate_menu("internalTrade")` `54` s after Merchant expiry (**one data point** as a possible stale-link trigger) |

### 3. Merchant window close (`99` trades) and inflow-aware starbase recipe balance (`merchant-6/7` built, not landed; `merchant-8` briefed)

- **What happened at window close (`2026-11-24 20:31:44` UTC).** `merchant_status.active` flipped `false` with **`99` executed trades** (`87` automatic by the bot — including `8` `P1` final-sweep trades at `19:02:26` and `19:42`–`20:29` UTC — plus `12` watched/manual trades by the agent):
  - **Given**: `139,472,621` Pig iron + `14,669,989` Spice + `214,800` Metal (`38.0M` Spice-eq).
  - **Received**: `67,722,626` Metal + `29,557,681` Kryptonite + `1,448,940` Pig iron + `818,229` Spice (`38.0M` Spice-eq).
  - **Post-close empire stock (`20:51` UTC)**: hub `#PP` holds **`60.30M` Metal, `36.91M` Kryptonite, `9.44M` Spice** (`18` starbases payable on hub stock alone); empire holds `21.9M` Pig iron, `79.7M` Metal, `45.2M` Kryptonite, `13.3M` Spice.
- **What the Pig-iron-only rule missed (`19:16` UTC) and the three follow-up packages:**
  - By `19:16` UTC every planet's Pig iron sat below `P0`/`P1` needs + `500k` floor (empire Pig iron `17.7M` vs `P1` needs `~26M`), so the bot's sweep stopped while the hub held **`20.86M` Spice** (`~24M`/day raid Spice inflow vs `0.5M` Spice per starbase) alongside `32.3M` Metal and `12.26M` Kryptonite (only `6.1` starbases payable, Kryptonite-bound), and two colonies (`02:381:10`, `02:381:05`) had idle builders waiting `0.7` h and `12.3` h for Pig iron/Kryptonite while holding spare Metal/Spice.
  - **Spice-value identity**: at Merchant rates (`6 : 2.5 : 3 : 1`), every trade preserves `V = P/6 + M/2.5 + K/3 + S`, so any convertible pool pays at most `N* = V / v_recipe` starbases (`v_recipe = 3M/2.5 + 2M/3 + 0.5M = 2,366,667` Spice-eq), with optimal target `N* * (0, 3M, 2M, 0.5M)`.
  - **`merchant-6` (`5c67767`) + `merchant-7` (`fbffdbb`) (built, not yet landed)**: computes `N*` on `convertible stock + 24h net inflow` (net mine output + origin-attributed 24h won `battle_reports` loot) on the hub and any `b9 >= 13` colony (keeping `merchant_spice_reserve = 2,000,000`, `95%` storage guard, `N_after - N_before >= 1`, and never trading Metal/Kryptonite into a resource whose 24h inflow covers 24h shipyard capacity), and unblocks any `P0`/`P1` resource shortage from the largest Spice-eq spare when that planet's builder/lab/shipyard is free within `10` minutes (`<= 600` s). Held from landing at `20:53` UTC only because `backend/runtime/api/payloads/state.py` hit `402 / 400` lines on rebase onto `4fc3a99`.
  - **`merchant-8` (briefed `#378`, in work, to land with `6+7` as one commit)**: stops planning and executing Merchant trades at `ends_ts_estimate - 120` s, refuses opening `internalTrade` past that cutoff with zero clicks, runs one `menu_refresh` at `ends_ts_estimate + 60` s, and suppresses post-expiry failure alerts/cooldowns (fixing the `20:32:38` gate click and the `20:35:53` `"Failed to open internalTrade ... no such element"` attempt).
- **How to reverse (once landed).** `update_config` with `{"config": {"merchant_recipe_balance": false}}` restores Pig-iron-only Merchant rules; `{"config": {"merchant_auto": false}}` disables automatic trading.

### 4. Starbase queue horizon (`12` h) and the shipyard-queue blindness finding (`swarm/starbase-queue-horizon`, in work)

- **Why a queue horizon is needed (`#368`).** SpaceInvasion continues building ships already queued in `b9` while the bot is paused at an anti-bot gate, whereas single-ship idle ordering loses up to `~10` hours of shipyard output (`~6` starbases at `13.75/day`, `~11` at `27.5/day` with `b17 L1`) on an overnight gate. `starbase_queue_horizon_hours` (default `12.0` h, range `0`..`48` h; `0 =` 1-at-a-time) batches `P2` `BUILD_SHIP s16 x k` (`k = min(payable, ceil((horizon - queued_h) * rate))`) whenever `queued_h < horizon / 2` (`6` h), conservatively capped before any ready/planned `b9` or `b17` upgrade on that planet.
- **Why `3d0c5b5` was held back (`#374`): the bot cannot see its own shipyard queue in `GameState`.** Auditing `state_snapshots.state_json->'active_queues'` revealed three defects:
  1. **Missing in 4 of 5 snapshots**: while four Transmitter batches (`20 + 20 + 20 + 18` ordered at `14:38:49`, `14:47:08`, `14:54:29` and `14:58:14` UTC on hub `12476`) ran non-stop until `~15:30` UTC, only `1` of `5` state snapshots (`15:16:23` UTC) held a shipyard job (and only `6` snapshots across `3` days and `300+` Transmitters built).
  2. **Wrong planet attribution**: `parse_home_metadata` (`backend/parsing/overview.py`) sets `origin_coords = ""` on `fleet`-category shipyard rows, and `job_on_planet` assigns origin-less jobs to whichever planet is active (`12487` at `15:16:23` UTC) — making the busy hub look idle and an idle colony look busy.
  3. **No unit count and no waiting batches**: the home-page box reports only the currently building batch (`data-total ≈ 977` s for the `18`-ship batch at `~54` s/ship) with no quantity and hides queued batches behind it (`raid_cargo_auto`'s `"never while busy"` check had already double-ordered at `02:47:18`+`02:48:13` and `14:38`–`14:58` UTC).
- **Fix in work (`#374` + `#379`, lands first on `4fc3a99`).** Build a 72-hour per-planet `BUILD_SHIP` **order ledger + sequential FIFO queue model** from executed `action_history` rows (`start = max(prev_end, order_ts)`, `end = start + qty * unit_seconds` via `backend/core/ship_timing.py`, re-anchored only when a live shipyard job is observed with that planet active), drive **all** shipyard rules from the model (`starbase_first_squadron` satisfied when `max(docked + in_flight + queued, ever_ordered) >= target`, legacy sink, `12` h horizon, `b9`/`b17` step guard, colony gather gate, dashboard `queued`/`queued_hours`, and `raid_cargo_auto`), fix origin-less attribution, and move `StrategyConfigData` into `backend/runtime/api/payloads/strategy_config.py` (`state.py` was at `400 / 400` lines). As a live safety net until it lands, `starbase_first_squadron` was set to `0` at `20:18:37` UTC.
- **How to reverse.** Once landed, `update_config` with `{"config": {"starbase_queue_horizon_hours": 0.0}}` restores single-ship orders; `{"config": {"starbase_first_squadron": 3}}` restores the 3-ship `P1` squadron.

### 5. Post-gate resume feedback, 10-second polling, and gate diagnostic ledger (`swarm/resume-feedback`, briefed #378)

- **What happened live (`20:33:46` – `20:36:32` UTC).** After solving Gate 7 at `20:33:46` UTC, the operator pressed `"Solved"` **four times** and reported `"the bot is not resuming"` because `2` minutes `46` seconds (`166` s) elapsed with no UI feedback before the first action executed (`plan` finished at `20:35:51` UTC, expired Merchant attempt failed at `20:35:53` UTC, first `SPY` executed at `20:36:32` UTC).
- **What is briefed (`#378`, in work).** (1) Show `"Resuming — the bot first reads the game again; the first action follows in about a minute"` with the Resume button disabled until the first action executes (or `5` min); (2) poll `GET /bot_status` every `10` s in `commander` while gated (zero browser calls); (3) measure and trim non-essential reads before the first post-gate `plan` (target `< 60` s to first action); and (4) store a gate diagnostic ledger in `runtime_events.details_json` (command kind, menu/page requested, seconds since previous gate cleared, page views in last `60` s, last `5` executed action kinds) and show the latest entry on the console.
- **How to reverse.** UI/telemetry and commander gate-poll improvement; revert the `resume-feedback` commit if needed.

## Live settings changed on 2026-11-24

| # | Time (UTC) | Setting | Old → new | Reason | How to reverse |
|---|---|---|---|---|---|
| 7 | 20:18:37 | `starbase_first_squadron` | `3` → `0` | Safety net after finding `GameState` shipyard-queue blindness (`#374`): prevents `P1` squadron orders from looping every tick and pulling colony stock via `P1` transports if Black hole research 2 (`~03:13` UTC 25 Nov) finishes before the 72h order ledger lands (`P2` sink remains on) | `update_config` `{"config": {"starbase_first_squadron": 3}}` once `swarm/starbase-queue-horizon` is live |

## Operator actions by the agent on 2026-11-24

1. **Three hub Spice Merchant swaps (`19:24:07`–`19:25:27` UTC at `#PP` `02:380:12`, `planet_id = 12476`, dry run first)** before `merchant-6` existed:
   - `19:24:07` UTC: `500,000` Spice → `1,500,000` Kryptonite
   - `19:24:47` UTC: `8,000,000` Spice → `20,000,000` Metal
   - `19:25:27` UTC: `6,000,000` Spice → `18,000,000` Kryptonite
   - **Result**: converted `14,500,000` Spice into `20,000,000` Metal + `19,500,000` Kryptonite, raising hub stock from `32.30M` M / `12.27M` K / `20.86M` S (`6.1` starbases payable) to `52.46M` M / `32.19M` K / `6.49M` S (`16.1` payable by M/K, `13.0` by S).
2. **Three colony builder-unblock Merchant swaps (`19:30:37`–`19:35:08` UTC, dry run first)**:
   - `19:30:37` UTC at `02:381:10` (`12490`): `214,800` Metal → `515,520` Pig iron (Blast furnace 25 started at `19:36:00` UTC after `0.7` h idle wait).
   - `19:32:53` UTC at `02:381:05` (`12485`): `155,570` Spice → `933,420` Pig iron, and `19:35:08` UTC: `14,419` Spice → `43,257` Kryptonite (Blast furnace 24 started at `19:36:23` UTC after `12.3` h idle wait).
3. **Single-container `game_api` recreate (`20:02:16` UTC)** and **`operator_alert_test` (`20:41:53` UTC)**: paused automation, waited for idle, ran `podman-compose up -d --no-build --no-deps --force-recreate game_api` (`42` s to healthy; `browser`, `postgres`, `commander`, `frontend` untouched) to pick up the operator's `.env` ntfy URL, resumed, and triggered `operator_alert_test` once `4fc3a99` landed.
4. **Interim host alert watcher (`scratch/gate_watch.py`)**: launched on the host at `20:05` UTC (`task-24549`, polling `GET /bot_status` every `60` s; sent the `20:33:08` UTC phone alert on Gate 7) and upgraded at `20:30` UTC (`task-24602`, v2) to switch automatically to backup mode once `operator_alerts.configured` turned `true` (`20:41:09` UTC).

## Errors made by the agent

- **Merchant rule sold only Pig iron while `20.86M` Spice piled up at the hub.** Designed `725112e`..`4692bd4` around draining the initial `84.2M` Pig iron stockpile and missed `~24M`/day of raid Spice arriving against a `0.5M`-Spice starbase recipe (and colony builders waiting on Pig iron while holding Metal/Spice), requiring six manual trades (`19:24`–`19:35` UTC) and `merchant-6/7`.
- **`merchant-2`'s `"+5 minutes"` passive expiry let the bot click an expired `internalTrade` menu link (`20:32:38` and `20:35:53` UTC).** Keeping `merchant_status` active `5` minutes past `ends_ts_estimate` (`20:31:44` UTC) instead of stopping slightly early let `navigate_menu("internalTrade")` click a stale link `54` s after expiry (where Gate 7 fired after only `6.8` h) and fail at `20:35:53` UTC (`merchant-8` stops `120` s before expiry).
- **Shipyard-queue blindness was missed when `raid-cargo` and `starbase-program` were reviewed on `2026-11-23`.** Assumed `GameState.active_queues` tracked per-planet `b9` ship queues; in fact `parse_home_metadata` drops `origin_coords` on shipyard jobs, shows only the active batch without unit counts, and missed `4` of `5` snapshots during `14:38`–`15:30` UTC Transmitter production (already causing duplicate Transmitter orders and catching `3d0c5b5` in review `#374` right before landing).
- **`pkill -f` killed the agent's own shell a second time (`20:29` UTC).** Despite recording the bracket-class rule on `2026-11-23`, running `pkill -f` with a plain pattern while replacing `gate_watch.py` matched the shell's own command string.

## Marks

- **Starbase research unlock (`Black hole research 2` finished `~03:13`–`03:23` UTC on `2026-11-25` vs deadline `2026-11-26 08:22` UTC)**: despite `9` h `21` min lost to Gate 6, the bot completed Graviton 1–10 (`13:51:46`–`19:15` UTC) and started Black hole research 1 at `19:15:33` UTC (`~21:54`–`22:05` UTC finish); level 2 (`5` h `18` min, `1M` M + `2M` K + `0.5M` S) is on pace to finish `~29` hours ahead of the mark (not measured yet).
- **First Imperial starbase ordered (`~03:13`–`03:23` UTC on `2026-11-25`) and first finished Imperial starbase (`~04:58` UTC on `2026-11-25`, vs 7-day mark `2026-11-30`)**: hub holds `60.30M` M / `36.91M` K / `9.44M` S (`18` payable) at `20:51` UTC, with hub `Microsystem accelerator 1` (`+13.75/day`) queued behind Fleet base 12 (`~23:44` UTC); verify `starbases.queued` / `queued_hours` against the live shipyard box after the order ledger lands and `starbase_first_squadron = 3` is restored (not measured yet).
- **Next anti-bot gate cleared within `10` minutes of `4fc3a99`'s own phone alert** (expected `~06:30`–`11:30` UTC on `2026-11-25` at the `10`–`15` h cadence; interim watcher proved the phone path in `68` s on Gate 7; first gate under `4fc3a99` not measured yet).
- **Time from clicking `"Solved"` / Resume to first executed action `< 60` seconds** once `swarm/resume-feedback` is live (baseline at Gate 7 `20:33:46` → `20:36:32` UTC: `166` s / `2` min `46` s across `4` operator clicks; not measured yet).

### Readings

| Mark | Deadline / read at (UTC) | Baseline / live at start | Reading | Verdict |
|---|---|---|---|---|
| Black hole research 2 finished (`r15 = 2`) | 2026-11-26 08:22 (est. `2026-11-25 ~03:18`) | BHR 1 running (`19:15:33` on 24 Nov, ends `~21:54`–`22:05`); BHR 2 takes `5` h `18` m | | |
| First Imperial starbase ordered & first finished (`s16`) | 2026-11-30 (est. `2026-11-25 ~03:20` / `~05:00`) | `0` built; hub stock `60.30M` M / `36.91M` K / `9.44M` S (`18` payable); `starbase_first_squadron = 0` pending ledger | | |
| Next anti-bot gate cleared `<= 10` min after `4fc3a99` phone alert | Next gate (`~06:30`–`11:30` on 2026-11-25) | Pre-alert gates: `7` m `15` s to `9` h `20` m `56` s (`14.4` h / 6 gates); Gate 7 w/ interim watcher: `68` s | | |
| `"Solved"` / Resume to first executed action `< 60` s | Next gate after `resume-feedback` lands | Gate 7 (`20:33:46` → `20:36:32` UTC): `166` s (`2` m `46` s), `4` operator clicks | | |

## Open items

- **Land `swarm/starbase-queue-horizon` before `~03:13` UTC on `2026-11-25`** (72h `BUILD_SHIP` order ledger, sequential queue model, `12` h horizon, and `StrategyConfigData` extraction to `backend/runtime/api/payloads/strategy_config.py`), then restore live `starbase_first_squadron` from `0` to `3` and verify `queued_hours` on the first starbase order.
- **Land combined `swarm/merchant-6` + `7` + `8`** on top of `strategy_config.py` (inflow-aware starbase recipe balance, multi-resource `<= 10`-min builder unblock, and `ends - 120` s hard cutoff + `ends + 60` s `menu_refresh`).
- **Land `swarm/resume-feedback`** (`"Resuming..."` UI state, `10` s gate poll in `commander`, trimmed post-gate `plan` latency, and `runtime_events.details_json` gate ledger).
- **Kill the backup host alert watcher (`task-24602`)** once `4fc3a99` has delivered through one live anti-bot gate on its own.
- **Space Pass Rubblefields week (from `2026-11-27`)**: `space_pass_auto_claim` is `true`; decide a timing rule before claiming any research-cut or time-windowed reward.
- **Research-start `READY` lag (`19:16`–`19:26` UTC, low priority)**: right after `RESEARCH` starts, `GameState` lacks the new research queue entry until `internalResearch` is read again, listing the started level as `READY` in between (zero second clicks occurred).
- **Carried forward from [page 12](12-starbase-economy-payback-and-merchant.md) and [page 13](13-throughput-slots-and-a-new-universe.md)**: galaxy-sweep browser lock length (`>= 8` min), single-planet Solar cell trial (`solar_cells_mode = "trial"`), and AI-Planner rollout transport travel-time law (`1/sqrt(v)`).
