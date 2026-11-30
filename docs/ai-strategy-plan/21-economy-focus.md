# Economy Focus (`economy_focus`): `Starbases` vs `Growth` (Row 5b-168h) and Account Points forecast

**Status: built, verified, queued for landing (`2026-11-29` UTC; docs-only summary of Delivery A measurements and Delivery B implementation).** This page extends [page 16](16-understand-the-game-by-31-december.md), [page 17](17-hub-slots-harvest-and-gates.md), [page 18](18-boost-day-5x-multi-production-plan.md), and [page 20](20-furnace-duty-and-payback-30.md) without changing the `31 December` understanding horizon (`account_end_utc` empty, Universe `31` kept open). All timestamps are **UTC** unless explicitly marked local (`UTC-3`).

## In short

- **One top-level switch (`economy_focus`: `starbases` default | `growth`):** replaces hand-editing `payback_window_days` and `starbase_sink_enabled`. Both saved settings stay untouched in config so switching back to `starbases` restores pre-switch behavior byte-identically; Blast furnace rules (`furnace-duty`) are completely untouched.
- **Live deadlock caught in naive `growth` (Row 2):** raising `payback_window_days` to `30` while keeping today's Hub sink and `hub_lender` Starbase-reserve withholding deadlocks the empire permanently at **`92–109 / 604`** steps (`b17 L3`, `2M Metal`). `_late_game_policy.py` caps colony build reserves at `2 h` (`pb > 14`), so `hub_convoy` strips colony Metal/Kryptonite to the Hub while `hub_lender` withholds `12 h` binding Starbase reserve + listed `s16` orders (`lendable[M] == 0`), forfeiting **`6,860–11,048` Starbases/year**.
- **Winner for `growth` — Row 5b-168h (lender first, hourly leftovers -> Starbases, FIFO-1 `168 h` starvation bound):**
  - **Pessimistic (`0.5×` furnace, `1.5×` L30+ lag, `0.85×` haul + endo):** **`1,111`** owned Starbases at `31 Dec` (`+451` vs `660` in `starbases`, `1,100` wh-cap), break-even **Day 13 (`12 Dec 2026`)**, **`2,679`** at Day 60, **`13,371`** at Day 365 (`2.15×` `starbases`, `99.4%` of best), **`504 / 604`** steps completed by `31 Dec` (`604 / 604` total), and **`812M`** wh-cap Hub pad peak (fits inside our existing `1,011` `s11` Transmitters).
  - **Clean Endogenous (`20× -> 10× -> 5×`):** **`1,885`** owned Starbases at `31 Dec` (`+873` vs `1,012` in `starbases`, `1,889` wh-cap), break-even **Day 12 (`11 Dec 2026`)**, **`4,252`** at Day 60, **`20,422`** at Day 365 (`2.32×` `starbases`, `99.8%` of best; beats Row 3 by `+348 SB` under wh-cap), **`480 / 604`** steps completed by `31 Dec` (`604 / 604` total), and **`885M`** wh-cap Hub pad peak.
