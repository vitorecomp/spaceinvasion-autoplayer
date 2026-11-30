import React from "react";
import type {
  BuildingResourceRequestItem,
  PlanetData,
  PlannedActionData,
  QueueJobData,
} from "../../types/api";
import { finiteNum } from "../../utils/formatters";
import { DashboardFleetQueueCard } from "./DashboardFleetQueueCard";
import { DashboardQueueCard } from "./DashboardQueueCard";
import { DashboardResourceRequestsCard } from "./DashboardResourceRequestsCard";
import type { FleetSlotUsage } from "./dashboardDerivations";

export interface DashboardQueuesSectionProps {
  hasDashboard: boolean;
  pinnedCount: number;
  planets: PlanetData[];
  constructingPlanetIds: ReadonlySet<number>;
  activeDashScope: string;
  scopedDashPlanet: PlanetData | null;
  planetQueueStats: ReadonlyMap<number, { total: number; ready: number }>;
  customPlanetNames?: Record<string, string>;
  dashQueueMaxRows: number | undefined;
  effNowSec: number;
  scopedExecBuildingJobs: QueueJobData[];
  buildingActions: PlannedActionData[];
  scopedBuildingResourceRequests: BuildingResourceRequestItem[];
  scopedExecFleetJobs: QueueJobData[];
  fleetActions: PlannedActionData[];
  fleetSlotUsage?: FleetSlotUsage | null;
  onSelectAllScope: () => void;
  onSelectPlanetScope: (planetId: number) => void;
  onOpenComposerWithKind: (kind: string) => void;
  onGotoFleetControl: () => void;
  onDispatch: (action: PlannedActionData, dryRun: boolean) => void;
  onUpdateQueue: (queueId: number, patch: Record<string, any>) => void;
  onCancelQueue: (queueId: number) => void;
  onPinQueue: (act: PlannedActionData, priority?: string) => void;
}

