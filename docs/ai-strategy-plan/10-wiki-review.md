# Review: what the game offers and the bot does not use

**Status: a review, made on 2026-11-23 before any step of [the mission](09-mission-automatic-starbase-player.md) is built. Nothing in the game or in the bot was changed by it.** The order of work at the end is a proposal. It waits for the operator.

## Why

On 2026-11-23, with the mission agreed and its first step ready, the operator stopped the work: "Before we go ahead with the plan, do a review in the wiki. I believe we are missing a lot of features already documented there, such as the Synth network and the events. Crawl all the pages there; if necessary go to the running game and review the pages."

He was right. Four findings change the plan, and one of them is a mistake of the planner that has blocked all research since 21 November.

## What was read

| Source | How much | How |
|---|---|---|
| The wiki, `spaceinvasion.bitmeup.com/wiki/en/` | All 145 pages: Synth network 13, buildings 22, research 19, ships 17, defence 13, fleet 12, community 8, aliens 7, basics 7, events 6, economy 6, account 5, progression 5, premium 4, home 1 | Fetched once, 0.8 seconds apart, and read in full. The level tables of buildings, research and ships were checked only where a number was needed |
| The running game | 10 pages between 05:00 and 05:18 UTC: Synth network, specialization, economy, universe, aliens, command center, statistics, research, buildings, weapons factory | Through the bot's own `navigate` command, so the bridge lock and the page limiter applied. No captcha appeared |
| The code | `main` at `48c32ea` | `git grep` for every feature, then the functions it pointed to |
| The database | Research and battle history, state snapshots, rank snapshots | Read-only queries |

The repository's own [specification](../specifications/README.md) already describes several of these features, some marked `[VERIFIED-LIVE]`: the speed-up tiers (REQ-ECO-011), the building upgrades (REQ-UI-071), the Spice transfer (REQ-UI-072), and specializations, Synth network, aliens and the Spacia raid in [section 5 of the fleet page](../specifications/05-fleet-missions-and-progression.md). No code uses them.

## Four findings that cannot wait

### 1. All research is blocked until 11 December

The research page of the game prints a rule the planner does not know: **"The speed-up bonus is no longer applied to research with a basic duration of over 100 days."** The basic duration is the time at Research lab 1 without any bonus.

| Research | Basic duration | Speed-up | Started (UTC) | Lab | Took |
|---|---|---|---|---|---|
| Mining technology 12 | 49.4 days | Applied | 19 Nov 06:55 | 8 | 7.4 hours |
| Mining technology 13 | 98.8 days | Applied | 20 Nov 03:52 | 9 | 13.0 hours |
| Mining technology 14 | 197.5 days | **Not applied** | 21 Nov 12:32 | 10 | **473.9 hours: it ends on 11 Dec at 06:36** |

The AI-Planner started level 14 as step 11 of its plan. Its model divides every research time by the speed-up (`research_time_divisor` in `backend/planner/config_optimizer/catalog_math.py`), so it expected about one day. An account runs one research at a time. Nothing else can be researched for 18 more days.

The research that unlocks the Imperial starbase is small beside it: Warp engine 7 to 10, Graviton technology 1 to 10 and Black hole research 1 and 2 are 23 hours at lab 12, all under the 100-day line, for 6.6 million Metal, 7.0 million Kryptonite and 2.0 million Spice. It cannot start.

Cancelling level 14 returns 70% of its cost. The loss is 2.46 million Pig iron, of which 54 million sit idle, and 1.23 million Kryptonite, which is 83 minutes of the empire's production. The cancel button is on the research page of #PP.

The same model has a second, smaller error. The game divides research time by the lab level. The bot divides by the lab level plus one, so every research takes 8% to 10% longer than planned. Level 13 at lab 9 took 13.0 hours; the game's law gives 13.2, the bot's 11.9.

Where the 100-day line falls: Mining technology and Energy technology from level 14, Warp engine from 11, Graviton technology from 13, Teleportation from 7, Black hole research from 3. The plan that is live (run 52) aims at Mining technology 20 and Energy technology 12. Its next research step, Mining technology 15, is planned at 36.5 hours; the game gives 32.9 days at lab 12. Level 20 has a basic duration of 34.6 years.

