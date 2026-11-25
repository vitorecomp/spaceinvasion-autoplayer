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

Each SpaceInvasion universe gets its own PostgreSQL database inside the shared `postgres` container so planet snapshots, galaxy intel, raid ledgers, and strategy configs never mix across universes:

1. **Join by hand in noVNC**: Open `http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale`, log in to the BitMeUp portal, join the new universe manually, and enter the game shell so Chrome is sitting in that universe.
2. **Set two lines in `.env`** (plus optional specialization order):

```env
SPACEINVASION_UNIVERSE=SIRIUS
SPACEINVASION_DB_NAME=spaceinvasion_u32
# Optional: ordered specialization paths from {miner, fleeter, researcher, alien}
# SPACEINVASION_SPECIALIZATION=fleeter,miner
```

   (Leave `SPACEINVASION_DB_NAME` unset to use the default `spaceinvasion` database. Leave `SPACEINVASION_SPECIALIZATION` unset or empty to keep automatic specialization spending disabled; when set to an ordered comma-separated list such as `fleeter` or `fleeter,miner`, the bot reads `internalSpecs` at most once per Europe/Berlin day plus once after tutorial completion or crossing `2M / 10M / 20M / 30M / 50M` points, and spends free specialization points in that order without ever clicking a reset or paid/Urplasma control. Unknown path names disable the feature and log a startup warning + Console notice.)
3. **Restart the stack**:

```bash
podman-compose up -d
```

   On startup, if the database named by `SPACEINVASION_DB_NAME` does not exist yet, `game_api` creates it automatically on the existing PostgreSQL server, runs Alembic migrations to `head`, and boots the fresh database with the `autonomous` strategy profile.

**Universe-Mismatch Safety Guard**: On the first live state snapshot, each database is stamped with its numeric `universe_id` (existing unstamped databases adopt the `universe_id` of their newest snapshot rows). If the browser is ever logged in to a different universe than the active database's stamp, the bridge immediately pauses automation with zero browser actions and zero game-data writes, and raises a persistent Operator Console alert naming the required `SPACEINVASION_DB_NAME`. Automation cannot resume via the UI until you update `.env` and restart against a matching database.

---

## 4. Configuration & HTTP API

- **Strategy Settings**: Persisted in PostgreSQL `strategy_config_store` and editable live in the Web Operator Console. See the generated [Strategy Settings Reference](./settings-reference.md) for all 50 canonical fields, bounds, and defaults.
- **HTTP Endpoints**:
  - `GET /health` — Lightweight bridge health & DB status (lock-free).
  - `GET /bot_status` — Pause state, mode override, and `captcha_gate` alert status (lock-free).
  - `GET /ui-version` — Compiled UI bundle hash/version.
  - `GET /state` — Published empire state snapshot (lock-free).
  - `GET /dashboard` — Consolidated Operator Console payload (lock-free).
  - `POST /command` — Executes any of the 60 declarative commands documented in the generated [API Command Reference](./api-commands.md).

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
.venv/bin/pytest -v tests/invariants/ tests/unit/
.venv/bin/pytest -v tests/e2e/
```
