import React from "react";
import { feedbackKindForError, safeFiniteNumber } from "../../api/httpClient";
import { useConsoleActions, useDashboard } from "../../store";

export type EconomyFocusMode = "starbases" | "growth" | "rank";

interface ForecastRow {
  label: string;
  detail: string;
}

interface ModeCopy {
  title: string;
  badge: string;
  confirmLabel: string;
  summary: (opts: { savedPb: number; growthPb: number; starvH: number }) => string;
  forecasts: ForecastRow[];
  note: string;
}

const MODE_CONFIRM_COPY: Record<EconomyFocusMode, ModeCopy> = {
  starbases: {
    title: "Switch Economy Focus to Starbases",
    badge: "STARBASES · DEFAULT",
    confirmLabel: "Switch to Starbases",
    summary: ({ savedPb }) =>
      `Restores your saved payback_window_days (${savedPb}d), planner_valuation, and today's ` +
      `Starbase-first Hub sink & horizon reserve identically. Triggers an immediate AI replan. ` +
      `Config Optimizer and Blast furnace rules stay untouched.`,
    forecasts: [
      {
        label: "Pessimistic (0.5× F, 1.5× L30+, 0.85× H · +1%/24h renewal)",
        detail:
          "31 Dec: 3.65M pts, 660 owned SB (20×) · Day 60: 4.79M pts, 1,115 SB (20×) · " +
          "1-year: 15.22M pts, 5,288 SB (10.0×) · +1%/24h stops: 2028-03-10 (Day 467)",
      },
      {
        label: "Clean Endogenous (1.0× F/L30+/H · +1%/24h renewal)",
        detail:
          "31 Dec: 4.53M pts, 1,012 owned SB (20×) · Day 60: 6.39M pts, 1,757 SB (20×) · " +
          "1-year: 21.15M pts, 7,661 SB (7.38×) · +1%/24h stops: 2027-10-13 (Day 318)",
      },
    ],
    note:
      "Forecast of 29 Nov 2026 (baseline: 97 owned SB, 1.56M / 1,562,134 pts) with Page 22 endogenous +1%/24h Speed-Up " +
      "renewal law. Switching modes never mutates your saved payback_window_days, planner_valuation, " +
      "or starbase_sink_enabled.",
  },
  growth: {
    title: "Switch Economy Focus to Growth",
    badge: "GROWTH · ROW 5B",
    confirmLabel: "Switch to Growth",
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
        label: "Pessimistic (0.5× F, 1.5× L30+, 0.85× H · +1%/24h renewal)",
        detail:
          "31 Dec: 14.55M pts, 1,053 owned SB (+393 vs Starbases, 20×) · Day 60: 22.10M pts, 2,551 SB (10×) · " +
          "1-year: 41.67M pts, 10,379 SB (2.11×) · +1%/24h stops: 2027-08-13 (Day 257)",
      },
      {
        label: "Clean Endogenous (1.0× F/L30+/H · +1%/24h renewal)",
        detail:
          "31 Dec: 15.96M pts, 1,570 owned SB (+558 vs Starbases, 20×) · Day 60: 25.17M pts, 3,780 SB (10×) · " +
          "1-year: 46.25M pts, 12,210 SB (1.84×) · +1%/24h stops: 2027-05-07 (Day 159)",
      },
    ],
    note:
      "Forecast of 29 Nov 2026 (baseline: 97 owned SB, 1.56M / 1,562,134 pts) with Page 22 endogenous +1%/24h Speed-Up " +
      "renewal law; Growth builds toward Config Optimizer goals under Row 5b-168h (bells at 90% and " +
      "100%, no auto-switch). Switching back restores your exact Starbases settings.",
  },
  rank: {
    title: "Switch Economy Focus to Rank",
    badge: "RANK · POINTS 1:1:1",
    confirmLabel: "Switch to Rank",
    summary: ({ savedPb }) =>
      `Derives plan-time 1:1:1:0 points valuation (Pig/Metal/Kry = 1, Spice = 0 outside active ` +
      `Merchant windows; payback cutoff off; field-using buildings capped at Config Optimizer goals) ` +
      `without changing your saved payback_window_days (${savedPb}d), planner_valuation, or ` +
      `starbase_sink_enabled. Blast furnaces run demand-driven (ON only for funded non-starbase ` +
      `Metal needs or >=99%/95% Pig storage overflow — never for the Starbase sink). Leftover ` +
      `loot Metal still builds Starbases after Hub lender and colony reserves (paused while a ` +
      `Merchant window is active). Merchant converts surplus Spice, Metal, and excess Kryptonite ` +
      `(1 K -> 2 P) into Pig:Kry and never sells Pig iron for Metal. Triggers an immediate AI replan.`,
    forecasts: [
      {
        label: "Pessimistic (0.5× F, 1.5× L30+, 0.85× H · +1%/24h renewal)",
        detail:
          "31 Dec: 21.25M pts, 289 owned SB (20×) · Day 60: 39.91M pts, 301 SB (10×) · " +
          "1-year: 122.18M pts (123.69M w/ Merchant), 1,936 SB (1.66×) · " +
          "+1%/24h stops: 2027-03-27 (Day 118) · " +
          "Starbase cost: -3,352 SB/yr vs Starbases / -8,442 SB/yr vs Growth",
      },
      {
        label: "Clean Endogenous (1.0× F/L30+/H · +1%/24h renewal)",
        detail:
          "31 Dec: 24.87M pts, 387 owned SB (20×) · Day 60: 44.89M pts, 616 SB (10×) · " +
          "1-year: 127.53M pts (131.45M w/ Merchant), 2,255 SB (1.64×) · " +
          "+1%/24h stops: 2027-03-15 (Day 106) · " +
          "Starbase cost: -5,406 SB/yr vs Starbases / -9,955 SB/yr vs Growth",
      },
    ],
    note:
      "Forecast of 29 Nov 2026 (baseline: 97 owned SB, 1.56M / 1,562,134 pts) — Trade-off: Rank climbs ~3× faster in points than Growth (~6–8× faster than Starbases) by " +
      "stopping smelting loss (2 Pig -> 1 Metal), at a cost of 3,352–5,406 fewer Starbases/year vs " +
      "Starbases (8,442–9,955 fewer vs Growth) and earlier +1%/24h Speed-Up renewal expiry. " +
      "Config Optimizer stays tuned to Starbases; switching back restores your exact settings.",
  },
};