### 2. The universe allows 14 planets, and the bot stops at 11

The universe page reads: "planets: 14 (+3 "Shop")". The bot's setting `max_planets` is 11, the default in `backend/core/config.py`; the wiki says "in many universes it is 11". The account owns 11 planets and has 4 colony ships docked.

If 14 is the free limit, three more colonies are open: a quarter more planets. A colony ship that is refused flies home, so one flight settles it.

It is not a one-line change. The switch to the AI-Planner waits until the bot owns `max_planets` planets (`evaluate_ai_planner_gate`). Raising the setting to 14 would send the live empire back to the rule-based planner until the fourteenth planet. The Config Optimizer result is also made for 11.

### 3. The speed bonus is a rule with a deadline and steps

The operator said the speed falls in steps as the Spice value grows. The game shows the whole rule in the header of every page, and again on the universe page:

| What the game shows | Value at 05:14 UTC |
|---|---|
| Active factor | x20 |
| Active until | 24 Nov 06:00:26 on the page's clock |
| Points for the next activation | 192,632 (1,908 to go) |
| Spice value of the first player | 7,899,048,086,714 |
| Spice value of this account | 142,645,239 |

| Spice value of the account | Below 15.8 bn | Below 39.5 bn | Below 79.0 bn | Below 158 bn | Below 395 bn | Below 790 bn | Above |
|---|---|---|---|---|---|---|---|
| Speed | x20 | x10 | x5 | x3 | x2 | x1.5 | x1 |

The steps are shares of the first player's Spice value: 0.2%, 0.5%, 1%, 2%, 5% and 10%.

- **The bonus runs for 24 hours and is renewed when the account's points have grown by 1%.** The game checks at 26 seconds past each hour. Just before 05:00 the page read "active until 24 Nov 05:00:25" and a goal of 187,507; after the check it read 06:00:26 and 192,632, which is 1% above the 190,724 points of that moment. Points grew 52% in the last day, so the margin is wide today. It narrows as the empire matures, and resources lying idle earn no points.
- **The Spice value counts everything**: buildings, research, ships, defence, stock and cargo in flight, at 6 : 2.5 : 3 : 1. The universe page gives the sum: 142.8 million. A starbase adds 2.37 million.
- **Crossing a step halves production and doubles every build time.** With today's first player the first step is 111 times the account's value away. In a universe that has just opened it may be days away.

The bot reads the factor from the command center and treats it as a constant. It reads neither the deadline, nor the goal, nor the two Spice values, nor the steps. The specification has the steps (REQ-ECO-011) but says they depend on points; they depend on Spice value.

### 4. The specialization changed on 22 November, and the fleet rules did not

Two specialization points were put on the Fleeter between 02:25 and 02:35 UTC on 22 November; no code of the bot can do that. Tier 2 gives, as printed on the specialization page:

| Effect | Tier 2 | What the bot assumes |
|---|---|---|
| Share of the resources stolen | 57% | 50% (`PLUNDER_DIVISOR = 2`, `plunder_ratio = 0.5`) |
| Attacks on one Spacia planet in 24 hours | One more: 4 | 3 |
| Fuel | 15% less | Full |
| Engine research levels | 2 more, and 1 more for the Recycler engine | None; the measured flight law will drift when they switch on (up to 72 hours after the choice) |
| Raid colonies | 2 | None; a station flight to a raid colony is refused |
| Speed against inactive players | 10% more | None |

The 57% shows in the battle reports. A raid on 02:382:07 six minutes after a spy report took 58% of each of the four resources; the target had produced for six minutes more. A raid two minutes after a report, the day before the change, took 50%. This is a likely cause of the reading on [page 07](07-fleet-plan-cargo-to-the-raids.md): three of six raids sent to empty a target came home full.

The universe page also gives the event calendar, and **20 to 26 November is the Spacia raid week**: Spacia planets produce much more, and loot from them counts in a ranking paid in war emblems. Rubblefields, with extra debris across the universe, follow from 27 November to 3 December. The account owns 1,539 Recyclers.

## The gaps, ranked

