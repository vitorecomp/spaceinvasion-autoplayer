import React, { useEffect, useMemo, useState } from "react";
import { SortableTh } from "../../components/SortableTh";
import { coordsSortKey, useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import { fmtClockTime, fmtHms, fmtInt, fmtShortDateTime, formatNotifAge } from "../../utils/formatters";
import type { IncomingAttackEntry } from "./incomingAttacks";

type AttackFilterKey = "all" | "active" | "recalled" | "other";

export interface DashboardAttacksModalProps {
  entries: IncomingAttackEntry[];
  effNowSec: number;
  onClose: () => void;
}

function statusBadgeLabel(entry: IncomingAttackEntry): string {
  if (entry.status === "active") return "ACTIVE";
  if (entry.status === "recalled") return "RECALLED";
  if (entry.status === "impacted") return "IMPACTED";
  if (entry.status === "expired") return "EXPIRED";
  if (entry.status === "detected") return "DETECTED";
  return (entry.outcome || "RESOLVED").toUpperCase();
}

function statusBadgeClass(entry: IncomingAttackEntry): string {
  if (entry.status === "active") return "dash-atk-status is-active";
  if (entry.status === "impacted") return "dash-atk-status is-impacted";
  if (entry.status === "recalled") return "dash-atk-status is-recalled";
  return "dash-atk-status";
}

function formatTargetLabel(entry: IncomingAttackEntry): string {
  if (entry.targetCoords && entry.targetName) {
    return `[${entry.targetCoords}] ${entry.targetName}`;
  }
  if (entry.targetCoords) return `[${entry.targetCoords}]`;
  if (entry.targetName) return entry.targetName;
  return "—";
}

export const DashboardAttacksModal: React.FC<DashboardAttacksModalProps> = ({
  entries,
  effNowSec,
  onClose,
}) => {
  const [filter, setFilter] = useState<AttackFilterKey>("all");
  const [searchText, setSearchText] = useState("");

  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const activeEntries = useMemo(
    () => entries.filter((e) => e.status === "active"),
    [entries]
  );

  const kpis = useMemo(() => {
    const cutoff24h = effNowSec - 86_400;
    let last24h = 0;
    const byAttacker = new Map<string, number>();
    for (const e of entries) {
      const refTs = Math.max(e.firstSeenTs ?? 0, e.resolvedTs ?? 0, e.arrivalTs ?? 0);
      if (e.status === "active" || refTs >= cutoff24h) last24h += 1;
      const atk = e.attacker || "Unknown attacker";
      byAttacker.set(atk, (byAttacker.get(atk) ?? 0) + 1);
    }
    let topAttacker = "—";
    let topCount = 0;
    for (const [name, cnt] of byAttacker.entries()) {
      if (cnt > topCount) {
        topAttacker = name;
        topCount = cnt;
      }
    }
    return {
      activeCount: activeEntries.length,
      last24h,
      total: entries.length,
      uniqueAttackers: byAttacker.size,
      topAttackerLabel: topCount > 0 ? `${topAttacker} (${topCount})` : "None recorded",
    };
  }, [activeEntries.length, effNowSec, entries]);

  const filteredEntries = useMemo(() => {
    const needle = searchText.trim().toLowerCase();
    return entries.filter((e) => {
      if (filter === "active" && e.status !== "active") return false;
      if (filter === "recalled" && e.status !== "recalled") return false;
      if (filter === "other" && (e.status === "active" || e.status === "recalled")) return false;
      if (!needle) return true;
      const hay = [
        e.attacker,
        e.originCoords,
        e.targetCoords,
        e.targetName,
        e.shipsDetail,
        e.status,
        e.outcome,
        e.mission,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [entries, filter, searchText]);

  const sortCols = useMemo<
    SortColumnMap<
      IncomingAttackEntry,
      "status" | "detected" | "attacker" | "origin" | "target" | "ships" | "arrival" | "resolved"
    >
  >(
    () => ({
      status: (e) => (e.status === "active" ? 0 : e.status === "impacted" ? 1 : 2),
      detected: {
        accessor: (e) => e.firstSeenTs ?? e.resolvedTs ?? e.arrivalTs ?? 0,
        defaultDirection: "desc",
      },
      attacker: (e) => e.attacker,
      origin: (e) => coordsSortKey(e.originCoords),
      target: (e) => coordsSortKey(e.targetCoords),
      ships: (e) => e.shipsDetail,
      arrival: {
        accessor: (e) => e.arrivalTs ?? 0,
        defaultDirection: "desc",
      },
      resolved: {
        accessor: (e) => e.resolvedTs ?? 0,
        defaultDirection: "desc",
      },
    }),
    []
  );

  const tableSort = useTableSort(filteredEntries, sortCols);

  return (
    <div
      className="notif-modal-backdrop dash-telemetry-modal-backdrop"
      id="dash-attacks-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="dash-attacks-modal-title"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="notif-modal-card dash-telemetry-modal-card">
        <div className="window-bar">
          <div className="window-title-group">
            <span className="module-code tabular">DEF</span>
            <h2 id="dash-attacks-modal-title">Incoming Hostile Attacks &amp; History</h2>
          </div>
          <div className="dash-telemetry-bar-actions">
            <span className="module-meta tabular">
              {kpis.activeCount > 0
                ? `${kpis.activeCount} ACTIVE INBOUND · ${fmtInt(kpis.total)} RECORDED`
                : `${fmtInt(kpis.total)} RECORDED`}
            </span>
            <button
              type="button"
              className="btn btn-secondary btn-sm modal-close-btn"
              id="btn-dash-attacks-close"
              onClick={onClose}
            >
              Close
            </button>
          </div>
        </div>

        <div className="dash-telemetry-modal-body">
          <div className="dash-attacks-kpi-grid">
            <div className={`dash-attacks-kpi-card${kpis.activeCount > 0 ? " is-alert" : ""}`}>
              <span className="kpi-label tabular">Active Inbound</span>
              <strong className="kpi-value tabular" id="dash-attacks-kpi-active">
                {fmtInt(kpis.activeCount)}
              </strong>
              <span className="kpi-sub tabular">
                {kpis.activeCount > 0 ? "Hostile fleet(s) currently approaching" : "No live incoming attacks"}
              </span>
            </div>
            <div className="dash-attacks-kpi-card">
              <span className="kpi-label tabular">Last 24h</span>
              <strong className="kpi-value tabular" id="dash-attacks-kpi-24h">
                {fmtInt(kpis.last24h)}
              </strong>
              <span className="kpi-sub tabular">Incoming hostile detections</span>
            </div>
            <div className="dash-attacks-kpi-card">
              <span className="kpi-label tabular">Total Recorded</span>
              <strong className="kpi-value tabular" id="dash-attacks-kpi-total">
                {fmtInt(kpis.total)}
              </strong>
              <span className="kpi-sub tabular">Deduplicated hostile attack alerts</span>
            </div>
            <div className="dash-attacks-kpi-card">
              <span className="kpi-label tabular">Unique Attackers</span>
              <strong className="kpi-value tabular" id="dash-attacks-kpi-attackers">
                {fmtInt(kpis.uniqueAttackers)}
              </strong>
              <span className="kpi-sub tabular">{`Most frequent: ${kpis.topAttackerLabel}`}</span>
            </div>
          </div>

          {activeEntries.length > 0 ? (
            <section
              className="dash-telemetry-modal-section dash-attacks-active-section"
              aria-label="Active incoming hostile attacks"
            >
              <div className="dash-telemetry-section-head is-alert tabular">
                <span>{`ACTIVE INCOMING HOSTILE ATTACKS (${activeEntries.length})`}</span>
                <span>LIVE COUNTDOWN</span>
              </div>
              <div className="dash-attacks-active-list">
                {activeEntries.map((entry) => {
                  const remSec =
                    entry.arrivalTs !== null
                      ? Math.max(0, Math.round(entry.arrivalTs - effNowSec))
                      : null;
                  return (
                    <div
                      key={`active-${entry.key}`}
                      className="dash-attacks-active-row tabular"
                    >
                      <span className="dash-atk-status is-active">{entry.mission}</span>
                      <span className="dash-attacks-active-main">
                        <strong>{entry.attacker}</strong>
                        {entry.originCoords ? ` [${entry.originCoords}]` : ""}
                        {" → "}
                        <span>{formatTargetLabel(entry)}</span>
                        {entry.shipsDetail ? ` · ${entry.shipsDetail}` : ""}
                      </span>
                      <span className="dash-attacks-active-eta">
                        {remSec !== null && entry.arrivalTs !== null
                          ? `${fmtHms(remSec)} (${fmtClockTime(entry.arrivalTs, effNowSec)})`
                          : "Inbound"}
                      </span>
                    </div>
                  );
                })}
              </div>
            </section>
          ) : null}

          <section
            className="dash-telemetry-modal-section dash-attacks-table-section"
            aria-label="All incoming hostile attacks"
          >
            <div className="dash-attacks-toolbar">
              <div className="tab-group" role="tablist" aria-label="Filter incoming attacks">
                {(
                  [
                    ["all", `All (${entries.length})`],
                    ["active", `Active (${activeEntries.length})`],
                    [
                      "recalled",
                      `Recalled (${entries.filter((e) => e.status === "recalled").length})`,
                    ],
                    [
                      "other",
                      `Impacted / Other (${entries.filter((e) => e.status !== "active" && e.status !== "recalled").length})`,
                    ],
                  ] as const
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    className={`tab-btn${filter === key ? " active" : ""}`}
                    data-attack-filter={key}
                    onClick={() => setFilter(key)}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <input
                type="search"
                id="dash-attacks-search"
                className="dash-attacks-search"
                placeholder="Filter by attacker, coords, colony, ships..."
                aria-label="Filter incoming attacks"
                value={searchText}
                onChange={(ev) => setSearchText(ev.target.value)}
              />
            </div>

            <div className="table-wrap table-scroll dash-attacks-table-scroll">
              <table id="dash-attacks-table">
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
                      label="Detected"
                      sortKey="detected"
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
                      label="Origin"
                      sortKey="origin"
                      activeKey={tableSort.sortKey}
                      direction={tableSort.sortDirection}
                      onSort={tableSort.requestSort}
                    />
                    <SortableTh
                      label="Target Colony"
                      sortKey="target"
                      activeKey={tableSort.sortKey}
                      direction={tableSort.sortDirection}
                      onSort={tableSort.requestSort}
                    />
                    <SortableTh
                      label="Fleet / Ships"
                      sortKey="ships"
                      activeKey={tableSort.sortKey}
                      direction={tableSort.sortDirection}
                      onSort={tableSort.requestSort}
                    />
                    <SortableTh
                      label="Arrival / ETA"
                      sortKey="arrival"
                      activeKey={tableSort.sortKey}
                      direction={tableSort.sortDirection}
                      onSort={tableSort.requestSort}
                      align="right"
                    />
                    <SortableTh
                      label="Resolved"
                      sortKey="resolved"
                      activeKey={tableSort.sortKey}
                      direction={tableSort.sortDirection}
                      onSort={tableSort.requestSort}
                      align="right"
                    />
                  </tr>
                </thead>
                <tbody id="dash-attacks-tbody">
                  {tableSort.sortedRows.length === 0 ? (
                    <tr>
                      <td colSpan={8} className="empty-cell">
                        {entries.length === 0
                          ? "No incoming hostile attacks recorded."
                          : "No incoming hostile attacks match the current filter."}
                      </td>
                    </tr>
                  ) : (
                    tableSort.sortedRows.map((entry) => {
                      const remSec =
                        entry.status === "active" && entry.arrivalTs !== null
                          ? Math.max(0, Math.round(entry.arrivalTs - effNowSec))
                          : null;
                      return (
                        <tr
                          key={entry.key}
                          className={entry.status === "active" ? "is-under-attack" : undefined}
                        >
                          <td className="tabular">
                            <span className={statusBadgeClass(entry)}>
                              {statusBadgeLabel(entry)}
                            </span>
                          </td>
                          <td className="tabular">
                            {entry.firstSeenTs !== null
                              ? `${fmtShortDateTime(entry.firstSeenTs)} · ${formatNotifAge(entry.firstSeenTs, effNowSec)}`
                              : "—"}
                          </td>
                          <td>
                            <strong>{entry.attacker}</strong>
                          </td>
                          <td className="tabular">
                            {entry.originCoords ? `[${entry.originCoords}]` : "—"}
                          </td>
                          <td className="tabular">{formatTargetLabel(entry)}</td>
                          <td className="tabular">{entry.shipsDetail || "—"}</td>
                          <td className="col-right tabular">
                            {entry.status === "active" && remSec !== null && entry.arrivalTs !== null
                              ? `${fmtHms(remSec)} (${fmtClockTime(entry.arrivalTs, effNowSec)})`
                              : entry.arrivalTs !== null
                                ? fmtShortDateTime(entry.arrivalTs)
                                : "—"}
                          </td>
                          <td className="col-right tabular">
                            {entry.status === "active"
                              ? "Inbound"
                              : entry.resolvedTs !== null
                                ? fmtShortDateTime(entry.resolvedTs)
                                : "—"}
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
};