function normalizeMode(raw: unknown): EconomyFocusMode {
  const norm = String(raw || "").trim().toLowerCase();
  if (norm === "rank") return "rank";
  if (norm === "growth") return "growth";
  return "starbases";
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
        target === "rank"
          ? "Economy Focus switched to Rank (points 1:1:1, demand-driven furnaces, leftover loot -> Starbases). AI replan queued."
          : target === "growth"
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
  const groupModClass =
    currentMode === "rank" ? " is-rank" : currentMode === "growth" ? " is-growth" : "";
  const groupTitle =
    currentMode === "rank"
      ? "Economy Focus: Rank (points 1:1:1, demand-driven Blast furnaces, leftover loot -> Starbases)"
      : currentMode === "growth"
        ? `Economy Focus: Growth (${growthPb}d payback, lender first, leftovers -> Starbases, ${starvH}h FIFO-1 bound)`
        : `Economy Focus: Starbases (saved ${savedPb}d payback, Starbase-first Hub sink)`;

  return (
    <>
      <div
        className={`economy-focus-toggle tabular${groupModClass}`}
        id="hud-economy-focus-toggle"
        role="group"
        aria-label="Economy focus"
        title={groupTitle}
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
        <button
          type="button"
          id="btn-focus-rank"
          className={`btn btn-secondary btn-sm economy-focus-btn${currentMode === "rank" ? " is-active is-rank" : ""}`}
          aria-pressed={currentMode === "rank" ? "true" : "false"}
          disabled={!hasDashboard || saving}
          onClick={() => onSelectOption("rank")}
        >
          Rank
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
              <p className="economy-focus-dialog-note">{confirmCopy.note}</p>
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
                {saving ? "Switching..." : confirmCopy.confirmLabel}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
};

export default EconomyFocusToggle;
