# Fleet plan: cargo space to the raids

**Status: built on 2026-11-21 and live since 08:06 UTC that day. Not judged yet: see [How it will be judged](#how-it-will-be-judged).** It is not an AI-Planner plan. It changes how the rule-based fleet planner uses fleet slots and cargo ships, whichever planner runs the buildings.

The operator asked for a review of the fleet strategy with two observations: "a lot of attacks on nearby players are being missed" and "we are missing Transmitters so large amounts of cargo can be moved". The review was delivered on 2026-11-21 at 05:10 UTC. The operator answered "yes recycler can be used to transport" and then "go, dont use recycler on attack".

## Why

Both observations were right, and one fact connects them: **raid income is limited by cargo space, not by targets.**

| What the review measured (24 hours to 2026-11-21 05:00) | Value |
|---|---|
| Fleet slots, all colonies | 58 (the game gives one per Fleet base level) |
| Fleets in flight, mean | 53.9: recycling 34.9, transport 10.9, raids 5.8, stationing 2.2, probes 0.1 |
| Brought in by raids | 7.14 million from 32 attacks, about 52,000 per slot per hour |
| Brought in by recycling | 7.45 million from 101 runs, about 9,000 per slot per hour |
| Cargo space of Small and Large transports and Transmitters | 3.78 million: 10% docked, 34% on transports between own colonies, 55% on raids |
| Recyclers | 819, of which 658 docked: 16.4 million of cargo space that carried nothing |

Spy reports of 2026-11-18 to 20 show what the raids leave behind. Eight Spacia planets hold between 10.8 and 58.9 million each, with no fleet and no defence. One attack takes up to half. Seven of the eight can be attacked; the table lists them.

| Spacia | In stock | Raids in three days | Brought home |
|---|---|---|---|
| `02:281:10` | 58.9 million | 0 | 0 |
| `02:323:11` | 41.2 million | 3 | 1.55 million |
| `02:273:14` | 30.4 million | 0 | 0 |
| `02:286:15` | 18.8 million | 2 | 90,240 from the first; the second, four Transmitters, was in flight |
| `02:331:07` | 15.9 million | 3 | 126,060, 12,560 and 24,360 |
| `02:171:07` | 13.9 million | 0 | 0 |
| `02:258:01` | 10.8 million | 0 | 0 |

The server allows three attacks on a Spacia in 24 hours. `02:331:07` used two of its three on fleets that brought home 12,560 and 24,360.

## What was wrong

1. **The planner counted one fleet slot too many per colony.** It assumed Fleet base level + 1; the game gives the level. Full colonies looked free, their recycling runs were ranked first, and the bridge then put all of them on hold. All five dashboards saved between 2026-11-20 08:50 and 2026-11-21 04:57 show 12 recycling runs and no raid in the plan.
2. **A raid went from whichever colony seemed to have a free slot, not from the one with the cargo.** Offline, the planner gave the raid on the 58.9 million Spacia to a colony with 2,100 of cargo space docked.
3. **The homeworld's last slot was kept for Spy probes that the configuration did not let fly.**
4. **Only 12 harvest flights were kept in the plan**, so a raid waiting for a slot disappeared from it.
5. **Recyclers never carried cargo.** A colony whose transports were all in flight shipped nothing, and a third of the transport fleet's cargo space was on flights between own colonies.
6. **A raid took every hull docked at its origin.** A fleet flies at the speed of its slowest hull: twelve Small transports added 72,000 of cargo space to a 757,000 raid and made the trip 29% longer. One raid on a small target also emptied the colony of the cargo ships the next raid needed, and the planner counted the same docked hulls for every target.
7. **Spacia were treated as exempt from the three-attacks rule.** The bot learned of the limit only from the server's refusal (11 refusals in three days, each right after a third attack).
8. **A target kept its spied stock in the plan after it was raided.** On 2026-11-21 between 06:40 and 07:17 three colonies sent four raids to `02:366:15`, which held 65,000 of loot at its last spy report.

## What changed

Three commits, each tested on its own, on top of the measurement of [page 06](06-measurement-for-the-next-plan.md).

| # | Commit | Live since (UTC, 2026-11-21) | What it does |
|---|---|---|---|
| 0 | `12f9b31` | 07:54:00 | Not a fleet change: the measurement of page 06, which also records fleet slots by mission and the plan's fleet actions every five minutes |
| 1 | `c36d363` | 08:02:56 | The planner uses the slot count the game reports. No slot is held for probes while probes may not fly. The origin of a raid is chosen by yield. The plan always keeps the best three raids the cap would cut |
| 2 | `cc9bb05` | 08:04:01 | Transports between own colonies load Small transports first, then Recyclers above a reserve of 20 per colony, and Large transports and Transmitters only when the others cannot carry the load |
| 3 | `edd2110` | 08:06:13 | A raid on an undefended target with a known stock takes cargo hulls only, fastest types first while the loot per hour rises. Every docked hull is counted once. Spacia are limited to three attacks in 24 hours. A target is priced on what own raids left |

Between commits 0 and 1 a fault of the refactor was fixed (`fc1a580`, live at 08:01:35): every `activate_transmitter` command had failed since 23:45 on 2026-11-20 and the commander repeated it tick after tick. It is not a fleet change, but it sits inside every "before" number taken after that time: executed actions fell from about 41 to about 25 per hour over those hours.

The rules are described in [heuristic-strategy.md](../heuristic-strategy.md) (tiers 2 and 4). The code is in `backend/core/transport_hulls.py`, `backend/core/raid_ships.py`, `backend/combat/raid_fleet.py` and `backend/planner/heuristics/_fleet_raid_pairs.py`, `_fleet_target_stock.py`, `_fleet_slot_limits.py`.

## Decisions

Taken by the operator:

- Recyclers may carry transports between own colonies.
- Recyclers never fly attack missions. They are not in the list of raid hulls, so no selection and no fleet note can send one.
- Replace the documented rule that Spacia are exempt from the attack limit (the review flagged it; the operator said go).

Taken by the assistant, with how to reverse each:

| Decision | Why | To reverse |
|---|---|---|
| Transports load Small transports, then Recyclers, then Large transports, then Transmitters | Large transports and Transmitters are worth most on raids. The first version loaded Recyclers before Small transports; Small transports are faster and useless on a raid | `TRANSPORT_HULL_ORDER` in `backend/core/transport_hulls.py` |
| A colony keeps 20 Recyclers for recycling | With a reserve of 4, a replay showed transports taking the Recyclers of small colonies and their recycling runs moving to farther colonies at a lower yield | `RECYCLER_TRANSPORT_RESERVE` |
| A few Recyclers stay behind when raid haulers have to fly anyway | A fleet flies at the speed of its slowest hull; four Recyclers would hold 42 Large transports away 58% longer | `load_transport_hulls` |
| Spare fill never takes another raid hauler and never adds a slower hull type | Spare fill is surplus the trip did not need | `spare_fill_hulls` |
| No combat hulls on a raid against an undefended target | They carry next to nothing (a Small fighter 60, a Battleship 1,000) and are the colony's defence. A defended target still gets every raid hull | `select_raid_fleet` in `backend/combat/raid_fleet.py` |
| The richest raid of a colony takes all its cargo hulls | Fleet slots are short, and one flight with all the cargo uses one slot | `plan_raid_pairs` |

Left as they were, because they are the operator's settings: attacks on active players stay off (`allow_pvp_in_az`), the combat ship quotas, and the order of the slot ladder (probes, transports, colonizing, stationing, then raids and recycling).

## Not built

- **A separate switch for probe scouting** (review item 4). Probes that scout known raid targets still fly only when `allow_galaxy_scan` is on. A new switch means a new setting, and the settings schema was being changed by other work at the same time. Its value also fell: the rich targets hold ten times what the fleet can carry, so stale stock figures no longer cost raids, and own raids are now subtracted. On 2026-11-21 `allow_galaxy_scan` was on again, so probes were flying; the switch matters the next time the scan is turned off.
- **Buying cargo for raids** (review item 5). The plan-sized cargo rule orders Large transports or Small ones, never Transmitters, and stops at the plan's own need plus 900,000. A Transmitter costs 50,000 and carries 250,000. This is the largest remaining gain and it spends resources, so it waits for the operator.
- **Raids ahead of stationing or transports** (review item 6). On 2026-11-21 at 05:17 one stationing flight took all 24 Large transports from the homeworld to `02:379:05` while a raid worth 230,000 per hour waited for a slot.
- **Splitting a colony's hulls** between a short raid on a small nearby target and a long raid on a rich one.
- **Attacks on active players** (review item 7).

## How it will be judged

Read 24 hours after the last of the four commits went live, with the bot running at least 20 of them. Compare with the 24 hours to 2026-11-21 05:00.

| # | Measure | Before | What would count as working |
|---|---|---|---|
| 1 | Brought in by raids and recycling together, 24 hours (`loot_recycle_hourly`) | 14.59 million | More. The assistant expects 18 million or more; less than before means the change did harm |
| 2 | Brought in by raids, 24 hours | 7.14 million from 32 attacks, 223,000 each | More in total and more per attack |
| 3 | Cargo space of Large transports and Transmitters by where it is (`state_snapshots`) | 55% on raids, 34% on own transports, 10% docked | A larger share on raids |
| 4 | Server refusals of a fourth attack on a Spacia (`bash_blocks`) | 11 in three days, each right after a third attack | None right after a third attack. A Spacia may still refuse once a day, when the bot asks up to one flight time too early (see [Known problems](#known-problems)) |
| 5 | Attacks on a rich Spacia that bring home less than 100,000 | Three of seven | None from a colony that had more cargo docked |
| 6 | Brought in by recycling, 24 hours | 7.45 million | It may fall: transports on Recyclers hold slots longer (2 hours 22 minutes for a round trip to a neighbouring system, against 1 hour 29 minutes on Large transports). The fall must be smaller than the gain of measure 2 |

The marks are the assistant's; the operator has not confirmed them. Measures 1 and 2 are the outcome. The others say why.

How to read them: the plan evaluation samples of [page 06](06-measurement-for-the-next-plan.md) hold fleet slots by mission per colony and the plan's fleet actions with their hold reasons every five minutes. The scripts used for the review are named in the measurement record of the session (`fleet_slot_mix.py`, `fleet_cargo_use.py`, `fleet_review.py`).

**The flight times in the review were wrong.** The review and the first version of this page gave a Recycler 52 minutes for a round trip to a neighbouring colony and a Large transport 21. Those figures came from the planner's own formula, not from flights. Measured on the day the changes went live, the round trips take 2 hours 22 minutes and 1 hour 29 minutes: a Recycler is 1.6 times slower than a Large transport, not 2.5 times, and every transport holds its fleet slot 2.7 to 4 times longer than the review said. The loading order of commit 2 still holds, since Recyclers do not raid, but the cost in fleet slots is larger than was assumed when it was chosen. [Page 08](08-idle-stock-flight-times-and-smelting.md) has the measured rule and the correction of the planner's formula.

What else changes in the window must be listed before concluding. Three things are already known: the three-mode galaxy scanner reached `main` at 06:57 UTC on 2026-11-21; while a galaxy sweep runs the commander launches nothing (`galaxy_scan_block_other_actions`), and the sweeps of each window can be read from `galaxy_scan_history`; and the income of an empire that grows rises by itself. Four more arrived on the first day. The operator raised the Fleet bases, which took the fleet slots from 58 to 84, and ran new target configurations. Anti-bot gates stopped the bot from 19:13 to 22:08 and from 22:27 to 22:29. The flight-time correction of [page 08](08-idle-stock-flight-times-and-smelting.md) (22:49) changed which raids and recycling runs rank first. And smelting ahead (same page) changes how much Metal the empire makes.

## First minutes live

Read from the live stack with read-only probes on 2026-11-21. This is a check that the changes run, not a result.

| Time (UTC) | What was seen |
|---|---|
| 07:47 | Before: the plan held 12 recycling runs, all on hold, no raid and no transport. No Small or Large transport and no Transmitter was docked anywhere; at 07:52, 35 of the 58 Large transports and 2 of the 7 Transmitters were on transports between own colonies |
| 07:54 | Measurement live: the first plan evaluation sample and the first `api_boot` event were stored, and the next building order carried its plan rule (`plan_step`) |
| 08:03 | Commit 1: the planner receives the game's slot counts (7 for the homeworld, 6 and 5 for the colonies), and raids are listed in the plan again |
| 08:04 | Commit 2: the plan held eight transports for building steps the plan was waiting on, all on Recyclers (4 to 127 each), two of them together with Small transports |
| 08:05 | The game accepted the first transport on Recyclers: 2 Small transports and 4 Recyclers from `02:379:06` to `02:381:08` |
| 08:06 | Commit 3: raids in the plan name their fleet (`[Fleet: 3x s1]`, cargo hulls only), and a second target of the same colony is on hold because its hulls fly the better raid |
| 08:12 to 08:46 | A sweep of the home galaxy ran and the commander launched nothing |
| 08:47 to 08:55 | Three transports left on 48, 12 and 47 Recyclers, two of them with Small transports |
| 08:50 | The first raid under commit 3: 3 Transmitters alone from the homeworld to `02:331:07`, the Spacia whose earlier attacks had brought 12,560 and 24,360 |
| 11:16 | That raid brought home 750,000, a full load. The three earlier attacks on that Spacia had brought 163,000 together |
| 12:53 and 13:53 | The other two attacks of the day on `02:331:07` left from a colony with two Large transports docked and brought 60,000 each: the weak raid of [Known problems](#known-problems), on a Spacia holding 15.9 million |
| 12:32 | The Mining technology research started. Its Pig iron (2.95 million) had been planned as one flight of 129 Recyclers; in the 24 hours before, the homeworld had received 15 transports, most of 1 to 8 ships |

These rows show that the changes run. They are not a result: the reading of [How it will be judged](#how-it-will-be-judged) is.

**Interim count, not the reading.** Battle reports stored by 22:45 show 5.94 million of loot from 26 raids launched after commit 3, 229,000 each, in 14.6 hours of which the bot was stopped for about three and a half. The baseline was 7.14 million from 32 attacks in 24 hours, 223,000 each. So raids left about twice as often and were no larger on average: 17 of the 26 brought 120,000 or less. Fleet slots rose from 58 to 84 in the same hours.

## Known problems

- **Transports are slower.** A Recycler is the slowest hull: 71 minutes one way to a neighbouring system, against 45 for a Large transport. Transports hold fleet slots for longer, and they keep their place ahead of raids in the slot ladder.
- **Spare fill grows with the Recyclers.** A transport tops itself up with surplus the destination can store, and it may now load every Recycler above the reserve to carry it. At 08:14 the plan held seven transports with 7.1 million of cargo, of which 6.0 million was spare fill, most of it Pig iron; one of them would carry 3.1 million on 128 Recyclers for a need of 90,000 Metal. No harm was found: every colony's Pig iron mine makes more than its Blast furnace uses, so no furnace lives on the stock that leaves, and fuel is small (about 60 Spice for 2 Small transports and 4 Recyclers to a neighbour, read from the colony's stock before and after the launch). No gain was shown either: the empire held 33.7 million of Pig iron and mined 2 million an hour more than its furnaces used. Watch Metal, Kryptonite and Spice: a donor is drained to its cushion, and its own later steps may then need a trip back. To bound it, give `spare_fill_hulls` a limit on the Recyclers it adds.
- **A weak raid can still fly, and did.** When a colony's Large transports and Transmitters are away, the Small transports left behind may raid on their own: at 08:14 the plan held a raid of three Small transports (18,000 for a round trip of 4 hours 37 minutes) on a Spacia holding 15.9 million. It ranks below that colony's recycling runs, so it flies only when nothing better is open, but it then holds a slot for hours and uses one of that Spacia's three attacks. The setting `attack_min_res_per_hour` (0 on 2026-11-21) stops such raids; about 10,000 would have stopped this one.
- **Stationing still moves cargo ships between colonies.** A colony that has just received Large transports raids with them, so the cargo is not lost, but it flies in several small fleets instead of one large one, and each uses one of a Spacia's three attacks.
- **The first raid of a colony takes every cargo hull.** Small nearby targets are raided only when no rich target is open.
- **The bot counts a Spacia's three attacks from the launch; the server counts from the battle.** Six refusals on record give the same rule: the fourth attack may start 24 hours after the oldest of the last three battles (`02:382:07`: battles on 2026-11-21 at 03:28:49, 04:39:23 and 04:43:12, reset at 03:29 the next day). The bot frees the target 24 hours after the oldest launch, one flight time earlier, so it can ask once too early. The server then refuses, the refusal is stored with the server's reset time, and the target stays closed until then; no ship leaves. To close the gap, count battle reports and attack fleets still on their way out instead of launches.
- **The AI-Planner's simulator and the action graph still count Fleet base level + 1 slots.**
- **Stock figures of targets are still as old as their last spy report**, minus own raids. Other players raid the same targets.
- **Five Spacia answer "This user can't be attacked!"** (`01:388:10`, `02:248:15`, `02:086:12`, `02:191:06`, `02:111:14`). The rule is not known; the bot blocks them for six hours and tries again.

## Tests

- `tests/unit/planner/test_fleet_slot_faults.py` (9), `test_recycler_transports.py` (7), `test_raid_fleets.py` (13), and changed cases in `test_strategy.py`, `tests/unit/combat/`, `tests/invariants/test_combat_invariants.py`, `tests/unit/db/test_runtime_db_gateway.py` and `tests/e2e/test_tier2_r2.py`.
- Every commit passed the full suites on its own (unit, goldens, integration and invariants; then end to end): 825 and 159 for the measurement, 834 and 159 for commit 1, 841 and 159 for commit 2, 854 and 159 for commit 3. These runs were made before the three fleet commits were moved on top of the Transmitter fix, which changes one line of wiring and adds one test; the fix passed 826 and 159, and the final code (`edd2110`) passed 855 and 159.
- Replayed offline on the live state of 2026-11-21 04:57 UTC: the old code planned 12 recycling runs, no raid and no transport. The new code plans the homeworld's raid on `02:286:15` with 24 Large transports and 2 Transmitters (1.22 million, 237,000 per hour) and seven transports on 6 to 135 Recyclers for the building steps the plan was waiting on.
