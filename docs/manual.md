# SpaceInvasion Autoplayer — Operator & System Manual

Operational handbook for installing, running, monitoring, backing up, and verifying `spaceinvasion-autoplayer` using the **Podman Compose** stack (`podman-compose.yml`).

---

## 1. Prerequisites & Credentials

- **Podman & `podman-compose`** (runs PostgreSQL 16, Chromium/noVNC, `game_api`, `commander`, and Vite `frontend`).
- **Python 3.12+** (`.venv/` for running local verification suites `scripts/check.py` and `pytest`).
- **Node.js 22+** (built inside `docker/Containerfile.backend` in containers; used on host for `npm --prefix frontend test`).
- **Credentials (`.env`)**: Copy `.env.example` to git-ignored `.env`:

```env
SPACEINVASION_EMAIL=you@example.com
SPACEINVASION_PASSWORD=your-password
SPACEINVASION_UNIVERSE=RETRO
```

Never commit `.env`, `.sessions/`, `.browser_profile/`, `data/`, or `logs/`.

---

## 2. Running the Stack (Podman Compose, 5 Containers)

```bash
podman-compose up -d --build
podman-compose ps
```

Services & local ports (`127.0.0.1` only):
- **`postgres`** (`127.0.0.1:5433`): PostgreSQL 16 with `pg_stat_statements` enabled and `./data/postgres` persistent volume.
- **`browser`** (`127.0.0.1:7900`): Persistent Chromium + noVNC (`http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale`) for manual login/CAPTCHA resolution.
- **`game_api`** (`127.0.0.1:8787`): HTTP JSON API (`bin/game_api.py --reload`) serving the built Operator Console from `/opt/spaceinvasion-ui` (`SPACEINVASION_UI_DIR=/opt/spaceinvasion-ui`).
- **`commander`**: Pure-HTTP autonomous loop (`bin/commander.py --live --loop --reload`).
- **`frontend`** (`127.0.0.1:5173`): Optional live Vite dev server proxying API calls to `game_api`.

**CAPTCHA / Anti-Bot Stop Behavior**: If Cloudflare Turnstile or a BitMeUp challenge appears, automation pauses immediately and persists a `captcha_gate` notification in the Operator Console (zero browser calls while blocked). Resolve the challenge manually in noVNC (`http://127.0.0.1:7900`), then click **Resume** in the Operator Console.

---

## Get a phone alert when the game asks for verification

`game_api` can send an optional webhook whenever automation stops on verification (`captcha_gate`), login/universe selection (`login_blocked`), database universe mismatch, or when the bot goes idle with no executed actions (`operator_alert_idle_minutes`), plus reminders (`operator_alert_repeat_minutes`) and a recovery notice once resumed.

- **One-way text only (scope fence):** Every alert is strictly plain one-way status text (short sentence, universe name, UTC timestamp). It **never** captures or sends screenshots/images of the challenge, **never** provides a reply/answer channel, and **never** includes clickable URLs, links, addresses, or session IDs. While a gate is open, automation makes zero browser calls (`AGENTS.md` Rule 1); open the browser view (`http://127.0.0.1:7900`) and solve the check manually, then press **Resume**.
- **No compose edits needed:** `game_api` loads `.env` via `env_file: .env`, so setting the variables below in `.env` requires zero changes to `podman-compose.yml`.

### Option A: Phone push alert via ntfy (recommended, one line)

1. Install the **ntfy** app on your phone (or open `https://ntfy.sh`) and subscribe to a hard-to-guess topic name (for example `si-alerts-7f4c9a2e8b10`, because public ntfy topics have no password unless self-hosted).
2. Set `SPACEINVASION_ALERT_WEBHOOK_URL` in `.env` (keep `SPACEINVASION_ALERT_WEBHOOK_FORMAT` unset — hosts equal to `ntfy.sh` or starting with `ntfy.` use `ntfy` automatically):