Worth is in Spice-equivalent a day against today's production of 40.3 million (the game's own "global economy overview"). "Read" means read on a page of the game. "Estimate" is the assistant's arithmetic. "Not known" means it must be tried.

| # | What the game offers | Where it is said | What the bot does today | Worth | Work |
|---|---|---|---|---|---|
| 1 | Research: the 100-day line and the lab divisor | Research page | Plans every research at x20; one research blocks the account for 19.7 days | The starbase unlock 18 days sooner; every research plan above the line is wrong | Two formulas, and a way to cancel a research |
| 2 | 14 planets | Universe page | Stops at 11 | Estimate: three more colonies at today's average add 11 million a day once built up | A setting, the gate, a Config Optimizer run |
| 3 | Speed bonus: deadline, 1% goal, steps | Header of every page | A constant | Protects the x20. Decides the growth path in a young universe | A parser with no extra page; a schedule in both planners |
| 4 | Specialization: the effects of the chosen tier, and choosing the points | Specialization page | Uses only the Miner's cargo bonus; cannot choose | Loot books 14% higher; a fourth attack on each Spacia a day. Up to seven points come with growth | Small tables read from `state.specs`; later an action that spends points |
| 5 | Event calendar: Treasure chests, Alien attack, Spacia raid, Rubblefields, one week each | Universe page | Does not know the week | This week: richer Spacia. Next week: debris for 1,539 Recyclers | Read one page a week; rules per week in the fleet planner |
| 6 | Alien waves: a weekly fleet against black holes; the ships come home unharmed; pays Spice and war emblems | Alien page: "You haven't composed a fleet for this week's attack wave" | Nothing. Alien attacks: 0 | Not known. The wave is open (the page offers 10,168 of tactical strength; the wiki asks for 10,000) and ends on 26 November | Three new pages and one mission; first as an experiment |
| 7 | Emblem shop and the fleet build bonus | Wiki; weapons factory page | Nothing | Read: ships 5% to 30% cheaper and 10 to 100 times faster while a bonus runs. Also double production for 7 days, an "inactive farmer" day with all resources stolen, research cuts. Prices not known | Follows 6 |
| 8 | Synth network: 8 points to place now | Synth page: "Synth points 0 / 8" | Nothing | Read: 1% of all production, 2% Pig iron, 1% Metal, 1% Kryptonite on the path of eight nodes nearest the centre. Estimate: 0.5 to 1.0 million a day, for nothing | A page action; the whole graph is in the page as data |
| 9 | Building upgrades: 3% a slot, for the whole account | Economy page: "+3% activate for free", five building types, 0 of 5 active | Nothing | Estimate: 0.14 to 0.65 million a day for each slot. How many slots are free is not known | One click per slot |
| 10 | Solar cells: energy without a field and almost without Kryptonite | Wiki; the catalogue's costs | Known to the simulator, forbidden by the setting `forbid_planetary_solar` | Estimate: a Fusion plant level at 23 costs 225 Spice-equivalent and 314 Kryptonite for each unit of energy; a solar cell at 0 °C costs 42 and 7. #TB is building Fusion plant 26 for 1.04 million Kryptonite. Cells can be shot down; the wiki says most are rebuilt | A price rule in the planners; a trial on one colony |
| 11 | Space Pass: a free weekly task that follows the event week | Wiki | Nothing | Not known. The bot already attacks Spacia and recycles, which are this week's and next week's tasks. Pays Transmitter spins, production boosts, Spice, emblems, Synth cores | Find the page; one click per reward |
| 12 | Raid colonies: two forward bases with their own fleet slots | Specialization page | Refuses to station ships on one | Raids today fly up to 17.6 hours for the round trip from one corner of the galaxy | A colonize variant, and fleet rules for a base without mines |
| 13 | Quantum Array, Synth Former, AI-Core | Wiki; Synth page | Nothing | Estimate: each of the first levels adds one node and pays back in days (level 1 costs 2 million Metal). Needs Microsystem accelerator 3. The Former's rate is not known | An experiment after the accelerator is built |
| 14 | "My Statistics": the game's books | Statistics page | Counts every launch as a won battle | Read: 163 battles won, 12 lost, 64 units lost, 32.5 million captured, 33.5 million recycled. One page a day | A parser; the promised fix of the raid statistics |
| 15 | Colony fleets carry cargo, and their other ships stay | Wiki | The colony ship flies alone and empty | Faster first hours of every colony | Small |
| 16 | Event flights and the advent calendar | Wiki | Nothing | Not known. December brings the Christmas event and one calendar door a day: spins, production boosts, emblems, Synth energy | Per event |
| 17 | Urplasma extraction: 10 Urplasma for 24 to 48 hours of research, no resources | Wiki | Nothing | Buys a building-upgrade slot for 3 days at 10 Urplasma, 30 days at 80 | Small; the operator decides whether to spend it |
| 18 | Merchant: any resource for any other at 6 : 2.5 : 3 : 1 | Wiki | Uses the rates as prices only | Would turn the idle Pig iron into half as much Kryptonite | An assistant: premium, or a prize |
| 19 | Rules with no guard: an outbound flight of at most 24 hours, a ship order of at most 48 hours, the starbase's self-destruct mission | FAQ; weapons factory page; wiki | No guard. The longest recycling flight of four days flew 14.5 hours out | Starbases fly at speed 300 | Small |
| 20 | All free Transmitter spins | Wiki | One a day; 3 are waiting | Small | Small |
| 21 | The game's own combat simulator on the mission page | Wiki | Its own simulator, never checked against a defended planet | The check of step 8 on page 09 | With that step |
| 22 | The page reloads itself when a countdown ends | Settings; `siteRefresh=1` on every page | Not counted by the limiter | Pages nobody asked for | With the page reduction |

