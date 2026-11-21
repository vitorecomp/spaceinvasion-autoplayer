import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { feedbackKindForError } from "../../api/httpClient";
import {
  useActivePage,
  useActivePlanet,
  useConsoleActions,
  useDashboard,
  useSectorsData,
  useUiPrefs,
} from "../../store";
import type {
  ScanQueueItem,
  ScannedSectorItem,
  ScannedSectorsSummary,
} from "../../types/api";
import { finiteNum, fmtInt } from "../../utils/formatters";
import { SectorsAllTable } from "./SectorsAllTable";
import { buildGalaxyStats } from "./sectorsHelpers";
import { SectorsKpiStrip } from "./SectorsKpiStrip";
import { SectorsQueueTable } from "./SectorsQueueTable";
import { SectorsSplitPolicyCard } from "./SectorsSplitPolicyCard";

export { formatSectorDistance, formatShortAge } from "./sectorsHelpers";

export interface SectorsViewProps {
  hidden?: boolean;
}

export const SectorsView: React.FC<SectorsViewProps> = ({ hidden }) => {
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const activePlanet = useActivePlanet();
  const sectorsData = useSectorsData();
  const uiPrefs = useUiPrefs();
  const {
    refreshSectorsView,
    showFeedback,
    apiCommand,
    loadDashboard,
    setUiPref,
  } = useConsoleActions();

  const isHidden = hidden ?? activePage !== "sectors";
  const statusFilter = uiPrefs.sectorFilter || "all";
  const galaxyFilter = Math.max(0, Math.round(finiteNum(uiPrefs.sectorGalaxy, 0)));

  const summary: ScannedSectorsSummary =
    sectorsData?.summary && typeof sectorsData.summary === "object"
      ? (sectorsData.summary as ScannedSectorsSummary)
      : {};

  const [homeRunsInput, setHomeRunsInput] = useState<string>("2");
  const [strategicBudgetInput, setStrategicBudgetInput] = useState<string>("50");
  const [strategicIntervalInput, setStrategicIntervalInput] = useState<string>("60");
  const [strategicMinSpaciaInput, setStrategicMinSpaciaInput] = useState<string>("2");
  const [scannerDirty, setScannerDirty] = useState<boolean>(false);
  const [previewPending, setPreviewPending] = useState<boolean>(false);
  const [savingScanner, setSavingScanner] = useState<boolean>(false);
  const [busyMode, setBusyMode] = useState<string | null>(null);
  const [refreshingSector, setRefreshingSector] = useState<string | null>(null);
  const previewTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const isPreviewPayload = Boolean(sectorsData?.preview);
  const savedHomeRuns = Math.max(
    0,
    Math.min(
      24,
      Math.round(
        finiteNum(
          summary.saved_home_galaxy_sweeps_per_day ??
            (!isPreviewPayload ? summary.home_galaxy_sweeps_per_day : undefined) ??
            dashboard?.config?.home_galaxy_sweeps_per_day,
          2
        )
      )
    )
  );
  const savedBudget = Math.max(
    0,
    Math.min(
      400,
      Math.round(
        finiteNum(
          summary.saved_strategic_sweep_budget ??
            (!isPreviewPayload ? summary.strategic_sweep_budget : undefined) ??
            dashboard?.config?.strategic_sweep_budget,
          50
        )
      )
    )
  );
  const savedInterval = Math.max(
    5,
    Math.min(
      1440,
      Math.round(
        finiteNum(
          summary.saved_strategic_sweep_min_interval_minutes ??
            (!isPreviewPayload ? summary.strategic_sweep_min_interval_minutes : undefined) ??
            dashboard?.config?.strategic_sweep_min_interval_minutes,
          60
        )
      )
    )
  );
  const savedMinSpacia = Math.max(
    1,
    Math.min(
      16,
      Math.round(
        finiteNum(
          summary.saved_strategic_sweep_min_spacia ??
            (!isPreviewPayload ? summary.strategic_sweep_min_spacia : undefined) ??
            dashboard?.config?.strategic_sweep_min_spacia,
          2
        )
      )
    )
  );

  useEffect(() => {
    if (scannerDirty || savingScanner) return;
    setHomeRunsInput(String(savedHomeRuns));
    setStrategicBudgetInput(String(savedBudget));
    setStrategicIntervalInput(String(savedInterval));
    setStrategicMinSpaciaInput(String(savedMinSpacia));
  }, [savedHomeRuns, savedBudget, savedInterval, savedMinSpacia, scannerDirty, savingScanner]);

  useEffect(() => {
    return () => {
      if (previewTimerRef.current) clearTimeout(previewTimerRef.current);
    };
  }, []);

  const parsedHomeRuns = Math.max(0, Math.min(24, Math.round(finiteNum(homeRunsInput, savedHomeRuns))));
  const parsedBudget = Math.max(0, Math.min(400, Math.round(finiteNum(strategicBudgetInput, savedBudget))));
  const parsedInterval = Math.max(
    5,
    Math.min(1440, Math.round(finiteNum(strategicIntervalInput, savedInterval)))
  );
  const parsedMinSpacia = Math.max(
    1,
    Math.min(16, Math.round(finiteNum(strategicMinSpaciaInput, savedMinSpacia)))
  );

  const scheduleQueuePreview = useCallback(
    (
      nextRuns: number,
      nextBudget: number,
      nextInterval: number,
      nextMinSpacia: number,
      immediate = false
    ) => {
      if (previewTimerRef.current) {
        clearTimeout(previewTimerRef.current);
        previewTimerRef.current = null;
      }
      const matchesSaved =
        nextRuns === savedHomeRuns &&
        nextBudget === savedBudget &&
        nextInterval === savedInterval &&
        nextMinSpacia === savedMinSpacia;
      setScannerDirty(!matchesSaved);
      const previewArg = matchesSaved
        ? null
        : {
            home_sweeps_per_day: nextRuns,
            strategic_budget: nextBudget,
            min_interval_minutes: nextInterval,
            min_spacia: nextMinSpacia,
          };
      const incUnscanned = galaxyFilter > 0 || statusFilter === "unscanned";
      const runPreview = () => {
        setPreviewPending(true);
        void refreshSectorsView(galaxyFilter, incUnscanned, previewArg).finally(() => {
          setPreviewPending(false);
        });
      };
      if (immediate) {
        runPreview();
      } else {
        setPreviewPending(true);
        previewTimerRef.current = setTimeout(() => {
          previewTimerRef.current = null;
          runPreview();
        }, 150);
      }
    },
    [
      galaxyFilter,
      refreshSectorsView,
      savedBudget,
      savedHomeRuns,
      savedInterval,
      savedMinSpacia,
      statusFilter,
    ]
  );

  const handleHomeRunsChange = (raw: string) => {
    setHomeRunsInput(raw);
    setScannerDirty(true);
    const v = raw.trim() === "" ? null : finiteNum(raw, null);
    if (v !== null) {
      scheduleQueuePreview(
        Math.max(0, Math.min(24, Math.round(v))),
        parsedBudget,
        parsedInterval,
        parsedMinSpacia
      );
    }
  };

  const handleStrategicBudgetChange = (raw: string) => {
    setStrategicBudgetInput(raw);
    setScannerDirty(true);
    const v = raw.trim() === "" ? null : finiteNum(raw, null);
    if (v !== null) {
      scheduleQueuePreview(
        parsedHomeRuns,
        Math.max(0, Math.min(400, Math.round(v))),
        parsedInterval,
        parsedMinSpacia
      );
    }
  };

  const handleStrategicIntervalChange = (raw: string) => {
    setStrategicIntervalInput(raw);
    setScannerDirty(true);
    const v = raw.trim() === "" ? null : finiteNum(raw, null);
    if (v !== null) {
      scheduleQueuePreview(
        parsedHomeRuns,
        parsedBudget,
        Math.max(5, Math.min(1440, Math.round(v))),
        parsedMinSpacia
      );
    }
  };

  const handleStrategicMinSpaciaChange = (raw: string) => {
    setStrategicMinSpaciaInput(raw);
    setScannerDirty(true);
    const v = raw.trim() === "" ? null : finiteNum(raw, null);
    if (v !== null) {
      scheduleQueuePreview(
        parsedHomeRuns,
        parsedBudget,
        parsedInterval,
        Math.max(1, Math.min(16, Math.round(v)))
      );
    }
  };

  const allSectors: ScannedSectorItem[] = useMemo(
    () =>
      Array.isArray(sectorsData?.sectors)
        ? (sectorsData!.sectors as ScannedSectorItem[]).filter((s) => s && typeof s === "object")
        : [],
    [sectorsData]
  );

  const scanQueue: ScanQueueItem[] = useMemo(() => {
    const raw = Array.isArray(sectorsData?.strategic_queue)
      ? sectorsData!.strategic_queue
      : sectorsData?.scan_queue;
    return Array.isArray(raw) ? (raw as ScanQueueItem[]).filter((q) => q && typeof q === "object") : [];
  }, [sectorsData]);

  const galaxyStats = useMemo(
    () => buildGalaxyStats(sectorsData, allSectors, scanQueue),
    [allSectors, scanQueue, sectorsData]
  );

  const handleSelectGalaxy = (g: number) => {
    setUiPref("sectorGalaxy", g);
    refreshSectorsView(g, g > 0 || statusFilter === "unscanned");
  };

  const handleSelectStatusFilter = (key: string) => {
    setUiPref("sectorFilter", key);
    if (key === "unscanned" && !sectorsData?.include_unscanned) {
      refreshSectorsView(galaxyFilter, true);
    }
  };

  const buildScannerConfigPatch = () => ({
    home_galaxy_sweeps_per_day: parsedHomeRuns,
    strategic_sweep_budget: parsedBudget,
    strategic_sweep_min_interval_minutes: parsedInterval,
    strategic_sweep_min_spacia: parsedMinSpacia,
  });

  const handleSaveScanner = async () => {
    if (previewTimerRef.current) {
      clearTimeout(previewTimerRef.current);
      previewTimerRef.current = null;
    }
    const patch = buildScannerConfigPatch();
    setSavingScanner(true);
    try {
      await apiCommand({ command: "update_config", config: patch });
      setHomeRunsInput(String(patch.home_galaxy_sweeps_per_day));
      setStrategicBudgetInput(String(patch.strategic_sweep_budget));
      setStrategicIntervalInput(String(patch.strategic_sweep_min_interval_minutes));
      setStrategicMinSpaciaInput(String(patch.strategic_sweep_min_spacia));
      setScannerDirty(false);
      setPreviewPending(false);
      showFeedback(
        `Scanner settings saved: Home ${patch.home_galaxy_sweeps_per_day}x/day · Strategic budget ${patch.strategic_sweep_budget} sys (>=${patch.strategic_sweep_min_spacia} Spacia, ${patch.strategic_sweep_min_interval_minutes}m cooldown).`,
        "ok"
      );
      await refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned", null);
      await loadDashboard({ refresh: false, preserveConfig: false, force: true });
    } catch (err: any) {
      showFeedback(`Failed saving scanner settings: ${err.message}`, feedbackKindForError(err));
    } finally {
      setSavingScanner(false);
    }
  };

  const runModeSweep = async (mode: "home" | "strategic" | "universe") => {
    if (previewTimerRef.current) {
      clearTimeout(previewTimerRef.current);
      previewTimerRef.current = null;
    }
    setBusyMode(mode);
    try {
      if (scannerDirty && mode !== "universe") {
        await apiCommand({ command: "update_config", config: buildScannerConfigPatch() });
        setScannerDirty(false);
        setPreviewPending(false);
      }
      const res = await apiCommand({
        command: "galaxy_sweep",
        action: "start",
        mode,
        dry_run: false,
      });
      showFeedback(
        res.message || `Started ${mode} galaxy scan.`,
        res.started === false ? "warn" : "ok"
      );
      await loadDashboard({ refresh: false, force: true });
      await refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned", null);
    } catch (err: any) {
      showFeedback(`Galaxy scan failed: ${err.message}`, feedbackKindForError(err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleStopSweep = async () => {
    setBusyMode("stop");
    try {
      const res = await apiCommand({ command: "galaxy_sweep", action: "stop" });
      showFeedback(res.message || "Stopped active galaxy scan.", "ok");
      await loadDashboard({ refresh: false, force: true });
      await refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned", null);
    } catch (err: any) {
      showFeedback(`Failed stopping scan: ${err.message}`, feedbackKindForError(err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleResetUniverseCursor = async () => {
    setBusyMode("reset");
    try {
      await apiCommand({
        command: "galaxy_sweep",
        action: "reset",
        mode: "universe",
        galaxy: 1,
        system: 1,
      });
      showFeedback("Reset Full Universe Scan cursor to [01:001] (0 / 5,600).", "ok");
      await loadDashboard({ refresh: false, force: true });
      await refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned", null);
    } catch (err: any) {
      showFeedback(`Failed resetting cursor: ${err.message}`, feedbackKindForError(err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleScanSector = async (sectorLabel: string, galaxy: number, system: number) => {
    setRefreshingSector(sectorLabel);
    try {
      showFeedback(`Scanning galaxy sector [${sectorLabel}]...`, "ok");
      const res = await apiCommand({
        command: "scan_galaxy",
        galaxy,
        system,
        planet_id: activePlanet?.planet_id,
        dry_run: false,
      });
      showFeedback(
        res.message || `Sector [${sectorLabel}] scanned.`,
        res.executed === false ? "warn" : "ok"
      );
      await loadDashboard({ refresh: false, force: true });
      await refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned");
    } catch (err: any) {
      showFeedback(`Sector [${sectorLabel}] scan failed: ${err.message}`, feedbackKindForError(err));
    } finally {
      setRefreshingSector(null);
    }
  };

  const sweepMeta = dashboard?.galaxy_sweep;
  const homeGalaxy = Math.max(
    1,
    Math.min(14, Math.round(finiteNum(summary.home_galaxy ?? sweepMeta?.home_galaxy, 1)))
  );
  const galCovPct = Math.max(
    0,
    Math.min(100, finiteNum(summary.coverage_pct ?? sweepMeta?.coverage_pct, 0))
  );
  const galExplored = Math.round(
    finiteNum(summary.explored_systems ?? sweepMeta?.explored_systems, allSectors.length)
  );
  const galTotal = Math.max(
    1,
    Math.round(finiteNum(summary.total_systems ?? sweepMeta?.total_systems, 400))
  );
  const uniExplored = Math.round(
    finiteNum(
      summary.universe_explored_systems ?? sweepMeta?.universe_explored_systems,
      galExplored
    )
  );
  const uniTotal = Math.max(
    1,
    Math.round(finiteNum(summary.universe_total_systems ?? sweepMeta?.universe_total_systems, 5600))
  );
  const uniCovPct = Math.max(
    0,
    Math.min(
      100,
      finiteNum(
        summary.universe_coverage_pct ?? sweepMeta?.universe_coverage_pct,
        (uniExplored / uniTotal) * 100
      )
    )
  );
  const totalScannedAll = Math.round(
    finiteNum(summary.total_scanned_all_galaxies ?? summary.scanned_sectors, allSectors.length)
  );
  const queueDiscCount = scanQueue.filter((q) => q.phase === "exploratory").length;
  const queueRefCount = scanQueue.length - queueDiscCount;
  const originLabel = sectorsData?.origin_coords || activePlanet?.coords || "--";
  const queueScopeLabel = `G≠${homeGalaxy} SPACIA`;
  const isShowingPreview = scannerDirty || isPreviewPayload;
  const sweepInProgress = Boolean(sweepMeta?.in_progress);
  const activeSweepMode = String(sweepMeta?.active_sweep_mode || "");
  const strategicEligibleCount = Math.max(
    0,
    Math.round(finiteNum(summary.strategic_eligible_count, scanQueue.length))
  );
  const strategicDueCount = Math.max(
    0,
    Math.round(finiteNum(summary.strategic_due_count, scanQueue.length))
  );
  const universeCursorGalaxy = Math.max(
    1,
    Math.min(
      14,
      Math.round(finiteNum(summary.universe_cursor_galaxy ?? sweepMeta?.universe_cursor_galaxy, 1))
    )
  );
  const universeCursorSystem = Math.max(
    1,
    Math.min(
      400,
      Math.round(finiteNum(summary.universe_cursor_system ?? sweepMeta?.universe_cursor_system, 1))
    )
  );
  const universePagesDone = Math.max(
    0,
    Math.round(finiteNum(summary.universe_pages_done ?? sweepMeta?.universe_pages_done, 0))
  );
  const universeTotalPages = Math.max(
    400,
    Math.round(finiteNum(summary.universe_total_pages ?? sweepMeta?.universe_total_pages, uniTotal))
  );
  const autoEnabled = Boolean(dashboard?.config?.allow_galaxy_scan ?? summary.allow_galaxy_scan);
  const statusReadoutText = sweepInProgress
    ? `RUNNING ${(activeSweepMode || "SWEEP").toUpperCase()} · BLOCK=${dashboard?.config?.galaxy_scan_block_other_actions !== false ? "ON" : "OFF"}`
    : previewPending
      ? `UPDATING PREVIEW · BUDGET ${fmtInt(parsedBudget)} SYS · >=${parsedMinSpacia} SPACIA · ${parsedInterval}M`
      : `${autoEnabled ? "AUTO ON" : "AUTO SUSPENDED"} · HOME G${homeGalaxy} ${parsedHomeRuns}x/DAY · STRATEGIC ${fmtInt(scanQueue.length)} QUEUED (${fmtInt(strategicDueCount)} DUE)${isShowingPreview ? " · PREVIEW*" : ""}`;

  return (
    <section
      id="view-sectors"
      className="page-view"
      aria-label="All-galaxy sectors, 3-mode galaxy scanner, and strategic Spacia queue"
      hidden={isHidden}
    >
      <SectorsKpiStrip
        summary={summary}
        totalScannedAll={totalScannedAll}
        galCovPct={galCovPct}
        galExplored={galExplored}
        galTotal={galTotal}
        uniCovPct={uniCovPct}
        uniExplored={uniExplored}
        uniTotal={uniTotal}
      />

      <SectorsSplitPolicyCard
        homeGalaxy={homeGalaxy}
        homeRunsInput={homeRunsInput}
        strategicBudgetInput={strategicBudgetInput}
        strategicIntervalInput={strategicIntervalInput}
        strategicMinSpaciaInput={strategicMinSpaciaInput}
        parsedHomeRuns={parsedHomeRuns}
        strategicEligibleCount={strategicEligibleCount}
        strategicDueCount={strategicDueCount}
        universeCursorGalaxy={universeCursorGalaxy}
        universeCursorSystem={universeCursorSystem}
        universePagesDone={universePagesDone}
        universeTotalPages={universeTotalPages}
        activeSweepMode={activeSweepMode}
        sweepInProgress={sweepInProgress}
        scannerDirty={scannerDirty}
        savingScanner={savingScanner}
        busyMode={busyMode}
        statusReadoutText={statusReadoutText}
        onHomeRunsChange={handleHomeRunsChange}
        onStrategicBudgetChange={handleStrategicBudgetChange}
        onStrategicIntervalChange={handleStrategicIntervalChange}
        onStrategicMinSpaciaChange={handleStrategicMinSpaciaChange}
        onHomeRunsBlur={() => {
          if (homeRunsInput.trim() === "") setHomeRunsInput(String(parsedHomeRuns));
        }}
        onStrategicBudgetBlur={() => {
          if (strategicBudgetInput.trim() === "") setStrategicBudgetInput(String(parsedBudget));
        }}
        onStrategicIntervalBlur={() => {
          if (strategicIntervalInput.trim() === "")
            setStrategicIntervalInput(String(parsedInterval));
        }}
        onStrategicMinSpaciaBlur={() => {
          if (strategicMinSpaciaInput.trim() === "")
            setStrategicMinSpaciaInput(String(parsedMinSpacia));
        }}
        onSaveScanner={handleSaveScanner}
        onRunHomeSweep={() => void runModeSweep("home")}
        onRunStrategicSweep={() => void runModeSweep("strategic")}
        onRunUniverseSweep={() => void runModeSweep("universe")}
        onStopSweep={handleStopSweep}
        onResetUniverseCursor={handleResetUniverseCursor}
      />

      <SectorsQueueTable
        scanQueue={scanQueue}
        queueDiscCount={queueDiscCount}
        queueRefCount={queueRefCount}
        queueScopeLabel={queueScopeLabel}
        previewPending={previewPending}
        isShowingPreview={isShowingPreview}
        refreshingSector={refreshingSector}
        onScanSector={handleScanSector}
      />

      <SectorsAllTable
        sectorsData={sectorsData}
        allSectors={allSectors}
        galaxyStats={galaxyStats}
        galaxyFilter={galaxyFilter}
        statusFilter={statusFilter}
        totalScannedAll={totalScannedAll}
        uniTotal={uniTotal}
        originLabel={originLabel}
        refreshingSector={refreshingSector}
        onSelectGalaxy={handleSelectGalaxy}
        onSelectStatusFilter={handleSelectStatusFilter}
        onRefreshDb={() =>
          refreshSectorsView(galaxyFilter, galaxyFilter > 0 || statusFilter === "unscanned")
        }
        onScanSector={handleScanSector}
      />
    </section>
  );
};

export default SectorsView;
