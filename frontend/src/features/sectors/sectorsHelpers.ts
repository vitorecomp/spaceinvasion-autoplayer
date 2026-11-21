import type {
  GalaxyStatsItem,
  ScanQueueItem,
  ScannedSectorItem,
  ScannedSectorsPayload,
} from "../../types/api";
import { finiteNum, fmtInt } from "../../utils/formatters";

export const ALL_GALAXIES: readonly number[] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14];

export function formatShortAge(ageSeconds: unknown): string {
  const sec = finiteNum(ageSeconds, null);
  if (sec === null || sec < 0) return "—";
  const s = Math.round(sec);
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  if (h < 24) return remM > 0 ? `${h}h ${remM}m ago` : `${h}h ago`;
  const d = Math.floor(h / 24);
  const remH = h % 24;
  return remH > 0 ? `${d}d ${remH}h ago` : `${d}d ago`;
}

export function formatSectorDistance(row: {
  system_distance?: number | null;
  galaxy_delta?: number | null;
  system_delta?: number | null;
  circular_distance?: number | null;
}): { label: string; title: string } {
  const sysDist = finiteNum(row.system_distance, null);
  const gDiff = finiteNum(row.galaxy_delta, null);
  const sDiff = finiteNum(row.system_delta, null);
  const circ = finiteNum(row.circular_distance, null);

  if (sysDist === null && gDiff === null && sDiff === null) {
    return { label: "—", title: "Distance unavailable (no active origin colony)" };
  }
  const gInt = Math.max(0, Math.round(gDiff ?? 0));
  const sInt = Math.max(0, Math.round(sDiff ?? Math.max(0, (sysDist ?? 0) - gInt * 400)));

  if (gInt === 0 && sInt === 0) {
    return { label: "Same sys", title: "Same solar system as active colony" };
  }
  if (gInt === 0) {
    const circNote = circ !== null && circ !== sInt ? ` (wrap ${Math.round(circ)} sys)` : "";
    return {
      label: `${fmtInt(sInt)} sys`,
      title: `Same galaxy · ${fmtInt(sInt)} systems away${circNote}`,
    };
  }
  return {
    label: `${gInt}G · ${fmtInt(sInt)} sys`,
    title: `${gInt} galaxy jump(s), ${fmtInt(sInt)} systems delta`,
  };
}

export function isSectorRowScanned(sec: ScannedSectorItem): boolean {
  if (typeof sec.scanned === "boolean") return sec.scanned;
  return finiteNum(sec.last_scanned_ts, 0) > 0;
}

export function buildGalaxyStats(
  sectorsData: ScannedSectorsPayload | null,
  allSectors: ScannedSectorItem[],
  scanQueue: ScanQueueItem[]
): GalaxyStatsItem[] {
  if (Array.isArray(sectorsData?.galaxy_stats) && sectorsData!.galaxy_stats.length > 0) {
    const byGal = new Map<number, GalaxyStatsItem>();
    (sectorsData!.galaxy_stats as GalaxyStatsItem[]).forEach((st) => {
      const gi = Math.round(finiteNum(st?.galaxy, 0));
      if (gi >= 1 && gi <= 14) byGal.set(gi, st);
    });
    return ALL_GALAXIES.map(
      (g) =>
        byGal.get(g) || {
          galaxy: g,
          is_owned: false,
          in_sweep_scope: false,
          scanned_count: 0,
          unscanned_count: 400,
          total_systems: 400,
          coverage_pct: 0,
          occupied_count: 0,
          debris_count: 0,
          target_count: 0,
          prime_free_count: 0,
          queued_count: 0,
        }
    );
  }

  const scannedByGal = new Map<number, number>();
  const queuedByGal = new Map<number, number>();
  allSectors.forEach((s) => {
    const gi = Math.round(finiteNum(s.galaxy, 0));
    if (gi >= 1 && gi <= 14 && isSectorRowScanned(s)) {
      scannedByGal.set(gi, (scannedByGal.get(gi) ?? 0) + 1);
    }
  });
  scanQueue.forEach((q) => {
    const gi = Math.round(finiteNum(q.galaxy, 0));
    if (gi >= 1 && gi <= 14) {
      queuedByGal.set(gi, (queuedByGal.get(gi) ?? 0) + 1);
    }
  });
  return ALL_GALAXIES.map((g) => {
    const sc = scannedByGal.get(g) ?? 0;
    return {
      galaxy: g,
      is_owned: false,
      in_sweep_scope: false,
      scanned_count: sc,
      unscanned_count: Math.max(0, 400 - sc),
      total_systems: 400,
      coverage_pct: Math.round((sc / 400) * 10000) / 100,
      occupied_count: 0,
      debris_count: 0,
      target_count: 0,
      prime_free_count: 0,
      queued_count: queuedByGal.get(g) ?? 0,
    };
  });
}

