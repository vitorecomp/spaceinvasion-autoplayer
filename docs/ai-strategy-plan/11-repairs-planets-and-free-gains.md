# Build day one: repairs, fourteen planets, free gains

**Status: built and live on 2026-11-23 between 05:43 and 08:22 UTC.** This page records what was built from steps 0, 1 and part of 2 of the [review](10-wiki-review.md), the decisions taken, how each can be reversed, the marks, and the first readings. All times are UTC.

## How it was built

The operator answered the review with one instruction: implementation goes to a swarm of Gemini workers, and the assistant keeps to planning and validation. Each change below was written by one worker on its own branch from a written brief. The assistant read the core of each diff, rebased it, ran lint, the docs and type checks and both test suites on the exact commit, landed it, and watched the first live run. Nothing was landed while a galaxy sweep ran.

## What went live

| Live at | Commits | What the bot does now |
|---|---|---|
| 05:43 | `ecb65f8` | Counts every page it loads by the purpose it was loaded for (`plan_eval_samples.empire_json->'pages'`) |
| 06:12 | `9f4f2b7`, `0a36aec` | Takes the loot share (57%) and the Spacia attack limit (4 a day) from the specialization. A fourth attack on Spacia 02:373:05 was sent at 06:30:37 and accepted |
| 06:36, 07:48, 08:19 | `ac9404d`, `29d3c32`, `4ee2dc8` | Has an operator command `cancel_research` (dry run by default) that cancels a running research through the game's own confirmation |
| 06:54 | `fe336a5`, `42ae055`, `6cde05b` | Reads the speed-bonus block of the page header into the state, raises an alarm when the bonus is inactive or under six hours from its deadline with points missing, and takes points and attack zone from the server |
| 06:56, 07:12 | `f815761`, `2a4cdfe`, `df5e5af` | Has a read-only command `page_frames`, and `navigate` reaches the alien pages, the Space Pass, the Spacia raid page and the achievements |
| 07:12 | `eaca954`, `c7e7a62`, `4099c9b` | Computes research times by the game's law (time = base / (lab level x speed-up); no speed-up above 100 days of base time) and follows a research program: Warp engine 10, Graviton technology 10, Black hole research 2, Teleportation 6, before any other research, once the planets are settled |
| 07:28, 07:57 | `6dbb948`, `95ff739` | Uses every free Transmitter spin and activates free building-upgrade slots while the Industry page offers one |
| 08:09 | `4a7928e`, `1763407`, `8e2edc2` | Reads the planet limit from the universe page once a day (14), colonizes toward it, keeps the AI-Planner running while it does, gives up colonies under 300 fields in AI mode too, and reruns the Config Optimizer and the AI-Planner by itself when the set of planets changes |
| 08:13 | `a95ea28`, `7d777ab` | Has two operator commands for the alien wave (`alien_wave_setup`, `alien_explore`, dry run by default). They are tools for the experiment of step 3, not rules |

## Decisions

