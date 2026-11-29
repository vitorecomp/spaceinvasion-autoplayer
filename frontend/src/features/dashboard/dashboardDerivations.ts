import type {
  BuildingResourceRequestItem,
  DashboardPayload,
  EventCalendarData,
  PlanetData,
  PlannedActionData,
  QueueJobData,
} from "../../types/api";
import { finiteNum } from "../../utils/formatters";
import {
  cleanQueueJobTitle,
  dashboardQueueDomainForJob,
  isActiveBuildingJob,
  normalizeCoordKey,
  queueJobMatchesPlanet,
} from "../operations/planActions";

export function sumOptionalFinite(values: unknown[]): number | null {
  let total = 0;
  let found = false;
  for (const raw of values) {
    const n = finiteNum(raw, null);
    if (n !== null) {
      total += n;
      found = true;
    }
  }
  return found ? total : null;
}

export function computeScopedEcon(args: {
  isAllColoniesScope: boolean;
  planets: PlanetData[];
  resourcePlanet: PlanetData | null | undefined;
  planetEconMap: Record<string, any> | null;
  rnkRates: Record<string, any>;
  buildingsEtaData: Record<string, any> | null | undefined;
  dashboardBuildingsEta: Record<string, any> | null | undefined;
}): Record<string, any> | null {
  const {
    isAllColoniesScope,
    planets,
    resourcePlanet,
    planetEconMap,
    rnkRates,
    buildingsEtaData,
    dashboardBuildingsEta,
  } = args;

  if (isAllColoniesScope) {
    const allHavePerPlanetEcon =
      Boolean(planetEconMap) &&
      planets.length > 0 &&
      planets.every((p) => planetEconMap![String(p.planet_id)] != null);
    if (allHavePerPlanetEcon) {
      const econRows = planets.map((p) => planetEconMap![String(p.planet_id)]);
      return {
        pig_iron_per_hr: sumOptionalFinite(econRows.map((e) => e?.pig_iron_per_hr)),
        metal_per_hr: sumOptionalFinite(econRows.map((e) => e?.metal_per_hr)),
        kryptonite_per_hr: sumOptionalFinite(econRows.map((e) => e?.kryptonite_per_hr)),
        spice_per_hr: sumOptionalFinite(econRows.map((e) => e?.spice_per_hr)),
      };
    }
    if (rnkRates && Object.keys(rnkRates).length > 0) {
      return {
        pig_iron_per_hr: rnkRates.pig_iron_per_hr ?? null,
        metal_per_hr: rnkRates.metal_per_hr ?? null,
        kryptonite_per_hr: rnkRates.kryptonite_per_hr ?? null,
        spice_per_hr: rnkRates.spice_per_hr ?? null,
      };
    }
    return null;
  }

  if (!resourcePlanet) return null;
  const directEcon = planetEconMap?.[String(resourcePlanet.planet_id)];
  if (directEcon && typeof directEcon === "object") {
    return directEcon;
  }
  if (
    buildingsEtaData &&
    buildingsEtaData.planet?.planet_id === resourcePlanet.planet_id &&
    buildingsEtaData.planet_economy
  ) {
    return buildingsEtaData.planet_economy;
  }
  if (
    dashboardBuildingsEta?.planet?.planet_id === resourcePlanet.planet_id &&
    dashboardBuildingsEta.planet_economy
  ) {
    return dashboardBuildingsEta.planet_economy;
  }
  if (planets.length <= 1) {
    return dashboardBuildingsEta?.planet_economy || null;
  }
  return null;
}

