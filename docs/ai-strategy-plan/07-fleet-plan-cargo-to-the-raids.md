# Fleet plan: cargo space to the raids

**Status: built on 2026-11-21 and live since 08:06 UTC that day. Read after 24 hours on 2026-11-22: raids and recycling brought a third more, and so did the fleet slots; see [Reading after 24 hours](#reading-after-24-hours).** A fourth rule, for small raids on targets with an attack cap, went live at 23:55 UTC the same day and met both its marks when read on 2026-11-23: see [After the first day](#after-the-first-day-small-raids-on-capped-targets). A fifth, which puts a large raid first in line for a fleet slot, went live at 09:08 UTC on 2026-11-22 and was read after 24 running hours on 2026-11-23: docked raid cargo fell from 24% to 5.2%, no ready large raid waited behind probes or transports, and one waited past an hour after a colony ship took a freed slot; see [Reading of measures 9 and 10 (2026-11-23)](#reading-of-measures-9-and-10-2026-11-23). **On 2026-11-22 the third commit sent transports alone to a planet whose defence the spy reports hide, and twelve fleets were destroyed (eight before the fix went live and four already in flight): see [The fleets lost at 02:266:08](#the-fleets-lost-at-0226608).** The fix, a sixth commit, went live at 01:06 UTC on 2026-11-23. It is not an AI-Planner plan. It changes how the rule-based fleet planner uses fleet slots and cargo ships, whichever planner runs the buildings.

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

Three commits on the first morning, each tested on its own, on top of the measurement of [page 06](06-measurement-for-the-next-plan.md), a fourth after the first day's raids were read, a fifth after the reading of 24 hours, and a sixth after fleets were lost.

| # | Commit | Live since (UTC, 2026-11-21) | What it does |
|---|---|---|---|
| 0 | `12f9b31` | 07:54:00 | Not a fleet change: the measurement of page 06, which also records fleet slots by mission and the plan's fleet actions every five minutes |
| 1 | `c36d363` | 08:02:56 | The planner uses the slot count the game reports. No slot is held for probes while probes may not fly. The origin of a raid is chosen by yield. The plan always keeps the best three raids the cap would cut |
| 2 | `cc9bb05` | 08:04:01 | Transports between own colonies load Small transports first, then Recyclers above a reserve of 20 per colony, and Large transports and Transmitters only when the others cannot carry the load |
| 3 | `edd2110` | 08:06:13 | A raid on an undefended target with a known stock takes cargo hulls only, fastest types first while the loot per hour rises. Every docked hull is counted once. Spacia are limited to three attacks in 24 hours. A target is priced on what own raids left |
| 4 | `2a4c253` | 23:55:13 | A raid that is small for a target with an attack cap flies only as the first attack on that target in 24 hours. See [After the first day](#after-the-first-day-small-raids-on-capped-targets) |
| 5 | `bb932f2` | 09:08:03 on 2026-11-22 | A large raid that is ready is first in line for a fleet slot of its colony, ahead of probes, transports and stationing. See [Reading after 24 hours](#reading-after-24-hours) and [Reading of measures 9 and 10 (2026-11-23)](#reading-of-measures-9-and-10-2026-11-23) |
| 6 | `afa4df1` | 01:06:44 on 2026-11-23 | A target is neither raided nor probed after a lost battle, or while its spy report hides its fleet and defence, unless the last battle there was won with nothing destroyed on either side. See [The fleets lost at 02:266:08](#the-fleets-lost-at-0226608) |

Between commits 0 and 1 a fault of the refactor was fixed (`fc1a580`, live at 08:01:35): every `activate_transmitter` command had failed since 23:45 on 2026-11-20 and the commander repeated it tick after tick. It is not a fleet change, but it sits inside every "before" number taken after that time: executed actions fell from about 41 to about 25 per hour over those hours.

The rules are described in [heuristic-strategy.md](../heuristic-strategy.md) (tiers 2 and 4). The code is in `backend/core/transport_hulls.py`, `backend/core/raid_ships.py`, `backend/core/raid_slots.py`, `backend/combat/raid_fleet.py`, `backend/combat/raid_risk.py` and `backend/planner/heuristics/_fleet_raid_pairs.py`, `_fleet_harvest.py`, `_fleet_target_stock.py`, `_fleet_slot_limits.py`.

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
| A raid is large from a twentieth of the empire's raid cargo room, or when it can carry everything the target has to give | The first day's raids fall in two groups, 36,000 to 120,000 and 330,000 to 1,000,000, and a twentieth was 190,700. A fixed number would stop a young empire from raiding a Spacia at all | `CAPPED_TARGET_CARGO_DIVISOR` in `backend/combat/raid_fleet.py` |
| A small raid may be the first attack on a capped target in 24 hours, never the second or third | An attack frees up 24 hours after it was flown and the hulls docked at that moment took it. Holding every small raid would leave four colonies that have less cargo room than the floor without a Spacia to raid | `_score_pair` in `_fleet_raid_pairs.py`: without the `attacks_last_24h` condition every small raid is held; without the whole condition none is |
| A large raid that is ready is first in line for a fleet slot of its colony, ahead of probes, transports and stationing | A quarter of the raid cargo space waited docked, most of it for a slot. A raid of one million at 354,000 an hour waited three hours behind probes and transports, and a recycling run brings about 7,000 an hour per slot. On 2026-11-21 the assistant had told the operator it would measure the waiting for slots before changing the rule | Without the `[Large raid]` note (`_assign_attack_item` in `_fleet_harvest.py`) every raid is back in the last tier. The rule is in `backend/core/raid_slots.py`, `gate_non_spy_slot` and `_maybe_hold_reason` |
| A raid is large for this when it is expected to bring a twentieth of the empire's raid cargo room, and at least 100,000 | The floor of commit 4, read on the load instead of the cargo room, so that a large fleet sent to a poor target does not jump the queue. The 100,000 keeps the old order for a young empire, where the rule was not measured | `LARGE_RAID_MIN_LOOT` and `is_large_raid_loot` in `backend/combat/raid_fleet.py` |
| A target whose spy report hides its fleet and defence is raided only after a battle there was won with nothing destroyed on either side | The report cannot tell a harmless planet from one that destroys every fleet: `02:400:05` and `02:266:08` give the same report. A battle with no loss on either side shows there was nothing to shoot. A battle that destroyed defender units was won by combat hulls, and the next raid would bring none | `raid_risk_reason` in `backend/combat/raid_risk.py`: return an empty string for a hidden defence |
| After a lost battle a target whose row names no fleet and no defence is blocked until a later report reads them | The row is wrong, and the next fleet would be picked on the same wrong row. A target whose row names its defence is left to the combat simulator as before: `02:378:15` was lost once and then won six times with more hulls | The first branch of `raid_risk_reason` |
| A blocked target is not probed either | Each probe sent to these planets is shot down, and a report that hides the defence changes nothing | The planner plans a probe only for a target it may raid (`_classify_occupied_target`); the block uses the fields that rule reads |
| The block is worked out from the battle reports and spy reports each time the target rows are built, and nothing is stored | It covered the losses already in the database the moment it went live, and it ends by itself with the first battle won there or the first report that reads the planet, also when the operator does either by hand | `apply_raid_risk_blocks` in `backend/runtime/bridge/_raid_risk.py`; without the call in `enrich_raid_target_rows` no target is blocked |
| No recall command was built on the night of the losses | Four fleets were still on their way. Recalling them means new clicks in the live fleet screen with no test behind them, for transports that cost 256,000 resources to build. The operator was told at once and can recall them in the game | Build a `recall_fleet` command on the `recallFleet` forms that `backend/parsing/overview.py` already reads |
| A colony ship still leaves before a large raid; a transport waits for one only when slots are short; a stationing flight always waits | A new colony is worth more than a raid. A transport may be what a builder waits for, and on this empire it rides on Recyclers and Small transports. A stationing flight is never urgent and can take the hulls the raid needs | `keep_slots_for_large_raids` in `backend/core/raid_slots.py` |

Left as they were, because they are the operator's settings: attacks on active players stay off (`allow_pvp_in_az`), the combat ship quotas, and the order of the slot ladder (probes, transports, colonizing, stationing, then raids and recycling).

## Not built

- **A separate switch for probe scouting** (review item 4). Probes that scout known raid targets still fly only when `allow_galaxy_scan` is on. A new switch means a new setting, and the settings schema was being changed by other work at the same time. Its value also fell: the rich targets hold ten times what the fleet can carry, so stale stock figures no longer cost raids, and own raids are now subtracted. On 2026-11-21 `allow_galaxy_scan` was on again, so probes were flying; the switch matters the next time the scan is turned off.
- **Buying cargo for raids** (review item 5). The plan-sized cargo rule orders Large transports or Small ones, never Transmitters, and stops at the plan's own need plus 900,000. A Transmitter costs 50,000 and carries 250,000. This is the largest remaining gain and it spends resources, so it waits for the operator.
- **Raids ahead of stationing or transports** (review item 6). On 2026-11-21 at 05:17 one stationing flight took all 24 Large transports from the homeworld to `02:379:05` while a raid worth 230,000 per hour waited for a slot. Built for large raids on 2026-11-22 (commit 5); a small raid still waits behind them.
- **Splitting a colony's hulls** between a short raid on a small nearby target and a long raid on a rich one.
- **Attacks on active players** (review item 7).

## How it will be judged

Measures 1 to 6: read 24 hours after commit 3 went live, with the bot running at least 20 of them, and compare with the 24 hours to 2026-11-21 05:00. Measures 7 and 8 belong to commit 4: read them over 24 running hours after 23:55 UTC on 2026-11-21 and compare with the first day. Measures 9 and 10 belong to commit 5: read them over 24 running hours after 09:08 UTC on 2026-11-22.

| # | Measure | Before | What would count as working |
|---|---|---|---|
| 1 | Brought in by raids and recycling together, 24 hours (`loot_recycle_hourly`) | 14.59 million | More. The assistant expects 18 million or more; less than before means the change did harm |
| 2 | Brought in by raids, 24 hours | 7.14 million from 32 attacks, 223,000 each | More in total and more per attack |
| 3 | Cargo space of Large transports and Transmitters by where it is (`state_snapshots`) | 55% on raids, 34% on own transports, 10% docked | A larger share on raids |
| 4 | Server refusals of a fourth attack on a Spacia (`bash_blocks`) | 11 in three days, each right after a third attack | None right after a third attack. A Spacia may still refuse once a day, when the bot asks up to one flight time too early (see [Known problems](#known-problems)) |
| 5 | Attacks on a rich Spacia that bring home less than 100,000 | Three of seven | None from a colony that had more cargo docked |
| 6 | Brought in by recycling, 24 hours | 7.45 million | It may fall: transports on Recyclers hold slots longer (2 hours 22 minutes for a round trip to a neighbouring system, against 1 hour 29 minutes on Large transports). The fall must be smaller than the gain of measure 2 |
| 7 | Second and third attacks in 24 hours on a Spacia flown by a small fleet (under a twentieth of the raid cargo room, and not able to empty the target) | 7 of the 22 raids on Spacia launched from 08:06 to 23:30 on 2026-11-21 | None planned by the bot. The operator's own attacks are not bound by the rule |
| 8 | Cargo room per attack on the seven rich Spacia of the first day | 349,000 (7.32 million on 21 attacks) | More. Raid income (measure 2) must not fall because of the raids that now wait |
| 9 | Share of the raid cargo space that is docked, and share of their time that Transmitters are docked (`state_snapshots`) | 24% and 28% in the 24 hours to 2026-11-22 08:06 | Lower |
| 10 | Longest time a large raid that was ready waited for a slot (`plan_eval_samples`) | Three hours, from 04:30 to 07:36 on 2026-11-22 | Under one hour. Raid income (measure 2) per fleet slot should rise |

The marks are the assistant's; the operator has not confirmed them. Measures 1 and 2 are the outcome. The others say why.

How to read them: the plan evaluation samples of [page 06](06-measurement-for-the-next-plan.md) hold fleet slots by mission per colony and the plan's fleet actions with their hold reasons every five minutes. The scripts used for the review are named in the measurement record of the session (`fleet_slot_mix.py`, `fleet_cargo_use.py`, `fleet_review.py`).

**The flight times in the review were wrong.** The review and the first version of this page gave a Recycler 52 minutes for a round trip to a neighbouring colony and a Large transport 21. Those figures came from the planner's own formula, not from flights. Measured on the day the changes went live, the round trips take 2 hours 22 minutes and 1 hour 29 minutes: a Recycler is 1.6 times slower than a Large transport, not 2.5 times, and every transport holds its fleet slot 2.7 to 4 times longer than the review said. The loading order of commit 2 still holds, since Recyclers do not raid, but the cost in fleet slots is larger than was assumed when it was chosen. [Page 08](08-idle-stock-flight-times-and-smelting.md) has the measured rule and the correction of the planner's formula.

What else changes in the window must be listed before concluding. Three things are already known: the three-mode galaxy scanner reached `main` at 06:57 UTC on 2026-11-21; while a galaxy sweep runs the commander launches nothing (`galaxy_scan_block_other_actions`), and the sweeps of each window can be read from `galaxy_scan_history`; and the income of an empire that grows rises by itself. Four more arrived on the first day. The operator raised the Fleet bases, which took the fleet slots from 58 to 84, and ran new target configurations. Anti-bot gates stopped the bot from 19:13 to 22:08 and from 22:27 to 22:29. The flight-time correction of [page 08](08-idle-stock-flight-times-and-smelting.md) (22:49) changed which raids and recycling runs rank first. And smelting ahead (same page) changes how much Metal the empire makes. Commit 4 itself went live 16 hours into the window of measures 1 to 6.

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
| 12:53 and 13:53 | The other two attacks of the day on `02:331:07` left from a colony with two Large transports docked and brought 60,000 each, on a Spacia that held 20.2 million at its spy report of 09:30: the small raids of [After the first day](#after-the-first-day-small-raids-on-capped-targets) |
| 12:32 | The Mining technology research started. Its Pig iron (2.95 million) had been planned as one flight of 129 Recyclers; in the 24 hours before, the homeworld had received 15 transports, most of 1 to 8 ships |

These rows show that the changes run. They are not a result: the reading of [How it will be judged](#how-it-will-be-judged) is.

**Interim count, not the reading.** Battle reports stored by 22:45 show 5.94 million of loot from 26 raids launched after commit 3, 229,000 each, in 14.6 hours of which the bot was stopped for about three and a half. The baseline was 7.14 million from 32 attacks in 24 hours, 223,000 each. So raids left about twice as often and were no larger on average: 17 of the 26 brought 120,000 or less. Fleet slots rose from 58 to 84 in the same hours.

## After the first day: small raids on capped targets

Read on 2026-11-21 at 23:30 UTC from `raid_history`, `spy_targets` and the executed actions. Thirty-six raids left after commit 3 went live, 22 of them on Spacia. Seven rich Spacia used all three attacks the server allows in 24 hours:

| Spacia | Systems from the homeworld | In stock at its last spy report | The three attacks: launch (UTC), fleet, cargo room |
|---|---|---|---|
| `02:373:05` | 7 | 1.29 million, after the first two raids | 10:43, 28 Large transports, 840,000. 12:59, 13 Large, 390,000. 16:16, 3 Transmitters, 750,000 |
| `02:349:09` | 31 | 3.18 million | 09:28, 2 Large, 60,000. 13:00, 4 Large, 120,000. 13:12, 4 Large, 120,000 |
| `02:339:07` | 41 | 8.19 million | 09:55, 2 Large, 60,000. 12:32, 6 Small transports, 36,000. 14:22, 15 Large, 450,000 |
| `02:331:07` | 49 | 20.2 million | 08:50, 3 Transmitters, 750,000. 12:53, 2 Large, 60,000. 13:53, 2 Large, 60,000 |
| `02:323:11` | 57 | 33.0 million | 17:52, 3 Transmitters, 750,000. 23:03, 4 Transmitters, 1,000,000. 23:04, 15 Large, 450,000 |
| `02:308:03` | 72 | 16.3 million | 17:15, 7 Small, 42,000. 19:01, 2 Large, 60,000. 23:19, 3 Transmitters, 750,000 |
| `02:303:16` | 77 | 31.7 million | 14:30, 4 Large, 120,000. 15:03, 2 Large, 60,000. 16:16, 13 Large, 390,000 |

Eleven of the 21 attacks carried 36,000 to 120,000: 798,000 of cargo room together, on planets where one attack can take 1.6 to 16 million. The 21 attacks carried 7.32 million of cargo room, 349,000 each.

**Why it happens.** An attack on a Spacia frees up 24 hours after it was flown, one attack at a time. A large fleet is in flight most of the day (Transmitters need about five hours for the round trip to `02:331:07`), so the hulls docked when an attack frees up are mostly the two to four Large transports of a small colony, or Small transports left behind. The planner sent them, because any raid with a positive yield flies while `attack_min_res_per_hour` is 0. By 16:16 the four nearest rich Spacia had no attack left. The large fleets that came home later flew 56 to 72 systems, to `02:323:11` and `02:308:03`, or to the inactive player `02:400:05`, who had little left: eleven Large transports went there twice, for an expected 307,000 and 154,000.

**The rule (commit 4, `2a4c253`, live since 23:55:13 UTC on 2026-11-21).** A raid is *large* when its cargo room reaches a twentieth of the raid cargo room the empire owns (Small and Large transports and Transmitters, docked at a raid origin or in flight: 3.81 million that evening, so 190,700), or when it can carry everything the target has to give. On a Spacia, and on an active player if attacks on players are ever turned on, a raid that is not large flies only as the first attack on that target in 24 hours. That leaves two attacks for a large fleet. A small raid that would be a second or third attack is not chosen and takes no hull. Its target stays in the plan and says why: `[Hold: fleet too small for a target attacked in the last day (120,000 of 190,700 cargo room)]`. Inactive players have no attack limit and are raided as before. A target whose stock is unknown is not held, and neither is the first fight of the tutorial.

Applied to the first day's launches as they were, the rule lets four of the eleven small raids fly, each the first attack on its target in 24 hours (282,000 of cargo room), and holds seven (516,000). Seven attacks would have stayed open for a large fleet: two each on `02:331:07` and `02:349:09`, one each on `02:339:07`, `02:303:16` and `02:308:03`. This is a count over what was flown. With the rule the day would have gone differently, and the count does not say how.

**What it should do, and what it may cost.** If the large fleets use the attacks kept for them, each carries 330,000 to 1,000,000 instead of 36,000 to 120,000, and the large fleets fly shorter trips. If they do not, the cost is the load of the raids that waited: at most 516,000 on the first day. The assistant expects a gain of a few hundred thousand a day. That is an estimate from one day's launches, not a measurement; measures 7 and 8 of [How it will be judged](#how-it-will-be-judged) decide.

**Considered and not chosen.**

- *Holding every small raid on a capped target.* It keeps all three attacks for large fleets. But at 23:24 four colonies had less raid cargo room than the floor, docked and in flight together (144,000, 144,000, 120,000 and 36,000): they could not raid a rich Spacia at all, and the load of their raids would be lost for certain, while the gain depends on the large fleets.
- *A fixed floor of 250,000*, one Transmitter. A young empire could not raid a Spacia.
- *Checking again at launch.* The `attack` command chooses the fleet from the hulls docked at that moment, so a raid planned as large could leave small if its hulls left in between. On the first day the fleet sent differed from the plan in 2 of 36 launches, and both times it was larger (see [Known problems](#known-problems)). The command also serves the operator's own attacks, and those stay the operator's choice.

**How to read measures 7 and 8.** The plan evaluation samples count the hold as `fleet too small for a target attacked in the last day` under `fleet_actions`. The raids themselves:

```sql
select to_char(to_timestamp(r.attacked_ts), 'DD HH24:MI') as launch,
       r.target_coords,
       substring(r.outcome from '\(([^)]*)\)') as fleet,
       (select count(*) from raid_history p
         where p.target_coords = r.target_coords
           and p.attacked_ts < r.attacked_ts
           and p.attacked_ts >= r.attacked_ts - 86400) as attacks_in_the_24_hours_before,
       t.pig_iron + t.metal + t.kryptonite + t.spice as stock_at_last_spy_report
  from raid_history r
  join spy_targets t on t.coords = r.target_coords
 where t.is_spacia = 1
   and r.attacked_ts >= extract(epoch from timestamptz '2026-11-21 23:55:13+00')
 order by r.attacked_ts;
```

A Small transport (`s1`) carries 6,000, a Large one (`s2`) 30,000 and a Transmitter (`s3`) 250,000. A raid is small when its cargo room is under the floor and under half the stock. The stock is the one of the last spy report, which may be older or newer than the raid.

**Reading of measures 7 and 8 (2026-11-23).** Window: the 24 hours the bot ran after commit 4, 2026-11-21 23:55 to 2026-11-23 00:36 UTC; anti-bot gates stopped it from 13:02 to 13:36 and from 23:38 to 23:45 on 2026-11-22.

| # | Measure | Before | Reading | Mark |
|---|---|---|---|---|
| 7 | Second and third attacks in 24 hours on a Spacia flown by a small fleet | 7 of 22 raids on Spacia | None by the bot's own books. 21 raids were a second or third attack: 15 carried 240,000 to 1,750,000, and 6 carried 60,000 to 180,000 to three Spacia that held no more than that in the bot's books (`02:382:07`, `02:390:15`, `03:379:13`). Three of those six came home full (119,997 of 120,000; 120,000; 60,000), so the planet held more than the books said | Met, but for stock figures that were too low |
| 8 | Cargo room per attack on the seven rich Spacia of the first day | 349,000 (7.32 million on 21 attacks) | 590,000 (8.25 million on 14 attacks). Three of the 14 were small first attacks: 102,000, 24,000 and 102,000 | Met |

Raid income did not fall. Counted the same way for both days (raids launched in the window, each matched to its battle report), the window brought 11.72 million from the 49 raids with a report, 239,000 each, against 10.55 million from 54 raids, 195,000 each, in the first 24 hours. Spacia brought 11.42 million against 6.60 million. Inactive players brought 0.30 million against 3.95 million (a Spacia that has vanished since is counted with them): `02:400:05` was nearly empty by then, and eight fleets were destroyed at `02:266:08` ([The fleets lost at 02:266:08](#the-fleets-lost-at-0226608)).

Two things inside the window weaken the comparison. Commit 5 went live at 09:08 UTC on 2026-11-22, nine hours into it, and the large fleets of the afternoon left sooner because of it. And one large raid brought nothing: the seven Transmitters that left for `02:358:15` at 07:36 UTC found the Spacia gone when they arrived at 09:00 ("Your embattled fleet found no more enemy when arriving!"). It had been spied at 06:52 with 7.6 million.

The books are too low where a Spacia was not spied again between raids: the bot subtracts its own raids from the last report and adds nothing for what the planet makes. `03:379:13` had no report in the window.

## Reading after 24 hours

Window: 2026-11-21 08:06 to 2026-11-22 08:06 UTC. The bot ran 21 hours 3 minutes of it; anti-bot gates stopped it from 19:13:43 to 22:08:31 and from 22:27:27 to 22:29:37. Compared with the 24 hours to 2026-11-21 05:00. Measures 1, 2 and 6 use `loot_recycle_hourly` by the hour, so the reading covers 08:00 to 08:00.

| # | Measure | Before | Reading | Mark |
|---|---|---|---|---|
| 1 | Brought in by raids and recycling together | 14.59 million | 19.61 million, a third more | Met: more, and above the 18 million the assistant expected. But see the fleet slots below |
| 2 | Brought in by raids | 7.14 million from 32 attacks, 223,000 each | 10.71 million from 52 attacks, 206,000 each | Half met: half as much again in total, 8% less per attack |
| 3 | Cargo space of Small and Large transports and Transmitters by where it is | 55% on raids, 34% on own transports, 10% docked | 59% on raids, 17% on own transports, 24% docked | Met by a little: transports gave up half their share, and most of it went to the dock, not to raids |
| 4 | Server refusals of a fourth attack on a Spacia | 11 in three days, each right after a third attack | 1, on `02:358:15` at 01:55, eleven minutes before the server's reset | Met. It is the early question described in [Known problems](#known-problems) |
| 5 | Attacks on a rich Spacia that bring home less than 100,000 | Three of seven | 10 of the 21 with a battle report so far, on Spacia holding 3 million or more | Not met in what it was meant to stop. No colony held cargo back: the rule that picks the fleet sends every Large transport and Transmitter docked at the origin to a rich target, and there were two to four of them, or only Small transports. Commit 4 answers the second and third attack of a day |
| 6 | Brought in by recycling | 7.45 million from 101 runs | 8.91 million from 116 runs | It rose instead of falling |

Measure 3 was worded "Large transports and Transmitters" when it was set; the figure before came from all three cargo hulls, so the reading uses the same. For Large transports and Transmitters alone it reads 57% on raids, 33% on transports and 10% docked before, and 62%, 13% and 25% now.

**The fleet slots rose by as much as the income.** The operator raised the Fleet bases during the day: 58 slots before, 77.8 on average over the window, 91 by its end. Per fleet slot and day the empire brought in 251,000 before and 252,000 now. Raids hold twice the slots they held (11.3 fleets in flight on average, against 5.8) and bring 0.95 million per slot and day against 1.23 million; recycling holds 50.9 against 34.9 and brings 175,000 against 213,000. So the reading cannot say that the fleet change raised the income. It says what the change did to the mechanics: raids fly with cargo hulls alone and fill them, transports ride on Recyclers, the three attacks on a Spacia are counted in advance, and Metal and Kryptonite from raids rose from 3.52 to 5.69 million.

**What the reading found: raid cargo waits for a fleet slot.** A quarter of the raid cargo space was docked on average (907,000 of 3.8 million), and 73% of that sat on a colony with no free fleet slot, another 18% on a colony with one free slot, which the plan keeps for probes or a transport. Transmitters, the best raid hull, were docked 28% of the time. One night shows why. At about 04:28 on 2026-11-22 four Transmitters came home to the homeworld. The plan had their next raid ready, one million from `02:358:15` at 354,000 per hour, and held it: first because the one free slot was kept for Spy probes, then because the slots were full. Slots that recycling runs freed went to transports, which the slot ladder puts first. The raid left at 07:36, three hours later, with all seven Transmitters.

The slots are full of recycling. It held 50.9 of the 77.8 slots on average. Since the flight times were corrected ([page 08](08-idle-stock-flight-times-and-smelting.md), 22:49 UTC) the plan shows what these runs take: of 74 runs sent between then and the end of the window, 55 have a round trip of more than 12 hours and 26 of more than a day, and 54 are planned to bring under 4,000 per hour. A typical one is three Recyclers to `02:169:07` for 65,000 in 28 hours: 2,300 per hour for a fleet slot held a day. Nothing stops them: `recycle_min_res_per_hour` is 0, and when a run is chosen the raid fleet is away, so no better use of the slot is in sight.

**What else changed in the window.** Fleet slots, as above. New target configurations and manual re-plans by the operator. Sweeps: the commander launches nothing while one runs, and since 23:17 the home galaxy is swept in blocks of 50 systems, about three and a half minutes in every fourteen. The hourly action cap refused 24 commands between 15:00 and 17:00. Probes and sweeps were switched off from 22:45 to 23:19 (`allow_galaxy_scan`). The flight-time correction at 22:49, smelting ahead at 23:00 and commit 4 at 23:55 are inside the window. Three Spacia in the next galaxy disappeared from the map during the night.

**What followed from it (commit 5, `bb932f2`, live since 09:08:03 UTC on 2026-11-22).** A raid that is ready and expected to bring at least a twentieth of the empire's raid cargo room, and never less than 100,000, is now first in line for a fleet slot of its colony. Its plan line ends in `[Large raid]`. No slot is kept from it for a probe, a transport or a stationing flight; only full slots and a slot kept for a colony ship hold it. While it is ready, the colony's stationing flights wait, and its probes, transports, recycling runs and smaller raids wait when the colony has no more free slots than large raids ready. They say why: `[Hold: a large raid of this colony leaves first (9/10 fleets in flight)]`. A smaller raid keeps its old place.

Replayed on the game state stored at 04:29:42 that night, the code before commit 5 holds the homeworld's raid of three Transmitters for the slot kept for probes and lets the probe leave; commit 5 lets the raid leave and holds the probe. The replay is not the live plan of that minute: the stored state carries no raid history, so the replay does not know which targets had used their attacks and picks another one. The slot is the same.

What it should do: a raid fleet that comes home takes the slot it just freed, instead of waiting behind every probe and transport of its colony. The assistant expects the docked share of the raid cargo space to fall and raids to bring one to two million more a day if half of the docked cargo flies. That is an estimate; measures 9 and 10 decide. What it may cost: a transport or a probe waits one slot longer, about fifteen times a day.

**First launches under commit 5.** This shows that the rule acts; it is not the reading. At 09:46 a probe of `02:380:06` waited for that colony's large raid, which left at 09:47 (198,000 planned), and the hold was gone from the next plan sample. The seven Transmitters came home to the homeworld at 10:25:34 with all ten slots in flight and a transport waiting for a slot since 10:21. They left again at 10:28:40 for `02:339:07`, 1.75 million planned at 413,552 an hour: three minutes after they docked, against three hours the night before. The transport was ready for the next free slot at 10:42.

The recycling runs are untouched. `recycle_min_res_per_hour` stays the operator's lever: a value of 4,000 would have refused 54 of the last 74 runs, which held 71% of the slot time those runs will take and were planned to bring 44% of their load.

How the numbers were read: `loot_recycle_hourly`; `raid_history` matched to `battle_reports` by target in launch order (54 raids were launched in the window, 46 had a report at 08:15); `state_snapshots` for where the cargo hulls were (taken only while the bot runs, 111 in the window); `plan_eval_samples` for slots by mission and for docked cargo against free slots (243 samples); `bash_blocks`; and the plan line stored with each recycling order (`action_history.details_json`).

## Reading of measures 9 and 10 (2026-11-23)

Window: the first 24 hours the bot ran after commit 5 (`bb932f2`), from 2026-11-22 09:08:03 to 2026-11-23 09:48:38 UTC (measured from `runtime_events`). Anti-bot gates stopped automation twice inside the span, from 13:02:47 to 13:36:07 (33 minutes 20 seconds) and from 23:38:37 to 23:45:52 (7 minutes 15 seconds) on 2026-11-22, 40 minutes 35 seconds in all; no later gate or pause occurred before 09:52:09 on 2026-11-23. Twenty short API restarts (`api_boot` rows in `runtime_events`: three between 00:07:42 and 01:06:44 and seventeen between 05:43:23 and 09:39:22 on 2026-11-23, plus an eighteenth right after the window at 09:50:50), about 20 seconds each, were counted and left in the running clock.

| # | Measure | Before | Reading | Mark |
|---|---|---|---|---|
| 9 | Share of the raid cargo space that is docked, and share of their time that Transmitters are docked (`state_snapshots`) | 24% and 28% in the 24 hours to 2026-11-22 08:06 | 5.2% and 1.6% (measured on 124 snapshots in the window: all three raid cargo hulls averaged 3.99 million of cargo room, 91.0% on raids, 3.8% on own transports, 5.2% docked and 0.0% on stationing; the seven Transmitters spent 98.4% of their time on raids and 0.0% on transports; Large transports and Transmitters alone read 5.0% docked, 92.8% on raids and 2.3% on transports. Measured on 274 five-minute `plan_eval_samples`, docked raid cargo averaged 199,000 against 907,000 before: 69% on colonies with no free slot, 29% with one free slot, 2% with two or more) | Met |
| 10 | Longest time a large raid that was ready waited for a slot (`plan_eval_samples`), and raid income per fleet slot | Three hours, from 04:30 to 07:36 on 2026-11-22; 0.97 million per attack slot in the 24 running hours before commit 5 (11.13 million won across 58 battles on 11.5 attack slots, measured) | Zero minutes behind probes, transports or stationing; 50 minutes at most behind full slots alone (10 samples, 04:40:15 to 05:30:13 on 2026-11-23 for `02:380:12` -> `02:303:16`, 11/11 slots in flight, dispatched at 05:37:43); 78 minutes inside the window once a colony ship took a freed slot (16 samples, 08:28:48 to 09:47:11 on 2026-11-23 for `02:379:05` -> `02:349:09`, still held at 09:48:38 and dispatched at 10:05:29, 97 minutes after 08:28:48; 92 minutes in the window if counted from 08:15:37 when 19 of the 24 Large transports waited for `02:339:07`). Raid income per attack slot rose 10% to 1.07 million (16.19 million won across 44 battles in `battle_reports` by `ts` on 15.2 attack slots, measured; 160,000 per total fleet slot against 143,000 before) | Half met: under one hour against probes, transports and full slots alone, over one hour once behind a colony ship; raid income per slot rose |

In the 274 measured plan samples, no ready `[Large raid]` waited behind a probe, a transport or a stationing flight (probes and transports yielded to one in 15 samples), docked raid cargo fell from a quarter of the fleet to a twentieth, and the single wait past an hour happened because a colony ship took `02:379:05`'s freed slot at 08:29:30, an exception commit 5 deliberately kept, leaving all nine slots of that colony in flight past the close of the window. Over the same 24 running hours, measured four-resource loot from won battles in `battle_reports` (by `ts`) rose from 11.13 million to 16.19 million and from 0.97 million to 1.07 million per attack fleet slot (the 24 running hours before commit 5 span 2026-11-21 06:11:06 to 2026-11-22 09:08:03 UTC, excluding the 2 hours 57 minutes of anti-bot gates on 2026-11-21; five-minute slot samples cover the 259 rows from 07:54, when commit 0 went live, to 09:05). How much of the higher raid income came from commit 5 cannot be separated from the confounders that ran in the same hours.

**Confounders in the window (all times UTC, measured).**

- **The raid cargo fleet shrank on losses at `02:266:08` and then grew past its starting size on shipyard orders.** Eleven of the twelve lost battles at `02:266:08` were stored in `battle_reports` (`outcome = 'loss'`) inside the window (the first was stored before commit 5 at `2026-11-22 08:43:24`, `attacker_lost_spice = 10,400`): `2026-11-22 15:23:04` (`10,400`), `16:33:43` (`10,400`), `16:44:27` (`10,400`), `23:05:32` (`10,400`), `23:12:56` (`20,800`), and on `2026-11-23` `00:32:55` (`5,200`, battle `00:22:42`), `00:32:55` (`10,400`, battle `00:31:33`), `03:24:37` (`25,000`), `03:35:49` (`20,800`), `03:58:41` (`8,800`) and `05:12:12` (`39,600`, battle `05:11:38`: 18 Small transports dispatched `2026-11-22 21:49:26`). In `state_snapshots`, owned raid cargo room fell from 3,754,000 at `2026-11-22 09:15:28` (54 Small, 56 Large, 7 Transmitters) to 3,304,000 between `2026-11-23 00:39:21` and `02:21:34` (54 Small, 41 Large, 7 Transmitters). Between `02:28:45` and `05:34:10` on `2026-11-23`, the plan-sized cargo rule ordered 63 Large transports and 12 Small transports (`action_history`), lifting raid cargo room to 5,356,000 at `06:55:25` and 5,200,000 at `09:39:27` (35 Small, 108 Large, 7 Transmitters).
- **The raid-risk block (commit 6, `afa4df1`)** went live at `2026-11-23 01:06:44`, stopping further raids and probes on `02:266:08`, `02:156:07` and `02:120:09`.
- **The specialization loot share (57% in place of 50%) and fourth daily attack on Spacia (`9f4f2b7`, `0a36aec`)** went live at `2026-11-23 06:12:20`, and **the 14-planet limit and AI-Planner hand-off (`4a7928e`, `1763407`, `8e2edc2`)** went live at `2026-11-23 08:09:35`, which put the colony ship on `02:379:05` ahead of its large raid at `08:28:48`.
- **Fleet slots and short API restarts.** Fleet slots across colonies averaged 101.2 in the window (100.4 in flight: 75.6 recycling, 15.2 raids, 9.2 transports, 0.2 probes, 0.1 colonizing, 0.1 stationing; 274 `plan_eval_samples`), against 77.8 in the first-day window. Twenty short `api_boot` restarts ran inside the window on `2026-11-23` (`00:07:42` to `01:06:44` three times, and `05:43:23` to `09:39:22` seventeen times; an eighteenth followed at `09:50:50`).

## The fleets lost at 02:266:08

Found by the assistant on 2026-11-23 at 00:17 UTC, while reading the battle reports for the marks above. The operator was told at 00:43 UTC.

**What happened.** `02:266:08` is the planet Swan of the inactive player hunter_z, 114 systems from the homeworld. Its spy reports showed 47.9 million in stock on 2026-11-21 and 62.4 million at 06:30 UTC on 2026-11-22. None of them read its fleet or its defence, and the bot stored that as none. From 02:56 UTC on 2026-11-22 the bot sent it twelve raids of Small and Large transports alone, each a small fleet left over at a colony: 24,000 to 120,000 of cargo room, round trips of 11 to 15 hours, 1,600 to 10,600 per hour in the plan.

| Launch (UTC, 2026-11-22) | From | Fleet | Battle (UTC) | Report stored (`ts`, UTC) | `attacker_lost_spice` | Result |
|---|---|---|---|---|---|---|
| 02:56:49 | `02:381:05` | 2 Large transports | 08:41:57 | 08:43:24 | 10,400 | Destroyed in two rounds, no loot |
| 09:37:34 | `02:379:05` | 2 Large | 15:17:26 | 15:23:04 | 10,400 | Destroyed |
| 10:48:13 | `02:380:08` | 2 Large | 16:30:44 | 16:33:43 | 10,400 | Destroyed |
| 10:55:54 | `02:381:05` | 2 Large | 16:41:02 | 16:44:27 | 10,400 | Destroyed |
| 17:16:56 | `02:380:06` | 2 Large | 22:59:26 | 23:05:32 | 10,400 | Destroyed |
| 17:27:18 | `02:379:05` | 4 Large | 23:07:10 | 23:12:56 | 20,800 | Destroyed |
| 18:42:49 | `02:379:05` | 1 Large | 00:22:42 on 2026-11-23 | 00:32:55 on 2026-11-23 | 5,200 | Destroyed |
| 18:49:03 | `02:380:08` | 2 Large | 00:31:33 on 2026-11-23 | 00:32:55 on 2026-11-23 | 10,400 | Destroyed |
| 20:03:08 | `02:379:05` | 9 Small transports, 1 Large | 03:21:57 on 2026-11-23 | 03:24:37 on 2026-11-23 | 25,000 | In flight when the fix went live. Destroyed |
| 20:31:07 | `02:381:08` | 4 Small | 03:56:43 on 2026-11-23 | 03:58:41 on 2026-11-23 | 8,800 | In flight at the fix. Destroyed |
| 21:48:43 | `02:381:08` | 4 Large | 03:33:52 on 2026-11-23 | 03:35:49 on 2026-11-23 | 20,800 | In flight at the fix. Destroyed |
| 21:49:26 | `02:380:06` | 18 Small | 05:11:38 on 2026-11-23 | 05:12:12 on 2026-11-23 | 39,600 | In flight at the fix. Destroyed |

Eight fleets, 17 Large transports, were destroyed before the fix went live and brought nothing. The defender lost nothing in any battle. A Large transport costs 14,000 resources to build (8,000 Metal and 6,000 Kryptonite; 5,200 Spice-equivalent in `attacker_lost_spice`), 238,000 raw resources (88,400 Spice-equivalent) across the first eight fleets. The four fleets still in flight when the rule went live held 31 Small transports (6,000 raw resources, 2,200 Spice-equivalent each) and 5 Large transports: 256,000 raw resources (94,200 Spice-equivalent) to build.

**The end of it (read at 05:20 UTC on 2026-11-23, totals verified against `raid_history`, `battle_reports` and `internalStatistics` after 08:38 UTC).** The four fleets were not recalled, and all four were destroyed between 03:21 and 05:11 UTC. Verified in `raid_history` and `battle_reports`, the raids on `02:266:08` cost twelve launches and twelve lost battles: 22 of the empire's 58 Large transports and 31 of its 54 Small ones (53 ships), 494,000 raw resources to build (`182,600` in `attacker_lost_spice`) and 846,000 of the 3.81 million of raid cargo room, ending with the 18 Small transports dispatched at 21:49:26 on 2026-11-22 and destroyed at 05:11:38 UTC on 2026-11-23 (`ts` 05:12:12 UTC). The earlier reading of `internalStatistics` ("12 battles lost of 175") had been taken before that twelfth battle at `02:266:08` arrived: it counted one older loss at `02:378:15` on 2026-11-16 (`ts` 2026-11-17 01:06:11 UTC, 29 units, `attacker_lost_spice = 67,133`) plus the first eleven losses at `02:266:08` (35 units, 64 units in all). With the 05:11:38 battle recorded, both `battle_reports` and `internalStatistics` (`meta.game_statistics`) show **13 battles lost** on the account and **82 units lost** on attack missions (29 at `02:378:15` and 53 across the twelve fleets at `02:266:08`). Since the rule went live the bot launched no attack on a blocked planet; the three planets stay blocked; no other battle was lost.

**Why.** Two faults, and the first is the assistant's.

1. *Commit 3 trusts a spy report that read nothing.* The planet shoots down the probe (`"chance": 100, "destroyed": 1` in the report, and "Your 1 spyprobes are found and shot down!"). Such a report gives the resources and marks buildings, ships, defence and research as not read: `"ships": false, "defense": false`, where a report that read them gives a list or an object. The parser stores "not read" as an empty fleet and an empty defence. Commit 3 (`edd2110`) sends cargo hulls alone against a target with no fleet and no defence. Before commit 3 the same report sent every raid hull of the colony, combat ships included, into the same unknown: the fault in the report is older, but commit 3 is what made twelve small cargo fleets go.
2. *A lost battle changed nothing.* The battle reports are stored with their outcome, but nothing in the plan reads it. The raid statistics count every launch as a win: the console showed twelve attacks, twelve wins and a success rate of 100% for this planet. An inactive player has no attack limit. The first loss was on record at 08:43 UTC; the next fleet left 54 minutes later, and eleven of the twelve fleets left after it.

The assistant's tests of commit 3 used targets with an empty fleet and defence and never asked where an empty one comes from. The assistant's checks of that day counted loot and never losses: the first loss was found more than fifteen hours after it was on record.

**The other planets with such reports.** 28 of the 192 spy reports stored since 2026-11-19 read nothing. Six planets of inactive players have such a report as their last one (five more are free slots today):

| Planet | Owner | In stock at the last report | Battles | After the fix |
|---|---|---|---|---|
| `02:266:08` | hunter_z | 9.6 million (62.4 million before another player raided it) | 8 lost when the rule went live, 12 in the end | Blocked |
| `02:156:07` | Sigilo_respec | 72.9 million | Never attacked | Blocked |
| `02:120:09` | Ada-Wong | 0.7 million | Never attacked; one Large transport was in the plan, waiting for a fleet slot | Blocked |
| `02:400:05` | ~RockStar~ | 0.7 million | 30 won, nothing lost on either side, 3.8 million of loot | Open |
| `01:363:15` | acojonator | 0.2 million | 5 won on 2026-11-22, nothing lost on either side | Open |
| `02:378:15` | Sigilo_respec | 0.5 million | One lost on 2026-11-16, then six won; the last three with nothing lost on either side | Open |

**The rule (commit 6, `afa4df1`, live since 01:06:44 UTC on 2026-11-23).** A raid target is blocked, for raids and for probes, in two cases:

- Its last battle was lost (not won, or won with ships lost), its row names no fleet and no defence, and no later spy report read the planet.
- Its last spy report hides fleet and defence, and the planet was never fought, or the last battle there destroyed defender units.

A planet with a hidden defence is open again after a battle won with nothing destroyed on either side. A target whose row names its defence is not blocked by a lost battle: there the combat simulator decides, as before. The console lists a blocked planet under the attack blocks with the reason, for example `Battle lost here on 2026-11-22 21:31:33 and the spy report shows no fleet and no defence: no raid until a report names them or a battle here is won`. The date is the server's.

Nothing is stored and nothing in the database was changed. The facts are read from `battle_reports` and `spy_reports` whenever the target rows are built (`query_target_raid_risks`), and the block is written into the two fields of the row that the planner, the `attack` and `spy` commands and the console already read. So the block was in place for the losses already on record the moment the code went live, and it ends by itself when the operator wins a battle there or gets a report that reads the planet.

**What it costs.** A planet that hides its defence and is harmless is never found out by the bot: `02:400:05` would not have been raided for the first time under this rule, and it gave 3.8 million in two days. See the scout raid under Not fixed.

**Not fixed.**

- *The four fleets in flight.* The bot cannot recall a fleet. The operator can, in the game. They flew on and were lost.
- *The parser* still stores a section that was not read as an empty one, and the target row has no field for "not read". The rule reads the stored report text instead. A proper fix adds that field from the parser to the row.
- *The raid statistics* still count a launch as a win (`attack_wins`, `attack_success_rate` on the target rows).
- *A scout raid.* One Small transport, 6,000 resources, sent to a planet that hides its defence would show whether it is harmless: won with nothing lost, the planet opens; lost, it stays blocked. That would have opened `02:400:05` and cost one Small transport at `02:266:08`. It is a deliberate blind attack, so it waits for the operator.
- *More probes.* The bot sends one probe. More probes may read more; the game's rule for that is not known to the assistant.
- *No rule replaces lost raid cargo ships.* The cargo rule buys for the plan's own transports only (see [Not built](#not-built)).

**What the operator can do about `02:266:08` and `02:156:07`.** Both are rich and both shoot down one probe. A report that names their defence, from more probes sent by hand, hands them to the combat simulator. Until then the bot leaves them alone.

**How to read it.**

```sql
-- battles lost, or won with ships lost
select target_coords, msg_date_text as server_time, outcome, rounds, attacker_lost_spice, defender_lost_spice
  from battle_reports
 where outcome <> 'win' or attacker_lost_spice > 0
 order by msg_date_text;

-- targets whose last spy report read neither fleet nor defence
select distinct on (target_coords) target_coords, to_timestamp(ts) as stored, pig_iron + metal + kryptonite + spice as stock
  from spy_reports
 order by target_coords, ts desc, id desc;   -- then keep the rows whose raw_text has "ships": false
```

`msg_date_text` is the server's time, three hours behind UTC.

## Known problems

- **The bot cannot recall a fleet**, and it learns that a target destroys fleets only from the battle report, one flight time after the launch. Fleets launched in between are lost with the first: see [The fleets lost at 02:266:08](#the-fleets-lost-at-0226608).
- **A raid on a planet that hides its defence still flies when the last battle there was won against nothing.** That battle may be days old. An inactive player builds nothing, so the risk is small; a player who comes back is no longer inactive and is not raided.
- **The raid statistics count every launch as a win.** `attack_wins` and `attack_success_rate` on a target row say nothing about battles.
- **Transports are slower.** A Recycler is the slowest hull: 71 minutes one way to a neighbouring system, against 45 for a Large transport. Transports hold fleet slots for longer, and they keep their place ahead of raids in the slot ladder.
- **Spare fill grows with the Recyclers.** A transport tops itself up with surplus the destination can store, and it may now load every Recycler above the reserve to carry it. At 08:14 the plan held seven transports with 7.1 million of cargo, of which 6.0 million was spare fill, most of it Pig iron; one of them would carry 3.1 million on 128 Recyclers for a need of 90,000 Metal. No harm was found: every colony's Pig iron mine makes more than its Blast furnace uses, so no furnace lives on the stock that leaves, and fuel is small (about 60 Spice for 2 Small transports and 4 Recyclers to a neighbour, read from the colony's stock before and after the launch). No gain was shown either: the empire held 33.7 million of Pig iron and mined 2 million an hour more than its furnaces used. Watch Metal, Kryptonite and Spice: a donor is drained to its cushion, and its own later steps may then need a trip back. To bound it, give `spare_fill_hulls` a limit on the Recyclers it adds.
- **A large raid that keeps failing would hold the other fleet actions of its colony.** While a large raid is ready, the colony's stationing waits, and its probes, transports and recycling runs wait when slots are short. If the launch failed on every try for a reason that does not clear itself, they would wait with it. The failures seen so far clear themselves: a target the server refuses is blocked, a target that vanished is removed, and an empty dock refreshes the colony's state. The hold `a large raid of this colony leaves first` in the plan samples should come and go within minutes; if it stays, set `LARGE_RAID_MIN_LOOT` out of reach to switch the rule off.
- **Recycling still fills the slots**, with runs of a day and more for a few thousand an hour (see [Reading after 24 hours](#reading-after-24-hours)). A large raid no longer waits behind them once a slot is free, but a colony whose slots are all in flight still launches nothing, and a small raid or a transport still waits for the next return.
- **A small raid can still fly.** Commit 4 keeps the second and third attack on a Spacia for a large fleet ([After the first day](#after-the-first-day-small-raids-on-capped-targets)). A small fleet may still fly the first attack on a Spacia in 24 hours, and any number of attacks on an inactive player or on a target it can empty. At 23:21 on 2026-11-21 the plan held a raid of six Small transports on a Spacia in the next galaxy: 36,000 for a round trip of 11 hours 20 minutes, 3,175 per hour, about the yield of a recycling run, and a fleet slot held for half a day. The setting `attack_min_res_per_hour` (0 on 2026-11-21) stops such raids; about 10,000 would have stopped this one.
- **The `attack` command prices the target on its spied stock, without the own raids since.** The planner subtracts them and sends fewer hulls; the command then chooses the fleet again and may send more. On 2026-11-21 this happened in 2 of 36 launches: four Large transports instead of three, and eleven instead of six, to an inactive player whose stock earlier raids had taken. The extra hulls fly for nothing and are away for the trip.
- **Stationing still moves cargo ships between colonies.** A colony that has just received Large transports raids with them, so the cargo is not lost, but it flies in several small fleets instead of one large one, and each uses one of a Spacia's three attacks. Since commit 4 the second and third of those attacks wait for a large fleet.
- **The first raid of a colony takes every cargo hull.** Small nearby targets are raided only when no rich target is open.
- **The bot counts a Spacia's three attacks from the launch; the server counts from the battle.** Six refusals on record give the same rule: the fourth attack may start 24 hours after the oldest of the last three battles (`02:382:07`: battles on 2026-11-21 at 03:28:49, 04:39:23 and 04:43:12, reset at 03:29 the next day). The bot frees the target 24 hours after the oldest launch, one flight time earlier, so it can ask once too early. The server then refuses, the refusal is stored with the server's reset time, and the target stays closed until then; no ship leaves. To close the gap, count battle reports and attack fleets still on their way out instead of launches.
- **The AI-Planner's simulator and the action graph still count Fleet base level + 1 slots.**
- **Stock figures of targets are still as old as their last spy report**, minus own raids. Other players raid the same targets.
- **A Spacia can vanish while a fleet is on its way.** On 2026-11-22 seven Transmitters flew 84 minutes to `02:358:15` and found nothing; the planet had been spied 44 minutes before the launch. Four Spacia vanished that night and morning. No rule for when a Spacia leaves is known.
- **Five Spacia answer "This user can't be attacked!"** (`01:388:10`, `02:248:15`, `02:086:12`, `02:191:06`, `02:111:14`). The rule is not known; the bot blocks them for six hours and tries again.

## Tests

- `tests/unit/planner/test_fleet_slot_faults.py` (9), `test_recycler_transports.py` (7), `test_raid_fleets.py` (13), and changed cases in `test_strategy.py`, `tests/unit/combat/`, `tests/invariants/test_combat_invariants.py`, `tests/unit/db/test_runtime_db_gateway.py` and `tests/e2e/test_tier2_r2.py`.
- Commit 4: `tests/unit/planner/test_raid_floor.py` (12). No recorded reference output changed. The full suites on `2a4c253` gave 893 passed and 159 passed (end to end); two static checks failed, as they do on `main` since `dc2132f`, a commit of other work whose `backend/runtime/bridge/_sweep_finalize.py` has 405 lines against a limit of 400. Commit 4 does not touch that file.
- Commit 5: `tests/unit/planner/test_large_raid_slots.py` (13) and one changed case in `test_fleet_slot_faults.py`. Three recorded reference outputs of the late-game scenario changed: its raid carries `[Large raid]` and two stationing flights wait for it. The full suites on `bb932f2` gave 906 passed and 159 passed (end to end), with the same two static checks failing as on `main` since `dc2132f`.
- Commit 6: `tests/unit/combat/test_raid_risk.py` (6) and `tests/unit/runtime/test_raid_risk_blocks.py` (4, on PostgreSQL: the query, the block on the target rows and its end, the row the `attack` command reads, and the planner, which neither raids nor probes a blocked planet). No recorded reference output changed. The full suites on `afa4df1` gave 920 passed and 159 passed (end to end), with no static check failing: the file of other work that was over the line limit is back under it.
- Every commit passed the full suites on its own (unit, goldens, integration and invariants; then end to end): 825 and 159 for the measurement, 834 and 159 for commit 1, 841 and 159 for commit 2, 854 and 159 for commit 3. These runs were made before the three fleet commits were moved on top of the Transmitter fix, which changes one line of wiring and adds one test; the fix passed 826 and 159, and the final code (`edd2110`) passed 855 and 159.
- Replayed offline on the live state of 2026-11-21 04:57 UTC: the old code planned 12 recycling runs, no raid and no transport. The new code plans the homeworld's raid on `02:286:15` with 24 Large transports and 2 Transmitters (1.22 million, 237,000 per hour) and seven transports on 6 to 135 Recyclers for the building steps the plan was waiting on.
