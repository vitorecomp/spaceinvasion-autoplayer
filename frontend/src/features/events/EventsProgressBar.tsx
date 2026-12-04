import React from "react";
import type { PlannedActionData, QueueJobData, SpacePassTaskPayload } from "../../types/api";
import { clampPct, finiteNum, fmtClockTime, fmtHms, fmtInt } from "../../utils/formatters";
import { cleanQueueJobTitle } from "../operations/planActions";
import { formatSpacePassTaskStatus } from "./eventsHelpers";

export type EventsTone = "mint" | "cyan" | "amber" | "red" | "muted";

export interface EventsProgressBarProps {
  label: string;
  done: number | null | undefined;
  goal: number | null | undefined;
  unit?: string;
  tone?: EventsTone;
  detail?: string;
  pctOverride?: number;
}

export const EventsProgressBar: React.FC<EventsProgressBarProps> = ({
  label,
  done,
  goal,
  unit = "",
  tone = "mint",
  detail,
  pctOverride,
}) => {
  const safeDone = Math.max(0, finiteNum(done, 0) ?? 0);
  const safeGoal = finiteNum(goal, null);
  const pct =
    pctOverride !== undefined
      ? clampPct(pctOverride)
      : safeGoal !== null && safeGoal > 0
        ? clampPct((safeDone / safeGoal) * 100)
        : 0;
  const suffix = unit ? ` ${unit}` : "";
  const ratioLabel =
    safeGoal !== null && safeGoal > 0
      ? `${fmtInt(safeDone)}/${fmtInt(safeGoal)}${suffix} (${Math.round(pct)}%)`
      : `${fmtInt(safeDone)}${suffix}`;

  return (
    <div className="ev-prog-row">
      <div className="ev-prog-head tabular">
        <span className="ev-prog-label">{label}</span>
        <span className="ev-prog-val">{ratioLabel}</span>
      </div>
      <div
        className="meter-track"
        role="progressbar"
        aria-valuenow={Math.round(pct)}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-label={label}
      >
        <div className={`ev-prog-fill is-${tone}`} style={{ width: `${pct}%` }} />
      </div>
      {detail ? <div className="ev-prog-detail muted">{detail}</div> : null}
    </div>
  );
};

export interface EventsKpiCardProps {
  label: string;
  value: React.ReactNode;
  sub?: React.ReactNode;
  tone?: EventsTone;
}

export const EventsKpiCard: React.FC<EventsKpiCardProps> = ({ label, value, sub, tone }) => (
  <div className={`kpi-card ev-kpi-card${tone ? ` is-${tone}` : ""}`}>
    <span className="kpi-label tabular">{label}</span>
    <span className="kpi-value tabular">{value}</span>
    {sub ? <span className="kpi-sub tabular">{sub}</span> : null}
  </div>
);

export const EventsBadge: React.FC<{ label: string; tone?: EventsTone }> = ({
  label,
  tone = "muted",
}) => <span className={`ev-badge is-${tone} tabular`}>{label}</span>;

export const SpacePassMilestonesCard: React.FC<{
  title: string;
  tasks: SpacePassTaskPayload[];
  emptyMessage?: string;
}> = ({ title, tasks, emptyMessage = "No matching Space Pass milestone tracked yet." }) => (
  <section className="ev-card">
    <div className="ev-card-head">
      <h3>{title}</h3>
      <span className="module-meta tabular">{tasks.length} task(s)</span>
    </div>
    {tasks.length === 0 ? (
      <p className="muted">{emptyMessage}</p>
    ) : (
      <div className="ev-task-stack">
        {tasks.map((task) => {
          const st = formatSpacePassTaskStatus(task);
          const freeTxt = Array.isArray(task.free_rewards) && task.free_rewards.length > 0
            ? task.free_rewards.join(", ")
            : "—";
          const vipTxt = Array.isArray(task.vip_rewards) && task.vip_rewards.length > 0
            ? task.vip_rewards.join(", ")
            : "—";
          return (
            <div className="ev-task-item" key={`${task.index}-${task.name}`}>
              <div className="ev-task-top">
                <div className="ev-task-titles">
                  <span className="ev-task-name">{task.name || task.description || "Task"}</span>
                  {task.period ? <EventsBadge label={task.period} tone="cyan" /> : null}
                </div>
                <EventsBadge label={st.label} tone={st.tone} />
              </div>
              <EventsProgressBar
                label={task.description || task.name || "Milestone progress"}
                done={task.done ?? 0}
                goal={task.goal ?? 0}
                tone={st.tone}
              />
              <div className="ev-rewards-row tabular">
                <span>Free: {freeTxt}</span>
                <span>VIP: {vipTxt}</span>
              </div>
            </div>
          );
        })}
      </div>
    )}
  </section>
);

export const EventFlightsSection: React.FC<{
  title: string;
  activeQueues: QueueJobData[];
  plannedActions: PlannedActionData[];
  nowEpochSec: number;
  emptyText: string;
}> = ({ title, activeQueues, plannedActions, nowEpochSec, emptyText }) => (
  <section className="ev-card">
    <div className="ev-card-head">
      <h3>{title}</h3>
      <span className="module-meta tabular">
        {activeQueues.length} active · {plannedActions.length} queued
      </span>
    </div>
    {activeQueues.length === 0 && plannedActions.length === 0 ? (
      <p className="muted">{emptyText}</p>
    ) : (
      <div className="ev-split-two">
        <div>
          <div className="ev-sublabel tabular">IN-FLIGHT QUEUES</div>
          {activeQueues.length === 0 ? (
            <p className="muted">No active fleets in flight.</p>
          ) : (
            <div className="table-wrap">
              <table className="data-table tabular">
                <thead>
                  <tr>
                    <th>Flight</th>
                    <th>Rem</th>
                    <th>Arrival</th>
                  </tr>
                </thead>
                <tbody>
                  {activeQueues.map((q, idx) => {
                    const finTs = finiteNum(q.finish_ts, 0);
                    const rem =
                      finTs > 0 && nowEpochSec > 0
                        ? Math.max(0, Math.round(finTs - nowEpochSec))
                        : finiteNum(q.remaining_seconds, 0);
                    return (
                      <tr key={`q-${q.item_id ?? idx}-${q.target_id ?? idx}`}>
                        <td>{cleanQueueJobTitle(q)}</td>
                        <td>{fmtHms(rem)}</td>
                        <td>{fmtClockTime(q.finish_ts, nowEpochSec)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
        <div>
          <div className="ev-sublabel tabular">PLANNED ACTIONS</div>
          {plannedActions.length === 0 ? (
            <p className="muted">No planned actions queued.</p>
          ) : (
            <div className="table-wrap">
              <table className="data-table tabular">
                <thead>
                  <tr>
                    <th>Prio</th>
                    <th>Target</th>
                    <th>ETA</th>
                    <th>Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {plannedActions.map((act, idx) => (
                    <tr key={`p-${act.kind}-${act.target_name}-${idx}`}>
                      <td>{act.priority || "—"}</td>
                      <td>
                        {act.kind} · {act.target_name || act.planet_coords || "—"}
                      </td>
                      <td>{act.wait_eta || act.total_eta || "—"}</td>
                      <td>{act.reason || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    )}
  </section>
);
