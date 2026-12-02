# Raid colonies (`[RK]`) and their impact on the Config Optimizer (`2026-12-02`)

**Docs-only analysis & implementation roadmap (`2026-12-02`, on `main = 18b2d9a1e`).** Answers the operator question *"add in the plan to build the raids, i belive that thiss will problaly change our otmizer as weel right?"* following the live unlock of **Fleeter Tier 3** (`ok:fleeter:tier_3`, opening **`3` `[RK]` raid-colony slots**, currently `0 / 3` used).

**Short answer: yes — in three ways once raid income clears `~+150–200M SpEq/d`, though existing code already protects normal-colony builds from crashing.**

1. **Bottleneck & mine mix flip (`spice -> metal`):** Measured Spacia raids yield **`21.5%` Spice** vs `4.4%` from our 14 mines (`4.9×` more Spice-dense). Controlled 15-year Config Optimizer simulations show that between **`+85M/d` and `+200M/d`** of raid income, the empire's long-run limiting factor flips from **`spice`** (`Run #33`: `30,798.82 s16/mo`) to **`metal`**, trimming optimal `b4` (`-0.35` lvl) and `b3` (`-0.65` lvl) at `+800M/d`, nudging `b2` up (`+0.22` lvl), and compounding **`+6.8%` to `+24.7%`** (`+326k` to `+1.19M`) extra net Starbases over 15 years — while on **Day 0** (`174.1M SpEq/d` mines) Starbase throughput jumps `3.0×–3.9×` (`1,154 -> 3,516–4,529 s16/mo`). Today, Config Optimizer models **zero** external raid loot (`Horizon CO` and steady-state `EmpireProductionModel` count only mines + Blast furnaces).
2. **`b10` Fleet Base capital moves out of G2:** `Run #33`'s `_plan_b10_payback.py` already caps all 13 non-Hub G2 colonies at `b10 = 5..11` (`1.57–4.18` mean concurrent slots out of `3–10` usable, `0%–4.2%` saturation), holding only Hub `02:380:12` at `b10 = 14` (`11.4 / 13`, `32.5%` sat). Serving `G4..G8` locally needs `~10–13` slots per `[RK]` (`b10 = 10..12`, costing `1.81M–7.23M SpEq` cum — `8×–32×` cheaper than raising G2 colony `b10`s to `L15` at `57.89M SpEq`), plus dedicated `[RK]` `b7`/`b10` staging recommendations.
3. **Downstream automation blindspots (`4` concrete code gaps + `4` Phase-0 server unknowns):** Existing `[RK]` filters safely exclude raid colonies from mine optimization, `b11..b14` rules, `colony_escape_reserve.py`, and AI-Planner build steps — **but** scanners skip `G4..G8` (`100% > 7d`, `11–14 days` stale), `[RK]` colonies receive zero probe/Transmitter stationing or loot drain back to Hub, and `_assembly_escape.py` returns `executable_now=False` (`wait_seconds=None`) if a zero-Spice `[RK]` faces a hostile attack without enough fuel on pad.

---

## 1. Live baseline & Fleeter Tier 3 capabilities (`ts = 1796190968`)

Measured from read-only PostgreSQL (`latest_state_hot`, `config_optimizer_runs id = 33`, `galaxy_scans`, `galaxy_slots`, `battle_reports`, `loot_recycle_hourly`) on `2026-12-02 05:56 UTC`:

- **Account & specializations (`meta[specialization_state]`):** `14` normal planets (`02:378:04..02:382:04`), **`0` raid colonies (`0 / 3` slots used)**, `speedup_factor = 20.0`, `account_points = 2,427,008`, `last_result = "ok:fleeter:tier_3"` (`fleeter: 3`).
- **Ready hardware docked (`14` normal planets):** `2x s8` Colony ships (`02:380:12`, `02:380:08`), `628` `s3` Transmitters docked (`766` total owned; `138` in flight), `879` `s10` Spy probes docked, `1,446` `s11` Recyclers docked, `12` `s16` Starbases docked.
- **Fleeter progression (`backend/combat/specs.py` + live `internalSpecs`):**

