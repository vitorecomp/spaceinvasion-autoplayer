import React from "react";
import { SortableTh } from "../../components/SortableTh";
import { TablePagination, type TablePaginationState } from "../../components/TablePagination";
import type { TableSortController } from "../../hooks/useTableSort";
import { fmtInt } from "../../utils/formatters";
import {
  type LedgerScopeFilter,
  type ProgressionBucket,
  formatDateSpan,
  fmtPtsFull,
  fmtSignedCompact,
  fmtSpeedup,
} from "./rankingHelpers";

export type LedgerSortKey =
  | "period"
  | "dates"
  | "primary"
  | "steady"
  | "gain"
  | "pace"
  | "az"
  | "speed"
  | "rank";

export interface RankingProgressionLedgerProps {
  visibleCount: number;
  pastCount: number;
  futureCount: number;
  scopeFilter: LedgerScopeFilter;
  onScopeChange: (scope: LedgerScopeFilter) => void;
  selectedKey: string | null;
  onSelectRow: (key: string) => void;
  ledgerSort: TableSortController<ProgressionBucket, LedgerSortKey>;
  pagination: TablePaginationState<ProgressionBucket>;
}

export const RankingProgressionLedger: React.FC<RankingProgressionLedgerProps> = ({
  visibleCount,
  pastCount,
  futureCount,
  scopeFilter,
  onScopeChange,
  selectedKey,
  onSelectRow,
  ledgerSort,
  pagination,
}) => {
  return (
    <div className="ranking-chart-card rnk-ledger-card">
      <div className="card-subhead rnk-ledger-head">
        <h3>Period-by-Period Progression Ledger</h3>
        <div className="filter-chips" role="group" aria-label="Ledger period scope">
          <button
            type="button"
            id="btn-rnk-scope-all"
            className={`chip-btn${scopeFilter === "all" ? " active" : ""}`}
            onClick={() => onScopeChange("all")}
          >
            {`All (${visibleCount})`}
          </button>
          <button
            type="button"
            id="btn-rnk-scope-past"
            className={`chip-btn${scopeFilter === "past" ? " active" : ""}`}
            onClick={() => onScopeChange("past")}
          >
            {`Past Actuals (${pastCount})`}
          </button>
          <button
            type="button"
            id="btn-rnk-scope-future"
            className={`chip-btn${scopeFilter === "future" ? " active" : ""}`}
            onClick={() => onScopeChange("future")}
          >
            {`Future Forecast (${futureCount})`}
          </button>
        </div>
      </div>

      <div className="table-wrap">
        <table id="rnk-progression-table">
          <thead>
            <tr>
              <SortableTh
                label="Period"
                sortKey="period"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
              />
              <SortableTh
                label="Dates"
                sortKey="dates"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
              />
              <SortableTh
                label="Actual / Compound"
                sortKey="primary"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Steady"
                sortKey="steady"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Period Gain"
                sortKey="gain"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Pace / Day"
                sortKey="pace"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="AZ"
                sortKey="az"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Speed"
                sortKey="speed"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Rank"
                sortKey="rank"
                activeKey={ledgerSort.sortKey}
                direction={ledgerSort.sortDirection}
                onSort={ledgerSort.requestSort}
                align="right"
              />
            </tr>
          </thead>
          <tbody id="rnk-progression-tbody">
            {pagination.pagedRows.length === 0 ? (
              <tr>
                <td colSpan={9} className="empty-cell">
                  No progression periods match this filter.
                </td>
              </tr>
            ) : (
              pagination.pagedRows.map((row) => {
                const isSel = selectedKey === row.key;
                const rowPrimary =
                  row.kind === "past" ? row.actual_points : (row.compound_points ?? row.actual_points);
                const rowGain =
                  row.kind === "past" ? row.actual_delta : (row.compound_delta ?? row.actual_delta);
                const rowRank = row.kind === "future" ? row.est_rank : row.actual_rank;
                return (
                  <tr
                    key={row.key}
                    data-bucket-key={row.key}
                    className={`rnk-ledger-row${isSel ? " rnk-row-selected" : ""}${
                      row.kind === "current" ? " rnk-row-current" : ""
                    }`}
                    onClick={() => onSelectRow(row.key)}
                  >
                    <td className="tabular">
                      <span className="rnk-period-cell">
                        <span>{row.label}</span>
                        {row.kind === "current" && (
                          <span className="ev-badge is-cyan tabular">NOW</span>
                        )}
                      </span>
                    </td>
                    <td className="tabular">{formatDateSpan(row)}</td>
                    <td className="col-right tabular">{fmtPtsFull(rowPrimary)}</td>
                    <td className="col-right tabular">{fmtPtsFull(row.steady_points)}</td>
                    <td className="col-right tabular">{fmtSignedCompact(rowGain)}</td>
                    <td className="col-right tabular">
                      {row.pts_per_day !== null ? `${fmtSignedCompact(row.pts_per_day)}/d` : "—"}
                    </td>
                    <td className="col-right tabular">{row.az_label || "—"}</td>
                    <td className="col-right tabular">{fmtSpeedup(row.speedup_factor)}</td>
                    <td className="col-right tabular">
                      {rowRank !== null ? `#${fmtInt(Math.round(rowRank))}` : "—"}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      <TablePagination
        idPrefix="rnk-progression"
        totalItems={pagination.totalItems}
        page={pagination.page}
        pageSize={pagination.pageSize}
        itemLabel="periods"
        onPageChange={pagination.setPage}
        onPageSizeChange={pagination.setPageSize}
      />
    </div>
  );
};

export default RankingProgressionLedger;