export function partitionActiveQueues(
  activeQueues: QueueJobData[],
  planets: PlanetData[],
  activePlanetId: number | null | undefined,
  effNowSec: number
): {
  execBuildingJobs: QueueJobData[];
  execFleetJobs: QueueJobData[];
  execResearchJobs: QueueJobData[];
} {
  const bld: QueueJobData[] = [];
  const flt: QueueJobData[] = [];
  const res: QueueJobData[] = [];
  const coordsByPid = new Map<number, string>();
  for (const p of planets) {
    const ck = normalizeCoordKey(p.coords);
    if (ck) coordsByPid.set(Number(p.planet_id), ck);
  }
  const seenBuildingSlots = new Set<string>();
  for (const job of activeQueues) {
    const dom = dashboardQueueDomainForJob(job);
    if (dom === "research") {
      res.push(job);
    } else if (dom === "fleet") {
      flt.push(job);
    } else {
      if (!isActiveBuildingJob(job, effNowSec)) continue;
      const jPid =
        job.planet_id != null && Number.isFinite(Number(job.planet_id)) && Number(job.planet_id) > 0
          ? Math.trunc(Number(job.planet_id))
          : null;
      const jCoords = normalizeCoordKey(job.origin_coords || job.planet_coords);
      const canonOrigin =
        jCoords ||
        (jPid !== null ? coordsByPid.get(jPid) || `p${jPid}` : "") ||
        (activePlanetId != null
          ? coordsByPid.get(Number(activePlanetId)) || `p${Number(activePlanetId)}`
          : "");
      const slot = Math.max(1, Math.trunc(finiteNum(job.queue_slot, 1)));
      if (canonOrigin) {
        const slotKey = `${canonOrigin}:s${slot}`;
        if (seenBuildingSlots.has(slotKey)) continue;
        seenBuildingSlots.add(slotKey);
      }
      bld.push(job);
    }
  }
  return { execBuildingJobs: bld, execFleetJobs: flt, execResearchJobs: res };
}

export interface FleetSlotUsage {
  used: number;
  total: number;
}

export function computeScopedFleetSlotUsage(opts: {
  planets: readonly PlanetData[];
  scopedPlanet: PlanetData | null;
  activeQueues: readonly QueueJobData[];
  activePlanetId: number | null | undefined;
  raidStats: Record<string, any> | null | undefined;
}): FleetSlotUsage | null {
  const { planets, scopedPlanet, activeQueues, activePlanetId, raidStats } = opts;
  const targetPlanets = scopedPlanet
    ? [scopedPlanet]
    : planets.filter((p) => String(p.planet_type || "normal").toLowerCase() === "normal");
  const effectivePlanets = targetPlanets.length > 0 ? targetPlanets : scopedPlanet ? [] : planets;
  if (effectivePlanets.length === 0) return null;

  const limitsMap =
    raidStats && typeof raidStats.fleet_slot_limits === "object" && raidStats.fleet_slot_limits
      ? (raidStats.fleet_slot_limits as Record<string, unknown>)
      : null;
  const filledMap =
    raidStats && typeof raidStats.fleet_slots_filled === "object" && raidStats.fleet_slots_filled
      ? (raidStats.fleet_slots_filled as Record<string, unknown>)
      : null;

  const fleetJobs = activeQueues.filter(
    (q) => String(q.category || "").trim().toLowerCase() === "fleet"
  );

  let used = 0;
  let total = 0;
  for (const p of effectivePlanets) {
    const pidKey = String(Number(p.planet_id));
    const rawLimit = finiteNum(limitsMap?.[pidKey], null);
    const b10 = Math.max(0, Math.trunc(finiteNum(p.buildings?.b10, 0) ?? 0));
    const slotMax = rawLimit !== null && rawLimit >= 0 ? Math.trunc(rawLimit) : 1 + b10;
    const parsedUsed = fleetJobs.filter((q) =>
      queueJobMatchesPlanet(q, p, activePlanetId, false)
    ).length;
    const rawFilled = finiteNum(filledMap?.[pidKey], null);
    const slotUsed =
      rawFilled !== null && rawFilled >= 0
        ? Math.max(parsedUsed, Math.trunc(rawFilled))
        : parsedUsed;
    used += slotUsed;
    total += slotMax;
  }

  if (!scopedPlanet && fleetJobs.length > used) {
    used = fleetJobs.length;
  }

  return { used, total };
}

