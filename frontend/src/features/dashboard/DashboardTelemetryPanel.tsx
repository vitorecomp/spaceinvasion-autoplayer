import React from "react";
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
import { finiteNum, fmtCompact, fmtInt, fmtRate } from "../../utils/formatters";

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
import {
  formatGateActionKinds,
  formatGateAge,
  formatGateDuration,
  formatGatePagesSummary,
  normalizeGateEntry,
} from "../../utils/gateFormat";

interface ResourceTrackSpec {
  idKey: "pig" | "metal" | "kryp" | "spice";
  code: string;
  name: string;
  amount: unknown;
  storage: unknown;
  hourlyRate: unknown;
  hasPlanet: boolean;
}

const ResourceTrackRow: React.FC<ResourceTrackSpec> = ({
  idKey,
  code,
  name,
  amount,
  storage,
  hourlyRate,
  hasPlanet,
}) => {
  if (!hasPlanet) {
    return (
      <div className="track-row">
        <div className="track-meta">
          <span className="track-code tabular">{code}</span>
          <span className="track-name">{name}</span>
        </div>
        <div className="track-bar-group">
          <div className="meter-track">
            <div className="meter-fill" id={`bar-${idKey}`} />
          </div>
        </div>
        <div className="track-values tabular">
          <span className="track-val" id={`val-${idKey}`}>
            —
          </span>
          <span className="track-cap" id={`cap-${idKey}`}>
            —
          </span>
          <span className="track-rate" id={`rate-${idKey}`}>
            —/h
          </span>
        </div>
      </div>
    );
  }

  const cap = finiteNum(storage, 0);
  const val = finiteNum(amount, null);
  const ratioPct = cap > 0 && val !== null ? (val / cap) * 100 : 0;
  const pct = Number.isFinite(ratioPct) ? Math.max(0, Math.min(100, Math.round(ratioPct))) : 0;

  const rateNum = hourlyRate == null ? null : finiteNum(hourlyRate, null);
  const rateText = hourlyRate == null ? "—/h" : fmtRate(hourlyRate);
  const rateNeg = hourlyRate != null && rateNum !== null && Math.round(rateNum) < 0;

  return (
    <div className="track-row">
      <div className="track-meta">
        <span className="track-code tabular">{code}</span>
        <span className="track-name">{name}</span>
      </div>
      <div className="track-bar-group">
        <div className="meter-track">
          <div
            className={`meter-fill${pct >= 85 ? " high" : ""}`}
            id={`bar-${idKey}`}
            style={{ transform: `scaleX(${pct / 100})` }}
          />
        </div>
      </div>
      <div className="track-values tabular">
        <span className="track-val" id={`val-${idKey}`}>
          {fmtInt(amount ?? 0)}
        </span>
        <span className="track-cap" id={`cap-${idKey}`}>
          {cap > 0 ? `/ ${fmtInt(cap)} (${pct}%)` : "—"}
        </span>
        <span className={`track-rate${rateNeg ? " is-neg" : ""}`} id={`rate-${idKey}`}>
          {rateText}
        </span>
      </div>
    </div>
  );
};