export interface SavedScannerSettings {
  homeRuns: number;
  homeBlockSize: number;
  homeBlockInterval: number;
  homeMinDelay: number;
  budget: number;
  interval: number;
  minSpacia: number;
}

export function matchesSavedScannerSettings(
  saved: SavedScannerSettings,
  cand: SavedScannerSettings
): boolean {
  return (
    cand.homeRuns === saved.homeRuns &&
    cand.homeBlockSize === saved.homeBlockSize &&
    Math.abs(cand.homeBlockInterval - saved.homeBlockInterval) < 1e-6 &&
    Math.abs(cand.homeMinDelay - saved.homeMinDelay) < 1e-6 &&
    cand.budget === saved.budget &&
    cand.interval === saved.interval &&
    cand.minSpacia === saved.minSpacia
  );
}

export function resolveSavedScannerSettings(
  summary: Record<string, any>,
  cfg: Record<string, any> | undefined,
  isPreviewPayload: boolean
): SavedScannerSettings {
  const clampInt = (val: unknown, fb: number, lo: number, hi: number) =>
    Math.max(lo, Math.min(hi, Math.round(finiteNum(val, fb))));
  const rawDelay = finiteNum(
    summary.saved_home_galaxy_min_page_delay_seconds ??
      (!isPreviewPayload ? summary.home_galaxy_min_page_delay_seconds : undefined) ??
      cfg?.home_galaxy_min_page_delay_seconds,
    0.15
  );
  const rawBlkIv = finiteNum(
    summary.saved_home_galaxy_block_interval_minutes ??
      (!isPreviewPayload ? summary.home_galaxy_block_interval_minutes : undefined) ??
      cfg?.home_galaxy_block_interval_minutes,
    5
  );
  return {
    homeRuns: clampInt(
      summary.saved_home_galaxy_sweeps_per_day ??
        (!isPreviewPayload ? summary.home_galaxy_sweeps_per_day : undefined) ??
        cfg?.home_galaxy_sweeps_per_day,
      2,
      0,
      24
    ),
    homeBlockSize: clampInt(
      summary.saved_home_galaxy_block_size ??
        (!isPreviewPayload ? summary.home_galaxy_block_size : undefined) ??
        cfg?.home_galaxy_block_size,
      50,
      1,
      400
    ),
    homeBlockInterval: Math.round(Math.max(0, Math.min(1440, rawBlkIv)) * 1000) / 1000,
    homeMinDelay: Math.round(Math.max(0, Math.min(60, rawDelay)) * 1000) / 1000,
    budget: clampInt(
      summary.saved_strategic_sweep_budget ??
        (!isPreviewPayload ? summary.strategic_sweep_budget : undefined) ??
        cfg?.strategic_sweep_budget,
      50,
      0,
      400
    ),
    interval: clampInt(
      summary.saved_strategic_sweep_min_interval_minutes ??
        (!isPreviewPayload ? summary.strategic_sweep_min_interval_minutes : undefined) ??
        cfg?.strategic_sweep_min_interval_minutes,
      60,
      5,
      1440
    ),
    minSpacia: clampInt(
      summary.saved_strategic_sweep_min_spacia ??
        (!isPreviewPayload ? summary.strategic_sweep_min_spacia : undefined) ??
        cfg?.strategic_sweep_min_spacia,
      2,
      1,
      16
    ),
  };
}

