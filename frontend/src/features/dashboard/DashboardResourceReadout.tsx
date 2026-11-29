import React from "react";
import { finiteNum, fmtInt, fmtRate } from "../../utils/formatters";

interface ResourceTrackSpec {
  idKey: "pig" | "metal" | "kryp" | "spice";
  code: string;
  name: string;
  amount: unknown;
  storage: unknown;
  hourlyRate: unknown;
  hasPlanet: boolean;
  withDomIds: boolean;
}

const ResourceTrackRow: React.FC<ResourceTrackSpec> = ({
  idKey,
  code,
  name,
  amount,
  storage,
  hourlyRate,
  hasPlanet,
  withDomIds,
}) => {
  if (!hasPlanet) {
    return (
      <div className="track-row" data-resource-track={idKey}>
        <div className="track-meta">
          <span className="track-code tabular">{code}</span>
          <span className="track-name">{name}</span>
        </div>
        <div className="track-bar-group">
          <div className="meter-track">
            <div className="meter-fill" id={withDomIds ? `bar-${idKey}` : undefined} />
          </div>
        </div>
        <div className="track-values tabular">
          <span className="track-val" id={withDomIds ? `val-${idKey}` : undefined}>
            —
          </span>
          <span className="track-cap" id={withDomIds ? `cap-${idKey}` : undefined}>
            —
          </span>
          <span className="track-rate" id={withDomIds ? `rate-${idKey}` : undefined}>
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
    <div className="track-row" data-resource-track={idKey}>
      <div className="track-meta">
        <span className="track-code tabular">{code}</span>
        <span className="track-name">{name}</span>
      </div>
      <div className="track-bar-group">
        <div className="meter-track">
          <div
            className={`meter-fill${pct >= 85 ? " high" : ""}`}
            id={withDomIds ? `bar-${idKey}` : undefined}
            style={{ transform: `scaleX(${pct / 100})` }}
          />
        </div>
      </div>
      <div className="track-values tabular">
        <span className="track-val" id={withDomIds ? `val-${idKey}` : undefined}>
          {fmtInt(amount ?? 0)}
        </span>
        <span className="track-cap" id={withDomIds ? `cap-${idKey}` : undefined}>
          {cap > 0 ? `/ ${fmtInt(cap)} (${pct}%)` : "—"}
        </span>
        <span
          className={`track-rate${rateNeg ? " is-neg" : ""}`}
          id={withDomIds ? `rate-${idKey}` : undefined}
        >
          {rateText}
        </span>
      </div>
    </div>
  );
};

export interface DashboardResourceReadoutProps {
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
  withDomIds?: boolean;
}

export const DashboardResourceReadout: React.FC<DashboardResourceReadoutProps> = ({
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
  withDomIds = true,
}) => (
  <>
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
        withDomIds={withDomIds}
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
        withDomIds={withDomIds}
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
        withDomIds={withDomIds}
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
        withDomIds={withDomIds}
      />
    </div>

    <div className="digital-readout-row">
      <div className="digital-counter">
        <div className="digital-counter-top">
          <span className="digital-tag tabular">ENG</span>
          <span className="digital-number tabular" id={withDomIds ? "val-energy" : undefined}>
            {energyValText}
          </span>
        </div>
        <span className="digital-sub tabular" id={withDomIds ? "energy-ratio" : undefined}>
          {energyRatioText}
        </span>
      </div>
      <div className="digital-counter">
        <div className="digital-counter-top">
          <span className="digital-tag tabular">RNK</span>
          <span className="digital-number tabular" id={withDomIds ? "dash-rank-val" : undefined}>
            {dashRankText}
          </span>
        </div>
        <span className="digital-sub tabular" id={withDomIds ? "dash-az-val" : undefined}>
          {dashAzText}
        </span>
      </div>
      <div className="digital-counter">
        <div className="digital-counter-top">
          <span className="digital-tag tabular">FLW</span>
          <span className="digital-number tabular" id={withDomIds ? "dash-pts-hr" : undefined}>
            {dashPtsHrText}
          </span>
        </div>
        <span className="digital-sub tabular" id={withDomIds ? "dash-spice-hr" : undefined}>
          {dashSpiceHrText}
        </span>
      </div>
    </div>
  </>
);
