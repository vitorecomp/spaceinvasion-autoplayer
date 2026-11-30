import React from "react";
import { feedbackKindForError, safeFiniteNumber } from "../../api/httpClient";
import { useConsoleActions, useDashboard } from "../../store";

export type EconomyFocusMode = "starbases" | "growth";

interface ForecastRow {
  label: string;
  detail: string;
}

interface ModeCopy {
  title: string;
  badge: string;
  summary: (opts: { savedPb: number; growthPb: number; starvH: number }) => string;
  forecasts: ForecastRow[];
}

const MODE_CONFIRM_COPY: Record<EconomyFocusMode, ModeCopy> = {
  growth: {
    title: "Switch Economy Focus to Growth",
    badge: "GROWTH · ROW 5B",
    summary: ({ savedPb, growthPb, starvH }) =>
      `Derives a ${growthPb}d AI-Planner payback window without changing your saved ` +
      `payback_window_days (${savedPb}d) or starbase_sink_enabled, keeping field-using ` +
      `buildings capped at each planet's Config Optimizer goals (research stays uncapped). ` +
      `Hub lender funds colony steps before P2 Starbase sink orders, hourly leftovers still ` +
      `build Starbases, and a single FIFO-1 sink reserve activates after ${starvH}h ` +
      `loan-short (released when funded). Triggers an immediate AI replan; Blast furnace ` +
      `rules stay untouched.`,
    forecasts: [
      {
        label: "Pessimistic (high gate / loss floor)",
        detail:
          "31 Dec: 1,111 owned SB (+451 vs Starbases) · break-even 12 Dec 2026 (Day 13) · " +
          "Day 60: 2,679 SB · 1-year: 13,371 SB (2.15×, 54.6M pts)",
      },
      {
        label: "Clean Endogenous (normal loot / flow)",
        detail:
          "31 Dec: 1,885 owned SB (+873 vs Starbases) · break-even 11 Dec 2026 (Day 12) · " +
          "Day 60: 4,252 SB · 1-year: 20,422 SB (2.32×, 72.2M pts)",
      },
    ],
  },
  starbases: {
    title: "Switch Economy Focus to Starbases",
    badge: "STARBASES · DEFAULT",
    summary: ({ savedPb }) =>
      `Restores your saved payback_window_days (${savedPb}d) and today's Starbase-first ` +
      `Hub sink & horizon reserve identically. Triggers an immediate AI replan. ` +
      `Blast furnace rules stay untouched.`,
    forecasts: [
      {
        label: "Pessimistic (high gate / loss floor)",
        detail: "31 Dec: 660 owned SB · Day 60: 1,115 SB · 1-year: 6,225 SB (17.3M pts)",
      },
      {
        label: "Clean Endogenous (normal loot / flow)",
        detail: "31 Dec: 1,012 owned SB · Day 60: 1,757 SB · 1-year: 8,787 SB (23.7M pts)",
      },
    ],
  },
};

function normalizeMode(raw: unknown): EconomyFocusMode {
  return String(raw || "").trim().toLowerCase() === "growth" ? "growth" : "starbases";
}

