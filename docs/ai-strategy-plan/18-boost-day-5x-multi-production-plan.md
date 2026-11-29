# Boost day (`×5` 24 h Multi-Production) and the one-minute stacking check

**Status: draft preparation plan (`2026-11-29` UTC; docs only, no bot behaviour code yet).** This page extends [page 16](16-understand-the-game-by-31-december.md) and [page 17](17-hub-slots-harvest-and-gates.md) without changing the `31 December` understanding horizon (`account_end_utc` empty, Universe 31 kept open for the late game). All timestamps are **UTC** unless explicitly marked local (`UTC-3`). Every bot capability is marked **`LANDED (<hash>)`**, **`BUILT, NOT LANDED`**, **`ORDERED`**, or **`OPEN`**.

## In short

- **Working plan of record (`#1205`, `#1316`):** activate the stored **`×5` `1 D 00:00:00` Normal Multi Production** item (`#setting-multi`, `enableProd=195721`, no expiry) on **`2026-12-16 14:00 UTC`** (`11:00 UTC-3`), with fallback **`2026-12-12 14:00 UTC`** (`11:00 UTC-3`) — **prepared, never before**. Waiting from today (`+155–188` Starbases net unprepared, `47–57%` of `+4×` lost at caps) or `4 Dec` (`+396 SB`) to `12–16 Dec` adds **`+526–570 SB`** net by `31 December`, lands inside **Alien-Attack week (`11–17 Dec`)** with all Recyclers free, sits after **`Mining 14` (`11 Dec 18:51 UTC`)**, finishes before **`Rubblefields #2` (`25–31 Dec`)**, and stays safely under the `20× -> 10×` Speed-Up cliff (`1.168B / 15.866B` Spice on `29 Nov` = `7.36%`).
- **Hard GO / NO-GO gate — the one-minute stacking check (Part 1):** before spending `×5`, run a zero-cost live check on `internalEconomy` one minute after any smaller multi-production item (`×2`/`×3`/`×4` from the Interdimensional Transmitter, Advent `1–24 Dec`, event shop, or Space Pass). The check cleanly separates **multiplicative on `×20` Speed-Up (`+100%` on `×2`, `+400%` on `×5`)** from **additive on `1×` base (`+5%` on `×2`, `+20%` on `×5`)** by a **20:1 ratio**, and simultaneously measures whether **Blast furnaces (`b2`) scale with `×M` (`Case A`) or stay `1×` (`Case B`)**. If additive on `1×` base, **abort `16 Dec`** and hold `×5` in `#setting-multi` until after the `20×` Speed-Up ends.
- **Bot policy for small multi-production wins (Part 1):** never auto-activate any `#setting-multi` item (hold every small item for the operator test). Because the wiki (`economy__bonus-inventory.txt`) states that an **Interdimensional Transmitter (IDT) multi-production win starts immediately** when none is active, the bot must detect multi-production wins on `internalTransmitter` and alert the operator at once so the free 1-minute reading is not missed.
- **T-24h warehouses remove overnight risk (Part 2):** upgrading to **`Prep-A` (`b11>=11, b12>=9, b13>=10, b14>=7`)** costs **`54.64M M-eq` (`18.2 SB`)** from `29 Nov` baselines (max single-planet queue **`4.54 h`** at `b7=12, b17=1..3`), saves **`~1,778M M-eq` (`593 SB`, `32.5×` 1-day ROI)** under Case A, and reduces active hauling over all `24 h` to **`45.9M` total (`0.0M/h` for the first `23 h`**, including all `10.5 h` of `03:00–13:30 UTC` quiet hours). If the stacking check reveals Case B (`b2 1×`), adding **`b11 L12`** (`Prep-B`, `+51.04M M-eq` = `35.2 SB` total, max **`7.09 h`** queue) keeps overnight Pig overflow at **`0.0M`**.
- **Two catalog corrections vs the `#1204` quick study:** (1) live `b11` storage carries a **`+10%`** factor (`112.64M` L10, **`225.28M` L11**, **`450.56M` L12**) and all `14` planets already have `b17 = 1..3`, cutting T-24h warehouse build queues from `~12–16 h` down to **`4.54–7.09 h`**; (2) `s3` (Transmitter) cargo is **`250,000`** (`701 s3 = 175.3M/wave`), while `s16` (Imperial starbase) strictly requires **`b9 >= 13`** (`#PP` Hub alone builds **`55.0 SB/day` = `302.6M/day`** today at `b9=13, b17=2`; `#TT`/`#TA`/`#TB` cannot build `s16` until upgraded to `b9=13`).

---

## Part 1 — One-minute stacking-check specification (`#1205 (1)`)

### 1.1 The three open mechanics questions

Live `econ_hub_0525.html` proves that **`SpeedUp Bonus (x19)`** multiplies **`base production`** on all four columns (including Metal from `b2`, `10,335 -> 206,700`) into **`Intermediate Result`**, and that **`+ Building upgrades`** and **`+ Synth Bonus`** are percentages of **`Intermediate Result`**. The wiki (`economy__bonus-inventory.txt`) states *"A multiple production multiplies the output of all your planets"* with no `b2` exclusion, but zero live multi-production activations exist in PostgreSQL yet. One live reading answers all three questions at once:

1. **Q1 (GO / NO-GO) — Multiplicative on `×20` Speed-Up vs Additive on `1×` base:** does an item of factor `M` (`×2`, `×3`, `×4`, `×5`) multiply `Intermediate Result` (total `20×M`), or add `(M-1)×` onto `1× base production` (total `(20 + M - 1)×`, which for `×5` is only `24/20 = 1.20×`, i.e., `+20%`)?
2. **Q2 (`Prep-A` vs `Prep-B` and smelting lag) — Does Blast furnace (`b2`) scale with `×M`?** In **Case A**, `b2` Metal output and `2:1` Pig burn both multiply by `M`. In **Case B**, `b1/b3/b4` scale by `M` while `b2` stays `1×` (zero extra instant Metal, `+883M` more unsmelted Pig on `16 Dec`, `+4.0` days more smelting lag).
3. **Q3 (Secondary) — Ordering vs Building upgrades & Synth Bonus:** do the `+ Building upgrades` and `+ Synth Bonus` numeric cells multiply by `M` too (multi-production applied before/inside `Intermediate Result`), or stay unchanged (multi-production added on `Intermediate Result` alongside them)?

### 1.2 Which smaller item to test with — and exact bot policy

| Source of multi-production item | Where it lands (wiki & DOM) | Required bot behaviour (`OPEN` spec — no code yet) |
|---|---|---|
| **Interdimensional Transmitter (IDT)** (`reward.multi = "%factor%x multi production (%hours% h)"`, e.g. `×2` for 2–24 h during weekend `×3` spins) | Per `economy__bonus-inventory.txt`: **starts immediately** if no multi-production is active (`prodLeft == null`); goes to `#setting-multi` **only** if one is already active. | Detect any multi-production win string (`multi production` / `multiple production` / `Mehrfachproduktion`) in `internalTransmitter` AJAX banner or win history; emit an **immediate high-priority operator alert + notification** so the operator runs the 1-minute reading before the short boost ends (and, when permitted / ungated, record one read-only `internalEconomy` capture at `T+60s`). |
| **Bonus Inventory (`#setting-multi`)** — Advent calendar (`1–24 Dec`), event shop, IDT-while-active, or our stored `×5 24h` (`enableProd=195721`) | Stored in `#setting-multi` under `Normal Multi Production` (`enableProd=...`) or `Event Multi Production` (`Capacity x/10`, **no expiry**). | **NEVER auto-activate** any item in `#setting-multi`. Hold every small (`×2`/`×3`/`×4`) item untouched until the operator explicitly triggers `inventory_activate` (`dry_run=True` -> `dry_run=False`) for the 1-minute check. |
| **Space Pass reward** (`has_multi_production_reward` in `backend/planner/_space_pass_hold.py`) | Unverified live whether claiming puts the item in `#setting-multi` or starts it immediately. | **Verify on first Space Pass multi-prod reward:** `_evaluate_boost_or_research_hold` currently releases claims inside `36 h` of period end. If claiming deposits into `#setting-multi`, claiming before expiry is safe; if it starts immediately, do not auto-claim unprepared (gate behind operator approval or use a small one for the 1-minute check). |

**Stacking rule warning (`economy__bonus-inventory.txt`):** never activate a small test item while `×5` is running (or vice versa) inside the same bucket: mismatched factors convert proportionally into the running factor (e.g., `×2 24 h` added to a running `×4` extends `×4` by only `+8 h`). Normal (`prodLeft`) and Event (`eventLeft`) multi-productions run on separate timers.

### 1.3 Pre-check setup & exact `internalEconomy` fields to read (`T-1m` vs `T+1m`)

**Pre-conditions on the test planet (recommended: Hub `02:380:12`, `b1=30, b2=26, b3=28, b4=22`, `r1=13`, `20×` Speed-Up):**

1. Set **Blast furnace (`b2`) to `100%`** and confirm **`Production factor = 100 %`** (`TR[56]`).
2. **Watch for the full-warehouse display trap (`econ_hub_0525.html`):** whenever a planet's warehouse is full (`stock >= cap`, as Hub Spice was at `67.46M / 25.60M` on `26 Nov`), the top `Production Settings` rows (`Spice mine`, `Production per hour`) display **`0`**, while the **middle breakdown table (`base production` -> `Total Production`)** still displays the uncapped formula rates. Always read **both** tables (and ideally test on a planet with `< 100%` fill on Pig, Metal, and Kryptonite).
3. Wait **60 seconds** after activation (or reload `internalEconomy` once `SI_TPL.ecoOverview.globalTime` refreshes) before taking the `T+1m` reading so `global economy overview` (`Overall:`) is also refreshed.

**Exact fields to record at `T-1m` (before) and `T+1m` (after):**