export const DashboardQueuesSection: React.FC<DashboardQueuesSectionProps> = ({
  hasDashboard,
  pinnedCount,
  planets,
  constructingPlanetIds,
  activeDashScope,
  scopedDashPlanet,
  planetQueueStats,
  customPlanetNames,
  dashQueueMaxRows,
  effNowSec,
  scopedExecBuildingJobs,
  buildingActions,
  scopedBuildingResourceRequests,
  scopedExecFleetJobs,
  fleetActions,
  fleetSlotUsage = null,
  onSelectAllScope,
  onSelectPlanetScope,
  onOpenComposerWithKind,
  onGotoFleetControl,
  onDispatch,
  onUpdateQueue,
  onCancelQueue,
  onPinQueue,
}) => {
  const planetScopeBadge =
    planets.length > 1
      ? scopedDashPlanet
        ? scopedDashPlanet.name && scopedDashPlanet.name.toLowerCase() !== "colony"
          ? `${scopedDashPlanet.name} [${scopedDashPlanet.coords || ""}]`
          : scopedDashPlanet.coords || scopedDashPlanet.name
        : `ALL · ${planets.length} PLANETS`
      : undefined;

  const showToolbar = pinnedCount > 0 || planets.length > 1;

  return (
    <>
      {showToolbar ? (
        <div className="dash-queues-toolbar" aria-label="Planned queues overview and planet scope">
          {pinnedCount > 0 ? (
            <div className="dash-queues-toolbar-meta">
              <span className="module-meta tabular" id="dash-pinned-count-badge">
                {`${pinnedCount} PINNED`}
              </span>
            </div>
          ) : null}
          {planets.length > 1 ? (
            <div
              className="filter-chips dash-planet-scope-chips"
              role="group"
              aria-label="Filter building, fleet, and resource request queues by planet"
            >
              <button
                type="button"
                className={`chip-btn planet-scope-chip tabular${activeDashScope === "all" ? " active" : ""}`}
                data-dash-planet-scope="all"
                title={`Show all ${planets.length} colonies (${constructingPlanetIds.size} currently constructing)`}
                onClick={onSelectAllScope}
              >
                <span className="planet-chip-top">All Planets</span>
                <span className="planet-chip-sub">
                  {`${planets.length} colonies · ${constructingPlanetIds.size} bldg`}
                </span>
              </button>
              {planets.map((p) => {
                const pidKey = String(p.planet_id);
                const stats = planetQueueStats.get(p.planet_id) || { total: 0, ready: 0 };
                const isConstructing = constructingPlanetIds.has(Number(p.planet_id));
                const planetLabel = p.name || "Colony";
                const fUsed = finiteNum(p.fields_used, null);
                const fMax = finiteNum(p.fields_max, null);
                const fieldsLabel =
                  fUsed !== null || fMax !== null
                    ? `${fUsed === null ? "—" : Math.trunc(fUsed)}/${fMax === null ? "—" : Math.trunc(fMax)}`
                    : null;
                return (
                  <button
                    key={pidKey}
                    type="button"
                    className={`chip-btn planet-scope-chip tabular${activeDashScope === pidKey ? " active" : ""}${isConstructing ? " is-constructing" : ""}`}
                    data-dash-planet-scope={pidKey}
                    data-constructing={isConstructing ? "true" : "false"}
                    title={`${planetLabel} [${p.coords}]${fieldsLabel ? ` (${fieldsLabel} fields)` : ""} — ${isConstructing ? "Building in progress" : "Builder idle"} · ${stats.ready} ready / ${stats.total} queued`}
                    onClick={() => onSelectPlanetScope(p.planet_id)}
                  >
                    <span className="planet-chip-top">
                      <span>{p.coords || planetLabel}</span>
                      {fieldsLabel ? (
                        <span className="planet-chip-fields">{fieldsLabel}</span>
                      ) : null}
                    </span>
                    <span className="planet-chip-sub">
                      {isConstructing
                        ? `${planetLabel} · Building`
                        : `${planetLabel} (${stats.total})`}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* Lower Row: 3 Side-by-Side Cards (Building Queue, Fleet Queue, Resource Requests) */}
      <div className="dash-lower-grid">
        <DashboardQueueCard
          cardId="dash-queue-card-building"
          moduleCode="NXQ"
          title="Building Queue"
          scopeBadge={planetScopeBadge}
          countId="dash-bld-q-count"
          execTbodyId="dash-exec-building-tbody"
          planTbodyId="dash-plan-tbody"
          execJobs={scopedExecBuildingJobs}
          plannedActions={buildingActions}
          planets={planets}
          customPlanetNames={customPlanetNames}
          maxRows={dashQueueMaxRows}
          emptyText={
            hasDashboard
              ? scopedDashPlanet
                ? `No queued building actions on ${scopedDashPlanet.name || scopedDashPlanet.coords}.`
                : "No queued building actions."
              : "Run Sync to populate building actions..."
          }
          nowEpochSec={effNowSec}
          onDispatch={onDispatch}
          onUpdateQueue={onUpdateQueue}
          onCancelQueue={onCancelQueue}
          onPinQueue={onPinQueue}
        />

        <DashboardFleetQueueCard
          scopeBadge={
            planets.length > 1
              ? scopedDashPlanet
                ? scopedDashPlanet.name && scopedDashPlanet.name.toLowerCase() !== "colony"
                  ? `${scopedDashPlanet.name} [${scopedDashPlanet.coords || ""}]`
                  : scopedDashPlanet.coords || scopedDashPlanet.name
                : "PER-PLANET"
              : undefined
          }
          execJobs={scopedExecFleetJobs}
          plannedActions={fleetActions}
          fleetSlotUsage={fleetSlotUsage}
          planets={planets}
          customPlanetNames={customPlanetNames}
          maxRows={dashQueueMaxRows}
          emptyText={
            scopedDashPlanet
              ? `No queued fleet or ship actions on ${scopedDashPlanet.name || scopedDashPlanet.coords}.`
              : "No queued fleet or ship actions."
          }
          nowEpochSec={effNowSec}
          onDispatch={onDispatch}
          onUpdateQueue={onUpdateQueue}
          onCancelQueue={onCancelQueue}
          onPinQueue={onPinQueue}
        />

        <DashboardResourceRequestsCard
          scopeBadge={planetScopeBadge}
          resourceRequests={scopedBuildingResourceRequests}
          planets={planets}
          customPlanetNames={customPlanetNames}
          emptyText={
            scopedDashPlanet
              ? `No active resource requests for ${scopedDashPlanet.name || scopedDashPlanet.coords}.`
              : "No active resource requests."
          }
          nowEpochSec={effNowSec}
          onAddTransportClick={() => onOpenComposerWithKind("TRANSPORT")}
          onGotoFleetControl={onGotoFleetControl}
        />
      </div>
    </>
  );
};