Not for RETRO or not for now: astral fleets (other universes), digging in (other universes), outposts and the Nexus raid (separate game modes), the Super Computer (100 million Metal a unit).

## What the bot already uses

The daily login bonus and one free Transmitter spin. The tutorial and its rewards, finished on 17 November. Probes on free positions for their field counts, and giving up small colonies. Tearing buildings down. The five slots of the build queue. The escape-flight packer. The Miner's cargo bonus. Solar cells in the AI-Planner's simulator.

## Other numbers the bot has wrong

| What | The bot | The game |
|---|---|---|
| Points | 1 per 1,000 resources: 375,926 | About 1 per 2,000: 190,724 on the statistics page. The exact rule, read from the game's script after this review: (Pig iron + Metal + Kryptonite spent) / 2,000, Spice not counted (see [page 11](11-repairs-planets-and-free-gains.md)) |
| Attack zone | 7 (250,000 to 500,000) | 6 (100,000 to 250,000) |
| Wins of its raids | Every launch | 163 of 175 battles |
| Idle Pig iron | Was 34 million on 21 November | 54.4 million on planets on 23 November |
| Production by value | | Pig iron 54%, Kryptonite 18%, Metal 17%, Spice 12%. A starbase is Metal 51%, Kryptonite 28%, Spice 21% |

## Not the bot's to decide

- **Urplasma earned in the game.** Research can earn it. The game spends this balance before the bought one, so a rule that spends must never exceed it. Until the operator says otherwise the bot spends none.
- **An alliance.** Alliance specializations raise mine production and ship building for every member, and a mentoring alliance buys bonuses for its rookies. It involves other people.
- **Other games.** The "Pioneer Path" on the universe page pays in RETRO for playing another game of the same publisher: 250 Urplasma and three days of every assistant for its first tier, 20 and 40 million Synth energy further up. The bot does not play it.
- **A transfer.** The universe page shows "as transfer: 20%" and a transfer Spice value of 28.6 million for this account. Whether the test universe accepts transfers from RETRO is announced in the game's forum.

## What changes on the mission page

