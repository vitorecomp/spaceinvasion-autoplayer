# Measurement for the next plan

**Status: built on 2026-11-21.** This is not a plan. It changes nothing the bot decides or does. It records, in PostgreSQL, what was missing when [plan v4](04-plan-v4-pooled-empire.md) was judged, so that the next plan can be judged from stored data.

The operator moved the bot to PostgreSQL on 2026-11-20 and invited the assistant to log whatever would help evaluate plans. The assistant chose what to record. The choices are listed below with their limits.

## Why

Judging plan v4 raised seven questions that the stored data could not answer, or answered only after reconstruction.

| Question | Why it could not be answered | What records it now |
|---|---|---|
| Which plan rule asked for each executed action? | The commander turns a planned action into an API command that carries no reason. The action log said "API build command" for every build, so fills and loans could not be counted | `action_history.details_json` |
| How much mine output is lost to full warehouses? | A mine drops to 5% output when its warehouse is full. The per-minute production series reports the nominal rate, so the loss never showed. It was about a third of the output before plan v4 | `plan_eval_samples.lost_per_hour`, and `full` and `lost` per colony |
| Why is each colony idle, over time? | The idle diagnosis was kept for 24 hours in memory, summed over all colonies | `colonies_json[].state` and `reason` |
| Which resource do the next steps lack? | Not recorded | `empire_json.next_cost`, `spare` and `binding` |
| How much furnace capacity is there, and how much of it runs? | Reconstructed from the readings of a script, nine of them in 19 hours | `furnace_capacity_per_hour`, `furnaces_on`, `metal_per_hour` |
| Where is the fleet? | Not recorded | `empire_json.fleet` |
| Why did the bot stop? | Inferred from gaps in the per-minute series | `runtime_events` |

The fleet review of 2026-11-21 added an eighth question: which fleet slots are in use, and what holds a planned flight? Slot use could be rebuilt from the state snapshots, but the plan and the reason a flight was on hold were not stored, so only one moment could be traced end to end. `colonies_json[].slots` and `empire_json.fleet_actions` record both.

## What is recorded

Database revision `0005` adds two tables and one column. All three are append-only.

### The plan rule behind each executed action

`action_history.details_json` holds the cost of the action and, when the live plan held a matching action, the rule that asked for it.

```json
{
  "adaptive": true,
  "plan_run_id": 36,
  "cost": {"pig_iron": 64000, "metal": 25600, "kryptonite": 0, "spice": 0},
  "plan": {
    "tag": "fill",
    "seq": 212,
    "kind": "BUILD",
    "priority": "P2",
    "ready": true,
    "reason": "AI-Planner fill #212: build Metal warehouse L6 while Development center L11 waits",
    "age_s": 31.5
  }
}
```

`plan.tag` names the rule:

| Tag | The planned action was |
|---|---|
| `plan_step` | A step of the AI plan, started in plan order. `seq` is its number in the plan |
| `fill` | A later plan step started early by the fill rule of plan v4 |
| `loan` | A shipment that lends one colony's savings to an earlier step of another. `seq` is the borrower's step |
| `plan_transport` | Any other shipment for a plan step |
| `infra_cargo` | A transport ordered to reach the cargo capacity the plan needs |
| `empire_smelt` | A furnace switched on for other colonies (plan v4) |
| `surplus_smelt` | A furnace switched on to smelt ahead: on Pig iron its colony's own steps do not need (2026-11-21, [page 08](08-idle-stock-flight-times-and-smelting.md)) |
| `ai_throttle` | Any other furnace order of the AI-Planner |
| `manual_queue` | An item the operator queued |
| `other` | Everything the rule-based planner emits: raids, recycling, fleet builds, scans |

The bridge keeps the last three plans it computed for the live configuration. An executed command matches a planned action of the same kind, on the same colony, with the same target (building, ship, destination or coordinates). Research is matched without the colony.

