import React, { useEffect, useMemo, useState } from "react";
import { SortableTh } from "../../components/SortableTh";
import { useTableSort } from "../../hooks/useTableSort";
import type { PlanetData, PlannedActionData, QueueJobData } from "../../types/api";
import { classifyFlightMission } from "../fleet-control/flightClassification";
import {
  ActiveExecJobRow,
  PLAN_ACTION_SORT_COLUMNS,
  PlanActionRow,
  buildPlanetNameMaps,
  execJobBaseKey,
} from "../operations/planActions";

import type { FleetSlotUsage } from "./dashboardDerivations";

export type FleetFlightTypeFilter = "attack" | "transport" | "recycle" | "other";

const FLIGHT_FILTER_BUTTONS: ReadonlyArray<{
  key: FleetFlightTypeFilter;
  label: string;
}> = [
  { key: "attack", label: "Attack" },
  { key: "transport", label: "Transport" },
  { key: "recycle", label: "Recycle" },
  { key: "other", label: "Other" },
];

export function classifyFleetJobType(job: QueueJobData): FleetFlightTypeFilter {
  const mission = classifyFlightMission(job);
  if (mission === "ATTACK") return "attack";
  if (mission === "TRANSPORT" || mission === "TRANSFER" || mission === "STATION") {
    return "transport";
  }
  if (mission === "RECYCLE") return "recycle";
  return "other";
}

export function classifyFleetActionType(act: PlannedActionData): FleetFlightTypeFilter {
  const kind = String(act.kind || "").trim().toUpperCase();
  if (kind === "ATTACK") return "attack";
  if (kind === "TRANSPORT" || kind === "STATION") return "transport";
  if (kind === "RECYCLE") return "recycle";
  return "other";
}

export interface DashboardFleetQueueCardProps {
  scopeBadge?: string;
  fleetSlotUsage?: FleetSlotUsage | null;
  execJobs: QueueJobData[];
  plannedActions: PlannedActionData[];
  planets?: PlanetData[];
  customPlanetNames?: Record<string, string>;
  maxRows?: number;
  emptyText: string;
  nowEpochSec: number;
  onDispatch: (act: PlannedActionData, dryRun: boolean) => void;
  onUpdateQueue: (queueId: number, patch: Record<string, any>) => void;
  onCancelQueue: (queueId: number) => void;
  onPinQueue: (act: PlannedActionData, priority?: string) => void;
}