- **Growth builds toward Config Optimizer goals, never past them (`#1467`):** in `growth` mode, no field-using building level may exceed its planet's Config Optimizer goal (non-field-bound research `r1`/`r2` stays uncapped). On the uncapped `604`-step `pb=30` plan (CO run `#32` of `27 Nov`, before the Hub won `15` fields `254 -> 269`), **`6 / 604`** steps were tagged extra by `tag_payback_extra_steps` — all `6` on Hub `02:380:12` (`b1` `33..35`, `b3` `30`, `b5` `33..34`). Stripping those `6` steps directly (`598` steps) raises Starbases (`+19` to `+58` SB by `31 Dec`), and a full CO-capped re-solve (`542` steps, `0` extra) yields `1,076–1,581` SB by `31 Dec`, `2,622–4,096` at Day 60 (`4,099` wh-cap), and `13,208–17,292` at Day 365 (`1.97×–2.12×` `starbases`). Build-out progress (`growth steps done / total` and per-planet `optimizer goals reached`) is exposed in `ai_planner_get` and `mission_scoreboard.py`, with two non-action bells at `90%` and `100%` (`"build-out complete: Starbases and Growth now behave the same"`), never auto-switching back.
- **Row 4 (`starbase_sink_enabled=false` during growth) rejected and recorded for audit:** adds `<= +0.5%` uncapped and **loses `-2.6%` to `-15.5%`** at Day 60 under warehouse caps while piling **`11.5B–20.6B`** unsavable stock on the Hub pad (`11×–20×` Transmitter fleet capacity).
- **Existing Merchant `Metal -> Kryptonite` finding (no code change):** `backend/planner/_merchant_recipe.py` (`merchant_auto=True`, `merchant_recipe_balance=True`, already active live) already converts excess Hub Metal -> Kryptonite at `2.5 : 3.0` (`1.20×`) during free Merchant Assistant windows (`<= 95%` Hub Kry cap). Left untouched.
- **Account Points calibration & "when will we reach first place?":** calibrated directly against live `rank_snapshots` (`0.9978` delta / `1.0054` cumulative match): **`1.0 point per 2,000 (Pig iron + Metal + Kryptonite)` spent, Spice excluded** (`1` Imperial starbase = `2,500 pts`). Under real endogenous Speed-Up cliffs (`20× -> 10× -> 5× -> 3× -> 2× -> 1×`), Year-1 total points reach **`17.3–23.7M`** in `starbases` (`36–45k pts/d`) vs **`54.6–72.2M`** in `growth` (`56–114k pts/d`). Multi-year post-Year-1 mine compounding can enter Top 100 (`724M`), while catching a `14.42B`-point veteran Rank 1 in Universe `31` is mathematically unreachable (`> 1,000 yr`); Rank 1 requires starting on a fresh universe.

---

## Part 1 — Forecast comparison (`29 Nov` baseline, `stage2-ready` plans)

### 1.1 Methodology and baseline

- **Snapshot:** `29 Nov 02:11:57Z` (`live_ro_dump.json`, **`97`** owned Imperial starbases on dump; `103` live at `21:55Z` = `+6` constant offset), `222` 14-day realized loot buckets, endogenous `20× -> 10× -> 5×` Speed-Up cliffs (`15.87B` and `39.67B` Spice thresholds).
- **Plans solved on `stage2-ready` (`7` Hub `#PP` fields reserved):**
  - `payback_window_days = 14`: **`94`** steps (`BUILD`-only).
  - `payback_window_days = 30`: **`604`** steps (`603 BUILD`, `1 RESEARCH`).
- **Causal hourly simulation:** per-planet + Hub-pad hourly model including `_late_game_policy.py`'s live **`2 h` colony reserve cap** (`pb > 14`), `hub_convoy`, `hub_lender`, and `12 h` Hub shipyard queue horizon (`starbase_queue_horizon_hours`), evaluated both uncapped and under live warehouse capacities (`wh-cap`).
- **Two operating regimes reported together (operator-facing confirmation shows both):**
  1. **Telemetry-Grounded Realistic Pessimistic (`0.5×` furnace + `1.5×` L30+ build lag + `0.85×` haul + endo):** floor accounting for real gate/loss/duty friction.
  2. **Clean Endogenous (`20× -> 10× -> 5×`):** post-`furnace-duty` `~95–99%` upside.

### 1.2 Starbases owned (`97` initial + completed) and break-even vs Row 1

**Table 1A — Telemetry-Grounded Realistic Pessimistic (`0.5×` F, `1.5×` L30+, `0.85×` haul + endo)**