export function deriveBuildingResourceRequests(
  dashboard: DashboardPayload | null | undefined,
  execFleetJobs: QueueJobData[],
  allPlanActions: PlannedActionData[],
  planets: PlanetData[]
): BuildingResourceRequestItem[] {
  if (Array.isArray(dashboard?.building_resource_requests)) {
    return dashboard!.building_resource_requests!;
  }
  const derived: BuildingResourceRequestItem[] = [];
  const planetById = new Map<number, PlanetData>();
  const planetByCoords = new Map<string, PlanetData>();
  for (const p of planets) {
    planetById.set(Number(p.planet_id), p);
    const ck = normalizeCoordKey(p.coords);
    if (ck) planetByCoords.set(ck, p);
  }

  for (const job of execFleetJobs) {
    const nameLow = String(job.name || "").toLowerCase();
    const detLow = String(job.detail || "").toLowerCase();
    const isReturning =
      Boolean(job.returning) || detLow.includes("returning") || nameLow.includes("↩");
    const isAttack = nameLow.includes("attack");
    const isRecycle = nameLow.includes("recycle");
    const isTransport =
      !isAttack &&
      !isRecycle &&
      (nameLow.includes("transport") || nameLow.includes("transfer"));
    if (!isTransport || isReturning || job.delivered) continue;
    const bundle = job.expected_cargo || job.cargo;
    if (!bundle) continue;
    const pig = Math.max(0, Math.round(finiteNum(bundle.pig_iron, 0)));
    const met = Math.max(0, Math.round(finiteNum(bundle.metal, 0)));
    const kry = Math.max(0, Math.round(finiteNum(bundle.kryptonite, 0)));
    const spi = Math.max(0, Math.round(finiteNum(bundle.spice, 0)));
    if (pig + met + kry + spi <= 0) continue;
    const mCoords = /(\d{1,2}:\d{1,3}:\d{1,2})/.exec(String(job.name || ""));
    const destCoords = mCoords ? mCoords[1] : "";
    const destPlanet = destCoords ? planetByCoords.get(normalizeCoordKey(destCoords)) : undefined;
    derived.push({
      id: `flight-${derived.length}-${job.origin_coords || ""}-${destCoords || job.name || ""}`,
      planet_id: destPlanet?.planet_id ?? null,
      planet_coords: destPlanet?.coords || destCoords,
      planet_name: destPlanet?.name,
      label: cleanQueueJobTitle(job),
      status: "in_flight",
      resources: { pig_iron: pig, metal: met, kryptonite: kry, spice: spi },
      source_coords: job.origin_coords || job.planet_coords,
      eta_seconds: finiteNum(job.remaining_seconds, null),
      finish_ts: finiteNum(job.finish_ts, null),
      reason: job.detail,
    });
  }

  for (const act of allPlanActions) {
    if (String(act.kind || "").toUpperCase() !== "TRANSPORT") continue;
    const bundle = act.cost;
    if (!bundle) continue;
    const pig = Math.max(0, Math.round(finiteNum(bundle.pig_iron, 0)));
    const met = Math.max(0, Math.round(finiteNum(bundle.metal, 0)));
    const kry = Math.max(0, Math.round(finiteNum(bundle.kryptonite, 0)));
    const spi = Math.max(0, Math.round(finiteNum(bundle.spice, 0)));
    if (pig + met + kry + spi <= 0) continue;
    const mCoords = /(\d{1,2}:\d{1,3}:\d{1,2})/.exec(String(act.target_name || ""));
    const destCoords = mCoords ? mCoords[1] : "";
    const destPlanet =
      (act.target_id != null ? planetById.get(Number(act.target_id)) : undefined) ||
      (destCoords ? planetByCoords.get(normalizeCoordKey(destCoords)) : undefined);
    const srcPlanet = act.planet_id != null ? planetById.get(Number(act.planet_id)) : undefined;
    derived.push({
      id: `plan-tr-${act.planet_id ?? 0}-${destPlanet?.planet_id ?? destCoords}-${derived.length}`,
      planet_id: destPlanet?.planet_id ?? (act.target_id ?? null),
      planet_coords: destPlanet?.coords || destCoords,
      planet_name: destPlanet?.name,
      label: act.target_name || "Resource transport",
      status: "planned",
      resources: { pig_iron: pig, metal: met, kryptonite: kry, spice: spi },
      source_planet_id: act.planet_id ?? null,
      source_coords: act.planet_coords || srcPlanet?.coords,
      source_name: srcPlanet?.name,
      eta_seconds: finiteNum(act.total_seconds ?? act.wait_seconds, null),
      reason: act.reason,
    });
  }

  return derived;
}

