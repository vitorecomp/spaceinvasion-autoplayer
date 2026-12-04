import React, { useEffect } from "react";
import type {
  BrowserRestartStatusData,
  CommanderFlowData,
  GateLedgerEventData,
  GateProbationData,
  PadReserveData,
  PadReserveResourcesData,
  ResearchQueueItemData,
  SpacePassClaimHoldPayload,
  StarbaseStatusData,
  UrplasmaStatusData,
} from "../../types/api";
import { finiteNum, fmtCompact, fmtInt } from "../../utils/formatters";
import {
  formatGateActionKinds,
  formatGateAge,
  formatGateDuration,
  formatGatePagesSummary,
  normalizeGateEntry,
} from "../../utils/gateFormat";
import {
  DashboardResourceReadout,
  type DashboardResourceReadoutProps,
} from "./DashboardResourceReadout";
import { ResearchQueueTable } from "../research/ResearchQueueTable";

function reserveBundleTotal(b?: PadReserveResourcesData | null): number {
  if (!b) return 0;
  return (
    Math.max(0, finiteNum(b.pig_iron, 0)) +
    Math.max(0, finiteNum(b.metal, 0)) +
    Math.max(0, finiteNum(b.kryptonite, 0)) +
    Math.max(0, finiteNum(b.spice, 0))
  );
}

function fmtReserveBundle(b?: PadReserveResourcesData | null): string {
  if (!b) return "0";
  const parts: string[] = [];
  const pig = Math.max(0, finiteNum(b.pig_iron, 0));
  const met = Math.max(0, finiteNum(b.metal, 0));
  const kry = Math.max(0, finiteNum(b.kryptonite, 0));
  const spi = Math.max(0, finiteNum(b.spice, 0));
  if (pig > 0) parts.push(`Pig ${fmtCompact(pig)}`);
  if (met > 0) parts.push(`M ${fmtCompact(met)}`);
  if (kry > 0) parts.push(`K ${fmtCompact(kry)}`);
  if (spi > 0) parts.push(`S ${fmtCompact(spi)}`);
  return parts.length > 0 ? parts.join(" ") : "0";
}

function fmtRestartCountdown(nextTs: unknown, nowSec: number | null): string {
  const target = finiteNum(nextTs, null);
  if (target === null || target <= 0) return "—";
  const now = finiteNum(nowSec, Math.floor(Date.now() / 1000)) ?? Math.floor(Date.now() / 1000);
  const delta = Math.round(target - now);
  if (delta <= 0) return "due now";
  const mins = Math.floor(delta / 60);
  if (mins < 60) return `in ${Math.max(1, mins)}m`;
  const hrs = Math.floor(mins / 60);
  const remMin = mins % 60;
  return remMin > 0 ? `in ${hrs}h ${remMin}m` : `in ${hrs}h`;
}

function fmtEndHours(val: unknown): string {
  const n = finiteNum(val, null);
  return n === null ? "—" : `${n.toFixed(1)}h left`;
}

function fmtFlowRate(val: unknown): string {
  const n = finiteNum(val, null);
  return n === null ? "—" : n.toFixed(1);
}

function fmtFlowMinutes(val: unknown): string {
  const n = finiteNum(val, null);
  return n === null ? "—" : `${n.toFixed(1)}m`;
}

function fmtWakeSec(val: unknown): string {
  const n = finiteNum(val, null);
  return n === null ? "—" : `${Math.round(n)}s`;
}

export interface DashboardTelemetryDetailsProps {
  latestGate?: GateLedgerEventData | null;
  gateProbation?: GateProbationData | null;
  commanderFlow?: CommanderFlowData | null;
  starbases?: StarbaseStatusData | null;
  spacePassClaimHold?: SpacePassClaimHoldPayload | null;
  padReserve?: PadReserveData | null;
  browserRestart?: BrowserRestartStatusData | null;
  effNowSec?: number | null;
  urplasma?: UrplasmaStatusData | null;
  researchQueue?: ResearchQueueItemData[] | null;
}