| Row | Policy (`stage2-ready`, live `2 h` cap) | Day 30 | `31 Dec` | Day 60 | Day 365 (`ratio` / `% best`) | Break-even vs Row 1 | Steps (`31d / tot`) | Hub pad `31d` peak / mean (`M` peak) |
|---|---|---:|---:|---:|---:|---|---|---|
| 1 | `starbases` (`pb=14`, today) | `611` | **`660`** | `1,115` | `6,225` (`1.00×`) | baseline | `94 / 94` | `7.61B / 3.61B` (`M=26M`) |
| 2 | `growth` (`pb=30`, sink & lender today) | `640` | `693` | `1,190` | `6,595` (`1.06×`) | **DEADLOCKED** | **`91 / 92` of `604`** | — |
| 2b | *diag: lender-first, no colony reserve* | `966` | `1,115` | `2,687` | `13,340` (`99.1%`) | `13 Dec` (d14) | `499 / 586` (`18` stalled) | `2.40B / 1.14B` (`M=25M`) |
| 3 | `growth`, leftover-only (`12 h` ETA) | `149` | `149` (`151` cap) | `2,815` (`2,758` cap) | `13,455` (`13,420` cap, `2.16×`) | `12 Jan 2027` (d44) | `559 / 604` (`100%`) | `4.78B / 2.09B` (`M=3.27B`; cap `3.81B / 1.56B`) |
| 4a | *record only: `sink=False -> 31 Dec`* | `97` | `97` | `2,828` (`+0.5%`) | `13,464` (`+0.07%`) | `11 Jan` (d43) | `564 / 604` | `4.93B / 2.25B` (cap `4.05B / 1.75B`) |
| 4b | *record only: `sink=False -> 16 Jan`* | `97` | `97` | `2,828` (`+0.5%`) | `13,464` (`+0.07%`) | `18 Jan` (d50, `+6 d`) | `564 / 604` | `12.15B` (60d) / `4.09B` (cap `10.34B / 3.16B`) |
| 5b-`6h` / `12h` / `24h` | FIFO-1 starvation bound `6 / 12 / 24 h` | `194 / 229 / 274` | `194 / 229 / 274` | `2,796 / 2,783 / 2,774` | `13,444 / 13,435 / 13,430` | `12 Jan` (d44) | `554–551 / 604` | `4.92–4.85B / 2.09–1.96B` (`M=2.7–3.1B`) |
| 5b-`48h` / `72h` / `120h` | FIFO-1 starvation bound `48 / 72 / 120 h` | `423 / 497 / 971` | `521 / 650 / 1,048` | `2,759 / 2,731 / 2,685` | `13,421 / 13,404 / 13,375` | `10 Jan / 2 Jan / 12 Dec` | `539–507 / 604` | `4.63–2.80B / 1.86–1.23B` (`M=2.07B->328M`) |
| **5b-`168h` (WINNER)** | **lender first, leftovers -> SB, FIFO-1 `168 h`** | **`928`** | **`1,111`** (`1,100` cap) | **`2,679`** (`2,673` cap) | **`13,371`** (`2.15×`, `99.4%`) | **`12 Dec 2026` (d13)** | **`504 / 604` (`100%`)** | **`2.81B / 1.20B` (`M=374M`); cap `812M / 396M`** |
| *5b-`168h` + Merchant* | *with existing Merchant `M -> K` active* | `541` (`614` cap) | `675` (`722` cap) | `2,346` (`2,386` cap) | `13,246` (`98.4%`) | `1 Jan` (`29 Dec` cap) | `581 / 604` | `1.21B / 750M` (`M=25M`; cap `571M / 366M`) |

**Table 1B — Clean Endogenous (`20× -> 10× -> 5×`, post-`furnace-duty` `~95–99%` upside)**