```env
SPACEINVASION_ALERT_WEBHOOK_URL=https://ntfy.sh/<your-hard-to-guess-topic>
```

3. Apply the updated `.env` to the running `game_api` container without touching `browser`, `postgres`, `commander`, or `frontend`:

```bash
podman-compose up -d --no-build --no-deps --force-recreate game_api
```

> **Warning:** Always use `--no-build --no-deps --force-recreate game_api` on a running bot. A bare `podman-compose up -d` recreates **every** container (the live `browser` session included) whenever `podman-compose.yml` changed since the containers were created (`podman-compose` 1.5.0 tears down all containers when any config hash is stale).

4. Open the Console **Settings** page (`Runtime & Autopilot Execution` -> **Operator Alerts Webhook**) and click **Send test alert** to verify delivery.

### Option B: Google Chat (or Slack) incoming webhook

Set the incoming webhook URL in `.env` (`json` sends `{"text": "<message>"}`, and any non-`ntfy` host defaults to `json`, or set `SPACEINVASION_ALERT_WEBHOOK_FORMAT=json` explicitly):

```env
SPACEINVASION_ALERT_WEBHOOK_URL=https://chat.googleapis.com/v1/spaces/SPACE_ID/messages?key=...&token=...
SPACEINVASION_ALERT_WEBHOOK_FORMAT=json
```

Then apply it with `podman-compose up -d --no-build --no-deps --force-recreate game_api` and click **Send test alert** on the **Settings** page. Never commit `.env` or share webhook URLs (`game_api` treats `SPACEINVASION_ALERT_WEBHOOK_URL` as a secret and scrubs it from logs, payloads, and errors).

---

## 3. Starting in a New Universe

Each SpaceInvasion universe gets its own PostgreSQL database inside the shared `postgres` container so planet snapshots, galaxy intel, raid ledgers, and strategy configs never mix across universes.

### What the operator does by hand, in order

1. **Join the universe in the browser view (`noVNC`)**: Open `http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale`, log in to the BitMeUp portal, join the target universe manually, dismiss any opening banner, and leave Chrome seated inside the live game shell (`internalHome`) of that universe.
2. **Configure `.env`** (git-ignored copy of `.env.example`, keeping `SPACEINVASION_EMAIL` / `SPACEINVASION_PASSWORD` from Section 1):

```env
SPACEINVASION_UNIVERSE=SIRIUS
SPACEINVASION_DB_NAME=spaceinvasion_u32
SPACEINVASION_SPECIALIZATION=fleeter,miner
# SPACEINVASION_ACCOUNT_END_UTC=2026-12-01T00:00Z
SPACEINVASION_OPERATOR_QUIET_HOURS_UTC=03:30-13:30
SPACEINVASION_ALERT_WEBHOOK_URL=https://ntfy.sh/<your-hard-to-guess-topic>
```

   - **`SPACEINVASION_UNIVERSE`**: target universe name shown in login checks and phone alerts.
   - **`SPACEINVASION_DB_NAME=spaceinvasion_u<N>`**: isolated PostgreSQL database on the shared server (leave unset only for the default `spaceinvasion` database).
   - **`SPACEINVASION_SPECIALIZATION`**: ordered comma-separated list from `{miner, fleeter, researcher, alien}` (or leave unset/empty to keep automatic spending off; unknown path names disable the feature and log a startup warning + Console notice).
   - **`SPACEINVASION_ACCOUNT_END_UTC`**: optional ISO-UTC end deadline (`YYYY-MM-DD` for `00:00Z` or `YYYY-MM-DDTHH:MM(:SS)Z`) seeded into `account_end_utc` when the database has no hand-set Console value (a value set or cleared in the Operator Console wins; invalid text is ignored with one startup warning). Caps AI-Planner horizon, clock-shrinking payback, and late shipyard/research/convoy/lender/furnace spending.
   - **`SPACEINVASION_OPERATOR_QUIET_HOURS_UTC`**: optional `"HH:MM-HH:MM"` UTC sleep window (e.g. `03:30-13:30`) used to seed `operator_quiet_hours_utc` on any database with no hand-set value (any value saved or cleared in Console Settings takes precedence on restarts; invalid text is ignored with one warning).
   - **`SPACEINVASION_ALERT_WEBHOOK_URL`**: one-way text phone/chat webhook URL (`ntfy.sh` auto-uses `ntfy`; add `SPACEINVASION_ALERT_WEBHOOK_FORMAT=json` for Chat/Slack).