export interface DashboardSpecialEventItem {
  key: string;
  name: string;
  datesLabel: string;
  startDate: string | null;
  endDate: string | null;
  active: boolean;
}

function berlinIsoDateForEpochSec(nowEpochSec: number): string {
  const ms = Number.isFinite(nowEpochSec) && nowEpochSec > 0 ? nowEpochSec * 1000 : Date.now();
  const dt = new Date(ms);
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Europe/Berlin",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(dt);
    const y = parts.find((p) => p.type === "year")?.value;
    const m = parts.find((p) => p.type === "month")?.value;
    const d = parts.find((p) => p.type === "day")?.value;
    if (y && m && d) return `${y}-${m}-${d}`;
  } catch {
    // Fallback to UTC ISO date when Intl timezone data is unavailable.
  }
  return dt.toISOString().slice(0, 10);
}

function isIsoDate(val: string | null | undefined): val is string {
  return typeof val === "string" && /^\d{4}-\d{2}-\d{2}$/.test(val);
}

export function deriveSpecialEventsForDashboard(
  eventCalendar: EventCalendarData | null | undefined,
  nowEpochSec: number
): DashboardSpecialEventItem[] {
  if (!eventCalendar || typeof eventCalendar !== "object") return [];
  const todayIso = berlinIsoDateForEpochSec(nowEpochSec);
  const rawSpecial = Array.isArray(eventCalendar.special_events) ? eventCalendar.special_events : [];
  const byKey = new Map<string, DashboardSpecialEventItem>();

  for (const item of rawSpecial) {
    if (!item || typeof item !== "object") continue;
    const name = String(item.name || "").trim();
    if (!name) continue;
    const sd = isIsoDate(item.start_date) ? item.start_date : null;
    const ed = isIsoDate(item.end_date) ? item.end_date : null;
    const datesText = String(item.dates_text || "").trim();
    const active = Boolean(item.active) || Boolean(sd && ed && sd <= todayIso && todayIso <= ed);
    if (ed && ed < todayIso && !active) continue;
    const datesLabel =
      sd && ed ? (sd === ed ? sd : `${sd} to ${ed}`) : datesText || sd || "dates unknown";
    const key = String(item.key || `${name.toLowerCase()}|${sd || datesLabel}|${ed || ""}`);
    const prev = byKey.get(key);
    if (!prev) {
      byKey.set(key, { key, name, datesLabel, startDate: sd, endDate: ed, active });
    } else if (active && !prev.active) {
      byKey.set(key, { ...prev, active: true });
    }
  }

  if (byKey.size === 0 && Array.isArray(eventCalendar.unknown_rows)) {
    for (const rawRow of eventCalendar.unknown_rows) {
      const row = String(rawRow || "").trim();
      if (!row) continue;
      const key = row.toLowerCase();
      if (!byKey.has(key)) {
        byKey.set(key, {
          key,
          name: row,
          datesLabel: "",
          startDate: null,
          endDate: null,
          active: false,
        });
      }
    }
  }

  return Array.from(byKey.values()).sort((a, b) => {
    if (a.active !== b.active) return a.active ? -1 : 1;
    const as = a.startDate || "9999-99-99";
    const bs = b.startDate || "9999-99-99";
    if (as !== bs) return as.localeCompare(bs);
    return a.name.toLowerCase().localeCompare(b.name.toLowerCase());
  });
}
