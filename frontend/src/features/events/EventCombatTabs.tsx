import React from "react";
import type { DashboardPayload } from "../../types/api";
import { finiteNum, fmtInt, fmtShortDateTime } from "../../utils/formatters";
import {
  EVENT_TABS,
  type EventTabKey,
  computeDaysUntilIso,
  computeLiveRemainingSeconds,
  findCalendarEntry,
  findSpacePassTasksForEvent,
  fmtCountdownOrDash,
  fmtTsWithAge,
  formatCalendarWindowText,
  partitionEventActionsAndQueues,
  resolveEventTabForCalendarSlug,
  sortSpecialEventsForTab,
  sumLootRecycleHourly,
} from "./eventsHelpers";
import {
  EventFlightsSection,
  EventsBadge,
  EventsKpiCard,
  EventsProgressBar,
  SpacePassMilestonesCard,
} from "./EventsProgressBar";

export const AlienTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const alien = dashboard?.alien_status;
  const spTasks = findSpacePassTasksForEvent(dashboard?.space_pass_status, ["alien"]);
  const remSec = computeLiveRemainingSeconds(alien?.last_scan_ts, alien?.time_left_seconds, nowEpochSec);
  const holes = Array.isArray(alien?.holes) ? alien!.holes! : [];
  const verdicts = Object.entries(alien?.class_verdicts || {});
  const blocked = Object.entries(alien?.blocked_classes || {});
  const ships = Array.isArray(alien?.assembled_ships) ? alien!.assembled_ships! : [];

  return (
    <div className="ev-tab-stack" id="events-pane-alien">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Alien Waves</h3>
            <EventsBadge label={alien?.wave_active ? "WAVE ACTIVE" : "IDLE"} tone={alien?.wave_active ? "mint" : "muted"} />
            <EventsBadge label={alien?.fleet_assembled ? "FLEET READY" : "NO FLEET"} tone={alien?.fleet_assembled ? "cyan" : "muted"} />
            {alien?.navi_has_alien !== null && alien?.navi_has_alien !== undefined ? (
              <EventsBadge label={alien.navi_has_alien ? "NAVI: ALIEN" : "NAVI: CLEAR"} tone={alien.navi_has_alien ? "amber" : "muted"} />
            ) : null}
          </div>
          <span className="module-meta tabular">
            Window: {alien?.window || "—"} · Left: {remSec !== null ? fmtCountdownOrDash(remSec) : alien?.time_left || "—"}
          </span>
        </div>

        <div className="ev-task-stack">
          <EventsProgressBar label="Attacks Used" done={alien?.attacks_used ?? 0} goal={alien?.attacks_max ?? 0} tone="mint" />
          <EventsProgressBar label="War Emblems Looted" done={alien?.emblems_looted ?? 0} goal={alien?.emblems_max ?? 0} tone="cyan" />
          <EventsProgressBar label="Spice Looted" done={alien?.spice_looted ?? 0} goal={alien?.spice_limit ?? 0} tone="amber" />
          <EventsProgressBar label="Fleet Strength" done={alien?.strength_current ?? 0} goal={alien?.strength_start ?? 0} tone="mint" />
        </div>
      </section>

      <SpacePassMilestonesCard title="Space Pass Alien-Attack Milestone" tasks={spTasks} />

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Black Holes</h3>
          <span className="module-meta tabular">{holes.length} hole(s)</span>
        </div>
        {holes.length === 0 ? (
          <p className="muted">No Alien Black Holes scanned yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="data-table tabular" id="events-alien-holes-table">
              <thead>
                <tr>
                  <th>Hole</th>
                  <th>Coords</th>
                  <th>Class</th>
                  <th className="col-right">Req Power</th>
                  <th>Rewards</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {holes.map((h) => (
                  <tr key={`${h.hole_id}-${h.galaxy}-${h.system}`}>
                    <td>#{h.hole_id}</td>
                    <td>{h.galaxy}:{h.system}</td>
                    <td>{h.level_class != null ? `L${h.level_class}` : "—"}</td>
                    <td className="col-right">{fmtInt(h.required_power)}</td>
                    <td>
                      {fmtInt(h.reward_spice)} Spi · {fmtInt(h.reward_emblems)} Emb
                    </td>
                    <td>
                      <EventsBadge label={h.attacked ? "ATTACKED" : "OPEN"} tone={h.attacked ? "mint" : "cyan"} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="ev-split-two">
        <section className="ev-card">
          <div className="ev-card-head">
            <h3>Class Verdicts &amp; Blocked Classes</h3>
            <span className="module-meta tabular">{verdicts.length} verdict(s)</span>
          </div>
          {verdicts.length === 0 && blocked.length === 0 ? (
            <p className="muted">No class verdicts recorded yet.</p>
          ) : (
            <>
              {blocked.length > 0 ? (
                <div className="ev-chip-row">
                  {blocked.map(([cls, until]) => (
                    <EventsBadge
                      key={cls}
                      label={`Blocked L${cls} (${fmtShortDateTime(until)})`}
                      tone="red"
                    />
                  ))}
                </div>
              ) : null}
              {verdicts.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table tabular">
                    <thead>
                      <tr>
                        <th>Class</th>
                        <th>Verdict</th>
                        <th>Updated</th>
                      </tr>
                    </thead>
                    <tbody>
                      {verdicts.map(([cls, v]) => (
                        <tr key={cls}>
                          <td>{cls}</td>
                          <td>{v?.verdict || "—"}</td>
                          <td>{fmtTsWithAge(v?.ts, nowEpochSec)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </>
          )}
        </section>

        <section className="ev-card">
          <div className="ev-card-head">
            <h3>Assembled Ships</h3>
            <span className="module-meta tabular">{ships.length} hull(s)</span>
          </div>
          {ships.length === 0 ? (
            <p className="muted">No ships assembled in Alien Wave yet.</p>
          ) : (
            <div className="table-wrap">
              <table className="data-table tabular">
                <thead>
                  <tr>
                    <th>Ship</th>
                    <th className="col-right">Remaining / Start</th>
                  </tr>
                </thead>
                <tbody>
                  {ships.map((s) => (
                    <tr key={s.ship_id}>
                      <td>{s.name}</td>
                      <td className="col-right">
                        {fmtInt(s.remaining)} / {fmtInt(s.start)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
};

export const SpaciaRaidTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const calEntry = findCalendarEntry(dashboard?.universe_status?.event_calendar, EVENT_TABS[5].slugs);
  const spTasks = findSpacePassTasksForEvent(dashboard?.space_pass_status, ["spacia"]);
  const { activeQueues, plannedActions } = partitionEventActionsAndQueues(dashboard, "spacia_raid");
  const lootSum = dashboard?.loot_recycle_summary;
  const hourly = sumLootRecycleHourly(dashboard?.loot_recycle_hourly);
  const active = Boolean(calEntry?.active);

  return (
    <div className="ev-tab-stack" id="events-pane-spacia_raid">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Spacia-Raid</h3>
            <EventsBadge label={active ? "ACTIVE" : calEntry ? "UPCOMING" : "STANDBY"} tone={active ? "mint" : calEntry ? "cyan" : "muted"} />
            {calEntry?.boost ? <EventsBadge label="BOOST" tone="cyan" /> : null}
          </div>
          <span className="module-meta tabular">{formatCalendarWindowText(calEntry)}</span>
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard label="Stolen (24h)" value={fmtInt(lootSum?.total_stolen ?? hourly.stolenTotal)} tone="mint" />
          <EventsKpiCard label="Attack Count (24h)" value={fmtInt(lootSum?.attack_count ?? hourly.attackCount)} />
          <EventsKpiCard label="In-Flight Raids" value={fmtInt(activeQueues.length)} />
          <EventsKpiCard label="Queued Spacia Actions" value={fmtInt(plannedActions.length)} />
        </div>
      </section>

      <SpacePassMilestonesCard title="Space Pass Spacia-Raid Milestone" tasks={spTasks} />

      <EventFlightsSection
        title="Spacia Attacks &amp; Queue"
        activeQueues={activeQueues}
        plannedActions={plannedActions}
        nowEpochSec={nowEpochSec}
        emptyText="No active or queued Spacia raids."
      />
    </div>
  );
};

export const RubblefieldsTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const calEntry = findCalendarEntry(dashboard?.universe_status?.event_calendar, EVENT_TABS[6].slugs);
  const spTasks = findSpacePassTasksForEvent(dashboard?.space_pass_status, ["rubble"]);
  const { activeQueues, plannedActions } = partitionEventActionsAndQueues(dashboard, "rubblefields");
  const lootSum = dashboard?.loot_recycle_summary;
  const hourly = sumLootRecycleHourly(dashboard?.loot_recycle_hourly);
  const active = Boolean(calEntry?.active);

  return (
    <div className="ev-tab-stack" id="events-pane-rubblefields">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Rubblefields</h3>
            <EventsBadge label={active ? "ACTIVE" : calEntry ? "UPCOMING" : "STANDBY"} tone={active ? "mint" : calEntry ? "cyan" : "muted"} />
            {calEntry?.boost ? <EventsBadge label="BOOST" tone="cyan" /> : null}
          </div>
          <span className="module-meta tabular">{formatCalendarWindowText(calEntry)}</span>
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard label="Recycled (24h)" value={fmtInt(lootSum?.total_recycled ?? hourly.recycledTotal)} tone="mint" />
          <EventsKpiCard label="Recycled (7d History)" value={fmtInt(hourly.recycledTotal)} />
          <EventsKpiCard label="Recycle Runs (24h)" value={fmtInt(lootSum?.recycle_count ?? hourly.recycleCount)} />
          <EventsKpiCard label="In-Flight / Queued" value={`${activeQueues.length} / ${plannedActions.length}`} />
        </div>
      </section>

      <SpacePassMilestonesCard title="Space Pass Rubblefields Milestone" tasks={spTasks} />

      <EventFlightsSection
        title="Rubblefields Recycles &amp; Queue"
        activeQueues={activeQueues}
        plannedActions={plannedActions}
        nowEpochSec={nowEpochSec}
        emptyText="No active or queued Rubblefields recycles."
      />
    </div>
  );
};

export const SpecialCalendarTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
  onJumpToTab: (tabKey: EventTabKey) => void;
}> = ({ dashboard, nowEpochSec, onJumpToTab }) => {
  const cal = dashboard?.universe_status?.event_calendar;
  const specials = sortSpecialEventsForTab(cal, nowEpochSec);
  const calEntries = Array.isArray(cal?.entries) ? cal!.entries! : [];
  const tm = dashboard?.transmitter_status || {};
  const streakHist = Array.isArray(tm.streak_multiplier_history) ? tm.streak_multiplier_history : [];

  return (
    <div className="ev-tab-stack" id="events-pane-special">
      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Special Non-Rotation Events</h3>
          <span className="module-meta tabular">{specials.length} event(s)</span>
        </div>
        {specials.length === 0 ? (
          <p className="muted">No upcoming or active non-rotation special events reported.</p>
        ) : (
          <div className="ev-task-stack">
            {specials.map((ev) => {
              const daysLeft = computeDaysUntilIso(ev.endDate, nowEpochSec);
              return (
                <div className="ev-task-item" key={ev.key}>
                  <div className="ev-task-top">
                    <span className="ev-task-name">{ev.name}</span>
                    <EventsBadge label={ev.active ? "ACTIVE" : "UPCOMING"} tone={ev.active ? "mint" : "cyan"} />
                  </div>
                  <div className="ev-rewards-row tabular">
                    <span>Window: {ev.datesLabel || "Dates pending"}</span>
                    <span>{daysLeft !== null ? `${daysLeft}d remaining` : "No end countdown"}</span>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Daily Login &amp; Interdimensional Transmitter</h3>
            <EventsBadge
              label={tm.daily_bonus_available ? "BONUS READY" : tm.due ? "DUE" : "IDLE"}
              tone={tm.daily_bonus_available || tm.due ? "amber" : "mint"}
            />
          </div>
          <span className="module-meta tabular">Day key: {String(tm.today_day_key || "—")}</span>
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard label="Streak Day" value={tm.login_streak_day != null ? `Day ${tm.login_streak_day}` : "—"} />
          <EventsKpiCard label="Yield Multiplier" value={tm.yield_multiplier != null ? `x${tm.yield_multiplier}` : "—"} tone="cyan" />
          <EventsKpiCard label="Best 14d Mult" value={tm.best_14d_multiplier != null ? `x${tm.best_14d_multiplier}` : "—"} />
          <EventsKpiCard
            label="Free / Held / Spend"
            value={`${tm.free_spins_remaining ?? "—"} / ${tm.held_spins ?? 0} / ${tm.spendable_spins ?? "—"}`}
          />
          <EventsKpiCard
            label="Activations Today"
            value={`${finiteNum(tm.activations_today, 0)} / ${finiteNum(tm.daily_spin_cap, 0) || "—"}`}
            sub={tm.latest_reward ? `Last: ${String(tm.latest_reward)}` : undefined}
          />
        </div>
        {streakHist.length > 0 ? (
          <div className="ev-chip-row tabular">
            {streakHist.map((entry, idx) => (
              <EventsBadge
                key={`st-${idx}`}
                label={`${String(entry?.day || entry?.date || `#${idx + 1}`)} x${entry?.multiplier ?? entry?.yield_multiplier ?? 1}`}
                tone="cyan"
              />
            ))}
          </div>
        ) : null}
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Weekly Event Rotation Schedule</h3>
          <span className="module-meta tabular">{calEntries.length} entry(s)</span>
        </div>
        {calEntries.length === 0 ? (
          <p className="muted">No weekly rotation schedule parsed yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="data-table tabular" id="events-calendar-schedule-table">
              <thead>
                <tr>
                  <th>Event</th>
                  <th>Window</th>
                  <th>State</th>
                  <th className="col-right">Tab</th>
                </tr>
              </thead>
              <tbody>
                {calEntries.map((entry, idx) => {
                  const targetTab = resolveEventTabForCalendarSlug(entry.slug || entry.name);
                  return (
                    <tr key={`${entry.slug}-${entry.start_date}-${idx}`}>
                      <td>{entry.name || entry.slug || "—"}</td>
                      <td>{formatCalendarWindowText(entry)}</td>
                      <td>
                        <EventsBadge label={entry.active ? "ACTIVE" : "UPCOMING"} tone={entry.active ? "mint" : "muted"} />
                        {entry.boost ? <EventsBadge label="BOOST" tone="cyan" /> : null}
                      </td>
                      <td className="col-right">
                        {targetTab ? (
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() => onJumpToTab(targetTab)}
                          >
                            Open Tab
                          </button>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};
