import React, { useMemo } from "react";
import { SortableTh } from "../../components/SortableTh";
import { TablePagination, useTablePagination } from "../../components/TablePagination";
import {
  coordsSortKey,
  timestampSortKey,
  useTableSort,
  type SortColumnMap,
} from "../../hooks/useTableSort";
import {
  finiteNum,
  fmtInt,
  fmtShortDateTime,
  formatResourcesInline,
} from "../../utils/formatters";

export type ShipEventFilter = "all" | "built" | "lost" | "colonized" | "everything";

export interface ShipLogEventsPaneProps {
  filteredEvents: Array<Record<string, any>>;
  totalEventsCount: number;
  builtCount: number;
  lostCount: number;
  colonizedCount: number;
  eventFilter: ShipEventFilter;
  onEventFilterChange: (next: ShipEventFilter) => void;
  planetFilter: string;
  hullFilter: string;
  searchQuery: string;
  resolvePlanetLabel: (planetId: number | null | undefined, coords: string | undefined) => string;
  hidden: boolean;
}

export const ShipLogEventsPane: React.FC<ShipLogEventsPaneProps> = ({
  filteredEvents,
  totalEventsCount,
  builtCount,
  lostCount,
  colonizedCount,
  eventFilter,
  onEventFilterChange,
  planetFilter,
  hullFilter,
  searchQuery,
  resolvePlanetLabel,
  hidden,
}) => {
  const filterChips: ReadonlyArray<{ key: ShipEventFilter; label: string }> = useMemo(
    () => [
      { key: "all", label: `Built & Lost (${fmtInt(builtCount + lostCount)})` },
      { key: "built", label: `Built (${fmtInt(builtCount)})` },
      { key: "lost", label: `Lost (${fmtInt(lostCount)})` },
      { key: "colonized", label: `Colonized (${fmtInt(colonizedCount)})` },
      { key: "everything", label: `All Events (${fmtInt(totalEventsCount)})` },
    ],
    [builtCount, lostCount, colonizedCount, totalEventsCount]
  );

  const sortCols = useMemo<
    SortColumnMap<
      Record<string, any>,
      "time" | "type" | "ships" | "qty" | "colony" | "target" | "value" | "source"
    >
  >(
    () => ({
      time: {
        accessor: (ev) => timestampSortKey(ev.ts, ev.date_text),
        defaultDirection: "desc",
      },
      type: (ev) => String(ev.event_type || "built"),
      ships: (ev) => String(ev.hull_summary || "").toLowerCase(),
      qty: {
        accessor: (ev) => {
          const n = Math.round(finiteNum(ev.total_ships, 0));
          return ev.event_type === "built" ? n : -n;
        },
        defaultDirection: "desc",
      },
      colony: (ev) => coordsSortKey(ev.planet_coords),
      target: (ev) => coordsSortKey(ev.target_coords || ev.opponent || ""),
      value: {
        accessor: (ev) => finiteNum(ev.spice_eq, 0),
        defaultDirection: "desc",
      },
      source: (ev) => `${ev.source_label || ""} ${ev.detail || ""}`.trim().toLowerCase(),
    }),
    []
  );

  const eventSort = useTableSort(filteredEvents, sortCols);
  const pagination = useTablePagination(
    eventSort.sortedRows,
    `events|${eventFilter}|${planetFilter}|${hullFilter}|${searchQuery}|${eventSort.sortKey ?? ""}|${eventSort.sortDirection ?? ""}`,
    25
  );

  return (
    <div className="intel-pane" id="shp-pane-events" hidden={hidden}>
      <div className="intel-filter-bar">
        <div className="filter-chips" role="group" aria-label="Ship event type filters">
          {filterChips.map((chip) => (
            <button
              key={chip.key}
              type="button"
              className={`chip-btn${eventFilter === chip.key ? " active" : ""}`}
              data-shp-filter={chip.key}
              onClick={() => onEventFilterChange(chip.key)}
            >
              {chip.label}
            </button>
          ))}
        </div>
      </div>

      <div className="table-wrap table-scroll">
        <table>
          <thead>
            <tr>
              <SortableTh
                label="Time"
                sortKey="time"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Event"
                sortKey="type"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Space Ships"
                sortKey="ships"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Qty"
                sortKey="qty"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
                align="right"
              />
              <SortableTh
                label="Colony"
                sortKey="colony"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Target / Opponent"
                sortKey="target"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Value (SpEq)"
                sortKey="value"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
              <SortableTh
                label="Source & Notes"
                sortKey="source"
                activeKey={eventSort.sortKey}
                direction={eventSort.sortDirection}
                onSort={eventSort.requestSort}
              />
            </tr>
          </thead>
          <tbody id="shp-events-tbody">
            {pagination.pagedRows.length === 0 ? (
              <tr>
                <td colSpan={8} className="empty-cell">
                  {totalEventsCount > 0
                    ? "No ship events match the active filter or search query."
                    : "No ship construction or loss events recorded yet. Click Sync All Folders to import battle reports."}
                </td>
              </tr>
            ) : (
              pagination.pagedRows.map((ev, idx) => {
                const evType = String(ev.event_type || "built");
                const badgeCls =
                  evType === "built"
                    ? "outcome-badge is-win"
                    : evType === "lost"
                      ? "outcome-badge is-loss"
                      : "outcome-badge is-draw";
                const badgeTxt =
                  evType === "built" ? "BUILT" : evType === "lost" ? "LOST" : "SETTLED";
                const qty = Math.round(finiteNum(ev.total_ships, 0));
                const qtySign = evType === "built" ? "+" : "-";
                const spEq = Math.round(finiteNum(ev.spice_eq, 0));
                const resInline = formatResourcesInline(ev.cost);
                const colonyTxt = resolvePlanetLabel(ev.planet_id, ev.planet_coords);
                const tCoords = String(ev.target_coords || "").trim();
                const opp = String(ev.opponent || "").trim();
                const targetTxt =
                  tCoords && opp
                    ? `[${tCoords}] ${opp}`
                    : tCoords
                      ? `[${tCoords}]`
                      : opp || "—";
                const srcLabel = String(ev.source_label || "").trim();
                const detTxt = String(ev.detail || "").trim();
                const noteTxt =
                  srcLabel && detTxt ? `${srcLabel} — ${detTxt}` : srcLabel || detTxt || "—";

                return (
                  <tr key={String(ev.event_id || `shp-ev-${idx}`)}>
                    <td className="tabular">{fmtShortDateTime(ev.ts, ev.date_text)}</td>
                    <td>
                      <span className={badgeCls}>{badgeTxt}</span>
                    </td>
                    <td>{String(ev.hull_summary || "Unknown hull")}</td>
                    <td className="col-right tabular">
                      {qty > 0 ? `${qtySign}${fmtInt(qty)}` : "—"}
                    </td>
                    <td className="tabular">{colonyTxt}</td>
                    <td className="tabular">{targetTxt}</td>
                    <td className="tabular">
                      {spEq > 0
                        ? resInline && resInline !== "0"
                          ? `${fmtInt(spEq)} SpEq (${resInline})`
                          : `${fmtInt(spEq)} SpEq`
                        : "0"}
                    </td>
                    <td>{noteTxt}</td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      <TablePagination
        idPrefix="shp-events"
        totalItems={pagination.totalItems}
        page={pagination.page}
        pageSize={pagination.pageSize}
        itemLabel="events"
        onPageChange={pagination.setPage}
        onPageSizeChange={pagination.setPageSize}
      />
    </div>
  );
};