| Section on `internalEconomy` | Exact DOM / JS row or field | What it proves |
|---|---|---|
| Embedded JS (`SI_TPL.ecoOverview`) | `prodLeft`, `eventLeft`, `globalTime` | Confirms activation live (`prodLeft > 0` for Normal, `eventLeft > 0` for Event) and exact remaining seconds. |
| `#setting-multi` (`Bonus Inventory` tab) | `multi production stock` (`Capacity x/10`, row `Amount / factor / Duration`) | Confirms item quantity decremented by `1` (or row removed) and `×5 1 D 00:00:00` (`enableProd=195721`) remained untouched. |
| Middle breakdown table (`base production` .. `Total Production`) | 1. `base production` (`P, M, K, S`)<br>2. `+ SpeedUp Bonus` (`x19`, `P, M, K, S`)<br>3. `Intermediate Result` (`P, M, K, S`)<br>4. **New Multi-Production row** (exact label, factor text, `P, M, K, S`, and position relative to `Intermediate Result`)<br>5. `+ Building upgrades` (`%` and numbers)<br>6. `+ Synth Bonus` (`%` and numbers)<br>7. `Total Production` (`P, M, K, S`) | **Decides Q1 (multiplicative vs additive)**, **Q2 (`b2` Metal column)**, and **Q3 (compounding vs additive with Upgrades/Synth)** without warehouse-cap masking. |
| Top `Production Settings` table | 1. `Blast furnace Level 26` (`-Pig_burn` AND `+Metal`)<br>2. `Production per hour:` (`P_net, M, K, S`)<br>3. `Production factor = 100 %` | **Confirms Q2 Pig burn**: checks whether Blast furnace `-Pig_burn` equals `-2 × (+Metal)` (burning `M×` more Pig in Case A vs `1×` in Case B). |
| `global economy overview` | `Production per hour -> Overall:` (`P, M, K, S, Total in Spice`) | Confirms all `14` planets scaled together (not just the active planet). |

### 1.4 Concrete decision table — Hub `02:380:12` (`29 Nov`: `b1=30, b2=26, b3=28, b4=22, r1=13, 20×`)

Before activation (`1×` at `20×` Speed-Up, excluding Upgrades/Synth `%`):
- `base production`: **`P = 60,097` | `M = 10,334` | `K = 21,652` | `S = 3,367`**
- `+ SpeedUp Bonus (x19)`: **`P = 1,141,838` | `M = 196,346` | `K = 411,383` | `S = 63,981`**
- `Intermediate Result (20×)`: **`P = 1,201,934` | `M = 206,680` | `K = 433,034` | `S = 67,348`** (Blast furnace Pig burn `-413,360/h`).

Expected `T+1m` `Total Production` (pre-Synth/Upgrade baseline) for a **`×2` test item (`M = 2`, `+1×`)** — and general **`×M`** ratio:

| Outcome | General ratio (`T_after / T_before`) | Hub `×2` `Pig` | Hub `×2` `Metal` (`b2`) | Hub `×2` `Krypt` | Hub `×2` `Spice` | Hub `×2` `b2` Pig burn | Decision for `16 Dec` (`×5`) |
|---|---|---|---|---|---|---|---|
| **1A — Multiplicative on `×20`, `b2` scales (`Case A`)** | `≈ M` (`≈ 2.00×` on `×2`, `≈ 5.00×` on `×5`) on all 4 | **`2,403,869`** (`+100%`) | **`413,360`** (`+100%`) | **`866,069`** (`+100%`) | **`134,697`** (`+100%`) | **`-826,720`** (`2.00×`) | **GO `16 Dec 14:00 UTC`** with **`Prep-A` (`b11>=11`)** and all `14` `b2 = 100%` ON. |
| **1B — Multiplicative on `×20`, `b2` stays `1×` (`Case B`)** | `≈ M` on `P/K/S`; **`1.00×`** on `M` & `-Pig_burn` | **`2,403,869`** (`+100%`) | **`206,680`** (**`0%`**) | **`866,069`** (`+100%`) | **`134,697`** (`+100%`) | **`-413,360`** (**`1.00×`**) | **GO `16 Dec 14:00 UTC`** (or **`12 Dec`** if `b2 < L29`) with **`Prep-B` (`b11>=12`)** so overnight Pig loss stays `0.0M`. |
| **2 — Additive on `1×` base (`20× + (M-1)×`)** | `1 + (M-1)/20` (**`1.05×`** on `×2`, **`1.20×`** on `×5`) | **`1,262,031`** (**`+5%`**) | `217,014` or `206,680` (`+5%`/`0%`) | **`454,686`** (**`+5%`**) | **`70,716`** (**`+5%`**) | `-434,028` or `-413,360` | **NO-GO / ABORT `16 Dec`!** Hold `×5` indefinitely in `#setting-multi` until after `20×` Speed-Up ends (worth `+400%` post-`20×` vs only `+20%` during `20×`). |

*(Sub-check Q3: on `×2`, if Building upgrades `+3%` and Synth `+2–3%` numeric cells double too, `T_after / T_before = 2.000×`; if they stay fixed at their `T-1m` values, `T_after / T_before ≈ 1.95–1.98×` — still unambiguously in Outcome 1A/1B vs `1.05×` for Outcome 2. Separation between Outcome 1 and Outcome 2 is **20:1** on every resource.)*

---

## Part 2 — Dated boost-day preparation plan (`16 Dec 14:00 UTC`, fallback `12 Dec`)

### 2.1 Live baseline (`2026-11-29 02:11 UTC`) and why `16 Dec 14:00 UTC`