export const DashboardFleetQueueCard: React.FC<DashboardFleetQueueCardProps> = ({
  scopeBadge,
  fleetSlotUsage = null,
  execJobs,
  plannedActions,
  planets,
  customPlanetNames,
  maxRows,
  emptyText,
  nowEpochSec,
  onDispatch,
  onUpdateQueue,
  onCancelQueue,
  onPinQueue,
}) => {
  const [flightFilter, setFlightFilter] = useState<FleetFlightTypeFilter | null>(null);
  const [modalOpen, setModalOpen] = useState(false);

  useEffect(() => {
    if (!modalOpen) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setModalOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOpen]);

  const activeList = useMemo(() => (Array.isArray(execJobs) ? execJobs : []), [execJobs]);
  const planList = useMemo(
    () => (Array.isArray(plannedActions) ? plannedActions : []),
    [plannedActions]
  );

  const typeCounts = useMemo(() => {
    const counts: Record<FleetFlightTypeFilter, number> = {
      attack: 0,
      transport: 0,
      recycle: 0,
      other: 0,
    };
    for (const job of activeList) counts[classifyFleetJobType(job)] += 1;
    for (const act of planList) counts[classifyFleetActionType(act)] += 1;
    return counts;
  }, [activeList, planList]);

  const filteredExecJobs = useMemo(
    () =>
      flightFilter === null
        ? activeList
        : activeList.filter((job) => classifyFleetJobType(job) === flightFilter),
    [activeList, flightFilter]
  );

  const filteredPlanActions = useMemo(
    () =>
      flightFilter === null
        ? planList
        : planList.filter((act) => classifyFleetActionType(act) === flightFilter),
    [flightFilter, planList]
  );

  const totalFilteredCount = filteredExecJobs.length + filteredPlanActions.length;
  const displayedSlotUsed = fleetSlotUsage
    ? flightFilter === null
      ? fleetSlotUsage.used
      : filteredExecJobs.length
    : 0;
  const slotsFull = Boolean(
    fleetSlotUsage && fleetSlotUsage.total > 0 && displayedSlotUsed >= fleetSlotUsage.total
  );
  const slotsTitle = fleetSlotUsage
    ? `In-flight fleets: ${displayedSlotUsed} of ${fleetSlotUsage.total} slots${
        filteredPlanActions.length > 0 ? ` · ${filteredPlanActions.length} planned in queue` : ""
      }`
    : undefined;
  const planSort = useTableSort(filteredPlanActions, PLAN_ACTION_SORT_COLUMNS);
  const visibleInlineRows =
    maxRows != null && maxRows > 0
      ? planSort.sortedRows.slice(0, maxRows)
      : planSort.sortedRows;

  const planetNameMaps = useMemo(
    () => buildPlanetNameMaps(planets, customPlanetNames),
    [customPlanetNames, planets]
  );

  const execRowKeys = useMemo(() => {
    const counts = new Map<string, number>();
    return filteredExecJobs.map((job) => {
      const base = execJobBaseKey(job);
      const next = (counts.get(base) || 0) + 1;
      counts.set(base, next);
      return next === 1 ? base : `${base}-dup${next}`;
    });
  }, [filteredExecJobs]);

  const toggleFilter = (key: FleetFlightTypeFilter) => {
    setFlightFilter((prev) => (prev === key ? null : key));
  };

  const renderFilterBar = (prefix: string) => (
    <div
      className="dash-fleet-filter-bar"
      role="group"
      aria-label="Filter fleet queue by flight type"
    >
      {FLIGHT_FILTER_BUTTONS.map(({ key, label }) => {
        const isActive = flightFilter === key;
        return (
          <button
            key={`${prefix}-${key}`}
            type="button"
            className={`chip-btn dash-fleet-filter-btn tabular${isActive ? " active" : ""}`}
            data-fleet-type-filter={key}
            aria-pressed={isActive}
            onClick={() => toggleFilter(key)}
          >
            <span>{label}</span>
            <span className="dash-fleet-filter-count">{typeCounts[key]}</span>
          </button>
        );
      })}
    </div>
  );

  const renderQueueTable = (opts: {
    rows: PlannedActionData[];
    compact: boolean;
    withIds: boolean;
  }) => (
    <div className="table-wrap table-scroll">
      <table>
        <thead>
          <tr>
            <SortableTh
              label="Prio"
              sortKey="priority"
              activeKey={planSort.sortKey}
              direction={planSort.sortDirection}
              onSort={planSort.requestSort}
            />
            <SortableTh
              label="Action"
              sortKey="action"
              activeKey={planSort.sortKey}
              direction={planSort.sortDirection}
              onSort={planSort.requestSort}
            />
            <SortableTh
              label="Missing / Cost"
              sortKey="costMissing"
              activeKey={planSort.sortKey}
              direction={planSort.sortDirection}
              onSort={planSort.requestSort}
            />
            <SortableTh
              label="ETA"
              sortKey="totalEta"
              activeKey={planSort.sortKey}
              direction={planSort.sortDirection}
              onSort={planSort.requestSort}
              align="right"
            />
            <th className="col-right">Ops</th>
          </tr>
        </thead>
        <tbody
          id={opts.withIds ? "dash-exec-fleet-tbody" : undefined}
          className="dash-exec-tbody"
          hidden={filteredExecJobs.length === 0}
        >
          {filteredExecJobs.map((job, idx) => (
            <ActiveExecJobRow
              key={`${opts.withIds ? "inline" : "modal"}-${execRowKeys[idx]}`}
              job={job}
              compact={opts.compact}
              nowEpochSec={nowEpochSec}
              planetNameById={planetNameMaps.byId}
              planetNameByCoords={planetNameMaps.byCoords}
            />
          ))}
        </tbody>
        <tbody id={opts.withIds ? "dash-plan-fleet-tbody" : undefined}>
          {opts.rows.length > 0 ? (
            opts.rows.map((act, idx) => (
              <PlanActionRow
                key={`${opts.withIds ? "inline" : "modal"}-plan-${act.manual_queue_id ?? "auto"}-${act.kind}-${act.planet_id}-${act.target_id ?? act.target_name}-${idx}`}
                action={act}
                compact={opts.compact}
                nowEpochSec={nowEpochSec}
                planetNameById={planetNameMaps.byId}
                planetNameByCoords={planetNameMaps.byCoords}
                onDispatch={onDispatch}
                onUpdateQueue={onUpdateQueue}
                onCancelQueue={onCancelQueue}
                onPinQueue={onPinQueue}
              />
            ))
          ) : filteredExecJobs.length === 0 ? (
            <tr>
              <td colSpan={5} className="empty-cell">
                {flightFilter !== null
                  ? `No ${flightFilter} flights or actions queued.`
                  : emptyText}
              </td>
            </tr>
          ) : null}
        </tbody>
      </table>
    </div>
  );

  return (
    <article className="hud-window dash-queue-card" id="dash-queue-card-fleet">
      <div className="window-bar window-bar-wrap">
        <div className="window-title-group">
          <span className="module-code tabular">FLT</span>
          <h2>Fleet Queue</h2>
          {fleetSlotUsage ? (
            <span
              className={`module-meta tabular dash-fleet-slots${slotsFull ? " is-full" : ""}`}
              id="dash-fleet-slots-badge"
              title={slotsTitle}
            >
              {`${displayedSlotUsed}/${fleetSlotUsage.total} SLOTS`}
            </span>
          ) : (
            <span className="module-meta tabular dash-q-count" id="dash-fleet-slots-badge">
              {String(totalFilteredCount)}
            </span>
          )}
          {scopeBadge ? (
            <span className="module-meta tabular dash-q-scope">{scopeBadge}</span>
          ) : null}
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            id="btn-dash-fleet-expand"
            aria-haspopup="dialog"
            aria-expanded={modalOpen}
            title="Expand Fleet Queue into a full-screen modal"
            onClick={() => setModalOpen(true)}
          >
            Expand
          </button>
        </div>
      </div>

      {renderFilterBar("inline")}

      {renderQueueTable({ rows: visibleInlineRows, compact: true, withIds: true })}

      {modalOpen ? (
        <div
          className="notif-modal-backdrop dash-telemetry-modal-backdrop"
          id="dash-fleet-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="dash-fleet-modal-title"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) setModalOpen(false);
          }}
        >
          <div className="notif-modal-card dash-telemetry-modal-card">
            <div className="window-bar">
              <div className="window-title-group">
                <span className="module-code tabular">FLT</span>
                <h2 id="dash-fleet-modal-title">Fleet Queue</h2>
                {fleetSlotUsage ? (
                  <span
                    className={`module-meta tabular dash-fleet-slots${slotsFull ? " is-full" : ""}`}
                    title={slotsTitle}
                  >
                    {`${displayedSlotUsed}/${fleetSlotUsage.total} SLOTS`}
                  </span>
                ) : (
                  <span className="module-meta tabular dash-q-count">
                    {String(totalFilteredCount)}
                  </span>
                )}
                {scopeBadge ? (
                  <span className="module-meta tabular dash-q-scope">{scopeBadge}</span>
                ) : null}
              </div>
              <button
                type="button"
                className="btn btn-secondary btn-sm modal-close-btn"
                id="btn-dash-fleet-close"
                onClick={() => setModalOpen(false)}
              >
                Close
              </button>
            </div>
            {renderFilterBar("modal")}
            <div className="dash-fleet-modal-body">
              {renderQueueTable({ rows: planSort.sortedRows, compact: false, withIds: false })}
            </div>
          </div>
        </div>
      ) : null}
    </article>
  );
};
