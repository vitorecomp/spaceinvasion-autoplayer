# Blast furnace duty (`furnace-duty`) and the stage-2 `payback_window_days = 30` plan

**Status: live / queued for landing (`2026-11-29` UTC; docs-only summary of measured data and verified commits).** This page extends [page 16](16-understand-the-game-by-31-december.md), [page 17](17-hub-slots-harvest-and-gates.md), and [page 18](18-boost-day-5x-multi-production-plan.md) without changing the `31 December` understanding horizon (`account_end_utc` empty, Universe `31` kept open). All timestamps are **UTC** unless explicitly marked local (`UTC-3`). Every change below is marked **`LANDING TONIGHT (<hash>)`** or **`BUILT, QUEUED TOMORROW (<hash>)`**.

## In short

- **Why Starbase output fell to `35%` of predicted on `27–28 Nov`:** capacity formulas matched the live server `1:1` (`2.35M M/h`, `4.95M K/h`, `0.92M S/h`), yet non-event Starbase orders averaged only **`9.5 SB/day`** against the simulator's `27.5 SB/day` (`18.8` mine-only + `8.7` loot). The primary cause was Blast furnace duty collapsing to **`39.2–43.7%`** (`5.5–6.8 / 14` furnaces ON) — and then to **`5.0%` (`1 / 14` ON)** on `29 Nov 00:02Z` when `value_plan` triggered the old blanket `2*w0 >= w1` switch-off while Metal bound. Across `26–29 Nov`, **`64 / 65` (`98.5%`)** unpriced JIT Pig-save pauses were net-negative, burning **`474.1` furnace-hours** and **`88.06M Metal` (`29.4 SB` in `~3.1 d` = `~9.5 SB/d`)** for a net loss of **`-54.96M`** in `value_plan` prices.
- **The `furnace-duty` fix (3 commits):**
  1. **Commit 1 (`4e87cd477`, `LANDING TONIGHT` in `land/batch12`):** replaces unpriced JIT Pig saves with a per-colony **`1.5×` value bar** in `value_plan` prices, removes blanket `2*w0 >= w1` switch-offs, preserves all `5` safety/manual exemptions, and locks a permanent `@pytest.mark.invariants` guard over both historical stop vectors. On the `7`-day live replay, duty outside energy/warehouse stops rises from **`64.0% -> 98.8%`** (`100.0%` on `27–29 Nov`), smelting **`+127.63M Metal` (`+6.08 SB/d`, `+42.5 SB` over 7 d)**; on the `29 Nov 02:11:57Z` live snapshot it puts **`14 / 14` furnaces ON**.
  2. **Commit 2 (`e72820a1e`, `LANDING TONIGHT` in batch 3):** adds the `60`-minute `< 85%` low-duty bell watchdog (`furnace_duty_low`, deduped `6 h`, `requires_action=False`) and the daily `furnace` line in `scripts/mission_scoreboard.py`.
  3. **Commit 3 (`e8f0b7796`, `BUILT, QUEUED TOMORROW`):** adds the **`24 h` starvation bound** for new / single-planet / dry-Hub accounts so non-manual, non-`P0` `P1` steps without a payback figure cannot starve indefinitely when `net_pig_on <= 0` or `gap / net_pig_on > 24 h` and neither the Hub lender nor any planned/in-flight transport funds Pig.
- **Stage-2 `payback_window_days` decision (`14` vs `30` vs `90`):**
  - **If Universe `31` stops on `31 Dec 2026`:** **stay at `14`** (or set `account_end_utc`). `14` delivers **`915 SB`** by `31 Dec` vs `488` at `30` and `575` at `90`.
  - **If Universe `31` continues into `2027`:** **step `14 -> 30` first** once `stage2-ready` (`19d77d3a8`) lands (ideally before `16 Dec` Boost Day, lifting Boost-Day mine output **`1.70×`**: `31.9` vs `18.8 SB/d`). Under realistic pessimistic assumptions (`0.5×` furnace duty + `1.5×` L30+ build lag + `0.85×` haul + endogenous `20× -> 10× -> 5×` Speed-Up), `pb=30` yields **`~2,539 SB` at Day 60** (vs `1,018` at `14`) and **`~14,098 SB/yr`** (vs `6,129` = **`2.30×`**), breaking even around **Day `48` (`16 Jan 2027`)** — give the operator this pessimistic row, **not** the rosy constant-`20×` `5,129 SB` Day-60 number. Under closed-loop endogenous Speed-Up, `30` already captures **`97%` of `90`'s 365-day yield** (`20,900` vs `21,590 SB`) while avoiding `90`'s `-1,023 SB` trough and `114`-day (`23 Mar`) break-even.
  - **Four live stage-2 blockers fixed in `stage2-ready` (`19d77d3a8`, `BUILT, QUEUED TOMORROW`):** Hub `254/254` field-exhaustion `auto_replan` crash (`ValueError`), `7`-field Hub `#PP` long-plan reservation, generalised `lab-jit` Hub reserve for any multi-day `first_waiting` step, and immediate `speedup_factor_changed` drift detection.
