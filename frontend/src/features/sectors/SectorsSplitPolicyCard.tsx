import React from "react";
import { fmtInt } from "../../utils/formatters";

export interface SectorsSplitPolicyCardProps {
  homeGalaxy: number;
  homeRunsInput: string;
  homeMinDelayInput: string;
  strategicBudgetInput: string;
  strategicIntervalInput: string;
  strategicMinSpaciaInput: string;
  parsedHomeRuns: number;
  parsedHomeMinDelay: number;
  strategicEligibleCount: number;
  strategicDueCount: number;
  universeCursorGalaxy: number;
  universeCursorSystem: number;
  universePagesDone: number;
  universeTotalPages: number;
  activeSweepMode: string;
  sweepInProgress: boolean;
  scannerDirty: boolean;
  savingScanner: boolean;
  busyMode: string | null;
  statusReadoutText: string;
  onHomeRunsChange: (raw: string) => void;
  onHomeMinDelayChange: (raw: string) => void;
  onStrategicBudgetChange: (raw: string) => void;
  onStrategicIntervalChange: (raw: string) => void;
  onStrategicMinSpaciaChange: (raw: string) => void;
  onHomeRunsBlur: () => void;
  onHomeMinDelayBlur: () => void;
  onStrategicBudgetBlur: () => void;
  onStrategicIntervalBlur: () => void;
  onStrategicMinSpaciaBlur: () => void;
  onSaveScanner: () => void;
  onRunHomeSweep: () => void;
  onRunStrategicSweep: () => void;
  onRunUniverseSweep: () => void;
  onStopSweep: () => void;
  onResetUniverseCursor: () => void;
}

