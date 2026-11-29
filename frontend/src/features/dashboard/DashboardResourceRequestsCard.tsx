import React, { useMemo } from "react";
import type { BuildingResourceRequestItem, PlanetData } from "../../types/api";
import {
  finiteNum,
  fmtClockTime,
  fmtHms,
  formatResourcesInline,
} from "../../utils/formatters";
import { buildPlanetNameMaps, normalizeCoordKey } from "../operations/planActions";

export interface DashboardResourceRequestsCardProps {
  scopeBadge?: string;
  resourceRequests: BuildingResourceRequestItem[];
  planets?: PlanetData[];
  customPlanetNames?: Record<string, string>;
  emptyText: string;
  nowEpochSec: number;
  onAddTransportClick: () => void;
  onGotoFleetControl: () => void;
}

function normalizeRequestStatus(raw: string | undefined): {
  key: "in_flight" | "planned" | "requested";
  label: string;
} {
  const s = String(raw || "").trim().toLowerCase();
  if (s === "in_flight" || s === "inflight" || s === "in-flight" || s === "active") {
    return { key: "in_flight", label: "IN FLIGHT" };
  }
  if (s === "planned" || s === "queued" || s === "scheduled") {
    return { key: "planned", label: "PLANNED" };
  }
  return { key: "requested", label: "REQUESTED" };
}

export const DashboardResourceRequestsCard: React.FC<DashboardResourceRequestsCardProps> = ({
  scopeBadge,
  resourceRequests,
  planets,
  customPlanetNames,
  emptyText,
  nowEpochSec,
  onAddTransportClick,
  onGotoFleetControl,
}) => {
  const reqList = Array.isArray(resourceRequests) ? resourceRequests : [];
  const planetNameMaps = useMemo(
    () => buildPlanetNameMaps(planets, customPlanetNames),
    [customPlanetNames, planets]
  );

  const reqRowKeys = useMemo(() => {
    const counts = new Map<string, number>();
    return reqList.map((req, idx) => {
      const base =
        req.id ||
        `res-req-${req.planet_id ?? req.planet_coords ?? "p"}-${req.source_coords ?? "s"}-${idx}`;
      const next = (counts.get(base) || 0) + 1;
      counts.set(base, next);
      return next === 1 ? base : `${base}-dup${next}`;
    });
  }, [reqList]);

  return (
    <article className="hud-window dash-queue-card" id="dash-queue-card-requests">
      <div className="window-bar window-bar-wrap">
        <div className="window-title-group">
          <span className="module-code tabular">REQ</span>
          <h2>Resource Requests</h2>
          <span className="module-meta tabular dash-req-count" id="dash-bld-req-count">
            {`${reqList.length} REQ`}
          </span>
          {scopeBadge ? (
            <span className="module-meta tabular dash-q-scope">{scopeBadge}</span>
          ) : null}
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="btn btn-primary btn-sm"
            id="btn-dash-add-transport-queue"
            aria-label="Queue resource transport command"
            onClick={onAddTransportClick}
          >
            + Transport
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            id="btn-dash-goto-fleet-control"
            data-goto-page="fleet-control"
            onClick={onGotoFleetControl}
          >
            Flights →
          </button>
        </div>
      </div>

      <div
        className="dash-res-requests dash-res-requests-card-body"
        id="dash-building-resource-requests"
        aria-label="Resource requests"
      >
        {reqList.length === 0 ? (
          <div className="dash-res-requests-empty muted">{emptyText}</div>
        ) : (
          <div className="dash-res-requests-list dash-res-requests-list-full">
            {reqList.map((req, idx) => {
              const st = normalizeRequestStatus(req.status);
              const resBundle = req.resources || {
                pig_iron: req.pig_iron,
                metal: req.metal,
                kryptonite: req.kryptonite,
                spice: req.spice,
              };
              const resStr = formatResourcesInline(resBundle);
              const targetTitle = req.target_building
                ? `${req.target_building}${req.target_level != null ? ` → L${req.target_level}` : ""}`
                : req.label || "Resource delivery";
              const destResolvedName = String(
                req.planet_name ||
                  (req.planet_id != null ? planetNameMaps.byId.get(Number(req.planet_id)) : "") ||
                  (req.planet_coords
                    ? planetNameMaps.byCoords.get(normalizeCoordKey(req.planet_coords))
                    : "") ||
                  ""
              ).trim();
              const srcResolvedName = String(
                req.source_name ||
                  (req.source_planet_id != null
                    ? planetNameMaps.byId.get(Number(req.source_planet_id))
                    : "") ||
                  (req.source_coords
                    ? planetNameMaps.byCoords.get(normalizeCoordKey(req.source_coords))
                    : "") ||
                  ""
              ).trim();
              const cleanDestName =
                destResolvedName && destResolvedName.toLowerCase() !== "colony"
                  ? destResolvedName
                  : "";
              const cleanSrcName =
                srcResolvedName && srcResolvedName.toLowerCase() !== "colony"
                  ? srcResolvedName
                  : "";
              const destLabel = req.planet_coords
                ? destResolvedName
                  ? `[${req.planet_coords}] ${destResolvedName}`
                  : `[${req.planet_coords}]`
                : destResolvedName || "";
              const routeLabel =
                req.source_coords && req.planet_coords
                  ? `${cleanSrcName ? `${cleanSrcName} ` : ""}[${req.source_coords}] → [${req.planet_coords}]${cleanDestName ? ` ${cleanDestName}` : ""}`
                  : destLabel
                    ? `→ ${destLabel}`
                    : "";
              const finTs = finiteNum(req.finish_ts, null);
              const etaSec =
                finTs !== null && finTs > 0
                  ? Math.max(0, Math.round(finTs - nowEpochSec))
                  : finiteNum(req.eta_seconds, null);
              const etaText =
                etaSec !== null && etaSec > 0
                  ? fmtHms(Math.round(etaSec))
                  : finTs !== null && finTs > 0
                    ? "Arriving"
                    : "";
              const etaClockTitle =
                finTs !== null && finTs > 0
                  ? `ETA ${etaText} (at ${fmtClockTime(finTs, nowEpochSec)})`
                  : req.reason || undefined;
              return (
                <div
                  key={reqRowKeys[idx]}
                  className={`dash-res-req-row is-${st.key.replace("_", "-")}`}
                  data-req-status={st.key}
                  title={req.reason || etaClockTitle}
                >
                  <div className="dash-res-req-main">
                    <span className={`dash-req-status is-${st.key.replace("_", "-")} tabular`}>
                      {st.label}
                    </span>
                    <span className="dash-req-target">{targetTitle}</span>
                    {routeLabel ? (
                      <span className="dash-req-route tabular">{routeLabel}</span>
                    ) : null}
                  </div>
                  <div className="dash-res-req-values tabular">
                    <span className="dash-req-amounts">{resStr}</span>
                    {etaText ? (
                      <span className="dash-req-eta" title={etaClockTitle}>
                        {etaText}
                      </span>
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </article>
  );
};