- **Empire snapshot (`29 Nov 02:11 UTC`):** `14` planets (`b1` `25–31`, `b2` `18–27`, `b3` `22–28`, `b4` `21–22`, all `b7 = 12`, `b17 = 1..3`); `r1 = 13` with **`Mining 14`** finishing **`2026-12-11 18:51 UTC`**; `1×` catalog potential at `b2 = 100%` is `P_gross 16.41M/h, P_burn 4.70M/h, P_net 11.71M/h, M 2.35M/h, K 4.96M/h, S 0.92M/h` (live `02:15 UTC` had `M = 0.21M/h` because adaptive throttling had paused most colony furnaces); fleet totals **`97 s16`** (`339.5M` hold), **`701 s3`** (`175.3M/wave`), **`2,683 s11`** (`67.1M/wave`), `108 s2` (`3.24M`), `40 s1` (`0.24M`); `20×` Speed-Up active with `spice_own = 1.168B / 15.866B` cliff (`7.36%`); `#setting-multi` holds `1 × x5 1 D 00:00:00` (`enableProd=195721`).
- **Event calendar (`universe_status`):**
  - `27 Nov – 03 Dec`: `Rubblefields` (`s11` saturated — **do not activate**)
  - `04 Dec – 10 Dec`: `Treasure Chests` (young colonies still catching up; `Mining 14` still running)
  - **`11 Dec – 17 Dec`: `Alien-Attack`** (**target window** — `Mining 14` done `11 Dec 18:51 UTC`, `s11` completely free, peak mines)
  - `18 Dec – 24 Dec`: `Spacia-Raid` (too close to `31 Dec` for Case B `14.4 d` Pig smelting tail)
  - `25 Dec – 31 Dec`: `Rubblefields #2` (`s11` busy again)

| Candidate activation day | Modeled empire mines (`avg b1 / b2 / b3`, `r1`) | Extra `+4×` 24 h output (`Case A / Case B`) | Cap loss if unprepared | Net Starbases added by `31 Dec` (vs no boost) | Notes |
|---|---|---|---|---|---|
| `28 Nov` unprepared (as-is / free `s3`) | `29.1 / 24.1 / 26.5` (`r1=13`) | `+1,777M / +2,003M` | `47–57%` (`0` haul) | **`+155 / +188 SB`** | **Rejected** — wastes half the boost and steals `s11`/`s3` during Rubblefields. |
| `04 Dec` prepared | `32.0 / 25.5 / 30.6` (`r1=13`) | `+2,600M+` | `0%` | **`+396 SB`** | Too early: young colonies still building `<= 4 d` mines; misses `Mining 14`. |
| **`12 Dec 14:00 UTC` (Fallback)** | `33.6 / 27.6 / 31.6` (`r1=14`) | **`+3,885M / +4,256M`** (`509 SB` `M+0.5P`, `554 SB` `K`, `194 SB` `S`) | `0%` prepared | **`+526 SB`** | Use if **Case B (`b2 1×`)** AND `b2 < L29` (gives `19 d` to smelt `16.5 d` Pig tail), or if `spice_own` nears `12.5B`. |
| **`16 Dec 14:00 UTC` (Plan of record)** | **`34.0 / 28.6 / 31.9` (`r1=14`)** | **`+4,003M / +4,445M`** (**`530 SB`** `M+0.5P`, **`584 SB`** `K`, **`194 SB`** `S`) | `0%` prepared | **`+570 SB`** | Peak mine base inside Alien week; `10.4 d` (Case A) / `14.4 d` (Case B) smelting lag fits inside `15 d` to `31 Dec`; end Spice `~13.4B < 15.87B` cliff. |

- **Why `14:00 UTC` (`11:00 UTC-3`):** starts `30 min` after `operator_quiet_hours_utc` (`03:00–13:30 UTC`), giving **`13` awake hours (`14:00–03:00 UTC`)** for dry run, live click, `T+1m` verification, and any single daytime `K` sweep, while the entire overnight window (`T+13h..T+23.5h` = `03:00–13:30 UTC`, overlapping the `23:00–06:00 UTC` anti-bot night lull) runs safely inside prepared `24 h` warehouses with **zero overnight hauling**.

### 2.2 Master dated preparation checklist (`29 Nov` -> `17 Dec 14:00 UTC`)