| Page 09 says | The review found |
|---|---|
| 11 planets, in the design, the opening record and the marks | 14 on the universe page of RETRO. The number is read from the universe page of each universe |
| "The steps of the speed curve" are not known | They are on every page: six steps by share of the first player's Spice value, renewed daily on 1% more points |
| Whether a station flight may carry cargo is not known | The wiki: Station "moves ships and their cargo permanently". Still to be tried once |
| Teleporter facts from a web search | The wiki agrees: a Teleporter on both planets, 50,000 particles to open it, charged from surplus energy chosen on the economy page, cargo up to capacity, no fuel |
| The unlock research is a step of the starbase program | It cannot start before 11 December unless Mining technology 14 is cancelled |
| A starbase costs what it costs | A fleet build bonus makes ships up to 30% cheaper for its days. The program should buy inside one when it can get one |
| How much the Spacia give is not known | Their production is raised in one week of four. The loot share is 57% since 22 November |

## Order of work, proposed

The mission and its 28 decisions stand. What changes is the order: repairs first, then what the game gives for nothing, then the steps of page 09.

| Step | What | Judged by |
|---|---|---|
| 0 | Repairs. The research law in both planners (lab divisor, 100-day line). Mining technology 14 cancelled and the starbase unlock started. The loot share and the Spacia limit read from the specialization. The speed bonus read from the page header into the state, with an alarm when the goal is at risk. Points and attack zone from the server's number. The page ledger, which is built and green, landed | Black hole research 2 finished within three days of the cancel. No research is started whose real time is more than twice the planned time. Raids sent to empty a target that come home full fall from three in six to under one in six |
| 1 | The fourteen planets: the gate keeps the AI-Planner running while the bot colonizes, and the Config Optimizer plans for the number on the universe page | A twelfth planet of 300 fields or more, or the server's refusal recorded. No hour spent on the rule-based planner because of it |
| 2 | What is free or nearly free: the eight Synth nodes, the free upgrade slots, every free Transmitter spin, the Space Pass rewards, the statistics page as the truth for raids, and solar cells tried on one colony in place of its next Fusion plant level | The economy page shows a Synth bonus and a building-upgrade bonus above zero. The raid statistics agree with the statistics page. Kryptonite spent per unit of energy on the trial colony |
| 3 | The alien wave, as an experiment: one wave fleet, the scanner read, three black holes attacked, the emblem shop read | Spice and emblems of one wave measured. No ship lost. The page of the step says whether it becomes a rule |
| 4 | The fleet, reviewed (step 2 of page 09), with the event calendar, the two raid colonies and the 24-hour rule | The marks of page 09 |
| 5 | The starbase program and the payback rule (step 3 of page 09), buying inside a fleet build bonus when one is to be had | The marks of page 09 |
| 6 | Two experiments that need the Microsystem accelerator: the Teleporter (step 4 of page 09) and a Quantum Array of level 1 with its Former | Charge time and one loaded jump. Synth energy per Spice measured |
| 7 to 10 | Hand-off and settings owned by the bot, now with the specialization points and the planet limit; page reduction, with the self-reloading page; the opening search, with the rules of this page; heavy strikes, the simulator check, recall and the attack menu | The marks of page 09 |

## Decisions

| Decision | Who | Why |
|---|---|---|
| Review before building, the game's pages included | Operator | Features documented in the wiki were missing from the plan |
| Read the game only through the bot's `navigate` command, ten pages | Assistant | The bridge lock and the limiter apply; the bot loads over two thousand pages a day |
| Change nothing in the game during the review | Assistant | The operator paused the plan. The Synth nodes, the upgrade slots, the planet limit and the research all wait for him |
| Hold the page ledger on its branch (`feat/page-ledger`; 933 and 159 tests pass) | Assistant | It is step 1 of the paused plan, even though it only counts |
| Recommend cancelling Mining technology 14 | Assistant | 18 days of research for the price of 83 minutes of Kryptonite |
| Recommend that raising the planet limit waits for the gate to be changed | Assistant | Otherwise the setting switches the AI-Planner off for days |

## What is not known

- Whether 14 is the limit without the shop. One colony ship answers it.
- What an alien wave pays an account of this size, and the prices of the emblem shop.
- How many building-upgrade slots are free in attack zone 6.
- How much Synth energy a Former makes from Spice.
- Where the Space Pass page is, and whether rewards are waiting.
- Whether a speed bonus that lapses comes back as soon as the points are reached.
- Whether buildings and ships have a line like the 100 days of research. The buildings and weapons factory pages print none; the longest building so far took 7.3 hours.
