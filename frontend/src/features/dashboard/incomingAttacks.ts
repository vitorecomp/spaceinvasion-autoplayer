import type { FleetAlertItem, HostileAttackHistoryItem, PlanetData } from "../../types/api";
import { finiteNum } from "../../utils/formatters";
import { normalizeCoordKey } from "../operations/planActions";

const HARMLESS_MISSIONS = new Set([
  "SPY",
  "SPIONAGE",
  "SPIO",
  "SPYING",
  "RECYCLE",
  "RECYCLING",
  "RECY",
  "TRANSPORT",
  "TRAN",
  "STATION",
  "STATIONING",
  "STAT",
]);

export type IncomingAttackStatus =
  | "active"
  | "recalled"
  | "impacted"
  | "expired"
  | "resolved"
  | "detected";

export interface IncomingAttackEntry {
  key: string;
  status: IncomingAttackStatus;
  mission: string;
  attacker: string;
  attackerId: number | null;
  originCoords: string;
  targetCoords: string;
  targetName: string;
  targetPids: number[];
  shipsDetail: string;
  firstSeenTs: number | null;
  lastSeenTs: number | null;
  arrivalTs: number | null;
  resolvedTs: number | null;
  outcome: string;
  rawText: string;
}

export function normalizeAlertMission(raw: unknown): string {
  const up = String(raw || "").trim().toUpperCase();
  if (!up) return "ATTACK";
  if (up === "SPIONAGE" || up === "SPIO" || up === "SPYING") return "SPY";
  if (up === "RECYCLING" || up === "RECY") return "RECYCLE";
  if (up === "TRAN") return "TRANSPORT";
  if (up === "STATIONING" || up === "STAT") return "STATION";
  return up;
}

export function isHostileAttackAlert(alert: FleetAlertItem | null | undefined): boolean {
  if (!alert) return false;
  const mission = normalizeAlertMission(alert.mission);
  if (HARMLESS_MISSIONS.has(mission)) return false;
  return Boolean(alert.hostile) || String(alert.source || "").trim().toLowerCase() === "fadata";
}

function normalizeStatus(rawStatus: unknown, rawOutcome: unknown): IncomingAttackStatus {
  const token = String(rawStatus || rawOutcome || "resolved").trim().toLowerCase();
  if (token === "active") return "active";
  if (token === "recalled") return "recalled";
  if (token === "impacted") return "impacted";
  if (token === "expired") return "expired";
  if (token === "detected") return "detected";
  return "resolved";
}

function buildLiveAlertKey(alert: FleetAlertItem, idx: number): string {
  const rowId = finiteNum(alert.row_id, null);
  if (rowId !== null && rowId > 0) return `row:${Math.trunc(rowId)}`;
  const origin = normalizeCoordKey(alert.origin_coords);
  const target = normalizeCoordKey(alert.target_coords);
  const attacker = String(alert.attacker || "").trim().toLowerCase();
  const arr = finiteNum(alert.arrival_ts, null);
  const arrBucket = arr !== null && arr > 0 ? Math.round(arr / 60) : 0;
  if (origin || target || attacker) {
    return `live:${origin}|${target}|${attacker}|${arrBucket}`;
  }
  return `live:idx:${idx}`;
}

function resolvePlanetNameMap(planets: readonly PlanetData[]): {
  byPid: Map<number, string>;
  byCoord: Map<string, string>;
} {
  const byPid = new Map<number, string>();
  const byCoord = new Map<string, string>();
  for (const p of planets) {
    const pid = finiteNum(p.planet_id, null);
    const name = String(p.name || "").trim();
    const ckey = normalizeCoordKey(p.coords);
    if (pid !== null && pid > 0 && name) byPid.set(pid, name);
    if (ckey && name) byCoord.set(ckey, name);
  }
  return { byPid, byCoord };
}

function resolveTargetName(
  explicitName: string,
  targetCoords: string,
  targetPids: readonly number[],
  nameMap: { byPid: Map<number, string>; byCoord: Map<string, string> }
): string {
  if (explicitName) return explicitName;
  const ckey = normalizeCoordKey(targetCoords);
  if (ckey && nameMap.byCoord.has(ckey)) return nameMap.byCoord.get(ckey) || "";
  for (const pid of targetPids) {
    if (nameMap.byPid.has(pid)) return nameMap.byPid.get(pid) || "";
  }
  return "";
}

