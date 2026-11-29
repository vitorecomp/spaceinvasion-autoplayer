import type { DashboardPayload, InstanceEntryData, InstanceMetaData } from "../types/api";

const DEFAULT_DOCUMENT_TITLE = "SpaceInvasion Control — Tactical Operations Console";
const SHORT_DOCUMENT_TITLE = "SpaceInvasion Control";

function parseValidPort(raw: unknown): string {
  const num = Number(raw || 0);
  if (Number.isFinite(num) && num >= 1 && num <= 65535) {
    return String(Math.round(num));
  }
  return "";
}

function readViteEnvPort(key: "VITE_NOVNC_PORT" | "VITE_API_PORT"): string {
  try {
    const env = (import.meta as unknown as { env?: Record<string, unknown> })?.env;
    return parseValidPort(env?.[key]);
  } catch {
    return "";
  }
}

export function resolveNovncPortLabel(
  novncUrl: string | null | undefined,
  instanceMeta?: InstanceMetaData | null
): string {
  const metaPort = parseValidPort(instanceMeta?.novnc_port);
  if (metaPort) return metaPort;
  const raw = String(novncUrl || "").trim();
  if (raw) {
    try {
      const parsed = new URL(raw);
      if (parsed.port) return parsed.port;
    } catch {
      // Ignore malformed URLs and continue to env fallback.
    }
  }
  return readViteEnvPort("VITE_NOVNC_PORT");
}

export function resolveApiPortLabel(instanceMeta?: InstanceMetaData | null): string {
  const metaPort = parseValidPort(instanceMeta?.api_port);
  if (metaPort) return metaPort;
  const envPort = readViteEnvPort("VITE_API_PORT");
  if (envPort) return envPort;
  if (typeof window !== "undefined" && window.location?.port) {
    const winPort = String(window.location.port).trim();
    const matched = instanceMeta?.instances?.find(
      (entry) => parseValidPort(entry.frontend_port) === winPort
    );
    const matchedApi = parseValidPort(matched?.api_port);
    if (matchedApi) return matchedApi;
    if (/^517\d+$/.test(winPort)) {
      return "";
    }
    return winPort;
  }
  return "";
}

export function formatInstanceUniverseLabel(
  dashboard: DashboardPayload | null | undefined
): string {
  const gs = dashboard?.state || {};
  const meta = dashboard?.instance_meta || null;
  const uid = gs.universe_id || meta?.universe_id || null;
  const uidTag = uid ? `U${uid}` : "U—";
  const nick = gs.nickname || (dashboard ? "COMMANDER" : "SpaceInvasion");
  const base = `${uidTag} · ${nick}`;
  if (!meta) return base;
  const inst = String(meta.instance || "").trim();
  const uni = String(meta.universe || "").trim();
  const multiCount = Array.isArray(meta.instances) ? meta.instances.length : 0;
  if ((!inst || inst === "default") && multiCount <= 1 && !uni) {
    return base;
  }
  const tagParts = [inst && inst !== "default" ? inst : uni || inst || "default"];
  if (inst && inst !== "default" && uni) {
    tagParts.push(uni);
  }
  return `[${tagParts.join(" · ")}] ${base}`;
}

export function formatDocumentTitle(dashboard: DashboardPayload | null | undefined): string {
  const meta = dashboard?.instance_meta || null;
  if (!meta) return DEFAULT_DOCUMENT_TITLE;
  const inst = String(meta.instance || "").trim();
  const uni = String(meta.universe || "").trim();
  const multiCount = Array.isArray(meta.instances) ? meta.instances.length : 0;
  if ((!inst || inst === "default") && multiCount <= 1 && !uni) {
    return DEFAULT_DOCUMENT_TITLE;
  }
  const uid = dashboard?.state?.universe_id || meta.universe_id || null;
  const parts: string[] = [];
  if (inst && inst !== "default") parts.push(inst);
  if (uni) parts.push(uni);
  if (uid) parts.push(`U${uid}`);
  if (parts.length === 0) return DEFAULT_DOCUMENT_TITLE;
  return `[${parts.join(" · ")}] ${SHORT_DOCUMENT_TITLE}`;
}

export function resolveInstanceSwitchHref(entry: InstanceEntryData): string {
  const winPort = typeof window !== "undefined" ? String(window.location?.port || "") : "";
  const preferVite = winPort.startsWith("517");
  if (preferVite && entry.frontend_url) return entry.frontend_url;
  return entry.console_url || entry.frontend_url || "";
}

export function formatDashboardHeaderTags(
  dashboard: DashboardPayload | null | undefined,
  planetCount: number
): { colonyCountTag: string; matrixAccountLine: string } {
  if (!dashboard) return { colonyCountTag: "--", matrixAccountLine: "CMD // STANDBY" };
  const gs = dashboard.state || {};
  const uid = gs.universe_id || dashboard.instance_meta?.universe_id;
  const dbg = Number(dashboard.health?.debug_port || 0);
  const novncUrl =
    dashboard.novnc_url || dashboard.health?.novnc_url || dashboard.bot_control?.novnc_url;
  const novnc = resolveNovncPortLabel(novncUrl, dashboard.instance_meta);
  const portTag =
    Number.isFinite(dbg) && dbg > 0 ? ` · :${Math.round(dbg)}` : novnc ? ` · noVNC :${novnc}` : "";
  return {
    colonyCountTag: `${String(planetCount).padStart(2, "0")}-${uid ? String(uid) : "—"}`,
    matrixAccountLine: `CMD // ${gs.nickname || "OPERATOR"}${portTag}`,
  };
}
