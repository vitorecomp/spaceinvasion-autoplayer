import { safeFiniteNumber } from "../api/httpClient";
import type { GateLedgerEventData } from "../types/api";

export function formatGateAge(tsVal: unknown): string {
  const ts = safeFiniteNumber(tsVal, 0) ?? 0;
  if (ts <= 0) return "—";
  const sec = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${sec % 60}s ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m ago`;
  return `${Math.floor(sec / 86400)}d ago`;
}

export function formatGateDuration(secondsVal: unknown): string {
  if (secondsVal == null) return "First recorded";
  const total = safeFiniteNumber(secondsVal, null);
  if (total === null) return "First recorded";
  const sec = Math.max(0, Math.round(total));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${sec % 60}s`;
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return `${h}h ${m}m`;
}

export function formatGateActionKinds(kinds: unknown): string {
  if (!Array.isArray(kinds) || kinds.length === 0) return "None";
  return kinds.map((k) => String(k || "")).filter(Boolean).join(" → ") || "None";
}

export function normalizeGateEntry(raw: GateLedgerEventData | null | undefined): GateLedgerEventData | null {
  if (!raw || typeof raw !== "object") return null;
  const ts = safeFiniteNumber(raw.ts, 0) ?? 0;
  if (ts <= 0 && !raw.message && !raw.command_kind && !raw.requested_page) return null;
  return raw;
}