Two limits. A command the operator sends by hand is attributed to the plan if the plan held the same action; `plan.age_s` says how old that plan was. A command that matches nothing has no `plan` key.

### Plan evaluation samples

`plan_eval_samples` gets at most one row per 5 minutes. A row is written when the bridge computes the live plan, so there are no rows while the bot is stopped or paused. A gap between rows is a stop.

| Column | Meaning |
|---|---|
| `sample_bucket`, `ts` | Start of the 5-minute bucket, and the time the sample was taken |
| `planner_mode`, `adaptive_execution`, `plan_run_id` | The planner in effect, the plan v2 to v4 switch, and the active AI plan (`ai_planner_runs.id`) |
| `total_colonies`, `active_builders` | Colonies, and how many are building |
| `idle_with_affordable` | Colonies idle while a plan step was affordable |
| `furnaces_on`, `furnace_capacity_per_hour`, `metal_per_hour` | Furnaces switched on, Metal per hour with every furnace at 100%, and Metal per hour being made |
| `stock_total` | Resources held on the colonies |
| `lost_per_hour` | Mine output lost to full warehouses: 95% of the nominal rate of every resource whose warehouse is at least 99% full |
| `empire_json` | See below |
| `colonies_json` | One object per colony, see below |

`empire_json`:

| Key | Meaning |
|---|---|
| `stock`, `storage`, `inbound` | Resources held, warehouse capacity, and cargo in flight to the colonies |
| `rate`, `lost` | Nominal output per hour (Pig iron net of the furnaces), and the part lost to full warehouses |
| `next_cost`, `next_missing` | Cost of every colony's next building step, and what each colony lacks for its own |
| `spare`, `binding` | `stock + inbound - next_cost`, and the resource the next steps are shortest of (empty when the empire holds enough of each) |
| `furnace` | `capacity`, `on` (capacity switched on), `count`, `count_on` |
| `idle` | Colonies per idle state, `idle_with_affordable`, `ready_not_started` |
| `actions` | Actions in the plan by rule (`by_tag`) and by kind, with how many can start now |
| `fleet` | Hulls docked, fleets in flight, and per mission the fleets, how many are returning, their hulls and their cargo |
| `fleet_actions` | The plan's fleet actions (attack, recycle, spy, transport, station, colonize). `by_kind` counts them, how many can start now, and what holds the others. `list` keeps the first 24 in plan order with origin, target, the yield per hour the planner expects, and the holds |
| `runtime` | Boot id of the API process, paused and gate flags, the active plan's id, age and number of steps |

When `next_missing` is above zero while `spare` is positive, the empire holds the resources but in the wrong colony.

Each object in `colonies_json` has `planet_id`, `coords`, `state` and `reason` (the idle diagnosis), `idle_affordable`, `stock`, `storage`, `full` (resources whose warehouse is full), `rate`, `lost`, `inbound`, `b2_level`, `b2_pct`, `furnace_capacity`, `energy_net`, `ships`, `slots`, and `next`: the colony's next building step with its rule, plan step number, cost and what is missing.

`slots` describes the colony's fleet slots. A slot is one fleet in flight from the colony. `level` is the Fleet base level, `limit` is the number of slots the bridge enforces (what the game's fleet page reports), `used` is the number of fleets in flight, and `missions` splits them by mission.

A hold is the text the planner or the bridge puts in `[Hold: ...]` at the end of an action's reason. It is stored without its numbers, in lower case, so that "Fleet slots full (5/5 in flight)" and "Fleet slots full (7/7 in flight)" count as the same hold.

The idle states are those of the AI-Planner's diagnosis. In the rule-based planner mode `state` is empty.

### Runtime events

`runtime_events` gets one row per event.