3. **Start the stack**:

```bash
podman-compose up -d
```

   On startup, if the `SPACEINVASION_DB_NAME` database does not exist yet, `game_api` creates it automatically on the existing PostgreSQL server, runs Alembic migrations to `head`, and boots the fresh database directly with the **`autonomous`** strategy profile.

**Universe-Mismatch Safety Guard**: On the first live state snapshot, each database is stamped with its numeric `universe_id` (existing unstamped databases adopt the `universe_id` of their newest snapshot rows). If the browser is ever logged in to a different universe than the active database's stamp, the bridge immediately pauses automation with zero browser actions and zero game-data writes, and raises a persistent Operator Console alert naming the required `SPACEINVASION_DB_NAME`. Automation cannot resume via the UI until you update `.env` and restart against a matching database.

### What the bot does alone from minute 0 (`autonomous` profile)

A fresh database boots with `autonomy_profile="autonomous"` (`planner_mode="ai_planner"`, `opening_table_enabled=True`, `allow_colonize=True`, `allow_raids=True`, `allow_transport=True`, `allow_galaxy_scan=True`, `merchant_auto=True`, `allow_synth_nodes=True`):

1. **Tutorial & opening table (`P1`)**: Before planet-cap hand-off, `ai_planner` falls back cleanly to Heuristic mode with `opening_table_enabled=True`. It clears tutorial tasks and claims (`CLAIM_TUTORIAL`, unlocking early combat/spy steps without starving mines or research), guards projected net energy with Fusion plants (`b5`), enforces homeworld Pig iron / Blast furnace (`b2`) parity, and promotes the milestones in [backend/planner/opening/opening_table.json](../backend/planner/opening/opening_table.json) through `Rocket engine 8` (`r4 -> 8`), Weapons factory `b9 -> 4`, and Fleet base `b10 -> 4`.
2. **Colony ships & planet cap**: Once `r4 = 8` and `b9 = 4` unlock Colony ships (`s8`), the bot launches colonization waves, probes/grades uninhabited targets (`min_colony_fields = 300`), abandons undersized (`< 300`-field) rolls automatically, builds homeworld + colony baselines, and reads `planet_limit` from `internalUniverse` (`planet_limit_from_universe=True`).
3. **Opening marks & one-command progress check**:
   - **First Colony ship launch**: target **`<= 30 h`** (`opening_table.json` projects **`17.1 h`** at `11` planets and **`16.9 h`** at `14` planets on `20x` speedup, following `r4 = 8` around **`14.5 h`**).
   - **Planet cap reached**: target **`<= 60 h`** (`opening_table.json` projects **`54.6 h`** at `11` planets and **`52.8 h`** at `14` planets on `20x` speedup).
   - Compare the live universe against those four replay checkpoints (`t_r4_8_h`, `t_first_s8_launch_h`, `t_planet_cap_h`, `speq_per_h_96h`) at any time in one read-only command:

```bash
.venv/bin/python3 scripts/opening_progress.py --db-name spaceinvasion_u32
```

   *(Omit `--db-name` when `SPACEINVASION_DB_NAME` is already set in `.env` / environment; pass `--json` for structured output.)*