| Tier | Raid colonies | Resource steal | Engine bonus | Inactive speed | Fuel cost | Extra Spacia bash | Galaxy scanner |
|---|---|---|---|---|---|---|---|
| T1 | `1` | `53%` | `+1` (`+0.5` Rec) | `+5%` | `-10%` | `+0` (`3/24h`) | `+0` |
| T2 | `2` | `57%` | `+2` (`+1` Rec) | `+10%` | `-15%` | `+1` (`4/24h`) | `+0` |
| **T3 (live)** | **`3`** | **`65%`** | **`+3` (`+1.5` Rec)** | **`+20%`** | **`-25%`** | **`+1` (`4/24h`)** | `+0` |
| T4 | `3` | `70%` | `+4` (`+2` Rec) | `+30%` | `-50%` | `+2` (`5/24h`) | `+1` |

- **`[RK]` legal buildings (`RAID_COLONY_FORBIDDEN_BUILDINGS` in `backend/core/_model_helpers.py`):** Allows **only `7` buildings**: `b7` Development Center, `b9` Weapons Factory, `b10` Fleet Base, `b15` Particle Cannon, `b16` Particle Shield, `b17` Microsystem Accelerator, `b18` Teleporter. Forbids all mines/furnace (`b1..b4`), power plants (`b5..b6`), warehouses (`b11..b14`), lab (`b8`), Graviton/Alliance/Laser (`b19..b21`).
- **Cumulative `[RK]` build costs (`backend/core/catalog/formulas.py`):**

| Target | `Pig iron` | `Metal` | `Kryp` | `Spice` | `Cum SpEq` | Notes |
|---|---|---|---|---|---|---|
| `b7` L8 / L12 | `0` | `153k / 2.46M` | `76.5k / 1.23M` | `51k / 819k` | `137.7k / 2.21M` | Prereq for `b10` & `b17` (`L12`) |
| `b10` L8 (`9` slots) | `0` | `510k` | `127.5k` | `204k` | `450.5k` | Starter raid staging |
| `b10` L10 (`11` slots) | `0` | `2.05M` | `511.5k` | `818.4k` | `1.81M` | Sweet-spot initial `[RK]` target |
| `b10` L12 (`13` slots) | `0` | `8.19M` | `2.05M` | `3.28M` | `7.23M` | Covers peak `(G5,G6,G7)` load (`12.3` avg) |
| `b10` L15 (`16` slots) | `0` | `65.53M` | `16.38M` | `26.21M` | `57.89M` | `129×` starter `b10 L8` — avoid unless long-lived |
| `b17 L2 + b18 L1` (+`b7 L12`) | `100k` | `4.10M` | `4.38M` | `1.62M` | **`4.73M`** | Teleporter capex (`b17 L1..2 = 2.35M`, `b18 L1 = 173k`); **requires Phase-0 power check** |

---

## 2. Live target pool & `[RK]` placement optimization (`G1..G8`)

### 2.1 Scan staleness explains `G4..G8` vs `G1..G3`

| Galaxy | Scanned | `<=24h` | `>7d` | Age `[min, med, max]` h | Spacia recorded | Non-Spacia yellow | Total `is_inactive=1` | Free slots |
|---|---|---|---|---|---|---|---|---|
| `G1` | `400` | `31` | `369` | `8.1 / 310.3 / 317.2` | `14` | `44` | `58` | `5,663` |
| `G2` | `400` | `225` | `0` | `2.7 / 12.4 / 110.8` | `26` | `23` | `49` | `5,777` |
| `G3` | `400` | `24` | `374` | `5.4 / 304.0 / 315.8` | `24` | `58` | `82` | `5,768` |
| `G4` | `400` | `0` | **`400`** | `261.2 / 310.1 / 316.1` | `48` | `42` | `90` | `5,774` |
| `G5` | `400` | `0` | **`400`** | `279.1 / 310.0 / 314.8` | `50` | `36` | `86` | `5,743` |
| `G6` | `400` | `0` | **`400`** | `261.2 / 303.7 / 315.5` | `51` | `44` | `95` | `5,786` |
| `G7` | `400` | `0` | **`400`** | `279.1 / 310.8 / 342.3` | `45` | `54` | `99` | `5,810` |
| `G8` | `400` | `0` | **`400`** | `261.2 / 311.9 / 339.7` | `45` | `47` | `92` | `5,816` |
| **Total** | `3,200` | `280` | `2,743` | — | **`303`** | **`348`** | **`651`** | `46,137` |

