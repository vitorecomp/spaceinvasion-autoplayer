import React, { useMemo, useState } from "react";
import { SortableTh } from "../../components/SortableTh";
import { coordsSortKey, useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import type {
  FleetAlertItem,
  HostileAttackHistoryItem,
  PlanetData,
  QueueJobData,
} from "../../types/api";
import { finiteNum, fmtClockTime, fmtHms, formatNotifAge } from "../../utils/formatters";
import {
  cleanQueueJobTitle,
  dashboardQueueDomainForJob,
  execJobBaseKey,
  formatQueueJobCargo,
  isActiveBuildingJob,
} from "../operations/planActions";
import { DashboardAttacksModal } from "./DashboardAttacksModal";
import {
  buildIncomingAttackEntries,
  indexActiveIncomingAttacksByPlanet,
} from "./incomingAttacks";

export interface DashboardColonyPanelProps {
  hasDashboard: boolean;
  planets: PlanetData[];
  chosenId: number | undefined;
  constructingPlanetIds: ReadonlySet<number>;
  planetMetaText: string;
  b2Pct: number;
  furnaceToggles24h?: Record<string, number>;
  colonyCountTag: string;
  matrixAccountLine: string;
  activeQueues: QueueJobData[];
  fleetAlerts?: FleetAlertItem[] | null;
  hostileAttackHistory?: HostileAttackHistoryItem[] | null;
  effNowSec: number;
  onToggleBlastFurnaceRate: (pct: number) => void;
  onSelectColony: (planetId: number) => void;
}

export const DashboardColonyPanel: React.FC<DashboardColonyPanelProps> = ({
  hasDashboard,
  planets,
  chosenId,
  constructingPlanetIds,
  planetMetaText,
  b2Pct,
  furnaceToggles24h,
  colonyCountTag,
  matrixAccountLine,
  activeQueues,
  fleetAlerts = null,
  hostileAttackHistory = null,
  effNowSec,
  onToggleBlastFurnaceRate,
  onSelectColony,
}) => {
  const [attacksModalOpen, setAttacksModalOpen] = useState(false);

  const incomingAttacks = useMemo(
    () => buildIncomingAttackEntries(fleetAlerts, hostileAttackHistory, planets, effNowSec),
    [effNowSec, fleetAlerts, hostileAttackHistory, planets]
  );

  const activeIncomingAttacks = useMemo(
    () => incomingAttacks.filter((e) => e.status === "active"),
    [incomingAttacks]
  );

  const activeAttacksByPid = useMemo(
    () => indexActiveIncomingAttacksByPlanet(incomingAttacks, planets),
    [incomingAttacks, planets]
  );

  const latestRecordedAttack = incomingAttacks.length > 0 ? incomingAttacks[0] : null;

  const colonySortCols = useMemo<
    SortColumnMap<PlanetData, "coords" | "colony" | "state" | "fields">
  >(
    () => ({
      coords: (p) => coordsSortKey(p.coords),
      colony: (p) => String(p.name || "Colony"),
      state: (p) => {
        if (activeAttacksByPid.has(Number(p.planet_id))) return "ATTACK";
        if (constructingPlanetIds.has(Number(p.planet_id))) return "BUILDING";
        const isActive = p.planet_id === chosenId;
        const pigStor = finiteNum(p.storage?.pig_iron, 0);
        const pigAmt = finiteNum(p.resources?.pig_iron, 0);
        const spiStor = finiteNum(p.storage?.spice, 0);
        const spiAmt = finiteNum(p.resources?.spice, 0);
        const nearFull =
          (pigStor > 0 && pigAmt / pigStor >= 0.85) ||
          (spiStor > 0 && spiAmt / spiStor >= 0.85);
        return nearFull ? "NEAR-CAP" : isActive ? "ONLINE" : "IDLE";
      },
      fields: {
        accessor: (p) => {
          const fMax = finiteNum(p.fields_max, null);
          const fUsed = finiteNum(p.fields_used, null);
          if (fMax !== null) return fMax * 10_000 + (fUsed ?? 0);
          return fUsed;
        },
        defaultDirection: "desc",
      },
    }),
    [activeAttacksByPid, chosenId, constructingPlanetIds]
  );

  const colonySort = useTableSort(planets, colonySortCols);

  const liveStripQueues = activeQueues.filter(
    (q) =>
      dashboardQueueDomainForJob(q) !== "building" || isActiveBuildingJob(q, effNowSec)
  );

  return (
    <article className="hud-window">
      <div className="window-bar window-bar-wrap">
        <div className="window-title-group">
          <span className="module-code tabular">MAP</span>
          <h2>Empire Colonies &amp; Active Queues</h2>
          <span className="module-meta tabular" id="planet-meta">
            {planetMetaText}
          </span>
        </div>
        <div className="inline-actions">
          <span className="module-meta tabular" id="econ-bf-status">
            {b2Pct === 0 ? "B2: 0%" : `B2: ${b2Pct}%`}
          </span>
          {furnaceToggles24h !== undefined ? (
            <span
              className="module-meta tabular"
              id="b2-toggles-24h"
              title="Executed live Blast furnace toggles in the last 24h"
            >
              {`24h toggles: ${chosenId != null ? (furnaceToggles24h[String(chosenId)] ?? 0) : Object.values(furnaceToggles24h).reduce((a, b) => a + b, 0)}`}
            </span>
          ) : null}
          <button
            type="button"
            className={b2Pct === 0 ? "btn btn-primary btn-sm" : "btn btn-secondary btn-sm"}
            id="btn-dash-b2-toggle"
            data-target-pct={b2Pct === 0 ? "100" : "0"}
            onClick={() => onToggleBlastFurnaceRate(b2Pct === 0 ? 100 : 0)}
          >
            {b2Pct === 0 ? "Resume b2 (100%)" : "Pause b2 (0% +Pig)"}
          </button>
          <span className="module-meta tabular" id="colony-count-tag">
            {colonyCountTag}
          </span>
          <button
            type="button"
            className={`btn btn-secondary btn-sm dash-attacks-trigger${activeIncomingAttacks.length > 0 ? " is-alert" : ""}`}
            id="btn-dash-attacks-modal"
            aria-haspopup="dialog"
            aria-expanded={attacksModalOpen}
            title="View all incoming hostile attacks and attack history"
            onClick={() => setAttacksModalOpen(true)}
          >
            <span>Attacks</span>
            {activeIncomingAttacks.length > 0 ? (
              <span className="dash-attacks-trigger-count is-alert tabular">
                {`${activeIncomingAttacks.length} LIVE`}
              </span>
            ) : incomingAttacks.length > 0 ? (
              <span className="dash-attacks-trigger-count tabular">
                {incomingAttacks.length}
              </span>
            ) : null}
          </button>
        </div>
      </div>

      <div className="matrix-body">
        <div className="table-wrap table-scroll">
          <table>
            <thead>
              <tr>
                <SortableTh
                  label="Coords"
                  sortKey="coords"
                  activeKey={colonySort.sortKey}
                  direction={colonySort.sortDirection}
                  onSort={colonySort.requestSort}
                />
                <SortableTh
                  label="Colony"
                  sortKey="colony"
                  activeKey={colonySort.sortKey}
                  direction={colonySort.sortDirection}
                  onSort={colonySort.requestSort}
                />
                <SortableTh
                  label="State"
                  sortKey="state"
                  activeKey={colonySort.sortKey}
                  direction={colonySort.sortDirection}
                  onSort={colonySort.requestSort}
                />
                <SortableTh
                  label="Fields"
                  sortKey="fields"
                  activeKey={colonySort.sortKey}
                  direction={colonySort.sortDirection}
                  onSort={colonySort.requestSort}
                  align="right"
                />
              </tr>
            </thead>
            <tbody id="colony-tbody">
              {colonySort.sortedRows.length === 0 ? (
                <tr>
                  <td colSpan={4} className="empty-cell">
                    {hasDashboard ? "No colonies discovered." : "Waiting for snapshot..."}
                  </td>
                </tr>
              ) : (
                colonySort.sortedRows.map((p) => {
                  const isActive = p.planet_id === chosenId;
                  const isConstructing = constructingPlanetIds.has(Number(p.planet_id));
                  const planetAttacks = activeAttacksByPid.get(Number(p.planet_id)) ?? [];
                  const isUnderAttack = planetAttacks.length > 0;
                  const pigStor = finiteNum(p.storage?.pig_iron, 0);
                  const pigAmt = finiteNum(p.resources?.pig_iron, 0);
                  const spiStor = finiteNum(p.storage?.spice, 0);
                  const spiAmt = finiteNum(p.resources?.spice, 0);
                  const nearFull =
                    (pigStor > 0 && pigAmt / pigStor >= 0.85) ||
                    (spiStor > 0 && spiAmt / spiStor >= 0.85);
                  const statusWord = isUnderAttack
                    ? planetAttacks.length > 1
                      ? `ATTACK (${planetAttacks.length})`
                      : "ATTACK"
                    : isConstructing
                      ? "BUILDING"
                      : nearFull
                        ? "NEAR-CAP"
                        : isActive
                          ? "ONLINE"
                          : "IDLE";
                  const statusClass = isUnderAttack
                    ? "status-word is-warn"
                    : isConstructing
                      ? "status-word is-constructing"
                      : nearFull
                        ? "status-word is-warn"
                        : isActive
                          ? "status-word is-active-idle"
                          : "status-word is-idle";
                  const attackTitle = isUnderAttack
                    ? planetAttacks
                        .map((a) => {
                          const rem =
                            a.arrivalTs !== null
                              ? fmtHms(Math.max(0, Math.round(a.arrivalTs - effNowSec)))
                              : "inbound";
                          return `${a.attacker}${a.originCoords ? ` [${a.originCoords}]` : ""} (${rem})`;
                        })
                        .join(" · ")
                    : undefined;
                  const fUsed = finiteNum(p.fields_used, null);
                  const fMax = finiteNum(p.fields_max, null);

                  return (
                    <tr
                      key={p.planet_id}
                      className={`clickable-row${isActive ? " is-active" : ""}${isConstructing ? " is-constructing" : ""}${isUnderAttack ? " is-under-attack" : ""}`}
                      data-constructing={isConstructing ? "true" : "false"}
                      data-under-attack={isUnderAttack ? "true" : "false"}
                      onClick={() => onSelectColony(p.planet_id)}
                    >
                      <td className="tabular">{p.coords || "--"}</td>
                      <td>{p.name || "Colony"}</td>
                      <td>
                        <span className={statusClass} title={attackTitle}>
                          {statusWord}
                        </span>
                      </td>
                      <td className="col-right tabular">
                        {`${fUsed === null ? "—" : fUsed}/${fMax === null ? "—" : fMax}`}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div
          className={`queue-strip dash-incoming-strip${activeIncomingAttacks.length > 0 ? " is-alert" : ""}`}
          id="dash-incoming-attacks-strip"
        >
          <div className="queue-strip-head tabular">
            <span className={activeIncomingAttacks.length > 0 ? "dash-incoming-head-alert" : undefined}>
              {activeIncomingAttacks.length > 0
                ? `INCOMING ATTACKS (${activeIncomingAttacks.length} ACTIVE)`
                : "INCOMING ATTACKS"}
            </span>
            <button
              type="button"
              className="dash-incoming-link tabular"
              onClick={() => setAttacksModalOpen(true)}
            >
              {incomingAttacks.length > 0
                ? `View all (${incomingAttacks.length})`
                : "View history"}
            </button>
          </div>
          <div id="dash-incoming-attacks-summary" className="queue-summary tabular">
            {activeIncomingAttacks.length > 0 ? (
              activeIncomingAttacks.map((a, idx) => {
                const remSec =
                  a.arrivalTs !== null ? Math.max(0, Math.round(a.arrivalTs - effNowSec)) : null;
                return (
                  <React.Fragment key={`inc-${a.key}-${idx}`}>
                    {idx > 0 ? " · " : null}
                    <span>
                      {`[${a.mission}] ${a.attacker}${a.originCoords ? ` [${a.originCoords}]` : ""}${a.targetCoords ? ` → [${a.targetCoords}]` : ""}${a.shipsDetail ? ` (${a.shipsDetail})` : ""}`}
                      {remSec !== null && a.arrivalTs !== null
                        ? ` · ${fmtHms(remSec)} (${fmtClockTime(a.arrivalTs, effNowSec)})`
                        : ""}
                    </span>
                  </React.Fragment>
                );
              })
            ) : latestRecordedAttack ? (
              `No active incoming attacks · Last: ${latestRecordedAttack.attacker}${latestRecordedAttack.originCoords ? ` [${latestRecordedAttack.originCoords}]` : ""}${latestRecordedAttack.targetCoords ? ` → [${latestRecordedAttack.targetCoords}]` : ""} (${latestRecordedAttack.outcome || latestRecordedAttack.status}${latestRecordedAttack.firstSeenTs !== null ? `, ${formatNotifAge(latestRecordedAttack.firstSeenTs, effNowSec)}` : ""})`
            ) : (
              "No incoming hostile attacks recorded."
            )}
          </div>
        </div>

        <div className="queue-strip">
          <div className="queue-strip-head tabular">
            <span>ACTIVE QUEUES</span>
            <span id="matrix-account-line">{matrixAccountLine}</span>
          </div>
          <div id="active-queues-list" className="queue-summary tabular">
            {liveStripQueues.length === 0
              ? hasDashboard
                ? "No active construction or research jobs."
                : "No active construction jobs."
              : liveStripQueues.map((q, idx) => {
                  const catTag = `[${String(q.category || "JOB").toUpperCase()}]`;
                  const titleTxt = cleanQueueJobTitle(q);
                  const cargoInfo = formatQueueJobCargo(q);
                  const cargoSuffix =
                    cargoInfo && !cargoInfo.isEmpty
                      ? ` · ${cargoInfo.label}: ${cargoInfo.inline}`
                      : "";
                  const finTs = finiteNum(q.finish_ts, null);
                  return (
                    <React.Fragment key={`qstrip-${execJobBaseKey(q)}-${idx}`}>
                      {idx > 0 ? " · " : null}
                      <span>
                        {finTs !== null && finTs > 0 ? (
                          <>
                            {`${catTag} ${titleTxt}${cargoSuffix} (`}
                            <span data-finish-ts={String(finTs)}>
                              {fmtHms(Math.max(0, Math.round(finTs - effNowSec)))}
                            </span>
                            {` · ${fmtClockTime(finTs, effNowSec)})`}
                          </>
                        ) : q.remaining_text ? (
                          `${catTag} ${titleTxt}${cargoSuffix} (${q.remaining_text})`
                        ) : (
                          `${catTag} ${titleTxt}${cargoSuffix}`
                        )}
                      </span>
                    </React.Fragment>
                  );
                })}
          </div>
        </div>
      </div>

      {attacksModalOpen ? (
        <DashboardAttacksModal
          entries={incomingAttacks}
          effNowSec={effNowSec}
          onClose={() => setAttacksModalOpen(false)}
        />
      ) : null}
    </article>
  );
};