4. **Hand-off at cap (`AI-Planner`, Research Program, Starbase Program)**: Once owned normal planets reach the effective cap, `ai_planner_latched` sets sticky `True`, `opening_table_enabled` disengages automatically, and live horizon **AI-Planner** takes over alongside the sticky **Research Program** (`r6 -> 10` Warp engine, `r13 -> 10` Graviton tech, `r15 -> 2` Black hole research, `r14 -> 6` Teleportation) and **Imperial Starbase Program** (`starbase_program_enabled=True`: hub Weapons factory `b9 >= 13`, resource gathering, first `3x s16` squadron, and horizon sink orders).

### What to watch and when

- **First specialization click (`specialization_spend` dry run first)**: Before letting live clicks run — or when checking the first free point — inspect `internalSpecs` in dry-run mode first (safe default `dry_run=true`, zero page clicks):

```bash
curl -s -X POST http://127.0.0.1:8787/command -H 'Content-Type: application/json' -d '{"command":"specialization_status"}'
curl -s -X POST http://127.0.0.1:8787/command -H 'Content-Type: application/json' -d '{"command":"specialization_spend","dry_run":true}'
```

  Confirm the reported tier, `free_points`, and `candidates` match `SPACEINVASION_SPECIALIZATION`. Automatic reads/spends run at most once per Europe/Berlin day (`6 h` cooldown) plus once after tutorial completion or crossing `2M / 10M / 20M / 30M / 50M` points, and never click reset or paid/Urplasma controls; verify the first live spend in the Operator Console notifications and action log.
- **First anti-bot / login gate**: Click **Send test alert** on Settings right after startup to prove phone delivery before Gate 1 hits. When `captcha_gate` or `login_blocked` triggers, automation stops all browser calls cleanly: solve the challenge in noVNC (`http://127.0.0.1:7900`), click **Resume** in the Console, and confirm action recovery completes (`< 60 s` target).
- **Speed bonus status**: Watch `speed_bonus` on the Dashboard (`active_until` vs `points_left` / `points_goal`). Automation raises a Console alarm and sends an `"at risk"` webhook alert whenever `points_left > 0` with `< 8 h` remaining (repeating every `2 h`), alerts immediately if `"inactive"`, and appends the remaining speed-bonus deadline to any open gate notification so renewal points are not missed across long stops.

### What is NOT proven yet on a fresh account

- **Live specialization click**: `internalSpecs` parsing and `specialization_spend` (`dry_run=true` and `dry_run=false`) pass on fixture HTML and unit/runtime tests, but clicking a real live specialization button on BitMeUp has **not** been proven yet.
- **Tutorial texts of another universe**: Tutorial parsing ([backend/parsing/tutorial.py](../backend/parsing/tutorial.py)) and unlock rules are calibrated on English Universe 31 and `fake_game` fixtures; different copy, locale strings, or altered tutorial ordering on another universe are **not** proven live yet.
- **Opening table on a universe with another speed or planet limit**: [opening_table.json](../backend/planner/opening/opening_table.json) is calibrated strictly against Universe 31 (`benchmark_speedup = 20.0`) for `11`- and `14`-planet benchmarks (`fake_game` E2E + offline replay); a universe running at a different speedup factor, different starter bundle, or another planet cap is **not** proven yet (if unexpected behavior appears, disable `opening_table_enabled` in Settings so standard Heuristics take over).

---

## 4. Configuration & HTTP API