| Row | Policy (`stage2-ready`, live `2 h` cap) | Day 30 | `31 Dec` | Day 60 | Day 365 (`ratio` / `% best`) | Break-even vs Row 1 | Steps (`31d / tot`) | Hub pad `31d` peak / mean (`M` peak) |
|---|---|---:|---:|---:|---:|---|---|---|
| 1 | `starbases` (`pb=14`, today) | `932` | **`1,012`** | `1,757` | `8,787` (`1.00×`) | baseline | `94 / 94` | `7.68B / 3.65B` (`M=26M`) |
| 2 | `growth` (`pb=30`, sink & lender today) | `997` | `1,087` | `1,914` | `9,360` (`1.07×`) | **DEADLOCKED** | **`108 / 109` of `604`** | — |
| 2b | *diag: lender-first, no colony reserve* | `1,738` | `2,012` | `4,565` | `20,460` (`100%`, `2.33×`) | `11 Dec` (d12) | `462 / 597` (`7` stalled) | `1.33B / 694M` (`M=23M`) |
| 3 | `growth`, leftover-only (`12 h` ETA) | `1,139` | `1,517` (`1,427` cap) | `4,122` (`3,725` cap) | `20,408` (`19,520` cap, `99.7%`, `2.32×`) | `27 Dec 2026` (d28) | `531 / 604` (`100%`) | `3.95B / 2.10B` (`M=3.08B`) |
| 4a | *record only: `sink=False -> 31 Dec`* | `97` | `97` | `4,139` (`+0.4%`; cap `3,629` **`-2.6%`**) | `20,406` (`-0.01%`; cap `19,444` `-0.4%`) | `4 Jan` (d36, `+8 d`) | `532 / 604` | **`11.48B / 4.21B`** (`M=7.20B K=2.84B S=1.45B`, 60d `11.52B`) |
| 4b | *record only: `sink=False -> 16 Jan`* | `97` | `97` | `3,939` (`-4.4%`; cap `3,146` **`-15.5%`**) | `20,532` (`+0.6%`; cap `19,062` **`-2.3%`**) | `20 Jan` (d52, `+24 d`) | `532 / 604` | **`20.55B` (60d) / `8.76B`** (`M+K+S` flood) |
| 5b-`6h` / `12h` / `24h` | FIFO-1 starvation bound `6 / 12 / 24 h` | `1,140 / 1,100 / 1,127` | `1,534 / 1,543 / 1,487` | `4,154 / 4,108 / 4,092` | `20,412 / 20,406 / 20,405` | `26–28 Dec` | `529–531 / 604` | `3.90–4.03B / 1.98–2.04B` (`M=2.96–3.05B`) |
| 5b-`48h` / `72h` / `120h` | FIFO-1 starvation bound `48 / 72 / 120 h` | `1,028 / 982 / 1,455` | `1,397 / 1,394 / 1,722` | `4,045 / 4,011 / 4,070` | `20,406 / 20,404 / 20,417` | `28–29 Dec / 11 Dec` | `532–501 / 604` | `4.10–2.68B / 1.88–1.10B` (`M=3.07B->1.28B`) |
| **5b-`168h` (WINNER)** | **lender first, leftovers -> SB, FIFO-1 `168 h`** | **`1,765`** | **`1,885`** (`1,889` cap) | **`4,252`** (`4,083` cap) | **`20,422`** (`2.32×`, `99.8%`; cap `19,868`) | **`11 Dec 2026` (d12)** | **`480 / 604` (`100%`)** | **`1.83B / 769M` (`M=486M`); cap `885M / 318M`** |
| *5b-`168h` + Merchant* | *with existing Merchant `M -> K` active* | `1,789` | **`2,122`** (`2,102` cap) | `4,408` (`4,089` cap) | `20,330` (`99.4%`) | `17 Dec` (d18) | `532 / 604` | `749M / 587M` (`M=24M`; cap `412M / 252M`) |

### 1.3 Why Row 5b-168h beats every alternative

