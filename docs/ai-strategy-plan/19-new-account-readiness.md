# New-account readiness across universes and speed-ups

**Status: readiness audit and implementation plan (`2026-11-29` UTC; docs only, no bot behaviour code yet).** Grounded against `main` (`9d67455d7`, which includes `a9b60f7ea` multi-instance support), the live measurement chain (`e72820a1e`), and `swarm/open-price` (`6b4e1ffe7`). Companion to [page 13](13-throughput-slots-and-a-new-universe.md) (autonomous profile and per-universe databases) and [page 16](16-understand-the-game-by-31-december.md). Every capability or file state below is marked **`LANDED (<hash>)`**, **`BUILT, NOT LANDED`** (on the `e72820a1e` measurement/landing pipeline), or **`OPEN`**.

## In short

- **Goal:** Run a brand-new `1`-planet, `0`-ship account in any universe and speed tier (`1×`, `5×`, `20×`, `11` or `14+` planets, non-400 systems) side-by-side with Universe `31` (`RETRO`), advancing autonomously from Homeworld #1 through first colony, planet cap, research/starbase programs, and first Imperial starbases (`s16`) with zero operator interventions outside Day-0 account onboarding and anti-bot gates.
- **Root blockers exposed by audit:** (1) `AUTONOMOUS_PROFILE_VALUES` sets `opening_table_enabled=True` (`20×` U31 milestones) regardless of `speedup_factor`, delaying Colony #1 on `1×`/`5×` by weeks; (2) `program_gate_planet_limit` uses `min(cfg.max_planets, eff_limit)` which latches at `11` on `14`-planet universes; (3) once Colony #1 lands, `AUTONOMOUS_SHIPYARD_TARGETS` pulls `r5=8, r6=4, r8=4, r9=5` and `b9=8` combat ship prerequisites before expansion; (4) `20.0 / speedup` scaling, `fallback=20`, cold `150,000` night `view_price` priors, hardcoded `23:00-06:00` night windows, and `transmitter_hold_deadline_utc="2026-12-06T22:59Z"` encode U31 assumptions; and (5) `second-instance` (`LANDED a9b60f7ea`) left open container/backup paths in `postgres_ctl.py`, missing `env_file` on `commander`, incomplete uniqueness checks in `register_instance.py`, and hardcoded `:9222`/`:7900`/`:8787`/`U31` fallbacks.
- **Locked build order (`#1407`):**
  1. **This document (`docs`-only commit on `main`).**
  2. **`second-instance` open gaps -> `@menu-dump`** (parallel build on `e72820a1e`'s successor tip; validated with `podman-compose config -q` and a two-instance isolation test, touching zero live containers).
  3. **Hermetic multi-day smoke test first (`tests/e2e/test_cold_start_multi_day_e2e.py` + `FakeSpaceInvasionServer` tick hooks):** `20×` Colony -> Starbase (`<= 10 d`) plus `7`-day `1×` companion (`< ~120 s` wall-clock target or marker-split long run). Everything this test exposes red drives the code fixes.
  4. **Cold-start and scaling fixes** driven by step 3 (`opening_table` speed gate, planet-limit latch fix, `new_account` profile with unlock-keyed `14 -> 30` payback rule, empty `transmitter_hold_deadline_utc` default, scaled cold priors, persisted `universe_max_systems`, and `operator_quiet_hours_utc`-driven night windows).

---

## Section 0 — What the operator must do by hand on Day 0

Automation strictly refuses to bypass signup, CAPTCHA/Turnstile, 2FA, or first universe entry (`--allow-join` is never passed by `bin/game_api.py`, enforced at `backend/session/_browser_portal.py:178-182`). Before the Day-1 autonomous loop can run, the operator performs these manual steps once:

1. **Prepare isolated `.env.<inst>` and instance registry (`docs/manual.md`, `.env.instance.example`):**
   - Copy `.env.instance.example` to `.env.<inst>` (for example `.env.si2`) with unique `SPACEINVASION_INSTANCE`, `SPACEINVASION_DATA_DIR`, `SPACEINVASION_DB_NAME`, target `SPACEINVASION_UNIVERSE`, disjoint host ports (`PG_PORT`, `NOVNC_PORT`, `API_PORT`, `FRONTEND_PORT`), separate credentials, and a **separate** `SPACEINVASION_ALERT_WEBHOOK_URL` (`ntfy` topic) or blank.
   - Register both instances with `scripts/register_instance.py --from-env-file .env --from-env-file .env.<inst>` before booting `podman-compose --env-file .env.<inst> -p <inst> up -d --build`. *(Open multi-instance gaps still tracked until `@menu-dump` lands are listed in Section 4.)*
2. **Choose and set `SPACEINVASION_SPECIALIZATION` in `.env.<inst>` (`OPEN` UI move):**
   - `SPACEINVASION_SPECIALIZATION` (`backend/core/specialization.py:13,118-153`) is **`.env`-only** (cannot be configured from the web console).
   - If blank, specialization auto-spending stays safely disabled (`enabled=False`) without pausing; points arrive at `2M`, `10M`, `20M`, `30M`, and `50M` points, and changing it later requires editing `.env.<inst>` and restarting `game_api`. Decide the path order (for example `miner,researcher,fleeter` or desired Day-1 path) in `.env.<inst>` before booting or before crossing `2M`.
3. **Interactive signup & 2FA in noVNC:**
   - Open the new instance's noVNC browser (for example `:7901` when `SPACEINVASION_NOVNC_PORT=7901`), create/log into the BitMeUp account, complete any email/Turnstile checks, and set up/complete **2FA**.
4. **Click `[JOIN]` on the target universe & clear first-login popups:**
   - In the BitMeUp portal inside noVNC, click **`[JOIN]`** on the intended universe (spawning Homeworld #1), dismiss initial welcome overlays until Chrome sits cleanly inside `internalHome`, then click **Solved / Resume Bot** in the instance console (`login_blocked` clears and `db_universe_stamp` binds the new PostgreSQL database to that universe's `universe_id`).
5. **Confirm Day-1 config until Section 3 (`new_account`) lands:**
   - Set `operator_quiet_hours_utc` explicitly (for example `"03:00-11:00"` for `UTC-3`) so night checks do not silently default to `"00:00-08:00"` UTC.
   - Until Section 3's fixes land, verify `max_planets`, `opening_table_enabled` (`False` on `< 20×`), `transmitter_hold_deadline_utc` (`""`), `shipyard_targets`, and `recycle_hit_price_enabled` match the new universe.

---

## Section 1 — Account- and universe-specific constants & assumptions (`backend/` & `bin/`)

| Category | `File:line` & current behaviour / status | Breakage on Day 1 / other universe | Target fix |
|---|---|---|---|
| **Reference coordinates** | `backend/combat/sweep_value.py:26-27`: `SWEEP_REFERENCE_ORIGIN="02:380:06"`, `SWEEP_REFERENCE_TARGET="02:365:06"` (15-sys ref RT at `:193`, `LANDED main`); `backend/combat/simulator.py:333`, `backend/runtime/api/handlers/_planners_helpers.py:228` (`"01:001:01"`, `LANDED main`). *(Note: live hub/scanner do **not** hardcode `12476` or Gal `2`: `hub_drain.py` & `_scanner_modes.py` discover dynamically.)* | Low-impact fallback when no galaxies are loaded or sweep fallback runs before home coordinates exist | **Runtime-discovered:** compute `rt_ref_s` over a `15`-system step in the empire's own `home_galaxy` |
| **`20×` U31 opening table** | `backend/core/settings/profiles.py:76` sets `opening_table_enabled=True` on fresh DBs (`LANDED main`); `backend/planner/opening/{opening_table.json,problem.py,search.py,u31_trace.py}` (`benchmark_speedup=20.0`, `02:380:12`, U31 `2.38-96h` policy `b7=6, b8=4, b10=4`, `3` `b9=4` yards, `LANDED main`); `backend/planner/heuristics/_opening.py:57-80,306-395` ignores `state.speedup_factor` | **Severe on `1×`/`5×`:** promotes `20×`-calibrated U31 milestones (`b1..3=12, b7=6, b8=4, b10=4`) to `P1`, delaying Colony #1 by weeks | **Runtime-discovered / profile:** gate `_should_skip_opening` (`_opening.py:57`) on `state.speedup_factor >= 20`, and keep `opening_table_enabled=False` in `new_account` unless `>= 20×` |
| **Planet cap & program latch** | `backend/core/config.py:204` (`max_planets=11`, `LANDED main`); `backend/core/planet_limit.py:17,130-140` (`program_gate_planet_limit = min(setting_max, eff_limit)`, `LANDED main`) | **Severe on `> 11p` servers:** even with `planet_limit_from_universe=True` reading `14`, `min(11, 14) = 11` prematurely latches `research_program` & `starbase_program` at `11` while AI gate waits for `14` | **Runtime-discovered:** trust `eff_limit` directly whenever `planet_limit_from_universe=True` (use `cfg.max_planets` only when universe limit is disabled/unknown) |
| **Galaxy size (`400`, `14`)** | `backend/core/coords.py:158-159,228` (`400`, `max_galaxy=14`), `backend/runtime/bridge/_intel_sectors.py:32-37` (`max_galaxies` fallback `14`), `backend/planner/heuristics/_fleet_scan_plan.py:43,76,125` (`LANDED main`). `maxGalaxies` persists to `meta`, **`maxSystem` is not persisted** (`_galaxy_step.py:49`) | Non-400-system universes mis-score wraps, sector totals, or distance steps | **Runtime-discovered:** persist `universe_max_systems` alongside `universe_max_galaxies` from `SI_TPL.galaxy` into DB `meta` |
| **Hardcoded `20×` & U31 multipliers** | `backend/planner/_storage_truth_weights.py:276` (`base * 20.0 / speedup`, `LANDED main`); `backend/planner/_urplasma_co.py:23` (`10h @ Lab 12 x20`, `LANDED main`); `backend/planner/research_queue.py:56-59,119-130` (`_OPTIMIZER_NET_SB` 15y U31 study `62k/9k/2.2k`, `LANDED main`); `backend/core/economy_stacking.py:113-118` (`return 20` fallback + hardcoded `16 Dec` prep/abort tags at `:211,241,251`, `BUILT, NOT LANDED`) | **`_storage_truth_weights.py:276` inflates pre-starbase `14 d` payback to `280 d` on `1×`**; `economy_stacking` misclassifies additive vs multiplicative boosts if speedup is missing; static 15y research values overrate long labs on young/slow accounts | **Runtime-discovered / computed:** replace `20.0 / speedup` scaling with speed-tier settings, pass `speedup_factor` cleanly into `economy_stacking`, and scale research weights by horizon & `speedup_factor` |
| **Event & Transmitter deadlines** | `backend/core/config.py:139`, `backend/core/settings/specs_transmitter.py:13`, `backend/core/transmitter_hold.py:18`: `transmitter_hold_deadline_utc="2026-12-06T22:59Z"` (`LANDED main`); `backend/core/event_income_horizon.py:284` assumes Fri–Sun CET `×3` Transmitter (`BUILT, NOT LANDED`) | Flushes all held gift spins around U31's `2026-12-06` date on any fresh universe | **Setting (`""` default)** so page-parsed expiry / multiplier rules drive flush timing without a stale calendar date |
| **Cold U31 telemetry priors** | `backend/core/_view_price.py:29,34,157-159` (`day=4_000`, `night=150_000`, `DEFAULT_QUIET_HOURS_UTC="00:00-08:00"`, `DEFAULT_SWEEP_EXPECTED_NEW_LOOT_RES=5_000_000`, `LANDED main`); `backend/combat/target_discovery.py:24-26` (`SPACIA=10_909_079`, `YELLOW=686_394`, `LANDED main`); `backend/core/hub_slot_pricing.py:21-24` (`31/43`, `302/390` post-`s16`, `BUILT, NOT LANDED`) | With `< 3` gates on Day 1, **`night=150k` blocks all tiny Day-1 debris/farms at night**, `5M` sweep prior throttles early scans, and `10.9M/686k` overprice unspied Day-1 targets | **Setting / runtime-discovered:** lower or gate Day-1 floors until `>= MIN_GATES` and `>= 5` spied samples exist, and seed sweep expectation from realized medians |
| **Night windows & Hub drain floors** | `backend/core/_standing_save_night.py:44-47` (`NIGHT_CHECK_LULL_WINDOW_UTC="23:00-06:00"`, `BUILT, NOT LANDED`); `backend/core/hub_drain.py:16-21` (`HUB_RAID_S3_NIGHT_WINDOW_UTC="23:00-06:00"`, `MIN_S11=100`, `S3_KEEP=100`, `SEED_MAX_COLONIES=4`, `BUILT, NOT LANDED`) | Ignores operator's actual sleep schedule (`operator_quiet_hours_utc`) on standing saves and Hub `s3` seeding; benign `< 100` idle case works safely | **Setting:** derive night lull / drain windows from `operator_quiet_hours_utc` (`"23:00-06:00"` fallback only when unset) |
| **Wave cadence (`63.5` min)** | **`63.5` is NOT hardcoded in `backend/` or `bin/`** (`docs/.../17-...md:177` doc note only); `backend/core/wave_predict.py:15,34-59,122-159` (`LANDED main`) uses `DEFAULT_WAVE_CADENCE_SECONDS=3600.0` fallback + folding divisor `span / 3600` | Clean on Day 0 (empty anchors until alerts arrive); folding assumes ~1h multiples | **Runtime-discovered:** keep dynamic cadence from observed `recent_hostile_alert_events` (`3600.0` fallback only) |
| **Specialization, UI & locale** | `backend/core/specialization.py:13` (`SPACEINVASION_SPECIALIZATION` `.env`-only, `LANDED main`); `frontend/src/utils/instanceMeta.ts:32,42,68` (`5173 -> 8787`, `uid \|\| 31`, `LANDED main`); `docker/browser-entrypoint.sh:7` (`?locale=en`, `LANDED main`) | Unset `.env` disables specialization point spending without UI controls; Vite `:5174` resolves `:8787` and flashes `U31` pre-hydration | **UI fallback fix (`@menu-dump`) + `new_account` / env docs** |

---

## Section 2 — Cold-start path (`1`-planet, `0`-ship account) and where it stops for a human

Traced across `tests/e2e/test_cold_start_autonomous.py` (`LANDED main`), `backend/planner/heuristics/`, `backend/planner/_research_unlocks.py`, `backend/core/planet_limit.py`, `backend/core/spy_hygiene.py` (`BUILT, NOT LANDED`), and `backend/runtime/bridge/_planner_jobs_telemetry.py`:

1. **DB & Profile Auto-Boot (`_lifecycle_hydrate.py`, `profiles.py:51-78`):** An empty DB auto-initializes **`"autonomous"`** (`planner_mode="ai_planner"`, `opening_table_enabled=True`, operational `allow_*` flags `True` except PvP/Alien/Solar, `2000` actions/h). `evaluate_ai_planner_gate` (`_planner_jobs_telemetry.py`) holds `effective_planner_mode="priority"` (`live_ai_unlocked=False`) until planet cap.
2. **Tutorial & Pre-Colony Economy (`_assembly_rank.py`, `tutorial.py`, `_opening.py`, `_opening_guards.py`):**
   - Claims ready tutorial tasks (`P2 CLAIM_TUTORIAL`).
   - Proactive energy guard prevents negative-energy traps; promotes `b7` Research/Development center (bucket `1`) ahead of mines (`3`) and keeps surplus `b5` Fusion plant (`4`). Meanwhile `_opening.py` forces U31 `pre_colony` milestones (`b1..3=12, b4=8, b7=6, b8=4, b9=4, b10=4` at `P1`) without checking `speedup_factor`.
   - `pre_colony_research_gate` (`_opening_guards.py:109-154`) restricts research strictly to **`r2=1 -> r3=2 -> r4=8`** (plus active tutorial prerequisites) until `b9 >= 4 and r4 >= 8`, `>= 2` normal planets exist, or an `s8` Colony ship exists.
   - Tutorial fleet helpers (`_tutorial_fleet.py:213-397`) build the first `s4` Fighter (`b9=1, r4=1`) -> fire **`P1 ATTACK`** (bypassing `min_loot`/`open_price`), build `s1` (`b9=2, r4=4`) -> fire `P2 ESCAPE_FLIGHT`, and add `s10`/`s11` helper ships plus home-system `SCAN_GALAXY` (`_fleet_scan_plan.py:95-100`).
3. **First Colony (`_fleet_helper_builds.py:34-256`, `colonies.py`, `model.py:315-349`):**
   - Builds `P1` first `s10` Spy probe (`want_colony_probes=True`), scans galaxy (`allow_galaxy_scan=True`), probes empty prime slots (`pos 7..12`) at **`P1 SPY`**, builds `s8` at `P1` once `b9 >= 4, r4 >= 8`, and launches **`P1 COLONIZE`** toward the highest-graded `>= 300`-field slot. Fresh undersized `< 300`-field colonies (`0` buildings/ships/queues, never Homeworld) get `ABANDON_COLONY`.
   - **Post-colony research trap (`backend/planner/_research_unlocks.py:171-195`):** As soon as Colony #1 lands (`len(normal_planets) == 2`), `pre_colony_research_gate` unlocks *before* `research_program` activates — pulling `starcruiser`/`phoenix`/`battleship` ship prerequisites (**`r5=8, r6=4, r8=4, r9=5`, `b9=8`**) from `AUTONOMOUS_SHIPYARD_TARGETS` ahead of planet expansion!
4. **First Raids (`_fleet_targets.py:107`, `_fleet_raid_scoring.py:115-378`, `spy_hygiene.py`):**
   - `yellow` inactives and `Spacia` are targeted (`>= 1.4×` simulator safety, `min_loot=1500`); `light_red` active PvP targets stay blocked by both `allow_pvp_in_az=False` and `< 10,000`-point newbie protection. Nighttime `< 150,000` yellow targets and small debris fields are suppressed when `recycle_hit_price_enabled=True` before 3 gates are logged.
5. **Planet Cap -> Programs -> Starbase Unlock (`planet_limit.py:130-162`, `research_program.py`, `starbase_program.py`, `_starbase_capacity.py`):**
   - At `owned >= program_gate_planet_limit`, `program_phase_latched=True` locks Research strictly to **`r6 -> 10 -> r13 -> 10 -> r15 -> 2 -> r14 -> 6`**.
   - `starbase_program` drives Hub `b9 -> 13`, bundles `b7/r2`, weighs Hub `b17` vs colony `b9=13` at `r13 >= 8` or `r15 >= 1`, builds the first `3` `s16` Imperial starbases once `r15 == 2` completes, and flips `ai_planner_latched=True` at planet cap + first CO/AI solve.

### Where the bot stops and waits for a human

1. **BitMeUp account creation, 2FA/Turnstile, and portal `[JOIN]` (`backend/session/_browser_portal.py:178-182`):** `game_api.py` never passes `--allow-join`, so the operator must register, solve 2FA, click `[JOIN]` in noVNC, and click Resume on `internalHome`.
2. **CAPTCHA / Turnstile / `universe_mismatch` gates:** Complete browser pause (`zero` page fetches) until solved in noVNC and Resume is clicked (`bot_control`).
3. **`SPACEINVASION_SPECIALIZATION` configuration:** Missing/blank env disables point spending silently without pausing; setting or editing it requires `.env.<inst>` edit + `game_api` restart (first point at `2M` pts).
4. **Day-0 / newbie Tutorial Fight soft stall:** On a brand-new server before any player turns `yellow` (`~7` days), if no attackable NPC `Spacia` sits in scanned range, Tutorial Fight (`< 10k` newbie protection blocks `light_red` PvP) cannot find a legal target; mines and buildings continue advancing (`_assembly_rank.py:350-365`), while tutorial task rewards wait until a `yellow`/Spacia target exists or the operator clears that step.

---

## Section 3 — Proposed `new_account` Day-1 profile & unlock-keyed payback rule

Diff relative to `AUTONOMOUS_PROFILE_VALUES` (`backend/core/settings/profiles.py:51-78`) / `StrategyConfig` defaults (`backend/core/config.py:121-265`):

| Setting | Current default / `autonomous` | Proposed `new_account` Day-1 | Rationale & transition rule |
|---|---|---|---|
| **`payback_window_days`** | `14.0` (fixed) | **Staged `14.0 -> 30.0 -> 90.0`** (**Day 1 = `14.0`**) | `@speed-bonus` `#1369`/`#1377`: stay at **`14.0`** until the **Imperial starbase unlock (`r15 >= 2` / `s16` unlock — keyed as a deterministic state rule on the unlock, NOT a calendar date!)**; transition automatically to **`30.0`** right at `s16` unlock (`c39275d43` `stage2-ready` caps runaway `b1..b4` reaches while breaking `w_0` furnace freeze, paying back Day `17` on `1×` / Day `33–44` on `20×` at `~97%` of `90`'s 1-year net); promote `30 -> 90` only in mature `12–14p, b17 >= 2` accounts with `>= 6–7` mo horizon |
| **`account_end_utc`** | `""` | **`""`** | Unbounded horizon for a permanent new account |
| **`transmitter_hold_deadline_utc`** | `"2026-12-06T22:59Z"` | **`""`** *(also clear default in `config.py:139` / `transmitter_hold.py:18`)* | Stops premature Dec-5 spin flush on any new universe |
| **`opening_table_enabled`** | `True` (`autonomous`) | **`False`** (keep `True` **only** when `speedup_factor >= 20`) | Prevents promoting U31 `20×` `pre_colony` locks on `1×`/`5×` |
| **`max_planets`** | `11` (`planet_limit_from_universe=True`) | **`50`** *(workaround; superseded once `planet_limit.py:136` bug is fixed)* | Avoids `min(11, eff_limit) = 11` premature latch on `14p` universes |
| **`operator_quiet_hours_utc`** | `""` (`"00:00-08:00"` fallback) | **Operator UTC sleep window** (e.g. `"03:00-11:00"`) | Eliminates mismatched UTC-0 night bucket and aligns `300` night-hit budget |
| **`recycle_hit_price_enabled`** | `True` | **`False`** (until `>= 3` gates logged, or scaled Day-1 floors) | Prevents cold `night=150k` / `sweep=5M` U31 priors from blocking tiny Day-1 debris/raids |
| **`allow_raids` / `allow_pvp_in_az`** | `True` / `False` | **`True` / `False`** (PvP stays off) | Newbie shield (`< 10k`) + `spy_hygiene` restricts raids safely to `yellow` and `Spacia` |
| **`raid_min_loot_spice_eq`** | `1500.0` | **`200.0`** (raise to `1500` after Day 7 / colony growth) | Lets early `s1`/`s4` raiders farm Day-1 inactives and tiny Spacia drops |
| **`recycler_transport_reserve`** | `20` | **`0`** (raise to `20` post-unlock) | Day-1 planets should not hold 20 non-existent Recyclers out of logistics |
| **`research_urplasma_lab_share`** | `0.30` (`autonomous`) | **`0.0` pre-unlock -> `0.30` post-starbase** | `urplasma_research.py:54` already gates behind `b8 >= 10`; keeps pre-cap policy explicit (`allow_transmitter=True`, `space_pass_auto_claim=True` stay on) |
| **`shipyard_targets`** | `autonomous`: `s4:12, s1:6, s10:10, s8:1, s11:4, s12:6, s13:10, s3:6, s7:8` | **`{small-fighter: 4, small-transport: 4, spy-probe: 4, colony-ship: 1, recycler: 2, transmitter: 0, starcruiser: 0, phoenix: 0, battleship: 0, stealth-bomber: 0, destroyer: 0}`** | Eliminates the `_research_unlocks.py:174` post-colony trap (`r5=8, r6=4, r8=4, r9=5`, `b9=8`) between Colony #1 and planet cap |
| **`operator_alert_loss_min_resources`** | `1_000_000` (`LANDED main`) | **`50_000`** (Days 1–14) | Avoids hiding early raid/defense losses under `1M` after exiting `< 10k` newbie protection |

---

## Section 4 — Two instances side-by-side (`second-instance` `LANDED` vs still-open gaps)

`second-instance` (`a9b60f7ea`, **`LANDED main`**) already isolated: compose project naming (`-p <inst>`), container names `${SPACEINVASION_INSTANCE}_{postgres,browser,api,commander,frontend}`, disjoint host ports (`5434/7901/8788/5174`), isolated data roots (`./data/<inst>/{postgres,browser_profile,sessions}`), separate PostgreSQL databases (`SPACEINVASION_DB_NAME`, `db_universe_stamp`, `universe_guard.py`, `detect_expected_universe_conflict`), `scripts/instances.json` + UI Universe Switch, `[<inst> · <uni>]` push alert prefixes, and per-account `.browser_restart_${SAFE_ACCOUNT}` sentinels inside `sessions_dir`.

**Open multi-instance gaps (`OPEN`, assigned to `@menu-dump` per `#1407`/`#1408`):**

| Area / shared resource | `File:line` & current behaviour | Multi-instance failure mode |
|---|---|---|
| **Postgres container control & backups** | `backend/runtime/postgres_ctl.py:33,56,83,118,122,128,280,305` hardcodes `DEFAULT_PODMAN_CONTAINER_NAME = "spaceinvasion_postgres"`, `Path("data") / "backups"`, and `podman-compose up -d postgres` (without `-p` / `--env-file`) | Second instance container status checks primary `spaceinvasion_postgres`, and `db_backup` runs `pg_dump` against primary or writes into `./data/backups/` |
| **`commander` compose env** | `podman-compose.yml:120-150`: `commander` omits `env_file: ${SPACEINVASION_ENV_FILE:-.env}` and `SPACEINVASION_INSTANCE` (`game_api:76-83` sets both) | Instance overrides in `.env.<inst>` (e.g. commander timeout) never reach `<inst>_commander` |
| **`register_instance.py` uniqueness & `ntfy` topic** | `scripts/register_instance.py:31-41,54-106`, `backend/core/_instances_registry.py`: validates only the 4 TCP ports (`api_port`, `frontend_port`, `novnc_port`, `pg_port`), omitting `SPACEINVASION_DATA_DIR`, `DB_NAME`, and `SPACEINVASION_ALERT_WEBHOOK_URL` | Reusing `./data`, PostgreSQL DB name, or `SPACEINVASION_ALERT_WEBHOOK_URL` (`ntfy` topic) silently shares data or mixes push alerts |
| **Hardcoded `:9222` / `:7900` / `:8787` / `U31` UI & alert fallbacks** | `frontend/src/utils/instanceMeta.ts:23,32-34,42,68` (`:7900`, `5173 -> 8787` missing `:5174`, `uid \|\| 31`); `frontend/src/features/dashboard/DashboardView.tsx:350-354` (`\|\| 31`, `"01-31"`, `\|\| 9222`); `AppSidebar.tsx:73-77,173,223`, `AppHeader.tsx:233`, `HelpAlertModal.tsx:108`; `backend/runtime/bridge/_context_init.py:295` (`:7900`); backend `Chrome (:9222)` prompts (`notifications.py:169,176`, `lifecycle.py:171`, `_loop_recovery.py:77,133`, and 6 handler files) | Vite `:5174` maps wrong fallback API port, flashes `U31`, and directs secondary instance operators to `:9222` / `:7900` instead of the instance browser port |
| **Shared repo bind-mounts & bare-host CLI paths** | `podman-compose.yml:95-97,140-141,165` mounts `./backend`, `./bin`, `./scripts`, `./frontend/src` with `--reload`; `bin/game_api.py:112` default `logs/` & `scripts/validate_adaptive_execution.py:90` cache file; `core/env.py:14` + `auth.py:81` `--env-file` scoping | Editing `./backend` hot-reloads **all** running instances simultaneously (`docs/manual.md`); bare-host CLI invocations must pass `--env-file` cleanly |

---

## Section 5 — Hermetic multi-day cold-start smoke test plan (`FakeSpaceInvasionServer`)

Before fixing bugs piecemeal, we lock an end-to-end hermetic PostgreSQL proof in **`tests/e2e/test_cold_start_multi_day_e2e.py`** driving **`_MultiDaySimServer(FakeSpaceInvasionServer)`** (`tests/e2e/harness.py`).

### 5.1 Four harness tick hooks needed on `FakeSpaceInvasionServer`

`FakeSpaceInvasionServer` already supplies `FakeClock` (`111`), timed research progression (`680-703`), build completion (`877,922`), empty galaxy slot `colonize: [min_f, max_f, temp]` (`2031-2036`), `newbie_protection`, `tutorial`, and `launched_fleets` (`2395-2478`). Four test-subclass hooks close the multi-day simulation loop:

1. **Resource accrual per `clock.advance()`:** credit `mine_production_per_hour * dt_hours * speedup_factor`, clamped to storage caps (`10k * 2^level` with `b11` `+10%`).
2. **Timed building & shipyard queue completion:** complete `building_queue` and docked ship build queues using catalog build durations (or deterministic queue timestamps) when `clock.advance()` passes finish times.
3. **Outbound `COLONIZE` (`mission == "4"`) & raid (`mission == "1"`) arrival resolution:** on `arrival_ts`, roll `fields_max` from the seeded slot bounds, append `planets[next_pid]` (empty starter colony), emit battle reports + progress tutorial fight tasks on raids, and credit `account_points` (`1 pt / 1,000` spent resources, updating `newbie_protection`).
4. **Dynamic `internalUniverse` `planet_limit`:** serve configurable planet cap (main proof at `11`, plus dynamic `14`-planet latch check).

### 5.2 Scenarios & checkpoints

- **Primary proof (`20×`, `N = 10` simulated days = `240 h`):** Fresh PG DB, `0` operator `update_config` / `apply_profile` calls, 1 Homeworld (`230` fields, `ships={}`, `b1=b2=b3=b5=1`, `researches={}`), `account_points=50`, `newbie_protection=True`, `tutorial` steps `1..11`, universe cap `11`, seeded `GG:SSS:08` (`[305, 325, 22]`) and reachable `Spacia` + `yellow` farm:

| Simulated day (`20×`) | Milestone | Concrete pass assertions |
|---|---|---|
| **Boot (`T = 0`)** | Autonomous cold boot | `db_universe_stamp` binds `universe_id`, `config.autonomy_profile == "autonomous"`, `effective_planner_mode == "priority"`, `live_ai_unlocked is False` |
| **Day `<= 1.5`** | Tutorial, research gate & newbie hygiene | `claim_tutorial` executes; research stays inside `{r2, r3, r4}` (`pre_colony_research_gate`); `s4`, `s1`, `s10` built; `P1 ATTACK` clears tutorial fight cleanly (`0` `< 10k` or `light_red` PvP calls); `P1 SPY` scouts `GG:SSS:08` |
| **Day `<= 3.0`** | **First Colony founded** | `BUILD_SHIP s8` (`b9 >= 4, r4 >= 8`) + `P1 COLONIZE` -> `len(server.planets) >= 2` with `fields_max >= 300`; zero operator intervention |
| **Day `<= 4.0`** | Regular raids & expansion | Non-tutorial `P2 ATTACK` / `RECYCLE` launch cleanly; empire expands toward cap; zero undersized colonies retained |
| **Day `<= 6.0`** | Planet cap -> research & starbase programs | `len(normal_planets) == 11` -> `program_phase_latched == True`; research executes `r6 -> 10 -> r13 -> 10 -> r15 -> 2` cleanly (zero combat-hull trap!); Hub drives `b9 -> 13` |
| **Day `<= 10.0`** | **Starbase unlock (`s16`) & AI handoff** | `r15 == 2` completes -> Hub builds `s16` (`s16 >= 1` in empire); `live_ai_unlocked is True`, `effective_planner_mode == "ai_planner"`, **`0` human commands**, `payback_window_days` unlock transition ready (`14 -> 30`) |

- **Companion proof (`1×`, `N = 7` simulated days):** Verify `1×` account ignores `20×` `opening_table` milestones, starts mines/labs/tutorial cleanly without week-long `P1` stalls, respects newbie hygiene, and launches first colony prep/flight cleanly (kept `< ~120 s` total wall clock in normal E2E, or with extended soak behind a dedicated `@pytest.mark` if runtime exceeds budget).