- **Strategy Settings**: Persisted in PostgreSQL `strategy_config_store` and editable live in the Web Operator Console. See the generated [Strategy Settings Reference](./settings-reference.md) for all 50 canonical fields, bounds, and defaults.
- **HTTP Endpoints**:
  - `GET /health` — Lightweight bridge health & DB status (lock-free).
  - `GET /bot_status` — Pause state, mode override, and `captcha_gate` alert status (lock-free).
  - `GET /ui-version` — Compiled UI bundle hash/version.
  - `GET /state` — Published empire state snapshot (lock-free).
  - `GET /dashboard` — Consolidated Operator Console payload (lock-free).
  - `POST /command` — Executes any of the declarative commands documented in the generated [API Command Reference](./api-commands.md).
  - **Urplasma Shop (`shop_inspect`)**: Operators may read the Urplasma shop HTML, title, balance shown, and upgrade metadata read-only via `shop_inspect`; nothing is ever bought, no shop controls are clicked, and no automated planner or executor path may call it.
  - **Free Shop Offers (`shop_claim_free`)**: Operators may dry-run (`dry_run=true` by default) or claim strictly verified free (`0` / `FREE`) items (`black_friday_gift`, `expansion_tier_1`) via visible Offers tab clicks (`shop_claim_free`), verifying zero price/currency, free/0 confirmation dialogs, and unchanged Urplasma balances before & after claiming.
  - **Daily Missions & Pioneer Path (`missions_inspect`)**: Operators may open `internalUniverse` via Navi menu, click the visible `Missions` tab once, wait up to 15 s for `#uni-quests`, and inspect redacted panel HTML/text alongside Events tab Pioneer Path metadata read-only via `missions_inspect`; by default zero mission cards, claim buttons, or external links are clicked (`open_card` optionally accepts only the whitelisted daily `"Debris Harvest"` card after zero-price verification, never the weekly bar or `"Urplasma Mission"`), and no automated planner or executor path may call it.
  - **Bonus Inventory (`inventory_inspect`)**: Operators may open `internalEconomy` via `F_Navi`, click only the `Bonus Inventory` tab (`button[data-targetid="setting-multi"]`) once, and inspect redacted `#setting-multi` stock (`multi production stock`, `alien bonus stock`) and `SI_TPL.ecoOverview` countdown timers read-only via `inventory_inspect`; no activation, conversion, buy, or upgrade control inside `#setting-multi` is ever clicked, and no automated planner, executor, or commander path may call it.
  - **Activate Bonus Inventory Item (`inventory_activate`)**: Operators may dry-run (`dry_run=true` by default) or click `activate` on one uniquely matched in-stock item (`Normal Multi Production`, `Event Multi Production`, `Alien Spice Gain`, `Alien Spice Cap`, or explicit `enableProd=`/`enableAlienBonus=`) inside `#setting-multi` (`inventory_activate`), refusing ambiguous matches, `max`/disabled rows, paid/Urplasma/shop controls, and non-inventory confirmations while preserving the same `finally:` cleanup, planet-switch verification, HTML redaction, and append-only telemetry/alert guarantees as `shop_claim_free`.
  - **Toplist Inspection (`toplist_read`)**: Operators may read `internalToplist` read-only via `GET` (`point_type` in `"1"` Total [default] / `"2"` Spaceship/Defence / `"3"` Building / `"4"` Research / `"6"` Spice, `place` in `0..100000` step `100` [default `0`], and `dry_run=true` by default — zero browser calls until explicitly set to `false`). Live calls enforce gate, login, pause, rate-limit, boot/gate probation, open hostile/fleet alert, and galaxy-scan guards before touching Chrome, cap views at `<= 4` via `PAGE_LEDGER`, persist rows to append-only `toplist_snapshots` under the page's actual `place`, and never modify daily `rank_watch` coverage or status.

### Economy Focus (`Starbases | Growth | Rank` switch)

The Operator Console Scanner HUD exposes the three-position **`economy_focus`** switch (`Starbases | Growth | Rank`, default `"starbases"`), also configurable via `update_config`. Switching positions derives plan and runtime behavior **without mutating** saved `payback_window_days`, `planner_valuation`, or `starbase_sink_enabled` (so switching back restores prior behavior identically) and triggers an immediate AI-Planner replan.