export interface DashboardTelemetryPanelProps {
  sectorTitleText: string;
  hasResourceScope: boolean;
  scopedResources: {
    pig_iron: unknown;
    metal: unknown;
    kryptonite: unknown;
    spice: unknown;
  };
  scopedStorage: {
    pig_iron: unknown;
    metal: unknown;
    kryptonite: unknown;
    spice: unknown;
  };
  scopedEcon: Record<string, any> | null;
  energyValText: string;
  energyRatioText: string;
  dashRankText: string;
  dashAzText: string;
  dashPtsHrText: string;
  dashSpiceHrText: string;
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

export const DashboardTelemetryPanel: React.FC<DashboardTelemetryPanelProps> = ({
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
}) => {
  const gateEntry = normalizeGateEntry(latestGate);
  const flowWakeTitle = commanderFlow?.current_wake_reason || undefined;
  const urRealPct = urplasma?.realized_share != null ? `${Math.round(urplasma.realized_share * 100)}%` : "—";
  const urTgtPct = urplasma?.target_share != null ? `${Math.round(urplasma.target_share * 100)}%` : "30%";
  const urBalText = urplasma?.balance != null ? `${fmtInt(urplasma.balance)} UP` : "— UP";
  const urGlobalText = urplasma?.global_balance != null ? ` / global ${fmtInt(urplasma.global_balance)} UP` : "";
  const rqPreview = (researchQueue ?? [])
    .slice(0, 3)
    .map((q) => `#${q.position} ${q.research_name} Lv.${q.target_level} [${q.state}]`)
    .join(" → ");
  return (
  <article className="hud-window">
    <div className="window-bar">
      <div className="window-title-group">
        <span className="module-code tabular">SEC</span>
        <h2>Resources &amp; Hourly Net Flow</h2>
      </div>
      <span className="module-meta tabular" id="command-subpath">
        <span id="planet-title">{sectorTitleText}</span>
      </span>
    </div>

    <div className="telemetry-core">
      <div className="track-list" aria-label="Planetary resource levels and net hourly flow">
        <ResourceTrackRow
          key="pig"
          idKey="pig"
          code="PIG"
          name="Pig Iron"
          amount={scopedResources.pig_iron}
          storage={scopedStorage.pig_iron}
          hourlyRate={scopedEcon?.pig_iron_per_hr}
          hasPlanet={hasResourceScope}
        />
        <ResourceTrackRow
          key="metal"
          idKey="metal"
          code="MET"
          name="Metal"
          amount={scopedResources.metal}
          storage={scopedStorage.metal}
          hourlyRate={scopedEcon?.metal_per_hr}
          hasPlanet={hasResourceScope}
        />
        <ResourceTrackRow
          key="kryp"
          idKey="kryp"
          code="KRY"
          name="Kryptonite"
          amount={scopedResources.kryptonite}
          storage={scopedStorage.kryptonite}
          hourlyRate={scopedEcon?.kryptonite_per_hr}
          hasPlanet={hasResourceScope}
        />
        <ResourceTrackRow
          key="spice"
          idKey="spice"
          code="SPI"
          name="Spice"
          amount={scopedResources.spice}
          storage={scopedStorage.spice}
          hourlyRate={scopedEcon?.spice_per_hr}
          hasPlanet={hasResourceScope}
        />
      </div>

      <div className="digital-readout-row">
        <div className="digital-counter">
          <div className="digital-counter-top">
            <span className="digital-tag tabular">ENG</span>
            <span className="digital-number tabular" id="val-energy">
              {energyValText}
            </span>
          </div>
          <span className="digital-sub tabular" id="energy-ratio">
            {energyRatioText}
          </span>
        </div>
        <div className="digital-counter">
          <div className="digital-counter-top">
            <span className="digital-tag tabular">RNK</span>
            <span className="digital-number tabular" id="dash-rank-val">
              {dashRankText}
            </span>
          </div>
          <span className="digital-sub tabular" id="dash-az-val">
            {dashAzText}
          </span>
        </div>
        <div className="digital-counter">
          <div className="digital-counter-top">
            <span className="digital-tag tabular">FLW</span>
            <span className="digital-number tabular" id="dash-pts-hr">
              {dashPtsHrText}
            </span>
          </div>
          <span className="digital-sub tabular" id="dash-spice-hr">
            {dashSpiceHrText}
          </span>
        </div>
      </div>
      {gateEntry ? (
        <div className="dash-latest-gate tabular" id="dash-latest-gate" title={gateEntry.message || undefined}>
          <span className="dash-latest-gate-tag">LAST GATE</span>
          <span>
            {formatGateAge(gateEntry.ts)} · cmd {gateEntry.command_kind || "—"} · page{" "}
            {gateEntry.requested_page || "—"} · {formatGatePagesSummary(gateEntry)} · prev{" "}
            {formatGateDuration(gateEntry.seconds_since_previous_gate_cleared)} · acts{" "}
            {formatGateActionKinds(gateEntry.last_executed_action_kinds)}
          </span>
        </div>
      ) : null}
      {commanderFlow ? (
        <div className="dash-latest-gate tabular" id="dash-commander-flow" title={flowWakeTitle}>
          <span className="dash-latest-gate-tag">CMD FLOW</span>
          <span>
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
          className="dash-latest-gate tabular"
          id="dash-gate-probation"
          title={gateProbation.reason || undefined}
        >
          <span className="dash-latest-gate-tag">PROBATION</span>
          <span>
            {gateProbation.label || `probation until ${gateProbation.until_hhmm_utc || "—"}`} UTC ·{" "}
            {gateProbation.reason ||
              "Post-gate probation active after gate clear; optional sweeps, spying, attacks, harvests, transports, loans, convoys, throttles, and message hygiene wait."}
          </span>
        </div>
      ) : null}
      {starbases?.account_end_utc ? (
        <div className="dash-latest-gate tabular" id="dash-end-date">
          <span className="dash-latest-gate-tag">END DATE</span>
          <span>
            {starbases.account_end_utc} · {fmtEndHours(starbases.end_hours_left)} ·{" "}
            expected starbases {starbases.expected_starbases_at_end ?? "—"} (docked{" "}
            {fmtInt(starbases.docked ?? 0)} · q {fmtInt(starbases.queued ?? 0)})
          </span>
        </div>
      ) : null}
      {spacePassClaimHold ? (
        <div className="dash-latest-gate tabular" id="dash-space-pass-hold">
          <span className="dash-latest-gate-tag">{spacePassClaimHold.held ? "PASS HOLD" : "PASS READY"}</span>
          <span>
            {spacePassClaimHold.task_name || "Assistant pack"} · {spacePassClaimHold.reason || "—"}
            {spacePassClaimHold.latest_claim_utc ? ` · latest claim ${spacePassClaimHold.latest_claim_utc}` : ""}
            {spacePassClaimHold.dashboard_line ? ` · ${spacePassClaimHold.dashboard_line}` : ""}
          </span>
        </div>
      ) : null}
      {padReserve ? (
        <div className="dash-latest-gate tabular" id="dash-pad-reserve">
          <span className="dash-latest-gate-tag">PAD RESERVE</span>
          <span>
            {padReserve.planet_coords ? `[${padReserve.planet_coords}] · ` : ""}
            total {fmtReserveBundle(padReserve.total)}
            {` · working ${fmtReserveBundle(padReserve.working)}`}
            {` · manual queue ${fmtReserveBundle(padReserve.manual_queue)}`}
            {` · research ${fmtReserveBundle(padReserve.research)}`}
            {reserveBundleTotal(padReserve.other) > 0 ? ` · other ${fmtReserveBundle(padReserve.other)}` : ""}
          </span>
        </div>
      ) : null}
      {browserRestart ? (
        <div
          className="dash-latest-gate tabular"
          id="dash-browser-restart"
          title={
            (browserRestart.blockers && browserRestart.blockers.length > 0
              ? browserRestart.blockers.join("; ")
              : browserRestart.quiet_note) || undefined
          }
        >
          <span className="dash-latest-gate-tag">BROWSER RESTART</span>
          <span>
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
        <div className="dash-latest-gate tabular" id="dash-urplasma">
          <span className="dash-latest-gate-tag">URPLASMA</span>
          <span>
            {urBalText}{urGlobalText} · {fmtInt(urplasma.runs_completed ?? 0)} runs (+
            {fmtInt(urplasma.urplasma_earned ?? 0)} UP) · share {urRealPct} / target {urTgtPct}
            {urplasma.lab_decision_line ? ` · ${urplasma.lab_decision_line}` : ""}
            {urplasma.next_label ? ` · next ${urplasma.next_label}` : ""}
            {rqPreview ? ` · queue: ${rqPreview}` : ""}
          </span>
        </div>
      ) : null}
    </div>
  </article>
  );
};
