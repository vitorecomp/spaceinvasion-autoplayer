import React, { useMemo } from "react";
import { SortableTh } from "../../components/SortableTh";
import { useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import { finiteNum, fmtInt } from "../../utils/formatters";

export interface ShipLogByHullPaneProps {
  byShipRows: Array<Record<string, any>>;
  searchQuery: string;
  hidden: boolean;
}

export const ShipLogByHullPane: React.FC<ShipLogByHullPaneProps> = ({
  byShipRows,
  searchQuery,
  hidden,
}) => {
  const filteredRows = useMemo(() => {
    const needle = searchQuery.trim().toLowerCase();
    if (!needle) return byShipRows;
    return byShipRows.filter((row) => {
      const hay = `${row.ship_key || ""} ${row.name || ""} ${row.slug || ""}`.toLowerCase();
      return hay.includes(needle);
    });
  }, [byShipRows, searchQuery]);

  const sortCols = useMemo<
    SortColumnMap<
      Record<string, any>,
      | "code"
      | "name"
      | "owned"
      | "built"
      | "lost"
      | "colonized"
      | "net"
      | "builtSp"
      | "lostSp"
      | "lossPct"
    >
  >(
    () => ({
      code: (r) => Number(String(r.ship_key || "s0").slice(1)) || 0,
      name: (r) => String(r.name || "").toLowerCase(),
      owned: { accessor: (r) => finiteNum(r.owned_now, 0), defaultDirection: "desc" },
      built: { accessor: (r) => finiteNum(r.built_count, 0), defaultDirection: "desc" },
      lost: { accessor: (r) => finiteNum(r.lost_count, 0), defaultDirection: "desc" },
      colonized: { accessor: (r) => finiteNum(r.colonized_count, 0), defaultDirection: "desc" },
      net: { accessor: (r) => finiteNum(r.net_logged, 0), defaultDirection: "desc" },
      builtSp: { accessor: (r) => finiteNum(r.built_spice_eq, 0), defaultDirection: "desc" },
      lostSp: { accessor: (r) => finiteNum(r.lost_spice_eq, 0), defaultDirection: "desc" },
      lossPct: {
        accessor: (r) => {
          const b = finiteNum(r.built_count, 0);
          const l = finiteNum(r.lost_count, 0);
          return b > 0 ? (l / b) * 100 : l > 0 ? 100 : 0;
        },
        defaultDirection: "desc",
      },
    }),
    []
  );

  const hullSort = useTableSort(filteredRows, sortCols);

  return (
    <div className="intel-pane" id="shp-pane-by-ship" hidden={hidden}>
      <div className="table-wrap table-scroll">
        <table>
          <thead>
            <tr>
              <SortableTh
                label="ID"
                sortKey="code"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
              />
              <SortableTh
                label="Ship Type"
                sortKey="name"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
              />
              <SortableTh
                label="Owned Now"
                sortKey="owned"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Built"
                sortKey="built"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Lost"
                sortKey="lost"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Colonized"
                sortKey="colonized"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Logged Net"
                sortKey="net"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Built Value"
                sortKey="builtSp"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Lost Value"
                sortKey="lostSp"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Loss %"
                sortKey="lossPct"
                activeKey={hullSort.sortKey}
                direction={hullSort.sortDirection}
                onSort={hullSort.requestSort}
                align="right"
              />
            </tr>
          </thead>
          <tbody id="shp-by-hull-tbody">
            {hullSort.sortedRows.length === 0 ? (
              <tr>
                <td colSpan={10} className="empty-cell">
                  No ship classes match the current search query.
                </td>
              </tr>
            ) : (
              hullSort.sortedRows.map((row) => {
                const sk = String(row.ship_key || "");
                const owned = Math.round(finiteNum(row.owned_now, 0));
                const built = Math.round(finiteNum(row.built_count, 0));
                const lost = Math.round(finiteNum(row.lost_count, 0));
                const col = Math.round(finiteNum(row.colonized_count, 0));
                const net = Math.round(finiteNum(row.net_logged, 0));
                const bSp = Math.round(finiteNum(row.built_spice_eq, 0));
                const lSp = Math.round(finiteNum(row.lost_spice_eq, 0));
                const lossPct =
                  built > 0 ? `${((lost / built) * 100).toFixed(1)}%` : lost > 0 ? "100%" : "0.0%";

                return (
                  <tr key={sk}>
                    <td className="tabular">{sk.toUpperCase()}</td>
                    <td>{String(row.name || sk)}</td>
                    <td className="col-right tabular">{fmtInt(owned)}</td>
                    <td className="col-right tabular">
                      {built > 0 ? `+${fmtInt(built)}` : "0"}
                    </td>
                    <td className="col-right tabular">
                      {lost > 0 ? `-${fmtInt(lost)}` : "0"}
                    </td>
                    <td className="col-right tabular">
                      {col > 0 ? `-${fmtInt(col)}` : "0"}
                    </td>
                    <td className="col-right tabular">
                      {net > 0 ? `+${fmtInt(net)}` : fmtInt(net)}
                    </td>
                    <td className="col-right tabular">{`${fmtInt(bSp)} SpEq`}</td>
                    <td className="col-right tabular">{`${fmtInt(lSp)} SpEq`}</td>
                    <td className="col-right tabular">{lossPct}</td>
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