- **Config Optimizer rule (all modes):** In **every** position (`starbases`, `growth`, and `rank`), the Config Optimizer remains tuned to Imperial starbases and its goals remain the hard cap for every field-using building (`cap_buildings_to_co_targets=True`); economy focus changes **only the planners**.
- **`Starbases` (`economy_focus="starbases"`, default):** Uses saved `payback_window_days` (default `14 d`), keeps Blast furnaces ON under `furnace-duty`, keeps Hub lender Starbase-horizon and listed-sink withholding active, and runs the continuous `s16` sink.
- **`Growth` (`economy_focus="growth"`, Row 5b-`168h`):** Uses `economy_focus_growth_payback_days` (default `30 d`); Blast furnaces stay ON under `furnace-duty` untouched; `hub_lender` funds colony building steps ahead of `P2` Starbase orders (zero Starbase horizon or listed-sink withholding) and activates a single FIFO-1 Hub sink reserve only when a funded colony step has been loan-short for `>= economy_focus_loan_starvation_hours` (`168 h` default), releasing it immediately once funded; the Starbase sink stays ON for hourly leftovers. Emits informational non-action milestone bells at `90%` and `100%` build-out without auto-switching back.
- **`Rank` (`economy_focus="rank"` — kept OFF until the operator reviews [Plan Page 23](./ai-strategy-plan/23-three-positions.md) and chooses to enable it):**
  - **Planner ordering:** Plan-time `valuation_mode="points"` (`1:1:1:0` Pig/Metal/Kryptonite/Spice, smelting counted as `-1` PMK loss, payback cutoff OFF, still capped at Config Optimizer goals), sequencing compounding mines and accelerators ahead of `b2`/`b4` tail goals so the empire still finishes on the Starbase-optimal configuration.
  - **Blast furnaces:** Strictly demand-driven — ON only when a funded non-starbase step needs Metal inside its start horizon (local per-step check or empire donor pool) or when local Pig iron storage hits the overflow backstop (`>= 99%` ON / `< 95%` OFF after subtracting executable outgoing Hub convoys and loans); **never** ON for the Starbase sink (and skips `boost-prep` 100% furnace locks).
  - **Hub loans & leftover Starbase sink:** Runs `hub_lender` first and keeps the Starbase sink ON only for existing/raided Metal and surplus Kryptonite/Spice above Hub JIT/research, planned `P1` loans, and lender-horizon funded colony steps — and **pauses the sink while an active Merchant Assistant window is open**.
  - **Merchant rebalancing:** While a Merchant window is active, converts surplus Spice, surplus Metal, and excess Kryptonite (`1 K -> 2 P`) into Pig iron and Kryptonite in the active plan's remaining ratio (`2.16:1` fallback) inside all existing Merchant guards and escape fuel floors.
- See [Plan Page 21](./ai-strategy-plan/21-economy-focus.md) and the three-position forecast table in [Plan Page 23](./ai-strategy-plan/23-three-positions.md) for Pessimistic and Clean Endogenous forecasts and Starbase-vs-points costs.

### Notification Bell Rules (post-`notif-autoclose`)

All Operator Console notifications in `ui_notifications` are strictly append-only: rows are **soft-deleted** (`status="dismissed"`) with structured resolution metadata in `details.resolution` (`{who, why, when}`), never hard-deleted (`DELETE FROM` / `DROP TABLE` never used).

- **Automatic soft-delete:**
  - `action_aborted` rows auto-dismiss when the same `(action_kind, planet_coords)` executes cleanly afterwards.
  - Gate and login alerts (`captcha_gate`, `login_blocked`) auto-dismiss when the gate clears and automation resumes.
  - Escape and hostile alerts (including `escape_starbase_refused`) auto-dismiss only after post-action state confirms `docked_s16 == 0` and no active hostile/fleet alert or pending battle check remains (separating hostile escapes from `standing_save` alerts and protecting post-reload pre-boot alerts).
  - `furnace_duty_low` auto-dismisses only on positive observed recovery evidence (never on empty/boot snapshots or unknown bindings).
  - Informational rows (`severity="info"`) auto-dismiss after `24 h`; action-required categories never auto-expire.
