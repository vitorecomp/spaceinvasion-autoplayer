import { finiteNum, fmtInt } from "../../utils/formatters";

export type RankingTabKey = "progression" | "milestones" | "watch" | "records";
export type GranularityKey = "day" | "week" | "month";
export type ChartScaleMode = "linear" | "log";
export type LedgerScopeFilter = "all" | "past" | "future";

export interface RankingTabDef {
  key: RankingTabKey;
  label: string;
}

export const RANKING_TABS: readonly RankingTabDef[] = [
  { key: "progression", label: "Progression & Forecast" },
  { key: "milestones", label: "Milestones & Horizons" },
  { key: "watch", label: "Rank Watch" },
  { key: "records", label: "Universe Records" },
];

export const HORIZON_OPTIONS_BY_GRANULARITY: Record<
  GranularityKey,
  readonly { value: number; label: string }[]
> = {
  day: [
    { value: 30, label: "30d" },
    { value: 90, label: "90d" },
    { value: 180, label: "180d" },
    { value: 294, label: "294d" },
    { value: 364, label: "364d" },
  ],
  week: [
    { value: 12, label: "12w" },
    { value: 26, label: "26w" },
    { value: 42, label: "42w" },
    { value: 52, label: "52w" },
  ],
  month: [
    { value: 6, label: "6m" },
    { value: 12, label: "12m" },
  ],
};

export const DEFAULT_HORIZON_BY_GRANULARITY: Record<GranularityKey, number> = {
  day: 294,
  week: 42,
  month: 12,
};

export interface AttackZoneDef {
  zone: number;
  label: string;
  minPts: number;
  maxPts: number | null;
}

export const ATTACK_ZONE_BANDS: readonly AttackZoneDef[] = [
  { zone: 1, label: "AZ 1", minPts: 0, maxPts: 1_000 },
  { zone: 2, label: "AZ 2", minPts: 1_000, maxPts: 5_000 },
  { zone: 3, label: "AZ 3", minPts: 5_000, maxPts: 25_000 },
  { zone: 4, label: "AZ 4", minPts: 25_000, maxPts: 50_000 },
  { zone: 5, label: "AZ 5", minPts: 50_000, maxPts: 100_000 },
  { zone: 6, label: "AZ 6", minPts: 100_000, maxPts: 250_000 },
  { zone: 7, label: "AZ 7", minPts: 250_000, maxPts: 500_000 },
  { zone: 8, label: "AZ 8", minPts: 500_000, maxPts: 1_000_000 },
  { zone: 9, label: "AZ 9", minPts: 1_000_000, maxPts: 2_500_000 },
  { zone: 10, label: "AZ 10", minPts: 2_500_000, maxPts: 5_000_000 },
  { zone: 11, label: "AZ 11", minPts: 5_000_000, maxPts: 10_000_000 },
  { zone: 12, label: "AZ 12", minPts: 10_000_000, maxPts: 20_000_000 },
  { zone: 13, label: "AZ 13", minPts: 20_000_000, maxPts: 35_000_000 },
  { zone: 14, label: "AZ 14", minPts: 35_000_000, maxPts: 50_000_000 },
  { zone: 15, label: "AZ 15", minPts: 50_000_000, maxPts: 75_000_000 },
  { zone: 16, label: "AZ 16", minPts: 75_000_000, maxPts: 100_000_000 },
  { zone: 17, label: "AZ 17", minPts: 100_000_000, maxPts: 250_000_000 },
  { zone: 18, label: "AZ 18", minPts: 250_000_000, maxPts: 1_000_000_000 },
  { zone: 19, label: "AZ 19", minPts: 1_000_000_000, maxPts: 5_000_000_000 },
  { zone: 20, label: "AZ 20", minPts: 5_000_000_000, maxPts: null },
];

export interface ProgressionBucket {
  key: string;
  label: string;
  short_label: string;
  start_day: string;
  end_day: string;
  offset: number;
  kind: "past" | "current" | "future";
  actual_points: number | null;
  actual_delta: number | null;
  actual_rank: number | null;
  rank_delta: number | null;
  steady_points: number | null;
  steady_delta: number | null;
  compound_points: number | null;
  compound_delta: number | null;
  az_label: string;
  steady_az: string | null;
  speedup_factor: number | null;
  pts_per_day: number | null;
  est_rank: number | null;
  planets: number | null;
}