export function countTelemetryDetailEntries(props: DashboardTelemetryDetailsProps): number {
  let count = 0;
  if (normalizeGateEntry(props.latestGate)) count += 1;
  if (props.commanderFlow) count += 1;
  if (props.gateProbation?.active) count += 1;
  if (props.starbases?.account_end_utc) count += 1;
  if (props.spacePassClaimHold) count += 1;
  if (props.padReserve) count += 1;
  if (props.browserRestart) count += 1;
  if (props.urplasma) count += 1;
  if (props.researchQueue && props.researchQueue.length > 0) count += 1;
  return count;
}

export interface DashboardTelemetryModalProps
  extends Omit<DashboardResourceReadoutProps, "withDomIds">,
    DashboardTelemetryDetailsProps {
  sectorTitleText: string;
  onClose: () => void;
}

export const DashboardTelemetryModal: React.FC<DashboardTelemetryModalProps> = ({
  sectorTitleText,
  hasResourceScope,
  scopedResources,
  scopedStorage,
  scopedEcon,
  energyValText,
  energyRatioText,
  dashRankText,
  dashAzText,
  dashPtsHrText,
  dashSpiceHrText,
  latestGate = null,
  gateProbation = null,
  commanderFlow = null,
  starbases = null,
  spacePassClaimHold = null,
  padReserve = null,
  browserRestart = null,
  effNowSec = null,
  urplasma = null,
  researchQueue = null,
  onClose,
}) => {
  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const gateEntry = normalizeGateEntry(latestGate);
  const flowWakeTitle = commanderFlow?.current_wake_reason || undefined;
  const urRealPct =
    urplasma?.realized_share != null ? `${Math.round(urplasma.realized_share * 100)}%` : "—";
  const urTgtPct =
    urplasma?.target_share != null ? `${Math.round(urplasma.target_share * 100)}%` : "30%";
  const urBalText = urplasma?.balance != null ? `${fmtInt(urplasma.balance)} UP` : "— UP";
  const urGlobalText =
    urplasma?.global_balance != null ? ` / global ${fmtInt(urplasma.global_balance)} UP` : "";
  const rqList = Array.isArray(researchQueue) ? researchQueue : [];
  const rqRunningCount = rqList.filter((q) => q.state === "running").length;
  const rqQueuedCount = rqList.length - rqRunningCount;
  const rqCountLabel =
    rqList.length === 0
      ? "0 items"
      : rqRunningCount > 0
        ? `${rqRunningCount} running · ${rqQueuedCount} queued`
        : `${rqList.length} ${rqList.length === 1 ? "item" : "items"}`;
  const rqPreview = rqList
    .slice(0, 3)
    .map((q) => `#${q.position} ${q.research_name} Lv.${q.target_level} [${q.state}]`)
    .join(" → ");

  const hasAnyTelemetry =
    Boolean(gateEntry) ||
    Boolean(commanderFlow) ||
    Boolean(gateProbation?.active) ||
    Boolean(starbases?.account_end_utc) ||
    Boolean(spacePassClaimHold) ||
    Boolean(padReserve) ||
    Boolean(browserRestart) ||
    Boolean(urplasma);

  return (
    <div
      className="notif-modal-backdrop dash-telemetry-modal-backdrop"
      id="dash-telemetry-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="dash-telemetry-modal-title"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="notif-modal-card dash-telemetry-modal-card">
        <div className="window-bar">
          <div className="window-title-group">
            <span className="module-code tabular">SEC</span>
            <h2 id="dash-telemetry-modal-title">Resources &amp; Runtime Telemetry</h2>
          </div>
          <div className="dash-telemetry-bar-actions">
            <span className="module-meta tabular">{sectorTitleText}</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm modal-close-btn"
              id="btn-dash-telemetry-close"
              onClick={onClose}
            >
              Close
            </button>
          </div>
        </div>

        <div className="dash-telemetry-modal-body">
          <section
            className="dash-telemetry-modal-section"
            aria-label="Resources and hourly net flow"
          >
            <div className="dash-telemetry-section-head tabular">
              <span>RESOURCES &amp; HOURLY NET FLOW</span>
              <span>{sectorTitleText}</span>
            </div>
            <div className="telemetry-core">
              <DashboardResourceReadout
                hasResourceScope={hasResourceScope}
                scopedResources={scopedResources}
                scopedStorage={scopedStorage}
                scopedEcon={scopedEcon}
                energyValText={energyValText}
                energyRatioText={energyRatioText}
                dashRankText={dashRankText}
                dashAzText={dashAzText}
                dashPtsHrText={dashPtsHrText}
                dashSpiceHrText={dashSpiceHrText}
                withDomIds={false}
              />
            </div>
          </section>

          <section
            className="dash-telemetry-modal-section"
            aria-label="Runtime and automation telemetry"
          >
            <div className="dash-telemetry-section-head tabular">
              <span>RUNTIME &amp; AUTOMATION TELEMETRY</span>
            </div>
            {hasAnyTelemetry ? (
              <div className="dash-telemetry-modal-grid">
                {gateEntry ? (
                  <div
                    className="dash-telemetry-card tabular"
                    id="dash-latest-gate"
                    title={gateEntry.message || undefined}
                  >
                    <span className="dash-latest-gate-tag">LAST GATE</span>
                    <span className="dash-telemetry-card-copy">
                      {formatGateAge(gateEntry.ts)} · cmd {gateEntry.command_kind || "—"} · page{" "}
                      {gateEntry.requested_page || "—"} · {formatGatePagesSummary(gateEntry)} · prev{" "}
                      {formatGateDuration(gateEntry.seconds_since_previous_gate_cleared)} · acts{" "}
                      {formatGateActionKinds(gateEntry.last_executed_action_kinds)}
                    </span>
                  </div>
                ) : null}

                {commanderFlow ? (
                  <div
                    className="dash-telemetry-card tabular"
                    id="dash-commander-flow"
                    title={flowWakeTitle}
                  >
                    <span className="dash-latest-gate-tag">CMD FLOW</span>
                    <span className="dash-telemetry-card-copy">
                      {fmtFlowRate(commanderFlow.actions_per_hour)} acts/h ·{" "}
                      {fmtFlowRate(commanderFlow.raids_per_hour)} raids/h · raid wait{" "}
                      {fmtFlowMinutes(commanderFlow.raid_wait_median_minutes)}/
                      {fmtFlowMinutes(commanderFlow.raid_wait_p90_minutes)} (p90) · sweep-def{" "}
                      {fmtInt(commanderFlow.sweep_deferred_ticks_24h ?? 0)} · gal views{" "}
                      {fmtInt(commanderFlow.galaxy_views_since_gate ?? 0)} · wake{" "}
                      {fmtWakeSec(commanderFlow.current_wake_seconds)}
                      {commanderFlow.quiet_hours_active
                        ? ` · QUIET (${commanderFlow.quiet_hours_utc || "UTC"})`
                        : ""}
                      {gateProbation?.active
                        ? ` · ${gateProbation.label || `probation until ${gateProbation.until_hhmm_utc || "—"}`} UTC`
                        : ""}
                    </span>
                  </div>
                ) : null}

                {gateProbation?.active ? (
                  <div
                    className="dash-telemetry-card is-warn tabular"
                    id="dash-gate-probation"
                    title={gateProbation.reason || undefined}
                  >
                    <span className="dash-latest-gate-tag">PROBATION</span>
                    <span className="dash-telemetry-card-copy">
                      {gateProbation.label ||
                        `probation until ${gateProbation.until_hhmm_utc || "—"}`}{" "}
                      UTC ·{" "}
                      {gateProbation.reason ||
                        "Post-gate probation active after gate clear; optional sweeps, spying, attacks, harvests, transports, loans, convoys, throttles, and message hygiene wait."}
                    </span>
                  </div>
                ) : null}

                {starbases?.account_end_utc ? (
                  <div className="dash-telemetry-card tabular" id="dash-end-date">
                    <span className="dash-latest-gate-tag">END DATE</span>
                    <span className="dash-telemetry-card-copy">
                      {starbases.account_end_utc} · {fmtEndHours(starbases.end_hours_left)} ·{" "}
                      expected starbases {starbases.expected_starbases_at_end ?? "—"} (docked{" "}
                      {fmtInt(starbases.docked ?? 0)} · q {fmtInt(starbases.queued ?? 0)})
                    </span>
                  </div>
                ) : null}

                {spacePassClaimHold ? (
                  <div
                    className={`dash-telemetry-card tabular${spacePassClaimHold.held ? " is-warn" : ""}`}
                    id="dash-space-pass-hold"
                  >
                    <span className="dash-latest-gate-tag">
                      {spacePassClaimHold.held ? "PASS HOLD" : "PASS READY"}
                    </span>
                    <span className="dash-telemetry-card-copy">
                      {spacePassClaimHold.task_name || "Assistant pack"} ·{" "}
                      {spacePassClaimHold.reason || "—"}
                      {spacePassClaimHold.latest_claim_utc
                        ? ` · latest claim ${spacePassClaimHold.latest_claim_utc}`
                        : ""}
                      {spacePassClaimHold.dashboard_line
                        ? ` · ${spacePassClaimHold.dashboard_line}`
                        : ""}
                    </span>
                  </div>
                ) : null}

                {padReserve ? (
                  <div className="dash-telemetry-card tabular" id="dash-pad-reserve">
                    <span className="dash-latest-gate-tag">PAD RESERVE</span>
                    <span className="dash-telemetry-card-copy">
                      {padReserve.planet_coords ? `[${padReserve.planet_coords}] · ` : ""}
                      total {fmtReserveBundle(padReserve.total)}
                      {` · working ${fmtReserveBundle(padReserve.working)}`}
                      {` · manual queue ${fmtReserveBundle(padReserve.manual_queue)}`}
                      {` · research ${fmtReserveBundle(padReserve.research)}`}
                      {reserveBundleTotal(padReserve.other) > 0
                        ? ` · other ${fmtReserveBundle(padReserve.other)}`
                        : ""}
                    </span>
                  </div>
                ) : null}

                {browserRestart ? (
                  <div
                    className="dash-telemetry-card tabular"
                    id="dash-browser-restart"
                    title={
                      (browserRestart.blockers && browserRestart.blockers.length > 0
                        ? browserRestart.blockers.join("; ")
                        : browserRestart.quiet_note) || undefined
                    }
                  >
                    <span className="dash-latest-gate-tag">BROWSER RESTART</span>
                    <span className="dash-telemetry-card-copy">
                      last{" "}
                      {browserRestart.last_restart_ts
                        ? `${formatGateAge(browserRestart.last_restart_ts)} (${browserRestart.last_result || "ok"})`
                        : browserRestart.last_result === "failed"
                          ? "failed"
                          : "none"}{" "}
                      · next{" "}
                      {browserRestart.in_progress
                        ? "restarting now"
                        : browserRestart.enabled === false
                          ? "off"
                          : browserRestart.standing_save_deferring
                            ? "waiting save launch"
                            : fmtRestartCountdown(browserRestart.next_restart_ts, effNowSec)}
                      {browserRestart.quiet_shifted && browserRestart.quiet_note
                        ? ` (${browserRestart.quiet_note})`
                        : ""}
                    </span>
                  </div>
                ) : null}

                {urplasma ? (
                  <div className="dash-telemetry-card tabular" id="dash-urplasma">
                    <span className="dash-latest-gate-tag">URPLASMA</span>
                    <span className="dash-telemetry-card-copy">
                      {urBalText}
                      {urGlobalText} · {fmtInt(urplasma.runs_completed ?? 0)} runs (+
                      {fmtInt(urplasma.urplasma_earned ?? 0)} UP) · share {urRealPct} / target{" "}
                      {urTgtPct}
                      {urplasma.lab_decision_line ? ` · ${urplasma.lab_decision_line}` : ""}
                      {urplasma.next_label ? ` · next ${urplasma.next_label}` : ""}
                      {rqPreview ? ` · queue: ${rqPreview}` : ""}
                    </span>
                  </div>
                ) : null}
              </div>
            ) : (
              <p className="dash-telemetry-empty muted">No runtime telemetry available yet.</p>
            )}
          </section>

          <section
            className="dash-telemetry-modal-section"
            id="dash-telemetry-research-queue"
            aria-label="Research queue"
          >
            <div className="dash-telemetry-section-head tabular">
              <span>RESEARCH QUEUE</span>
              <span>{rqCountLabel}</span>
            </div>
            <ResearchQueueTable
              queue={rqList}
              tableId="dash-telemetry-research-queue-table"
              wrapClassName="table-wrap dash-telemetry-rq-wrap"
              emptyMessage="No research queue items planned yet."
              emptyClassName="dash-telemetry-empty muted"
            />
          </section>
        </div>
      </div>
    </div>
  );
};
