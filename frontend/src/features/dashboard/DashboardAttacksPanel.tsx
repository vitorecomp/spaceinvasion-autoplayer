import React, { useMemo, useState } from "react";
import { SortableTh } from "../../components/SortableTh";
import { coordsSortKey, useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import type {
  FleetAlertItem,
  HostileAttackHistoryItem,
  PlanetData,
} from "../../types/api";
import { fmtClockTime, fmtHms, fmtShortDateTime, formatNotifAge } from "../../utils/formatters";
import { DashboardAttacksModal } from "./DashboardAttacksModal";
import {
  attackStatusBadgeClass,
  attackStatusBadgeLabel,
  buildIncomingAttackEntries,
  formatAttackTargetLabel,
  type IncomingAttackEntry,
} from "./incomingAttacks";

export interface DashboardAttacksPanelProps {
  hasDashboard: boolean;
  planets: PlanetData[];
  fleetAlerts?: FleetAlertItem[] | null;
  hostileAttackHistory?: HostileAttackHistoryItem[] | null;
  effNowSec: number;
}

export const DashboardAttacksPanel: React.FC<DashboardAttacksPanelProps> = ({
  hasDashboard,
  planets,
  fleetAlerts = null,
  hostileAttackHistory = null,
  effNowSec,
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

  const sortCols = useMemo<
    SortColumnMap<IncomingAttackEntry, "status" | "attacker" | "target" | "ships" | "time">
  >(
    () => ({
      status: (e) => (e.status === "active" ? 0 : e.status === "impacted" ? 1 : 2),
      attacker: (e) => e.attacker,
      target: (e) => coordsSortKey(e.targetCoords),
      ships: (e) => e.shipsDetail,
      time: {
        accessor: (e) =>
          e.status === "active"
            ? (e.arrivalTs ?? 0)
            : Math.max(e.resolvedTs ?? 0, e.firstSeenTs ?? 0, e.arrivalTs ?? 0),
        defaultDirection: "desc",
      },
    }),
    []
  );

  const tableSort = useTableSort(activeIncomingAttacks, sortCols);

  const metaText = !hasDashboard
    ? "Waiting for snapshot..."
    : activeIncomingAttacks.length > 0
      ? `${activeIncomingAttacks.length} ACTIVE · ${incomingAttacks.length} RECORDED`
      : incomingAttacks.length > 0
        ? `NO ACTIVE · ${incomingAttacks.length} RECORDED`
        : "ALL CLEAR";

  return (
    <article className="hud-window dash-attacks-card" id="dash-attacks-card">
      <div className="window-bar window-bar-wrap">
        <div className="window-title-group">
          <span
            className={`module-code tabular${activeIncomingAttacks.length > 0 ? " is-alert" : ""}`}
          >
            ATK
          </span>
          <h2>Incoming Attacks</h2>
          <span className="module-meta tabular" id="dash-attacks-meta">
            {metaText}
          </span>
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className={`btn btn-secondary btn-sm dash-attacks-trigger${activeIncomingAttacks.length > 0 ? " is-alert" : ""}`}
            id="btn-dash-attacks-modal"
            aria-haspopup="dialog"
            aria-expanded={attacksModalOpen}
            title="Expand all incoming hostile attacks and attack history"
            onClick={() => setAttacksModalOpen(true)}
          >
            <span>Expand</span>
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
          <table id="dash-attacks-card-table">
            <thead>
              <tr>
                <SortableTh
                  label="Status"
                  sortKey="status"
                  activeKey={tableSort.sortKey}
                  direction={tableSort.sortDirection}
                  onSort={tableSort.requestSort}
                />
                <SortableTh
                  label="Attacker"
                  sortKey="attacker"
                  activeKey={tableSort.sortKey}
                  direction={tableSort.sortDirection}
                  onSort={tableSort.requestSort}
                />
                <SortableTh
                  label="Target"
                  sortKey="target"
                  activeKey={tableSort.sortKey}
                  direction={tableSort.sortDirection}
                  onSort={tableSort.requestSort}
                />
                <SortableTh
                  label="Ships"
                  sortKey="ships"
                  activeKey={tableSort.sortKey}
                  direction={tableSort.sortDirection}
                  onSort={tableSort.requestSort}
                />
                <SortableTh
                  label="ETA / Time"
                  sortKey="time"
                  activeKey={tableSort.sortKey}
                  direction={tableSort.sortDirection}
                  onSort={tableSort.requestSort}
                  align="right"
                />
              </tr>
            </thead>
            <tbody id="dash-attacks-card-tbody">
              {tableSort.sortedRows.length === 0 ? (
                <tr>
                  <td colSpan={5} className="empty-cell">
                    {hasDashboard
                      ? incomingAttacks.length > 0
                        ? `No active incoming attacks. Click Expand to view ${incomingAttacks.length} recorded.`
                        : "No active incoming attacks."
                      : "Waiting for snapshot..."}
                  </td>
                </tr>
              ) : (
                tableSort.sortedRows.map((entry) => {
                  const isActive = entry.status === "active";
                  const remSec =
                    isActive && entry.arrivalTs !== null
                      ? Math.max(0, Math.round(entry.arrivalTs - effNowSec))
                      : null;
                  const refTs = entry.resolvedTs ?? entry.firstSeenTs ?? entry.arrivalTs;
                  const timeTitle =
                    refTs !== null ? fmtShortDateTime(refTs) : undefined;

                  return (
                    <tr
                      key={entry.key}
                      className={isActive ? "is-under-attack" : undefined}
                      data-under-attack={isActive ? "true" : "false"}
                    >
                      <td className="tabular">
                        <span className={attackStatusBadgeClass(entry)}>
                          {attackStatusBadgeLabel(entry)}
                        </span>
                      </td>
                      <td>
                        <div className="dash-atk-cell-main">
                          <strong>{entry.attacker}</strong>
                          {entry.originCoords ? (
                            <span className="dash-atk-sub tabular">
                              {`[${entry.originCoords}]`}
                            </span>
                          ) : null}
                        </div>
                      </td>
                      <td className="tabular">{formatAttackTargetLabel(entry)}</td>
                      <td className="tabular">{entry.shipsDetail || "—"}</td>
                      <td className="col-right tabular" title={timeTitle}>
                        {isActive && remSec !== null && entry.arrivalTs !== null ? (
                          <span className="dash-atk-eta-live">
                            <span data-finish-ts={String(entry.arrivalTs)}>
                              {fmtHms(remSec)}
                            </span>
                            {` (${fmtClockTime(entry.arrivalTs, effNowSec)})`}
                          </span>
                        ) : isActive ? (
                          <span className="dash-atk-eta-live">Inbound</span>
                        ) : refTs !== null ? (
                          formatNotifAge(refTs, effNowSec)
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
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