export interface LongHorizonRow {
  key: string;
  label: string;
  days: number;
  date_utc: string;
  steady_points: number;
  steady_delta: number;
  steady_az: string;
  compound_points: number;
  compound_delta: number;
  compound_az: string;
  compound_speedup: number;
}

export interface AzLadderRow {
  zone: number;
  label: string;
  target_points: number;
  missing_points: number;
  progress_pct: number;
  steady_eta: string;
  steady_date: string | null;
  compound_eta: string;
  compound_date: string | null;
}

export interface ProgressionSummary {
  first_observed_ts: number | null;
  now_ts: number;
  observed_days: number;
  observed_weeks: number;
  observed_months: number;
  forecast_days: number;
  forecast_weeks: number;
  forecast_months: number;
  baseline_points: number;
  steady_pts_per_hr: number;
  observed_pts_per_hr_7d: number | null;
  speedup_factor: number;
  speed_bonus_modeled: boolean;
  w42_steady_points: number;
  w42_compound_points: number;
  w42_steady_az: string;
  w42_compound_az: string;
  w52_steady_points: number;
  w52_compound_points: number;
  w52_steady_az: string;
  w52_compound_az: string;
}

export interface RankingProgression {
  summary: ProgressionSummary;
  daily: ProgressionBucket[];
  weekly: ProgressionBucket[];
  monthly: ProgressionBucket[];
  long_horizons: LongHorizonRow[];
  az_ladder: AzLadderRow[];
  synthesized: boolean;
}

export function normalizeRankingTab(raw: unknown): RankingTabKey | null {
  if (typeof raw !== "string") return null;
  const val = raw.trim().toLowerCase();
  if (val === "progression" || val === "milestones" || val === "watch" || val === "records") {
    return val;
  }
  return null;
}

export function attackZoneForPoints(points: number): AttackZoneDef {
  const safePts = finiteNum(points, 0);
  if (safePts < 0) return ATTACK_ZONE_BANDS[0];
  for (let i = ATTACK_ZONE_BANDS.length - 1; i >= 0; i -= 1) {
    if (safePts >= ATTACK_ZONE_BANDS[i].minPts) {
      return ATTACK_ZONE_BANDS[i];
    }
  }
  return ATTACK_ZONE_BANDS[0];
}

export function cleanSignedZero(val: number, threshold = 1e-9): number {
  return Math.abs(val) < threshold ? 0 : val;
}

export function fmtCompactPts(val: unknown): string {
  const n = finiteNum(val, null);
  if (n === null) return "—";
  const c = cleanSignedZero(n, 0.05);
  const absN = Math.abs(c);
  if (absN >= 1e9) return `${(c / 1e9).toFixed(2)}B`;
  if (absN >= 1e6) return `${(c / 1e6).toFixed(2)}M`;
  if (absN >= 1e4) return `${(c / 1e3).toFixed(1)}k`;
  if (absN >= 100 || Number.isInteger(c)) return fmtInt(Math.round(c));
  return c.toFixed(1);
}

export function fmtSignedCompact(val: unknown): string {
  const n = finiteNum(val, null);
  if (n === null) return "—";
  const c = cleanSignedZero(n, 0.05);
  const sign = c >= 0 ? "+" : "-";
  const absN = Math.abs(c);
  if (absN >= 1e9) return `${sign}${(absN / 1e9).toFixed(2)}B`;
  if (absN >= 1e6) return `${sign}${(absN / 1e6).toFixed(2)}M`;
  if (absN >= 1e4) return `${sign}${(absN / 1e3).toFixed(1)}k`;
  if (absN >= 100 || Number.isInteger(c)) return `${c >= 0 ? "+" : ""}${fmtInt(Math.round(c))}`;
  return `${c >= 0 ? "+" : ""}${c.toFixed(1)}`;
}

