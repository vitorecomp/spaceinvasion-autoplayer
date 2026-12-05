import React, { useMemo } from "react";
import { SortableTh } from "../../components/SortableTh";
import {
  durationToSeconds,
  useTableSort,
  type SortColumnMap,
} from "../../hooks/useTableSort";
import { clampPct, finiteNum, fmtInt } from "../../utils/formatters";
import {
  type AzLadderRow,
  type LongHorizonRow,
  fmtCompactPts,
  fmtSpeedup,
} from "./rankingHelpers";

function fmtSignedDeltaInt(val: number): string {
  const rounded = Math.round(val);
  const clean = rounded === 0 ? 0 : rounded;
  return `${clean >= 0 ? "+" : ""}${fmtInt(clean)}`;
}

export interface RankingForecastTablesProps {
  horizons: Array<Record<string, any>>;
  milestones: Array<Record<string, any>>;
  longHorizons?: LongHorizonRow[];
  azLadder?: AzLadderRow[];
}

export const RankingForecastTables: React.FC<RankingForecastTablesProps> = ({
  horizons,
  milestones,
  longHorizons = [],
  azLadder = [],
}) => {
  const horizonSortCols = useMemo<
    SortColumnMap<
      Record<string, any>,
      "horizon" | "steady" | "steadyAz" | "reinvested" | "reinvestedAz"
    >
  >(
    () => ({
      horizon: (row) => durationToSeconds(row.label) ?? (String(row.label || "").trim() || null),
      steady: {
        accessor: (row) => finiteNum(row.steady_points, null),
        defaultDirection: "desc",
      },
      steadyAz: (row) => String(row.steady_az || "").trim() || null,
      reinvested: {
        accessor: (row) => finiteNum(row.compound_points, null),
        defaultDirection: "desc",
      },
      reinvestedAz: (row) => String(row.compound_az || "").trim() || null,
    }),
    []
  );

  const longSortCols = useMemo<
    SortColumnMap<
      LongHorizonRow,
      "horizon" | "date" | "steady" | "compound" | "speed"
    >
  >(
    () => ({
      horizon: (row) => row.days,
      date: (row) => row.date_utc || null,
      steady: {
        accessor: (row) => row.steady_points,
        defaultDirection: "desc",
      },
      compound: {
        accessor: (row) => row.compound_points,
        defaultDirection: "desc",
      },
      speed: {
        accessor: (row) => row.compound_speedup,
        defaultDirection: "desc",
      },
    }),
    []
  );

  // Use rich full AZ ladder when available, otherwise normalize legacy milestones
  const effectiveMilestones = useMemo(() => {
    if (Array.isArray(azLadder) && azLadder.length > 0) {
      return azLadder.map((a) => ({
        label: a.label,
        target_points: a.target_points,
        missing_points: a.missing_points,
        progress_pct: a.progress_pct,
        steady_eta: a.steady_eta,
        steady_date: a.steady_date,
        compound_eta: a.compound_eta,
        compound_date: a.compound_date,
      }));
    }
    return milestones.map((m) => ({
      label: String(m.label || "—"),
      target_points: finiteNum(m.target_points, null),
      missing_points: finiteNum(m.missing_points, null),
      progress_pct: finiteNum(m.progress_pct, null),
      steady_eta: String(m.steady_eta || "—"),
      steady_date: m.steady_date != null ? String(m.steady_date) : null,
      compound_eta: String(m.compound_eta || "—"),
      compound_date: m.compound_date != null ? String(m.compound_date) : null,
    }));
  }, [azLadder, milestones]);

  const milestoneSortCols = useMemo<
    SortColumnMap<
      (typeof effectiveMilestones)[number],
      "milestone" | "remaining" | "steadyEta" | "compoundEta"
    >
  >(
    () => ({
      milestone: (m) => finiteNum(m.target_points, null) ?? (String(m.label || "").trim() || null),
      remaining: (m) => finiteNum(m.missing_points, null),
      steadyEta: (m) => durationToSeconds(m.steady_eta),
      compoundEta: (m) => durationToSeconds(m.compound_eta),
    }),
    []
  );

  const horizonSort = useTableSort(horizons, horizonSortCols);
  const longSort = useTableSort(longHorizons, longSortCols);
  const milestoneSort = useTableSort(effectiveMilestones, milestoneSortCols);

  const nextAz = effectiveMilestones.length > 0 ? effectiveMilestones[0] : null;
  const nextAzPct =
    nextAz && nextAz.progress_pct !== null ? clampPct(nextAz.progress_pct) : null;

  return (
    <div className="rnk-tab-stack">
      <div className="rnk-milestones-split">
        {/* Short-Term Horizons */}
        <div className="ranking-chart-card">
          <div className="card-subhead">
            <h3>Short-Term Pace Horizons (+1h to +7d)</h3>
            <span className="action-sub tabular">{`${horizons.length} intervals`}</span>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <SortableTh
                    label="Horizon"
                    sortKey="horizon"
                    activeKey={horizonSort.sortKey}
                    direction={horizonSort.sortDirection}
                    onSort={horizonSort.requestSort}
                  />
                  <SortableTh
                    label="Steady"
                    sortKey="steady"
                    activeKey={horizonSort.sortKey}
                    direction={horizonSort.sortDirection}
                    onSort={horizonSort.requestSort}
                    align="right"
                  />
                  <SortableTh
                    label="AZ"
                    sortKey="steadyAz"
                    activeKey={horizonSort.sortKey}
                    direction={horizonSort.sortDirection}
                    onSort={horizonSort.requestSort}
                    align="right"
                  />
                  <SortableTh
                    label="Reinvested"
                    sortKey="reinvested"
                    activeKey={horizonSort.sortKey}
                    direction={horizonSort.sortDirection}
                    onSort={horizonSort.requestSort}
                    align="right"
                  />
                  <SortableTh
                    label="AZ"
                    sortKey="reinvestedAz"
                    activeKey={horizonSort.sortKey}
                    direction={horizonSort.sortDirection}
                    onSort={horizonSort.requestSort}
                    align="right"
                  />
                </tr>
              </thead>
              <tbody id="rnk-horizons-tbody">
                {horizonSort.sortedRows.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="empty-cell">
                      Waiting for short-term ranking forecast...
                    </td>
                  </tr>
                ) : (
                  horizonSort.sortedRows.map((row, idx) => {
                    const sp = finiteNum(row.steady_points, null);
                    const sd = finiteNum(row.steady_delta, null);
                    const cp = finiteNum(row.compound_points, null);
                    const cd = finiteNum(row.compound_delta, null);
                    return (
                      <tr key={row.label || idx}>
                        <td>{String(row.label || "—")}</td>
                        <td className="col-right tabular">
                          {sp !== null && sd !== null
                            ? `${fmtInt(Math.round(sp))} (${fmtSignedDeltaInt(sd)})`
                            : "—"}
                        </td>
                        <td className="col-right tabular">{String(row.steady_az || "—")}</td>
                        <td className="col-right tabular">
                          {cp !== null && cd !== null
                            ? `${fmtInt(Math.round(cp))} (${fmtSignedDeltaInt(cd)})`
                            : "—"}
                        </td>
                        <td className="col-right tabular">{String(row.compound_az || "—")}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Long-Term Forecast Milestones (+2w to +42w to +1y) */}
        <div className="ranking-chart-card">
          <div className="card-subhead">
            <h3>Long-Term Horizon Milestones (+2w to +1y)</h3>
            <span className="action-sub tabular">{`${longHorizons.length} targets`}</span>
          </div>
          <div className="table-wrap">
            <table id="rnk-long-horizons-table">
              <thead>
                <tr>
                  <SortableTh
                    label="Horizon"
                    sortKey="horizon"
                    activeKey={longSort.sortKey}
                    direction={longSort.sortDirection}
                    onSort={longSort.requestSort}
                  />
                  <SortableTh
                    label="Date (UTC)"
                    sortKey="date"
                    activeKey={longSort.sortKey}
                    direction={longSort.sortDirection}
                    onSort={longSort.requestSort}
                  />
                  <SortableTh
                    label="Steady"
                    sortKey="steady"
                    activeKey={longSort.sortKey}
                    direction={longSort.sortDirection}
                    onSort={longSort.requestSort}
                    align="right"
                  />
                  <SortableTh
                    label="Compound (AZ)"
                    sortKey="compound"
                    activeKey={longSort.sortKey}
                    direction={longSort.sortDirection}
                    onSort={longSort.requestSort}
                    align="right"
                  />
                  <SortableTh
                    label="Speed"
                    sortKey="speed"
                    activeKey={longSort.sortKey}
                    direction={longSort.sortDirection}
                    onSort={longSort.requestSort}
                    align="right"
                  />
                </tr>
              </thead>
              <tbody id="rnk-long-horizons-tbody">
                {longSort.sortedRows.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="empty-cell">
                      Calculating long-term horizons...
                    </td>
                  </tr>
                ) : (
                  longSort.sortedRows.map((row) => (
                    <tr key={row.key}>
                      <td>{row.label}</td>
                      <td className="tabular">{row.date_utc}</td>
                      <td className="col-right tabular">
                        {`${fmtCompactPts(row.steady_points)} (${row.steady_az})`}
                      </td>
                      <td className="col-right tabular">
                        {`${fmtCompactPts(row.compound_points)} (${row.compound_az})`}
                      </td>
                      <td className="col-right tabular">{fmtSpeedup(row.compound_speedup)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Full Attack Zone Progression Ladder */}
      <div className="ranking-chart-card">
        <div className="card-subhead">
          <h3>Attack Zone Progression Ladder (Through AZ 20)</h3>
          {nextAz && nextAzPct !== null ? (
            <span className="action-sub tabular">
              {`Next: ${nextAz.label} (${nextAzPct.toFixed(1)}%)`}
            </span>
          ) : (
            <span className="action-sub tabular">{`${effectiveMilestones.length} upcoming`}</span>
          )}
        </div>

        {nextAz && nextAzPct !== null && (
          <div className="rnk-next-az-bar" id="rnk-next-az-progress">
            <div className="rnk-next-az-meta tabular">
              <span>{`Progress toward ${nextAz.label}`}</span>
              <span>
                {nextAz.missing_points !== null
                  ? `${fmtInt(Math.round(nextAz.missing_points))} pts remaining · ${nextAzPct.toFixed(1)}%`
                  : `${nextAzPct.toFixed(1)}%`}
              </span>
            </div>
            <div className="rnk-prog-track" role="progressbar" aria-valuenow={Math.round(nextAzPct)} aria-valuemin={0} aria-valuemax={100}>
              <div className="rnk-prog-fill" style={{ width: `${nextAzPct.toFixed(1)}%` }} />
            </div>
          </div>
        )}

        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <SortableTh
                  label="Milestone"
                  sortKey="milestone"
                  activeKey={milestoneSort.sortKey}
                  direction={milestoneSort.sortDirection}
                  onSort={milestoneSort.requestSort}
                />
                <SortableTh
                  label="Remaining"
                  sortKey="remaining"
                  activeKey={milestoneSort.sortKey}
                  direction={milestoneSort.sortDirection}
                  onSort={milestoneSort.requestSort}
                  align="right"
                />
                <SortableTh
                  label="Steady ETA"
                  sortKey="steadyEta"
                  activeKey={milestoneSort.sortKey}
                  direction={milestoneSort.sortDirection}
                  onSort={milestoneSort.requestSort}
                  align="right"
                />
                <SortableTh
                  label="Compound ETA"
                  sortKey="compoundEta"
                  activeKey={milestoneSort.sortKey}
                  direction={milestoneSort.sortDirection}
                  onSort={milestoneSort.requestSort}
                  align="right"
                />
              </tr>
            </thead>
            <tbody id="rnk-milestones-tbody">
              {milestoneSort.sortedRows.length === 0 ? (
                <tr>
                  <td colSpan={4} className="empty-cell">
                    Calculating milestones...
                  </td>
                </tr>
              ) : (
                milestoneSort.sortedRows.map((m, idx) => {
                  const tgtPts = finiteNum(m.target_points, null);
                  const missPts = finiteNum(m.missing_points, null);
                  const steadyDisplay = m.steady_date
                    ? `${m.steady_eta} (${m.steady_date})`
                    : m.steady_eta;
                  const compoundDisplay = m.compound_date
                    ? `${m.compound_eta} (${m.compound_date})`
                    : m.compound_eta;
                  return (
                    <tr key={m.label || idx}>
                      <td>{`${m.label} (${tgtPts !== null ? fmtInt(tgtPts) : "—"})`}</td>
                      <td className="col-right tabular">
                        {missPts !== null ? `+${fmtInt(Math.round(missPts))}` : "—"}
                      </td>
                      <td className="col-right tabular">{steadyDisplay}</td>
                      <td className="col-right tabular">{compoundDisplay}</td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
