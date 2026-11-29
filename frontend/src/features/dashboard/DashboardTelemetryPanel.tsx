import React, { useState } from "react";
import {
  DashboardResourceReadout,
  type DashboardResourceReadoutProps,
} from "./DashboardResourceReadout";
import {
  countTelemetryDetailEntries,
  DashboardTelemetryModal,
  type DashboardTelemetryDetailsProps,
} from "./DashboardTelemetryModal";

export interface DashboardTelemetryPanelProps
  extends Omit<DashboardResourceReadoutProps, "withDomIds">,
    DashboardTelemetryDetailsProps {
  sectorTitleText: string;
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
  const [modalOpen, setModalOpen] = useState(false);

  const detailCount = countTelemetryDetailEntries({
    latestGate,
    gateProbation,
    commanderFlow,
    starbases,
    spacePassClaimHold,
    padReserve,
    browserRestart,
    effNowSec,
    urplasma,
    researchQueue,
  });
  const hasWarnState = Boolean(gateProbation?.active || spacePassClaimHold?.held);

  return (
    <article className="hud-window">
      <div className="window-bar">
        <div className="window-title-group">
          <span className="module-code tabular">SEC</span>
          <h2>Resources &amp; Hourly Net Flow</h2>
        </div>
        <div className="dash-telemetry-bar-actions">
          <span className="module-meta tabular" id="command-subpath">
            <span id="planet-title">{sectorTitleText}</span>
          </span>
          <button
            type="button"
            className={`btn btn-secondary btn-sm dash-telemetry-trigger${hasWarnState ? " is-warn" : ""}`}
            id="btn-dash-telemetry-modal"
            aria-haspopup="dialog"
            aria-expanded={modalOpen}
            title="Open full-screen resource bars and runtime telemetry"
            onClick={() => setModalOpen(true)}
          >
            <span>Telemetry</span>
            {detailCount > 0 ? (
              <span className="dash-telemetry-trigger-count tabular">{detailCount}</span>
            ) : null}
          </button>
        </div>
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
          withDomIds
        />
      </div>

      {modalOpen ? (
        <DashboardTelemetryModal
          sectorTitleText={sectorTitleText}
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
          latestGate={latestGate}
          gateProbation={gateProbation}
          commanderFlow={commanderFlow}
          starbases={starbases}
          spacePassClaimHold={spacePassClaimHold}
          padReserve={padReserve}
          browserRestart={browserRestart}
          effNowSec={effNowSec}
          urplasma={urplasma}
          researchQueue={researchQueue}
          onClose={() => setModalOpen(false)}
        />
      ) : null}
    </article>
  );
};
