import React from "react";
import type { OperatorAlertsStatusData, PlanetData } from "../../types/api";
import type { ConfigGroupSpec } from "./configSchema";
import { formatGalaxyCoverageText } from "./configFormHelpers";
import { SchemaSettingField } from "./SchemaSettingField";

export interface RuntimeExecutionSectionProps {
  modeVal: string;
  autonomyProfile: string;
  activeDbBackend: "postgres" | "sqlite";
  activeDbTarget: string;
  operatorAlerts?: OperatorAlertsStatusData | null;
  operatorAlertsEnabled?: boolean;
  onModeChange: (mode: string) => void;
  onApplyProfile: (profile: "safe" | "autonomous") => void;
  onTestOperatorAlert?: () => void;
  onToggleOperatorAlerts?: (enabled: boolean) => void;
}

export const RuntimeExecutionSection: React.FC<RuntimeExecutionSectionProps> = ({
  modeVal,
  autonomyProfile,
  activeDbBackend,
  activeDbTarget,
  operatorAlerts,
  operatorAlertsEnabled = true,
  onModeChange,
  onApplyProfile,
  onTestOperatorAlert,
  onToggleOperatorAlerts,
}) => (
  <section className="config-group" aria-labelledby="cfg-grp-execution-mode">
    <div className="config-group-head">
      <h3 id="cfg-grp-execution-mode">Runtime &amp; Autopilot Execution</h3>
      <p className="config-group-sub">
        Override how the Commander loop executes ticks against Chrome without restarting the stack. Strategy configuration is persisted directly in the active database.
      </p>
    </div>
    <div className="config-list">
      <div className="config-item config-item-mode">
        <div className="config-item-info">
          <div className="config-item-head">
            <label className="config-item-label" id="mode-group-label">
              Execution Mode
            </label>
            <code className="config-item-key tabular">mode_override</code>
            <span className="config-item-bounds tabular">auto | live | dry-run</span>
          </div>
          <p className="config-item-desc">
            Controls whether the Commander autopilot dispatches live game clicks or runs in simulation: CLI Default inherits launcher flags, Force Live executes real actions, and Force Dry-Run simulates every tick safely.
          </p>
        </div>
        <div className="config-item-control">
          <div
            className="mode-stack config-mode-stack"
            role="radiogroup"
            aria-labelledby="mode-group-label"
          >
            {[
              { key: "auto", label: "CLI Default" },
              { key: "live", label: "Force Live" },
              { key: "dry-run", label: "Force Dry-Run" },
            ].map((m) => {
              const isAct = modeVal === m.key;
              return (
                <button
                  key={m.key}
                  type="button"
                  className={`stack-item${isAct ? " active" : ""}`}
                  role="radio"
                  aria-checked={isAct ? "true" : "false"}
                  data-mode={m.key}
                  onClick={() => onModeChange(m.key)}
                >
                  {m.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      <div className="config-item config-item-mode" id="cfg-item-autonomy-profile">
        <div className="config-item-info">
          <div className="config-item-head">
            <label className="config-item-label" id="autonomy-profile-label">
              Autonomy Profile
            </label>
            <code className="config-item-key tabular">autonomy_profile</code>
            <span className="config-item-bounds tabular">safe | autonomous | custom</span>
            <span className="nav-badge tabular" id="badge-autonomy-profile">
              {autonomyProfile.toUpperCase()}
            </span>
          </div>
          <p className="config-item-desc">
            Apply a complete autopilot preset: Autonomous turns on AI-Planner, raiding, colonization, galaxy scanning, fleetsave, transport, IDT, and merchant automation (with alien/AZ PvP still off); Safe resets automation gates back to conservative defaults. Manual edits to any profiled setting switch the status to Custom without reverting values.
          </p>
        </div>
        <div className="config-item-control">
          <div
            className="mode-stack config-mode-stack"
            role="radiogroup"
            aria-labelledby="autonomy-profile-label"
          >
            {(["autonomous", "safe"] as const).map((prof) => {
              const isAct = autonomyProfile === prof;
              return (
                <button
                  key={prof}
                  type="button"
                  id={`btn-profile-${prof}`}
                  className={`stack-item${isAct ? " active" : ""}`}
                  role="radio"
                  aria-checked={isAct ? "true" : "false"}
                  data-profile={prof}
                  onClick={() => onApplyProfile(prof)}
                >
                  {prof === "autonomous" ? "Autonomous" : "Safe"}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      <div className="config-item config-item-mode" id="cfg-item-db-backend">
        <div className="config-item-info">
          <div className="config-item-head">
            <span className="config-item-label">Active Database</span>
            <code className="config-item-key tabular">
              {activeDbBackend === "postgres" ? "postgresql (docker)" : "sqlite (local)"}
            </code>
          </div>
          <p className="config-item-desc">
            Podman Compose runs exclusively on PostgreSQL 16 (<code>./data/postgres</code>). Active target:{" "}
            <code className="tabular">{activeDbTarget}</code>
          </p>
        </div>
        <div className="config-item-control">
          <span className="nav-badge tabular" id="badge-active-db-backend">
            {activeDbBackend === "postgres" ? "POSTGRESQL · PODMAN" : "POSTGRESQL"}
          </span>
        </div>
      </div>

      <div className="config-item config-item-mode" id="cfg-item-operator-alerts">
        <div className="config-item-info">
          <div className="config-item-head">
            <span className="config-item-label">Operator Alerts Webhook</span>
            <code className="config-item-key tabular">SPACEINVASION_ALERT_WEBHOOK_URL</code>
            <span className="config-item-bounds tabular">
              {operatorAlerts?.format === "ntfy" ? "ntfy" : "json"}
            </span>
            <span className="nav-badge tabular" id="badge-operator-alerts">
              {!operatorAlertsEnabled
                ? "DISABLED"
                : operatorAlerts?.configured
                  ? "CONFIGURED"
                  : "NOT CONFIGURED"}
            </span>
          </div>
          <p className="config-item-desc" id="cfg-operator-alerts-status">
            {!operatorAlertsEnabled
              ? "Operator alerts: disabled in config — all outbound webhook POSTs are stopped (no .env edit or restart required)."
              : operatorAlerts?.configured
                ? `Operator alerts: configured (${operatorAlerts.format || "json"} webhook). Notifies you out of band when verification, login, mismatch, or idle pauses stop the bot.`
                : "Operator alerts: not configured (set SPACEINVASION_ALERT_WEBHOOK_URL in .env to enable phone/chat webhook alerts)."}
          </p>
        </div>
        <div className="config-item-control inline-actions">
          {onToggleOperatorAlerts ? (
            <button
              type="button"
              className={operatorAlertsEnabled ? "btn btn-warning btn-sm" : "btn btn-primary btn-sm"}
              id="btn-toggle-operator-alerts"
              onClick={() => onToggleOperatorAlerts(!operatorAlertsEnabled)}
            >
              {operatorAlertsEnabled ? "Stop webhook alerts" : "Enable webhook alerts"}
            </button>
          ) : null}
          {onTestOperatorAlert ? (
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-test-operator-alert"
              disabled={!operatorAlertsEnabled}
              onClick={onTestOperatorAlert}
            >
              Send test alert
            </button>
          ) : null}
        </div>
      </div>
    </div>
  </section>
);

export interface ConfigGroupSectionProps {
  group: ConfigGroupSpec;
  galaxySweep?: Record<string, any> | null;
  formValues: Record<string, any>;
  nonRaidPlanets: PlanetData[];
  savedSpyPid: number;
  hasSavedPlanetOption: boolean;
  onFieldChange: (key: string, val: any) => void;
}

export const ConfigGroupSection: React.FC<ConfigGroupSectionProps> = ({
  group,
  galaxySweep,
  formValues,
  nonRaidPlanets,
  savedSpyPid,
  hasSavedPlanetOption,
  onFieldChange,
}) => (
  <section className="config-group" aria-labelledby={group.headingId}>
    <div className="config-group-head">
      <div className="config-group-title-row">
        <h3 id={group.headingId}>{group.title}</h3>
        {group.id === "galaxy" && galaxySweep ? (
          <span className="gal-cov-inline tabular" id="cfg-galaxy-coverage">
            {formatGalaxyCoverageText(galaxySweep)}
          </span>
        ) : null}
      </div>
      <p className="config-group-sub">{group.subtitle}</p>
    </div>
    <div className="config-list">
      {group.items.map((item) => (
        <SchemaSettingField
          key={item.id}
          variant="config"
          idPrefix="cfg"
          spec={item}
          value={formValues[item.key]}
          emitOnInput
          planetSelectContext={
            item.control === "planet-select"
              ? { nonRaidPlanets, savedSpyPid, hasSavedPlanetOption }
              : undefined
          }
          onChange={(val) => onFieldChange(item.key, val)}
        />
      ))}
    </div>
  </section>
);