export function fmtSignedInt(val: unknown): string {
  const n = finiteNum(val, null);
  if (n === null) return "—";
  const rounded = Math.round(n);
  const clean = rounded === 0 ? 0 : rounded;
  return `${clean >= 0 ? "+" : ""}${fmtInt(clean)}`;
}

export function fmtPtsFull(val: unknown): string {
  const n = finiteNum(val, null);
  if (n === null) return "—";
  const clean = cleanSignedZero(n, 0.05);
  if (Math.abs(clean) >= 100) return fmtInt(Math.round(clean));
  return Number.isInteger(clean) ? fmtInt(clean) : clean.toFixed(1);
}

export function fmtSpeedup(val: unknown): string {
  const n = finiteNum(val, null);
  if (n === null || n <= 0) return "—";
  return Number.isInteger(n) ? `x${fmtInt(n)}` : `x${n.toFixed(1)}`;
}

export function formatDateSpan(b: ProgressionBucket): string {
  if (!b.start_day) return "—";
  if (!b.end_day || b.end_day === b.start_day) return b.start_day;
  return `${b.start_day} .. ${b.end_day}`;
}

export function fmtEtaDays(days: number | null): string {
  if (days === null || !Number.isFinite(days)) return "—";
  const safe = Math.max(0, days);
  if (safe < 1) {
    const hrs = Math.max(1, Math.round(safe * 24));
    return `${hrs}h`;
  }
  const totalDays = Math.round(safe);
  if (totalDays >= 365) {
    const yrs = Math.floor(totalDays / 365);
    const remDays = totalDays % 365;
    return remDays > 0 ? `${yrs}y ${remDays}d` : `${yrs}y`;
  }
  return `${totalDays}d`;
}

function isoDateFromSec(epochSec: number): string {
  const d = new Date(epochSec * 1000);
  if (Number.isNaN(d.getTime())) return "1970-01-01";
  return d.toISOString().slice(0, 10);
}