- **Commands & Bell UI:** `notification_ack` accepts an optional `note` (and `who`) stored in `details.resolution`; `notifications_ack_all` accepts `scope` (`"unread"` default, `"read"`, or `"all"`) and preserves existing `details.resolution` when bulk-dismissing without a note. The Operator Console bell lists **active** rows only (`status="active"` default), while the **History** (`dismissed`) filter displays soft-deleted rows together with their stored `details.resolution`.

### Daily Ranking Read (`rank_watch`)

Alongside manual `toplist_read` inspections, the bridge runs an automatic daily ranking watch (`rank_watch`) once per UTC day (`point_type="1"` Total only):

- **Coverage & storage:** Reads page 1 (benchmark ranks `1, 10, 50, 100`) plus the page containing the next `10` ranks ahead of the account's own rank, persisting rows to `toplist_snapshots` and exposing the summary in `/dashboard` (`ranking.rank_watch`, including daily gain and pass-date estimates whenever observed span is `>= 6 h`, with per-rank fallback to the latest observed day if a page is missing).
- **Guards & retry caps:** Runs only on normal-priority ticks **outside `operator_quiet_hours_utc`**, boot/gate probation, pause/gate/login blocks, rate limits, and open hostile/fleet alerts. Daily coverage is tracked independently of manual `toplist_read` calls, with retries capped at **`3` attempts per UTC day** and a **`15`-minute (`900 s`) cooldown** across restarts.

Quick read-only checks:

```bash
curl -s http://127.0.0.1:8787/health
curl -s -X POST http://127.0.0.1:8787/command -H 'Content-Type: application/json' -d '{"command":"plan"}'
curl -s -X POST http://127.0.0.1:8787/command -H 'Content-Type: application/json' -d '{"command":"db_verify"}'
```

---

## 5. Database Backups & Alembic Migrations

- **Manual `pg_dump` backup** (substitute your `SPACEINVASION_DB_NAME` for `spaceinvasion` when backing up another universe):

```bash
podman exec spaceinvasion_postgres pg_dump -U spaceinvasion -Fc "${SPACEINVASION_DB_NAME:-spaceinvasion}" > data/backups/manual_$(date -u +%Y%m%dT%H%M%SZ).dump
```

- **Programmatic Alembic upgrades** (`backend.db.migrations.upgrade_database`) require a `backup_fn` callback (creating a pre-upgrade `pg_dump` snapshot) and append SHA-256 checksums + timings to `schema_migration_events`.
- **Query performance inspection** (honors `SPACEINVASION_DB_NAME` or `--db-name`):

```bash
.venv/bin/python3 scripts/enable_pg_stats.py --report --limit 40
```

---

## Second account

Run a second isolated instance (separate Chrome/noVNC container, PostgreSQL database, compose project, port set, and data directory) alongside your default `RETRO` stack without restarting or disturbing default `spaceinvasion_*` containers.

### Day-0 checklist

1. Copy the secret-free template `.env.instance.example` to git-ignored `.env.si2` and set unique instance values:
   - `SPACEINVASION_INSTANCE=si2`, `SPACEINVASION_ENV_FILE=.env.si2`, `SPACEINVASION_DATA_DIR=./data/si2`, `SPACEINVASION_ACCOUNT=si2`
   - Disjoint ports: `SPACEINVASION_PG_PORT=5434`, `SPACEINVASION_NOVNC_PORT=7901`, `SPACEINVASION_API_PORT=8788`, `SPACEINVASION_FRONTEND_PORT=5174`
   - Isolated database: `SPACEINVASION_PG_DB=spaceinvasion_si2` and `SPACEINVASION_DB_NAME=spaceinvasion_si2`
   - Credentials & target universe: `SPACEINVASION_EMAIL`, `SPACEINVASION_PASSWORD`, `SPACEINVASION_UNIVERSE` (and optional `SPACEINVASION_UNIVERSE_ID`).
   - Fresh-DB guard note: whenever `SPACEINVASION_UNIVERSE_ID`, numeric `SPACEINVASION_UNIVERSE`, a `_u<N>` database suffix, portal `UniverseOption`, or `scripts/instances.json` identifies the expected universe, starting against the wrong browser universe refuses automation and stops before stamping the fresh database.
   - Specialization auto-click note: leave `SPACEINVASION_SPECIALIZATION` blank on Day-0 if choosing in-game manually, or set it (`miner`, `fleeter`, `researcher`) once ready.
   - Webhook alert titles automatically carry `[<instance> · <universe>]` when `SPACEINVASION_INSTANCE` is set; default `RETRO` titles stay unchanged.