**Why `G4..G8` are `11–14 days` stale:** `owned_sweep_galaxies_for_ctx` (`backend/runtime/bridge/_intel_sectors.py:260-274`) scopes sweeps solely to owned non-raid galaxies (`[2]`), and `_build_strategic_candidate` (`backend/combat/_scanner_modes.py:180-196`) hard-drops any system with `abs(gal - home_galaxy) > max_galaxy_delta` (`1`). Consequently, `G1` & `G3` dropped from prior `~40+` Spacia to `14` / `24` because only `strategic` targeted sectors refreshed, while `G4..G8` saw **zero refreshes in 11–14 days** (so `~45–51` Spacia/gal is stale history and likely overstates current active Spacia by `~45%` — modeled below with a `0.55×` equilibrium weight on `G4..G8`).

### 2.2 Flight-time geometry (Fleeter T3: `r5 = 17`, `s3_spd = 18,900`, `22,680` vs inactive)

Under the measured law `one_way_s = 1000 * flight_time_factor / sqrt(speed)` (`backend/core/coords.py:311-328`):

| Hop (`s3` Transmitter) | Distance factor `F` | Active / Spacia RT (`h`) | Inactive `+20%` RT (`h`) | `s10` probe OW (`min`) |
|---|---|---|---|---|
| Same system (`dp > 0`) | `150` | **`0.61h`** | `0.55h` | `0.4m` |
| `50` systems (`same gal`) | `990` | **`4.00h`** | `3.65h` | `2.6m` |
| Cross `Δgal = 1` (any `sys`) | `1,500` | **`6.06h` flat** (`3.03h` OW) | **`5.53h` flat** | `4.0m` |
| Cross `Δgal = 2..6` | `3,000..9,000` | **`12.12h .. 36.37h`** | `11.06h .. 33.19h` | `8.0m .. 24.0m` |

- **Geometric proof — `G1` & `G3` need zero `[RK]`:** ALL `14` normal `G2` colonies sit at `Δgal = 1` from `G1` and `G3`, reaching **all `400` systems** of both galaxies in a flat **`6.06h` RT** (faster than intra-galaxy flights beyond `84` systems). Every `[RK]` slot belongs strictly in **`G4..G8`** (or one outer bridge galaxy).
- **Haul-back fuel is negligible (`<2%` of loot):** From catalog `estimate_escape_fuel_spice` (`s3 base_fuel = 25`, `-25%` Fleeter T3), sending `100` `s3` (`25M` cargo) one-way across `Δgal = 3..5` burns `37.5k..62.5k` Spice OW (`75k..125k` RT). Even `10` full daily hauls (`250M` cargo/d) burn `~1.0M` Spice/d against `~54M` Spice/d carried.

### 2.3 Full `56`-combo `3-[RK]` placement comparison (raw `G1..G8` vs `0.55×` `G4..G8` adj)

| Placement | Anchors (example free slots) | Raw mean RT | `adj55` mean RT | `<=6.2h` share | Mean `s10` OW | Concurrent slots `1/d` (`G2` / `RK tot` / `RK peak`) | Haul RT (`G2<->RK`) |
|---|---|---|---|---|---|---|---|
| `None` (`G2` only) | — | `20.11h` (max `36.37h`) | `17.99h` | `18%` | `13.8m` | `253.9 / 0 / 0` | `—` |
| `1-RK (G6)` | `[06:107:07]` | `7.96h` (max `12.85h`) | `7.63h` | `58%` | `5.5m` | `39.5 / 61.1 / 61.1` | `24.25h` |
| `2-RK (G4, G7)` | `[04:302:07, 07:353:08]` | `6.19h` (max `12.73h`) | `6.12h` | `81%` | `4.3m` | `16.2 / 61.9 / 37.1` | `21.22h` |
| `2-RK (G5, G7)` | `[05:370:08, 07:353:08]` | `6.21h` (max `12.24h`) | `6.13h` | `80%` | `4.3m` | `15.2 / 63.1 / 39.0` | `24.25h` |
| **`(G3, G6, G7)`** | `[03:193:06, 06:107:07, 07:353:08]` | `5.44h` (**max `6.06h`**) | **`5.35h`** | **`100%`** | `3.7m` | `8.4 / 35.1 / 12.4` | `20.21h` |
| **`(G5, G6, G7)` (Rec.)** | **`[05:370:08, 06:107:07, 07:353:08]`** | **`5.43h`** (max `12.24h`) | **`5.47h`** | **`97%`** | **`3.8m`** | **`15.2 / 29.3 / 12.3`** | `24.25h` |
| `(G4, G5, G7)` | `[04:302:07, 05:370:08, 07:353:08]` | `5.70h` (max `12.12h`) | `5.70h` | `89%` | `3.9m` | `14.7 / 31.7 / 13.0` | `20.21h` |
| `(G4, G6, G7)` | `[04:302:07, 06:107:07, 07:353:08]` | `5.72h` (max `12.12h`) | `5.72h` | `89%` | `3.9m` | `15.6 / 31.0 / 13.9` | `22.23h` |

