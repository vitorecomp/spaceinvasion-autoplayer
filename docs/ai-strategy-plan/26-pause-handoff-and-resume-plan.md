# Pause handoff, non-git backup, and resume plan (`2026-12-06`)

**Pause handoff & resume runbook (`2026-12-06 05:06 UTC` / `02:06` local `UTC-3`, docs only).** Captures the live Universe 31 (RETRO) empire state, all code landed since [page 25](25-raid-colonies-and-optimizer-impact.md), the prioritized resume backlog, and the `./backup` (`scripts/backup.py`) + restore/resume checklist so the project can be restarted cleanly after days, weeks, or on a new host.

- **Repo baseline at pause:** `main @ 777e0d750` (`sprint/15` pushed atomically with 11 merges `b68`–`b77`, `2,954 / 2,954` hermetic tests PASS). Both `b78` (`feat/backup-script-non-git-state`: `./backup` + `scripts/backup.py`) and `b79` (this handoff doc) land on `sprint/16`.
- **Runtime state at pause:** All 5 Podman containers (`postgres`, `browser`, `game_api`, `commander`, `frontend`) were cleanly stopped after quiesced `pg_dump` snapshots, and all background watchers/timers were cancelled.

> [!IMPORTANT]
> **Extended pause safety (in-game):** While all 5 containers are stopped, automated `P0` escape flights, standing-save refreshes, and captcha alerts are **offline**. If staying away for days or weeks, log into BitMeUp directly in a browser to check **Vacation Mode** (or verify your Starbase standing-save landing window and the `05:370:08` test `[RK]` settling around `2026-12-06 ~15:10 UTC` / `~12:10` local).

---

## 1. Live empire snapshot at pause (Universe 31 RETRO)

Snapshot captured just before shutdown on `2026-12-06 05:06 UTC` (`02:06` local `UTC-3`):

| Area | Live state at pause | Notes |
|---|---|---|
| **Account & rank** | Rank `#308`, `4,334,466` server points (`+569,513` in last 24h) | `AZ 10` (`~665k` pts to `AZ 11` at `5.0M`), `×20` Speed Bonus |
| **Normal planets** | `14 / 14` (`02:378:04..02:382:04`, Hub `#PP` = `02:380:12`) | RETRO `internalUniverse` cap: `planet_limit = 14`, `shop_extra = 3` (`17` max via Urplasma Shop; strictly manual — bot never spends Urplasma) |
| **Imperial Starbases (`s16`)** | **`479` owned** (`+86` net on 5 Dec), `35` queued (`3.73h`) | `0` lost, `0.0s` max P0 escape lock wait; `2 / 2` standing saves active when the `16:13` local `si-captcha-gate` paused automation |
| **Growth strategy & config** | `economy_focus = "growth"`, `planner_mode = "ai_planner"` | `growth steps = 177 / 474` (`37.3%`), `full_events_mode = False`, `research_urplasma_lab_share = 0.30`, `research_max_idle_minutes = 1440.0` (24h fallback before `Urplasma-extraction`) |
| **Research** | `Urplasma-extraction` `#2` active | Finishes `2026-12-07 ~10:04 UTC` (`~07:04` local); `1` run completed (`10` Urplasma earned, `0` current balance) |
| **Gold & Christmas holdings** | **`175` Gold** + **`G:2,213 / B:1,252 / Y:610 / R:251`** gifts | Strictly held for research time reduction (`b70`) while auto-renewing 24h buffs; Advent Door 5 opened |
| **Fleeter Tier 3 (`[RK]`)** | `3` `[RK]` slots unlocked (`0` settled, `1` in flight) | **Phase-0 test `[RK]` in flight:** `1× s8` + `2,000` starter Spice dispatched `2026-12-05 18:20 UTC` from `02:380:08` -> live-verified empty `05:370:08` (ETA `20h 50m`, settles `2026-12-06 ~15:10 UTC` / `~12:10` local); `1× s8` still docked on Hub `#PP` |

---

## 2. Everything shipped since page 25 (`2026-12-02` to `2026-12-05`, `sprint/12`–`sprint/15`)

Between [page 25](25-raid-colonies-and-optimizer-impact.md) (`1f23e6d27`, `2026-12-02`) and pause baseline `main @ 777e0d750` (`2026-12-05`), `sprint/12` through `sprint/15` landed the following capabilities:

| Package(s) | Main merge(s) | What shipped & measured effect |
|---|---|---|
| **Selenium / CDP speedup** (`b50`–`b61`) | `7b4da0a35`..`ff48da37c` | Lifted throughput from **`57.7 -> 190.2` actions/h**: added `socat ,nodelay` CDP proxy, fast navigation & trusted clicks on galaxy/fleet pages, lazy galaxy diagnostics + `sid` redaction, cutting `internalGalaxy` latency by **`-89%`**. |
| **Christmas Event-Planet Santa Flights** (`b42`, `b43`, `b47`, `b73`) | `e1a841d5d`, `0e3b0398a`, `6df61db6a`, `d3be271bd` | End-to-end Event-Planet Santa-Flight planner/DOM reader + cluster targeting, home-sweep guard, plus `b73` `EVENT_FLIGHT` P2 slot tiering (eliminating slot double-booking) and stale 2D colony HTML fix. |
| **Shop & Event automation** (`b62`, `b66`, `b68`, `b70`) | `ae1d5465a`, `6db5e7aaf`, `3aac334d1`, `d4d99be7c` | Events progress UI, Gold Market pack-reveal trigger, bought-offer counts (`b68`), and `b70` strict hold of **Gold** and **Christmas gifts** for research time reduction while keeping 24h buffs auto-renewed. |
| **Login & portal resilience** (`b64`, `b69`, `b71`) | `4d49d2c5a`, `8e1bc41fb`, `0754a033b` | Portal Play-button universe entry (`b64`), stuck-loading page refresh recovery (`b69`), and `StaleElementReferenceException` transition guard during BitMeUp login (`b71`). |
| **4-tab RNK (`Ranking Evolution`) & 52-week forecast** (`b72a`, `b72b`) | `4cbc1f3d3`, `d357d2a60` | Daily PostgreSQL rank history + 52-week Speed-Bonus-aware empire progression forecast backend (`b72a`) and 4-tab `RankingView` UI with interactive 42–52w SVG trajectory and Day/Week/Month seeking (`b72b`, `20.0/20` Impeccable audit). |
| **Colony `s3` surplus rebalance** (`b74`) | `07d129376` | Rebalances idle colony Transmitters (`s3`) to capped colonies, Hub `#PP`, and waiting convoys — unblocking **`285.4M`** of stranded colony Metal and two halted Blast Furnaces. |
| **Phase 1 `[RK]` readiness + Fleeter T1–T4 math** (`b75`) | `2cdd023a7` | Automatic `G4..G8` sweep expansion, `[RK]` `s10` probe stationing & safety guards (including zero-Spice escape protection), and Fleeter T1–T4 engine/inactive-speed/fuel calculations. |
| **Phase 2 Config Optimizer external raid loot & `[RK]` targets** (`b76`) | `353fd770d` | Models trailing/external raid loot (`include_trailing_raid_loot`) inside Config Optimizer (`spice -> metal` bottleneck transition) and emits legal `[RK]` `b7`/`b10` staging targets. |
| **Concentrated one-colony-at-a-time build pooling** (`b77`) | `777e0d750` | Hub `#PP` Plan-order lending during wait steps, idle-before-busy colony priority, multi-donor 4–6 wave convergence, and `Pass1ResourceFlow` anti-ping-pong protection. |
| **Non-git backup & pause handoff** (`b78`, `b79`) | `sprint/16` | Executable `./backup` (`scripts/backup.py`) archiving all non-git state + PostgreSQL dumps outside Git, plus this handoff and resume plan. |

---

## 3. Prioritized next plans & open workstreams (ready upon resume)

Work items ordered by priority once the stack is back online:

1. **Phase-0 `[RK]` Measurement (`05:370:08`):**
   - Inspect the settled test raid colony at `05:370:08` and resolve all 4 server unknowns documented in [page 25](25-raid-colonies-and-optimizer-impact.md):
     1. Exact `fields_max` on an `[RK]` planet.
     2. Storage cap & overflow behaviour with `b11..b14` warehouses forbidden.
     3. `[RK]` lifetime, expiry rules, and abandon cooldown.
     4. Power & building viability for `b7` / `b10` / orbital `s9` Solar cells + `b18` Teleporter (`b17 L2 + b18 L1`).
   - Confirm `b75` automatically kicks off `G4..G6` galaxy sweeps and stations `s10` Spy probes on `05:370:08`.