2. Register both instances in git-ignored `scripts/instances.json` (`./scripts:/app/scripts:z` is mounted in already-running `spaceinvasion_api`, so the live Console **Universe Switch** header selector updates without recreating containers):

```bash
.venv/bin/python3 scripts/register_instance.py --from-env-file .env --from-env-file .env.si2
```

3. Start **only** the second compose project (do **not** pass `--force-recreate` against the default project):

```bash
podman-compose -p si2 --env-file .env.si2 up -d
```

4. Complete BitMeUp sign-in once in browser #2 (`http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale`), enter your target universe, open `http://127.0.0.1:8788` (or `:5174`), and monitor your primary `RETRO` stack (`:7900` / `:8787`) for **10 minutes** to confirm both sessions stay signed in cleanly side by side.
5. **Back-out / rollback**: stop and remove only the second stack (`./data/si2` and `RETRO` remain untouched):

```bash
podman-compose -p si2 --env-file .env.si2 down
.venv/bin/python3 scripts/register_instance.py --remove si2
```

### Per-instance commands (`si2` example)

```bash
curl -s http://127.0.0.1:8788/health
curl -s http://127.0.0.1:8788/bot_status
podman-compose -p si2 --env-file .env.si2 logs -f game_api commander
podman exec si2_postgres env PGOPTIONS="-c default_transaction_read_only=on" psql -U spaceinvasion -d spaceinvasion_si2
podman-compose -p si2 --env-file .env.si2 down
```

### Shared code & measured host footprint

- **Shared `./backend` hot-reload**: every instance bind-mounts `./backend:/app/backend:z` and `./bin:/app/bin:z` with `--reload`. Any backend edit reloads all running instances simultaneously; run any new Alembic migrations against each instance's PostgreSQL database independently.
- **Measured per-instance load (`podman stats --no-stream`)**: one 5-container stack consumes **~3.06 GB RAM** and **~1.57 vCPU** total (`browser`: ~1.61 GB / 88.2%, `game_api`: ~846 MB / 52.5%, `postgres`: ~327 MB / 2.6%, `frontend`: ~157 MB / 2.2%, `commander`: ~119 MB / 12.2%), well within this host's `195 GiB` available RAM (`236 GiB` total).

---

## 6. Quality Gates & Verification

```bash
# Static quality gates (ruff format + lint + mypy + AST standards)
.venv/bin/python3 scripts/check.py --lint-only

# Regenerate / verify docs/api-commands.md and docs/settings-reference.md
.venv/bin/python3 scripts/generate_docs.py --check
.venv/bin/python3 scripts/generate_docs.py --write

# Frontend TypeScript build & Vitest unit suite
npm --prefix frontend run build
npm --prefix frontend test

# Python tests (hermetic, never touching live ports 8787/5433/9222/7900/5173)
# Parallel full suite (recommended; point --out outside the repo)
.venv/bin/python3 scripts/test_parallel.py --shards 6 --out /tmp/si_parallel_gate
# Sequential fallback / targeted suites
.venv/bin/pytest -v tests/invariants/ tests/unit/
.venv/bin/pytest -v tests/e2e/
```
