# Mission: an automatic player that builds Imperial starbases

**Status: agreed on 2026-11-23 in an interview of 18 questions. Nothing on this page is built yet.** The page records the mission, what the code and the database showed, what the operator decided, the design that follows from it and the order of work. Each step gets its own page when it is built, with its decisions, how to reverse them and the marks it is judged by.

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
| Defence | The bot plans an escape flight when it sees a hostile fleet coming. That ran only in the tutorial. It builds no planetary defence, and universe 31 has no battle report as defender |

## What the operator decided

Eighteen questions, one at a time, each with a recommended answer. "Recommended" means the operator took the assistant's recommendation; the other rows are the operator's own answers.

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

**The fleet.** Starbases are the war fleet and, with 3.5 million of cargo each, the largest raid ships. They attack Spacia and inactive players, defended ones included when the simulator's margin holds and the spy report read fleet and defence ([page 07](07-fleet-plan-cargo-to-the-raids.md#the-fleets-lost-at-0226608)). Other ships are built by return: one more cargo ship or Recycler is ordered while its measured loot pays for it inside the payback window.

**Attacks on active players.** A console menu lists the attacks the bot recommends, with the simulator's forecast, the expected loot and the risk. The operator approves each one or not. The bot launches none by itself. The menu opens only after the simulator check of step 6.

**Defence.** Three layers: little stock to steal, because the payback rule spends it; an escape flight of fleet and cargo when an attack is seen coming; and a home guard of starbases that never leaves. No planetary defence until a first real raid on the empire.

**Pages.** Every page the browser loads is counted under the purpose it served, next to what that purpose brought in. Actions are ranked by return per page, in the order of decision 9. The bot slows down by itself at the first sign of the limit: a rate-limit answer, a captcha in universe 31, or the server answering slowly.

**Speed.** The bot reads the speed on every cycle, as now. It stores each change with the Spice value at that moment, so the steps of the curve become known, and plans again when the speed changes.

**Settings.** The bot owns them. A universe profile gives the starting values; the bot changes them from measurements and writes each change to the configuration history with its reason. The operator can still override any of them.

## Starting values chosen by the assistant

None is built yet. Each will be one named constant or setting, listed again on the page of its step with how to reverse it.

| Value | Start | Why |
|---|---|---|
| Payback window | 14 days | The operator accepted it as the starting value. Shorter means more starbases now and a smaller economy later |
| First squadron | 3 starbases | Two to raid and one to stay. Three cost 9 million Metal, about half a day of today's output |
| Home guard | A third of the starbases, never fewer than one | "Never all out at once" needs a number. A third still leaves most of the cargo raiding |
| Simulator check | 10 battles against defended planets in which the forecast names the winner every time and the own losses are within 20% of the forecast | The simulator has only met planets it believed undefended: 157 wins and 9 losses, every loss on a planet whose spy report hid the defence |
| Maximum planets | 11, corrected by the server's refusal | Classic allows a homeworld and 10 colonies. The test universe may differ, and the server says so when a colony ship is refused |
| When free 300-field positions run out | Search further: more systems, then the next galaxy | The rule is strict, so the answer to a shortage is distance, never a smaller planet |

## Order of work

Agreed in decision 15. Universe 31 is the rehearsal ground for all of it.

| Step | What | Judged by |
|---|---|---|
| 1 | Page ledger | Every page load is counted under one purpose; the ledger's total is within 2% of the limiter's own count; pages per day by purpose, and return per page, appear in the outcomes report |
| 2 | Starbase program and payback rule in universe 31 | The first starbase is built within 7 days of the step going live. Colony time waiting for Kryptonite falls from 26% to under 10%. Resources put into buildings and starbases together stay at or above 4.1 million an hour, the level of the last period |
| 3 | Automatic hand-off, and the bot owns its settings | Replayed from a database copy with ten planets and one arriving: no operator action between the eleventh planet and the first executed plan step. Live: seven days without a setting changed by hand |
| 4 | Page reduction against captchas | Three days without a captcha, at 90% or more of the income of the week before. Pages per day before and after |
| 5 | Opening search, offline | The simulator replays universe 31's first four days within 10%. Then: simulated hours to the first colony ship and to 11 planets, against the record of 64 and 84 |
| 6 | Starbase raids, simulator check, recall, home guard, attack menu | The simulator check above. Loot per starbase per day. No launch that takes the home guard below its floor. One recall tested live on a transport |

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
- How long strict 300-field colonization takes when other players compete for the positions near home.
- Whether attacks on active players become automatic in the test universe. Decision 18 covers universe 31; it is decided again for the test.
- Whether a live rehearsal of the opening is possible: it needs a fresh account in a universe where that is allowed.