| `kind` | Written when | `details_json` |
|---|---|---|
| `api_boot` | The API process starts | `boot_id`, `code_digest` (a hash of every `backend/**/*.py` file, so a restart caused by a code change shows as a new digest), the switch and planner mode, the pause and gate flags |
| `bot_paused`, `bot_resumed` | The pause state changes through the `bot_control` command | |
| `gate_detected` | An anti-bot check pauses the bot | The message in `message` |
| `gate_cleared` | A resume clears the gate | |

The table has a free `kind` and a JSON `details_json`, so a later plan can log new kinds of events without a schema change.

## What it costs

Measured on a live snapshot of 11 colonies: 5.6 ms for the idle diagnosis and 2.2 ms to build the sample, once per 5 minutes. A sample is about 15 KB of JSON, about 4.3 MB per day before compression. An action row gains one small JSON value. No page view is added.

A fault in this telemetry cannot stop the bot. Samples and events are written through `DatabaseStore.try_record_plan_eval_sample` and `try_record_runtime_event`, which log a database fault and return. A failed sample is not retried within its bucket.

## How to read it

`scripts/plan_outcomes_report.py` compares periods on the outcome measures the verdict on plan v4 used, and on the new samples and events. Give one mark per change that started a period:

```bash
.venv/bin/python3 scripts/plan_outcomes_report.py \
    --mark "plan v3=2026-11-19T18:26:36" --mark "plan v4=2026-11-20T07:51:42"
```

Each period runs to the next mark, the last one to `--until` (default: now). Times are UTC. The session is read-only. Per period it prints resources put into buildings per hour and the share spent on warehouses, building levels, builders busy, mine output growth, server points, Metal made against furnace capacity, loot and recycling, how often each warehouse was full, the change in stock, and executed actions by kind. From the samples it adds colony time idle with an affordable step, output lost to full warehouses, furnace use, the resource the next steps lacked, colony time by idle state, executed actions by plan rule, and runtime events.

For anything else, query the tables. The queries below are read-only. They run inside the PostgreSQL container and need no credentials.

```bash
podman exec -e PGOPTIONS='-c default_transaction_read_only=on' spaceinvasion_postgres \
  psql -U spaceinvasion -d spaceinvasion -X -c "<query>"
```

Executed actions by plan rule since a point in time:

```sql
SELECT kind, details_json->'plan'->>'tag' AS rule, count(*)
FROM action_history
WHERE executed = 1 AND dry_run = 0 AND ts >= extract(epoch FROM timestamptz '2026-11-21 08:00+00')
GROUP BY 1, 2 ORDER BY 3 DESC;
```

Colony time by idle state, and mine output lost, per hour of the day:

```sql
SELECT to_char(to_timestamp(s.ts) AT TIME ZONE 'UTC', 'MM-DD HH24') AS hour,
       c->>'state' AS state, count(*) AS colony_samples
FROM plan_eval_samples s, jsonb_array_elements(s.colonies_json) c
GROUP BY 1, 2 ORDER BY 1, 3 DESC;

SELECT to_char(to_timestamp(ts) AT TIME ZONE 'UTC', 'MM-DD HH24') AS hour,
       round(avg(lost_per_hour)) AS lost_per_hour,
       round(avg(metal_per_hour / nullif(furnace_capacity_per_hour, 0))::numeric, 2) AS furnace_use,
       round(avg(active_builders)::numeric, 2) AS builders
FROM plan_eval_samples GROUP BY 1 ORDER BY 1;
```

How often each resource was the one the next steps lacked:

```sql
SELECT empire_json->>'binding' AS binding, count(*) FROM plan_eval_samples GROUP BY 1 ORDER BY 2 DESC;
```

Fleet slots by mission per colony, and how often a colony was full:

