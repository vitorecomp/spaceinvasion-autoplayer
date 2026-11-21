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
import {
  buildGalaxyStats,
  deriveSectorsTelemetry,
  matchesSavedScannerSettings,
  resolveSavedScannerSettings,
  type SavedScannerSettings,
} from "./sectorsHelpers";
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
  const [homeBlockSizeInput, setHomeBlockSizeInput] = useState<string>("50");
  const [homeBlockIntervalInput, setHomeBlockIntervalInput] = useState<string>("5");
  const [homeMinDelayInput, setHomeMinDelayInput] = useState<string>("0.15");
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
  const saved = resolveSavedScannerSettings(summary, dashboard?.config, isPreviewPayload);

  useEffect(() => {
    if (scannerDirty || savingScanner) return;
    setHomeRunsInput(String(saved.homeRuns));
    setHomeBlockSizeInput(String(saved.homeBlockSize));
    setHomeBlockIntervalInput(String(saved.homeBlockInterval));
    setHomeMinDelayInput(String(saved.homeMinDelay));
    setStrategicBudgetInput(String(saved.budget));
    setStrategicIntervalInput(String(saved.interval));
    setStrategicMinSpaciaInput(String(saved.minSpacia));
  }, [
    saved.homeRuns,
    saved.homeBlockSize,
    saved.homeBlockInterval,
    saved.homeMinDelay,
    saved.budget,
    saved.interval,
    saved.minSpacia,
    scannerDirty,
    savingScanner,
  ]);

  useEffect(() => {
    return () => {
      if (previewTimerRef.current) clearTimeout(previewTimerRef.current);
    };
  }, []);

  const parsedHomeRuns = Math.max(0, Math.min(24, Math.round(finiteNum(homeRunsInput, saved.homeRuns))));
  const parsedHomeBlockSize = Math.max(
    1,
    Math.min(400, Math.round(finiteNum(homeBlockSizeInput, saved.homeBlockSize)))
  );
  const parsedHomeBlockInterval =
    Math.round(
      Math.max(0, Math.min(1440, finiteNum(homeBlockIntervalInput, saved.homeBlockInterval))) * 1000
    ) / 1000;
  const parsedHomeMinDelay =
    Math.round(Math.max(0, Math.min(60, finiteNum(homeMinDelayInput, saved.homeMinDelay))) * 1000) /
    1000;
  const parsedBudget = Math.max(0, Math.min(400, Math.round(finiteNum(strategicBudgetInput, saved.budget))));
  const parsedInterval = Math.max(
    5,
    Math.min(1440, Math.round(finiteNum(strategicIntervalInput, saved.interval)))
  );
  const parsedMinSpacia = Math.max(
    1,
    Math.min(16, Math.round(finiteNum(strategicMinSpaciaInput, saved.minSpacia)))
  );

  const currentDraftSettings = (overrides?: Partial<SavedScannerSettings>): SavedScannerSettings => ({
    homeRuns: parsedHomeRuns,
    homeBlockSize: parsedHomeBlockSize,
    homeBlockInterval: parsedHomeBlockInterval,
    homeMinDelay: parsedHomeMinDelay,
    budget: parsedBudget,
    interval: parsedInterval,
    minSpacia: parsedMinSpacia,
    ...overrides,
  });

  const scheduleQueuePreview = useCallback(
    (nextDraft: SavedScannerSettings, immediate = false) => {
      if (previewTimerRef.current) {
        clearTimeout(previewTimerRef.current);
        previewTimerRef.current = null;
      }
      const matchesSaved = matchesSavedScannerSettings(saved, nextDraft);
      setScannerDirty(!matchesSaved);
      const previewArg = matchesSaved
        ? null
        : {
            home_sweeps_per_day: nextDraft.homeRuns,
            strategic_budget: nextDraft.budget,
            min_interval_minutes: nextDraft.interval,
            min_spacia: nextDraft.minSpacia,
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
    [galaxyFilter, refreshSectorsView, saved, statusFilter]
  );

  const updateLocalField = (
    raw: string,
    setter: (v: string) => void,
    parseFn: (n: number) => Partial<SavedScannerSettings>,
    triggerPreview = false
  ) => {
    setter(raw);
    const v = raw.trim() === "" ? null : finiteNum(raw, null);
    if (v === null) {
      setScannerDirty(true);
      return;
    }
    const nextDraft = currentDraftSettings(parseFn(v));
    if (triggerPreview) {
      scheduleQueuePreview(nextDraft);
    } else {
      setScannerDirty(!matchesSavedScannerSettings(saved, nextDraft));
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
    home_galaxy_block_size: parsedHomeBlockSize,
    home_galaxy_block_interval_minutes: parsedHomeBlockInterval,
    home_galaxy_min_page_delay_seconds: parsedHomeMinDelay,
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
      setHomeBlockSizeInput(String(patch.home_galaxy_block_size));
      setHomeBlockIntervalInput(String(patch.home_galaxy_block_interval_minutes));
      setHomeMinDelayInput(String(patch.home_galaxy_min_page_delay_seconds));
      setStrategicBudgetInput(String(patch.strategic_sweep_budget));
      setStrategicIntervalInput(String(patch.strategic_sweep_min_interval_minutes));
      setStrategicMinSpaciaInput(String(patch.strategic_sweep_min_spacia));
      setScannerDirty(false);
      setPreviewPending(false);
      showFeedback(
        `Scanner settings saved: Home ${patch.home_galaxy_sweeps_per_day}x/day (${patch.home_galaxy_block_size} sys/blk · ${patch.home_galaxy_block_interval_minutes}m rest · >=${patch.home_galaxy_min_page_delay_seconds}s/page) · Strategic ${patch.strategic_sweep_budget} sys.`,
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
      if (scannerDirty) {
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

  const tel = deriveSectorsTelemetry(
    summary,
    dashboard?.galaxy_sweep,
    allSectors.length,
    scanQueue.length
  );
  const queueDiscCount = scanQueue.filter((q) => q.phase === "exploratory").length;
  const queueRefCount = scanQueue.length - queueDiscCount;
  const originLabel = sectorsData?.origin_coords || activePlanet?.coords || "--";
  const queueScopeLabel = `G≠${tel.homeGalaxy} SPACIA`;
  const isShowingPreview = scannerDirty || isPreviewPayload;
  const autoEnabled = Boolean(dashboard?.config?.allow_galaxy_scan ?? summary.allow_galaxy_scan);
  const restingBlock = !tel.sweepInProgress && (tel.homeManualActive || tel.universeManualActive);
  const statusReadoutText = tel.sweepInProgress
    ? `RUNNING ${(tel.activeSweepMode || "SWEEP").toUpperCase()} · ${parsedHomeBlockSize} SYS/BLK · BLOCK=${dashboard?.config?.galaxy_scan_block_other_actions !== false ? "ON" : "OFF"}`
    : restingBlock
      ? `BLOCK COOLDOWN (${parsedHomeBlockInterval}M) · ${tel.universeManualActive ? "UNIVERSE" : `HOME G${tel.homeGalaxy} ${tel.homePagesDone}/400`} · NEXT BLOCK QUEUED`
      : previewPending
        ? `UPDATING PREVIEW · BUDGET ${fmtInt(parsedBudget)} SYS · >=${parsedMinSpacia} SPACIA · ${parsedInterval}M`
        : `${autoEnabled ? "AUTO ON" : "AUTO SUSPENDED"} · HOME G${tel.homeGalaxy} ${parsedHomeRuns}x/DAY (${parsedHomeBlockSize} SYS / ${parsedHomeBlockInterval}M) · STRATEGIC ${fmtInt(scanQueue.length)} QUEUED (${fmtInt(tel.strategicDueCount)} DUE)${isShowingPreview ? " · PREVIEW*" : ""}`;

  return (
    <section
      id="view-sectors"
      className="page-view"
      aria-label="All-galaxy sectors, 3-mode galaxy scanner, and strategic Spacia queue"
      hidden={isHidden}
    >
      <SectorsKpiStrip
        summary={summary}
        totalScannedAll={tel.totalScannedAll}
        galCovPct={tel.galCovPct}
        galExplored={tel.galExplored}
        galTotal={tel.galTotal}
        uniCovPct={tel.uniCovPct}
        uniExplored={tel.uniExplored}
        uniTotal={tel.uniTotal}
      />

      <SectorsSplitPolicyCard
        homeGalaxy={tel.homeGalaxy}
        homeRunsInput={homeRunsInput}
        homeBlockSizeInput={homeBlockSizeInput}
        homeBlockIntervalInput={homeBlockIntervalInput}
        homeMinDelayInput={homeMinDelayInput}
        strategicBudgetInput={strategicBudgetInput}
        strategicIntervalInput={strategicIntervalInput}
        strategicMinSpaciaInput={strategicMinSpaciaInput}
        parsedHomeRuns={parsedHomeRuns}
        parsedHomeBlockSize={parsedHomeBlockSize}
        parsedHomeBlockInterval={parsedHomeBlockInterval}
        parsedHomeMinDelay={parsedHomeMinDelay}
        homeCursorSystem={tel.homeCursorSystem}
        homePagesDone={tel.homePagesDone}
        homeManualActive={tel.homeManualActive}
        strategicEligibleCount={tel.strategicEligibleCount}
        strategicDueCount={tel.strategicDueCount}
        universeCursorGalaxy={tel.universeCursorGalaxy}
        universeCursorSystem={tel.universeCursorSystem}
        universePagesDone={tel.universePagesDone}
        universeTotalPages={tel.universeTotalPages}
        universeManualActive={tel.universeManualActive}
        activeSweepMode={tel.activeSweepMode}
        sweepInProgress={tel.sweepInProgress}
        scannerDirty={scannerDirty}
        savingScanner={savingScanner}
        busyMode={busyMode}
        statusReadoutText={statusReadoutText}
        onHomeRunsChange={(raw) =>
          updateLocalField(
            raw,
            setHomeRunsInput,
            (v) => ({ homeRuns: Math.max(0, Math.min(24, Math.round(v))) }),
            true
          )
        }
        onHomeBlockSizeChange={(raw) =>
          updateLocalField(raw, setHomeBlockSizeInput, (v) => ({
            homeBlockSize: Math.max(1, Math.min(400, Math.round(v))),
          }))
        }
        onHomeBlockIntervalChange={(raw) =>
          updateLocalField(raw, setHomeBlockIntervalInput, (v) => ({
            homeBlockInterval: Math.round(Math.max(0, Math.min(1440, v)) * 1000) / 1000,
          }))
        }
        onHomeMinDelayChange={(raw) =>
          updateLocalField(raw, setHomeMinDelayInput, (v) => ({
            homeMinDelay: Math.round(Math.max(0, Math.min(60, v)) * 1000) / 1000,
          }))
        }
        onStrategicBudgetChange={(raw) =>
          updateLocalField(
            raw,
            setStrategicBudgetInput,
            (v) => ({ budget: Math.max(0, Math.min(400, Math.round(v))) }),
            true
          )
        }
        onStrategicIntervalChange={(raw) =>
          updateLocalField(
            raw,
            setStrategicIntervalInput,
            (v) => ({ interval: Math.max(5, Math.min(1440, Math.round(v))) }),
            true
          )
        }
        onStrategicMinSpaciaChange={(raw) =>
          updateLocalField(
            raw,
            setStrategicMinSpaciaInput,
            (v) => ({ minSpacia: Math.max(1, Math.min(16, Math.round(v))) }),
            true
          )
        }
        onHomeRunsBlur={() => {
          if (homeRunsInput.trim() === "") setHomeRunsInput(String(parsedHomeRuns));
        }}
        onHomeBlockSizeBlur={() => {
          if (homeBlockSizeInput.trim() === "") setHomeBlockSizeInput(String(parsedHomeBlockSize));
        }}
        onHomeBlockIntervalBlur={() => {
          if (homeBlockIntervalInput.trim() === "")
            setHomeBlockIntervalInput(String(parsedHomeBlockInterval));
        }}
        onHomeMinDelayBlur={() => {
          if (homeMinDelayInput.trim() === "") setHomeMinDelayInput(String(parsedHomeMinDelay));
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
        totalScannedAll={tel.totalScannedAll}
        uniTotal={tel.uniTotal}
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