| Window (UTC) | Milestone | Exact actions & pass marks |
|---|---|---|
| **`29 Nov – 11 Dec`** | **Stacking check & mine/furnace ramp** | 1. Run Part 1 **1-minute stacking check** on the first small IDT / Advent / Space Pass multi-production item -> record Outcome **1A**, **1B**, or **2 (Abort)**.<br>2. Finish **`Mining 14` (`11 Dec 18:51 UTC`)** and let `lab-jit` schedule Hub `b8 L16` cleanly.<br>3. Push empire mines toward **`b1 ~34, b3 ~32`** and Blast furnaces toward **`b2 ~28–29`** (`L29` cuts `16 Dec` smelting lag from `14.4 d` to `10.4 d`).<br>4. Confirm `event-income-horizon` + `inventory-activate` (Batch 2) and `standing-save-sync` + `night-save` + `boot-probation` (Batch 3) are live. |
| **`12 Dec – 14 Dec`** | **Decision lock & optional Hub sink boost** | 1. Confirm `16 Dec 14:00 UTC` vs `12 Dec` fallback (check `spice_own < 12.5B`, `b2` levels, and stacking outcome).<br>2. *(Optional, high leverage)* Upgrade **Hub `b17 L2 -> L3`** (`2.0M M + 4.0M K + 1.0M S`, **`97.9 min`**) to double Hub Starbase burn **`55.0 -> 110.0 SB/day` (`605.1M/d`)**, and/or **`#TB` (`b17=3`) `b9 L5 -> L13`** (`~2.6M P + 1.7M M + 3.0M S`, **`27.2 min`**) to unlock a second **`110.0 SB/day`** yard (**`220 SB/d = 1,210M/d`** combined). |
| **`T-36h to T-24h`** (`15 Dec 02:00–14:00 UTC`) | **1-day-payback warehouses** | Queue all missing warehouse levels from Section 2.3 (**`Prep-A`** if Case A; **`Prep-B`** if Case B). Max single-planet build queue from `29 Nov` baselines is only **`4.54 h` (`Prep-A`)** / **`7.09 h` (`Prep-B`)** thanks to `b7=12` and `b17=1..3`. Every planet has `+24` (Hub) to `+177` (colonies) free fields. Verify all warehouse queues complete by `T-6h`. |
| **`T-4h to T-30m`** (`16 Dec 10:00–13:30 UTC`) | **Empty colonies, Hub Spice offload, furnaces `100%`, dry run** | 1. **Drain colonies toward `~0` stock** (priority: Pig & Kryptonite on all `13` colonies, Metal/Spice on young colonies) using free `s3` (`175.3M/wave`) and idle `s11` (`67.1M/wave`).<br>2. **Offload Hub (`02:380:12`) Spice** into standing-save `s16` holds so Hub starts **`< 15M` Spice** against its `25.6M` cap (`8.2M` Spice/24 h generated).<br>3. Switch **all `14` Blast furnaces (`b2`) to `100%` ON** and verify **`Production factor = 100 %`** on all `14` planets (pin `b2 = 100%` for the `24 h` window under Case A so adaptive throttling cannot pause furnaces!).<br>4. Verify `speed_bonus.active == True` (`20×`) and `active_until_ts >= 17 Dec 14:00 UTC`.<br>5. Run `inventory_inspect` + **`inventory_activate(item="x5 1 D 00:00:00", dry_run=True)`** and confirm unique match `enableProd=195721`, `prodLeft == null`, `cleanup_ok == True`. |
| **`T-0` (`16 Dec 14:00 UTC`)** | **Live activation & `T+1m` verify** | 1. Run **`inventory_activate(item="x5 1 D 00:00:00", dry_run=False)`**.<br>2. At **`14:01 UTC` (`T+1m`)**, verify `prodLeft ≈ 86,340 s`, confirm `Total Production` matches Part 1's observed stacking law, and confirm all `14` furnaces remain `100%` ON. |
| **`T+6h to T+22h`** (`16 Dec 20:00` – `17 Dec 12:00 UTC`) | **Daytime sweep & overnight safety** | Under **`Prep-A` (Case A)** or **`Prep-B` (Case A/B)**: **`0.0M/h` overflow through `T+23h`**. Run **one relaxed daytime `s3` sweep** (`>= 3.1M K` off each of `13` `b3=32` planets = `~40.1M K`, **`~161 s3` total**, plus `~6M P` off `02:378:04` if `b2=27`) anytime during `T+6h..T+12h` (awake hours, `20:00–02:00 UTC`) — or skip even that if optional `b13 L11` was built. Overnight quiet hours (`03:00–13:30 UTC`) run with **zero required hauling** and `s16` standing saves protected by `night-save`. |
| **`T+24h` (`17 Dec 14:00 UTC`)** | **Post-boost closeout** | Confirm `prodLeft == null`, re-enable normal adaptive `b2` throttling if desired (note: with `2.87B–3.75B` local Pig on colonies, `b2` should stay `100%` ON for the next `10–14 d` anyway to smelt Pig into Starbase Metal!), and let `hub_convoy` trickle colony `M/K/S` into Hub Starbase orders. |

### 2.3 T-24h warehouse levels, build times (`b7=12, b17=1..3`), and 1-day ROI (`16 Dec` projection)

All capacities use live `b11 = +10%` (`L10 = 112.64M`, **`L11 = 225.28M`**, **`L12 = 450.56M`**) and `b12/b13/b14` (`L7 = 12.80M`, `L9 = 51.20M`, `L10 = 102.40M`, `L11 = 204.80M`). Warehouse costs in `M-eq` use `0.49×P + 1.0×M`; saved resources use conservative Merchant `M-eq` (`P=0.49, M=1.0, K=0.833, S=2.5`).

**Warehouse tier reference (`@ b7=12, 20× Speed-Up`):**