2. **3-`[RK]` Deployment + Config Optimizer Phase-2 Re-run (target ahead of `18–24 Dec` Spacia-Raid Week):**
   - Once fresh `G4..G8` galaxy scans replace stale history, deploy `[RK]` `#2` and `#3` on the highest-density Spacia/inactive clusters (expected **`(G5, G6, G7)`** or **`(G4, G5, G7)`** per [page 25](25-raid-colonies-and-optimizer-impact.md) §2.3).
   - Build `b7` and `b10` up to the caps validated in Phase 0 (`b10 L10..L12` target band).
   - Once sustained raid loot crosses `~+150–200M SpEq/d` (`spice -> metal` bottleneck flip), re-run Config Optimizer with `include_trailing_raid_loot=True` (`b76`) and review updated mine/furnace/`[RK]` targets.
3. **Verify 24h live impact of `b74` + `b77`:**
   - After 24 hours of resumed live operation, run:
     ```bash
     .venv/bin/python3 scripts/mission_scoreboard.py --days 3
     ```
   - Confirm: builder wait share drops below `49%`, Blast furnace non-exempt duty recovers to `>= 95%`, and Hub `#PP` / multi-donor Pig-iron loans converge cleanly with zero transport ping-pong.
4. **`/dashboard` Payload Diet (`b80` candidate):**
   - Shrink the `5.04 MB` `/dashboard` JSON response — currently dominated by `state.raid_targets` (`1.64 MB`) and `state.raid_stats` (`804 KB`) — which causes `27–33s` slow GET latencies on the Console.
5. **Synth Over-Budget Audit (`points: 11, used: 14, over_budget: 3, energy: 4.5M`):**
   - Audit why three Synth nodes (`132`, `133`, `134`) went inactive after an Assistant pack expired, and decide whether `synth_upgrade` / auto-rebalance logic should automatically spend the accumulated `4.5M` Synth energy.
6. **Boost Day (`×5` 24h Multi-Production) & optional `15–17` Urplasma Shop planets:**
   - Keep [page 18](18-boost-day-5x-multi-production-plan.md) ready for the `×5` `1 D 00:00:00` Multi-Production item (`enableProd=195721`) and its one-minute `internalEconomy` stacking check.
   - RETRO allows `shop_extra = 3` extra normal planets (`14 -> 17`) via the Urplasma Shop; keep this strictly a manual operator purchase decision (the bot never spends Urplasma).
7. **Deferred / still open:**
   - New-account cold-start live rehearsal ([page 19](19-new-account-readiness.md)).
   - Night-hours automation policy decision ([page 24](24-night-hours-decision.md)).
   - Merchant Assistant activation window (`internalTrade` inactive since `2026-11-24`).

---

## 4. Backup, restore & resume runbook

### 4.1 Non-git backup script (`./backup` / `scripts/backup.py`)

Landed in `b78` (`feat/backup-script-non-git-state`), the root executable wrapper `./backup` invokes `.venv/bin/python3 scripts/backup.py "$@"` (falling back to `python3`) to create a single self-contained, restorable `.tar.gz` archive of **everything not tracked in Git**.

- **Default output location & security:**
  - Writes **outside the repository** by default to `~/spaceinvasion-backups/spaceinvasion-backup-YYYYMMDD-HHMMSS.tar.gz`.
  - Enforces `umask 0077`, `chmod 0700` on the output directory, and `chmod 0600` on the archive.
  - **Never reads or prints** `.env` or secret values to stdout, stderr, or logs.

- **Common invocations:**
  ```bash
  # Preview everything that will be archived (creates no archive)
  ./backup --dry-run

  # Create a verified backup in ~/spaceinvasion-backups/
  ./backup --verify

  # Offline backup after stopping containers, bundling pre-captured pg_dump files
  ./backup --verify --extra-pg-dump-dir /path/to/quiesced_pg_dumps

  # Custom output path or lightweight backup without the Chrome profile
  ./backup --verify --out /secure/path/si-backup.tar.gz
  ./backup --verify --no-browser-profile
  ```

- **CLI flags:** `--dry-run`, `--verify` (reads back `.tar.gz` and checks `meta/MANIFEST.json`, `meta/RESTORE.md`, and member readability), `--out <file>`, `--out-dir <dir>`, `--extra-pg-dump-dir <dir>`, `--include-extra <path>` (repeatable, stored under `extra/`), `--no-browser-profile`, `--no-pg-dump`, `--container-name <name>` (default `${SPACEINVASION_INSTANCE:-spaceinvasion}_postgres`).

- **What is included vs excluded:**

