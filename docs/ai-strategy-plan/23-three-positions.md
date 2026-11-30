# The three economy positions: `Starbases`, `Growth`, and `Rank`

**Status: refreshed with unified real-AI-Planner replay (`2026-11-30` UTC, docs only — zero live code changes; branch `swarm/three-positions`, rows from `rank-focus` `e57a1fe44` / `#1587`).** This is the single operator decision table required before `Rank` is ever switched on.

**Operator standing rules (`2026-11-30 02:10 UTC`, `#1488`):**
1. **In every mode, the Config Optimizer stays tuned to Imperial starbases** (`CO Run #32` goals stay the hard cap for every field-using building in all three positions); only the planners change.
2. **`Growth` runs first** (live since `2026-11-30 04:09:30 UTC`); **`Rank` stays off** until the operator reviews this table and decides whether to switch it on.

---

## 1. The decision table (`31 Dec 2026` and `1 Year`, all capped to Config Optimizer Run `#32`)

**Common starting anchor (`29 Nov` live dump, `run_rank_focus_forecast.py`, `e57a1fe44`):** `14` live planets (`4,447` fields), **`97` Imperial starbases owned**, **`1.56M` account points** (`1,562,134` live `rank_snapshots` points at `29 Nov 22:14 UTC`), `spice_first = 7.955T`, **CO Run `#32` goals as hard cap in all three positions** (`cap_buildings_to_co_targets = True`), real AI-Planner step lists (`94` steps `Starbases`, CO-capped `Growth`, `891` steps `Rank` under `valuation_mode = "points"` `1:1:1:0`), `2 h` colony reserve + Hub convoy flight times, and the **Page 22 §2.2 endogenous `+1%/24h` Speed-Up renewal conservation law** (`spice_own = spice_assets + spice_eq(stock)`, Merchant mined Spice in `m1`, raid loot in `e1`).

### Table 1A — Pessimistic (`0.5×` furnace duty, `1.5×` L30+ build lag, `0.85×` haul, `+1%/24h` SU)

| Position (`economy_focus`, CO32-capped) | `31 Dec 2026` Starbases owned | `31 Dec 2026` Account points | Day `60` Starbases (`Pts`) | `1 Year` (Day `365`) Starbases owned | `1 Year` (Day `365`) Account points | `+1%/24h` SU stops (`F_eff` / tier @ 1y) | Pig smelted |
|---|---:|---:|---:|---:|---:|---|---:|
| **`Starbases`** (`pb = 14 d`, `b2` ON, `s16` continuous) | **`660`** | **`3.65M`** | `1,115` (`4.79M`) | **`5,288`** | **`15.22M`** | `2028-03-10` d467 (`10.00× / 10×`) | `97.3%` |
| **`Growth`** (`pb = 30 d`, `b2` ON, Row 5b-`168h`) | **`1,053`** | **`14.55M`** | `2,551` (`22.10M`) | **`10,379`** | **`41.67M`** | `2027-08-13` d257 (`2.11× / 5×`) | `68.8%` |
| **`Rank`** (`pb = 0`, `1:1:1:0`, `b2` OFF, leftover loot `s16`, no Merch) | **`289`** | **`21.25M`** | `301` (`39.91M`) | **`1,936`** | **`122.18M`** | `2027-03-27` d118 (`1.66× / 5×`) | `0.6%` |
| *`Rank` (+ Space Pass 24h Merchant `13d/yr`, sink paused in window)* | *`278`* | *`21.46M`* | *`445` (`40.64M`)* | *`1,849`* | *`123.69M`* | *`2027-03-27` d118 (`1.66× / 5×`)* | *`0.6%`* |

### Table 1B — Clean Endogenous (`1.0×` furnace / L30+ build / haul, `+1%/24h` SU)

| Position (`economy_focus`, CO32-capped) | `31 Dec 2026` Starbases owned | `31 Dec 2026` Account points | Day `60` Starbases (`Pts`) | `1 Year` (Day `365`) Starbases owned | `1 Year` (Day `365`) Account points | `+1%/24h` SU stops (`F_eff` / tier @ 1y) | Pig smelted |
|---|---:|---:|---:|---:|---:|---|---:|
| **`Starbases`** (`pb = 14 d`, `b2` ON, `s16` continuous) | **`1,012`** | **`4.53M`** | `1,757` (`6.39M`) | **`7,661`** | **`21.15M`** | `2027-10-13` d318 (`7.38× / 10×`) | `102.6%`* |
| **`Growth`** (`pb = 30 d`, `b2` ON, Row 5b-`168h`) | **`1,570`** | **`15.96M`** | `3,780` (`25.17M`) | **`12,210`** | **`46.25M`** | `2027-05-07` d159 (`1.84× / 5×`) | `73.6%` |
| **`Rank`** (`pb = 0`, `1:1:1:0`, `b2` OFF, leftover loot `s16`, no Merch) | **`387`** | **`24.87M`** | `616` (`44.89M`) | **`2,255`** | **`127.53M`** | `2027-03-15` d106 (`1.64× / 5×`) | `0.3%` |
| *`Rank` (+ Space Pass 24h Merchant `13d/yr`, sink paused in window)* | *`382`* | *`25.41M`* | *`611` (`46.07M`)* | *`2,141`* | *`131.45M`* | *`2027-03-14` d105 (`1.62× / 5×`)* | *`0.3%`* |