Including all `348` non-Spacia yellow inactives, **`(G5, G6, G7)`** still leads every contender (`5.43h` Spacia / **`5.60h` yellow** vs `(G4, G6, G7)` `5.72h / 5.89h` and `(G4, G5, G7)` `5.70h / 5.98h`), keeps `G2` slot load tiny (`15.2` across `14` colonies), and caps single-`[RK]` load at `12.3` slots (matching **`b10 = 12`** = `13` slots; with `0.55×` density discount, `b10 = 10..11` covers normal traffic).

**Operational rule:** Do **not** hardcode coordinates from stale `G4..G8` tables (`261–342h` old). Phase 1 must sweep `G4..G8` fresh first and choose anchor `(galaxy, system, slot)` dynamically by live Spacia/inactive cluster density (comparing `(G5, G6, G7)` vs `(G3, G6, G7)` vs `(G4, G5, G7)` on fresh data).

---

## 3. Impact on Config Optimizer & downstream planners

### 3.1 Measured loot split vs 14-planet mine economy (`4.9×` Spice concentration)

| Stream (daily rate / sample) | Pig iron (`net`) | Metal | Kryptonite | Spice | Total `SpEq/d` |
|---|---|---|---|---|---|
| **14 Mines live** (`after b2 smelting`) | `9.64M/h` (`40.9%`) | `4.80M/h` (`20.4%`) | `8.09M/h` (`34.3%`) | **`1.03M/h` (`4.4%`)** | **`174.12M/d`** |
| **Raids (`battle_reports`, `n=634` wins / `15.36d`)** | `10.4%` | `32.4%` | `35.8%` | **`21.4%`** | `30.61M/d` (`470.2M` tot) |
| **Spacia only (`n=529` wins)** | `10.1%` | `32.5%` | `35.9%` | **`21.5%`** | `467.6M` over `15.36d` |
| **Yellow inactives (`n=79` wins)** | `42.0%` | `18.4%` | `29.4%` | `10.2%` | `6.86M` raw (`25` draws, `13` losses) |
| **Recycled (`loot_recycle_hourly`, `n=254h`)** | `21.2%` | `22.7%` | `35.6%` | `20.4%` | `150.65M` raw (`1,042.4M` stolen) |

An Imperial starbase (`s16`) costs **`3,000,000 M : 2,000,000 K : 500,000 S`** (`6 : 4 : 1`, `2,366,667 SpEq`). Spacia raids deliver **`1.51 M : 1.67 K : 1.00 S`** — **nearly `4×` heavier in Spice per unit of Metal than `s16` consumes**.

### 3.2 How external raid loot changes Config Optimizer (`15y` Horizon & Day-0)

Live active Config Optimizer (`config_optimizer_runs id = 33`: `horizon_years = 15`, `horizon_objective = "net_ships"`, `target_ship_key = "s16"`, `ai_slot_saturation_enabled = True`, `teleporter_all_planets = True`) outputs **`30,798.82 s16/mo`**, **`5,052,046.4` net `s16`**, **`limiting_factor = "spice"`**, `horizon_completion_years = 6.04`, targeting `avg(b1=46.14, b2=48.43, b3=42.93, b4=38.50, b5=46.93, b9=7.07, b17=3.71)` with two shipyards (`02:380:12`, `02:380:08` at `b9 = 13`).