function shortMonthDay(epochSec: number): string {
  const d = new Date(epochSec * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleDateString("en-US", { month: "short", day: "2-digit", timeZone: "UTC" });
}

function shortMonthYear(epochSec: number): string {
  const d = new Date(epochSec * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  const m = d.toLocaleDateString("en-US", { month: "short", timeZone: "UTC" });
  const yy = String(d.getUTCFullYear()).slice(-2);
  return `${m} '${yy}`;
}

function isoWeekInfo(epochSec: number): { year: number; week: number } {
  const d = new Date(epochSec * 1000);
  const utc = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
  const dayNum = utc.getUTCDay() || 7;
  utc.setUTCDate(utc.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(utc.getUTCFullYear(), 0, 1));
  const week = Math.ceil(((utc.getTime() - yearStart.getTime()) / 86_400_000 + 1) / 7);
  return { year: utc.getUTCFullYear(), week };
}

function sanitizeBucket(raw: Record<string, any>, fallbackOffset: number): ProgressionBucket {
  const offset = Math.round(finiteNum(raw.offset, fallbackOffset));
  const rawKind = String(raw.kind || "");
  const kind: "past" | "current" | "future" =
    rawKind === "past" || rawKind === "current" || rawKind === "future"
      ? rawKind
      : offset < 0
        ? "past"
        : offset === 0
          ? "current"
          : "future";
  const actualPts = finiteNum(raw.actual_points, null);
  const compoundPts = finiteNum(raw.compound_points, null);
  const steadyPts = finiteNum(raw.steady_points, null);
  const fallbackAz = attackZoneForPoints(actualPts ?? compoundPts ?? steadyPts ?? 0).label;
  return {
    key: String(raw.key || `b_${offset}`),
    label: String(raw.label || raw.short_label || `Period ${offset}`),
    short_label: String(raw.short_label || raw.key || `P${offset}`),
    start_day: String(raw.start_day || ""),
    end_day: String(raw.end_day || ""),
    offset,
    kind,
    actual_points: actualPts,
    actual_delta: finiteNum(raw.actual_delta, null),
    actual_rank: finiteNum(raw.actual_rank, null),
    rank_delta: finiteNum(raw.rank_delta, null),
    steady_points: steadyPts,
    steady_delta: finiteNum(raw.steady_delta, null),
    compound_points: compoundPts,
    compound_delta: finiteNum(raw.compound_delta, null),
    az_label: String(raw.az_label || fallbackAz),
    steady_az: raw.steady_az != null ? String(raw.steady_az) : null,
    speedup_factor: finiteNum(raw.speedup_factor, null),
    pts_per_day: finiteNum(raw.pts_per_day, null),
    est_rank: finiteNum(raw.est_rank, null),
    planets: finiteNum(raw.planets, null),
  };
}

function synthesizeFallbackProgression(rnk: Record<string, any> | null | undefined): RankingProgression {
  const cur = rnk?.current || {};
  const rates = rnk?.rates || {};
  const trend = rnk?.observed_trend || {};

  const nowSec = Math.floor(Date.now() / 1000);
  const todayMidnightSec = Math.floor(nowSec / 86_400) * 86_400;
  const rawBase = finiteNum(cur.server_points, null) ?? finiteNum(cur.estimated_points, null) ?? 0;
  const baseline = Math.max(0, rawBase);
  const rateHrRaw = finiteNum(rates.pts_per_hr_steady, 0);
  const rateHr = Math.max(0, rateHrRaw);
  const speedup = Math.max(1, finiteNum(rates.speedup_factor, 1));
  const curRank = finiteNum(cur.server_rank, null);

  // Extract finite observed samples for past series if available
  const samples = Array.isArray(trend.samples) ? trend.samples : [];
  const validSamples: Array<{ ts: number; pts: number; rank: number | null }> = [];
  for (let i = 0; i < samples.length; i += 1) {
    const s = samples[i];
    const pts = finiteNum(s?.server_points, null) ?? finiteNum(s?.estimated_points, null);
    if (pts === null || pts < 0) continue;
    const rawTs = finiteNum(s?.ts, null);
    const ts = rawTs !== null && rawTs > 0 ? rawTs : nowSec - (samples.length - 1 - i) * 3600;
    validSamples.push({ ts, pts, rank: finiteNum(s?.server_rank, null) });
  }
  validSamples.sort((a, b) => a.ts - b.ts);

  // Daily trajectory over 365 future days (indices 0..365) matching backend compound model
  const steadyDaily: number[] = [baseline];
  const compoundDaily: number[] = [baseline];
  const baseRateHr = rateHr / speedup;
  let compPts = baseline;
  let steadyPts = baseline;
  for (let d = 1; d <= 365; d += 1) {
    steadyPts += rateHr * 24;
    const scale = Math.min(50, Math.pow(Math.max(compPts, baseline) / Math.max(1000, baseline), 0.35));
    const effHr = baseRateHr * scale * speedup;
    compPts += effHr * 24;
    steadyDaily.push(steadyPts);
    compoundDaily.push(compPts);
  }

  // Group past samples by UTC day excluding today (if multiple days exist)
  const todayStr = isoDateFromSec(todayMidnightSec);
  const byDay = new Map<string, { ts: number; pts: number; rank: number | null }>();
  for (const s of validSamples) {
    const dayStr = isoDateFromSec(s.ts);
    if (dayStr < todayStr) {
      byDay.set(dayStr, s);
    }
  }
  const pastDayEntries = Array.from(byDay.entries()).sort(([a], [b]) => a.localeCompare(b));
  const daily: ProgressionBucket[] = [];
  let prevDayPts: number | null = null;
  let prevDayRank: number | null = null;

  for (let i = 0; i < pastDayEntries.length; i += 1) {
    const [dayStr, s] = pastDayEntries[i];
    const daySec = Math.floor(Date.parse(`${dayStr}T00:00:00Z`) / 1000);
    const offset = Math.round((daySec - todayMidnightSec) / 86_400);
    const delta = prevDayPts !== null ? s.pts - prevDayPts : null;
    const rankDelta = prevDayRank !== null && s.rank !== null ? prevDayRank - s.rank : null;
    daily.push({
      key: dayStr,
      label: shortMonthDay(daySec),
      short_label: shortMonthDay(daySec),
      start_day: dayStr,
      end_day: dayStr,
      offset: Math.min(-1, offset),
      kind: "past",
      actual_points: s.pts,
      actual_delta: delta,
      actual_rank: s.rank,
      rank_delta: rankDelta,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: attackZoneForPoints(s.pts).label,
      steady_az: null,
      speedup_factor: null,
      pts_per_day: delta,
      est_rank: s.rank,
      planets: null,
    });
    prevDayPts = s.pts;
    prevDayRank = s.rank;
  }

  // Current anchor day (offset = 0)
  const curDelta = prevDayPts !== null ? baseline - prevDayPts : null;
  const curRankDelta = prevDayRank !== null && curRank !== null ? prevDayRank - curRank : null;
  const curAz = attackZoneForPoints(baseline).label;
  daily.push({
    key: todayStr,
    label: `Today (${shortMonthDay(todayMidnightSec)})`,
    short_label: "TODAY",
    start_day: todayStr,
    end_day: todayStr,
    offset: 0,
    kind: "current",
    actual_points: baseline,
    actual_delta: curDelta,
    actual_rank: curRank,
    rank_delta: curRankDelta,
    steady_points: baseline,
    steady_delta: 0,
    compound_points: baseline,
    compound_delta: 0,
    az_label: curAz,
    steady_az: curAz,
    speedup_factor: speedup,
    pts_per_day: rateHr * 24,
    est_rank: curRank,
    planets: null,
  });

  for (let d = 1; d <= 364; d += 1) {
    const daySec = todayMidnightSec + d * 86_400;
    const dayStr = isoDateFromSec(daySec);
    const sp = steadyDaily[d];
    const cp = compoundDaily[d];
    const sd = sp - steadyDaily[d - 1];
    const cd = cp - compoundDaily[d - 1];
    daily.push({
      key: dayStr,
      label: `Day +${d} · ${shortMonthDay(daySec)}`,
      short_label: `+${d}d`,
      start_day: dayStr,
      end_day: dayStr,
      offset: d,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: sd,
      compound_points: cp,
      compound_delta: cd,
      az_label: attackZoneForPoints(cp).label,
      steady_az: attackZoneForPoints(sp).label,
      speedup_factor: speedup,
      pts_per_day: cd,
      est_rank: null,
      planets: null,
    });
  }

  // Weekly buckets: current week (offset = 0) + 52 future weeks
  const curIso = isoWeekInfo(todayMidnightSec);
  const weekly: ProgressionBucket[] = [
    {
      key: `${curIso.year}-W${String(curIso.week).padStart(2, "0")}`,
      label: `W${curIso.week} (This Week)`,
      short_label: "NOW",
      start_day: todayStr,
      end_day: todayStr,
      offset: 0,
      kind: "current",
      actual_points: baseline,
      actual_delta: curDelta,
      actual_rank: curRank,
      rank_delta: curRankDelta,
      steady_points: baseline,
      steady_delta: 0,
      compound_points: baseline,
      compound_delta: 0,
      az_label: curAz,
      steady_az: curAz,
      speedup_factor: speedup,
      pts_per_day: rateHr * 24,
      est_rank: curRank,
      planets: null,
    },
  ];
  for (let w = 1; w <= 52; w += 1) {
    const startSec = todayMidnightSec + (w - 1) * 7 * 86_400 + 86_400;
    const endSec = todayMidnightSec + w * 7 * 86_400;
    const endDayIdx = Math.min(364, w * 7);
    const prevDayIdx = Math.max(0, (w - 1) * 7);
    const sp = steadyDaily[endDayIdx];
    const cp = compoundDaily[endDayIdx];
    const sd = sp - steadyDaily[prevDayIdx];
    const cd = cp - compoundDaily[prevDayIdx];
    const info = isoWeekInfo(endSec);
    weekly.push({
      key: `${info.year}-W${String(info.week).padStart(2, "0")}+${w}`,
      label: `W+${w} · ${shortMonthDay(startSec)}–${shortMonthDay(endSec)}`,
      short_label: `W+${w}`,
      start_day: isoDateFromSec(startSec),
      end_day: isoDateFromSec(endSec),
      offset: w,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: sd,
      compound_points: cp,
      compound_delta: cd,
      az_label: attackZoneForPoints(cp).label,
      steady_az: attackZoneForPoints(sp).label,
      speedup_factor: speedup,
      pts_per_day: cd / 7,
      est_rank: null,
      planets: null,
    });
  }

  // Monthly buckets: current month (offset = 0) + 12 future months (~30d slices)
  const monthly: ProgressionBucket[] = [
    {
      key: todayStr.slice(0, 7),
      label: `Current Month (${shortMonthYear(todayMidnightSec)})`,
      short_label: "NOW",
      start_day: todayStr,
      end_day: todayStr,
      offset: 0,
      kind: "current",
      actual_points: baseline,
      actual_delta: curDelta,
      actual_rank: curRank,
      rank_delta: curRankDelta,
      steady_points: baseline,
      steady_delta: 0,
      compound_points: baseline,
      compound_delta: 0,
      az_label: curAz,
      steady_az: curAz,
      speedup_factor: speedup,
      pts_per_day: rateHr * 24,
      est_rank: curRank,
      planets: null,
    },
  ];
  for (let m = 1; m <= 12; m += 1) {
    const startSec = todayMidnightSec + Math.round((m - 1) * 30.33 * 86_400) + 86_400;
    const endDayIdx = Math.min(365, Math.round(m * 30.33));
    const prevDayIdx = Math.round((m - 1) * 30.33);
    const endSec = todayMidnightSec + endDayIdx * 86_400;
    const sp = steadyDaily[endDayIdx];
    const cp = compoundDaily[endDayIdx];
    const sd = sp - steadyDaily[prevDayIdx];
    const cd = cp - compoundDaily[prevDayIdx];
    const spanDays = Math.max(1, endDayIdx - prevDayIdx);
    monthly.push({
      key: `${isoDateFromSec(endSec).slice(0, 7)}+${m}`,
      label: `+${m}m · ${shortMonthYear(endSec)}`,
      short_label: shortMonthYear(endSec),
      start_day: isoDateFromSec(startSec),
      end_day: isoDateFromSec(endSec),
      offset: m,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: sd,
      compound_points: cp,
      compound_delta: cd,
      az_label: attackZoneForPoints(cp).label,
      steady_az: attackZoneForPoints(sp).label,
      speedup_factor: speedup,
      pts_per_day: cd / spanDays,
      est_rank: null,
      planets: null,
    });
  }

  const horizonSpecs = [
    { key: "14d", label: "+2 Weeks", days: 14 },
    { key: "30d", label: "+1 Month", days: 30 },
    { key: "90d", label: "+3 Months", days: 90 },
    { key: "180d", label: "+26 Weeks", days: 180 },
    { key: "294d", label: "+42 Weeks", days: 294 },
    { key: "365d", label: "+1 Year", days: 365 },
  ];
  const long_horizons: LongHorizonRow[] = horizonSpecs.map((spec) => {
    const sp = steadyDaily[spec.days];
    const cp = compoundDaily[spec.days];
    return {
      key: spec.key,
      label: spec.label,
      days: spec.days,
      date_utc: isoDateFromSec(todayMidnightSec + spec.days * 86_400),
      steady_points: sp,
      steady_delta: sp - baseline,
      steady_az: attackZoneForPoints(sp).label,
      compound_points: cp,
      compound_delta: cp - baseline,
      compound_az: attackZoneForPoints(cp).label,
      compound_speedup: speedup,
    };
  });

  // AZ ladder up to AZ 20
  const ladderTargets: Array<{ zone: number; label: string; target: number; prevMin: number }> = [];
  for (let i = 1; i < ATTACK_ZONE_BANDS.length; i += 1) {
    const band = ATTACK_ZONE_BANDS[i];
    if (band.minPts > baseline) {
      ladderTargets.push({
        zone: band.zone,
        label: band.label,
        target: band.minPts,
        prevMin: ATTACK_ZONE_BANDS[i - 1].minPts,
      });
    }
  }
  const az_ladder: AzLadderRow[] = ladderTargets.map((item) => {
    const missing = Math.max(0, item.target - baseline);
    const bandSpan = Math.max(1, item.target - item.prevMin);
    const progress = Math.max(0, Math.min(100, ((baseline - item.prevMin) / bandSpan) * 100));
    const steadyDays = rateHr > 0 ? missing / (rateHr * 24) : null;
    let compDays: number | null = null;
    if (rateHr > 0) {
      if (baseline >= item.target) compDays = 0;
      else {
        let p = baseline;
        for (let d = 1; d <= 1825; d += 1) {
          const s = Math.min(50, Math.pow(Math.max(p, baseline) / Math.max(1000, baseline), 0.35));
          p += baseRateHr * s * speedup * 24;
          if (p >= item.target) {
            compDays = d;
            break;
          }
        }
      }
    }
    return {
      zone: item.zone,
      label: item.label,
      target_points: item.target,
      missing_points: missing,
      progress_pct: progress,
      steady_eta: fmtEtaDays(steadyDays),
      steady_date:
        steadyDays !== null && steadyDays <= 1825
          ? isoDateFromSec(todayMidnightSec + Math.round(steadyDays) * 86_400)
          : null,
      compound_eta: fmtEtaDays(compDays),
      compound_date:
        compDays !== null ? isoDateFromSec(todayMidnightSec + compDays * 86_400) : null,
    };
  });

  const w42S = steadyDaily[294];
  const w42C = compoundDaily[294];
  const w52S = steadyDaily[364];
  const w52C = compoundDaily[364];

  return {
    summary: {
      first_observed_ts: validSamples.length > 0 ? validSamples[0].ts : null,
      now_ts: nowSec,
      observed_days: pastDayEntries.length + 1,
      observed_weeks: 1,
      observed_months: 1,
      forecast_days: 364,
      forecast_weeks: 52,
      forecast_months: 12,
      baseline_points: baseline,
      steady_pts_per_hr: rateHrRaw,
      observed_pts_per_hr_7d: finiteNum(trend.observed_pts_per_hr, null),
      speedup_factor: speedup,
      speed_bonus_modeled: false,
      w42_steady_points: w42S,
      w42_compound_points: w42C,
      w42_steady_az: attackZoneForPoints(w42S).label,
      w42_compound_az: attackZoneForPoints(w42C).label,
      w52_steady_points: w52S,
      w52_compound_points: w52C,
      w52_steady_az: attackZoneForPoints(w52S).label,
      w52_compound_az: attackZoneForPoints(w52C).label,
    },
    daily,
    weekly,
    monthly,
    long_horizons,
    az_ladder,
    synthesized: true,
  };
}

export function resolveProgressionData(rnk: Record<string, any> | null | undefined): RankingProgression {
  const rawProg = rnk?.progression;
  if (rawProg && typeof rawProg === "object" && Array.isArray(rawProg.weekly) && rawProg.weekly.length > 0) {
    const rawSum = rawProg.summary || {};
    const daily = Array.isArray(rawProg.daily)
      ? rawProg.daily.map((b: Record<string, any>, idx: number) => sanitizeBucket(b, idx))
      : [];
    const weekly = rawProg.weekly.map((b: Record<string, any>, idx: number) => sanitizeBucket(b, idx));
    const monthly = Array.isArray(rawProg.monthly)
      ? rawProg.monthly.map((b: Record<string, any>, idx: number) => sanitizeBucket(b, idx))
      : [];
    const long_horizons: LongHorizonRow[] = Array.isArray(rawProg.long_horizons)
      ? rawProg.long_horizons.map((r: Record<string, any>) => ({
          key: String(r.key || r.label || "h"),
          label: String(r.label || "—"),
          days: Math.max(0, Math.round(finiteNum(r.days, 0))),
          date_utc: String(r.date_utc || "—"),
          steady_points: finiteNum(r.steady_points, 0),
          steady_delta: finiteNum(r.steady_delta, 0),
          steady_az: String(r.steady_az || attackZoneForPoints(finiteNum(r.steady_points, 0)).label),
          compound_points: finiteNum(r.compound_points, 0),
          compound_delta: finiteNum(r.compound_delta, 0),
          compound_az: String(r.compound_az || attackZoneForPoints(finiteNum(r.compound_points, 0)).label),
          compound_speedup: Math.max(1, finiteNum(r.compound_speedup, 1)),
        }))
      : [];
    const az_ladder: AzLadderRow[] = Array.isArray(rawProg.az_ladder)
      ? rawProg.az_ladder.map((a: Record<string, any>, idx: number) => ({
          zone: Math.max(1, Math.round(finiteNum(a.zone, idx + 2))),
          label: String(a.label || `AZ ${idx + 2}`),
          target_points: finiteNum(a.target_points, 0),
          missing_points: Math.max(0, finiteNum(a.missing_points, 0)),
          progress_pct: Math.max(0, Math.min(100, finiteNum(a.progress_pct, 0))),
          steady_eta: String(a.steady_eta || "—"),
          steady_date: a.steady_date != null ? String(a.steady_date) : null,
          compound_eta: String(a.compound_eta || "—"),
          compound_date: a.compound_date != null ? String(a.compound_date) : null,
        }))
      : [];

    const baselinePts = finiteNum(rawSum.baseline_points, finiteNum(rnk?.current?.server_points, 0));
    const w42Bucket = weekly.find((b: ProgressionBucket) => b.offset === 42);
    const w52Bucket = weekly.find((b: ProgressionBucket) => b.offset === 52);
    return {
      summary: {
        first_observed_ts: finiteNum(rawSum.first_observed_ts, null),
        now_ts: finiteNum(rawSum.now_ts, Math.floor(Date.now() / 1000)),
        observed_days: Math.max(0, Math.round(finiteNum(rawSum.observed_days, 0))),
        observed_weeks: Math.max(0, Math.round(finiteNum(rawSum.observed_weeks, 0))),
        observed_months: Math.max(0, Math.round(finiteNum(rawSum.observed_months, 0))),
        forecast_days: Math.max(0, Math.round(finiteNum(rawSum.forecast_days, 364))),
        forecast_weeks: Math.max(0, Math.round(finiteNum(rawSum.forecast_weeks, 52))),
        forecast_months: Math.max(0, Math.round(finiteNum(rawSum.forecast_months, 12))),
        baseline_points: baselinePts,
        steady_pts_per_hr: finiteNum(rawSum.steady_pts_per_hr, finiteNum(rnk?.rates?.pts_per_hr_steady, 0)),
        observed_pts_per_hr_7d: finiteNum(rawSum.observed_pts_per_hr_7d, null),
        speedup_factor: Math.max(1, finiteNum(rawSum.speedup_factor, finiteNum(rnk?.rates?.speedup_factor, 1))),
        speed_bonus_modeled: Boolean(rawSum.speed_bonus_modeled),
        w42_steady_points: finiteNum(rawSum.w42_steady_points, w42Bucket?.steady_points ?? baselinePts),
        w42_compound_points: finiteNum(rawSum.w42_compound_points, w42Bucket?.compound_points ?? baselinePts),
        w42_steady_az: String(rawSum.w42_steady_az || w42Bucket?.steady_az || attackZoneForPoints(baselinePts).label),
        w42_compound_az: String(rawSum.w42_compound_az || w42Bucket?.az_label || attackZoneForPoints(baselinePts).label),
        w52_steady_points: finiteNum(rawSum.w52_steady_points, w52Bucket?.steady_points ?? baselinePts),
        w52_compound_points: finiteNum(rawSum.w52_compound_points, w52Bucket?.compound_points ?? baselinePts),
        w52_steady_az: String(rawSum.w52_steady_az || w52Bucket?.steady_az || attackZoneForPoints(baselinePts).label),
        w52_compound_az: String(rawSum.w52_compound_az || w52Bucket?.az_label || attackZoneForPoints(baselinePts).label),
      },
      daily,
      weekly,
      monthly,
      long_horizons,
      az_ladder,
      synthesized: false,
    };
  }
  return synthesizeFallbackProgression(rnk);
}

export function getBucketsForGranularity(
  progression: RankingProgression,
  granularity: GranularityKey,
  horizonLimit: number
): ProgressionBucket[] {
  const source =
    granularity === "day"
      ? progression.daily
      : granularity === "month"
        ? progression.monthly
        : progression.weekly;
  return source.filter((b) => b.offset <= horizonLimit);
}