1. **Row 2 deadlocks (`92–109 / 604`):** with `_late_game_policy.py`'s `2 h` colony reserve cap active (`pb > 14`), `hub_convoy` drains colony Metal/Kry to the Hub for any step `> 2 h` out, while `starbase_program` + `hub_lender` withhold `12 h` binding Starbase reserve and listed `s16` orders (`lendable[M] == 0`), starving colony `b17 L3` (`2M Metal`) forever.
2. **Row 2b (`lender-first`, zero reserve) still stalls `7–18` big-Metal steps:** high-level `b17 L4/5` (`4–8M Metal`, larger than `1 h` of Hub Metal inflow) can wait indefinitely because the hourly sink zeroes Hub Metal every tick before a single big loan accumulates.
3. **Row 3 (`12 h` ETA reserve) and Row 5b (`N <= 24 h`) create a `31 Dec` Starbase hole and a `3B` Metal pile:** during Days `7–33`, routine Kryptonite contention keeps a colony waiting continuously (`785–888 h`), locking Hub Kryptonite and leaving `~3.0B` idle Metal on the Hub pad (`149–274` SB at `31 Dec` Pessimistic, break-even pushed to `12 Jan`).
4. **Row 4 (`sink=False`) adds `<= +0.5%` uncapped and loses `-2.6%` to `-15.5%` under warehouse caps** while creating `11.5B–20.6B` unsavable Hub pad exposure (`11×–20×` our `1,011` `s11` Transmitters = `1.01B` cargo capacity).
5. **Row 5b-`168h` (FIFO-1, `168 h` / `7 d` bound)** fires only for genuinely deadlocked / severely starved steps (`124 h` Pess / `500 h` Clean across the whole year). It holds **`99.6%` of Row 2b at `31 Dec`** (`1,111` Pess / `1,885` Clean — **`+68%` to `+86%` above `starbases`**, break-even **`11–12 Dec`**), **`99.4–99.8%` of best 365-day yield** (beating Row 3 by **`+348 SB`** under wh-cap: `19,868` vs `19,520`), completes **`604 / 604` (`100%`)**, and keeps wh-cap Hub pad peak at **`812–885M`** (fits inside our existing `1,011` Transmitters).

### 1.4 Config Optimizer building-level cap in `growth` mode (`#1467`)

`_payback_expand.py` normally lets payback mode propose up to `PAYBACK_MAX_EXTRA_BLDG_LEVELS = 8` extra building levels above Config Optimizer goals whenever a field is temporarily free. Because CO goals already allocate ~311/315 fields per colony (`254/254` on CO run `#32` for Hub `#PP` `02:380:12`, before the Hub won `15` fields to `269`), `growth` enforces `cap_buildings_to_co_targets=True` so **no field-using building exceeds its planet's CO goal** (non-field-bound research `r1`/`r2` stays uncapped within CO warehouses).

- **Uncapped `604`-step audit:** exactly **`6 / 604`** steps were tagged `is_payback_extra` by `tag_payback_extra_steps`, all `6` on Hub `02:380:12` (`#PP Planet`): `b1` `33, 34, 35` (`+3`), `b3` `30` (`+1`), `b5` `33, 34` (`+2`); `0` extra on all `13` colonies, `0` extra research.
- **Forecast effect of the CO cap (same Row 5b-`168h` model, `2 h` colony cap):**