Injecting external raid income at the measured Spacia split (`10.1% / 32.5% / 35.9% / 21.5%`) into the exact `Horizon CO` simulator (`horizon_sim.py` / `_horizon_sim_scoring.py` / `_horizon_rollout_score.py`, holding Run `#33`'s `b10` slot caps fixed for an apples-to-apples ablation with `ai_slot_saturation_enabled=False`):

| External Raid `SpEq/d` | `15y` Net `s16` (`Δ%`) | `end/wk` | Combined `s16/mo` | Mine `s16/mo` | Bottleneck (`Real` / `Mine-CO`) | `P_left` | Avg `b1 / b2 / b3 / b4 / b5` | Avg `b9 / b17` | Day-0 `s16/mo` (`bn`) |
|---|---|---|---|---|---|---|---|---|---|
| **`0` (Mine baseline)** | `4,826,534` (`0.0%`) | `6,784` | `29,075` | `29,075` | **`spice`** / `spice` | `4.54%` | `46.07 / 48.21 / 43.36 / 38.71 / 46.86` | `7.07 / 4.43` | `1,154` (`metal`) |
| **`+30.6M/d`** (`Current`) | `4,890,168` (`+1.3%`) | `7,041` | `30,177` | `29,357` | `spice` / `spice` | `6.94%` | `46.14 / 48.07 / 43.07 / 38.93 / 46.86` | `7.07 / 4.79` | `1,361` (`metal`) |
| **`+85M/d`** (`G2 full`) | `4,983,428` (`+3.3%`) | `7,223` | `30,954` | `28,676` | `spice` / `spice` | `6.23%` | `46.14 / 48.14 / 43.14 / 38.64 / 46.93` | `7.07 / 4.64` | `1,728` (`metal`) |
| **`+200M/d`** (`3-RK Cons`) | `5,152,989` (**`+6.8%`**) | `7,571` | `32,449` | `28,110` | **`metal`** / `spice` | `5.64%` | `46.07 / 48.21 / 43.14 / 38.50 / 46.71` | `7.07 / 4.79` | `2,504` (`metal`) |
| **`+350M/d`** (`3-RK Mod`) | `5,423,627` (**`+12.4%`**) | `7,971` | `34,162` | `28,139` | **`metal`** / `spice` | `5.96%` | `46.14 / 48.21 / 43.00 / 38.43 / 46.93` | `7.07 / 4.93` | `3,516` (`metal`) |
| **`+500M/d`** (`3-RK High`) | `5,709,153` (**`+18.3%`**) | `8,313` | `35,628` | `28,125` | **`metal`** / `spice` | `9.02%` | `46.43 / 48.21 / 43.00 / 38.43 / 46.93` | `7.07 / 4.86` | `4,529` (`metal`) |
| **`+800M/d`** (`Event/Max`) | `6,019,490` (**`+24.7%`**) | `8,737` | `37,444` | `28,000` | **`metal`** / `spice` | `5.07%` | `46.00 / 48.43 / 42.71 / 38.36 / 46.86` | `7.14 / 4.71` | `—` (`metal`) |

Three mechanisms explain the behavior above:

1. **Bottleneck flip at `+85M..+200M SpEq/d`:** Once `[RK]` raiding clears `~+150–200M/d`, raid Spice (`+17..43M/d` raw) relieves Spice pressure so thoroughly that **`metal`** — not `spice` — governs both Day-0 (`S` at `2.9×–3.3×` surplus relative to `M` at `+200M–+500M/d`) and the 15-year endgame.
2. **Why `b3`/`b4` shift by `-0.35..-0.65` levels instead of `-3..4`:** Run `#33`'s mines scale by Year 6 (`horizon_completion_years = 6.04`) to `~2.43B SpEq/d`, making fixed `350–500M/d` raid loot `~14–21%` of endgame output. Its huge compounding lever (`+597k..+1.19M` `s16` over 15y) happens in **Years 0–3**, where external raid Spice & Metal shrink `compute_afford_wait_s` and fund `b1`/`b2`/`b17` upgrades years sooner while trimming unnecessary `b3`/`b4` builds.
3. **`b10` slot economics (`_plan_b10_payback.py`):** Moving `G4..G8` sorties onto `3` `[RK]` bases cuts average RT from `20.11h` to `5.43h` (`3.7×` slot velocity!) and caps needed G2 slots at `15.2` total across 14 colonies (well below Run `#33`'s existing `b10` allocations). Building `b10 = 10..12` on `[RK]` bases costs `1.81M–7.23M` SpEq each, so Config Optimizer needs dedicated `[RK]` build goals (`b7`/`b10`) rather than holding extra G2 `b10` capacity.

### 3.3 Exact codebase safety & integration audit

**Already `[RK]`-safe (no bug when spawning `[RK]` colonies):**
- Config Optimizer `runner.py:121-123` (`normalize_planet_type(p.planet_type) == "normal"`), steady-state `model.py`, `_horizon_tables_build.py`, `horizon_sim.py` (`[RK]` never gets forced `b1..b6` / `b11..b14` targets).
- AI-Planner `owned_normal` filter (`backend/planner/ai/_problem_planets.py`), `colony_escape_reserve.py` (`total_non_raid_s3`), `standing_save.py` (`type_rank = 0 if normal else 1`).
- Attack dispatchers `attack_planets` (`backend/planner/heuristics/_fleet_context.py:202`) & `raid_origins_and_reference_ships` (`backend/combat/target_discovery.py:91`) already launch raids from `[RK]` once ships are docked there, and `colonize(raid_colony=True)` (`backend/runtime/api/handlers/_exec_fleet_colonize.py`) enforces `raid_colony_allowance_from_internal_specs`.

**Four gaps requiring code work in Phases 1–2:**

| Gap | Exact files / functions | Impact when `3` `[RK]` go live | Fix needed |
|---|---|---|---|
| **1. Zero external raid income & no `[RK]` `b10` goals in Config Optimizer** | `backend/planner/config_optimizer/model.py`, `_horizon_sim_scoring.py`, `horizon_sim.py`, `_horizon_rollout_score.py`, `_plan_b10_payback.py` | Reports false `spice` bottleneck once loot `> ~150M/d`; slightly over-builds `b3/b4`; outputs no `[RK]` `b7/b10` target | Inject discounted trailing realized `(P, M, K, S)/h` external loot (`ai_planner` telemetry ledger) into steady-state & horizon rates (`direct metal` bypasses `2:1` pig iron!); add dedicated `[RK]` `b7`/`b10` target emitter |
| **2. Scanners ignore `[RK]` host galaxies & `G4..G8`** | `owned_sweep_galaxies_for_ctx` (`backend/runtime/bridge/_intel_sectors.py:260-274`), `_build_strategic_candidate` (`backend/combat/_scanner_modes.py:180-196`) | `[RK]` galaxies get `0` local sweeps; `strategic` drops `abs(gal - home_galaxy) > 1` (`G4..G8` permanently `11–14d` stale) | Include `[RK]` galaxies (or all `1..8` around active `[RK]` bases) in smart/strategic candidate scoring using min distance to *any* owned planet (`normal` + `raid`), respecting galaxy-view budget (`~500/check`) |
| **3. No probe/haul/AI-Planner support & missing Fleeter `+3`/`+20%` flight speed** | `select_probe_planet` (`backend/planner/heuristics/_fleet_slot_limits.py:202-243`), `_probe_station.py`, `_hub_raid_s3_station.py`, `_station_dispatch.py`, `transport_station.py`, `aggregate_start_stock` (`_problem_steps.py`), `live_fill.py`, `_fleet_raid_prep.py:98-115` | `[RK]` colonies get `0` automated `s10` probes, `0` `s3` balancing, no loot haul-back to Hub (stranding raided loot on `[RK]`), and `6.06h`/`5.53h` flights priced at `6.43h` (`state.researches` omits Fleeter `+3` & `+20%`) | Allow `[RK]` as probe/staging endpoints for their local galaxies; add `[RK] -> Hub` surplus loot drain `TRANSPORT`; feed `external_raid`/Fleeter effective engine levels into `backend/core/flight_math.py` / `_fleet_raid_prep.py`; skip mines/smelting on `[RK]` while allowing `[RK]` stock transfers & `[RK]` build queue |
| **4. P0 Escape stall on zero-Spice `[RK]`** | `_build_planet_hostile_escape_action` (`backend/planner/heuristics/_assembly_escape.py:85-112`) | `[RK]` has `spice_hr = 0.0` (`b4` forbidden). If a hostile attack arrives while pad Spice `< need_s`, `wait_seconds=None` & `executable_now=False`, leaving fleet & loot trapped | Maintain a minimum `[RK]` pad Spice reserve (e.g. from local `s3` transfers / small haul reserve) + ensure `pick_escape_destination` can route to nearest safe normal/`G2` colony without starving for fuel |

---

## 4. Phase 0: four server unknowns to measure with 1 test `[RK]`

Before deploying 3 long-term raid colonies or automating `[RK]` construction, launch **1 test `[RK]`** (`1x s8` from Hub or `02:380:08` -> a nearby free slot in `G3` or `G5`) and inspect `State` + in-game pages for four server rules not present in our codebase:

1. **Field limit (`fields_max`):** Is `[RK]` capped small (e.g. `25–50` fields) or planet-position scaled? Determines whether `b7 L12 + b10 L12` (`24` fields) leaves room for `b17 L2 + b18 L1` (`3` more fields) or `b9`.
2. **Resource storage cap without `b11..b14`:** With warehouses forbidden, what is base cap (`10k` / `100k`?) and does `TRANSPORT` / returning raid loot overflow past storage cap cleanly — gating whether `b10 L10–L12` (`2.05M–8.19M M`, `0.82M–3.28M S`) can be built at all on an `[RK]`.
3. **Temporary expiry / abandon cooldown:** Does SpaceInvasion despawn `[RK]` automatically after `N` days, or allow indefinite life until manual abandon, and is there any re-colonize cooldown?
4. **Solar cells (`s9`) + Teleporter (`b18`) viability:** `b5`/`b6` are forbidden (`RAID_COLONY_FORBIDDEN_BUILDINGS`); check live whether orbital `s9` Solar cells can be stationed/built on `[RK]` and supply enough energy to charge `b18` Teleporter. (Note: even without `b18`, `TRANSPORT` `s3` haul-back uses `<2%` fuel and avoids `4.73M` SpEq capex per temporary `[RK]`.)

---

## 5. Phased rollout plan (timed for `18–24 Dec` Spacia-Raid week)

1. **Now (`0` code blockers):** Fleeter T3's `65%` steal, `+1` Spacia bash (`4/24h`), `+3` engines, `-25%` fuel, and `+20%` inactive speed apply immediately across our `14` normal `G2` colonies (`G1..G3`). Complete **Phase 0** 1-`[RK]` live probe (`s8` already docked).
2. **Phase 1 — Safety, `G4..G8` sweep & live `3-[RK]` deployment:**
   - Land Gap 4 (`[RK]` pad Spice reserve / escape fallback), Gap 2 (unlock `[RK]` galaxies + `G4..G8` targeted refresh respecting the `~500` galaxy-view/check rate), and Gap 3 (`s10` probe stationing, `s3` allocation, `[RK] -> Hub` loot drain, Fleeter `+3`/`+20%` flight speed accuracy).
   - Refresh `G4..G8` scans across normal pace (`2,000` systems total, spread safely so anti-bot galaxy-view rate stays well below `~500/check`), pick the top 3 galaxies dynamically (baseline expectation: `(G5, G6, G7)` or `(G4, G5, G7)`), send `s8`, build `b7` + `b10` up to measured Phase-0 storage/field limits, and station initial `s10` + `s3` wings.
3. **Phase 2 — Config Optimizer external raid loot & `[RK]` staging:**
   - Feed conservatively weighted trailing realized raid income `(P, M, K, S)/h` (with explicit separate tracking for direct `metal` vs `pig_iron`, avoiding `2:1` furnace conversion on raided Metal!) into `Config Optimizer` (`model.py` + `horizon_sim.py` + `_horizon_sim_scoring.py` + `_horizon_rollout_score.py`), and emit `[RK]` `b7`/`b10` staging recommendations from `_plan_b10_payback.py`.
   - Re-run Config Optimizer once `3-[RK]` daily raid income stabilizes above `~150–200M SpEq/d` so the planner shifts early & endgame capital accurately for the **`spice -> metal` bottleneck flip** (`12 Dec` / `16 Dec` boost prep and beyond).
4. **Phase 3 — Pre-event (`18–24 Dec` Spacia-Raid week) autonomous re-anchoring:** Re-evaluate anchor systems every `2–4` weeks against fresh `G4..G8` Spacia spawns, placing `[RK]` hubs right in peak `G5..G7` clusters ahead of the December Spacia-Raid event.