*\*`102.6%` in Clean `Starbases` reflects smelting initial Pig iron stock in addition to newly mined Pig iron.*

---

## 2. One line per position on what it costs

- **`Starbases`:** keeps the Hub shipyard fed immediately without expanding past `pb = 14 d`, **costing `-393` to `-558` Starbases already by `31 Dec`, `-4,549` to `-5,091` Starbases/year (`-37%` to `-49%`) vs `Growth`, and `-106.4M` to `-110.3M` account points/year (`-83%` to `-88%`) vs `Rank`**.
- **`Growth`:** dominates `Starbases` in **both** Starbases and points at every date (`1,053–1,570` SB by `31 Dec`; `10,379–12,210` SB at one year) while building straight toward the Starbase-optimal config, **costing `-80.5M` to `-85.2M` account points/year (`-64%` to `-66%`) vs `Rank` because Blast furnaces stay ON (`68.8%–73.6%` Pig smelted at `-50%` point loss) and `s16` burns `500k` zero-point Spice per hull**.
- **`Rank`:** delivers **`2.76×–2.97×` `Growth`'s Year-1 points (`6.03×–8.13×` `Starbases`'s)** — `122.2M–131.5M` pts at one year with `<= 0.6%` Pig smelted while still finishing on the exact Starbase-optimal CO32 goals (`b17/b3/b1/b5` first, `b2/b4` tail) — **costing `-8,443` to `-9,955` Starbases/year vs `Growth` (`-3,352` to `-5,406` SB/yr vs `Starbases`, leaving `1,849–2,255` owned SB at Year 1 from leftover raided Metal alone)** until switched back.

---

## 3. Why `Growth` beats `Starbases` on Starbases already at `31 Dec` in both regimes

Unlike Page 20's naive `pb = 30` forecast (`485` vs `562` SB at `31 Dec`, break-even `16 Jan`), Row 5b-`168h` `Growth` passes `Starbases` on **Day `11–13` (`11–12 Dec`)** and finishes `31 Dec` ahead by **`+393` SB (`+59.5%`) Pessimistic and `+558` SB (`+55.1%`) Clean** for three concrete reasons: (1) under `20×` Speed-Up (which stays active through all of December in every position), the cheap opening wave of `pb = 30` colony mine and furnace upgrades completes in Weeks `1–2` and lifts empire Metal+Kryptonite output by `~+70%` immediately; (2) Row 5b-`168h` runs `P1` Hub loans first and turns **every hourly Hub leftover straight into `s16`** rather than locking a `~3B` idle Metal reserve on the Hub pad, triggering a single FIFO-1 Hub reserve only if a funded colony step waits `>= 168 h` (`7` days); and (3) enforcing the Config Optimizer Run `#32` cap (`#1467`) strips the `6` late-December extra Hub building steps (`b1 33..35, b3 30, b5 33..34`), letting expanded colony output flow directly into Hub Starbases throughout Weeks `2–4`.

---

## 4. Short reconciliation with Page 22's pooled model

Page 22's earlier pooled-empire draft (no Hub convoy flight times, continuous re-optimization) projected `Growth` at `33.8–47.4M` pts and `Rank` at `87.3–115.0M` (no Merch) / `104.7–145.9M` (+Merch) at Year 1. The unified `run_rank_focus_forecast.py` replay above replaces those estimates and aligns tightly on **`Growth`** (`41.7–46.3M` pts) and **`Rank`** (`122.2–131.5M` pts — slightly higher without Merchant because the real `891`-step `points 1:1:1:0` AI-Planner schedules `b17` accelerators early, while the Merchant lift shrinks to `+1.5M–+3.9M` inside Year 1 because the live `0.95` warehouse cap and leftover `s16` sink keep less multi-week stock parked than Page 22's 4-week escape-save hold assumption), while correcting the pooled `Starbases` overestimate (`6,952–11,417` -> **`5,288–7,661` SB**) once real Hub convoy lag and the `94`-step `pb = 14` plan are enforced.

---

## 5. Operational notes before switching

- **No Config Optimizer drift:** all three positions share the exact same Starbase-tuned Config Optimizer goals (`CO Run #32`). Keeping CO tuned to Starbases costs only `-4.4%` at Year 1 in `Rank` once `b1/b3/b5/b17/r1` sequence ahead of `b2/b4` (Page 22 §1.4); re-running the **same Starbase-tuned CO** once live Speed-Up steps down (`20× -> 5× -> 2× -> 1×`) raises `b17` past Year 3 without changing the CO objective.
- **Clean reversal:** `economy_focus` never mutates saved `payback_window_days`, `planner_valuation`, or `starbase_sink_enabled`. Switching between `Starbases`, `Growth`, and `Rank` triggers an immediate replan and restores pre-switch behavior identically on the next tick.
