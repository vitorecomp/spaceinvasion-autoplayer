import React, { useCallback, useMemo, useState } from "react";
import { useTablePagination } from "../../components/TablePagination";
import { useTableSort, type SortColumnMap } from "../../hooks/useTableSort";
import { finiteNum, fmtInt } from "../../utils/formatters";
import { RankTrajectorySvg } from "./RankTrajectorySvg";
import { RankingProgressionLedger, type LedgerSortKey } from "./RankingProgressionLedger";
import {
  DEFAULT_HORIZON_BY_GRANULARITY,
  HORIZON_OPTIONS_BY_GRANULARITY,
  type ChartScaleMode,
  type GranularityKey,
  type LedgerScopeFilter,
  type ProgressionBucket,
  type RankingProgression,
  formatDateSpan,
  fmtPtsFull,
  fmtSignedCompact,
  fmtSpeedup,
  getBucketsForGranularity,
} from "./rankingHelpers";

export interface RankingProgressionTabProps {
  progression: RankingProgression;
  samples?: Array<Record<string, any>> | null;
  observedRateTxt: string;
  observedSummaryTxt: string;
}

export const RankingProgressionTab: React.FC<RankingProgressionTabProps> = ({
  progression,
  samples,
  observedRateTxt,
  observedSummaryTxt,
}) => {
  const [granularity, setGranularity] = useState<GranularityKey>("week");
  const [horizon, setHorizon] = useState<number>(DEFAULT_HORIZON_BY_GRANULARITY.week);
  const [scale, setScale] = useState<ChartScaleMode>("linear");
  const [showCompound, setShowCompound] = useState<boolean>(true);
  const [showSteady, setShowSteady] = useState<boolean>(true);
  const [showAzLines, setShowAzLines] = useState<boolean>(true);
  const [scopeFilter, setScopeFilter] = useState<LedgerScopeFilter>("all");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);

  const visibleBuckets = useMemo(
    () => getBucketsForGranularity(progression, granularity, horizon),
    [progression, granularity, horizon]
  );

  const todayBucket = useMemo(
    () =>
      visibleBuckets.find((b) => b.kind === "current" || b.offset === 0) ??
      visibleBuckets[0] ??
      null,
    [visibleBuckets]
  );

  // Derive active selection declaratively so initial mount commits in a single render
  const effectiveSelectedKey = useMemo(() => {
    if (visibleBuckets.length === 0) return null;
    if (selectedKey && visibleBuckets.some((b) => b.key === selectedKey)) {
      return selectedKey;
    }
    return todayBucket?.key ?? visibleBuckets[0].key;
  }, [visibleBuckets, selectedKey, todayBucket]);

  const selectedIdx = useMemo(() => {
    if (visibleBuckets.length === 0) return 0;
    if (effectiveSelectedKey) {
      const idx = visibleBuckets.findIndex((b) => b.key === effectiveSelectedKey);
      if (idx >= 0) return idx;
    }
    const tIdx = visibleBuckets.findIndex((b) => b.kind === "current" || b.offset === 0);
    return tIdx >= 0 ? tIdx : 0;
  }, [visibleBuckets, effectiveSelectedKey]);

  const selectedBucket = visibleBuckets[selectedIdx] ?? null;

  const pastCount = useMemo(
    () => visibleBuckets.filter((b) => b.kind === "past").length,
    [visibleBuckets]
  );
  const futureCount = useMemo(
    () => visibleBuckets.filter((b) => b.kind === "future").length,
    [visibleBuckets]
  );

  const scopedBuckets = useMemo(() => {
    if (scopeFilter === "past") return visibleBuckets.filter((b) => b.kind !== "future");
    if (scopeFilter === "future") return visibleBuckets.filter((b) => b.kind !== "past");
    return visibleBuckets;
  }, [visibleBuckets, scopeFilter]);

  const ledgerSortCols = useMemo<SortColumnMap<ProgressionBucket, LedgerSortKey>>(
    () => ({
      period: (b) => b.offset,
      dates: (b) => b.start_day || null,
      primary: {
        accessor: (b) =>
          b.kind === "past" ? b.actual_points : (b.compound_points ?? b.actual_points),
        defaultDirection: "desc",
      },
      steady: {
        accessor: (b) => b.steady_points,
        defaultDirection: "desc",
      },
      gain: {
        accessor: (b) => (b.kind === "past" ? b.actual_delta : (b.compound_delta ?? b.actual_delta)),
        defaultDirection: "desc",
      },
      pace: {
        accessor: (b) => b.pts_per_day,
        defaultDirection: "desc",
      },
      az: (b) => b.az_label || null,
      speed: {
        accessor: (b) => b.speedup_factor,
        defaultDirection: "desc",
      },
      rank: (b) => (b.kind === "future" ? b.est_rank : b.actual_rank),
    }),
    []
  );

  const ledgerSort = useTableSort(scopedBuckets, ledgerSortCols);
  const pagination = useTablePagination(
    ledgerSort.sortedRows,
    `${granularity}-${horizon}-${scopeFilter}`,
    25
  );

  const seekToBucket = useCallback(
    (key: string) => {
      setSelectedKey(key);
      const idxInTable = ledgerSort.sortedRows.findIndex((b) => b.key === key);
      if (idxInTable >= 0) {
        const targetPage = Math.floor(idxInTable / pagination.pageSize) + 1;
        if (targetPage !== pagination.page) {
          pagination.setPage(targetPage);
        }
      }
    },
    [ledgerSort.sortedRows, pagination]
  );

  const handleGranularityChange = (nextGran: GranularityKey) => {
    setGranularity(nextGran);
    setHorizon(DEFAULT_HORIZON_BY_GRANULARITY[nextGran]);
  };

  const handleStep = (delta: number) => {
    if (visibleBuckets.length === 0) return;
    const nextIdx = Math.max(0, Math.min(visibleBuckets.length - 1, selectedIdx + delta));
    seekToBucket(visibleBuckets[nextIdx].key);
  };

  const handleToday = () => {
    if (todayBucket) seekToBucket(todayBucket.key);
  };

  const horizonOptions = HORIZON_OPTIONS_BY_GRANULARITY[granularity];
  const primaryScore =
    selectedBucket?.kind === "past"
      ? selectedBucket.actual_points
      : (selectedBucket?.compound_points ?? selectedBucket?.actual_points ?? null);
  const periodGain =
    selectedBucket?.kind === "past"
      ? selectedBucket.actual_delta
      : (selectedBucket?.compound_delta ?? selectedBucket?.actual_delta ?? null);
  const rankVal =
    selectedBucket?.kind === "future"
      ? selectedBucket.est_rank
      : (selectedBucket?.actual_rank ?? selectedBucket?.est_rank ?? null);

  return (
    <div className="rnk-tab-stack">
      <div className="rnk-toolbar">
        <div className="rnk-control-group">
          <span className="rnk-ctrl-label tabular">Period</span>
          <div className="filter-chips" role="group" aria-label="Progression granularity">
            {(["day", "week", "month"] as const).map((g) => (
              <button
                key={g}
                type="button"
                id={`btn-rnk-gran-${g}`}
                className={`chip-btn${granularity === g ? " active" : ""}`}
                onClick={() => handleGranularityChange(g)}
              >
                {g === "day" ? "Day" : g === "week" ? "Week" : "Month"}
              </button>
            ))}
          </div>
        </div>

        <div className="rnk-control-group">
          <span className="rnk-ctrl-label tabular">Horizon</span>
          <div className="filter-chips" role="group" aria-label="Forecast horizon">
            {horizonOptions.map((opt) => (
              <button
                key={opt.value}
                type="button"
                id={`btn-rnk-horizon-${opt.value}`}
                className={`chip-btn${horizon === opt.value ? " active" : ""}`}
                onClick={() => setHorizon(opt.value)}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        <div className="rnk-control-group">
          <span className="rnk-ctrl-label tabular">Scale</span>
          <div className="filter-chips" role="group" aria-label="Chart Y scale">
            <button
              type="button"
              id="btn-rnk-scale-linear"
              className={`chip-btn${scale === "linear" ? " active" : ""}`}
              onClick={() => setScale("linear")}
            >
              Linear
            </button>
            <button
              type="button"
              id="btn-rnk-scale-log"
              className={`chip-btn${scale === "log" ? " active" : ""}`}
              onClick={() => setScale("log")}
            >
              Log
            </button>
          </div>
        </div>

        <div className="rnk-control-group">
          <span className="rnk-ctrl-label tabular">Series</span>
          <div className="filter-chips" role="group" aria-label="Chart series toggles">
            <button
              type="button"
              id="btn-rnk-series-compound"
              className={`chip-btn${showCompound ? " active" : ""}`}
              aria-pressed={showCompound ? "true" : "false"}
              onClick={() => setShowCompound((prev) => !prev)}
            >
              Compound
            </button>
            <button
              type="button"
              id="btn-rnk-series-steady"
              className={`chip-btn${showSteady ? " active" : ""}`}
              aria-pressed={showSteady ? "true" : "false"}
              onClick={() => setShowSteady((prev) => !prev)}
            >
              Steady
            </button>
            <button
              type="button"
              id="btn-rnk-series-az"
              className={`chip-btn${showAzLines ? " active" : ""}`}
              aria-pressed={showAzLines ? "true" : "false"}
              onClick={() => setShowAzLines((prev) => !prev)}
            >
              AZ Lines
            </button>
          </div>
        </div>
      </div>

      <div className="rnk-seek-card">
        <div className="rnk-seek-controls">
          <button
            type="button"
            id="btn-rnk-seek-prev"
            className="btn btn-secondary btn-sm"
            disabled={selectedIdx <= 0}
            onClick={() => handleStep(-1)}
          >
            ◀ Prev
          </button>
          <button
            type="button"
            id="btn-rnk-seek-today"
            className="btn btn-secondary btn-sm"
            disabled={!todayBucket || selectedBucket?.key === todayBucket.key}
            onClick={handleToday}
          >
            Today
          </button>
          <button
            type="button"
            id="btn-rnk-seek-next"
            className="btn btn-secondary btn-sm"
            disabled={selectedIdx >= visibleBuckets.length - 1}
            onClick={() => handleStep(1)}
          >
            Next ▶
          </button>

          <input
            id="rnk-seek-slider"
            className="rnk-seek-slider"
            type="range"
            min={0}
            max={Math.max(0, visibleBuckets.length - 1)}
            value={selectedIdx}
            aria-label="Seek ranking progression period"
            onChange={(e) => {
              const idx = Math.round(finiteNum(e.target.value, 0));
              const b = visibleBuckets[idx];
              if (b) seekToBucket(b.key);
            }}
          />

          <span className="rnk-seek-pos tabular" id="rnk-seek-position">
            {visibleBuckets.length > 0 ? `${selectedIdx + 1} / ${visibleBuckets.length}` : "0 / 0"}
          </span>
        </div>

        <div className="rnk-inspector-strip" id="rnk-inspector-strip">
          {selectedBucket ? (
            <>
              <div className="rnk-inspector-head">
                <span
                  className={`ev-badge tabular ${
                    selectedBucket.kind === "past"
                      ? "is-mint"
                      : selectedBucket.kind === "current"
                        ? "is-cyan"
                        : "is-amber"
                  }`}
                >
                  {selectedBucket.kind === "past"
                    ? "PAST"
                    : selectedBucket.kind === "current"
                      ? "NOW"
                      : "FORECAST"}
                </span>
                <strong className="rnk-inspector-title tabular" id="rnk-inspector-label">
                  {selectedBucket.label}
                </strong>
                <span className="rnk-inspector-dates tabular">{formatDateSpan(selectedBucket)}</span>
              </div>

              <div className="rnk-inspector-metrics">
                <div className="rnk-metric">
                  <span className="rnk-metric-k">
                    {selectedBucket.kind === "past" ? "Actual Score" : "Compound"}
                  </span>
                  <strong className="rnk-metric-v tabular" id="rnk-inspector-primary">
                    {fmtPtsFull(primaryScore)}
                  </strong>
                </div>
                {selectedBucket.kind !== "past" && (
                  <div className="rnk-metric">
                    <span className="rnk-metric-k">Steady Pace</span>
                    <strong className="rnk-metric-v tabular" id="rnk-inspector-steady">
                      {fmtPtsFull(selectedBucket.steady_points)}
                    </strong>
                  </div>
                )}
                <div className="rnk-metric">
                  <span className="rnk-metric-k">Period Gain</span>
                  <strong className="rnk-metric-v tabular" id="rnk-inspector-gain">
                    {fmtSignedCompact(periodGain)}
                  </strong>
                </div>
                <div className="rnk-metric">
                  <span className="rnk-metric-k">Pace / Day</span>
                  <strong className="rnk-metric-v tabular">
                    {selectedBucket.pts_per_day !== null
                      ? `${fmtSignedCompact(selectedBucket.pts_per_day)}/d`
                      : "—"}
                  </strong>
                </div>
                <div className="rnk-metric">
                  <span className="rnk-metric-k">AZ Tier</span>
                  <strong className="rnk-metric-v tabular" id="rnk-inspector-az">
                    {selectedBucket.az_label || "—"}
                  </strong>
                </div>
                <div className="rnk-metric">
                  <span className="rnk-metric-k">Speed Bonus</span>
                  <strong className="rnk-metric-v tabular">
                    {fmtSpeedup(selectedBucket.speedup_factor)}
                  </strong>
                </div>
                <div className="rnk-metric">
                  <span className="rnk-metric-k">
                    {selectedBucket.kind === "future" ? "Est. Rank" : "Rank"}
                  </span>
                  <strong className="rnk-metric-v tabular">
                    {rankVal !== null ? `#${fmtInt(Math.round(rankVal))}` : "—"}
                  </strong>
                </div>
              </div>
            </>
          ) : (
            <span className="action-sub">Waiting for progression periods...</span>
          )}
        </div>
      </div>

      <div className="ranking-chart-card rnk-chart-full">
        <div className="card-subhead">
          <div className="rnk-chart-title-group">
            <h3>Empire Points Trajectory &amp; Forecast</h3>
            <div className="rnk-legend-row tabular">
              <span className="rnk-legend-item is-mint">Actual</span>
              {showCompound && <span className="rnk-legend-item is-cyan">Compound</span>}
              {showSteady && <span className="rnk-legend-item is-amber">Steady</span>}
            </div>
          </div>
          <span className="tabular" id="rnk-observed-rate">
            {observedRateTxt}
          </span>
        </div>

        <RankTrajectorySvg
          samples={samples}
          buckets={visibleBuckets}
          selectedKey={selectedBucket?.key ?? null}
          scale={scale}
          showCompound={showCompound}
          showSteady={showSteady}
          showAzLines={showAzLines}
          onSelectBucket={seekToBucket}
        />

        <div className="rnk-chart-footer">
          <p className="action-sub tabular" id="rnk-observed-summary">
            {observedSummaryTxt}
          </p>
          <span className="action-sub tabular">
            {progression.summary.speed_bonus_modeled
              ? "Speed Bonus step-down modeled"
              : progression.synthesized
                ? "Client forecast fallback active"
                : "Reinvestment forecast active"}
          </span>
        </div>
      </div>

      <RankingProgressionLedger
        visibleCount={visibleBuckets.length}
        pastCount={pastCount}
        futureCount={futureCount}
        scopeFilter={scopeFilter}
        onScopeChange={setScopeFilter}
        selectedKey={selectedBucket?.key ?? null}
        onSelectRow={setSelectedKey}
        ledgerSort={ledgerSort}
        pagination={pagination}
      />
    </div>
  );
};

export default RankingProgressionTab;