| Building | Level | Capacity | Cost (`M-eq`) | Build time (`b17=1` / `b17=2` / `b17=3`) | Role in Boost Day |
|---|---|---|---|---|---|
| `b14` (Spice) | `L3 -> L7` (4 lvls) | `0.8M -> 12.80M` | `0.21M` (`0.07 SB`) | `9.6 m` total (`b17=1`) | Covers `8.4–8.9M` Spice/24 h on `3` young colonies (`> 90×` 1-day ROI!). |
| `b12` (Metal) | `L4 -> L9` (5 lvls) | `1.6M -> 51.20M` | `0.89M` (`0.30 SB`) | `37.1 m` total (`b17=1`) | Covers `29.6–42.1M` Metal/24 h (Case A) on `3` young colonies + `#OA L8->9`. |
| `b13` (Krypt) | `L4 -> L10` (6 lvls) | `1.6M -> 102.40M` | `1.80M` (`0.60 SB`) | `75.4 m` total (`b17=1`) | Holds `97%` of `105.5M K/24h` (only `3.1M` left in `T+24h`); **`25–53×` 1-day ROI**. |
| `b13` (Krypt) | `L10 -> L11` *(opt.)* | `102.4M -> 204.80M` | `1.82M` (`0.61 SB`) | `76.6 m` / `38.3 m` / `19.1 m` | Eliminates final `3.1M K/planet` (`40.1M` total) in `T+24h` (**`1.41×` 1-day ROI**; optional vs 1 `s3` sweep). |
| `b11` (Pig) | `L9 -> L11` (2 lvls) | `56.3M -> 225.28M` | `2.73M` (`0.91 SB`) | `114.9 m` / `57.4 m` / `28.7 m` | **`Prep-A` core:** covers `100%` of Case A `206.2M P/24h` on all `11` mature planets (`20–30×` 1-day ROI). |
| `b11` (Pig) | `L11 -> L12` *(Case B)* | `225.3M -> 450.56M` | `3.65M` (`1.22 SB`) | `153.2 m` / `76.6 m` / `38.3 m` | **`Prep-B` add-on:** covers `100%` of Case B `273.5M P/24h` (**`6.5×` 1-day ROI** on `b1=34` planets). |

**Per-planet T-24h build queue from `29 Nov` warehouse baselines (`16 Dec` mines `b1=33–34, b2=27–29, b3=31–32, b4=22, r1=14`):**

| Planet (`coords`) | `b17` | `29 Nov` `w(P/M/K/S)` | `16 Dec` 24 h `A: P/M/K/S` (`B: P`) | `Prep-A` (`11/9/10/7`) cost & queue | `Prep-B` (`12/9/10/7`) cost & queue |
|---|---|---|---|---|---|
| `02:378:04` Colony | `1` | `7 / 4 / 6 / 3` | `231.1 / 29.6 / 105.5 / 8.5M` (`278.5M`) | `6.22M` (`4.36 h`) | `9.87M` (`6.91 h`) |
| `02:378:08` Colony | `1` | `6 / 4 / 5 / 3` | `185.8 / 29.6 / 105.5 / 8.4M` (`233.2M`) | `6.39M` (`4.48 h`) | `10.04M` (`7.03 h`) |
| `02:382:04` Colony | `1` | `5 / 4 / 4 / 3` | `185.8 / 29.6 / 88.9 / 8.9M` (`233.2M`) | `6.48M` (`4.54 h`) | `10.12M` (`7.09 h`) |
| `02:379:04` `#TC` | `2` | `10 / 9 / 9 / 8` | `206.2 / 42.1 / 105.5 / 8.6M` (`273.5M`) | `2.73M` (`0.96 h`) | `6.38M` (`2.23 h`) |
| `02:379:05` `#TT` | `1` | `10 / 9 / 9 / 8` | `206.2 / 42.1 / 105.5 / 9.1M` (`273.5M`) | `2.73M` (`1.91 h`) | `6.38M` (`4.47 h`) |
| `02:379:06` `#TG` | `2` | `9 / 9 / 8 / 8` | `206.2 / 42.1 / 105.5 / 8.7M` (`273.5M`) | `4.10M` (`1.44 h`) | `7.75M` (`2.71 h`) |
| `02:380:06` `#TB` | `3` | `9 / 9 / 9 / 8` | `206.2 / 42.1 / 105.5 / 8.8M` (`273.5M`) | `3.65M` (`0.64 h`) | `7.29M` (`1.28 h`) |
| `02:380:08` `#TA` | `1` | `9 / 9 / 9 / 8` | `206.2 / 42.1 / 105.5 / 8.3M` (`273.5M`) | `3.65M` (`2.55 h`) | `7.29M` (`5.11 h`) |
| `02:380:12` `#PP` (Hub) | `2` | `10 / 9 / 10 / 8` | `206.2 / 42.1 / 105.5 / 8.2M` (`273.5M`) | `1.82M` (`0.64 h`) | `5.47M` (`1.91 h`) |
| `02:381:04` `#TF` | `2` | `10 / 9 / 10 / 8` | `206.2 / 42.1 / 105.5 / 8.6M` (`273.5M`) | `1.82M` (`0.64 h`) | `5.47M` (`1.91 h`) |
| `02:381:05` `#OA` | `1` | `9 / 8 / 8 / 8` | `206.2 / 42.1 / 105.5 / 8.8M` (`273.5M`) | `4.56M` (`3.19 h`) | `8.20M` (`5.74 h`) |
| `02:381:07` `#GG` | `2` | `9 / 10 / 10 / 9` | `206.2 / 42.1 / 105.5 / 8.8M` (`273.5M`) | `2.73M` (`0.96 h`) | `6.38M` (`2.23 h`) |
| `02:381:08` `#TD` | `1` | `9 / 9 / 9 / 8` | `206.2 / 42.1 / 105.5 / 8.8M` (`273.5M`) | `3.65M` (`2.55 h`) | `7.29M` (`5.11 h`) |
| `02:381:10` `#TE` | `2` | `9 / 9 / 8 / 8` | `206.2 / 42.1 / 105.5 / 8.7M` (`273.5M`) | `4.10M` (`1.44 h`) | `7.75M` (`2.71 h`) |
| **Empire total** | — | — | **`5,004M` (`B: 5,445M`)** | **`54.64M` (`18.2 SB`), max `4.54 h`, `32.5×` ROI** | **`105.68M` (`35.2 SB`), max `7.09 h`, `20.1×` ROI** |