| Included in `.tar.gz` | Excluded (regenerable caches & sockets) |
|---|---|
| All untracked & gitignored non-cache workspace paths discovered via `git status --porcelain=v1 --ignored=matching -z` plus explicit checks: `.env`, `.env.*`, `config.yaml`, `data/` (including rootless-Podman subuid `data/postgres/` archived via `podman unshare`), `.sessions/`, `.browser_profile/` / `data/browser_profile/`, `logs/`, `state/`, `scripts/instances.json`, `notebooks/metadata/`, `.agents/`. | `.git/`, `.venv/`, `venv/`, `env/`, `frontend/node_modules/`, `frontend/dist/`, `frontend/.vite/`, `backend/ui/app.js`, `backend/ui/styles.css`, `backend/ui/index.html`, `__pycache__/`, `*.pyc`, `*.pyo`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `.coverage`, `htmlcov/`, `build/`, `dist/`, `*.egg-info/`, `.ipynb_checkpoints/`, `backups/`. |
| **PostgreSQL logical dumps (`pg_dumps/`):** `globals.sql` + `pg_dump -Fc` `.dump` per connectable non-template DB (validated with `pg_restore --list`) when the postgres container is running, or copied from `--extra-pg-dump-dir` (`pg_dump_mode="extra_dir"`). | UNIX sockets & FIFOs (e.g., Chrome `SingletonSocket`), skipped cleanly so `tar` never aborts. |
| **Git & restore metadata (`meta/`):** `meta/MANIFEST.json` (`created_utc`, `git_head`, `git_branch`, `git_dirty`, `pg_dump_mode`, `used_podman_unshare`, inventory & warnings), `meta/git_status.txt`, `meta/git_diff.patch` (uncommitted tracked edits), and `meta/RESTORE.md`. | — |

### 4.2 Restoring on the same or a new host

Detailed commands are bundled inside every archive at `meta/RESTORE.md`. At a high level:

1. Clone the repo and check out the recorded `git_head` from `meta/MANIFEST.json` (and inspect `meta/git_diff.patch` if `git_dirty` was `true`).
2. Extract non-database workspace files into the repo root and lock down secret permissions (`chmod 600 .env`).
3. Restore PostgreSQL:
   - **Same host / same PostgreSQL 16 major version (cold files):** restore `data/postgres/` via `podman unshare` so rootless subuid ownership is preserved cleanly.
   - **New host / portable logical restore (recommended across machines):** start only the `postgres` container (`podman-compose up -d postgres`), apply `pg_dumps/globals.sql`, and run `pg_restore` against each `.dump` file in `pg_dumps/`.
4. Rebuild local dev venv (`python3 -m venv .venv && .venv/bin/pip install ...`) only if running host scripts/tests; Podman containers build their own images.

### 4.3 Step-by-step resume checklist

1. **Restore non-git state (if moving hosts):** follow §4.2 and `meta/RESTORE.md` from your latest verified `~/spaceinvasion-backups/spaceinvasion-backup-*.tar.gz`.
2. **Pre-flight in-game check (after multi-day/week pauses):** verify BitMeUp Vacation Mode status and fleet/starbase safety before letting automation send orders.
3. **Start the 5-container stack:**
   ```bash
   podman-compose up -d --build
   ```
4. **Verify health & fast CDP proxy (`socat ,nodelay`):**
   - Confirm all 5 containers (`postgres`, `browser`, `game_api`, `commander`, `frontend`) are `Up`.
   - Check bridge health: `curl -sf http://127.0.0.1:8787/health` returns HTTP `200`.
   - Confirm the `browser` container's `socat` CDP forwarder is running with `,nodelay` (no timeout/stall on first browser action).
5. **Clear login / 2FA / anti-bot gate manually:**
   - Open noVNC at `http://127.0.0.1:7900` and complete BitMeUp login, 2FA, or any active `si-captcha-gate` directly in Chrome (never bypass anti-bot gates).
6. **Resume automation from the Operator Console:**
   - Open `http://127.0.0.1:5173`, inspect the snapshot (`economy_focus = "growth"`, `479+` Starbases, `2/2` standing saves, Gold/Christmas gift holdings), and click **Resume**.
7. **Inspect `05:370:08` (`[RK]` Phase 0) & confirm `b75` automation:**
   - Check the settled Phase-0 raid colony at `05:370:08`, record the 4 server unknowns (§3 item 1), and confirm `G4..G6` sweeps + `s10` probe stationing are running.
8. **Re-arm monitoring & 24h scoreboard check:**
   - Re-enable any operator notifications/daily reports, and after 24 hours of live runtime run `.venv/bin/python3 scripts/mission_scoreboard.py --days 3` to verify `b74` + `b77` live impact (§3 item 3).
