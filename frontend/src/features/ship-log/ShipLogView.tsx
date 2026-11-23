import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LoadingIndicator } from "../../components/LoadingIndicator";
import {
  useActivePage,
  useApiStatus,
  useConsoleActions,
  useDashboard,
  useShipLogData,
  useUiPrefs,
} from "../../store";
import { finiteNum, fmtInt } from "../../utils/formatters";
import { ShipLogByHullPane } from "./ShipLogByHullPane";
import { ShipLogEventsPane, type ShipEventFilter } from "./ShipLogEventsPane";

export interface ShipLogViewProps {
  hidden?: boolean;
}

const VALID_FILTERS: ReadonlySet<ShipEventFilter> = new Set([
  "all",
  "built",
  "lost",
  "colonized",
  "everything",
]);

export const ShipLogView: React.FC<ShipLogViewProps> = ({ hidden }) => {
  const activePage = useActivePage();
  const dashboard = useDashboard();
  const shipLogData = useShipLogData();
  const uiPrefs = useUiPrefs();
  const { apiOnline, reconnectAttempts } = useApiStatus();
  const { refreshShipLogView, syncAllInboxFolders, setUiPref } = useConsoleActions();

  const isHidden = hidden ?? activePage !== "ship-log";
  const activeTab: "events" | "by-ship" =
    uiPrefs.shipLogTab === "by-ship" ? "by-ship" : "events";
  const rawFilter = String(uiPrefs.shipLogFilter || "all") as ShipEventFilter;
  const eventFilter: ShipEventFilter = VALID_FILTERS.has(rawFilter) ? rawFilter : "all";

  const [searchQuery, setSearchQuery] = useState<string>("");
  const [planetFilter, setPlanetFilter] = useState<string>("all");
  const [hullFilter, setHullFilter] = useState<string>("all");
  const [loadingCount, setLoadingCount] = useState<number>(0);
  const [loadingLabel, setLoadingLabel] = useState<string | null>(null);
  const mountedRef = useRef<boolean>(true);
  const activeReqCountRef = useRef<number>(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const runTrackedRequest = useCallback(async (label: string, fn: () => Promise<unknown>) => {
    activeReqCountRef.current += 1;
    if (mountedRef.current) {
      setLoadingCount(activeReqCountRef.current);
      setLoadingLabel(label);
    }
    try {
      await fn();
    } finally {
      activeReqCountRef.current = Math.max(0, activeReqCountRef.current - 1);
      if (mountedRef.current) {
        setLoadingCount(activeReqCountRef.current);
        if (activeReqCountRef.current === 0) {
          setLoadingLabel(null);
        }
      }
    }
  }, []);

  const isInitialLoading = shipLogData === null;
  const isRefreshing = loadingCount > 0;
  const showLoading = isInitialLoading || isRefreshing;

  const planets = useMemo(
    () => (Array.isArray(dashboard?.state?.planets) ? dashboard!.state!.planets! : []),
    [dashboard]
  );
  const customNames = useMemo(
    () =>
      dashboard?.custom_planet_names && typeof dashboard.custom_planet_names === "object"
        ? dashboard.custom_planet_names
        : {},
    [dashboard]
  );

  const planetMaps = useMemo(() => {
    const byId = new Map<number, { coords: string; label: string }>();
    const byCoords = new Map<string, string>();
    for (const p of planets) {
      const pid = Math.round(finiteNum(p.planet_id, 0));
      const coords = String(p.coords || "").trim();
      const custom = String(
        (pid > 0 ? customNames[String(pid)] : "") || p.custom_name || p.name || ""
      ).trim();
      const label =
        coords && custom ? `[${coords}] ${custom}` : coords ? `[${coords}]` : custom || `#${pid}`;
      if (pid > 0) byId.set(pid, { coords, label });
      if (coords) byCoords.set(coords, label);
    }
    return { byId, byCoords };
  }, [planets, customNames]);

  const resolvePlanetLabel = useCallback(
    (planetId: number | null | undefined, coords: string | undefined): string => {
      const pid = Math.round(finiteNum(planetId, 0));
      if (pid > 0 && planetMaps.byId.has(pid)) {
        return planetMaps.byId.get(pid)!.label;
      }
      const cleanCoords = String(coords || "").trim();
      if (cleanCoords && planetMaps.byCoords.has(cleanCoords)) {
        return planetMaps.byCoords.get(cleanCoords)!;
      }
      if (cleanCoords) return `[${cleanCoords}]`;
      return "—";
    },
    [planetMaps]
  );

  const sum = shipLogData?.summary || {};
  const events: Array<Record<string, any>> = useMemo(
    () => (Array.isArray(shipLogData?.events) ? shipLogData!.events : []),
    [shipLogData]
  );
  const byShipRows: Array<Record<string, any>> = useMemo(
    () => (Array.isArray(shipLogData?.by_ship) ? shipLogData!.by_ship : []),
    [shipLogData]
  );

  const filteredEvents = useMemo(() => {
    const needle = searchQuery.trim().toLowerCase();
    return events.filter((ev) => {
      const evType = String(ev.event_type || "built");
      if (eventFilter === "all" && evType === "colonized") return false;
      if (eventFilter === "built" && evType !== "built") return false;
      if (eventFilter === "lost" && evType !== "lost") return false;
      if (eventFilter === "colonized" && evType !== "colonized") return false;

      if (planetFilter !== "all") {
        const evCoords = String(ev.planet_coords || "").trim();
        const evPid = String(ev.planet_id ?? "");
        if (evCoords !== planetFilter && evPid !== planetFilter) return false;
      }

      if (hullFilter !== "all") {
        const shipsArr = Array.isArray(ev.ships) ? ev.ships : [];
        if (!shipsArr.some((s: any) => String(s?.ship_key || "") === hullFilter)) return false;
      }

      if (!needle) return true;
      const pLabel = resolvePlanetLabel(ev.planet_id, ev.planet_coords);
      const hay = [
        ev.hull_summary,
        pLabel,
        ev.planet_coords,
        ev.target_coords,
        ev.opponent,
        ev.source_label,
        ev.detail,
        ev.battle_id,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [events, eventFilter, planetFilter, hullFilter, searchQuery, resolvePlanetLabel]);

  const totalBuiltShips = Math.round(finiteNum(sum.total_built_ships, 0));
  const totalLostShips = Math.round(finiteNum(sum.total_lost_ships, 0));
  const totalColShips = Math.round(finiteNum(sum.total_colonized_ships, 0));
  const totalOwnedShips = Math.round(finiteNum(sum.total_owned_ships, 0));
  const built24h = Math.round(finiteNum(sum.built_24h_ships, 0));
  const lost24h = Math.round(finiteNum(sum.lost_24h_ships, 0));
  const builtSpEq = Math.round(finiteNum(sum.total_built_spice_eq, 0));
  const lostSpEq = Math.round(finiteNum(sum.total_lost_spice_eq, 0));
  const netLogged = totalBuiltShips - totalLostShips - totalColShips;
  const builtEventsCnt = Math.round(finiteNum(sum.built_events, 0));
  const lostEventsCnt = Math.round(finiteNum(sum.lost_events, 0));
  const colEventsCnt = Math.round(finiteNum(sum.colonized_events, 0));

  const activeTabHasRows =
    activeTab === "by-ship" ? byShipRows.length > 0 : events.length > 0;
  const usePanelLoading = isInitialLoading || (isRefreshing && !activeTabHasRows);

  const handleRefresh = () => {
    void runTrackedRequest("Loading built & lost ships ledger...", () => refreshShipLogView());
  };

  const handleSyncInbox = () => {
    void runTrackedRequest("Syncing battle & fleet folders...", () => syncAllInboxFolders());
  };

  return (
    <section
      id="view-ship-log"
      className="page-view"
      aria-label="Ships built and lost ledger"
      hidden={isHidden}
    >
      <div className="combat-top-cards">
        <div className="kpi-card">
          <span className="kpi-label tabular">Ships Built</span>
          <strong className="kpi-value tabular" id="shp-kpi-built">
            {`${fmtInt(totalBuiltShips)} Ships`}
          </strong>
          <span className="kpi-sub tabular" id="shp-kpi-built-sub">
            {`+${fmtInt(built24h)} / 24h · ${fmtInt(builtSpEq)} SpEq`}
          </span>
        </div>

        <div className="kpi-card">
          <span className="kpi-label tabular">Ships Lost in Combat</span>
          <strong className="kpi-value tabular" id="shp-kpi-lost">
            {`${fmtInt(totalLostShips)} Ships`}
          </strong>
          <span className="kpi-sub tabular" id="shp-kpi-lost-sub">
            {`-${fmtInt(lost24h)} / 24h · ${fmtInt(lostSpEq)} SpEq`}
          </span>
        </div>

        <div className="kpi-card">
          <span className="kpi-label tabular">Standing Fleet &amp; Net</span>
          <strong className="kpi-value tabular" id="shp-kpi-owned">
            {`${fmtInt(totalOwnedShips)} Stationed`}
          </strong>
          <span className="kpi-sub tabular" id="shp-kpi-net-sub">
            {`Logged net ${netLogged >= 0 ? "+" : ""}${fmtInt(netLogged)} · ${fmtInt(totalColShips)} settled`}
          </span>
        </div>

        <div className="kpi-card">
          <span className="kpi-label tabular">Ledger &amp; Battle Sync</span>
          <div className="combat-jumps">
            <button
              type="button"
              className="btn btn-primary btn-sm"
              id="btn-shp-sync"
              disabled={isRefreshing}
              aria-busy={isRefreshing}
              onClick={handleSyncInbox}
            >
              Sync All Folders
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-shp-refresh"
              disabled={isRefreshing}
              aria-busy={isRefreshing}
              onClick={handleRefresh}
            >
              Refresh DB
            </button>
          </div>
        </div>
      </div>

      <article className="hud-window page-fill">
        <div className="window-bar window-bar-wrap">
          <div className="window-title-group">
            <span className="module-code tabular">SHP</span>
            <h2>Ships Built &amp; Lost Log</h2>
            <span className="module-meta tabular" id="shp-meta-count">
              {shipLogData
                ? `${filteredEvents.length} SHOWN · ${builtEventsCnt} BUILT · ${lostEventsCnt} LOST`
                : "LOADING..."}
            </span>
          </div>

          <div className="filter-toolbar">
            <input
              type="search"
              id="shp-search"
              className="table-search-input"
              placeholder="Search ship / colony / opponent..."
              aria-label="Search ship ledger"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
            {activeTab === "events" ? (
              <>
                <select
                  id="shp-planet-filter"
                  className="sector-gal-select tabular"
                  aria-label="Filter by colony"
                  value={planetFilter}
                  onChange={(e) => setPlanetFilter(e.target.value)}
                >
                  <option value="all">All Colonies</option>
                  {planets.map((p) => {
                    const coords = String(p.coords || "").trim();
                    if (!coords) return null;
                    return (
                      <option key={`${p.planet_id}-${coords}`} value={coords}>
                        {resolvePlanetLabel(p.planet_id, coords)}
                      </option>
                    );
                  })}
                </select>
                <select
                  id="shp-hull-filter"
                  className="sector-gal-select tabular"
                  aria-label="Filter by ship type"
                  value={hullFilter}
                  onChange={(e) => setHullFilter(e.target.value)}
                >
                  <option value="all">All Ship Types</option>
                  {byShipRows.map((row) => {
                    const sk = String(row.ship_key || "");
                    if (!sk) return null;
                    return (
                      <option key={sk} value={sk}>
                        {`${sk.toUpperCase()} · ${String(row.name || sk)}`}
                      </option>
                    );
                  })}
                </select>
              </>
            ) : null}
            <div className="tab-group" role="tablist" aria-label="Ship ledger subtabs">
              <button
                type="button"
                className={`tab-btn${activeTab === "events" ? " active" : ""}`}
                data-shp-tab="events"
                onClick={() => setUiPref("shipLogTab", "events")}
              >
                Event Log
              </button>
              <button
                type="button"
                className={`tab-btn${activeTab === "by-ship" ? " active" : ""}`}
                data-shp-tab="by-ship"
                onClick={() => setUiPref("shipLogTab", "by-ship")}
              >
                By Ship Type
              </button>
            </div>
          </div>
        </div>

        <div className="intel-stage">
          {showLoading ? (
            <LoadingIndicator
              id="shp-loading-indicator"
              variant={usePanelLoading ? "panel" : "inline"}
              message={loadingLabel || "Loading built & lost ships ledger..."}
              detail={
                !apiOnline && reconnectAttempts > 0
                  ? "Waiting for Game API connection..."
                  : usePanelLoading
                    ? "Querying shipyard orders and battle report losses from PostgreSQL"
                    : "Refreshing ship construction and combat loss history"
              }
            />
          ) : null}

          <ShipLogEventsPane
            filteredEvents={filteredEvents}
            totalEventsCount={events.length}
            builtCount={builtEventsCnt}
            lostCount={lostEventsCnt}
            colonizedCount={colEventsCnt}
            eventFilter={eventFilter}
            onEventFilterChange={(next) => setUiPref("shipLogFilter", next)}
            planetFilter={planetFilter}
            hullFilter={hullFilter}
            searchQuery={searchQuery}
            resolvePlanetLabel={resolvePlanetLabel}
            hidden={usePanelLoading || activeTab !== "events"}
          />

          <ShipLogByHullPane
            byShipRows={byShipRows}
            searchQuery={searchQuery}
            hidden={usePanelLoading || activeTab !== "by-ship"}
          />
        </div>
      </article>
    </section>
  );
};

export default ShipLogView;