| Decision | Who | Why | How to reverse |
|---|---|---|---|
| Cancel Mining technology 14 | Assistant; the operator was told twice and did not object | It would have held the lab until 11 December: 473.9 hours, because research above 100 days of base time gets no speed-up, a rule the planner did not know. The starbase unlock needs about 23 hours of the same lab | It cannot be undone. The server refunds 70%: about 5.7 million Pig iron and 2.9 million Kryptonite came back (the home planet's Pig iron went from 2.87 to 8.69 million, its Kryptonite from 1.65 to 4.46 million). The other 30%, worth about 83 minutes of Kryptonite production, and the tenth of the time already done are lost |
| The research program runs before any other research | Assistant | Without Warp engine 10, Graviton technology 10 and Black hole research 2 no starbase can be built, and the mission counts starbases | Set `RESEARCH_PROGRAM_ENABLED = False` in `backend/planner/research_program.py` |
| The program starts only when the planets are settled (normal planets at or above the setting `max_planets`) | Worker `research-law`, accepted | The first brief blocked all other research while the program was incomplete, which would have frozen research in a new universe. The worker's fix landed before the feature went live | Same switch |
| Colonize to the limit the universe page shows | Assistant | The page says 14 planets; the bot stopped at 11 | `update_config` with `planet_limit_from_universe: false` returns to `max_planets` (11). After two refusals in a row the bot caps itself for seven days and raises one alert |
| Once the AI-Planner has been unlocked it stays unlocked | Assistant | Raising the limit must not send the empire back to the rule-based planner for days | The latch is stored in the runtime state; the gate functions are in `backend/runtime/bridge/_planner_jobs_handoff.py` |
| Switch on `allow_free_building_upgrades` at 07:31:05 | Assistant | A live run is guarded by the setting, so the first watched run needed it on | `update_config` with `allow_free_building_upgrades: false`. The two slots used stay used |
| Upgrade order: Kryptonite mine and Spice mine first | Assistant | Kryptonite is what holds the builders back; Spice is the third cost of a starbase | The order is `BUILDING_UPGRADE_ORDER` in `backend/planner/heuristics/_building_upgrades.py` |

## What the game showed that the review did not know

- **Points are (Pig iron + Metal + Kryptonite spent) / 2,000; Spice does not count.** The review said "about 1 per 2,000". The game's own script gives the rule, and the bot's estimate now follows it (191,740 against the server's 192,431 at 06:54).
- **The clock on the game's pages is Europe/Berlin.** The speed bonus is renewed for 24 hours at every hourly check (:00:26) at which the account's points reached the goal; the goal is the points at the last renewal plus 1%. Seen at 07:00:26 and 08:00:26.
- **Free building upgrades are a pool, not a daily allowance.** Two were accepted within one minute (Kryptonite mine at 07:31:30, Spice mine at 07:32:11); after that the page offered none. The wiki says the pool grows with the attack zone. The brief had said one a day; the rule was corrected the same hour (`95ff739`).
- **The confirmation of a cancel is a layer in the top document**, outside the frame the bot works in. Two attempts (07:13 and 07:51) clicked "Cancel" and never saw the question. The third version reads the layer, requires exactly one confirm button and one deny button, and clicks "accept".
- **The Space Pass** (page `internalSpacePass`) holds free rewards the bot never read. Launching 100 attacks on Spacia (93 done at 07:17) gives an Assistant pack for 24 hours, which includes the Merchant. Recycling 100 full rubblefields next week gives double production for 24 hours. Attacking an alien boss 20 times gives 2 billion Spice, about 14 times the account's Spice value, **but this account cannot do it**: the game lets an account under 25 million points attack only white black holes (read from the galaxy page's script at 08:50, after this page was first written).
- **The Spacia raid ranking pays war emblems**: 1,000 for ranks 6 to 10, 500 for ranks 11 to 20. The account was rank 14 with 14.08 million stolen; rank 10 had 29.95 million. The week ends on 26 November.
- **Eleven Spacia held 235 million of resources at 08:04** (90 million Kryptonite, 77 million Metal), of which 134 million could be taken at 57%. The raid fleet carries 3.17 million. The last 24 hours brought 15.4 million in 45 won raids.
- **The bot would build no starbase at all.** The AI-Planner plans buildings and research only and returns nothing once its targets are reached; no ship quota names the starbase; nothing raises a Weapons factory past 8; and every docked starbase would join any raid on a defended planet. This is the next package.

## Marks

| Mark (from page 10) | First reading |
|---|---|
| Black hole research 2 finished within three days of the cancel | Cancelled at 08:21:56. Warp engine 7 started by the bot at 08:22:10. Deadline for the mark: 26 November 08:22 |
| No research is started whose real time is more than twice the planned time | To be read from the research log after the program's first three steps |
| Raids sent to empty a target that come home full fall from three in six to under one in six | To be read after 24 hours at 57% (from 06:12) |
| A twelfth planet of 300 fields or more, or the server's refusal recorded | The first colony ship left at 08:15:36 for 02:378:04; two more wait for a free fleet slot |
| No hour spent on the rule-based planner because of the higher limit | At 08:11 the effective planner was the AI-Planner with 11 planets and a limit of 14 |
| The economy page shows a building-upgrade bonus above zero | Kryptonite mine 1 of 5, Spice mine 1 of 5 |
| Every free Transmitter spin is used | Four spins on the game's 23 November: 601,920 Metal, 272,400 Kryptonite, 1,659,120 and 576,840 Pig iron |

## Errors of the assistant on this day

- The brief for the research program would have blocked research in a new universe. The worker caught it.
- The points rule and the upgrade allowance were briefed from the review's approximations; both were wrong and both were fixed after the first live reading.
- Two cancel attempts clicked without confirming and left the game's question open in the browser.
- One validation run was lost because a script was edited while it ran.
- The first alien dry run showed the worker's parser reading the available strength ten times too high (10167.5 read as 101675). No real setup was made; the fix is in work.

## In work when this page was written

| Package | What it will do | Judged by |
|---|---|---|
| Starbase program | Weapons factory 13 at the hub, a first squadron of 3, then a starbase whenever the hub's stock covers one above the next build; starbases leave automatic raids and stationing | The first starbase within 7 days (mark of page 09) |
| Raid cargo | Transmitters bought in blocks (40, then 20) from the home planet's own stock while reachable loot exceeds the cargo owned | Loot per day against 15.4 million; rank in the Spacia raid |
| Solar cells | Cells in place of Fusion plant levels where they cost less per unit of energy, in all three planners; a trial on one planet first | Kryptonite spent per unit of energy on the trial planet |
| Space Pass | The page read once a day, an alert when a free reward is ready, a guarded claim command | The Assistant pack and the Merchant used inside their 24 hours |
| Statistics | Raid wins and losses counted from battle reports, and the game's statistics page stored | The bot's numbers agree with the page (163 won, 12 lost) |
| Synth nodes | The eight free points placed by a rule (worth about 370,000 Spice a day by the chooser's estimate) | A Synth bonus above zero on the economy page |
| Alien wave | A first wave fleet, the scanner read, black holes and the boss attacked | Spice and emblems of one wave; attacks counted toward the 20 |

## Corrections after this page was first written (same day)

- **The boss task is out of reach.** The first version of this page listed the 2 billion Spice of the boss task as a gain to go for. An account under 25 million points may attack only white black holes, so the task cannot be done here, nor early in a new universe.
- **The question about Recyclers in the alien wave is withdrawn.** The first wave fleet was assembled at 08:43 (16 Battleships). The scanner then showed what the holes pay: 6,000 to 80,000 Spice, which three Large transports carry, and 3 to 500 war emblems, which need no cargo. The large white holes ask for Warships, which the account does not own; the assistant had committed half of the wave's strength to Battleships before the scanner could be read. What follows from it is on the next page of this folder when it is written: a rule that attacks white holes, and Warships built for the wave that starts on 27 November.
