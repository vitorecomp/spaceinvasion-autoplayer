import type {
  AdventCalendarStatusPayload,
  AlienStatusData,
  ChristmasEventStatusPayload,
  DashboardPayload,
  EventCalendarData,
  EventCalendarEntryData,
  GoldShopStatusPayload,
  LootRecycleBucket,
  PlannedActionData,
  QueueJobData,
  SpacePassStatusPayload,
  SpacePassTaskPayload,
} from "../../types/api";
import { finiteNum, fmtHms, fmtInt, fmtShortDateTime, formatNotifAge } from "../../utils/formatters";
import { deriveSpecialEventsForDashboard, type DashboardSpecialEventItem } from "../dashboard/dashboardDerivations";
import { cleanQueueJobTitle, isOngoingFleetFlight } from "../operations/planActions";

export type EventTabKey =
  | "treasure_chests"
  | "christmas"
  | "advent"
  | "space_pass"
  | "alien"
  | "spacia_raid"
  | "rubblefields"
  | "special";

export interface EventTabMeta {
  readonly key: EventTabKey;
  readonly label: string;
  readonly shortLabel: string;
  readonly slugs: readonly string[];
}

export const EVENT_TABS: readonly EventTabMeta[] = [
  { key: "treasure_chests", label: "Treasure Chests", shortLabel: "CHESTS", slugs: ["treasure_chests", "treasure-chests", "treasure_hunt", "gold_shop"] },
  { key: "christmas", label: "Christmas", shortLabel: "XMAS", slugs: ["christmas", "christmas_event", "santa", "gift_o_mat"] },
  { key: "advent", label: "Advent", shortLabel: "ADVENT", slugs: ["advent", "advent_calendar"] },
  { key: "space_pass", label: "Space Pass", shortLabel: "PASS", slugs: ["space_pass"] },
  { key: "alien", label: "Alien Waves", shortLabel: "ALIEN", slugs: ["alien", "alien_wave", "alien_waves"] },
  { key: "spacia_raid", label: "Spacia-Raid", shortLabel: "SPACIA", slugs: ["spacia_raid", "spacia-raid", "spacia"] },
  { key: "rubblefields", label: "Rubblefields", shortLabel: "RUBBLE", slugs: ["rubblefields", "rubble_fields", "rubble"] },
  { key: "special", label: "Special & Calendar", shortLabel: "CAL", slugs: ["special", "calendar", "transmitter"] },
];

const VALID_EVENT_TAB_SET = new Set<string>(EVENT_TABS.map((t) => t.key));

export function normalizeEventTab(raw: unknown): EventTabKey | "" {
  const s = String(raw || "").trim().toLowerCase();
  return VALID_EVENT_TAB_SET.has(s) ? (s as EventTabKey) : "";
}