export function deriveSectorsTelemetry(
  summary: Record<string, any>,
  sweepMeta: Record<string, any> | undefined,
  allSectorsLen: number,
  scanQueueLen: number
) {
  const homeGalaxy = Math.max(1, Math.min(14, Math.round(finiteNum(summary.home_galaxy ?? sweepMeta?.home_galaxy, 1))));
  const galCovPct = Math.max(0, Math.min(100, finiteNum(summary.coverage_pct ?? sweepMeta?.coverage_pct, 0)));
  const galExplored = Math.round(finiteNum(summary.explored_systems ?? sweepMeta?.explored_systems, allSectorsLen));
  const galTotal = Math.max(1, Math.round(finiteNum(summary.total_systems ?? sweepMeta?.total_systems, 400)));
  const uniExplored = Math.round(
    finiteNum(summary.universe_explored_systems ?? sweepMeta?.universe_explored_systems, galExplored)
  );
  const uniTotal = Math.max(
    1,
    Math.round(finiteNum(summary.universe_total_systems ?? sweepMeta?.universe_total_systems, 5600))
  );
  const uniCovPct = Math.max(
    0,
    Math.min(100, finiteNum(summary.universe_coverage_pct ?? sweepMeta?.universe_coverage_pct, (uniExplored / uniTotal) * 100))
  );
  const totalScannedAll = Math.round(
    finiteNum(summary.total_scanned_all_galaxies ?? summary.scanned_sectors, allSectorsLen)
  );
  return {
    homeGalaxy,
    galCovPct,
    galExplored,
    galTotal,
    uniExplored,
    uniTotal,
    uniCovPct,
    totalScannedAll,
    sweepInProgress: Boolean(sweepMeta?.in_progress),
    activeSweepMode: String(sweepMeta?.active_sweep_mode || ""),
    homeCursorSystem: Math.max(
      1,
      Math.min(400, Math.round(finiteNum(summary.home_cursor_system ?? sweepMeta?.home_cursor_system, 1)))
    ),
    homePagesDone: Math.max(
      0,
      Math.min(400, Math.round(finiteNum(summary.home_pages_done ?? sweepMeta?.home_pages_done, 0)))
    ),
    homeManualActive: Boolean(summary.home_manual_active ?? sweepMeta?.home_manual_active),
    universeManualActive: Boolean(summary.universe_manual_active ?? sweepMeta?.universe_manual_active),
    strategicEligibleCount: Math.max(0, Math.round(finiteNum(summary.strategic_eligible_count, scanQueueLen))),
    strategicDueCount: Math.max(0, Math.round(finiteNum(summary.strategic_due_count, scanQueueLen))),
    universeCursorGalaxy: Math.max(
      1,
      Math.min(14, Math.round(finiteNum(summary.universe_cursor_galaxy ?? sweepMeta?.universe_cursor_galaxy, 1)))
    ),
    universeCursorSystem: Math.max(
      1,
      Math.min(400, Math.round(finiteNum(summary.universe_cursor_system ?? sweepMeta?.universe_cursor_system, 1)))
    ),
    universePagesDone: Math.max(
      0,
      Math.round(finiteNum(summary.universe_pages_done ?? sweepMeta?.universe_pages_done, 0))
    ),
    universeTotalPages: Math.max(
      400,
      Math.round(finiteNum(summary.universe_total_pages ?? sweepMeta?.universe_total_pages, uniTotal))
    ),
  };
}