| Variant (`growth`, Row 5b-`168h`) | Pess `31 Dec` / d60 / d90 / d365 (wh-cap d365) | Clean `31 Dec` / d60 / d90 / d365 (wh-cap d365) | Notes |
|---|---|---|---|
| Uncapped `604` (Table 1A/1B) | `1,111` / `2,679` / `3,770` / `13,371` (`13,367`) | `1,885` / `4,252` / `6,593` / `20,422` (`19,868`) | `6` Hub steps exceed CO run `#32` |
| Direct strip `598` (`604 - 6`, fixed order) | **`1,130`** / **`2,708`** / **`3,800`** / **`13,404`** | **`1,943`** / **`4,322`** / **`6,594`** / **`20,430`** | `+19`–`+58` SB at `31 Dec`, `-23%`–`-33%` 31d Hub pad peak |
| Full CO-capped re-solve `542` (`0` extra) | `1,076` (`1,053` cap) / `2,622` / **`4,068`** / `13,208` (`13,196`) | `1,581` (`1,567` cap) / `4,096` (**`4,099`** cap) / `5,746` / `17,292` (`17,294`) | GA chooses earlier SB compounding (`2.12×` / `1.97×` Row 1; `48.5M` / `58.7M` 1-yr pts; re-running CO on Hub's `269` fields updates Hub goals before switching) |

---

## Part 2 — Existing Merchant `Metal -> Kryptonite` finding (no code change)

Audit of `backend/planner/_merchant_recipe.py` (`merchant_auto=True`, `merchant_recipe_balance=True`, already enabled in live config) showed that the existing recipe balancer **already trades excess Hub Metal into Kryptonite** at the `2.5 : 3.0` (`1.20×`) Merchant ratio whenever a free Merchant Assistant window is active and Hub Kryptonite is `<= 95%` of storage capacity.

- **Measured effect when active:** wipes Hub Metal idle stock (`25M` peak) and boosts Clean Endogenous `31 Dec` owned Starbases to **`2,122`** (`+237` over `1,885`). Under `0.5×` Pessimistic furnace duty, trading Metal away trades `31 Dec` Starbases (`675` vs `1,111`) for finishing `+77` more buildings by `31 Dec` (`581 / 604`, `20.4M` vs `13.8M` pts).
- **Decision (`#1462`):** leave Merchant code untouched; no new Merchant rule is needed.

---

## Part 3 — Account Points calibration, Speed-Up cliffs, and ranking forecast

### 3.1 Exact server points formula calibrated from `rank_snapshots`

Calibrated from live PostgreSQL `rank_snapshots` across `25 Nov 23:59Z` (`582,904` pts) to `29 Nov 22:24Z` (`1,562,134` pts; `3.934 d`, `+979,230` pts = `249k pts/d`, `~260k pts/d` on full UTC days):

- **Exact server formula:** **`1.0` account point per `2,000` `(Pig iron + Metal + Kryptonite)` spent; Spice is excluded** (`1` Imperial starbase = `5,000,000 PMK / 2,000 = 2,500 pts`).
- **Live calibration match:** catalog snapshot-diff (`PMK / 2,000`, including in-flight `s16`) = **`+981,393`** vs server `+979,230` (**ratio `0.9978`**); cumulative empire assets `1,553,742` vs `1,562,134` (**ratio `1.0054`**; `8.4k` difference = in-flight haulers and recyclers).
- **4-day spend mix:** **Buildings `81.3%`** (`+798k pts`, `1,685M PMK`), **Ships `17.2%`** (`+169k pts`, `346M PMK`), **Research `1.5%`** (`+15k pts`, `53M PMK`). Today's `~260k pts/d` is dominated by `20×` building spend.

### 3.2 One-year Account Points and Rank-100 / Rank-1 crossings

Baseline: `1.30M` pts on `29 Nov 02:12Z` dump (`+0.26M` live offset), static post-plan mines, endogenous Speed-Up cliffs (`20× -> 10× -> 5× -> 3× -> 2× -> 1×`; `1×` cliff hits at `396.7B` Spice `~198M` pts, still `3.6×` below Rank 100):

| Row (Pessimistic / Clean Endogenous) | `31 Dec` pts (`pts/d`) | Day 60 pts (`pts/d`) | Day 365 pts (`pts/d @tier`; `@1×`) | Cross `724M` (Rank 100) | Cross `14.42B` (Rank 1) |
|---|---:|---:|---:|---|---|
| **Row 1 (`starbases`)** | `3.42M` (`42k/d`) / `4.30M` (`69k/d`) | `4.55M` (`42k/d`) / `6.16M` (`69k/d`) | **`17.33M`** (`36k/d @10×`) / **`23.73M`** (`45k/d @10×`); `@1×`: `23–24k/d` | **`2100–2109`** (`74–83 yr`) | **`3657–3758`** (`> 1,600 yr`, never) |
| **Row 2 (`sink today`, deadlocked)** | `4.09M` (`46k/d`) / `5.48M` (`76k/d`) | `5.34M` (`46k/d`) / `7.55M` (`76k/d`) | `18.85M` (`34k/d`) / `26.17M` (`49k/d`); `@1×`: `23–24k/d` | `2098–2107` (`72–81 yr`) | `3631–3745` (never) |
| **Row 3 (`leftover 12 h`)** | `16.39M` (`675k/d`) / `17.05M` (`600k/d`) | `28.21M` (`116k/d`) / `31.48M` (`298k/d`) | **`54.81M`** (`56k/d @5×`) / **`72.19M`** (`114k/d @5×`); `@1×`: `29–38k/d` | **`2065–2082`** (`39–56 yr`) | **`3054–3389`** (`> 1,000 yr`, never) |
| **Row 5b-`168h` (`growth` WINNER)** | **`13.80M` (`458k/d`) / `14.66M` (`462k/d`)** | **`27.87M` (`199k/d`) / `28.52M` (`439k/d`)** | **`54.60M` (`56k/d @5×`) / `72.23M` (`114k/d @5×`)**; `@1×`: `29–38k/d` | **`2065–2082`** (`39–56 yr`) | **`3054–3389`** (`> 1,000 yr`, never) |

- **Direct answer for the operator ("when will we reach first place?"):** even if today's `260k pts/d` held flat forever without losing Speed-Up, Rank 100 (`724M`) would take `7.6 yr` (`2034`) and Rank 1 (`14.42B`) **`152 yr` (`2178`)**. With real Speed-Up cliffs, after one year `starbases` stands at **`17.3–23.7M`** pts (`36–45k/d`) and `growth` stands at **`54.6–72.2M`** pts (`56–114k/d`). Continuous post-Year-1 mine compounding (`pb=90+`) can enter Top 100 over multi-year play, but reaching Rank 1 is only possible by starting on a fresh universe.

---

## Part 4 — What each switch position does, settings, UI, and measurement

### 4.1 Settings (`backend/core/settings/specs_economy_focus.py`, `backend/core/economy_focus.py`)

| Setting | Default | Bounds | Purpose |
|---|---:|---|---|
| `economy_focus` | `"starbases"` | `"starbases"` / `"growth"` | Top-level mode switch derived at plan/runtime without mutating `payback_window_days` or `starbase_sink_enabled`. |
| `economy_focus_growth_payback_days` | `30.0` | `0.0–365.0` d | Effective AI-Planner payback window used while `economy_focus = "growth"`. |
| `economy_focus_loan_starvation_hours` | `168.0` | `0.0–720.0` h (`0` = off) | Hours a funded colony step (builder ready, Pig ready, Hub loan M/K/S short) may sit unserved in `"growth"` mode before the single FIFO-1 Hub sink reserve activates. |

### 4.2 Behavior of each switch position

- **`Starbases` (`economy_focus = "starbases"`, default):**
  - Byte-identical to pre-switch behavior: uses saved `payback_window_days` (`14.0`), keeps `hub_lender` Starbase horizon/sink withholding active, and runs `starbase_program` in its existing order. Legacy saved AI plans lacking `economy_focus` map identically to `"starbases"` (zero spurious drift).
- **`Growth` (`economy_focus = "growth"`, Row 5b-168h):**
  - Derives effective payback window from `economy_focus_growth_payback_days` (`30.0 d`), automatically engaging `_late_game_policy.py`'s `52 w / 0.97` horizon staging and `2 h` colony reserve cap without mutating `payback_window_days`.
  - **Config Optimizer building cap (`backend/planner/ai/problem.py`, `_payback_expand.py`, `_solar_ai.py`):** enforces `cap_buildings_to_co_targets=True` so no field-using building (`b1..b21`) is expanded beyond its planet's Config Optimizer goal, while non-field-bound research (`r1`/`r2`) remains uncapped within CO warehouses.
  - **Why Growth favours Kryptonite and Pig iron without a fixed rule:** growth building steps mainly cost Pig iron and Kryptonite, so constructing them draws those two stocks short first. The AI-Planner's prices automatically follow whichever resources run short instead of encoding a fixed bias (live AI run `#97` step-0 prices: Kryptonite `1.00`, Metal `0.87`, Pig iron `0.20`, Spice `0.03`).
  - **Lender first (`backend/planner/heuristics/_hub_lender_pool.py`, `_hub_lender.py`):** `hub_lender` withholds zero Starbase horizon reserve and zero listed `P2` sink `s16` orders from colony loans, and prioritizes any active FIFO-1 starved colony first.
  - **Hourly leftovers sink + FIFO-1 starvation bound (`backend/planner/economy_focus.py`, `backend/runtime/bridge/_plan_hybrid.py`, `backend/runtime/bridge/economy_focus.py`):** hybrid planning runs `P1` Hub loans before `P2` Hub Starbase sink orders; the sink stays ON for hourly leftovers above Hub's own JIT/research reserve + all executable `P1` Hub loans + a single FIFO-1 starvation reserve (activated only once a funded colony step has been loan-short for `>= economy_focus_loan_starvation_hours`, released immediately when funded).
  - **Invariant:** no Starbase sink order ever spends stock reserved for a Hub build/research step, a planned `P1` Hub loan, or an active FIFO-1 starved colony step.
  - **Blast furnace invariance:** Blast furnace duty rules (`furnace-duty`) are completely unaffected by `economy_focus`.

### 4.3 Events, build-out visibility & bells, immediate replan, Scanner HUD toggle, and daily scoreboard

- **Immediate replan & switch notification:** changing `economy_focus` writes one `runtime_events` row (`kind="economy_focus_changed"`), writes one informational non-action bell notification (`severity="info"`, `category="economy_focus_changed"`, `details["requires_action"]=False`), resets the drift cooldown stamp, and triggers immediate AI-Planner replanning with drift reason `"economy_focus_changed"`.
- **End-of-build-out visibility & milestone bells (`backend/planner/_economy_focus_progress.py`, `backend/runtime/bridge/_economy_focus_buildout.py`):**
  - `ai_planner_get` carries a live `growth_buildout` object with replan-monotonic `growth_steps_done / growth_steps_total`, `buildout_complete`, `optimizer_goals_reached_count / optimizer_goals_total_planets`, and per-planet `optimizer_goals_reached` + `optimizer_levels_remaining`.
  - Two informational non-action bell notifications (`requires_action=False`) fire once per growth session: at **`90%`** of growth steps done, and at **`100%`** with the message `"build-out complete: Starbases and Growth now behave the same"`. There is **no automatic switch back** — the operator switches manually when ready.
- **Scanner HUD toggle (`frontend/src/components/layout/EconomyFocusToggle.tsx` mounted in `ScannerHud.tsx`):** two-position `Starbases` | `Growth` button group (`btn btn-secondary btn-sm`) inside `#gann-calc-hud .inline-actions`, strictly between `#gann-meta-line` (`COL 14/14 · W26`) and `#btn-gann-recalc` (`Recalculate`). Clicking the inactive position opens a confirmation dialog displaying **both Pessimistic and Clean Endogenous** forecasts for the target mode before posting `update_config({ economy_focus })`.
- **Daily scoreboard check (`scripts/mission_scoreboard.py`, `scripts/mission_scoreboard_economy.py`):** prints daily `economy focus` telemetry per UTC day showing:
  1. Active `economy_focus` mode (and any same-day transition, e.g. `starbases->growth`, from `config_history`),
  2. Count of funded colony steps loan-short `> 24 h` and the oldest step's age in hours,
  3. `growth steps done / total` (e.g. `504 / 604`, plus `[build-out complete]` when finished) and per-planet `optimizer goals reached` (`X / N` and per-planet remaining levels).

### 4.4 Reversal

Click **`Starbases`** in the Scanner HUD toggle (or post `POST /command` with `{"command": "update_config", "config": {"economy_focus": "starbases"}}`). Saved `payback_window_days` and `starbase_sink_enabled` are unchanged, an immediate AI replan runs on the saved Starbases policy, and pre-switch behavior resumes on the next planning tick.
