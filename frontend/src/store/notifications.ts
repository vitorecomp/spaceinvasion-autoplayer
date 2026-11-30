import { safeFiniteNumber } from "../api/httpClient";

export type NotificationSeverityTier = "info" | "warning" | "error";

const GATE_ACTION_CATEGORIES = new Set(["captcha_gate", "antibot", "login_gate"]);

export function isCaptchaGateCategory(category: unknown): boolean {
  const cat = String(category || "").trim().toLowerCase();
  return cat === "captcha_gate" || cat === "antibot";
}

export function isLoginGateCategory(category: unknown): boolean {
  return String(category || "").trim().toLowerCase() === "login_gate";
}

export function isGateActionCategory(category: unknown): boolean {
  const cat = String(category || "").trim().toLowerCase();
  return GATE_ACTION_CATEGORIES.has(cat);
}

/**
 * Return true only when a notification requires explicit operator action
 * (prefers server `requires_action` boolean when present, otherwise gate stop categories).
 */
export function needsOperatorAction(n: Record<string, any> | null | undefined): boolean {
  if (!n || typeof n !== "object") return false;
  if (typeof n.requires_action === "boolean") {
    return n.requires_action;
  }
  return isGateActionCategory(n.category);
}

export function normalizeNotifSeverityTier(severity: unknown): NotificationSeverityTier {
  const sev = String(severity || "").trim().toLowerCase();
  if (sev === "critical" || sev === "error") return "error";
  if (sev === "warning" || sev === "warn") return "warning";
  return "info";
}

export interface UnreadBellSummary {
  unreadCount: number;
  highestSeverity: NotificationSeverityTier;
  errorCount: number;
  warningCount: number;
  ariaLabel: string;
  title: string;
}

export function summarizeUnreadBell(
  unreadCountRaw: unknown,
  items: readonly Record<string, any>[] | null | undefined
): UnreadBellSummary {
  const unreadCount = Math.max(0, Math.round(safeFiniteNumber(unreadCountRaw, 0) ?? 0));
  const list = Array.isArray(items) ? items : [];
  let errorCount = 0;
  let warningCount = 0;
  for (const n of list) {
    if (!n || typeof n !== "object" || n.status !== "unread") continue;
    const tier = normalizeNotifSeverityTier(n.severity);
    if (tier === "error") errorCount += 1;
    else if (tier === "warning") warningCount += 1;
  }
  if (unreadCount <= 0) {
    return {
      unreadCount: 0,
      highestSeverity: "info",
      errorCount: 0,
      warningCount: 0,
      ariaLabel: "Open system notifications",
      title: "System notifications and validation alerts",
    };
  }
  const highestSeverity: NotificationSeverityTier =
    errorCount > 0 ? "error" : warningCount > 0 ? "warning" : "info";
  const parts = [`${unreadCount} unread`];
  if (errorCount > 0) {
    parts.push(`${errorCount} ${errorCount === 1 ? "error" : "errors"}`);
  } else if (warningCount > 0) {
    parts.push(`${warningCount} ${warningCount === 1 ? "warning" : "warnings"}`);
  }
  const detail = parts.join(", ");
  return {
    unreadCount,
    highestSeverity,
    errorCount,
    warningCount,
    ariaLabel: `Open system notifications (${detail})`,
    title: `System notifications: ${detail}`,
  };
}

function resolveNotifSortTs(n: Record<string, any>): number {
  if (n.status === "dismissed") {
    const resWhen = safeFiniteNumber(n.details?.resolution?.when, null);
    if (resWhen !== null) return resWhen;
    const ackTs = safeFiniteNumber(n.acknowledged_ts, null);
    if (ackTs !== null) return ackTs;
  }
  return (
    safeFiniteNumber(n.updated_ts, null) ??
    safeFiniteNumber(n.created_ts, null) ??
    0
  );
}

export function filterNotificationsForCenter(
  activeItems: readonly Record<string, any>[] | null | undefined,
  historyItems: readonly Record<string, any>[] | null | undefined,
  filter: string | null | undefined
): Record<string, any>[] {
  const actList = Array.isArray(activeItems) ? activeItems : [];
  if (filter === "dismissed") {
    const src = Array.isArray(historyItems) ? historyItems : actList;
    return src.filter((n) => Boolean(n && typeof n === "object" && n.status === "dismissed"));
  }
  if (filter === "unread") {
    return actList.filter((n) => Boolean(n && typeof n === "object" && n.status === "unread"));
  }
  return actList.filter((n) => Boolean(n && typeof n === "object" && n.status !== "dismissed"));
}

export function sortNotificationsForCenter(
  items: readonly Record<string, any>[] | null | undefined
): Record<string, any>[] {
  if (!Array.isArray(items)) return [];
  const valid = items.filter((n) => Boolean(n && typeof n === "object"));
  return [...valid].sort((a, b) => {
    const aPinned = a.status === "unread" && needsOperatorAction(a);
    const bPinned = b.status === "unread" && needsOperatorAction(b);
    if (aPinned !== bPinned) return aPinned ? -1 : 1;
    const tsDiff = resolveNotifSortTs(b) - resolveNotifSortTs(a);
    if (tsDiff !== 0) return tsDiff;
    return (safeFiniteNumber(b.id, 0) ?? 0) - (safeFiniteNumber(a.id, 0) ?? 0);
  });
}