function normSlug(raw: unknown): string {
  return String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

export function resolveEventTabForCalendarSlug(slugOrName: unknown): EventTabKey | null {
  const n = normSlug(slugOrName);
  if (!n) return null;
  for (const tab of EVENT_TABS) {
    if (tab.slugs.some((s) => normSlug(s) === n || n.includes(normSlug(s)))) {
      return tab.key;
    }
  }
  return null;
}

export function findCalendarEntry(
  cal: EventCalendarData | null | undefined,
  slugCandidates: readonly string[]
): EventCalendarEntryData | null {
  if (!cal) return null;
  const targets = new Set(slugCandidates.map(normSlug));
  const entries = Array.isArray(cal.entries) ? cal.entries : [];
  for (const entry of entries) {
    const s = normSlug(entry?.slug);
    const n = normSlug(entry?.name);
    if (targets.has(s) || targets.has(n) || slugCandidates.some((c) => n.includes(normSlug(c)))) {
      return entry;
    }
  }
  const activeSlug = normSlug(cal.active_event);
  if (activeSlug && targets.has(activeSlug)) {
    return {
      slug: cal.active_event || "",
      name: cal.active_name || cal.active_event || "",
      start_date: cal.active_start ?? null,
      end_date: cal.active_end ?? null,
      active: true,
      boost: Boolean(cal.has_boost),
    };
  }
  return null;
}

export function formatCalendarWindowText(entry: EventCalendarEntryData | null): string {
  if (!entry) return "No scheduled window";
  if (entry.start_date && entry.end_date) {
    return entry.start_date === entry.end_date
      ? entry.start_date
      : `${entry.start_date} → ${entry.end_date}`;
  }
  return entry.start_date || entry.end_date || "Dates pending";
}

export function computeLiveRemainingSeconds(
  readTs: unknown,
  baseSeconds: unknown,
  nowEpochSec: number
): number | null {
  const sec = finiteNum(baseSeconds, null);
  if (sec === null) return null;
  const base = Math.max(0, sec);
  const ts = finiteNum(readTs, 0);
  if (ts > 0 && nowEpochSec > 0) {
    return Math.max(0, Math.round(ts + base - nowEpochSec));
  }
  return Math.round(base);
}

export function computeDeadlineRemainingSeconds(targetTs: unknown, nowEpochSec: number): number | null {
  const ts = finiteNum(targetTs, 0);
  if (ts <= 0) return null;
  const ref = nowEpochSec > 0 ? nowEpochSec : Math.floor(Date.now() / 1000);
  return Math.max(0, Math.round(ts - ref));
}

export function fmtCountdownOrDash(remSec: number | null): string {
  if (remSec === null) return "—";
  if (remSec <= 0) return "Ready / 00:00:00";
  return fmtHms(remSec);
}

export function fmtTsWithAge(tsVal: unknown, nowEpochSec: number): string {
  const ts = finiteNum(tsVal, 0);
  if (ts <= 0) return "Never";
  return `${fmtShortDateTime(ts)} (${formatNotifAge(ts, nowEpochSec)})`;
}

export function findSpacePassTasksForEvent(
  sp: SpacePassStatusPayload | null | undefined,
  patterns: readonly string[]
): SpacePassTaskPayload[] {
  const tasks = Array.isArray(sp?.tasks) ? sp!.tasks : [];
  const lowerPats = patterns.map((p) => p.toLowerCase());
  return tasks.filter((t) => {
    const hay = `${t?.name || ""} ${t?.description || ""} ${t?.period || ""}`.toLowerCase();
    return lowerPats.some((p) => hay.includes(p));
  });
}

export function formatSpacePassTaskStatus(task: SpacePassTaskPayload): {
  label: "CLAIMED" | "DONE" | "ACTIVE" | "UPCOMING";
  tone: "mint" | "cyan" | "amber" | "muted";
} {
  if (task.free_collected) return { label: "CLAIMED", tone: "mint" };
  const done = Math.max(0, finiteNum(task.done, 0) ?? 0);
  const goal = finiteNum(task.goal, null);
  if (goal !== null && goal > 0 && done >= goal) return { label: "DONE", tone: "mint" };
  if (done > 0) return { label: "ACTIVE", tone: "cyan" };
  return { label: "UPCOMING", tone: "muted" };
}

export function getEffectiveGoldShop(dashboard: DashboardPayload | null | undefined): GoldShopStatusPayload | null {
  return dashboard?.gold_shop || dashboard?.bot_control?.gold_shop || null;
}

export function getEffectiveAdventCalendar(
  dashboard: DashboardPayload | null | undefined
): AdventCalendarStatusPayload | null {
  return dashboard?.advent_calendar || dashboard?.bot_control?.advent_calendar || null;
}

export function isForbiddenGoldOffer(offer: { forbidden?: boolean; name?: string }): boolean {
  return Boolean(offer.forbidden) || /planet\s*move/i.test(String(offer.name || ""));
}

export function hasChristmasSignal(xmas: ChristmasEventStatusPayload | null | undefined): boolean {
  if (!xmas) return false;
  const giftSum =
    (xmas.gifts?.green ?? 0) +
    (xmas.gifts?.blue ?? 0) +
    (xmas.gifts?.yellow ?? 0) +
    (xmas.gifts?.red ?? 0);
  const gomState = String(xmas.gift_o_mat?.state || "unknown").toLowerCase();
  return Boolean(
    xmas.due ||
      (xmas.gifts_seen_ts ?? 0) > 0 ||
      (xmas.shop_last_seen_ts ?? 0) > 0 ||
      giftSum > 0 ||
      (xmas.treasure_hunt?.weekly_max ?? 0) > 0 ||
      (xmas.global_collect?.max_amount ?? 0) > 0 ||
      (xmas.offers?.length ?? 0) > 0 ||
      gomState === "running" ||
      gomState === "ready" ||
      gomState === "idle"
  );
}

export function isEventTabActive(
  key: EventTabKey,
  dashboard: DashboardPayload | null | undefined,
  nowEpochSec: number
): boolean {
  if (!dashboard) return false;
  const cal = dashboard.universe_status?.event_calendar;
  const gold = getEffectiveGoldShop(dashboard);
  const xmas = dashboard.christmas_event;
  const adv = getEffectiveAdventCalendar(dashboard);
  const sp = dashboard.space_pass_status;
  const alien = dashboard.alien_status;
  const tm = dashboard.transmitter_status;

  switch (key) {
    case "treasure_chests": {
      const entry = findCalendarEntry(cal, EVENT_TABS[0].slugs);
      return Boolean(entry?.active || (gold?.unopened_chests ?? 0) > 0 || (gold?.treasure_hunt?.max ?? 0) > 0);
    }
    case "christmas": {
      const entry = findCalendarEntry(cal, EVENT_TABS[1].slugs);
      const specials = deriveSpecialEventsForDashboard(cal, nowEpochSec);
      const xmasSpec = specials.some((s) => s.active && /xmas|christmas|santa|gift/i.test(s.name));
      return Boolean(entry?.active || xmasSpec || hasChristmasSignal(xmas));
    }
    case "advent": {
      const openable = Array.isArray(adv?.openable_doors) ? adv!.openable_doors! : [];
      const opened = new Set(Array.isArray(adv?.opened_doors) ? adv!.opened_doors! : []);
      const hasReadyDoor = openable.some((d) => !opened.has(d)) || adv?.pending_door != null;
      return Boolean(adv?.calendar_present || adv?.due || adv?.daily_login_bonus_present || hasReadyDoor);
    }
    case "space_pass": {
      const rem = computeLiveRemainingSeconds(sp?.read_ts, sp?.runtime?.seconds, nowEpochSec);
      return Boolean((rem !== null && rem > 0) || (Array.isArray(sp?.tasks) && sp!.tasks!.length > 0));
    }
    case "alien": {
      const rem = computeLiveRemainingSeconds(alien?.last_scan_ts, alien?.time_left_seconds, nowEpochSec);
      const entry = findCalendarEntry(cal, EVENT_TABS[4].slugs);
      return Boolean(alien?.wave_active || entry?.active || (rem !== null && rem > 0));
    }
    case "spacia_raid":
      return Boolean(findCalendarEntry(cal, EVENT_TABS[5].slugs)?.active);
    case "rubblefields":
      return Boolean(findCalendarEntry(cal, EVENT_TABS[6].slugs)?.active);
    case "special": {
      const specials = deriveSpecialEventsForDashboard(cal, nowEpochSec);
      const hasActiveSpecial = specials.some((s) => s.active);
      return Boolean(hasActiveSpecial || tm?.due || tm?.daily_bonus_available);
    }
  }
}

export function countActiveEvents(
  dashboard: DashboardPayload | null | undefined,
  nowEpochSec: number
): number {
  if (!dashboard) return 0;
  let count = 0;
  for (const tab of EVENT_TABS) {
    if (tab.key === "special") {
      const specials = deriveSpecialEventsForDashboard(dashboard.universe_status?.event_calendar, nowEpochSec);
      count += specials.filter((s) => s.active).length;
      continue;
    }
    if (isEventTabActive(tab.key, dashboard, nowEpochSec)) {
      count += 1;
    }
  }
  return count;
}

export function resolveDefaultEventTab(
  dashboard: DashboardPayload | null | undefined,
  nowEpochSec: number
): EventTabKey {
  for (const tab of EVENT_TABS) {
    if (isEventTabActive(tab.key, dashboard, nowEpochSec)) {
      return tab.key;
    }
  }
  return "treasure_chests";
}

export interface EventTabBadge {
  text: string;
  tone: "mint" | "cyan" | "amber" | "muted";
}

export function getEventTabBadge(
  key: EventTabKey,
  dashboard: DashboardPayload | null | undefined,
  nowEpochSec: number
): EventTabBadge {
  const cal = dashboard?.universe_status?.event_calendar;
  const gold = getEffectiveGoldShop(dashboard);
  const xmas = dashboard?.christmas_event;
  const adv = getEffectiveAdventCalendar(dashboard);
  const sp = dashboard?.space_pass_status;
  const alien = dashboard?.alien_status;
  const tm = dashboard?.transmitter_status;

  switch (key) {
    case "treasure_chests": {
      const cnt = gold?.treasure_hunt?.count ?? 0;
      const max = gold?.treasure_hunt?.max ?? 0;
      if (max > 0) return { text: `${cnt}/${max}`, tone: isEventTabActive(key, dashboard, nowEpochSec) ? "mint" : "cyan" };
      if ((gold?.unopened_chests ?? 0) > 0) return { text: `${gold!.unopened_chests} CHESTS`, tone: "amber" };
      return isEventTabActive(key, dashboard, nowEpochSec)
        ? { text: "ACTIVE", tone: "mint" }
        : { text: "IDLE", tone: "muted" };
    }
    case "christmas": {
      const cnt = xmas?.treasure_hunt?.weekly_count ?? 0;
      const max = xmas?.treasure_hunt?.weekly_max ?? 0;
      if (max > 0) return { text: `${cnt}/${max}`, tone: "mint" };
      const gom = String(xmas?.gift_o_mat?.state || "").toLowerCase();
      if (gom === "ready") return { text: "READY", tone: "amber" };
      if (gom === "running") return { text: "RUN", tone: "cyan" };
      return hasChristmasSignal(xmas) ? { text: "ACTIVE", tone: "mint" } : { text: "IDLE", tone: "muted" };
    }
    case "advent": {
      const opened = Array.isArray(adv?.opened_doors) ? adv!.opened_doors!.length : 0;
      if (adv?.due || adv?.pending_door != null) return { text: `${opened}/24`, tone: "amber" };
      if (opened > 0 || adv?.calendar_present) return { text: `${opened}/24`, tone: "mint" };
      return { text: "0/24", tone: "muted" };
    }
    case "space_pass": {
      const tasks = Array.isArray(sp?.tasks) ? sp!.tasks : [];
      if (tasks.length > 0) {
        const doneCnt = tasks.filter((t) => {
          const st = formatSpacePassTaskStatus(t).label;
          return st === "DONE" || st === "CLAIMED";
        }).length;
        return { text: `${doneCnt}/${tasks.length}`, tone: doneCnt > 0 ? "mint" : "cyan" };
      }
      return { text: "NONE", tone: "muted" };
    }
    case "alien": {
      if (alien?.attacks_max != null && alien.attacks_max > 0) {
        return {
          text: `${alien.attacks_used ?? 0}/${alien.attacks_max}`,
          tone: alien.wave_active ? "mint" : "cyan",
        };
      }
      return alien?.wave_active ? { text: "ACTIVE", tone: "mint" } : { text: "IDLE", tone: "muted" };
    }
    case "spacia_raid": {
      const spTasks = findSpacePassTasksForEvent(sp, ["spacia"]);
      if (spTasks.length > 0 && (spTasks[0].goal ?? 0) > 0) {
        return {
          text: `${spTasks[0].done ?? 0}/${spTasks[0].goal}`,
          tone: isEventTabActive(key, dashboard, nowEpochSec) ? "mint" : "cyan",
        };
      }
      const entry = findCalendarEntry(cal, EVENT_TABS[5].slugs);
      if (entry?.active) return { text: "ACTIVE", tone: "mint" };
      return entry ? { text: "UPCOMING", tone: "cyan" } : { text: "IDLE", tone: "muted" };
    }
    case "rubblefields": {
      const rbTasks = findSpacePassTasksForEvent(sp, ["rubble"]);
      if (rbTasks.length > 0 && (rbTasks[0].goal ?? 0) > 0) {
        return {
          text: `${rbTasks[0].done ?? 0}/${rbTasks[0].goal}`,
          tone: isEventTabActive(key, dashboard, nowEpochSec) ? "mint" : "cyan",
        };
      }
      const entry = findCalendarEntry(cal, EVENT_TABS[6].slugs);
      if (entry?.active) return { text: "ACTIVE", tone: "mint" };
      return entry ? { text: "UPCOMING", tone: "cyan" } : { text: "IDLE", tone: "muted" };
    }
    case "special": {
      const specials = deriveSpecialEventsForDashboard(cal, nowEpochSec);
      const actCnt = specials.filter((s) => s.active).length;
      if (actCnt > 0) return { text: `${actCnt} ACTIVE`, tone: "mint" };
      if (tm?.daily_bonus_available || tm?.due) return { text: "BONUS", tone: "amber" };
      return specials.length > 0 ? { text: `${specials.length} SCHED`, tone: "cyan" } : { text: "CAL", tone: "muted" };
    }
  }
}

export function partitionEventActionsAndQueues(
  dashboard: DashboardPayload | null | undefined,
  domain: "treasure_chests" | "spacia_raid" | "rubblefields"
): { activeQueues: QueueJobData[]; plannedActions: PlannedActionData[] } {
  const queues = Array.isArray(dashboard?.state?.active_queues) ? dashboard!.state!.active_queues! : [];
  const plan = Array.isArray(dashboard?.plan) ? dashboard!.plan! : [];

  const matchesQueue = (q: QueueJobData): boolean => {
    if (!isOngoingFleetFlight(q)) return false;
    const text = `${cleanQueueJobTitle(q)} ${q.detail || ""} ${q.name || ""}`.toLowerCase();
    if (domain === "treasure_chests") {
      return text.includes("event") || text.includes("chest") || text.includes("santa");
    }
    if (domain === "spacia_raid") {
      return text.includes("spacia") || (text.includes("attack") && !text.includes("alien"));
    }
    return text.includes("recyc") || text.includes("rubble") || text.includes("debris");
  };

  const matchesAction = (a: PlannedActionData): boolean => {
    const kind = String(a?.kind || "").toUpperCase();
    const text = `${a?.target_name || ""} ${a?.reason || ""}`.toLowerCase();
    if (domain === "treasure_chests") {
      return kind === "EVENT_FLIGHT" || text.includes("treasure") || text.includes("chest");
    }
    if (domain === "spacia_raid") {
      return (kind === "ATTACK" || kind === "SPY") && text.includes("spacia");
    }
    return kind === "RECYCLE";
  };

  return {
    activeQueues: queues.filter(matchesQueue),
    plannedActions: plan.filter(matchesAction),
  };
}

export function sumLootRecycleHourly(buckets: LootRecycleBucket[] | null | undefined): {
  stolenTotal: number;
  recycledTotal: number;
  attackCount: number;
  recycleCount: number;
  recycledPig: number;
  recycledMet: number;
  recycledKry: number;
  recycledSpi: number;
} {
  let stolenTotal = 0;
  let recycledTotal = 0;
  let attackCount = 0;
  let recycleCount = 0;
  let recycledPig = 0;
  let recycledMet = 0;
  let recycledKry = 0;
  let recycledSpi = 0;
  for (const b of buckets || []) {
    stolenTotal += Math.max(0, finiteNum(b?.stolen_total, 0) ?? 0);
    recycledTotal += Math.max(0, finiteNum(b?.recycled_total, 0) ?? 0);
    attackCount += Math.max(0, finiteNum(b?.attack_count, 0) ?? 0);
    recycleCount += Math.max(0, finiteNum(b?.recycle_count, 0) ?? 0);
    recycledPig += Math.max(0, finiteNum(b?.recycled_pig_iron, 0) ?? 0);
    recycledMet += Math.max(0, finiteNum(b?.recycled_metal, 0) ?? 0);
    recycledKry += Math.max(0, finiteNum(b?.recycled_kryptonite, 0) ?? 0);
    recycledSpi += Math.max(0, finiteNum(b?.recycled_spice, 0) ?? 0);
  }
  return {
    stolenTotal,
    recycledTotal,
    attackCount,
    recycleCount,
    recycledPig,
    recycledMet,
    recycledKry,
    recycledSpi,
  };
}

export function computeDaysUntilIso(isoDate: string | null | undefined, nowEpochSec: number): number | null {
  if (!isoDate || !/^\d{4}-\d{2}-\d{2}$/.test(isoDate)) return null;
  const endMs = Date.parse(`${isoDate}T23:59:59Z`);
  if (!Number.isFinite(endMs)) return null;
  const nowMs = (nowEpochSec > 0 ? nowEpochSec : Math.floor(Date.now() / 1000)) * 1000;
  return Math.max(0, Math.ceil((endMs - nowMs) / 86_400_000));
}

export function sortSpecialEventsForTab(
  cal: EventCalendarData | null | undefined,
  nowEpochSec: number
): DashboardSpecialEventItem[] {
  return deriveSpecialEventsForDashboard(cal, nowEpochSec);
}

export function formatOfferBoughtCell(
  boughtCountRaw: number | null | undefined,
  boughtOrdersRaw: number | null | undefined,
  options?: { forbidden?: boolean }
): string {
  const boughtCount = Math.max(0, Math.round(finiteNum(boughtCountRaw, 0) ?? 0));
  const boughtOrders = Math.max(0, Math.round(finiteNum(boughtOrdersRaw, 0) ?? 0));
  if (boughtCount === 0) {
    return options?.forbidden ? "—" : "0";
  }
  if (boughtOrders > 0 && boughtOrders !== boughtCount) {
    return `${fmtInt(boughtCount)} (${fmtInt(boughtOrders)}\u00d7)`;
  }
  return fmtInt(boughtCount);
}

export function formatOfferBoughtTitle(
  boughtCountRaw: number | null | undefined,
  boughtOrdersRaw: number | null | undefined,
  spentCostRaw: number | null | undefined,
  costUnitLabel: string,
  options?: { forbidden?: boolean }
): string {
  const boughtCount = Math.max(0, Math.round(finiteNum(boughtCountRaw, 0) ?? 0));
  const boughtOrders = Math.max(0, Math.round(finiteNum(boughtOrdersRaw, 0) ?? 0));
  const spentCost = Math.max(0, Math.round(finiteNum(spentCostRaw, 0) ?? 0));
  if (boughtCount === 0) {
    return options?.forbidden
      ? "Forbidden offer — purchases blocked"
      : `0 item(s) bought · 0 ${costUnitLabel} spent`;
  }
  const ordersPart = boughtOrders > 0 ? ` across ${fmtInt(boughtOrders)} purchase(s)` : "";
  return `${fmtInt(boughtCount)} item(s) bought${ordersPart} · ${fmtInt(spentCost)} ${costUnitLabel} spent`;
}
