# Mission: an automatic player that builds Imperial starbases

**Status: agreed on 2026-11-23 in two interviews of 28 questions together. Nothing on this page is built yet.** The second interview, an hour after the first, replaced "starbases are the war fleet": see [The fleet, reviewed](#the-fleet-reviewed). The page records the mission, what the code and the database showed, what the operator decided, the design that follows from it and the order of work. Each step gets its own page when it is built, with its decisions, how to reverse them and the marks it is judged by.

**Reviewed the same day against the wiki and the running game: see [page 10](10-wiki-review.md).** The mission and the decisions stand. The review found that the universe allows 14 planets where this page says 11, that the speed steps this page calls unknown are printed on every page of the game, that all research is blocked until 11 December, and it proposes a new order of work. The text below is left as it was agreed.

## The mission

The operator set it on 2026-11-23:

- Improve the AI-Planner and the fleet planner so that they act without interference. They will be tested in a new universe.
- The goal of the project is the best automatic player for the game, and its measure is the number of Imperial starbases it produces. "We can change anything."
- At the start of a game, colonize planets of more than 300 fields, and switch algorithms automatically: a simpler algorithm until the maximum number of planets is reached, then the Config Optimizer, then the AI-Planner.
- Keep writing one plan page per plan version: the pages are how the operator reviews the decisions.

## What the code and the database showed

Read on 2026-11-23 from the code and from universe 31, the universe the bot plays now.

| Finding | Detail |
|---|---|
| The switch is half built | With `planner_mode = ai_planner` the bot plays the rule-based planner until it owns 11 planets and an AI-Planner plan exists (`evaluate_ai_planner_gate`). A colony that settles under 300 fields is deleted at once and tried again. Nothing starts the Config Optimizer or the first plan: the operator started all 19 optimizer runs and the first plans by hand |
| The plan builds no Imperial starbase | The live plan covers 26 weeks. Its only research is Mining technology to 20 and Energy technology to 12. The Weapons factory stays at 8 of the 13 a starbase needs, Black hole research is never started, and no ship quota names the starbase |
| The planner is scored on production, not on ships | Its reward is the Spice value of everything produced, at Merchant rates, discounted by the week. Pig iron counts whether or not anything can use it |
| The optimizer's target is out of reach | 118,237 starbases a month after 1,908 more building levels: 774 months of today's output. It gives each planet one role, so only one planet may raise its Kryptonite mine (25 to 68) and only one its Spice mine (19 to 64); every other planet's target equals what is built |
| Builders wait for Kryptonite | 26% of colony time in the last period, and 69% of the next steps are short of it ([page 08](08-idle-stock-flight-times-and-smelting.md)). Mine levels cost Kryptonite on every planet and only one planet may grow its Kryptonite mine |
| A starbase is within reach today | It costs 3 million Metal, 2 million Kryptonite and 500,000 Spice. It needs a Weapons factory at 13 and Black hole research 2, which needs Warp engine 10 (now 6) and Graviton technology 10 (now 0). The research and one Weapons factory from 8 to 13 cost 10.8 million in Spice value, 3% of one week's production. If all of today's Metal went into them, the empire could pay for about six starbases a day |
| What a starbase is | Hull 5 million, attack 35,000, cargo 3.5 million (14 Transmitters). Base speed 300: about 11 hours one way over 50 systems at Warp engine 10. One shipyard at level 13 builds one in 1 hour 45 minutes at speed 20 |
| What the operator did by hand | Switched galaxy scanning on or off 12 times and tuned the sweep settings; ran the optimizer 19 times with hand-set parameters, locked every planet's role and edited one planet's targets |
| Captchas | 7 on 17 November, 5 on the 18th, 7 on the 19th, 2 a day since the 20th. The bot stands still until the operator clears one |
| Pages are not counted by purpose | Rough sizes: about 1,000 galaxy pages a day for sweeps, and 560 to 870 executed actions a day, of which 300 to 400 are fleet launches of several pages each |
| The opening, once | From an empty homeworld on 15 November: Rocket engine 8 after 47 hours, the first colony after 64 hours, all 11 planets after 84 hours. 46 colony ships for 10 colonies: a roll gave 127 to 337 fields and about one in five reached 300. The bot was still being written in those days, so this is a record, not a clean baseline |
| Raids need cargo and speed, not guns | None of the 42 inhabited planets the bot has spied shows a fleet or a defence; a few hide it ([page 07](07-fleet-plan-cargo-to-the-raids.md#the-fleets-lost-at-0226608)). The 24 known Spacia held 287 million at their last reports, and the bot's whole raid fleet carries 3.3 million. Raids bring about 16 million a day |
| A Transmitter against a starbase | A Transmitter costs 50,000 and carries 250,000: 5 of cargo per resource spent, against 0.64 for a starbase. Over 50 systems it needs 2 hours 27 minutes one way and a starbase 11 hours 14 minutes. The bot owns 7. In the simulator every warship gives about the same strength per resource, 44 to 48 per thousand, so between warships the difference is speed |
| Where the fleet slots are | Over 24 hours the 99 slots were held by recycling 72, attacks 15 and transports 10. A recycling run was 3 Recyclers for 71,000 and held its slot 18 hours on average. Per slot and day recycling brought about 123,000 and attacks about 1 million |
| Transports | 121 runs in 24 hours, 8 to 15 to every colony, on 2,871 Recyclers, 191 Small and 66 Large transports. They carried 73.7 million, of which 27 million was spare fill nobody had asked for. Half of the runs needed less than one Transmitter load. A transport flies home empty; a station flight is one way, and the bot's station flight carries no cargo today |
| Warships owned | 145 Small fighters, 30 Starcruisers, 30 Phoenix and 16 Battleships, all docked. Raids have flown with cargo ships alone since 21 November |
| The Teleporter | From the game's wiki, not yet confirmed in the game: a fleet of any size, with cargo, jumps between two own planets with no flight time and no fuel. Both planets need a Teleporter, a Development center at 12 and a Microsystem accelerator at 2. A jump uses 50,000 particles on both ends, charged from surplus energy, and the wormhole stays open 10 minutes. Teleportation 1 to 6 costs 6.3 million Metal, 5.0 million Kryptonite and 1.3 million Spice and about 17 hours of lab time. How fast a planet charges is not known |
| Defence | The bot plans an escape flight when it sees a hostile fleet coming. That ran only in the tutorial. It builds no planetary defence, and universe 31 has no battle report as defender |

## What the operator decided

Twenty-eight questions in two interviews, one at a time, each with a recommended answer. Questions 19 to 28 are the second interview, which the operator opened to review decision 12. "Recommended" means the operator took the assistant's recommendation; the other rows are the operator's own answers.

| # | Question | Decision |
|---|---|---|
| 1 | By what date are starbases counted? | No date. The bot balances economy and starbase production. Reaching starbases sooner matters: they give a better defence and let the bot attack stronger players |
| 2 | Whom may starbases attack? | Recommended: Spacia and inactive players first, defended ones included when the combat simulator says the attack is safe. Active players only after the simulator's forecasts were checked against real battles of this fleet |
| 3 | How are resources split? | Recommended: unlock starbases right after the 11 planets are settled and build a first squadron at once. Then an economy level is built only when it pays for itself within a set number of days, starting with 14. Everything else becomes starbases |
| 4 | How strict is the 300-field rule? | Strict, with no exception, however long it takes. The assistant had recommended a safety valve at 280 fields after 48 hours |
| 5 | What does the Config Optimizer do? | Recommended: growth follows the payback rule on every planet, with resources valued by what starbases and the next builds need. The optimizer stays only as a guard that keeps fields free for the long run, and runs by itself |
| 6 | What still needs a person in the test? | Nothing for anti-bot gates: the test universe has none. It limits the pages a player may load instead, and passing the limit brings a time ban that grows exponentially. Keep pages and clicks to a minimum |
| 7 | What is known about the test universe? | No start date; probably December 2026, which leaves about a month to refine the bot. Some players are human. The page limit is not known and depends on server load. Every captcha in universe 31 stands for what would be a time ban there, so lower the pages here and watch the captchas |
| 8 | What makes the speed fall? | It falls in steps as the player's Spice value grows, the same curve for everyone, as in universe 31 but starting higher. The bot reads it from the screen as it does now |
| 9 | What is dropped first when pages are short? | Recommended: rank by measured return per page. Always keep builds, research, starbase orders, colonization and a cheap check for incoming attacks. Then large raids and plan transports. Drop first wide galaxy sweeps, small raids and recycling runs, extra probes and status refreshes nobody waits for |
| 10 | What may be done in universe 31? | Recommended: everything the design needs. The bot takes over its own settings, moves to the payback rule and the starbase program, and may risk ships in small measured experiments. Each settings change is recorded on a plan page |
| 11 | How does the bot defend itself? | Recommended: spend stock quickly, send fleet and cargo away when an attack is seen coming, keep a home guard of starbases docked. No planetary defence until the empire is really being raided |
| 12 | Which ships besides starbases? | Recommended: quotas set by return. Cargo ships and Recyclers while one more pays for itself inside the payback window, probes and colony ships as needed, no other warships. Existing warships are kept and used |
| 13 | How is the opening played? | Recommended: the rule-based planner with one goal, the first colony ship as early as possible and then all colonies in parallel. The build and research order is searched offline and the rules fall back to their normal priorities when reality differs |
| 14 | How is the opening rehearsed? | Recommended: offline first, checked against universe 31's first four days. One live rehearsal on a fresh account in another universe, if the game's rules allow it |
| 15 | In what order is it built? | Recommended: see [Order of work](#order-of-work) |
| 16 | Bot or human account? | A declared bot. The page limit is not a hard number: overloading the server brings the ban |
| 17 | The message "5" of 21 November | Typed by mistake. Nothing to act on |
| 18 | Who switches on attacks on active players? | Nobody automatically. The console gets a menu with recommended attacks on active players, and the operator approves each one or not, to avoid retaliation that would skew the results in universe 31. The assistant had recommended an automatic switch inside fixed limits |
| 19 | Which ships do the raiding? | Recommended: three roles. Transmitters raid everything undefended. A fast escort joins only where the simulator needs it. Starbases are the product, the garrison and the heavy strike for targets nothing else can beat. This replaces "starbases are the war fleet" in decisions 2 and 12 |
| 20 | How fast are Transmitters bought? | A big block now is fine, but it must be the bot's own rule that buys them: the point is the automatic player, not a purchase by hand |
| 21 | Where are starbases built? | Recommended: on every colony, from its own production, with a Weapons factory at 13 on each. Starbase building then needs no transport |
| 22 | Which rule gives attacks more fleet slots? | Recommended: one yardstick for every flight, what it brings per hour of slot it holds. A flight leaves only if it beats the value of that slot, measured from the raids that are waiting. Each colony keeps some slots that only raids may take. Long recycling runs for small loads stop |
| 23 | How do transports between colonies run? | Recommended: on Transmitters first, as soon as the fleet has enough. One delivery per colony per window of a few hours carries everything its next builds need, and nothing nobody asked for |
| 24 | When are other warships built? | Recommended: none for now. The 221 already docked are the escort. More are built only when a defended target is found whose loot pays for them inside the payback window, and then the cheapest fast mix the simulator accepts |
| 25 | Where does this go in the order of work? | After the page ledger. The operator added the idea behind it: use station flights as well as transports, so that both legs of a trip carry cargo |
| 26 | A shipyard hub? | No. The operator means a resource hub: one planet where the excess is kept, defended with more effort, with most of the large fleet stationed there, and probably the research planet too. The operator also asked the assistant to read up on the Teleporter |
| 27 | How do hub and colonies work together? | Recommended: the hub is the bank, the research planet and the garrison. A colony keeps what its next builds and its next starbase need and sends the rest. The convoy flies out from the hub with what a colony lacks and back with its excess, as two one-way station flights. Starbases are built on every colony and then join the garrison, so colonies stay poor and the hub is rich and guarded |
| 28 | When does the bot go for the Teleporter? | Recommended: as an experiment in universe 31 right after the starbase unlock. Teleportation to 6, a Teleporter on the hub and on one colony, then measure how long a charge takes and what a jump carries. If a charge takes hours and not days, every colony gets one |

Two earlier limits end with decision 10: the assistant no longer leaves the live settings alone, and it no longer asks before an experiment that can cost a ship. One stays: no attack on an active player without the operator.

## The design

Four phases. The bot moves from one to the next by itself.

| Phase | Ends when | Planned by | What happens |
|---|---|---|---|
| 1. Opening | 11 planets, every colony of 300 fields or more | The rule-based planner, following an opening order searched offline | Mines and research toward the first colony ship (Weapons factory 4, Rocket engine 8), then colony ships to every open slot in parallel. A colony under 300 fields is deleted and tried again, with no exception |
| 2. Hand-off | At once | The bot | It runs the field guard and the first plan by itself. Both are prepared before the last colony lands, with empty 300-field planets standing in for the missing ones |
| 3. Unlock | Three starbases exist | The planner | Warp engine to 10, Graviton technology to 10, Black hole research to 2, one Weapons factory to 13, then the first squadron |
| 4. Balance | Never | The planner | The payback rule, below |

**The payback rule.** A mine, furnace, power plant or research level is built only when the extra output pays for its cost within the payback window, 14 days at the start. Output is valued by what the empire can use: the Metal, Kryptonite and Spice of a starbase and the resources the next builds need. Pig iron that nothing can smelt or spend is worth nothing. Any planet may raise any mine. What the rule does not spend becomes starbases. Early on almost every level pays back in days and the empire grows; as levels get dearer, more of the income becomes ships. The window is the one knob for "more economy" or "more starbases".

**The planner's score changes.** Today: Spice value produced, at Merchant rates. New: starbases built, discounted over time. The research and the Weapons factory levels of phase 3 then enter the plan by themselves, because without them the score is zero.

**The Config Optimizer becomes a field guard.** It no longer names the levels to build. It says, per planet, how many fields the long run needs for which buildings, and stops a level that would use a field the planet will miss. On planets of 300 fields that binds late: the present 26-week plan ends with at most about 230 fields used on a planet.

**The fleet.** See [The fleet, reviewed](#the-fleet-reviewed): Transmitters raid and carry, a fast escort joins where the simulator needs it, and starbases are the product, the garrison and the heavy strike.

**Attacks on active players.** A console menu lists the attacks the bot recommends, with the simulator's forecast, the expected loot and the risk. The operator approves each one or not. The bot launches none by itself. The menu opens only after the simulator check of step 8.

**Defence.** Three layers: little stock to steal on the colonies, because the payback rule spends it and the excess goes to the hub; an escape flight of fleet and cargo when an attack is seen coming; and the garrison at the hub, where most of the starbases and the escort are docked. No planetary defence until a first real raid on the empire.

**Pages.** Every page the browser loads is counted under the purpose it served, next to what that purpose brought in. Actions are ranked by return per page, in the order of decision 9. The bot slows down by itself at the first sign of the limit: a rate-limit answer, a captcha in universe 31, or the server answering slowly.

**Speed.** The bot reads the speed on every cycle, as now. It stores each change with the Spice value at that moment, so the steps of the curve become known, and plans again when the speed changes.

**Settings.** The bot owns them. A universe profile gives the starting values; the bot changes them from measurements and writes each change to the configuration history with its reason. The operator can still override any of them.

## The fleet, reviewed

The first interview ended with "starbases are the war fleet". An hour later the operator asked to review that: other fleets may be better for small attacks because they are faster, Transmitters should carry cargo between the colonies, and fewer transport runs would leave more fleet slots for attacks. The numbers in [What the code and the database showed](#what-the-code-and-the-database-showed) settled it.

**Three roles.**

| Role | Ships | Why |
|---|---|---|
| Raid and carry | Transmitters | Every target known today is undefended. A Transmitter is the fastest cargo ship and gives eight times the cargo of a starbase per resource spent |
| Escort | The 221 warships already built; more only when a defended target pays for them | In the simulator all warships give about the same strength per resource, so the fast ones are the right escort: Small fighters and Phoenix keep up with Transmitters |
| Product, garrison, heavy strike | Imperial starbases | They are what the mission counts. Docked at the hub they are the defence. They fly only against targets nothing else can beat, because a round trip of 50 systems takes them almost a day |

**Transmitters are bought by the bot's own rule.** The rule compares the cargo the reachable targets could fill in a day, within the attack limits, with the cargo the fleet owns. While the gap is large it orders a block; after that it orders the next block only while the measured loot per Transmitter of the last one pays for it inside the payback window. Today the gap is large (287 million in known Spacia against 3.3 million of cargo), so the first block is large. No order is placed by hand.

**One yardstick for fleet slots.** Every flight is priced by what it brings per hour of fleet slot it holds. A flight leaves only if it beats the value of that slot, which the bot measures from the raids that are waiting for one. Each colony keeps some slots that only raids may take. A recycling run of three Recyclers that holds a slot for 18 hours stops; near and rich debris still flies.

**A hub, and colonies that stay poor.** One planet is the hub: the bank, the research planet and the garrison. A colony keeps what its next builds and its next starbase need and sends the rest to the hub. Research is paid at the hub. Starbases are built on every colony from its own production, with a Weapons factory at 13 on each, and then fly to the hub and join the garrison. A raider finds little on a colony and a fleet at the hub.

**A convoy with no empty legs.** A transport unloads and flies home empty. A station flight is one way. So the convoy of Transmitters makes two station flights: out from the hub with what a colony lacks, back with that colony's excess. Each colony gets one delivery per window of a few hours, carrying everything its next builds need and nothing nobody asked for. The bot's station flight carries no cargo today; one small station flight with cargo is tested in the game before anything is built on it.

**The Teleporter, as an experiment.** If the wiki is right, a convoy that jumps holds no fleet slot and burns no fuel, and the garrison can jump to a colony under attack. What decides its worth is how long a planet needs to charge 50,000 particles, and only the game can tell. The lab researches Teleportation to 6 right after the starbase unlock; a Teleporter goes on the hub and on one colony; the charge time and one loaded jump are measured. Hours: every colony gets one. Days: the convoy keeps flying.

## Starting values chosen by the assistant

None is built yet. Each will be one named constant or setting, listed again on the page of its step with how to reverse it.

| Value | Start | Why |
|---|---|---|
| Payback window | 14 days | The operator accepted it as the starting value. Shorter means more starbases now and a smaller economy later |
| First squadron | 3 starbases | Enough to learn what the garrison and a heavy strike are worth. Three cost 9 million Metal, about half a day of today's output |
| Garrison | Starbases stay docked at the hub unless a target needs them; never more than two thirds are out | "Never all out at once" needs a number |
| The hub | The research planet: the homeworld | The operator expects the hub to be the research planet. The homeworld has the lab and cannot be abandoned |
| Slots only raids may take | 2 per colony | Attacks held 15 of 99 slots; two per colony guarantees 22 |
| Delivery window | 4 hours | A colony got a transport about every two hours; a window of four halves the runs before any other change |
| Transmitter blocks | A first block of 40, then blocks of 20 | Forty carry 10 million and cost 1 million Metal and 1 million Kryptonite, about an hour and a half of Metal output. The operator agreed to a big first block, bought by the rule |
| Teleporter test | The hub and its nearest colony | One pair is enough to measure the charge time and a loaded jump |
| Simulator check | 10 battles against defended planets in which the forecast names the winner every time and the own losses are within 20% of the forecast | The simulator has only met planets it believed undefended: 157 wins and 9 losses, every loss on a planet whose spy report hid the defence |
| Maximum planets | 11, corrected by the server's refusal | Classic allows a homeworld and 10 colonies. The test universe may differ, and the server says so when a colony ship is refused |
| When free 300-field positions run out | Search further: more systems, then the next galaxy | The rule is strict, so the answer to a shortage is distance, never a smaller planet |

## Order of work

Agreed in decision 15 and changed by decisions 25 and 28: the fleet work moved up to second place, and the Teleporter experiment follows the starbase unlock. Universe 31 is the rehearsal ground for all of it.

| Step | What | Judged by |
|---|---|---|
| 1 | Page ledger | Every page load is counted under one purpose; the ledger's total is within 2% of the limiter's own count; pages per day by purpose, and return per page, appear in the outcomes report |
| 2 | The fleet, reviewed: the Transmitter rule, the slot yardstick, the hub and the convoy on station flights | Raid loot per day at least doubles from 16 million within a week of the first block. Slots held by recycling fall from 72 of 99 to under 40. Transport runs fall from 121 a day to under 50, with no builder waiting longer for a delivery than before. Pages per day do not rise |
| 3 | Starbase program and payback rule in universe 31 | The first starbase is built within 7 days of the step going live. Colony time waiting for Kryptonite falls from 26% to under 10%. Resources put into buildings and starbases together stay at or above 4.1 million an hour, the level of the last period |
| 4 | Teleporter experiment | The charge time of 50,000 particles is measured on two planets, and one loaded jump is made. The page of the step says hours or days, and what follows |
| 5 | Automatic hand-off, and the bot owns its settings | Replayed from a database copy with ten planets and one arriving: no operator action between the eleventh planet and the first executed plan step. Live: seven days without a setting changed by hand |
| 6 | Page reduction against captchas | Three days without a captcha, at 90% or more of the income of the week before. Pages per day before and after |
| 7 | Opening search, offline | The simulator replays universe 31's first four days within 10%. Then: simulated hours to the first colony ship and to 11 planets, against the record of 64 and 84 |
| 8 | Heavy strikes, simulator check, recall, attack menu | The simulator check above. No launch that takes more than two thirds of the starbases from the hub. One recall tested live on a transport |

## Other suggestions

The operator asked for them.

- **Treat a slow server as the limit coming.** The page limit depends on server load. The time a page takes to answer is the only sign of load the bot can see, so it should slow down when pages get slow, before any ban.
- **Learn the rules from the server instead of from settings.** The maximum number of planets, the speed steps and the attack limits all show up as refusals or as values on the screen. A bot that reads them needs no setting for a new universe.
- **One scoreboard for the mission.** Starbases built and alive, hours from the empty homeworld to 11 planets and to the first starbase, pages per day, captchas or bans per day, ships lost, and settings changed by hand. Every plan page reads the same numbers.
- **A watchdog.** Unattended means nothing may wait for a person: a stalled commander, a logged-out session or a planner that stopped re-planning must be noticed and restarted by the bot itself, and recorded.
- **A switch for every new rule.** As in plans 2 to 4: one constant or setting turns a rule off, so a bad rule costs a day and not a universe.

## What is not known

- The page limit, and how the server measures load.
- The steps of the speed curve. Universe 31 showed speed 20 at every reading from 46 to 180,412 points.
- Whether the simulator is right against a defended planet.
- Whether a station flight may carry cargo, and how fast a Teleporter charges. Both are tested in the game first.
- How much the Spacia really give once the cargo is there: their stock grows back at a rate nobody has measured, and other players raid them too.
- How long strict 300-field colonization takes when other players compete for the positions near home.
- Whether attacks on active players become automatic in the test universe. Decision 18 covers universe 31; it is decided again for the test.
- Whether a live rehearsal of the opening is possible: it needs a fresh account in a universe where that is allowed.