- **New-account payback schedule (post-`31 Dec`, unlock-keyed — not date-keyed):** `14` pre-`s16` unlock -> **`30` at `s16` unlock** (works on both `20×` and `1×` universes without `90`'s `210`-day `1×` Starbase drought) -> `90` only once mature (`12–14` planets, `b17 >= 2`, `> 6` months horizon).

---

## Part 1 — Seven-day Blast furnace audit (`2026-11-22` to `2026-11-29`)

Read-only PostgreSQL audit over `2026-11-22 02:15Z .. 2026-11-29 02:15Z` (`619` `b2` throttle events, `399` 30-minute snapshots, `71` AI runs, `plan_eval_samples`).

### 1.1 Daily furnace duty and Metal smelted (`real` vs `installed`)

| Day (UTC) | Normal planets | Furnace duty % | Real Metal/h | Installed Metal/h | Avg furnaces ON | Main OFF hours |
|---|---:|---:|---:|---:|---:|---|
| `2026-11-22` | `11.0` | `77.8%` | `0.76M/h` | `0.98M/h` | `8.7` | `pre_pig = 49.3 h` |
| `2026-11-23` | `11.4` | `88.1%` | `1.00M/h` | `1.14M/h` | `9.9` | `pre_pig = 26.8 h` |
| `2026-11-24` | `14.0` | `51.8%` | `0.88M/h` | `1.69M/h` | `6.2` | `pre_pig = 142.6 h` |
| `2026-11-25` | `14.0` | `55.6%` | `1.22M/h` | `2.19M/h` | `6.6` | `pre_pig = 163.9 h`, `mfull = 13.7 h`, `en = 1.5 h` |
| `2026-11-26` | `14.0` | **`39.2%`** | `0.91M/h` | `2.33M/h` | `5.5` | **`JIT = 138.5 h`**, `pre_pig = 13.5 h`, `en = 17.1 h` |
| `2026-11-27` | `14.0` | **`43.7%`** | `1.03M/h` | `2.35M/h` | `6.8` | **`JIT = 132.6 h`**, `2*w0>=w1 = 30.6 h`, `en = 9.4 h` |
| `2026-11-28` | `14.0` | **`39.2%`** | `0.92M/h` | `2.35M/h` | `5.7` | **`JIT = 182.7 h`**, `en = 10.0 h`, `mfull = 4.2 h` |
| `2026-11-29` (`00:00–02:15Z`) | `14.0` | **`5.0%`** | `0.12M/h` | `2.35M/h` | `0.7` | **`JIT = 20.4 h`**, **`2*w0>=w1 = 9.8 h`** |

Seven-day OFF-hour totals (`966.6` furnace-hours): `jit_save = 474.1 h` (`49.1%`), `pre-Nov-26 Pig save = 396.0 h` (`41.0%`), `2*w0 >= w1 unprofitable = 40.5 h` (`4.2%`), `energy = 38.1 h` (`3.9%`), `metal_full = 17.9 h` (`1.8%`).

### 1.2 Audit of all `65` JIT-save episodes (`26–29 Nov`)

Every `26–29 Nov` JIT Pig-save episode was valued in live `value_plan` prices (`w_pig = 0.5729`, `w_metal = 0.8737`, `w_kry = 1.0000`, `w_spice = 0.0297`):

| Step type | Episodes (net-neg) | Furnace-h OFF | Metal forgone (`SB`) | Hours fwd | Weighted cost | Weighted earn | Net value |
|---|---:|---:|---:|---:|---:|---:|---:|
| `b1` (Pig iron mine) | `34` (`34/34`) | `243.2 h` | `44.89M` (`15.0 SB`) | `109.2 h` | `39.22M` | `14.10M` | **`-25.12M`** |
| `b5` (Fusion plant) | `26` (`25/26`) | `183.5 h` | `33.65M` (`11.2 SB`) | `100.6 h` | `29.40M` | `7.57M` | **`-21.83M`** |
| `b3` (Kryptonite mine) | `3` (`3/3`) | `40.4 h` | `8.05M` (`2.7 SB`) | `11.0 h` | `7.04M` | `0.31M` | **`-6.73M`** |
| `b8` (Research lab, no PB) | `2` (`2/2`) | `7.1 h` | `1.47M` (`0.5 SB`) | `3.7 h` | `1.29M` | `0.00M` | **`-1.29M`** |
| **Total** | **`65` (`64/65` = `98.5%`)** | **`474.1 h`** | **`88.06M` (`29.4 SB`)** | **`224.6 h`** | **`76.94M`** | **`21.98M`** | **`-54.96M`** |

- **Median pause:** `5.8 h`. **Worst single pause:** `37.0 h` (`9.14M Metal` lost, `6.5 h` brought forward, net `-7.49M`) on `02:379:06 #TG` (`b5 L30`, `27 Nov 13:14Z`), followed by `27.3 h` (`4.71M Metal` lost, net `-3.56M`) on `02:381:07 #GG` (`b1 L31`) and `22.3 h` (`3.86M Metal` lost, net `-3.27M`) on `02:381:10 #TE` (`b3 L27`).
- **Only passing episode (`1 / 65`):** `26 Nov 06:01Z` on `02:378:08` (`b5 L20`, `0.7 d` payback, `3.3 h` OFF, `0.13M Metal`), a young **deficit** colony (`net_pig_on <= 0`) where keeping the furnace ON could never close the gap locally.
- Valued at historical live `w_metal = 1.0`, the same `65` episodes cost `88.06M` and earned `12.80M` (**net `-75.26M`**).

### 1.3 The `29 Nov 00:02Z` live stop and emergency stopgap

At `28 Nov 23:00Z / 23:51Z`, `value_plan` landed with `w_kry = 1.0`, `w_metal = 0.8737`, raising `compute_build_pig_unblock_value` to `0.6557 * w_metal` (`w_pig = 0.5729`, `hub_truth` `pig_iron = 0.6557` vs `metal = 1.0`). Because `2 * w_pig = 1.1457 >= 0.8737 = w_metal`, `blast_furnace.py` flipped `sb_saturated = False` and `pig_unprofitable = True` — shutting off the remaining **`5` running furnaces** (`#TB, #PP, #TA, #TT, 02:378:04`) between `00:02Z` and `00:19Z` even while `value_plan.binding == "metal"` (`80.1` SB Metal vs `87.7` SB Kry), leaving **`1 / 14` ON (`5.0%` duty)** and `91.1M` Pig idle (climbing to `293M` Pig by the `14:12:58Z` check clear).

Hermetic replay of the `29 Nov 02:11:57Z` snapshot on `main` (`9d67455d7`) evaluated every config-only stopgap:

| Stopgap candidate | Furnaces switched ON (after replan) | Convoy / safety side effects | Verdict |
|---|---:|---|---|
| **`ai_pig_build_value_enabled=false`** | **`7 / 13` -> `8 / 14` ON (`~55%`, `+1.08M M/h`)** | Zero convoy damage (`hub_truth` stays active, `95%` Spice guard intact); energy/overflow intact; slightly lowers smoothed `w_pig` (`0.57 -> ~0.24`) | **Applied `11:01Z`** (`13` enable rows confirmed queued behind probation at `14:17Z`; revert to `true` once `4e87cd477` lands) |
| Baseline (no change) | `0 / 13` (and turns `#PP` OFF -> `0 / 14`) | `0%` duty | Rejected |
| `starbase_value_enabled=false` | `1 / 13` (turns `#PP` OFF) | Breaks Hub convoys (dumps `9.37M` Spice into full Hub) | Rejected |
| `planner_valuation="equal"` | `0 / 13` (turns `#PP` OFF) | Disables Starbase valuation, breaks convoys | Rejected |
| `auto_throttle_blast_furnace=false` | `0 / 13` | Cannot re-enable the `13` OFF furnaces; disables energy/overflow protection | Rejected |

---

## Part 2 — The `furnace-duty` rule (Commits 1, 2, 3)

### 2.1 Commit 1 — Priced `1.5×` per-colony Pig-save gate (`4e87cd477`, `LANDING TONIGHT` in `land/batch12`)

- **Core rule (`backend/planner/heuristics/_furnace_jit_value.py`):** a Blast furnace may pause for a colony's Pig-iron step **only** when the weighted value brought forward beats **`1.5×`** the weighted Metal forgone while the furnace is off:
  $$\text{hours\_brought\_forward} \times \frac{\text{weighted\_step\_cost}}{\text{payback\_hours}} \;\ge\; \text{metal\_forgone} \times w_{\text{metal}} \times 1.5$$
  using `value_plan` prices (`summary.value_plan.prices` -> `summary.prices` -> active `hub_truth` weights). Steps with no payback figure count as `0` earn (subject to Commit 3's starvation bound below).
- **No blanket `2*w0 >= w1` stops (`blast_furnace.py`, `_furnace_ai.py`, `_furnace_ai_adaptive.py`, `_furnace_starbase_pig.py`, `_furnace_surplus.py`):** removes empire-wide `pig_unprofitable` switch-offs and `idle_complete` suppression. `2*w0 >= w1` only suppresses premature `0.75 h`-runway restart of an already-off furnace for a step that **passes** the `1.5×` test.
- **Five unchanged exemptions (`is_jit_save_exempt` & furnace guards):**
  1. Negative energy / insufficient free energy;
  2. Metal warehouse full (`>= 95%` / `100%` capacity);
  3. Manual-queue items (`manual_queue_id is not None`);
  4. `P0` steps;
  5. Urgent energy steps (`b5` Fusion plant / `b6` Thermosolar) while colony mines are energy-throttled (`prod_ratio < 1.0`).
- **Operator visibility:** every held save stamps `[Furnace stays on: save costs X.XXM, earns Y.YYM]` on both resume `THROTTLE_BUILDING` actions (`0% -> 100%`) and the waiting `PlannedAction` step.
- **Permanent invariant (`tests/invariants/test_furnace_duty_invariants.py`, `@pytest.mark.invariants`):** parametrized over both historical live stop weight vectors (`27 Nov` `value-truth` and `28 Nov 23:51Z` `value-plan`) plus extreme Metal-binding vectors -> all must yield **`14 / 14` ON**, and only the allowed OFF causes may ever stop a furnace when Metal binds.

### 2.2 Commit 2 — Watchdog and scoreboard line (`e72820a1e`, `LANDING TONIGHT` in batch 3)

- **60-minute low-duty bell watchdog (`backend/runtime/bridge/furnace_duty_watchdog.py`, hooked in `_ledgers_plan_eval.py`):** tracks continuous low-duty duration in `meta['furnace_duty_watchdog']`. If `< 85%` of Blast furnaces stay ON continuously for `>= 60 min` while Metal binds, emits one bell-only warning (`severity="warning"`, `category="furnace_duty_low"`, `details.requires_action=False`, deduped once per `6 h`) listing the ON/total count and top `3` OFF reasons.
- **Daily scoreboard (`scripts/mission_scoreboard_furnace.py`, `scripts/mission_scoreboard.py`):** prints daily `furnace` duty %, Metal/h (`real` vs `installed`), and JIT-off hours (verified against live read-only PG matching Part 1 within `0.1%`).

### 2.3 Commit 3 — `24 h` starvation bound for new and dry-Hub accounts (`e8f0b7796`, `BUILT, QUEUED TOMORROW`)

Before landing Commit 1, we audited whether counting no-payback steps as `0` earn could starve deficit colonies (`net_pig_on <= 0`, such as young colonies or every planet of a fresh account):

- **Mature live account (`29 Nov 02:11:57Z`):** **`0` deficit planets** (`14 / 14` colonies are strongly Pig-surplus with furnaces ON: lowest is youngest colony `02:382:04` at **`+404,205/h`**, the other `13` are `+617k..+1,082k/h`), and **`0 / 13`** currently waiting AI steps lack payback. Across the `7`-day replay (`144` unique held steps), only **`2 / 144`** were no-payback steps on a deficit colony (`02:381:05` `b1=15 b2=17`, `net=-2,989/h`: `b5 L22` waited `2.0 h`, `b5 L23` waited `1.7 h`), and both were funded by Hub lender / transports.
- **New / single-planet / dry-Hub gap:** when `hub_lender` is not yet qualified (`b9 < 13`), `allow_transport=False`, or the Hub has `0` lendable Pig, nothing funds a non-manual, non-`P0`, no-payback `P1` step (warehouse, lab, fleet base, shipyard) locally when `net_pig_on <= 0`.
- **Rule implemented (`backend/planner/heuristics/_furnace_starvation.py`):** a non-manual, non-`P0` `P1` step with no payback figure may pause the local Blast furnace for at most the hours the save needs (`save_h = gap / gross_pig_hr`, JIT-guarded on queue runway and hard-capped on elapsed pause time and Pig warehouse capacity) **iff**:
  1. `net_pig_on <= 0` or `gap / net_pig_on > 24 h`, **and**
  2. neither an executable planned `TRANSPORT` (Hub lender loan or regular inter-planet transport with `cost.pig_iron > 0`) nor in-flight inbound Pig cargo is funding that planet.
  The throttle reason states `(24h starvation bound: no payback, net Pig <= 0 | net Pig wait > 24h, no hub/transport funding; pause <= X.Xh)`. Verified by unit and `plan_interplanet_transports` integration tests for both a one-planet account and a dry Hub vs funded Hub.

---

## Part 3 — Seven-day live-state replay and live snapshot check

Full `168`-hour stateful replay (`22 Nov 02:15Z .. 29 Nov 02:15Z`) with `ai_pig_build_value_enabled=True` restored and live `hub_truth` weights attached:

| Metric (`22–29 Nov`, `168` hourly snapshots) | Old (`main` `9d67455d7`) | New (`furnace-duty` `4e87cd477`) | Delta |
|---|---:|---:|---:|
| Furnace-hours ON (`2,073.3 h` total) | `1,258.6 h` (`60.7%`) | **`1,973.8 h` (`95.2%`)** | **`+715.2 h` (`+34.5 pp`)** |
| Duty outside energy / warehouse stops (target `>= 85%`) | `64.0%` (`32.3%` Nov 28, `0.0%` Nov 29) | **`98.8%`** (`100.0%` Nov 27–29) | **`+34.8 pp`** |
| Metal smelted (`299.04M` installed) | `161.19M` (`53.9%`) | **`288.82M` (`96.6%`)** | **`+127.63M Metal`** |
| Starbases / day (Metal-equiv @ `3M`) | `7.68 SB/d` (`53.7 SB` / 7 d) | **`13.75 SB/d` (`96.3 SB` / 7 d)** | **`+6.08 SB/d` (`+42.5 SB` / 7 d)** |
| Kept Pig-save pauses | `88` (`696.0 h`) | **`6` (`24.3 h`, early deficit only)** | `-82` (`-671.7 h`) |
| `2*w0 >= w1` OFF hours | `11.5 h` | **`0.0 h`** | `-11.5 h` |
| Unique held saves / est. build delay added | `0` / `0.0 h` | `144` / `694.7 h` (`~4.8 h`/step) | Traded for `+42.5 SB` |

- **Live snapshot (`29 Nov 02:11:57Z`, `ai_pig_build_value_enabled=True`, live `28 Nov 23:51Z` weights):** **`14 / 14` furnaces ON**, **`0`** steps keep a priced save. All `7` Pig-short waiting steps stay ON with explicit held reasons (`02:379:06 b5 L31` `0.76M / 0.11M`, `02:380:06 b3 L29` `0.17M / 0.03M`, `02:380:12 b3 L29` `1.14M / 0.24M`, `02:381:07 b5 L31` `1.56M / 0.19M`, `02:380:08 b3 L28` `0.07M / 0.01M`, `02:381:10 b1 L31` `2.01M / 0.60M`, `02:381:04 b5 L31` `0.71M / 0.09M`).

---

## Part 4 — Stage-2 forecast (`payback_window_days` `14 -> 30 / 60 / 90`) and pessimistic row

Hermetic replay of the `29 Nov 02:11:57Z` live state (`14` normal planets, `20×`, `r1=13` with `L14` `12.7 d` left, `account_end_utc=""`, CO Run `#32`, `222` 14-day loot buckets).

### 4.1 What `pb=90` unlocks vs `pb=14`

- **`pb=14`** (`26 w / 0.90`, `6.1 s` solve): `94` steps (`93` accepted, `98` rejected, best rejected `b1 L31 @ 02:378:04`, `14.4 d`). Static `2*w0 = 0.955 > w_metal = 0.874` rejects **all `b2` furnaces (`0` built)**; `4` mature colonies (`#TC, #TT, #TG, #GG`) receive `0` steps; output stalls at `27.5 SB/d` (`18.8` mine-only, Metal-bound).
- **`pb=90`** (`52 w / 0.97`, `125.4 s` solve): `1,133` steps (**`+1,039` extra**, `0` only in `14`; best rejected `r1 L17`, `100.5 d`). Dynamic `w(t)` collapses `w0` and unlocks `b2` furnaces, mines, `b17`, `b4`, and `r1 L15–16`:
  - **`<= 7 d`:** `+96` steps (`47 b1, 23 b5, 11 b11, 8 b3, 5 b13, 2 b17`; `2.87B P / 7M M / 1.03B K / 1M S`).
  - **`<= 31 Dec` (`32.9 d`):** `+453` steps (`115 b2, 103 b1, 77 b5, 47 b11, 42 b3, 34 b13, 24 b17, 5 b12, 5 b14, 1 r1 L15`; `22.67B P / 152M M / 8.40B K / 32M S`).
  - **Full `52 w`:** `+1,039` steps (`265 b2` to `L45`, `162 b1` to `L43`, `162 b5` to `L43`, `145 b3` to `L42`, `93 b4` to `L29`, `87 b11` to `L17`, `77 b13` to `L15`, `26 b17` to `L6`, `15 b12` to `L10`, `5 b14`, `2 r1` `L15 @ 26.0 d` and `L16 @ 50.9 d`; `396.8B P / 1.70B M / 154.1B K / 44M S`).
- **Boost-Day (`16 Dec`, Day 17) mine-only output at `20×`:** `pb=14`: `18.8 SB/d` (`1.00×`) | **`pb=30`: `31.9 SB/d` (`1.70×`)** | `pb=60/90`: `44.9 SB/d` (`2.39×`).

### 4.2 Constant `20×` vs true closed-loop endogenous Speed-Up (`20× -> 10× -> 5×`)

`spice_own` stands at `1.168B` vs the `20× -> 10×` cliff at `15.87B` (`7.4%` used; `10× -> 5×` at `39.67B`). Because `pb=30/60/90` cross `15.87B` on Days `49–51` (`17–19 Jan 2027`) — **before** `pb=90`'s constant-`20×` Day-76 break-even — endogenous Speed-Up slashes `pb=90`'s lead over `pb=30`:

| `pb` | Model | `20× -> 10×` | `10× -> 5×` | `31 Dec` (`32.9 d`) | Day `60` | Day `90` | Day `180` | Day `365` (`ratio`) | Perm break-even vs `14` |
|---:|---|---|---|---:|---:|---:|---:|---:|---|
| `14` | Const `20×` | — | — | **`915`** | `1,660` | `2,486` | `4,961` | `10,051` (`1.00×`) | baseline |
| `30` | Const `20×` | — | — | `488` (`-427`) | `5,129` | `7,786` | `15,585` | `31,617` (`3.15×`) | Day `44` (`12 Jan`), trough `-447` (d37) |
| `60` | Const `20×` | — | — | `524` (`-391`) | `1,939` | `3,179` | `20,133` | `44,958` (`4.47×`) | Day `81` (`18 Feb`) |
| `90` | Const `20×` | — | — | `575` (`-340`) | `1,215` | `3,404` | `17,027` | `54,733` (`5.45×`) | Day `76` (`13 Feb`), overtakes `30` Day `169` |
| `14` | Endogenous | Day `220` (`7 Jul`) | — | **`915`** | `1,660` | `2,486` | `4,961` | **`9,007`** (`1.00×`) | baseline (ends `10×`) |
| **`30`** | **Endogenous** | Day `49` (`17 Jan`) | Day `188` (`5 Jun`) | `488` (`-427`) | `3,915` | `6,703` | `12,117` | **`20,900` (`2.32×`)** | **Day `44` (`12 Jan`)**, trough `-447` (d37) |
| `60` | Endogenous | Day `50` (`18 Jan`) | Day `126` (`3 Apr`) | `524` | `1,129` | `2,481` | `11,771` | `21,179` (`2.35×`) | Day `91` (`28 Feb`), trough `-531` (d60) |
| `90` | Endogenous | Day `51` (`19 Jan`) | Day `128` (`6 Apr`) | `575` | `1,088` | `1,590` | `11,950` | `21,590` (`2.40×`) | Day `114` (`23 Mar`), trough `-1,023` (d100); overtakes `30` Day `221` (`8 Jul`, `+3.3%` at 365 d) |

### 4.3 Pessimistic sensitivity (`pb=30` vs `pb=14`) — the numbers to show the operator

The same perturbation is applied symmetrically to both `pb=30` and `pb=14`. **Use the telemetry-grounded realistic pessimistic row (`~2,539 SB` Day 60, `~14,098 SB/yr`, break-even `16 Jan`) when briefing the owner — never the rosy `5,129` Day-60 figure:**

| Scenario (`pb=30` vs `pb=14`) | `31 Dec` | Day `60` | Day `90` | Day `180` | Day `365` (`ratio`) | Perm break-even |
|---|---:|---:|---:|---:|---:|---|
| Rosy nominal (const `20×`) | `488` vs `914` | `5,129` vs `1,660` | `7,786` vs `2,485` | `15,585` vs `4,961` | `31,617` vs `10,050` (`3.15×`) | Day `44` (`12 Jan`) |
| Endogenous `20× -> 10× -> 5×` | `488` vs `914` | `3,915` vs `1,660` | `6,703` vs `2,485` | `12,117` vs `4,961` | `20,900` vs `8,690` (`2.40×`) | Day `44` (`12 Jan`) |
| A. Furnace `0.5×` (+ endo, *pre-fix live duty*) | `488` vs `605` | `2,907` vs `1,096` | `4,306` vs `1,639` | `8,505` vs `3,268` | `15,291` vs `6,475` (`2.36×`) | Day `41` (`9 Jan`) |
| B. `L30+` build `2×` time (+ endo) | `1,278`* vs `914` | `3,285` vs `1,660` | `6,726` vs `2,485` | `12,140` vs `4,961` | `20,918` vs `8,690` (`2.41×`) | Day `1` *(delayed K spend)* |
| C. Colony->Hub haul `0.5×` (+ endo) | `26` vs `632` | `557` vs `1,145` | `3,669` vs `1,713` | `9,553` vs `3,416` | `15,995` vs `6,690` (`2.39×`) | Day `66` (`3 Feb`) |
| D. Energy `0.5×` (+ endo) | `27` vs `612` | `405` vs `1,109` | `3,473` vs `1,659` | `7,828` vs `3,308` | `14,922` vs `6,534` (`2.28×`) | Day `67` (`4 Feb`) |
| **Telemetry-grounded Realistic Pessimistic** (`0.5×` furnace + `1.5×` L30+ lag + `0.85×` haul + endo) | **`485` vs `562`** | **`2,539` vs `1,018`** | **`3,775` vs `1,523`** | **`7,472` vs `3,036`** | **`14,098` vs `6,129` (`2.30×`)** | **Day `48` (`16 Jan`)** |
| **Extreme Worst-Case** (all 4 halved + endo) | `25` vs `382` | `25` vs `689` | `25` vs `1,028` | `3,797` vs `2,046` | **`7,214` vs `4,138` (`1.74×`)** | **Day `107` (`16 Mar`)** |

*Haul capacity check:* physical hull capacity is not a bottleneck (`582 s3 + 1,011 s11` = `1,604M/h` at `1.5 RT/h` vs `36.9M/h` Day-60 peak colony tonnage = `2.3%` load); only colony fleet-slot contention and night-pad holds can clip haul delivery. With `furnace-duty` restoring `~95–99%` duty, actual performance should sit between the realistic pessimistic row (`2,539 SB` Day 60 / `14,098 SB/yr`) and the clean endogenous row (`3,915 SB` Day 60 / `20,900 SB/yr`).

---

## Part 5 — Stage-2 blockers uncovered and fixed (`stage2-ready`, `19d77d3a8`)

Live dry-runs of `pb=30` and `pb=90` uncovered four operational blockers before flipping `payback_window_days > 14`; all four are fixed and verified in `stage2-ready` (`19d77d3a8`, `BUILT, QUEUED TOMORROW`):

| # | Risk / Blocker | What broke before `19d77d3a8` | Fix in `stage2-ready` (`19d77d3a8`) |
|---|---|---|---|
| 1 | **Guaranteed `auto_replan` crash (`ValueError`) on Hub `254/254` fields** | Hub `#PP` (`230/254`, `24` free) fills on Day `16.5` (`15 Dec`) at `90` / Day `21.1` (`20 Dec`) at `30`. `expand_payback_candidates` kept expanding `r1` (`L19`/`L20`/`L21`) past Hub `b13 L10` when `free_fields <= 0`, crashing `_validate_step_reachability` on every subsequent replan. | `_payback_reachability.py` & `_payback_expand.py` bound warehouse bumps by `free_fields` and cap buildings (`b1..b5`, `b17`) and `research_target` to reachable `b11..b14` capacity; defense-in-depth `_step_pruning.py` (`prune_unreachable_steps`) prunes any unreachable step + dependents, logs once, and keeps planning. |
| 2 | **Hub `#PP` field exhaustion** | Mines/furnaces consumed all `24` free Hub fields, locking out CO Run `#32`'s `b17 L5` and `b13 L11`. | Reserves **`7` Hub fields** (`b8 L16` `1f`, `b17 L3..5` `3f`, `b11 L11..12` `2f`, `b13 L11` `1f`) before mines/furnaces spend them. Live replay stops Hub at **`252/254`** (`2` free kept for `b11 L12` & `b13 L11`): at `pb=30` trades `b1 L36/37` for `b2 L31` + `b17 L3..5`; at `pb=90` trades `b2 L31, b3 L32` for `b17 L5`. |
| 3 | **Multi-day Hub `first_waiting` pad locks** | `lab-jit` only deferred `b8 L16`; any other multi-day Hub step (`b17 L4`, `b1 L35`, `r1 L15`) as `first_waiting` reserved its full cost on the Hub pad and paused Starbases. | Generalised `backend/planner/_jit_reserve.py` across every non-executable, non-manual Hub `first_waiting` build/research step and research queue reserve: `> 48 h` -> `0`; `1..48 h` -> `max(0, cost - empire_mine_income * hours_to_start)`; `< 1 h` / due-now / manual -> full cost. |
| 4 | **`20× -> 10× -> 5×` Speed-Up cliff drift latency** | Simulator assumes constant `20×`; live replanner waited up to `4 h` (`plan_age_4h`) to notice a Speed-Up tier drop. | Persists `speedup_factor` in AI `meta_parameters` and `summary`; `detect_drift_reason` returns `"speedup_factor_changed"` immediately on any tier change (safe `None` on legacy plans). |

*Already covered on `main` / batch 1–3 (verified in dry-runs):* `184` auto-scheduled warehouse levels (`0` storage-capped steps over `52 w`), Hub Spice floor (`4.0M` min at Day `270`, dynamic `b4 L22->29`), async `1536 MiB` subprocess replanner (`0` `MemoryError`, `0` GIL stall at `125 s` solve), and `event-income-horizon` (`d8c55a98a`).

---

## Part 6 — New-account staged payback schedule (post-`31 Dec`)

Synthetic sweep across `6` development stages (`pb = 14 / 30 / 90`) on both `20×` catch-up and `1×` fresh universes:

| Universe / Stage | `pb=30` break-even vs `14` | `pb=90` break-even vs `14` | `90 d` SB (`14 / 30 / 90`) | `180 d` SB (`14 / 30 / 90`) | `365 d` SB (`14 / 30 / 90`) |
|---|---|---|---|---|---|
| `20×` Day `3` (`4p`) | Day `1` | Day `1` | `30d: 34 / — / 120` | `— / 5,218 / 3,749` | `524 / — / 16,898` (`32×`) |
| `20×` Day `10` (`8p`) | Day `2` | Day `2` | `30d: 59 / — / 195` | — | `2,984 / — / 30,626` (`10.3×`) |
| `20×` Day `20` (`11p`, post-`s16`) | **Day `33`** | Day `90` | — | — | `8,705 / — / 40,424` |
| `20×` Day `35` (`14p`) | **Day `47`** | Day `71` | — | — | `8,079 / — / 51,672` |
| `1×` Day `10` (`4p`) | Day `1` | Day `1` | — | — | `28 / — / 127` |
| **`1×` Day `45` (`9p`, post-`s16`)** | **Day `17`** | **Day `210` (7-month drought!)** | `23.1 / 24.3 / 13.1` | `58.5 / 96.5 / 40.0` | `— / — / 332.1` |

**Staged rule for any new account (keyed on milestone unlock, not calendar date — aligns with [page 19](19-new-account-readiness.md)):**

1. **Pre-`s16` unlock (`1..planet_cap` planets, `b9 < 13`):** keep `payback_window_days = 14`. Fast payback avoids delaying colonization and research unlocks, while `furnace-duty` Commit 3 (`e8f0b7796`) guarantees one-planet / young deficit colonies cannot starve on warehouses, labs, or shipyards.
2. **At `s16` unlock (`b9 >= 13`, first Imperial starbase):** step **`14 -> 30`** automatically. Prevents the static-`w0` furnace freeze (`b2 ~ L16–18`) and breaks even rapidly on **both** `1×` (Day `17`) and `20×` (Day `33`) without triggering `90`'s `210`-day `1×` Starbase drought.
3. **Mature late game (`12–14` planets, `b17 >= 2`, horizon `> 6` months):** optionally step **`30 -> 90`** (with `stage2-ready`'s Hub field reserve active). On `20×` catch-up accounts, `30` already captures `97%` of `90`'s 365-day endogenous yield.

---

## Part 7 — Commit map, landing order, and reversal

| Package | Branch / SHA | Landing status | Reversal / operator knob |
|---|---|---|---|
| `furnace-duty` Commit 1 (`1.5×` gate + invariants) | `swarm/furnace-duty` (`4e87cd477`) | **`LANDING TONIGHT`** (`land/batch12`, `~15:14Z`) | Restore `ai_pig_build_value_enabled = true` once live; revert commit to restore legacy unpriced JIT saves. |
| `furnace-duty` Commit 2 (`60m` watchdog + scoreboard) | `swarm/furnace-duty-obs` (`e72820a1e`) | **`LANDING TONIGHT`** (batch 3, before `22:15Z`) | Notification is non-blocking (`requires_action=False`); revert commit to silence. |
| `stage2-ready` (4 stage-2 blockers) | `swarm/stage2-ready` (`19d77d3a8`) | **`BUILT, QUEUED TOMORROW`** (1st window, stacked on `e72820a1e`) | Safe at `payback_window_days = 14`; flip `payback_window_days` to `30` only after confirming post-`31 Dec` horizon. |
| `furnace-duty` Commit 3 (`24 h` starvation bound) | `swarm/furnace-duty-starvation` (`e8f0b7796`) | **`BUILT, QUEUED TOMORROW`** (stacked on `19d77d3a8`) | No-op on tonight's `14 / 14` surplus empire; activates only for unfunded no-payback `P1` steps with `> 24 h` net-Pig wait. |
| `boost-prep` Commit 1 (stacked tip, `0` failed across `206` E2E + `2,157` non-E2E) | `swarm/boost-prep` (`1f0915760`) | **`BUILT, QUEUED TOMORROW`** (tip atop `e8f0b7796`) | Off by default (`boost_day_start_utc = ""`); see [page 18](18-boost-day-5x-multi-production-plan.md). |
