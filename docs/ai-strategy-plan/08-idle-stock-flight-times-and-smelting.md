# Idle stock: flight times and smelting ahead

**Status: two changes, both live since 2026-11-21. The flight-time correction went live at 22:49 UTC, smelting ahead at 23:00 UTC. Read after 24 hours on 2026-11-23: the flight times hold, furnaces are switched a quarter as often, and Metal no longer holds the builders back; Kryptonite does. See [Reading after 24 hours](#reading-after-24-hours).** Neither is an AI-Planner plan. The first corrects the fleet planner's flight times; the second adds one rule to the furnace control of [plan v4](04-plan-v4-pooled-empire.md).

## The question

On 2026-11-21 at 08:35 UTC the operator asked: "the empire has a lot of resources to be used and they are not being used; some builds require Pig iron and wait, meanwhile the empire has almost 34 million of Pig iron idle across all the planets".

## What the stock looked like

State at 08:57 UTC. Twelve steps were waiting.

| Waiting step | Where | Lacked |
|---|---|---|
| Research Mining technology L14 (8.19 million Pig iron + 4.10 million Kryptonite) | Homeworld | 2.68 million Pig iron; 28.6 million was on the other ten colonies |
| Development center L11 | Three colonies | 68,000 to 105,000 Kryptonite each; two other colonies held 3.0 and 1.25 million |
| Development center L11 and L12, Spice mine L18 | Seven colonies | Metal: 3.77 million in total; the whole empire held 3.5 million |
| Pig iron mine L26 | One colony | 576,000 Kryptonite |

Stock: Pig iron 34.1 million, Metal 3.5 million, Kryptonite 10.4 million, Spice 6.4 million. One of the eleven builders was working.

So the builds were not waiting for Pig iron, with one exception. Three things explained the pile.

1. **Pig iron is the resource the empire makes too much of.** Mines made 3.63 million an hour. The furnaces, all running, could smelt 1.6 million of it. Every other use of Pig iron (mines, Fusion plant, Blast furnace, Mining technology) also costs 1 Kryptonite for every 2 to 3 Pig iron, and 0.75 million Kryptonite was made per hour. About 0.5 million Pig iron an hour had no use. The AI-Planner's own plan of 06:50 needed 39.9 million Pig iron in its first 24 hours against 86 million available.
2. **Furnaces were far below the mines on three colonies**: mine level 23 with furnace 17, 21 with 12, and 21 with 11. The plan held no furnace level for them in 26 weeks.
3. **Stock moved slower than the bot believed.** See the next section.

## The flight times were wrong

The fleet planner estimated a flight as `10 + 4765 × distance ÷ speed` seconds. Matched against the bot's own flights, launch time against the arrival time the fleet list showed, that is 1.5 to 5.6 times too short.

| Slowest ship | Real one-way time to a neighbouring system | The formula said |
|---|---|---|
| Transmitter | 37.8 minutes | 7.6 |
| Large transport | 44.7 minutes | 10.5 |
| Small transport | 57.8 minutes | 17.4 |
| Recycler | 70.8 minutes | 26.1 |

The server's rule, one way in seconds: **1000 × F ÷ √speed**, with the speed of the slowest ship.

| Flight | F | Evidence |
|---|---|---|
| To another system of the galaxy | 240 + 15 × systems apart, counted the short way round the galaxy's 400 | 192 of 220 flights within 1% at 1 to 94 systems; 28 of 30 flights whose short way is 120 to 191 |
| To another galaxy | 1500 per galaxy, whatever the systems | 16 flights at 1, 2 and 4 galaxies |
| Inside one system | Depends on the two planets, not on the positions between them: 107 to 201 for eleven pairs | The planner uses 150 for every pair |

Two consequences were not known before. The next galaxy is as near as 84 systems. And a ship 2.5 times slower needs 1.58 times as long, not 2.5 times.

## What changed

| # | Commit | Live since (UTC, 2026-11-21) | What it does |
|---|---|---|---|
| 1 | `5c8102b` | 22:49:54 | The fleet planner uses the server's rule for every flight time: raids, recycling runs, transports, stationing, and every "per hour" figure and ranking built on them |
| 2 | `beb0620` | 23:00:40 | A furnace keeps running on Pig iron its colony's own waiting steps do not need (smelting ahead) |

**Smelting ahead.** Until then a furnace ran only while a waiting step lacked Metal, on its own colony or anywhere in the empire, and was switched off when those steps were paid for. Steps ask for Metal in lumps; a furnace makes it at a steady rate. On 2026-11-21 between 14:00 and 19:13 the furnaces were switched 52 times, and two Fleet bases each waited about nine hours for one million of Metal. When an anti-bot gate stopped the bot at 19:13, seven of eleven furnaces were off; three hours later the empire held 37.6 million of Pig iron.

The rule:

- The spare is the Pig iron above the cost of the colony's own waiting steps.
- Where the mine makes more Pig iron than the furnace uses, smelting never reduces the spare. The furnace starts once the spare is at least 50,000 and an hour of its use, and runs while any spare is left.
- Where the furnace uses more than the mine makes, it starts with six hours of that shortfall in spare and stops below two hours.
- It does not run while the empire's waiting steps are short of Pig iron, without the energy, or once the colony's Metal warehouse is 85% full.
- A step that itself lacks Pig iron still stops its colony's furnace.

Replayed offline on the live state of 22:53: the furnace orders without the rule leave 182,000 Metal an hour being made; with it, 750,000.

## First minutes live

Read from the live stack with read-only probes. A check that the changes run, not a result.

| Time (UTC) | What was seen |
|---|---|
| 22:50 | Commit 1: a Recycler transport to a neighbouring system reads "1-way 1h 11m · RT 2h 22m" in the plan, where it read "1-way 26m · RT 52m" |
| 23:00 | Before commit 2: five of eleven furnaces were running; the empire held 36.2 million of Pig iron and 2.0 million of Metal |
| 23:01 | Commit 2: the first order tagged `surplus_smelt` switched on the furnace of `02:379:04`, which held 9.84 million of Pig iron above its own steps. `02:381:08` followed at 23:02 |

## Decisions

The operator answered "continue" to the proposal of 09:08 UTC, which named the flight-time correction. Smelting ahead was proposed at 22:27 UTC and built without a further answer, under the operator's standing instruction to build what gives the best result and not ask for decisions.

Taken by the assistant, with how to reverse each:

| Decision | Why | To reverse |
|---|---|---|
| The AI-Planner keeps its old travel assumption | The plan derives its round trips per hour from it, and those size the cargo fleet the shipyards are asked to build. With real times that target grows about fourfold, while Recyclers already carry the plan's transports. It needs its own change | `_plan_travel_seconds` in `backend/planner/ai/_problem_queues.py` |
| One value, 150, for every flight inside a system | The real value depends on the planet pair and no rule was found; 150 is the middle of the eleven pairs seen | `FLIGHT_FACTOR_SAME_SYSTEM` in `backend/core/coords.py` |
| Smelting ahead starts at six hours of spare and stops at two, where the furnace out-uses the mine | A band, so that the furnace is not switched every few minutes | `SURPLUS_SMELT_START_HOURS`, `SURPLUS_SMELT_STOP_HOURS` in `backend/planner/heuristics/_types.py` |
| No smelting ahead above 85% of the Metal warehouse | Room for loot and deliveries | `SURPLUS_SMELT_METAL_FILL_MAX` |
| Smelting ahead is part of `ai_adaptive_execution`, with no setting of its own | Like every rule of plan v4 | `enable_surplus_smelting` in `backend/runtime/bridge/_plan_hybrid.py` |

## What the operator changed on the same day

These sit inside every reading taken after them.

- New target configurations (configuration runs 14 to 19, 14:06 to 17:05 UTC) and manual re-plans.
- Fleet base levels on every colony: fleet slots went from 58 to 84.
- 22 Blast furnace levels were built as fills between 15:22 and 18:10, on three colonies.
- A faster sweep of the home galaxy (`813e92b`, 22:36 UTC).
- Anti-bot gates stopped the bot from 19:13 to 22:08 and from 22:27 to 22:29; a sweep blocked every launch from 08:12 to 08:46 and again from 22:08 to about 22:45.

## Not changed

- **The AI-Planner's travel times.** It still plans with a flight of about ten minutes between colonies and adds two hours of dispatch delay. Its plan of 06:50 needed 1.98 million of cargo an hour between colonies; 0.64 million was delivered over the 24 hours before.
- **Furnace levels.** Two colonies still have furnaces far below their mines (level 17 under mine 25, and 12 under 24). Which levels to build is the plan's choice.
- **Fleet slots between transports and recycling.** A planned transport waits for a slot at its colony. Not measured yet with 84 slots.
- **Sweeps that stop every launch** (`galaxy_scan_block_other_actions`). The operator's setting.

## How it will be judged

Read 24 hours of running time after 23:00 UTC on 2026-11-21. Leave out the hours in which an anti-bot gate or a sweep stopped the bot.

| # | Measure | Before | What would count as working |
|---|---|---|---|
| 1 | Share of furnaces running (`planet_snapshots.economy_rates_json.resource2 = 100`, all colonies, by hour) | Between 38% and 76% from 14:00 to 19:13 on 2026-11-21; 36% when the bot resumed at 22:08 | 85% or more while the empire holds more Pig iron than its waiting steps need |
| 2 | Furnace switches (`action_history`, `THROTTLE_BUILDING`) | 52 between 14:00 and 19:13 on 2026-11-21, 10 an hour | Under 4 an hour |
| 3 | Longest wait named in a furnace reason ("smelting closes gap in N min") | 508 and 571 minutes | Under 120 minutes |
| 4 | Orders tagged `surplus_smelt` in `action_history.details_json` | None | Present; shows the rule acting |
| 5 | Planned against real duration of raids and transports (the `RT` of the action's reason against the fleet row) | 1.5 to 5.6 times too short | Within 5% between systems |
| 6 | Pig iron stock | 34.1 million at 08:57, 37.6 million at 22:08 | Not a mark: it may still rise, since mines out-produce furnaces. Read it next to measure 1 |

The marks are the assistant's; the operator has not confirmed them. Measures 1 to 3 say whether smelting ahead does what it is meant to. Whether more Metal turns into more building is read with the outcomes report of [page 06](06-measurement-for-the-next-plan.md), and the operator's changes of the same day cannot be separated from it.

## Reading after 24 hours

Window: 2026-11-21 23:00 to 2026-11-22 23:38 UTC, 24.1 hours with the bot running; an anti-bot gate stopped it from 13:02:47 to 13:36:07. Read on 2026-11-23.

| # | Measure | Before | Reading | Mark |
|---|---|---|---|---|
| 1 | Share of furnaces running | 38% to 76%; 36% at 22:08 | 78% of the colony hours. By hour between 55% and 94%, and 85% or more in 9 of the 24 hours | Not met |
| 2 | Furnace switches | 10 an hour | 55 in the window, 2.3 an hour: 25 switched on by smelting ahead, 24 off and 4 on by the plan's furnace control, one on by empire smelting, one without a tag | Met |
| 3 | Longest wait named in a furnace reason | 508 and 571 minutes | 948 minutes: `02:381:05` at 21:40, a Development center short of 606,616 Metal. The others named 329, 211 and 29 minutes | Not met |
| 4 | Orders tagged `surplus_smelt` | None | 25 | Met |
| 5 | Planned against real duration of raids, recycling runs and transports | 1.5 to 5.6 times too short | Between systems: 253 of 273 flights within 5% of the plan, the median exactly on it, the longest 4% over. Inside one system: 49 flights at 0.70 to 1.35 times the plan, median 1.04 | Met between systems |
| 6 | Pig iron stock | 34.1 million, 37.6 million | 34.7 million in the two hours before midnight, 25.5 million in the two hours after, 48.1 million in the last two hours of the window | Not a mark |

**Measure 1: the furnaces that stop are saving Pig iron for their own colony.** 21 of the 25 switch-offs give one reason: the step that waits on that colony already has its Metal and still needs Pig iron. The step is the colony's next Pig iron mine level (27 or 28), which costs 3.5 to 5.3 million of Pig iron, and it waits for Kryptonite, not for Pig iron. Smelting ahead leaves a waiting step's Pig iron alone by design, so the furnace stops while the colony saves. The mark was worded for an empire with spare Pig iron; most of the Pig iron of this window was spoken for by those mine levels. The same explains measure 6: the stock rose by 22 million from its low after midnight, and it is savings, not surplus.

**Measure 3: one colony cannot smelt its way to a large step.** `02:381:05` has a small furnace and little Pig iron of its own; 606,616 of Metal at its rate is 16 hours. Smelting ahead does not change that. The Metal has to come by transport, and the reason line counts only the furnace.

**Measure 5: the 20 flights outside 5% are not errors of the rule that were found.** At least 12 were matched to a fleet row that showed a placeholder of 30 minutes each way at launch. The others were matched to the row of another fleet flying to the same target, or left with other hulls than planned. Flights inside one system are as uncertain as [Known problems](#known-problems) says: the plan uses one value for every planet pair.

**What the builders did.** The outcomes report of [page 06](06-measurement-for-the-next-plan.md), by period:

| | Fleet plan, 2026-11-21 08:06 to 23:00 | Smelting ahead, 23:00 to 2026-11-22 09:08 | Large raid first, 09:08 to 23:38 |
|---|---|---|---|
| Hours with the bot running | 10.4 | 9.0 | 11.7 |
| Resources put into buildings, per hour | 4.09 million | 6.24 million | 4.14 million |
| Builders busy, of 11 | 5.23 | 6.65 | 4.97 |
| Server points per hour | 1,979 | 3,659 | 1,912 |
| Metal made per hour | 660,088 | 809,853 | 728,852 |
| Furnace capacity switched on | 69% | 84% | 74% |
| Colony time waiting for Metal | 20% | 10% | 10% |
| Colony time waiting for Kryptonite | 5% | 12% | 26% |
| Next steps short of | Metal 78% | Kryptonite 49%, Metal 15% | Kryptonite 69% |
| Loot per hour, and per raid | 484,712 and 221,674 | 372,338 and 163,006 | 668,667 and 305,206 |

In the first ten hours the empire built half as much again, made a fifth more Metal, and the colonies waited for Metal half as long. That is what smelting ahead was meant to do, but the plan, the operator's 22 furnace levels of the afternoon and the stock that had piled up during the gate of 19:13 to 22:08 are in the same hours, and the reading cannot separate them. In the fourteen hours after, building fell back to where it had been, while Metal stayed off the list of what the next steps lack.

**Kryptonite is now what the builders wait for.** At the end of the window the next 45 steps of the plan cost 65.7 million of Kryptonite, 41.8 million of it for 17 Pig iron mine levels. The mines make about 0.89 million an hour and the fleet brings about 0.33 million. So the answer to the operator's question changes with the day. On 2026-11-21 Pig iron piled up because nothing could turn it into Metal fast enough. On 2026-11-22 Metal is made, and Pig iron piles up as each colony's savings for a mine level that waits for Kryptonite. Which levels the plan builds is the plan's choice; this page changes none of it.

One consequence for the fleet. Recycling is the empire's richest source of Kryptonite per load: 56% of what it brings is Kryptonite, against 28% of raid loot. [Page 07](07-fleet-plan-cargo-to-the-raids.md) notes that a `recycle_min_res_per_hour` of 4,000 would free most of the fleet slots that recycling holds. It would also cut Kryptonite income, so that setting should be weighed against the slots, not raised for the slots alone.

**What else changed in the window.** The large-raid rule of page 07 (09:08 UTC on 2026-11-22). Fleet slots rose to 91. Warehouse levels were a fifth of what was built, against 3% the day before. Sweeps of the home galaxy run in blocks of 50 systems and stop every launch for about three and a half minutes in every fourteen. Eight cargo fleets were lost at `02:266:08` ([page 07](07-fleet-plan-cargo-to-the-raids.md#the-fleets-lost-at-0226608)).

How the numbers were read: `planet_snapshots.economy_rates_json` by hour for measure 1; `action_history` (`THROTTLE_BUILDING`, its reason and the rule in `details_json`) for 2 to 4; the round trip in each fleet order's plan line against the fleet row in `state_snapshots` for 5; `plan_eval_samples` for the stock, the colony time by state and the steps short of a resource; `scripts/plan_outcomes_report.py` for the table; the plan's steps in `ai_planner_active` for the Kryptonite the next steps cost.

## Known problems

- **Flights inside one system are estimated within about 35%.** The real time depends on the planet pair.
- **The AI-Planner and the fleet planner now disagree on flight times.** The plan asks for transports about 35 to 60 minutes later than a real flight needs.
- **Raid yields in the plan fell by half or more.** They were overstated before; nothing was lost. A minimum yield the operator set against the old numbers (`attack_min_res_per_hour`, `recycle_min_res_per_hour`, both 0 on 2026-11-21) would now cut more.
- **Smelting ahead protects only the steps that are waiting now.** A colony may smelt Pig iron that a later step of its own will ask for. Its mine then refills the stock while that step waits for its other resources.
- **Metal piles up where it is made.** It still has to be shipped to the colony that needs it.
- **A furnace stops while its colony saves Pig iron for a step that waits for another resource.** On 2026-11-22 that was the next Pig iron mine level on most colonies, waiting for Kryptonite (see [Reading after 24 hours](#reading-after-24-hours)). The furnace could run until the other resource is in sight; it does not, because the rule cannot tell when that will be.

## Tests

- `tests/unit/combat/test_flight_time_law.py` (16): the times the server showed, the short way round the galaxy, other galaxies, the square root of the speed, and the AI-Planner's unchanged assumption.
- `tests/unit/planner/test_smelting_ahead.py` (10): the two start conditions, the stop marks, the colony's own steps, the empire short of Pig iron, the Metal warehouse, energy, and the switch.
- Full suites on the final code (`beb0620`): 882 passed (unit, goldens, integration and invariants) and 159 passed (end to end).
- Goldens re-recorded for commit 1 with the same number of lines: planner 4, action graph 7, API 28, live 1. None changed for commit 2.