```sql
SELECT c->>'coords' AS colony,
       round(avg((c->'slots'->>'used')::int)::numeric, 2) AS in_flight,
       round(avg(coalesce((c->'slots'->'missions'->>'attack')::int, 0))::numeric, 2) AS attack,
       round(avg(coalesce((c->'slots'->'missions'->>'recycle')::int, 0))::numeric, 2) AS recycle,
       round(avg(coalesce((c->'slots'->'missions'->>'transport')::int, 0))::numeric, 2) AS transport,
       round(avg(((c->'slots'->>'used')::int >= (c->'slots'->>'limit')::int)::int)::numeric, 2) AS share_full
FROM plan_eval_samples s, jsonb_array_elements(s.colonies_json) c
GROUP BY 1 ORDER BY 1;
```

Raids in the plan, how many could start, and what held the rest, per hour:

```sql
SELECT to_char(to_timestamp(s.ts) AT TIME ZONE 'UTC', 'MM-DD HH24') AS hour,
       round(avg(coalesce((s.empire_json->'fleet_actions'->'by_kind'->'ATTACK'->>'n')::int, 0))::numeric, 1) AS raids,
       round(avg(coalesce((s.empire_json->'fleet_actions'->'by_kind'->'ATTACK'->>'ready')::int, 0))::numeric, 1) AS ready
FROM plan_eval_samples s GROUP BY 1 ORDER BY 1;

SELECT k.key AS kind, h.key AS hold, sum(h.value::int) AS action_samples
FROM plan_eval_samples s,
     jsonb_each(s.empire_json->'fleet_actions'->'by_kind') k,
     jsonb_each_text(k.value->'holds') h
GROUP BY 1, 2 ORDER BY 3 DESC;
```

Restarts, with the code each one ran and how long the bot had been silent before it:

```sql
SELECT to_char(to_timestamp(e.ts) AT TIME ZONE 'UTC', 'MM-DD HH24:MI') AS at, e.kind,
       e.details_json->>'code_digest' AS code,
       round(e.ts - (SELECT max(recorded_at) FROM hourly_production_history h WHERE h.recorded_at < e.ts)) AS silent_s
FROM runtime_events e ORDER BY e.id;
```

## What is still not recorded

- **Raid by raid.** A raid's hulls are in the action row's message and its loot in `battle_reports`. Nothing links the two rows.
- **Raids the planner dropped.** The planner keeps 12 harvest flights and discards the rest before the bridge sees them. A sample shows the raids that are in the plan, not the best raid that was left out.
- **Delivered cargo.** The bridge counts a delivery only when it sees the fleet returning. That count stays in memory.
- **Plan adherence.** Which plan steps were built on schedule can be derived from `ai_planner_runs.result_json` and `planet_snapshots`. It is not stored as a number.
- **Who sent a command.** The commander and the operator console both arrive as `source = 'api'`.

## Where the code is

| Part | Code |
|---|---|
| Tables and column | `backend/db/models/plan_eval.py`, `backend/db/models/telemetry.py`, `backend/db/migrations/versions/0005_plan_eval_telemetry.py` |
| Reads and writes | `backend/db/repos/plan_eval.py`, `backend/db/store.py`, `backend/runtime/bridge/_db_gateway_plan_eval.py` |
| Rule names and matching | `backend/planner/provenance.py` |
| The sample | `backend/planner/plan_eval.py`, and `backend/planner/plan_eval_fleet.py` for the fleet part |
| When it is written | `backend/runtime/bridge/_ledgers_plan_eval.py`, called from `plan_assembly.py`, `_exec_postprocess.py`, `lifecycle.py`, `bridge.py` and `backend/runtime/api/handlers/bot_control.py` |
| The report | `scripts/plan_outcomes_report.py`, `scripts/_plan_outcomes_metrics.py` |
| Tests | `tests/unit/planner/test_plan_eval.py` (21), `tests/unit/planner/test_plan_eval_fleet.py` (5), `tests/unit/db/test_plan_eval_repo.py` (7), `tests/unit/runtime/test_plan_eval_telemetry.py` (6), `tests/unit/tooling/test_plan_outcomes_report.py` (9) |