export const EconomyFocusToggle: React.FC = () => {
  const dashboard = useDashboard();
  const { setDashboard, apiCommand, loadDashboard, setConfigSaving, bumpDashboardSeq, showFeedback } =
    useConsoleActions();
  const [pendingMode, setPendingMode] = React.useState<EconomyFocusMode | null>(null);
  const [saving, setSaving] = React.useState(false);

  const hasDashboard = Boolean(dashboard);
  const currentMode = normalizeMode(dashboard?.config?.economy_focus);
  const savedPb = Math.round(safeFiniteNumber(dashboard?.config?.payback_window_days, 14) ?? 14);
  const growthPb = Math.round(
    safeFiniteNumber(dashboard?.config?.economy_focus_growth_payback_days, 30) ?? 30
  );
  const starvH = Math.round(
    safeFiniteNumber(dashboard?.config?.economy_focus_loan_starvation_hours, 168) ?? 168
  );

  React.useEffect(() => {
    if (!pendingMode || saving) return;
    const onKeyDown = (evt: KeyboardEvent) => {
      if (evt.key === "Escape") {
        setPendingMode(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [pendingMode, saving]);

  const onSelectOption = (target: EconomyFocusMode) => {
    if (!hasDashboard || saving || target === currentMode) return;
    setPendingMode(target);
  };

  const onConfirmSwitch = async () => {
    if (!dashboard || !pendingMode || saving) return;
    const target = pendingMode;
    setSaving(true);
    setConfigSaving((c) => c + 1);
    bumpDashboardSeq();
    try {
      await apiCommand({
        command: "update_config",
        config: { economy_focus: target },
      });
      setDashboard((prev) =>
        prev
          ? {
              ...prev,
              config: { ...(prev.config || {}), economy_focus: target },
            }
          : prev
      );
      setPendingMode(null);
      showFeedback(
        target === "growth"
          ? `Economy Focus switched to Growth (${growthPb}d payback, lender first, leftovers -> Starbases). AI replan queued.`
          : `Economy Focus switched to Starbases (saved ${savedPb}d payback, Starbase-first Hub sink). AI replan queued.`,
        "ok"
      );
      await loadDashboard({ refresh: false, preserveConfig: false, force: true });
    } catch (err: any) {
      showFeedback(`Failed switching Economy Focus: ${err.message}`, feedbackKindForError(err));
    } finally {
      setConfigSaving((c) => Math.max(0, c - 1));
      setSaving(false);
    }
  };

  const confirmCopy = pendingMode ? MODE_CONFIRM_COPY[pendingMode] : null;

  return (
    <>
      <div
        className={`economy-focus-toggle tabular${currentMode === "growth" ? " is-growth" : ""}`}
        id="hud-economy-focus-toggle"
        role="group"
        aria-label="Economy focus"
        title={
          currentMode === "growth"
            ? `Economy Focus: Growth (${growthPb}d payback, lender first, leftovers -> Starbases, ${starvH}h FIFO-1 bound)`
            : `Economy Focus: Starbases (saved ${savedPb}d payback, Starbase-first Hub sink)`
        }
      >
        <button
          type="button"
          id="btn-focus-starbases"
          className={`btn btn-secondary btn-sm economy-focus-btn${currentMode === "starbases" ? " is-active" : ""}`}
          aria-pressed={currentMode === "starbases" ? "true" : "false"}
          disabled={!hasDashboard || saving}
          onClick={() => onSelectOption("starbases")}
        >
          Starbases
        </button>
        <button
          type="button"
          id="btn-focus-growth"
          className={`btn btn-secondary btn-sm economy-focus-btn${currentMode === "growth" ? " is-active is-growth" : ""}`}
          aria-pressed={currentMode === "growth" ? "true" : "false"}
          disabled={!hasDashboard || saving}
          onClick={() => onSelectOption("growth")}
        >
          Growth
        </button>
      </div>

      {pendingMode && confirmCopy ? (
        <div
          className="economy-focus-backdrop"
          id="economy-focus-confirm-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="economy-focus-confirm-title"
          onClick={(e) => {
            if (e.target === e.currentTarget && !saving) setPendingMode(null);
          }}
        >
          <div className="economy-focus-dialog">
            <div className="economy-focus-dialog-head">
              <h2 id="economy-focus-confirm-title">{confirmCopy.title}</h2>
              <span className="module-code tabular">{confirmCopy.badge}</span>
            </div>
            <div className="economy-focus-dialog-body">
              <p className="economy-focus-dialog-copy">
                {confirmCopy.summary({ savedPb, growthPb, starvH })}
              </p>
              <div className="economy-focus-forecasts" aria-label="Forecast comparison">
                {confirmCopy.forecasts.map((row) => (
                  <div key={row.label} className="economy-focus-forecast-row">
                    <span className="economy-focus-forecast-label">{row.label}</span>
                    <span className="economy-focus-forecast-detail tabular">{row.detail}</span>
                  </div>
                ))}
              </div>
              <p className="economy-focus-dialog-note">
                Baseline: 97 owned SB on 29 Nov dump (+6 live offset); Growth builds toward
                Config Optimizer goals under Row 5b-168h (bells at 90% and 100%, no auto-switch).
                Switching back restores your exact Starbases settings.
              </p>
            </div>
            <div className="economy-focus-dialog-foot">
              <button
                type="button"
                id="btn-economy-focus-cancel"
                className="btn btn-secondary btn-sm"
                disabled={saving}
                onClick={() => setPendingMode(null)}
              >
                Cancel
              </button>
              <button
                type="button"
                id="btn-economy-focus-confirm"
                className="btn btn-primary btn-sm"
                disabled={saving}
                onClick={() => void onConfirmSwitch()}
              >
                {saving
                  ? "Switching..."
                  : pendingMode === "growth"
                    ? "Switch to Growth"
                    : "Switch to Starbases"}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
};

export default EconomyFocusToggle;