export function buildIncomingAttackEntries(
  fleetAlerts: readonly FleetAlertItem[] | null | undefined,
  history: readonly HostileAttackHistoryItem[] | null | undefined,
  planets: readonly PlanetData[],
  nowEpochSec: number
): IncomingAttackEntry[] {
  const nameMap = resolvePlanetNameMap(planets);
  const byKey = new Map<string, IncomingAttackEntry>();

  for (const raw of history || []) {
    if (!raw || typeof raw !== "object") continue;
    const key = String(raw.alert_key || "").trim() || `hist:${byKey.size}`;
    const pids = Array.isArray(raw.target_pids)
      ? raw.target_pids
          .map((x) => finiteNum(x, null))
          .filter((n): n is number => n !== null && n > 0)
      : [];
    const targetCoords = String(raw.target_coords || "").trim();
    const status = normalizeStatus(raw.status, raw.outcome);
    byKey.set(key, {
      key,
      status,
      mission: normalizeAlertMission(raw.mission),
      attacker: String(raw.attacker || "").trim() || "Unknown attacker",
      attackerId: finiteNum(raw.attacker_id, null),
      originCoords: String(raw.origin_coords || "").trim(),
      targetCoords,
      targetName: resolveTargetName("", targetCoords, pids, nameMap),
      targetPids: pids,
      shipsDetail: String(raw.ships_detail || "").trim(),
      firstSeenTs: finiteNum(raw.first_seen_ts, null),
      lastSeenTs: finiteNum(raw.last_seen_ts, null),
      arrivalTs: finiteNum(raw.arrival_ts, null),
      resolvedTs: finiteNum(raw.resolved_ts, null),
      outcome: String(raw.outcome || "").trim().toLowerCase(),
      rawText: "",
    });
  }

  const liveList = Array.isArray(fleetAlerts) ? fleetAlerts : [];
  liveList.forEach((alert, idx) => {
    if (!isHostileAttackAlert(alert)) return;
    const rawArr = finiteNum(alert.arrival_ts, null);
    const rawRem = finiteNum(alert.remaining_seconds, null);
    const arrivalTs =
      rawArr !== null && rawArr > 0
        ? rawArr
        : rawRem !== null && rawRem > 0
          ? nowEpochSec + rawRem
          : null;
    if (arrivalTs !== null && arrivalTs > 0 && arrivalTs <= nowEpochSec) return;

    const key = buildLiveAlertKey(alert, idx);
    const existing = byKey.get(key);
    const targetCoords = String(alert.target_coords || existing?.targetCoords || "").trim();
    const targetPids = existing?.targetPids ?? [];
    const explicitTargetName = String(alert.target_name || "").trim();
    const attacker =
      String(alert.attacker || "").trim() ||
      existing?.attacker ||
      String(alert.summary || alert.raw_text || "").trim() ||
      "Hostile fleet";

    byKey.set(key, {
      key,
      status: "active",
      mission: normalizeAlertMission(alert.mission),
      attacker,
      attackerId: finiteNum(alert.attacker_id, null) ?? existing?.attackerId ?? null,
      originCoords: String(alert.origin_coords || existing?.originCoords || "").trim(),
      targetCoords,
      targetName: resolveTargetName(explicitTargetName, targetCoords, targetPids, nameMap),
      targetPids,
      shipsDetail: String(alert.ships_detail || existing?.shipsDetail || "").trim(),
      firstSeenTs: existing?.firstSeenTs ?? nowEpochSec,
      lastSeenTs: nowEpochSec,
      arrivalTs: arrivalTs ?? existing?.arrivalTs ?? null,
      resolvedTs: null,
      outcome: "",
      rawText: String(alert.raw_text || alert.summary || "").trim(),
    });
  });

  const entries = Array.from(byKey.values());
  entries.sort((a, b) => {
    const aAct = a.status === "active" ? 0 : 1;
    const bAct = b.status === "active" ? 0 : 1;
    if (aAct !== bAct) return aAct - bAct;
    if (aAct === 0) {
      return (a.arrivalTs ?? 9e12) - (b.arrivalTs ?? 9e12);
    }
    const aRef = Math.max(a.resolvedTs ?? 0, a.firstSeenTs ?? 0, a.arrivalTs ?? 0);
    const bRef = Math.max(b.resolvedTs ?? 0, b.firstSeenTs ?? 0, b.arrivalTs ?? 0);
    return bRef - aRef;
  });
  return entries;
}

export function attackStatusBadgeLabel(entry: IncomingAttackEntry): string {
  if (entry.status === "active") return "ACTIVE";
  if (entry.status === "recalled") return "RECALLED";
  if (entry.status === "impacted") return "IMPACTED";
  if (entry.status === "expired") return "EXPIRED";
  if (entry.status === "detected") return "DETECTED";
  return (entry.outcome || "RESOLVED").toUpperCase();
}

export function attackStatusBadgeClass(entry: IncomingAttackEntry): string {
  if (entry.status === "active") return "dash-atk-status is-active";
  if (entry.status === "impacted") return "dash-atk-status is-impacted";
  if (entry.status === "recalled") return "dash-atk-status is-recalled";
  return "dash-atk-status";
}

export function formatAttackTargetLabel(entry: IncomingAttackEntry): string {
  if (entry.targetCoords && entry.targetName) {
    return `[${entry.targetCoords}] ${entry.targetName}`;
  }
  if (entry.targetCoords) return `[${entry.targetCoords}]`;
  if (entry.targetName) return entry.targetName;
  return "—";
}

export function indexActiveIncomingAttacksByPlanet(
  entries: readonly IncomingAttackEntry[],
  planets: readonly PlanetData[]
): Map<number, IncomingAttackEntry[]> {
  const byPid = new Map<number, IncomingAttackEntry[]>();
  const coordToPid = new Map<string, number>();
  for (const p of planets) {
    const pid = finiteNum(p.planet_id, null);
    const ckey = normalizeCoordKey(p.coords);
    if (pid !== null && pid > 0 && ckey) coordToPid.set(ckey, pid);
  }
  for (const entry of entries) {
    if (entry.status !== "active") continue;
    const matched = new Set<number>(entry.targetPids);
    const ckey = normalizeCoordKey(entry.targetCoords);
    if (ckey && coordToPid.has(ckey)) {
      matched.add(coordToPid.get(ckey)!);
    }
    for (const pid of matched) {
      const list = byPid.get(pid);
      if (list) list.push(entry);
      else byPid.set(pid, [entry]);
    }
  }
  return byPid;
}