export const SectorsSplitPolicyCard: React.FC<SectorsSplitPolicyCardProps> = ({
  homeGalaxy,
  homeRunsInput,
  homeMinDelayInput,
  strategicBudgetInput,
  strategicIntervalInput,
  strategicMinSpaciaInput,
  parsedHomeRuns,
  parsedHomeMinDelay,
  strategicEligibleCount,
  strategicDueCount,
  universeCursorGalaxy,
  universeCursorSystem,
  universePagesDone,
  universeTotalPages,
  activeSweepMode,
  sweepInProgress,
  scannerDirty,
  savingScanner,
  busyMode,
  statusReadoutText,
  onHomeRunsChange,
  onHomeMinDelayChange,
  onStrategicBudgetChange,
  onStrategicIntervalChange,
  onStrategicMinSpaciaChange,
  onHomeRunsBlur,
  onHomeMinDelayBlur,
  onStrategicBudgetBlur,
  onStrategicIntervalBlur,
  onStrategicMinSpaciaBlur,
  onSaveScanner,
  onRunHomeSweep,
  onRunStrategicSweep,
  onRunUniverseSweep,
  onStopSweep,
  onResetUniverseCursor,
}) => {
  const safeUniTot = Math.max(1, universeTotalPages);
  const clampedDone = Math.max(0, Math.min(safeUniTot, universePagesDone));
  const uniPct = Math.max(0, Math.min(100, (clampedDone / safeUniTot) * 100));
  const cursorLabel = `${String(universeCursorGalaxy).padStart(2, "0")}:${String(universeCursorSystem).padStart(3, "0")}`;
  const delayTag = `>=${parsedHomeMinDelay.toFixed(2).replace(/\.?0+$/, (m) => (m.startsWith(".") ? "" : m))}s/page`;
  const homeCadence =
    parsedHomeRuns <= 0
      ? `Auto OFF (manual only) · ${delayTag} · 400 sys`
      : `Every ${(24 / parsedHomeRuns).toFixed(1)}h · ${delayTag} · 400 sys via arrows`;
  const uniBtnLabel =
    busyMode === "universe" || (sweepInProgress && activeSweepMode === "universe")
      ? "Scanning Universe..."
      : clampedDone > 0 && clampedDone < safeUniTot
        ? `Resume Universe (${cursorLabel})`
        : "Start Universe Scan";

  return (
    <article className="hud-window sector-scanner-window" id="sectors-scanner-panel">
      <div className="window-bar window-bar-wrap">
        <div className="window-title-group">
          <span className="module-code tabular">SCN</span>
          <h2>3-Mode Galaxy Scanner</h2>
          <span className="module-meta tabular" id="sec-split-readout">
            {statusReadoutText}
          </span>
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            id="btn-sec-stop-sweep"
            disabled={!sweepInProgress && busyMode === null}
            onClick={onStopSweep}
          >
            Stop Active Scan
          </button>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            id="btn-sec-save-scanner"
            disabled={savingScanner}
            onClick={onSaveScanner}
          >
            {savingScanner ? "Saving..." : scannerDirty ? "Apply Scanner*" : "Apply Scanner"}
          </button>
        </div>
      </div>

      <div className="sector-modes-grid">
        <div className="sector-mode-card" id="sec-mode-home">
          <div className="sector-mode-head">
            <span className="kpi-label tabular">{`1 · Current Galaxy Sweep (G${homeGalaxy})`}</span>
            <span className="sector-queue-badge tabular">1–400 ARROWS</span>
          </div>
          <div className="sector-split-controls">
            <label className="sector-split-field tabular" htmlFor="sec-home-runs-per-day">
              Runs/Day
              <input
                type="number"
                id="sec-home-runs-per-day"
                min={0}
                max={24}
                step={1}
                value={homeRunsInput}
                onChange={(e) => onHomeRunsChange(e.target.value)}
                onBlur={onHomeRunsBlur}
              />
            </label>
            <label className="sector-split-field tabular" htmlFor="sec-home-min-delay">
              Min Delay (s)
              <input
                type="number"
                id="sec-home-min-delay"
                min={0}
                max={60}
                step={0.05}
                value={homeMinDelayInput}
                onChange={(e) => onHomeMinDelayChange(e.target.value)}
                onBlur={onHomeMinDelayBlur}
              />
            </label>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-sec-run-home-sweep"
              disabled={sweepInProgress || busyMode !== null}
              onClick={onRunHomeSweep}
            >
              {busyMode === "home" || (sweepInProgress && activeSweepMode === "home")
                ? "Sweeping Home..."
                : `Run G${homeGalaxy} Sweep`}
            </button>
          </div>
          <span className="kpi-sub tabular" id="sec-home-readout">
            {homeCadence}
          </span>
        </div>

        <div className="sector-mode-card" id="sec-mode-strategic">
          <div className="sector-mode-head">
            <span className="kpi-label tabular">2 · Strategic Sector Sweep</span>
            <span className="sector-queue-badge tabular">{`G≠${homeGalaxy} SPACIA`}</span>
          </div>
          <div className="sector-split-controls">
            <label className="sector-split-field tabular" htmlFor="sec-strategic-budget">
              Budget
              <input
                type="number"
                id="sec-strategic-budget"
                min={0}
                max={400}
                step={10}
                value={strategicBudgetInput}
                onChange={(e) => onStrategicBudgetChange(e.target.value)}
                onBlur={onStrategicBudgetBlur}
              />
            </label>
            <label className="sector-split-field tabular" htmlFor="sec-strategic-interval">
              Min Int (m)
              <input
                type="number"
                id="sec-strategic-interval"
                min={5}
                max={1440}
                step={5}
                value={strategicIntervalInput}
                onChange={(e) => onStrategicIntervalChange(e.target.value)}
                onBlur={onStrategicIntervalBlur}
              />
            </label>
            <label className="sector-split-field tabular" htmlFor="sec-strategic-min-spacia">
              Min SPC
              <input
                type="number"
                id="sec-strategic-min-spacia"
                min={1}
                max={16}
                step={1}
                value={strategicMinSpaciaInput}
                onChange={(e) => onStrategicMinSpaciaChange(e.target.value)}
                onBlur={onStrategicMinSpaciaBlur}
              />
            </label>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-sec-run-strategic-sweep"
              disabled={sweepInProgress || busyMode !== null}
              onClick={onRunStrategicSweep}
            >
              {busyMode === "strategic" || (sweepInProgress && activeSweepMode === "strategic")
                ? "Refreshing..."
                : "Run Strategic Sweep"}
            </button>
          </div>
          <span className="kpi-sub tabular" id="sec-strategic-readout">
            {`${fmtInt(strategicDueCount)} due now / ${fmtInt(strategicEligibleCount)} out-of-galaxy Spacia sectors`}
          </span>
        </div>

        <div className="sector-mode-card" id="sec-mode-universe">
          <div className="sector-mode-head">
            <span className="kpi-label tabular">3 · Full Universe Scan</span>
            <span className="sector-queue-badge tabular">MANUAL ARROWS</span>
          </div>
          <div className="sector-split-controls">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-sec-run-universe-sweep"
              disabled={sweepInProgress || busyMode !== null}
              onClick={onRunUniverseSweep}
            >
              {uniBtnLabel}
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-sec-reset-universe-cursor"
              disabled={sweepInProgress || busyMode !== null}
              onClick={onResetUniverseCursor}
            >
              Reset 01:001
            </button>
          </div>
          <div
            className="sector-split-bar"
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={safeUniTot}
            aria-valuenow={clampedDone}
            aria-label="Full Universe Scan progress"
          >
            <span className="sector-split-discovery" style={{ width: `${uniPct}%` }} />
          </div>
          <span className="kpi-sub tabular" id="sec-universe-progress">
            {`Cursor [${cursorLabel}] · ${fmtInt(clampedDone)} / ${fmtInt(safeUniTot)} (${uniPct.toFixed(1)}%)`}
          </span>
        </div>
      </div>
    </article>
  );
};
