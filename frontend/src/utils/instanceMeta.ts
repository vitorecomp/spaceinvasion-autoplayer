import type { DashboardPayload, InstanceEntryData, InstanceMetaData } from "../types/api";

const DEFAULT_DOCUMENT_TITLE = "SpaceInvasion Control — Tactical Operations Console";
const SHORT_DOCUMENT_TITLE = "SpaceInvasion Control";

export function resolveNovncPortLabel(
  novncUrl: string | null | undefined,
  instanceMeta?: InstanceMetaData | null
): string {
  const metaPort = Number(instanceMeta?.novnc_port || 0);
  if (Number.isFinite(metaPort) && metaPort >= 1 && metaPort <= 65535) {
    return String(Math.round(metaPort));
  }
  const raw = String(novncUrl || "").trim();
  if (raw) {
    try {
      const parsed = new URL(raw);
      if (parsed.port) return parsed.port;
    } catch {
      // Ignore malformed URLs and fall back to default port.
    }
  }
  return "7900";
}

export function resolveApiPortLabel(instanceMeta?: InstanceMetaData | null): string {
  const metaPort = Number(instanceMeta?.api_port || 0);
  if (Number.isFinite(metaPort) && metaPort >= 1 && metaPort <= 65535) {
    return String(Math.round(metaPort));
  }
  if (typeof window !== "undefined" && window.location?.port) {
    return window.location.port === "5173" ? "8787" : window.location.port;
  }
  return "8787";
}

export function formatInstanceUniverseLabel(
  dashboard: DashboardPayload | null | undefined
): string {
  const gs = dashboard?.state || {};
  const meta = dashboard?.instance_meta || null;
  const uid = gs.universe_id || meta?.universe_id || 31;
  const nick = gs.nickname || "COMMANDER";
  const base = dashboard ? `U${uid} · ${nick}` : `U${uid} · COMMANDER`;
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
  const uid = dashboard?.state?.universe_id || meta.universe_id || 31;
  const parts: string[] = [];
  if (inst && inst !== "default") parts.push(inst);
  if (uni) parts.push(uni);
  parts.push(`U${uid}`);
  return `[${parts.join(" · ")}] ${SHORT_DOCUMENT_TITLE}`;
}

export function resolveInstanceSwitchHref(entry: InstanceEntryData): string {
  const winPort = typeof window !== "undefined" ? String(window.location?.port || "") : "";
  const preferVite = winPort.startsWith("517");
  if (preferVite && entry.frontend_url) return entry.frontend_url;
  return entry.console_url || entry.frontend_url || "";
}
