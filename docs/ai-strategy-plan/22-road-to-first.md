# The road to #1 in Universe 31 (RETRO): long-run points model

**Status: strategic study (`2026-11-30`, docs only — zero live bot code changes; branch `swarm/road-to-first` on `main = ad4979859`).** Built from live read-only PostgreSQL (`2026-11-30 00:54:34 UTC`), the exact SpaceInvasion Classic catalog (`backend/core/catalog/`), and the Total toplist snapshot (`2026-11-29 22:17 UTC`, `0e48473de:tests/fixtures/toplist_29nov.html`). All times are **UTC**. Leaders' by-type split (`pointType=2, 3, 4, 6`) and 24-hour multi-rank deltas are explicitly marked **`OPEN`** pending `rank-watch` (`toplist_read`) and the second Total capture (`#1475`). **Operator ruling (`2026-11-30 02:10 UTC`, `#1488`):** in every mode the Config Optimizer stays tuned to Imperial starbases (`§1.3` rejected); only the planners change (`growth` runs first; `rank` stays off pending the three-position table).

---

## In short

1. **The plain verdict on Rank 100, Rank 10, and Rank 1:**
   - Today (`30 Nov 00:54 UTC`) the account holds **`1,615,953` points (`rank 318`, AZ 9)** against Rank 100 (`723.9M`), Rank 10 (`6.00B`), Rank 2 (`woody2.0`, `14.03B`), and Rank 1 (`pitbull`, **`14.42B`**, `8,923×` larger).
   - **Under the current Starbase doctrine (`pb=14` or Page 21's `Growth pb=30`), the account reaches only `123M–155M` points in 10 years and NEVER reaches even Rank 100.**
   - **Switching to a Points-Optimal economy (`Points-Opt`, base 14 planets + G2 raids) reaches `843M` points in 10 years (`5.5×` `Growth pb=30`), passing static Rank 100 in Year `8.8`.**
   - **Stacking the real levers (`COMBO-1 Realistic`: 15 planets, conservative 15% all-8-galaxy Spacia raids, Space Pass 24h Merchant rebalancing, 3% downtime) reaches `303M / 558M / 1.40B / 2.99B` at `1 / 2 / 5 / 10` years** — passing Rank 100 in **Year `2.8–3.3`** and static Rank 50 (`2.06B`) in **Year `7.3`**, but taking **Year `18.3`** for static Rank 10 and **Year `37.3`** for static Rank 1.
   - **Even on the aggressive ceiling (`COMBO-2 Strong`: 17 planets, 31% G2-parity raids across all 8 galaxies, post-25M Alien Boss + Merchant, +10% Synth/Upgrades, 3% downtime) — `526M / 1.04B / 2.68B / 5.83B` at `1 / 2 / 5 / 10` years — we pass Rank 100 in Year `1.5–2.0` and static Rank 10 in Year `10.3`, and STILL NEVER pass Rank 1 while `pitbull` keeps playing.** Live hourly `state_snapshots` (`23–30 Nov`) prove `pitbull` is active and expanding at **`+1.050B` Spice-eq/day (`~2.0–2.3M` pts/d = `~730–850M` pts/yr)** in normal `1×` weeks, and stacked **`~18.2×` boosts on Black Friday (`+54.5B` Spice-eq / `~+98M` pts in 3 days)**. Even at Year 10 on `COMBO-2`, our total income (`~1.1M` pts/d = `~400M`/yr) is still **`2–3.5×` slower** than `pitbull`'s 2026 pace.
2. **Why Starbases destroy rank:** SpaceInvasion scores **`Points = (Pig + Metal + Kryptonite spent) / 2,000`** (`Spice = 0`). Smelting `2 Pig -> 1 Metal` in Blast furnaces (`b2`) **destroys 50% of Pig's points** while **inflating its Spice value by `+20%`** (`1,000` Pig = `167` SpEq -> `500` Metal = `200` SpEq). Imperial starbases (`s16`) therefore earn only **`62.5%`** raw point efficiency and **`1.056` pts per `1,000` Spice-eq**, burning through every Speed-Up cliff more than **`2.1×` faster** than Pig+Kryptonite buildings (`b1/b3/b5/r1`: **`100%`** efficiency, **`2.18–2.41` pts per `1,000` SpEq**). Turning off unnecessary smelting and stopping `s16` production **more than doubles (`2.25×`)** 10-year points on identical planets and raids (`843M` vs `375M`).
3. **The two biggest levers after switching off Starbases:**
   - **All-8-galaxy Spacia raids (`367` live Spacia vs `38` in G2):** `+383M` (`+45%`, conservative 15% capture) to `+907M` (`+108%`, G2-parity 31% capture) over 10 years — and G1+G3 (`90` Spacia) are literally **closer on average (`6.18h` RT)** than G2 itself (`7.17h` avg RT).
   - **Space Pass free 24h Merchant (`13` days/year at exact `6 P : 2.5 M : 3 K : 1 S`):** converts dead Spice (`1 S -> 6 P`, `+3 pts/1k S`), raided Metal (`1 M -> 2.4 P`, `+140%` pts), and surplus raided Kryptonite (`1 K -> 2 P`, `+100%` pts) straight into compounding mines — worth **`+525M` (`+62%`)** over 10 years alone, and multiplying with 8-galaxy raids + post-25M Alien Spice into **`+2.1B..+5.0B`**.

---

## Part 1 — Point efficiency of every sink and what the Starbase-tuned optimizer costs

### 1.1 Exact scoring, smelting loss, and Speed-Up cliff efficiency

In SpaceInvasion Classic (`backend/combat/points.py`, verified live on `23 Nov`):

$$\text{Points} = \frac{P + M + K}{2{,}000}, \qquad \text{SpiceEq} = \frac{P}{6} + \frac{M}{2.5} + \frac{K}{3} + S$$

Two ratios govern every spend when the objective is **account points**:
- **Raw Point Efficiency (`RawEff`):** $(P + M + K) / (P + 2M + K)$ — fraction of mined raw Pig+Kryptonite converted to points when Metal comes from local `2:1` Blast furnace smelting (without Merchant).
- **Speed-Up Cliff Efficiency (`Pts / 1k SpEq`):** points earned per `1,000` Spice-equivalent added to `spice_own`. Because every Speed-Up drop (`20× -> 10× -> 5× -> 3× -> 2× -> 1.5× -> 1×`) triggers on `spice_own / spice_first`, a sink with `2.30` pts/1k SpEq earns **`2.18×` more points inside every Speed-Up tier** than a sink with `1.056` pts/1k SpEq.

| Sink / Unit | Cost (`P / M / K / S`) | Points | `RawEff` (local smelt) | `Pts / 1k SpEq` | Compounding? | Strategic verdict for rank |
|---|---|---:|---:|---:|---|---|
| **`b1` Pig iron mine** | `P : K = 3.12 : 1` (`0 M, 0 S`) | `100%` PMK | **`100.0%`** | **`2.414`** | **Yes (forever)** | **#1 sink.** Zero smelt loss; best Speed-Up ratio in the game. |
| **`b5` Fusion plant** | `P : K = 2.29 : 1` (`0 M, 0 S`) | `100%` PMK | **`100.0%`** | **`2.300`** | Enables `b1/b3` | Direct Pig+Kry spend; powers mines with `0` Metal/Spice. |
| **`r1` Mining technology** | `P : K = 2.00 : 1` (`0 M, 0 S`) | `100%` PMK | **`100.0%`** | **`2.250`** | **Yes (+2% global)** | `100%` efficiency; hard-gated by `100`-day cliff past `L14`. |
| **`b3` Kryptonite mine** | `P : K = 1.64 : 1` (`0 M, 0 S`) | `100%` PMK | **`100.0%`** | **`2.175`** | **Yes (forever)** | **#2 sink.** Pairs with `b1+b5` at exact `~2.16:1` P:K, `0` Metal. |
| **`b2` Blast furnace** (building) | `P : K = 3.00 : 1` (`0 M, 0 S`) | `100%` PMK | `100.0%` | `2.400` | **Destroys points when run** | Building it earns points, but **running it destroys `-50%` of Pig's points** (`-41.7k` pts/d right now at `20×`!). Freeze at live `~L26–30`, keep OFF except minimal Metal buffer. |
| **`b11`–`b14` Warehouses** | `P : M = 5 : 2` (`0 K, 0 S`) | `100%` PMK | `77.8%` | `2.143` | Unlocks mine tiers | Build strictly JIT for `b1/b3/b5/r1` costs. |
| **`b17` Microsystem accel.** | `0 / 500k / 1M / 250k` (L1) | `750` (L1) | `75.0%` | `0.957` | Halves build times | Essential past `b1/b3 ~L42` (`b1 L50` drops `3,039d -> 47.5d` at `b17=10`), despite low `Pts/1k SpEq`. |
| **`b8` Research lab** | `M : S = 8 : 3` (`0 P, 0 K`) | `100%` PMK | `50.0%` | `0.645` | Cuts `r1/r2` time | Keep on a `337`-field colony (`L16 -> L20`) rather than the `269`-field Hub. |
| **`b4` Spice mine** | `M : K = 2.75 : 1` (`0 P, 0 S`) | `100%` PMK | `57.7%` | `1.308` | **`0` PMK pts** (unless Merchant) | **Freeze at fuel need (`L21–22`)** unless Merchant runs regularly; without Merchant, Spice earns `0` points while inflating `spice_own`. |
| **`s10` Spy probe** | `0 / 0 / 3k / 200` | `1.50` | **`100.0%`** | `1.250` | No (`27.0` pts/bh) | Fastest shipyard sink (`4.9×` `s16`); pure Kry overflow sink if Merchant absent; cannot spend Pig. |
| **`s14` Stealth bomber** | `0 / 40k / 60k / 10k` | `50.00` | `71.4%` | `1.087` | No | Best combat hull `RawEff`, poor Speed-Up ratio. |
| **`s8` Colony ship** | `10k / 20k / 15k / 8k` | `22.50` | `69.2%` | `0.993` | No | Only ship spending direct Pig (`22%`), worst Speed-Up ratio. |
| **`s3` Transmitter** | `0 / 25k / 25k / 0` | `25.00` | `66.7%` *(100% on raided M)* | `1.364` | **Raid utility** | **Best ship sink for raided Metal + Kry** (`0` Spice, invisible escape flight, doubles as raid cargo). |
| **`s11` Recycler** | `2k / 10k / 5k / 0` | `8.50` | `63.0%` | `1.417` | Debris utility | Best ship `Pts/1k SpEq`, low Pig absorption. |
| **`s16` Imperial starbase** | `0 / 3M / 2M / 500k` | `2,500` | **`62.5%`** | **`1.056`** | **No** | **Among the worst sinks for rank:** forces `2:1` smelting, eats `500k` zero-point Spice, burns Speed-Up cliffs `2.18×` faster than mines, and ties up `~720` fields in `b2/b4/b5/b12/b14`. |
| **`d1` Mortar** / **`d3` Ion cannon** | `0/2k/0/0` · `0/2k/8k/0` | `1.0` · `5.0` | `50.0%` · `83.3%` | `1.250` · `1.442` | No (**cannot flee**) | **Zero defenses spend raw Pig.** `d1` spends pure raided Metal (`0 K, 0 S`) if Merchant is absent, but defenses cannot escape and lose `30%` permanently when cracked. |
| **Merchant trade (`6:2.5:3:1`)** | `1 S -> 6 P` · `1 M -> 2.4 P` · `1 K -> 2 P` | **`+3.0 / +1.2 / +1.0` per 1k** | **`+∞ / +140% / +100%`** | **`0` net Spice change!** | Feeds `b1/b3/b5` | **Strict rank multiplier:** creates points out of Spice/Metal/Kry at **zero extra `spice_own`**, verified live (`99` trades, `23–24 Nov`). |

### 1.2 Live empire snapshot proof (`2026-11-30 00:54:34 UTC`)

On our live `14` planets (`r1=13`, `2,775 / 4,447` fields used):
- **Furnaces `100%` ON (`1×` / `20×`):** `979,571 PMK/h` (`11,755` pts/d) / `19.59M PMK/h` (`235,097` pts/d), generating `300,295` SpEq/h (`1×`).
- **Furnaces `0%` OFF (`1×` / `20×`):** **`1,153,355 PMK/h` (`13,840` pts/d, `+17.7%` more points!)** / **`23.07M PMK/h` (`276,805` pts/d)**, generating `288,709` SpEq/h (`-3.9%` less Spice-value).
- Running all `14` Blast furnaces today destroys **`-41,708` points/day (`-15.1%` of mine points)** while pushing us toward the `20× -> 10×` Speed-Up cliff faster.

### 1.3 Proposed Config Optimizer objective — rejected by the operator on 30 Nov

> **Rejected by the operator on `2026-11-30` (`02:10 UTC`, `#1488`):** the Config Optimizer stays tuned to Starbases in every mode (*"in any mode, the config optimizer should always be tuned to starbases"* and *"you are going to change only the planners"*). No `account_points` objective is added to `backend/planner/config_optimizer/`, not even as an option; the rejected draft spec below is kept for record only, and **Section 1.4** measures what keeping the Starbase-tuned optimizer costs in points.

Today `backend/planner/config_optimizer/_horizon_polish_moves.py` (`horizon_objective_score`) optimizes only `net_ships` (`outcome.net_ships_built` of `s16` over `15` years) or `end_rate` (`end_wk_rate` of `s16`), while `_horizon_rollout.py` and `horizon_sim.py` assume **constant `speedup_factor`**, **always-ON `2:1` smelting**, and **`s16` as the sole sink**. That objective caused Config Optimizer Run `#32` (`4,412 / 4,432` fields = `99.5%` full) to allocate **`~720+` fields (`16%` of the empire)** to `b2` (`avg L48.3`, `+301` levels above live), `b4` (`avg L38.1`, `+231` levels), plus extra `b5/b12/b14` to feed Imperial starbases.

**Rejected rank-objective proposal (`objective="account_points"` — NOT implemented):**
1. **Scalar score:** maximize **`total_account_points(H) = pts_initial + (P_spent + M_spent + K_spent) / 2,000`** over horizon `H` (default `5` or `10` years), with tie-breaker on `1×` end-of-horizon PMK production rate.
2. **Endogenous Speed-Up + `+1%/24h` renewal:** compute `spice_own(t) = spice_assets(t) + spice_eq(stock(t))` against `spice_first`, stepping tiers at `0.2% / 0.5% / 1% / 2% / 5% / 10%` and throttling `eff_fac` by the exact `+1%/24h` conservation law (Section 2.2).
3. **Demand-driven smelting (`b2`):** smelt Pig -> Metal **only** to cover `b11/b13/b17/b8/r2` Metal needs (and final-horizon overflow if field-capped); freeze `b2` and `b4` targets at live levels (reclaiming `~720` fields for `b1/b3/b5/b17`).
4. **Shipyard & Merchant sink:** spend surplus raided Metal + excess Kry into `s3`/`s10` (or convert surplus Spice/Metal/Kry -> `2.16:1` Pig:Kry during scheduled Space Pass 24h Merchant windows).

### 1.4 What the Starbase-tuned optimizer costs in points

Under the `30 Nov` ruling, Config Optimizer Run `#32` stays the hard cap for every field-using building (`b1` avg `45.9`, `b2` `48.3`, `b3` `43.1`, `b4` `38.1`, `b5` `46.9`, `b9` `7.1`, `b17` `3.9`, `r1=18`, `r2=16`) and only the **planner** changes (`rank` focus: demand-driven `b2`, no `s16` smelting, building order, optional Space Pass 24h Merchant `13d/yr`). Simulating the exact live `30 Nov` snapshot (`14` planets, G2 raids `85M/d` + debris `6.69M/d`, `16.52%` downtime, honest `+1%/24h` Speed-Up renewal) isolates what the Starbase-tuned targets actually cost in account points:

| Policy (all `14p`, G2 raids, `16.52%` dt, `+1%/24h` SU) | `1y` (M) | `2y` (M) | `5y` (M) | `10y` (M) | `Δ1y` vs `P4` | `Δ10y` vs `P4` | Pig smelted | Avg `b1/b2/b3/b17` @ 10y |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `P2` Growth `pb=30` (CO32 cap, `b2` ON, `s16`) | `46.6` | `60.7` | `96.8` | `154.6` | `-63.8%` | `-81.7%` | `42.5%` | `36.6 / — / 32.0 / —` |
| `P3` CO32 Full (`b2` ON, `s16`) | `64.1` | `91.6` | `170.5` | `314.3` | `-50.3%` | `-62.7%` | `69.3%` | `39.6 / — / 39.2 / —` |
| `P3-rank` interleaved `b2/b4` (`b2` OFF, `s3+s10`, no Merch) | `100.5` | `139.5` | `274.2` | `488.6` | `-22.0%` | `-42.1%` | `17.7%` | `42.9 / 43.1 / 40.9 / 3.9` |
| **`P3-rank` `b1/b3/b5` first, strict CO32 `b17=3.9` (no Merch)** | **`123.2`** | **`188.2`** | **`372.5`** | **`498.2`** | **`-4.4%`** | **`-40.9%`** | **`0.0%`** | `45.0 / 26.8 / 41.8 / 3.6` |
| `P3-rank` `b1/b3/b5` first, `b17` uncapped (CO32 mine caps only) | `124.2` | `195.1` | `404.7` | `833.1` | `-3.6%` | **`-1.2%`** | `0.1%` | `45.7 / 26.8 / 43.0 / 10.4` |
| **`P4` Unconstrained `Points-Opt` [BASE] (no Merch)** | **`128.9`** | **`199.5`** | **`416.5`** | **`843.2`** | `0.0%` | `0.0%` | `0.1%` | `46.0 / 26.8 / 45.4 / —` |
| `P3-rank` interleaved + **Merchant `13d/yr`** | `155.5` | `227.9` | `401.9` | `601.2` | `-3.8%`* | `-48.9%`* | `2.5%` | `44.8 / 42.3 / 41.1 / 3.9` |
| `P3-rank` `b1/b3/b5` first + **Merchant `13d/yr`** (strict `b17`) | `155.2` | `228.4` | `376.8` | `491.7` | `-4.0%`* | `-58.2%`* | `0.0%` | `45.1 / 26.8 / 41.8 / 3.6` |
| `P3-rank` `b1/b3/b5` first + **Merchant `13d/yr`** (`b17` uncapped) | `157.7` | `243.3` | `524.4` | `846.9` | `-2.4%`* | `-28.0%`* | `0.2%` | `45.9 / 26.8 / 43.1 / 9.4` |
| **`P4` + Merchant ONLY (`13d/yr`, no Spacia-wk/`2×`)** | **`161.6`** | **`252.9`** | **`553.2`** | **`1,176.2`** | `0.0%`* | `0.0%`* | `0.0%` | `47.5 / 26.8 / 45.6 / —` |

*\*Merchant rows compare against `P4 + Merchant ONLY (13d/yr)` (`161.6M / 1,176.2M`).*

**Three exact conclusions on what the Starbase-tuned Config Optimizer costs:**
1. **In Years `1–2`, keeping the Starbase-tuned Config Optimizer costs almost nothing (`-4.4%` at 1y / `-5.7%` at 2y: `123.2M / 188.2M` vs `128.9M / 199.5M`)** — **provided** the `rank` planner builds compounding `b1/b3/b5/b17/r1` ahead of `b2/b4`. Interleaving `b2/b4` early costs **`-22.7M` (`-18.4%`) at Year 1** and **`-48.7M` (`-25.9%`) at Year 2** without Merchant because `b4` (`M:K=2.75:1`) forces `17.7%` smelting and `b2` absorbs Pig+Kry into idle furnace capacity. *(With Merchant active, `b4` Spice converts `1:6` so both reach `~155M` at 1y, within `4%` of unconstrained `P4 + Merch`.)*
2. **In Years `5–10` (without Merchant), almost the entire `-40.9%` gap (`498.2M` vs `843.2M`) comes from Run `#32`'s `b17=3–4` cap — NOT from its `b1/b3` mine caps!** Run `#32` was solved at constant `20×` Speed-Up and therefore capped `b17` at `3–4` on `12/14` colonies; once real `+1%/24h` Speed-Up decays toward `1×`, Run `#32`'s top steps take `665–8,931` days (`1.8–24.5` years) each (`32–138` years per colony total), stranding `395B` Pig + `157B` Kry unspendable in warehouses. Isolating CO32's mine caps with uncapped `b17` recovers **`833.1M` (`98.8%` of `P4`, costing only `-10.1M` / `-1.2%` over 10 years!)** — meaning simply **re-running the same Starbase-tuned Config Optimizer** once live Speed-Up steps down (`20× -> 5× -> 2× -> 1×`) eliminates the `b17` wall without ever changing the CO objective.
3. **With Merchant (or multi-galaxy raids) past Year `5`, CO32's `~720` reserved Starbase fields genuinely bind:** higher income hits CO32's `b1=45.9 / b3=43.1 / r1=18` ceilings around Year `5–6`, capping `P3-rank + Merch` (even with uncapped `b17`) at `846.9M` vs `1,176.2M` (`-28.0%`, `-329.3M`) at Year 10. That `-28%` post-Year-5 ceiling is the exact long-run price of keeping the empire on the Starbase-optimal configuration so it can switch back to Starbases at full speed.

---

## Part 2 — Fastest honest path for points (`1 / 2 / 5 / 10` years)

### 2.1 Policy comparison (`14` live planets, G2 raids `85M/d` + normal debris `6.69M/d`, live `16.52%` downtime)

All rows share identical starting state (`30 Nov 00:54 UTC`, `1.616M` pts, `spice_own = 1.363B`, `spice_first = 7.955T`, `r1=13` with `L14` `11.75d` left, `4,447` live fields). **"Honest `1%/d` SU"** enforces the server's `+1%/24h` Speed-Up renewal rule; **"Continuous SU"** is the optimistic upper bound assuming Speed-Up never lapses inside a tier.

| Policy | `1y` (M) | `2y` (M) | `5y` (M) | `10y` (M) | Avg `b1 / b3` @ 10y | `r1 / b8` @ 10y | Capped planets | Pig smelted | Unspent stock @ 10y (`P/M/K/S`, B) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `P1` Starbases (`pb=14`, `b2` 100%, `s16`, `1%/d` SU) | `31.7` | `43.1` | `73.8` | `122.8` | `34.0 / 29.0` | `17 / 16` | `0 / 14` | `39.6%` | `196 / 0 / 75 / 45` |
| `P2` Growth `pb=30` (CO32 cap, `b2` 100%, `s16`, `1%/d` SU)* | `46.6` | `60.7` | `96.8` | `154.6` | `36.6 / 32.0` | `17 / 16` | `0 / 14` | `42.5%` | `239 / 0 / 82 / 40` |
| `P2b` Growth `pb=30` + `s16+s10` (steelmanned Kry sink) | `51.8` | `69.7` | `117.1` | `193.4` | `36.6 / 31.9` | `17 / 16` | `0 / 14` | `42.4%` | `235 / 0 / 0 / 35` |
| `P3` CO Run `#32` Full (`15y s16` targets, `b2` 100%, `s16`) | `64.1` | `91.6` | `170.5` | `314.3` | `39.6 / 39.2` | `18 / 16` | `0 / 14` | `69.3%` | `2.7 / 0 / 85 / 62` |
| `P4-b2on` `Points-Opt` mines + `b2` 100% + `s16` | `75.3` | `107.2` | `201.5` | `374.8` | `41.1 / 40.6` | `20 / 18` | `1 / 14` | `64.0%` | `1.5 / 0 / 89 / 24` |
| **`P4` `Points-Opt [BASE]` (`b2` off, `s10+s3`, `1%/d` SU)** | **`128.9`** | **`199.5`** | **`416.5`** | **`843.2`** | **`46.0 / 45.4`** | **`21 / 19`** | **`1 / 14`** | **`0.1%`** | `12.5 / 55.4 / 51.8 / 62.0` |
| `P4-stop180d` Stop mines `180d` early (flushes stock to `s3`) | `128.9` | `199.5` | `416.5` | `870.2` | `45.9 / 45.4` | `21 / 19` | `1 / 14` | `0.2%` | `64.2 / 0 / 0 / 61.4` |
| `P4-stop1y` Stop mines `1y` early | `128.9` | `199.5` | `416.5` | `841.5` | `45.6 / 45.4` | `21 / 19` | `1 / 14` | `0.4%` | `117.7 / 0 / 0 / 60.7` |
| `P4-stop2y` Stop mines `2y` early | `128.9` | `199.5` | `416.5` | `774.3` | `45.6 / 44.7` | `21 / 18` | `1 / 14` | `0.6%` | `238.6 / 0 / 0 / 57.3` |
| `P4-inf` `Points-Opt` **UNLIMITED fields** | `129.4` | `196.7` | `419.8` | `870.5` | `46.3 / 46.0` | `21 / 19` | `0 / 14` | `0.1%` | `4.1 / 48.6 / 40.3 / 62.1` |
| `P4-solar` `Points-Opt` + Solar cells `s9` (no `b5`)** | `137.7` | `207.6` | `446.0` | `955.7` | `46.9 / 46.6` | `21 / 19` | `1 / 14` | `0.1%` | `6.8 / 36.6 / 55.5 / 57.4` |
| `P4-cont` `Points-Opt` **Continuous SU (upper bound)** | `185.1` | `345.5` | `821.4` | `1,632.3` | `48.1 / 46.4` | `21 / 19` | `1 / 14` | `0.0%` | `49.5 / 47.8 / 2.8 / 56.9` |
| `P3-cont` CO Run `#32` Full **Continuous SU** | `95.7` | `153.7` | `313.2` | `571.7` | `41.8 / 40.6` | `18 / 16` | `0 / 14` | `67.6%` | `7.1 / 0 / 144 / 73` |

*\*Independent cross-check:* `P2` gives **`46.6M`** pts at Year 1, matching Page 20's realistic pessimistic `~14,098 SB/yr` (`~50M` pts) and Page 21's CO-capped `48.5M` pts (`ae9e1392c`) within `4%`.
*\*\*Solar cells caveat:* `s9` adds `+112.5M` (`+13.3%`) at 10y by redirecting `b5` Pig+Kry into mines, but `s9` sits in orbit and can be shot down by attackers (`0` defense on colonies).

**Three structural lessons from the policy table:**
1. **How long to keep building mines — NEVER stop early for points:** Unlike a Starbase horizon (where stopping mines `1–2` years early maximizes ship count), **every Pig+Kry spent on a mine earns `100%` of its PMK as points immediately**, whereas diverting Pig+Kry to ships forces `2:1` smelting (`-33%` to `-38%` loss) and leaves `118B–239B` unsmeltable Pig idle when `b2` is small (`P4-stop1y = 841.5M`, `P4-stop2y = 774.3M`). The only reason `P4-stop180d` (`870.2M`) edged `P4` (`843.2M`) is flushing the `55B M + 52B K` (`~53M` pts) of raided Metal+Kry still sitting in `P4`'s warehouses on Day 3,652. **Rule:** keep building `b1/b3/b5` until a building's own build time exceeds `H - t`; flush only leftover raided Metal+Kry at the horizon edge.
2. **What Config Optimizer's field limits cost (see §1.4 for the full planner-only breakdown):** Running `CO Run #32` under Starbase smelting (`P3`, `b2` ON + `s16`) costs **`-528.9M` pts (`-62.7%`) at 10 years** vs `P4`. Switching ONLY the planner to `rank` (`b2` OFF, `b1/b3/b5` first) inside CO32's Starbase caps recovers **`95.6%` of `P4` at Year 1 (`123.2M`) and `94.3%` at Year 2 (`188.2M`)**, and once `b17` is updated at lower live Speed-Up, CO32's mine caps cost only `-1.2%` (`-10.1M`) over 10 years without Merchant (or `-28.0%` with Merchant once the `~720` reserved Starbase fields bind past Year 5). On unconstrained `Points-Opt`, freezing `b2` and `b4` uses only **`3,956 / 4,447` fields** at Year 10 (only the `269`-field Hub `#PP` caps in Year 1; all `13` colonies stay uncapped past Year 20!): comparing `P4` (`843.2M`) vs `P4-inf` (`870.5M`), **live fields cost only `-27.3M` pts (`-3.1%`) over 10 years**.
3. **Why `P4` beats `P4-b2on` by `2.25×` (`843M` vs `375M`):** Pure isolation of smelting + `s16` vs direct Pig+Kry reinvestment on the exact same planets, mines, and raids.

### 2.2 Speed-Up cliffs and the exact `+1%/24h` renewal conservation law

With live `spice_first = 7,955,191,062,826` (`7.955T`), the Speed-Up cliffs fall at:

| Speed-Up tier | `spice_own` threshold (`%` of `7.955T`) | Points reached if spent on `s16` (`1.056` pts/1k Sp) | Points reached if spent on `b1/b3/b5` (`~2.25` pts/1k Sp) | `P4 [BASE]` cliff date | `COMBO-2` cliff date |
|---:|---:|---:|---:|---:|---:|
| **`20× -> 10×`** | `15.91B` (`0.2%`) | `16.8M` | **`35.8M`** (`2.13×`) | Day `40` | Day `20` |
| **`10× -> 5×`** | `39.78B` (`0.5%`) | `42.0M` | **`89.5M`** | Day `115` | Day `55` |
| **`5× -> 3×`** | `79.55B` (`1.0%`) | `84.0M` | **`179.0M`** | Year `1.22` | Day `114` |
| **`3× -> 2×`** | `159.10B` (`2.0%`) | `168.0M` | **`358.0M`** | Year `3.18` | Day `235` |
| **`2× -> 1.5×`** | `397.76B` (`5.0%`) | `420.0M` | **`895.0M`** | Year `8.31` | Year `1.66` |
| **`1.5× -> 1×`** | `795.52B` (`10.0%`) | `840.1M` | **`1,789.9M`** | Year `15.27` | Year `3.30` |

**The `+1%/24h` Renewal Conservation Law (`REQ-ECO-011`, verified live `23 Nov`):** Speed-Up lasts `24` hours and renews only when account points grow by `+1.0%`. Let $m_1$ be `1×` daily fractional mine growth ($\text{pts}_{1\times}/\text{pts}$) and $e_1$ be external daily fractional growth (raids + debris + Merchant, independent of Speed-Up $F$). Each `1` ON-day earns $F m_1 + e_1$. Whenever $F m_1 + e_1 < 0.01$, Speed-Up expires after `24 h` and stays OFF (`1×`) for $t_{\text{off}} = (0.01 - F m_1 - e_1)/(m_1 + e_1)$ days until `+1%` is earned again. **No spend-banking trick can beat this conservation law** (overshooting `+1%` mid-window only wastes remaining hours):

$$p_{\text{on}}^{\max} = \min\!\left(1,\;\frac{m_1 + e_1}{0.01 - (F - 1)\,m_1}\right), \qquad F_{\text{eff}} = 1 + (F - 1)\,p_{\text{on}}^{\max}$$

- **Impact on `P4 [BASE]`:** Even while sitting inside the `5×` tier at Year 1 (`129M` pts, `m_1 = 0.00089`, `e_1 = 0.00023`), `F_eff` collapses to **`1.70×`**; at Year 2 (`3×` tier), **`1.19×`**; at Year 5 (`2×` tier), **`1.055×`**. Ignoring `+1%/24h` renewal (`P4-cont = 1,632M`) **overstates 10-year mine-only points by `1.94×`!**
- **Wait-vs-build verdict around cliffs:** Holding resources unspent to stay below a cliff **never helps**, because `spice_own` counts **both** spent assets **and** unspent stock (`10-wiki-review.md:71`). The only way to stretch every Speed-Up tier is maximizing `Pts / 1k SpEq` (`b1/b3/b5` over `s16`), and high raid income $e_1$ directly buys extra ON-days inside `5×/3×/2×`!

### 2.3 Exact growth law (slow power law, not exponential)

Exact catalog mine scaling (`L = 20..80`): cost scales as $\alpha^L$ with **$\alpha = 1.510$** exact; output scales as $L \cdot \beta^L$ with **$\beta = 1.150$** exact. Under continuous full reinvestment at constant multiplier (`1×`), unconstrained cumulative points follow an **asymptotic power law**:

$$P(t) \propto t^{\gamma_\infty}, \qquad \gamma_\infty = \frac{\ln(\alpha)}{\ln(\alpha / \beta)} = \frac{\ln(1.51)}{\ln(1.51 / 1.15)} = \mathbf{1.513}$$

Real empirical power-law slopes $\gamma = \ln(P_b / P_a) / \ln(t_b / t_a)$ from the discrete-event simulations:

| Path | `1 -> 2y` | `2 -> 5y` | `5 -> 10y` | `10 -> 20y` | `20 -> 30y` | `30 -> 40y` | Why the slope is below `1.513` |
|---|---:|---:|---:|---:|---:|---:|---|
| `P4 [BASE]` (`1%/d` SU, `14p`) | `0.630` | `0.803` | `1.020` | `1.243` | `1.395` | `1.388` | Years `1–5` crushed by `20× -> 1.5×` cliff drops; converges toward `~1.45` at `1×` until colonies begin capping (`6/14` capped by Y40). |
| `COMBO-1 Realistic` (`15p`) | `0.879` | `1.003` | `1.103` | `1.163` | `1.224` | `1.223` | Constant external raids scale linearly ($\gamma = 1.0$), pulling the blended exponent down toward `1.1–1.2`. |
| `COMBO-2 Strong` (`17p`) | `0.984` | `1.032` | `1.127` | `1.152` | `1.218` | `1.189` | Hits `1×` by Year `3.3`; large external raid+Alien base makes growth nearly linear (`~1.13`) over `1–10` years. |

---

## Part 3 — Lever-by-lever gains (`(a)` through `(g)`) and combined stacks

**Baseline for every row (`BASE` = `P4`):** `Points-Opt`, `14` live planets (`4,447` fields), G2 normal Spacia raids (`85M/d`) + normal debris (`6.69M/d`), measured last-7d downtime (`16.52%`), natural research (`r1 14->21, r2 13->16, b8 16->19`), honest `+1%/24h` Speed-Up renewal, no Pioneer UP spend yet, no `×5` / recurring events / Merchant. Every lever below changes **only** that lever unless marked `COMBO`.

| Lever | Scenario | `1y` (M) | `Δ1y` (M) | `5y` (M) | `Δ5y` (M) | `10y` (M) | `Δ10y` (M) | `Δ10y %` | Status / Grounding |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| **BASE** | `P4` (`14p`, G2 raids, `16.52%` dt, `1%/d` SU) | **`128.9`** | — | **`416.5`** | — | **`843.2`** | — | — | Measured baseline |
| **(a1)** | Pioneer `2,250 UP`: **15th planet (`1,200 UP`, d30) + `+30` fields/p (`900 UP`)** | `131.8` | `+3.0` | `440.5` | `+24.0` | `900.7` | **`+57.5`** | `+6.8%` | Measured shop/event |
| *(a1 split)* | 15th planet ONLY (`1,200 UP`) / `+30` fields ONLY (`900 UP`) | `132.6` / `129.4` | `+3.8` / `+0.6` | `433.8` / `419.9` | `+17.3` / `+3.4` | `893.0` / `862.8` | `+49.8` / `+19.6` | `+5.9%` / `+2.3%` | Confirms planets first |
| **(a2)** | Pioneer + `30%` UP lab -> **16th (Y1.6), 17th (Y3.3) + `+90` fields** | `131.8` | `+3.0` | `450.5` | `+34.1` | `977.6` | **`+134.4`** | `+15.9%` | Assumed lab rate (`~750 UP/yr`) |
| **(b1)** | All-8G Spacia (`367`): **long flights from G2** (`20%` cap, `+445M/d`, `+2,600 s3`) | `167.0` | `+38.1` | `676.3` | `+259.8` | `1,402.3` | **`+559.1`** | `+66.3%` | Coord-exact; capture assumed |
| **(b2)** | All-8G Spacia (`367`): **`2 [RK]` G5+G7, conservative `15%` cap** (`+312M/d`) | `153.4` | `+24.5` | `594.5` | `+178.0` | `1,226.3` | **`+383.1`** | `+45.4%` | Conservative competition |
| **(b3)** | All-8G Spacia (`367`): **`2 [RK]` / distant col, G2-parity `31%` cap** (`+736M/d`) | `195.3` | `+66.5` | `844.8` | `+428.3` | `1,750.3` | **`+907.2`** | `+107.6%` | Parity with live G2 `31%` |
| **(c1)** | Yellow inactives (`347` pl / `117` players): conservative (`+30M/d`) | `133.3` | `+4.4` | `423.6` | `+7.1` | `876.3` | **`+33.1`** | `+3.9%` | **93.4% unspied (assumed)** |
| **(c2)** | Yellow inactives: mid (`+100M/d`) | `140.6` | `+11.8` | `465.6` | `+49.1` | `964.0` | **`+120.8`** | `+14.3%` | Assumed sustained yield |
| **(c3)** | Yellow inactives: upper (`+250M/d`) | `148.4` | `+19.5` | `559.0` | `+142.5` | `1,153.4` | **`+310.2`** | `+36.8%` | Optimistic upper bound |
| **(d1)** | Debris: Rubblefields 1-in-4 wk modest (`+6M/d` annualized) | `129.8` | `+0.9` | `416.4` | `-0.1`* | `846.7` | **`+3.5`** | `+0.4%` | Measured `27–28 Nov` |
| **(d2)** | Debris: Rubblefields 1-in-4 wk aggressive (`+20M/d` annualized) | `130.6` | `+1.8` | `416.8` | `+0.3` | `868.5` | **`+25.4`** | `+3.0%` | Includes own-planet giants |
| **(e0)** | **Research FROZEN** at `r1=14, r2=13` *(inverse = value of natural `(e)`)* | `126.1` | `-2.8` | `389.5` | `-27.0` | `783.3` | **`-59.9`** | `-7.1%` | Natural `r1->21` = **`+59.9M`** |
| **(e1)** | Research + hypothetical `4×` SuperComp/Researcher (`>100d` -> `r1=24`) | `130.5` | `+1.7` | `432.8` | `+16.4` | `880.0` | **`+36.8`** | `+4.4%` | Hypothetical (`100d` wall) |
| **(f1)** | Held `×5` 24h (`16 Dec`) — **Outcome 1** (multiplicative on `20×`) | `129.8` | `+1.0` | `419.3` | `+2.8` | `844.2` | **`+1.0`** | `+0.1%` | **Stacking UNMEASURED** |
| **(f2)** | Held `×5` 24h (`16 Dec` or held to Y10) — **Outcome 2** (additive `+4×` of `1×`) | `128.9` | `+0.0` | `416.5` | `+0.0` | `843.2` | **`+0.1`..`+1.0`** | `<0.1%` | Hold to `1×` if Outcome 2 |
| **(f3a)** | Recurring events (**NO Merchant**): Spacia wk (`1/4`) + SpacePass `2×` (`13d/y`) | `135.9` | `+7.0` | `437.8` | `+21.3` | `917.9` | **`+74.7`** | `+8.9%` | Measured Spacia wk + pass |
| **(f3b)** | Recurring events **+ SpacePass 24h Merchant (`13d/y`, Spice/M/K -> P/K)** | `176.8` | `+47.9` | `638.9` | `+222.4` | `1,367.9` | **`+524.7`** | **`+62.2%`** | Verified `6:2.5:3:1` live |
| **(f4)** | `(f3b)` **+ Post-25M Alien Boss/Holes (`+70M` Spice/d -> Merchant)** | `219.5` | `+90.6` | `902.2` | `+485.8` | `1,926.4` | **`+1,083.2`** | **`+128.5%`** | **Post-25M payout UNMEASURED** |
| **(g1)** | Uptime: `16.52% -> 3.0%` downtime *(on BASE / on COMBO-1 / on COMBO-2)* | `132.4` | `+3.5` | `413.8`* | `+7.9`* | `859.2` | **`+16.0`** *(+299 / +655)* | **`+1.9%`** *(+11–13%)* | Measured `23–30 Nov` gates |
| **COMBO-1** | **Realistic stack** (`a1 + b2[15%] + c1[30M] + d1 + f1 + f3b + g1`) | **`303.3`** | `+174.5` | **`1,398.3`** | `+981.8` | **`2,986.2`** | **`+2,143.1`** | **`+254.2%`** | Verified mechanics only |
| **COMBO-2v** | **Strong (verified mechanics only, NO Alien boss)** (`a2 + b3 + c2 + d2 + f1 + f3b + g1 + 10% Synth`) | **`473.9`** | `+345.0` | **`2,413.8`** | `+1,997.3` | **`5,332.6`** | **`+4,489.4`** | **`+532.4%`** | Zero unmeasured Alien |
| **COMBO-2** | **Strong + Post-25M Alien Boss** (`COMBO-2v + f4`) | **`525.7`** | `+396.8` | **`2,676.7`** | `+2,260.2` | **`5,827.7`** | **`+4,984.5`** | **`+591.2%`** | Ceiling (`1%/d` SU) |
| **COMBO-2-C** | `COMBO-2` under **Continuous SU** (upper bound) | `570.9` | `+442.0` | `2,858.8` | `+2,442.4` | `5,980.7` | `+5,137.5` | `+609.3%` | Only `+2.6%` above `1%/d`! |
| **COMBO-2-G** | `COMBO-2` with `pitbull` growing (`+1.05B Sp/d`, pushes cliffs out) | `523.0` | `+394.1` | `2,707.0` | `+2,290.5` | `5,827.7` | `+4,984.5` | `+591.2%` | Negligible `<0.5%` shift |

*\*Checkpoint stock timing note:* In `(g1)` on BASE at Year 5, `413.8M` booked + `33.5M` unspent PMK in warehouses = `447.3M` vs BASE's `416.5M + 22.9M = 439.4M` (`+7.9M` true gain; one mine wave clicked just after Day 1,826).

### 3.1 Lever `(a)` — Pioneer Path (`2,250 UP`) and ongoing Urplasma extraction

- **Measured facts:** `meta[universe_status]` confirms Pioneer Path pays **`250 + 500 + 500 + 1,000 = 2,250` UP** through `2026-12-31`; shop prices (`shop_inspect`, Page 16) are **`1,200` UP** for `+1` colony (`0/3`, max `17` planets) and **`300` UP** for `+10` fields on every planet (`0/20`, max `+200`/planet).
- **Optimal spend (`2,100 / 2,250 UP`):** **15th planet (`1,200 UP`, `+49.8M` pts at 10y)** first, then **`+30` fields across all 15 planets (`900 UP`, `+19.6M` alone, `+57.5M` combined)** — confirming the operator's standing "planets first, then fields" rule (`16-understand-the-game-by-31-december.md:181`).
- **Ongoing `30%` lab Urplasma extraction (`10 UP / 24–48 h` = `~700–1,000 UP/yr`):** unlocks the **16th planet (`~Y1.6`)** and **17th planet (`~Y3.3`)**, lifting 10-year gain to **`+134.4M` (`+15.9%`)** on Base and compounding even faster post-Year 10. **Bonus synergy with Lever `(b)`:** settling the 15th/16th normal planets in **G5 and G7** eliminates inter-galaxy haul-back (see `(b)` below).

### 3.2 Lever `(b)` — Raids on Spacia across all 8 galaxies (`367` live Spacia)

**Measured database inventory (`galaxy_slots`):** **`367` live Spacia** (`G1:42, G2:38, G3:48, G4:48, G5:50, G6:51, G7:45, G8:45`), of which only `38` (`100%` in G2) have ever been spied. Spied mines (`n=93`) run `b1=b2=b3=b4` `L19..50` (median `38`, p75 `44`, max `50`). Post-event regeneration measured across `n=43` consecutive spy pairs (`27–30 Nov`) is **median `5.71M/d`, mean `7.22M/d` (`81%` PMK, `19%` Spice)** — a `97.4%` match to catalog `1×` net production (`5.86M/d` median). Universe-wide gross Spacia output is **`~2.10–2.65B/day`** before competition. Our G2 capture (`~85M/d` normal, `~250M/d` Spacia-Raid week) represents **`31.0%`** of G2's `274M/d` output.

**Exact coordinate-level deployment audit** (`REQ-FLT-014` flight law `1000 * F / sqrt(speed)`, `estimate_escape_fuel_spice` with Fleeter T2 `-15%` fuel, `s3` cargo `250k`, live `r5=14` + Fleeter T2 `+2` = eff `r5=16` [`speed = 18,200`]; raw `r5=14` [`16,800`] also shown):

| Deployment (all `367` Spacia unless noted) | Targets | Mean / Max `s3` RT (`h`) | `>24h` OW? | Gross Loot (`M/d`) | Fuel (`M/d` Spice) | Peak Fleet Slots | Total `s3` Needed | Gal Views (`/d`) | Spy+Fleet Views (`/d`) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **1. G2 only (status quo, `1.5` hits/d, `31%` cap)** | `38` | `7.52 / 13.34` | `0` | `85.0` | `0.09` | `24.1` | `156` | `57.1` | `180.5` |
| **2. G1–G3 from G2 (`1.0` hit/d, `31%` cap, `0` `[RK]`)** | **`128`** | **`6.58 / 13.34`** | `0` | **`286.3`** | **`0.32`** | **`47.3`** | **`458`** | `171.4` | `448.0` |
| **3a. All 8G: long flights from G2 (`1.0`/d, `31%`, eff `r5=16`)** | `367` | `18.20 / 37.06` | `0` | `820.9` | `2.73` | **`375.7`** | `3,632` | `457.1` | `1,284.5` |
| **3b. All 8G: long flights from G2 (`1.0`/d, raw `r5=14`)** | `367` | `18.94 / 38.58` | `0` | `820.9` | `2.73` | `391.0` | `3,781` | `457.1` | `1,284.5` |
| **4a. All 8G: Hub + `2 [RK]` G5+G7 + haul (`1.0`/d, `31%`)** | `367` | **`6.60 / 13.34`** | `0` | `820.9` | `3.21` | `140.4` | `3,915` | `457.1` | `1,284.5` |
| **4d. All 8G: Hub + `2 [RK]` G4+G7 + haul (`1.0`/d, `31%`)** | `367` | **`6.58 / 13.34`** | `0` | `820.9` | `3.20` | `139.3` | `3,903` | `457.1` | `1,284.5` |
| **4b. All 8G: Hub + `2 [RK]` G5+G7 + haul (`2.0`/d, `31%`)** | `367` | `6.60 / 13.34` | `0` | `820.9` | `3.32` | `276.7` | `4,061` | `457.1` | `2,202.0` |
| **4e. All 8G: Hub + normal col in G5+G7 (`0` haul-back)** | `367` | **`6.60 / 13.34`** | `0` | `820.9` | **`0.93`** | `136.3` | **`1,318`** | `457.1` | `1,284.5` |

**Four concrete operational discoveries from this table:**
1. **G1 + G3 (`90` Spacia) are CLOSER than G2 itself (`REQ-FLT-014`):** `1` galaxy away (`F = 1,500`) takes exact **`3.09 h` OW (`6.18 h` RT)** regardless of system, whereas intra-galaxy mean distance (`100` systems, `F = 1,740`) takes **`3.58 h` OW (`7.17 h` RT)** and opposite-side G2 (`200` systems) takes **`6.67 h` OW (`13.34 h` RT)**. Expanding from G2 (`38`) to **G1–G3 (`128` Spacia, `3.4×` targets)** requires **zero `[RK]` colonies**, only **`47` peak slots** (vs `141` live slots across our `14` G2 planets), **`458` `s3`** (we already own `710`), and **`0.32M` Spice/d** fuel!
2. **Hard `[RK]` slot & haul-back limits (`b10` doubling wall):** While `2 [RK]` in `G4/G5 + G7` cut average RT from `18.2h -> 6.6h` (preserving hit freshness against competing raiders and despawns — `1.7%` despawn `<6h` vs `10%` `6–24h`) and cut total slots `2.7×` (`376 -> 140`), **two real game constraints bind `[RK]`**:
   - **`b10` Flight base doubles in cost every level** (`b10 L14 = 16.4M M`, `L18 = 262M M`, `L20 = 1.05B M`, `L22 = 4.19B M`). One `[RK]` realistically caps at **`16–20` slots** (`~32` raid slots across `2 [RK]` vs `66` avg slots needed for `1` hit/d across all `239` G4–G8 Spacia — meaning `2 [RK]` alone can hit the **top `~115` richest Spacia in G4–G8** once/day, while our `14` G2 planets cover G1–G3 plus overflow).
   - **`[RK]` forbids warehouses (`b11..b14`) and refuses `STATION` flights (`10-wiki-review.md:86`, `03-buildings-and-research.md:13`):** raiding ships must arrive with the `COLONIZE` flight or be built locally via `b9`, and loot must still be hauled `3–5` galaxies back to G2 (`~2,600` extra haul `s3` + `2.3M/d` haul fuel).
3. **Why distant normal colonies (`4e`) beat `[RK]` long-term:** Settling the **15th and 16th Urplasma planets** in **G5 and G7** (instead of G2) lets them spend local Spacia loot straight into their own `100%`-efficiency mines (`0` haul-back -> `1,318` total `s3`, `0.93M/d` fuel), while pairing them with `2 [RK]` doubles local slot capacity. *(Trade-off: distant normal colonies lose intra-G2 mutual escape-save proximity and cheap Hub loans.)*
4. **Anti-bot trigger coupling (Page 17):** Scaling `38 -> 367` Spacia multiplies `SPY` + fleet opens **`7.1×`** (`180 -> 1,285/d`) and galaxy views `8×` (`57 -> 457/d`). Page 17 proved `SPY` on `internalFleet` triggers anti-bot checks **`12.7×` more often** (`10.31` vs `0.81` checks per `1,000` opens). Full 8-galaxy raiding therefore **requires low-probe reconnaissance discipline** (re-spying high-yield Spacia on `12–24h` cadence instead of every wave, and keeping `SPY` off `23:00–06:00 UTC` night lull) or Lever `(g)` uptime collapses.

### 3.3 Lever `(c)` — Yellow inactive players (`347–348` planets / `117–118` players across G1–G8)

- **Exact rules (`REQ-FLT-010`, `REQ-FLT-012`) and live AZ anomaly:** Wiki rules exempt yellow inactives (`>7` days offline) from Attack Zone (`AZ`), the `3/24h` Bash cap (verified live: `37` hits on `02:400:05`, `12/day` on `02:266:08`), the `24h` outbound flight cap, and virulent-attack penalties. **Live exception (`#1478`):** `Frostedshot` (`02:121:03/04`, `yellow` across `25` scans) was server-refused `10` times with `"outside your attack zone"` even at AZ 9 — proving some yellow accounts remain AZ-protected (our DOM parser does not yet distinguish `(i)` `7d` vs `(iii)` `28d+` tags or target points).
- **What is measured (`#1478` audit + PG `galaxy_slots`/`spy_reports`):** `347–348` yellow non-Spacia planets (`117–118` players across G1–G8: `G1:42, G2:24, G3:59, G4:42, G5:36, G6:44, G7:54, G8:47`). Only **`23` (`6.6%`)** have ever been spied (`14` in the last 7d = `37.45M` raw stock), and **the apparent riches collapse under `raid_risk.py`**: **`9 / 14` recent reports (`33.55M`) plus the `72.90M` outlier `02:156:07` hid fleet & defence (`"ships": false`, probe shot down -> strictly blocked for raids!)**, leaving only **`5 / 14` non-hidden recent targets totaling `3.91M`** (`02:203:08` `3.24M` with `1` `d11` shield dome, plus `4` undefended targets totaling `0.67M`).
- **What is UNKNOWN (do not inflate):** (1) `93.4%` (`324+`) of inactive planets are unspied; (2) zero repeat-spy regeneration pairs exist in PG; (3) unknown share of hidden-defence / AZ-refused targets and unknown competition across G1–G8. Treating `(c)` conservatively at **`+30M/d` (`+33.1M` pts / `+3.9%` at 10y)** across all 8 galaxies is already a realistic upper-middle expectation until G1–G3 probing measures clean-undefended yield (`#1478` estimates `~3–8.5M/d` in G2 and `~5.7–15.0M/d` clean in G1–G3); `+100M/d` (`+120.8M`) and `+250M/d` (`+310.2M`) remain optimistic upside bounds.

### 3.4 Lever `(d)` — Debris (normal weeks vs Rubblefields 1-in-4 weeks)

- **Measured (`recycle_reports`):** Normal weeks (`19–26 Nov`, 8 days) averaged **`6.69M/d`** (`5.89M` PMK/d, `3.0k` pts/d). Rubblefields week (`27–28 Nov`, 1 in 4 weeks) yielded `11.9–18.5M/d` in bot reports plus `~63M` of own-planet giant rubblefields (`Page 17`).
- **10-year impact:** Annualized over the 4-week rotation, Rubblefields adds **`+6M/d` (`+3.5M` pts / `+0.4%` at 10y)** modestly or **`+20M/d` (`+25.4M` pts / `+3.0%` at 10y)** if aggressively harvested every 4 weeks. Helpful in Month 1–3; minor over 10 years.

### 3.5 Lever `(e)` — Research (`r1`, `r2`, engines, `b8`, and the `100`-day cliff)

- **The `100`-day Speed-Up wall (`backend/core/catalog/formulas.py:181`):** Speed-Up divides research time **only** when `base_time_s <= 100` days (`8,640,000 s`). Above `100` days, duration is strictly `base_time_s / b8_level` — **completely unboosted by `20×` Speed-Up and unboosted by `b17`**.
  - **`r1` Mining tech:** crosses `100d` at **`L14`** (`base = 197.5d` -> `12.3d` at `b8=16`). Every subsequent level doubles: `L17 = 98.8d`, `L18 = 197.5d`, `L19 = 395d`, `L20 = 790d` (`2.16y`), **`L21 = 1,580d` (`4.33y` at `b8=16`, `3.46y` at `b8=20`)**, **`L22 = 3,160d` (`8.65y` at `b8=16`, `6.92y` at `b8=20`)**!
  - **`r2` Energy tech:** crosses `100d` at **`L14`** (`base = 173.8d`); reaches `L16–18` over 10y.
  - **Engines (`r5` Diffusion / `r6` Warp):** `r5` crosses `100d` at `L14`, `r6` at `L11`. Because flight time scales as $1/\sqrt{\text{speed}}$ (`s3` drops only `-3.9%` from `r5=16 -> 18` while `r5 L15..18` burn months of lab time), pushing engines above `r5=14` (`eff 16` with Fleeter T2) is **strictly worse than keeping `r1` Mining tech running nonstop**.
- **Value of research:** Natural `r1 14 -> 21` + `r2 13 -> 16` + moving primary `b8` off the `269`-field Hub onto a `337`-field colony (`b8 -> 19–20`) is worth **`+59.9M` pts (`+7.1%`)** at 10 years vs freezing research (`e0`).
- **How U31 veterans reached `r1=30` (`805M` pts alone, `universe_research_max`):** `base_time(r1 L30) = 12.95M` days (`1,772` years at `b8=20`!). Reaching `L25–30` requires **Super Computers** (`b8 >= 15`, `100M` Metal/unit + Spice burn, currently untouched by operator policy), **The Researcher** specialization daily speed-up, **Emblem shop research cuts**, and 15+ years of universe age. Even a hypothetical `4×` research accelerator reaching `r1=24` (`e1`) adds only `+36.8M` (`+4.4%`) over 10 years.

### 3.6 Lever `(f)` — Held `×5` 24h item (`enableProd=195721`) and recurring events

- **Held `×5` 24h item (stacking check STILL UNMEASURED — `meta[economy_stacking_state]` has `prod_left=null`, `INCONCLUSIVE`):**
  - **Outcome 1 (multiplicative on `20×`, activated `16 Dec` prepared):** earns `+~4.4B` PMK (`+2.2M` immediate points) — huge for a 31-December Starbase sprint (`+570 SB`, Page 18), but over **10 years** shrinks to **`+1.0M` pts (`+0.1%`)** because endogenous Speed-Up cliffs absorb early bursts and a `~1`-day head start stays `~1–4` days wide in a slow power law.
  - **Outcome 2 (additive `+4×` of `1×` base):** worth **`+0.06M` pts** on `16 Dec` (`0.0%`). Holding it until `1×` tier (Year 10, when `1×` mine output is `247k–624k` pts/d) yields `+1.0M–2.5M` pts — still `< 0.1%` of 10-year points, though strictly better than wasting it at `20×`.
- **Recurring 4-week events & Space Pass (`f3a` vs `f3b` vs `f4`):**
  - **Without Merchant (`f3a`):** Spacia-Raid week (1 in 4 weeks, `+165M/d` G2 = `+41.25M/d` annualized) + Space Pass `2×` 24h boosts (`13d/yr`) add **`+74.7M` (`+8.9%`)** at 10y.
  - **With Space Pass free 24h Merchant (`f3b`, once every 4 weeks = `13d/yr`):** trading accumulated Spice (`1:6`), raided Metal (`1:2.4`), and surplus raided Kry (`1:2`) into `2.16:1` Pig:Kry for `b1/b3/b5` jumps the 10-year gain from `+74.7M` to **`+524.7M` (`+62.2%`)** — the **highest-ROI low-effort lever in the game** (requires holding 4-week Spice/Metal surplus in standing escape-save holds until Merchant day).
  - **Post-`25M`-point Alien Boss / Black Holes (`f4`, UNMEASURED):** Page 11 noted the weekly Alien boss task pays **`2B` Spice** once past `25M` points (reached in Month `2–3` on `Points-Opt`). Conservatively modeling `+70M` Spice/day net converted via Merchant adds another **`+558M` (`+1,083M` total = `+128.5%`)** over 10y — **marked ASSUMED until measured live past `25M` points**. *(Note: Christmas / Advent / Emblem-shop `7d 2×` events add further upside not baked into `COMBO-1`.)*

### 3.7 Lever `(g)` — Uptime (`16.52%` measured downtime vs `3.0%` target)

- **Measured last 7 days (`23–30 Nov`, `runtime_events`):** **`13` anti-bot gate stops totaling `27.76 h / 168 h = 16.52%` downtime (`83.48%` uptime)** (10-day window: `31.38 h / 240 h = 13.08%`). Just **two overnight stops** (`11.95 h` on `29 Nov 02:15Z` + `9.35 h` on `24 Nov`) caused **`76.7%` of all downtime**.
- **Why uptime matters `10×` more once raids scale:** Mines continue producing unattended during anti-bot stops (losing only `~1%` direct warehouse overflow at `20×` plus short-build idle time), whereas **raids, debris, and Merchant sweeps drop to `0%`**. Cutting downtime `16.52% -> 3.0%` therefore adds:
  - **`+16.0M` (`+1.9%`)** at 10y on `BASE` (modest G2 raids),
  - **`+299.1M` (`+11.1%`)** at 10y on `COMBO-1` (`2,687M -> 2,986M`),
  - **`+654.9M` (`+12.7%`)** at 10y on `COMBO-2` (`5,173M -> 5,828M`).

---

## Part 4 — The leaders and the crossing-year verdict

### 4.1 Universe 31 Total ranking (`2026-11-29 22:17 UTC`, `toplist_29nov.html`)

| Rank | Player | Alliance | AZ | Total Points | Ratio vs us (`1.616M`) | By-type split (`pointType=2/3/4/6`) | 24h Growth |
|---:|---|---|---:|---:|---:|---|---|
| **1** | **`pitbull`** | `ES-N` | `20` | **`14,418,425,543`** | `8,923×` | **`OPEN`** *(bound: `~63–79%` Pig-heavy bld/res)* | **`~+2.0–2.3M/d` normal** (`+~98M` in 3d BF) |
| **2** | **`woody2.0`** | `Next` | `20` | **`14,031,686,759`** | `8,683×` | **`OPEN`** *(awaiting `toplist_read`, `#1475`)* | **`OPEN`** *(22:15Z capture, `#1475`)* |
| **3** | `Fleeter RAIDER` | `TSS` | `20` | `8,848,329,703` | `5,476×` | `OPEN` | `OPEN` |
| **4** | `Imperator Bald Eagle` | `42` | `20` | `8,327,544,520` | `5,153×` | `OPEN` | `OPEN` |
| **5** | `СТАЛКЕР` | `Macs` | `20` | `8,132,619,937` | `5,033×` | `OPEN` | `OPEN` |
| **10** | **`Endgegner Massaker_Horst`** | `DSI` | `20` | **`5,997,165,733`** | `3,711×` | `OPEN` | `OPEN` |
| **20** | `j-13` | `ES-N` | `19` | `4,213,193,010` | `2,607×` | `OPEN` | `OPEN` |
| **50** | **`Jackie_MuadDib`** | `Atr` | `19` | **`2,055,790,916`** | `1,272×` | `OPEN` | `OPEN` |
| **100** | **`TEMISTOCLES`** | `Next` | `18` | **`723,944,678`** | `448×` | `OPEN` | `OPEN` |
| **318** | **Us (`30 Nov 00:54Z`)** | — | `9` | **`1,615,953`** | `1.0×` | `~81%` bld / `17%` shp / `2%` res | `+258k–289k/d` (`28–29 Nov`, `20×`) |

### 4.2 Forensic proof on Rank 1 (`pitbull`) from `state_snapshots` (`23–30 Nov`)

Even before `pointType=2/3/4/6` lands, two live measurements nail down how Rank 1 plays:
1. **Asset composition bound (`PMK / Spice = 3.625`):** `pitbull` has `14.418B` pts = **`28.837T` PMK spent**, while `speed_bonus.spice_first` = **`7.955T` Spice-eq**. The ratio **`PMK / Spice = 3.625` (`1.813` pts/1k SpEq)** is far above `s16` (`2.11` PMK/Sp) and between `s3` (`2.73`) and `b1/b3/b5/r1` (`4.35–4.83`). Algebraically, **at least `63%–79%` of `pitbull`'s `14.42B` points must sit in Pig-heavy Buildings (`b1/b2/b3/b5`) and Research** — independently confirming Part 1's conclusion that Rank 1 is won with mines/buildings, not Starbases.
2. **Live hourly growth (`n = 746` `state_snapshots`, `23–30 Nov`):**
   - **Normal `1×` days (`23–26 Nov`):** exact constant hourly tick of **`+43.77M` Spice-eq/h = `+1.050B` Spice-eq/day** (`146×` our `1×` mine output; `7.3×` our `20×` output!) -> **`~2.0M–2.3M` points/day (`~730M–850M` pts/year)** with zero events.
   - **Black Friday weekend (`27–29 Nov`):** `pitbull` stepped up production to `510M/h` (`~11.6×`, 27 Nov) -> `615M/h` (`~14.0×`, 28 Nov) -> **`799M/h` (`~18.2×`, 29 Nov)**, adding **`+54.5B` Spice-eq (`~+98M` points = `61×` our entire account) in 3 days**. Blended across a year with events, `pitbull` is growing at **`~1.0B–1.5B+` points/year**.

### 4.3 Plain crossing-year table (static vs moving targets)

| Path | `1y` | `2y` | `5y` | `10y` | `20y` | `30y` | Pass **Rank 100** (`724M`: static / `+50M/y` / `+150M/y`) | Pass **Rank 10** (`6.00B`: static / `+300M/y`) | Pass **Rank 1** (`14.42B`: static / active `pitbull +730M–1.2B/y`) |
|---|---:|---:|---:|---:|---:|---:|---|---|---|
| `P1` Starbases (`pb=14`) | `31.7M` | `43.1M` | `73.8M` | `122.8M` | — | — | `>40y` / Never / Never | Never / Never | Never / **NEVER** |
| `P2` Growth `pb=30` | `46.6M` | `60.7M` | `96.8M` | `154.6M` | — | — | `>40y` / Never / Never | Never / Never | Never / **NEVER** |
| **`P4 [BASE]`** (`14p`, G2, `16.5%` dt) | `128.9M` | `199.5M` | `416.5M` | `843.2M` | `2.00B` | `3.52B` | **Y8.8** / Y16.3 / Never | `>40y` / Never | `>40y` / **NEVER** |
| **`COMBO-1 Realistic`** (`15p`, 15% 8G, Merch, 3% dt) | `303.3M` | `558.0M` | `1.40B` | `2.99B` | `6.72B` | `11.04B` | **Y2.8** / Y3.3 / Y5.8 | **Y18.3** / Never | **Y37.3** / **NEVER** |
| **`COMBO-2v` (verified only, no Alien)** | `473.9M` | `931.1M` | `2.41B` | `5.33B` | `11.85B` | `19.13B` | **Y1.8** / Y2.0 / Y2.5 | **Y11.3** / ~Y22 | **Y23.8** / **NEVER** |
| **`COMBO-2 Strong` (+ Alien boss)** | `525.7M` | `1.04B` | `2.68B` | `5.83B` | `12.99B` | `21.28B` | **Y1.5** / Y1.8 / Y2.0 | **Y10.3** / Y17.8 | **Y22.0** / **NEVER** |

### 4.4 Why Rank 1 is NEVER while `pitbull` keeps playing — and what would have to be true

At Year 10 on `COMBO-2 Strong` (`5.83B` pts, `17` planets, `b1=51, b3=50`), our total income is `624k` pts/d (`1×` mines) + `~480k` pts/d (8G raids + Alien + Merchant) = **`~1.1M` pts/d (`~400M`/yr)** — still **`2–3.5×` slower** than `pitbull`'s **2026** pace (`730M–1.5B`/yr). Even at Year 30 (`21.3B`), our rate (`~550M`/yr) still does not match `pitbull`'s 2026 normal-week floor (`~730M`/yr). **Passing Rank 1 in Universe 31 is mathematically impossible while `pitbull` (and `woody2.0` at `14.03B`) remain active.**

**What would have to be true to actually take #1 in Universe 31:**
1. **Both `pitbull` (`14.42B`) and `woody2.0` (`14.03B`) stop playing** (quit, vacation, ban, or fleet crash) — AND no other top-10 veteran sustains `>500M` pts/yr — in which case `COMBO-2` passes their frozen scores around **Year `22–24`** (`COMBO-1`: **Year `37`**); **OR**
2. **You abandon the "earned Urplasma / no real money" rule** to match `pitbull`'s `18×` Black Friday / bought-Urplasma / event-boost stacking PLUS max `17` planets, `+200` fields/planet, `80` Synth points, and Super Computers — and even then, matching `pitbull`'s *rate* never closes a `14.4B` head start unless `pitbull` slows down; **OR**
3. **To win #1 honestly on skill and automation:** apply `Points-Opt` + Space Pass Merchant + multi-galaxy Spacia + earned UP **from Day 1 of a fresh universe**, where no veteran starts `14.42B` points ahead.

---

## Part 5 — Assumptions, Measured vs Assumed ledger, and the three things worth doing first

### 5.1 Measured vs Assumed ledger

| Fact / Parameter | Measured or Assumed | Exact source / value |
|---|---|---|
| Live empire (`14p`, `1.616M` pts, `1.363B` Sp, `4,447` fields, `r1=13`, `b8=16`, `710 s3`) | **Measured** | Read-only PG `latest_state_hot` (`2026-11-30 00:54:34 UTC`) |
| Exact catalog costs, mine scaling (`1.51^L`, `L·1.15^L`), `100`-day research cliff, `s1..s16`, `d1..d11` | **Measured** | `backend/core/catalog/` (`VERIFIED-LIVE` formulas) |
| Points rule `(P+M+K)/2000`, Spice ratio `6:2.5:3:1`, `+1%/24h` Speed-Up renewal, Merchant rates | **Measured** | `10-wiki-review.md`, `11-`, `12-` (`99` live trades) |
| Flight time law `1000*F/sqrt(speed)`, Fleeter T2 (`57%`, `4/24h`, `-15%` fuel, `2 [RK]`, `+2` engines) | **Measured** | `REQ-FLT-014`, `backend/combat/specs.py` |
| `367` Spacia across G1–G8; G2 Spacia regen `5.71M` med / `7.22M` mean (`81%` PMK); G2 capture `85M/d` (`31%`) | **Measured** | PG `galaxy_slots`, `spy_reports` (`n=43` pairs), `battle_reports` |
| Debris normal `6.69M/d` (`19–26 Nov`), Rubblefields `11.9–18.5M/d` + `63M` own | **Measured** | PG `recycle_reports`, Page 17 |
| Anti-bot downtime `27.76h / 168h = 16.52%` (`13` stops); `SPY` `12.7×` trigger ratio | **Measured** | PG `runtime_events` (`23–30 Nov`), Page 17 |
| Total toplist `#1..#100`, `pitbull` `PMK/Spice=3.625`, `pitbull` live `+43.77M/h` -> `799M/h` BF | **Measured** | `0e48473de:tests/fixtures/toplist_29nov.html`, PG `state_snapshots` (`n=746`) |
| Pioneer Path `2,250` UP (`1,200` colony / `300` `+10` fields) | **Measured** | `meta[universe_status]`, `shop_inspect` (Page 16) |
| Leaders' by-type split (`pointType=2/3/4/6`) & multi-rank 24h growth | **`OPEN` (Unmeasured)** | Awaits `rank-watch` `toplist_read` & 22:15Z capture (`#1475`) |
| `×5` 24h item stacking (`Outcome 1` vs `Outcome 2`) | **Unmeasured** | `meta[economy_stacking_state]` (`prod_left=null`); both outcomes modeled |
| Spacia competition & capture share in G1 & G3–G8 (`15%` conservative / `31%` G2-parity) | **Assumed** | Only G2 (`38/367`) ever spied/raided |
| Yellow inactive sustainable yield (`+30M / +100M / +250M/d`) | **Assumed** | Only `23/348` (`6.6%`) spied (`9/14` recent + `02:156:07` hidden/blocked, `#1478`); `0` regen pairs |
| Post-`25M` Alien Boss sustainable net Spice (`+70M/d` in `f4`/`COMBO-2`) | **Assumed** | Locked until `25M` pts (`11-repairs-planets-and-free-gains.md:80`) |
| Ongoing `30%` lab Urplasma extraction pace (`~750 UP/yr` -> 16th/17th planets) | **Assumed** | Wiki `10 UP / 24–48 h`, not yet run at scale |
| Model simplifications | **Assumed** | Pooled empire resources (`0` intra-G2 convoy delay); `0` combat losses; `b8` relocated to `337`-field colony; Merchant windows hold 4-week stock in standing escape saves |

### 5.2 The three things worth doing first

If the goal for Universe 31 is now **rank / maximum points** (reaching **Top 100 in `~1.5–3` years** and **Top 20–50 in `~4–8` years**, with a clear-eyed view that #1 requires `pitbull`/`woody2.0` to retire or a fresh Day-1 universe):

1. **Pivot planner execution from Starbases (`s16`) to planner-only `rank` + Space Pass 24h Merchant (`+1.9×` to `+2.6×` Year-1 points, keeping the Config Optimizer tuned to Starbases per `§1.3`):**
   - Stop smelting Pig for Imperial starbases (leaving only leftover looted Metal for `s16` when not holding for Merchant), throttle Blast furnaces (`b2`) OFF except for funded building/warehouse Metal needs (immediately recovering **`+41.7k` pts/day** and **`2.18×` more points per Speed-Up tier**), and sequence compounding `b1/b3/b5/b17/r1` ahead of `b2/b4` inside the Starbase-tuned CO goals — capturing **`95.6%` of unconstrained `Points-Opt` in Year 1 (`123.2M` vs `128.9M`, `§1.4`)** while still converging to the Starbase-optimal config (and re-running the Starbase CO once Speed-Up steps down so `b17` stays unbottlenecked).
   - Automate holding surplus Spice and raided Metal/Kry across each 4-week cycle and converting them during the free **Space Pass 24h Merchant** (`1 S -> 6 P`, `1 M -> 2.4 P`, `1 K -> 2 P` straight into `b1/b3/b5` mines — worth **`+525M` pts over 10y** on unconstrained `Points-Opt`, and lifting Year-1 CO32-capped `rank` from `123M` to `155M`).
2. **Expand Spacia raids to G1 + G3 immediately (`38 -> 128` Spacia, zero `[RK]`, `6.18h` RT), then settle the Pioneer Path 15th planet (`1,200 UP`) + `+30` fields (`900 UP`) — ideally placing the 15th/16th Urplasma planets in G5 & G7:**
   - G1 and G3 (`+90` Spacia) are **closer (`6.18h` RT) than G2's own `7.17h` average**, fit inside our existing **`141` fleet slots** (`47` peak needed) and **`710` Transmitters** (`458` needed), and lift normal-week loot `~3×` (`85M -> ~250–286M/d`) with zero `[RK]` warehouse/haul-back headaches.
   - Finish Pioneer Path before `31 Dec` (`1,200 UP` -> 15th planet, `900 UP` -> `+30` fields on all 15 planets; `+57.5M` pts at 10y), and use distant G5/G7 placement (or `2 [RK]` with `b10=16–18` for top-yield G4–G8 Spacia) only after low-probe spy pacing is in place.
3. **Cut overnight anti-bot downtime from `16.52% -> <= 3%` BEFORE scaling multi-galaxy `SPY` volume:**
   - Two overnight gates accounted for `76.7%` of last week's `27.76 h` downtime, and `SPY` on `internalFleet` triggers checks `12.7×` more often (`Page 17`). Fixing `spy-exposure` + `boot-probation` + night-lull spy discipline is worth **`+299M` to `+655M` pts over 10 years** on the multi-galaxy raid path — and protects every Space Pass Merchant day from getting frozen mid-window.