*(Optional zero-hauling add-on: `b13 L10 -> L11` on the `13` `b3=32` planets adds `23.70M M-eq` = `7.9 SB`, saves `40.1M K` = `33.4M M-eq`, **`1.41×` 1-day ROI**, `+38–77 min` build time.)*

### 2.4 Hour-by-hour hauling need during the `24 h` boost (`T+0..T+24h`, empty start, `16 Dec`)

Available hauling capacity on `29 Nov` (already growing further by `16 Dec`, and `100%` free of Rubblefields during `11–17 Dec` Alien week): **`701 s3`** (`250k` cargo = **`175.3M/wave`**, `~117–175M/h` total or `~40–70M/h` spare off raids) + **`2,683 s11`** (`25k` cargo = **`67.1M/wave`**, `~33–45M/h` intra-cluster) + `108 s2` / `40 s1` (`3.5M/wave`).

| Warehouse posture | Case | First cap hit | Total `24 h` overflow above caps | `T+1..6h` (`14–20Z`) | `T+7..12h` (`20–02Z`) | `T+13..18h` (`02–08Z`, night) | `T+19..24h` (`08–14Z`, quiet) | Peak `M/h` | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| **Unprepared** (`29 Nov` caps) | A | `T+1h` | **`2,934.6M`** (`P 2002, M 101, K 809, S 23`) | `35.6 M/h` | `111.4 M/h` | **`166.7 M/h`** | **`175.4 M/h`** | `183.1 M/h` | **Fails** — huge overnight Pig loss with nowhere to dump `2B` Pig. |
| **Unprepared** (`29 Nov` caps) | B | `T+1h` | **`3,729.7M`** (`P 2884, M 13, K 809, S 23`) | `52.7 M/h` | `155.6 M/h` | **`205.9 M/h`** | **`207.4 M/h`** | `215.1 M/h` | **Fails** — loses `> 50%` of `+4×`. |
| **`Prep-A`** (`11/9/10/7`) | **A** | **`T+24h`** | **`45.9M`** (`P 5.8, K 40.1`) | **`0.0 M/h`** | **`0.0 M/h`** | **`0.0 M/h`** | **`7.7 M/h`** (`45.9M` in `T+24h`) | `45.9 M/h` | **PASS** — `1` relaxed daytime `~190 s3` sweep (`T+6..12h`) = **`0.0M` loss** even across a full overnight gate stop! |
| **`Prep-A`** (`11/9/10/7`) | **B** | `T+20h` | **`640.0M`** (`P 600, K 40.1`) | `0.0 M/h` | `0.0 M/h` | `0.0 M/h` | **`106.7 M/h`** (`T+20: 36, T+21..23: 137, T+24: 193`) | `192.9 M/h` | **Risky overnight** — `600M` Pig overflows `09:00–14:00Z` if quiet/gated -> use **`Prep-B`** if Case B! |
| **`Prep-B`** (`12/9/10/7`) | **A or B** | **`T+24h`** | **`40.1M`** (`K 40.1` only; **`P = 0.0M`**) | **`0.0 M/h`** | **`0.0 M/h`** | **`0.0 M/h`** | **`6.7 M/h`** (`40.1M` in `T+24h`) | `40.1 M/h` | **PASS** — `1` daytime `~161 s3` sweep (or `0.0M` with optional `b13 L11`). |

*(12 Dec fallback numbers under `Prep-A` / `Prep-B` are even lighter: `Prep-A` Case A overflows only `33.9M K` in `T+24h` with `0.0M` Pig; `Prep-B` overflows only `33.9M K` in `T+24h` under both Case A and Case B.)*

### 2.5 Where the Hub (`02:380:12`) puts `300M+` without overflowing

1. **Keep all `2.87B–3.75B` Pig iron on the colonies (`b11 L11–12`):** every colony smelts its own Pig `2:1` locally over the next `10.4–14.4 d` (`16 Dec`, `b2 ~29`); never haul colony Pig to the Hub.
2. **Direct Imperial starbase shipyard burn:**
   - **Hub (`02:380:12`, `b9=13, b17=2` today):** **`55.0 SB/day` = `302.6M/day`** (`165.0M M + 110.0M K + 27.5M S`).
   - **With Hub `b17 L2 -> L3` (`97.9 min`):** **`110.0 SB/day` = `605.1M/day`** (`330.1M M + 220.0M K + 55.0M S`).
   - **With secondary `#TB` (`02:380:06`, `b17=3`) `b9 L5 -> L13` (`27.2 min`):** **`+110.0 SB/day` (`+605.1M/day`)**, raising empire-wide `s16` burn to **`220.0 SB/day` (`1,210M/day`)** (`eligible_sink_shipyard_planets` already supports multi-yard `s16` sinks once `b9 >= 13`).
