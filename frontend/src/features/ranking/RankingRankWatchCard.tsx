import React, { useMemo } from "react";
import { SortableTh } from "../../components/SortableTh";
import { useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import { finiteNum, fmtInt } from "../../utils/formatters";

export interface RankingRankWatchCardProps {
  rankWatch: Record<string, any> | null | undefined;
}

function fmtSignedGain(val: number | null): string {
  if (val === null) return "—";
  const rounded = Math.round(val);
  const clean = rounded === 0 ? 0 : rounded;
  return `${clean >= 0 ? "+" : ""}${fmtInt(clean)}/d`;
}

export const RankingRankWatchCard: React.FC<RankingRankWatchCardProps> = ({
  rankWatch,
}) => {
  const targets: Array<Record<string, any>> = Array.isArray(rankWatch?.targets)
    ? rankWatch!.targets
    : [];
  const ourGain = finiteNum(rankWatch?.our_gain_per_day, null);
  const ourRank = finiteNum(rankWatch?.our_rank, null);
  const obsDays = Math.max(0, Math.round(finiteNum(rankWatch?.observed_days, 0)));

  const sortCols = useMemo<
    SortColumnMap<
      Record<string, any>,
      "rank" | "group" | "name" | "alliance" | "points" | "gain" | "passDate"
    >
  >(
    () => ({
      rank: (r) => finiteNum(r.rank, null),
      group: (r) => String(r.group || ""),
      name: (r) => String(r.name || ""),
      alliance: (r) => String(r.alliance || "") || null,
      points: {
        accessor: (r) => finiteNum(r.points, null),
        defaultDirection: "desc",
      },
      gain: {
        accessor: (r) => finiteNum(r.gain_per_day, null),
        defaultDirection: "desc",
      },
      passDate: (r) => {
        const d = finiteNum(r.days_to_pass, null);
        return d !== null ? d : String(r.pass_date || "") || null;
      },
    }),
    []
  );

  const sorted = useTableSort(targets, sortCols);
  const metaParts: string[] = [];
  if (ourRank !== null && ourRank > 0) metaParts.push(`#${fmtInt(ourRank)}`);
  if (ourGain !== null) metaParts.push(`Our pace ${fmtSignedGain(ourGain)}`);
  metaParts.push(`${obsDays} day${obsDays === 1 ? "" : "s"}`);

  return (
    <div className="ranking-chart-card">
      <div className="card-subhead">
        <h3>Rank Watch (Top 1 / 10 / 50 / 100 &amp; Ahead)</h3>
        <span className="tabular" id="rnk-watch-meta">
          {metaParts.join(" · ")}
        </span>
      </div>
      <div className="table-wrap table-scroll">
        <table id="rnk-watch-table">
          <thead>
            <tr>
              <SortableTh
                label="Rank"
                sortKey="rank"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
                align="right"
              />
              <SortableTh
                label="Scope"
                sortKey="group"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
              />
              <SortableTh
                label="Player"
                sortKey="name"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
              />
              <SortableTh
                label="Alliance"
                sortKey="alliance"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
              />
              <SortableTh
                label="Points"
                sortKey="points"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
                align="right"
              />
              <SortableTh
                label="Gain / day"
                sortKey="gain"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
                align="right"
              />
              <SortableTh
                label="Pass Date"
                sortKey="passDate"
                activeKey={sorted.sortKey}
                direction={sorted.sortDirection}
                onSort={sorted.requestSort}
                align="right"
              />
            </tr>
          </thead>
          <tbody id="rnk-watch-tbody">
            {sorted.sortedRows.length === 0 ? (
              <tr>
                <td colSpan={7} className="empty-cell">
                  Waiting for daily toplist snapshots (reads once per UTC day outside quiet hours, probation &amp; alerts)...
                </td>
              </tr>
            ) : (
              sorted.sortedRows.map((row) => {
                const rk = finiteNum(row.rank, null);
                const pts = finiteNum(row.points, null);
                const gain = finiteNum(row.gain_per_day, null);
                const scopeLabel =
                  row.group === "both"
                    ? "Top & Ahead"
                    : row.group === "benchmark"
                      ? "Benchmark"
                      : "Ahead";
                return (
                  <tr key={String(row.rank)}>
                    <td className="col-right tabular">
                      {rk !== null ? `#${fmtInt(rk)}` : "—"}
                    </td>
                    <td>{scopeLabel}</td>
                    <td>{String(row.name || "—")}</td>
                    <td>{String(row.alliance || "—")}</td>
                    <td className="col-right tabular">
                      {pts !== null ? fmtInt(Math.round(pts)) : "—"}
                    </td>
                    <td className="col-right tabular">{fmtSignedGain(gain)}</td>
                    <td className="col-right tabular">
                      {String(row.pass_date || "—")}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