3. **Starbase standing-save holds (`s16` = `3.5M` cargo each):** `97 s16` on `29 Nov` hold **`339.5M`**; by `16 Dec` (`~300–450 s16`), standing-save holds absorb **`1.05B–1.58B`** of mobile Hub `M/K/S` surplus safely off the pad (`standing-save-sync` + `night-save`), on top of Hub's static caps (`225–450M P / 51M M / 102–205M K / 25.6M S`).
4. **Staged colony holding + `hub_convoy`:** with `b12>=9` (`51.2M`) and `b13>=10` (`102.4M`), colonies hold their `42M M` and `102M K` safely on-planet and trickle-feed the Hub over `T+0..T+72h` as Starbases clear the yard.

---

## Part 3 — What the bot must be able to do by `16 Dec 14:00 UTC`

| # | Capability needed for Boost Day | Status (`29 Nov`) | Notes / remaining gap before `14 Dec` |
|---|---|---|---|
| 1 | **Read-only Bonus Inventory & `ecoOverview` timer check (`inventory_inspect`)** | **`LANDED 45e3448c`** + parser fix **`BUILT, NOT LANDED`** (`89e04cd0`, Batch 2) | `89e04cd0` fixes `#setting-multi` `Normal / Event Multi Production` and `x5` parsing. |
| 2 | **Guarded operator activation (`inventory_activate`)** | **`BUILT, NOT LANDED`** (`89e04cd0`, Batch 2) | Operator-only, `dry_run=True` default, unique item match + `activate`-only / zero-paid-token / `enableProd` guard + `finally:` cleanup + `eco_overview_before/after`. Never wired to commander/planner. |
| 3 | **IDT multi-production win alert & small-item hold (Part 1)** | **`OPEN`** | Add detection in Transmitter post-spin reconcile for `multi production` / `Mehrfachproduktion` wins -> immediate high-priority alert (plus optional ungated `T+60s` `internalEconomy` capture). Keep `#setting-multi` strictly manual (0 auto-activation). |
| 4 | **Space Pass multi-production claim verification** | **`OPEN`** | Confirm on first Space Pass multi-production task whether claiming deposits into `#setting-multi` (safe) or starts immediately (`backend/planner/_space_pass_hold.py` currently releases at `T-36h`). |
| 5 | **Finite-event payback horizon cap (`event-income-horizon`)** | **`BUILT, NOT LANDED`** (`3ad7e8f2`, Batch 2) | Prevents temporary event loot from distorting `value-plan` / `b10` / long-horizon payback. *(Note: AI-Planner mines use catalog `b1..b4 × speedup`, so a 24 h `×5` boost will not inflate modeled mine payback; verify post-boost `value-plan` 7-day hub inflow behaves cleanly.)* |
| 6 | **Blast furnace `100%` lock during active multi-production** | **`OPEN`** | On `29 Nov 02:15 UTC`, adaptive throttling had `12/14` furnaces paused (`M = 0.21 / 2.35M/h`). Under Case A, pausing `b2` during `×5` loses `+441M` instant Metal (`147 SB`). Add a boost-day `b2 = 100%` guard while `prodLeft > 0` (or explicit operator override toggle) before `15 Dec`. |
| 7 | **Hub fleet-slot relief & colony reserve hygiene** | **`BUILT, NOT LANDED`** (`hub-drain` L1 `ce2a1c23` Batch 1, `lab-jit` `021bf5a8` Batch 1, `reserve-from-stock` `f27f4285` Batch 2, `hub-drain` L2 `6aad5f89` Batch 3) + **`ORDERED`** (`hub-drain` L3) | Keeps Hub slots open for `T-4h` colony drain, `T+6..12h` daytime `K` sweep, and post-boost `hub_convoy` feed without stranding `s3`/`s11` or blocking `b9` orders. |
| 8 | **Overnight Starbase safety & anti-bot protection** | **`LANDED 45e3448c`** (`gate-probation`) + **`BUILT, NOT LANDED`** (`standing-save-sync` `ae4e8ad1` + `night-save` `4ae79449` Batch 3) + **`ORDERED`** (`boot-probation`, `spy-exposure`) | Keeps `300–450 s16` airborne with Hub surplus across `23:00–06:00 UTC` / `03:00–13:30 UTC` quiet hours and cuts anti-bot check risk during the `24 h` boost window. |
| 9 | **T-24h warehouse build prep & optional sink expansion** | **`OPEN`** (manual `build` queue or pre-boost floor) | Can be queued directly at `T-36h..T-24h` (`<= 4.54 h` / `<= 7.09 h` per planet) or backed by a temporary pre-boost minimum-warehouse target (`b11>=11/12, b12>=9, b13>=10, b14>=7`). |
