import React, { useEffect, useMemo, useState } from "react";
import { feedbackKindForError } from "../../api/httpClient";
import {
  useActivePage,
  useApiOnline,
  useConsoleActions,
  useDashboard,
  useUiPrefs,
} from "../../store";
import type { UniverseResearchMaxRow } from "../../types/api";
import { clampPct, finiteNum, fmtInt } from "../../utils/formatters";
import { RankingForecastTables } from "./RankingForecastTables";
import { RankingProgressionTab } from "./RankingProgressionTab";
import { RankingRankWatchCard } from "./RankingRankWatchCard";
import { RankingUniverseResearchCard } from "./RankingUniverseResearchCard";
import {
  RANKING_TABS,
  type RankingTabKey,
  fmtCompactPts,
  normalizeRankingTab,
  resolveProgressionData,
} from "./rankingHelpers";

export interface RankingViewProps {
  hidden?: boolean;
}

export const RankingView: React.FC<RankingViewProps> = ({ hidden }) => {
  const apiOnline = useApiOnline();
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const uiPrefs = useUiPrefs();
  const { apiCommand, loadDashboard, setUiPref, showFeedback } = useConsoleActions();

  const [localUniRows, setLocalUniRows] = useState<UniverseResearchMaxRow[] | null>(null);
  const [syncingUniRes, setSyncingUniRes] = useState<boolean>(false);

  const isHidden = hidden ?? activePage !== "ranking";
  const rnk = dashboard?.ranking || null;
  const activeTab: RankingTabKey = normalizeRankingTab(uiPrefs?.rankingTab) ?? "progression";

  const handleSelectTab = (tab: RankingTabKey) => {
    setUiPref("rankingTab", tab);
  };

  useEffect(() => {
    const dashRows = dashboard?.universe_research_max;
    if (!Array.isArray(dashRows) || dashRows.length === 0) return;
    setLocalUniRows((prev) => {
      if (!prev || prev.length === 0) return null;
      const prevMaxTs = Math.max(...prev.map((r) => finiteNum(r.updated_ts, 0)));
      const dashMaxTs = Math.max(...dashRows.map((r) => finiteNum(r.updated_ts, 0)));
      return dashMaxTs >= prevMaxTs ? null : prev;
    });
  }, [dashboard?.universe_research_max]);

  useEffect(() => {
    if (
      activePage === "ranking" &&
      apiOnline &&
      !Array.isArray(dashboard?.universe_research_max) &&
      localUniRows === null
    ) {
      let cancelled = false;
      apiCommand<{ rows?: UniverseResearchMaxRow[] }>({
        command: "universe_research_max",
        sync: false,
      })
        .then((res) => {
          if (!cancelled && Array.isArray(res?.rows)) {
            setLocalUniRows(res.rows);
          }
        })
        .catch(() => {
          // Ignore background fetch error when offline or unsupported
        });
      return () => {
        cancelled = true;
      };
    }
  }, [activePage, apiCommand, apiOnline, dashboard?.universe_research_max, localUniRows]);

  const handleSyncUniverseResearch = async () => {
    setSyncingUniRes(true);
    try {
      showFeedback("Syncing universe max research records...", "ok");
      const res = await apiCommand<{ rows?: UniverseResearchMaxRow[]; message?: string }>({
        command: "universe_research_max",
        sync: true,
      });
      if (Array.isArray(res?.rows)) {
        setLocalUniRows(res.rows);
      }
      showFeedback(
        res?.message || "Universe max research records synced.",
        "ok"
      );
      await loadDashboard({ refresh: false, force: true });
    } catch (err: any) {
      showFeedback(
        `Universe research sync failed: ${err.message}`,
        feedbackKindForError(err)
      );
    } finally {
      setSyncingUniRes(false);
    }
  };

  const progression = useMemo(() => resolveProgressionData(rnk), [rnk]);

  const cur = rnk?.current || {};
  const az = cur.attack_zone || {};
  const rates = rnk?.rates || {};
  const trend = rnk?.observed_trend || {};

  const srvRank = finiteNum(cur.server_rank, null);
  const srvPts = finiteNum(cur.server_points, null);

  let serverPosTxt = "—";
  let estPtsTxt = "—";
  let azLabelTxt = "—";
  let azRangeTxt = "—";
  let rateHrTxt = "—";
  let resHrTxt = "—";
  let breakdownTxt = "—";
  let spiceValTxt = "—";

  if (rnk) {
    const srvRankTxt =
      cur.server_rank != null ? (srvRank !== null ? `#${fmtInt(srvRank)}` : "#—") : "Rank pending";
    const srvPtsTxt =
      cur.server_points != null ? (srvPts !== null ? `${fmtInt(srvPts)} pts` : "— pts") : "— pts";
    serverPosTxt = `${srvRankTxt} · ${srvPtsTxt}`;

    const estPts = finiteNum(cur.estimated_points, 0);
    const cleanEstPts = Math.abs(estPts) < 0.05 ? 0 : estPts;
    estPtsTxt = `~${cleanEstPts.toFixed(1)} est. score (bld/res/flt)`;

    azLabelTxt = String(az.label || "—");
    const shield = cur.newbie_protected
      ? `Shielded (under 10k · ${cur.newbie_eta_compound || "—"})`
      : "Open AZ";
    azRangeTxt = `${az.range_text || ""} · ${shield}`;

    const steadyRate = finiteNum(rates.pts_per_hr_steady, 0);
    const netResRate = finiteNum(rates.net_resources_per_hr, 0);
    const spdFactor = finiteNum(rates.speedup_factor, 1);
    const cleanSteady = Math.abs(steadyRate) < 0.005 ? 0 : steadyRate;
    rateHrTxt = `${cleanSteady >= 0 ? "+" : ""}${cleanSteady.toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })} pts/hr`;
    resHrTxt = `${fmtInt(Math.round(netResRate))} res/hr · x${spdFactor}`;

    const estPtsRaw = finiteNum(cur.estimated_points, null);
    const bldPts = finiteNum(cur.buildings_points, null);
    const resPts = finiteNum(cur.research_points, null);
    let bPct = 0;
    let rPct = 0;
    if (estPtsRaw !== null && estPtsRaw > 0 && bldPts !== null && resPts !== null) {
      bPct = clampPct(Math.round((bldPts / estPtsRaw) * 100));
      rPct = clampPct(Math.round((resPts / estPtsRaw) * 100));
      if (bPct + rPct > 100) {
        rPct = Math.max(0, 100 - bPct);
      }
    }
    const fPct = Math.max(0, 100 - bPct - rPct);
    breakdownTxt = `Bld ${bPct}% · Res ${rPct}% · Flt ${fPct}%`;

    const spiceVal = finiteNum(cur.spice_value, 0);
    const w42Txt = fmtCompactPts(progression.summary.w42_compound_points);
    spiceValTxt = `${fmtInt(Math.round(spiceVal))} Spice Eq · 42w ~${w42Txt}`;
  }

  const count = Math.max(0, Math.round(finiteNum(trend.sample_count, 0)));
  const deltaPts = finiteNum(trend.delta_points, null);
  const obsRate = finiteNum(trend.observed_pts_per_hr, null);
  const elapsedHrs = finiteNum(trend.elapsed_hours, null);
  const rankClimbed = finiteNum(trend.rank_climbed, null);

  let observedRateTxt = rnk ? "Collecting samples..." : "Trend collecting...";
  let observedSummaryTxt = rnk
    ? "Rate delta activates automatically after 2 distinct observations."
    : "Snapshots recorded in PostgreSQL (rank_snapshots).";

  if (rnk && count >= 2 && deltaPts !== null) {
    const cleanDelta = deltaPts === 0 ? 0 : deltaPts;
    const deltaSign = cleanDelta >= 0 ? "+" : "";
    const cleanObsRate = obsRate !== null ? (obsRate === 0 ? 0 : obsRate) : null;
    const rateSign = cleanObsRate !== null && cleanObsRate >= 0 ? "+" : "";
    let rankStr = "";
    if (rankClimbed !== null) {
      const cleanRank = rankClimbed === 0 ? 0 : rankClimbed;
      if (cleanRank > 0) {
        rankStr = ` · Rank climbed +${fmtInt(cleanRank)}`;
      } else if (cleanRank < 0) {
        rankStr = ` · Rank dropped ${fmtInt(Math.abs(cleanRank))}`;
      } else {
        rankStr = " · Rank unchanged (0)";
      }
    }
    observedRateTxt =
      cleanObsRate !== null
        ? `${rateSign}${cleanObsRate} pts/hr observed`
        : `${deltaSign}${cleanDelta} pts`;
    observedSummaryTxt = `Window ${elapsedHrs !== null ? elapsedHrs : "—"}h: ${deltaSign}${cleanDelta} pts${rankStr}.`;
  }

  const horizons: Array<Record<string, any>> = Array.isArray(rnk?.horizons) ? rnk!.horizons : [];
  const milestones: Array<Record<string, any>> = Array.isArray(rnk?.milestones)
    ? rnk!.milestones
    : [];

  const uniRows: UniverseResearchMaxRow[] =
    localUniRows ??
    (Array.isArray(dashboard?.universe_research_max) ? dashboard!.universe_research_max! : []);

  const watchTargets = Array.isArray(rnk?.rank_watch?.targets) ? rnk!.rank_watch.targets : [];
  const nextMilestoneLabel =
    progression.az_ladder[0]?.label ||
    (milestones[0]?.label ? String(milestones[0].label) : "AZ 20");

  const tabBadges: Record<RankingTabKey, { text: string; tone: "mint" | "cyan" | "amber" | "muted" }> = {
    progression: {
      text: `${Math.max(42, progression.summary.forecast_weeks)}w+`,
      tone: "cyan",
    },
    milestones: {
      text: nextMilestoneLabel,
      tone: "mint",
    },
    watch: {
      text:
        srvRank !== null && srvRank > 0
          ? `#${fmtInt(srvRank)} · ${watchTargets.length}`
          : `${watchTargets.length} rivals`,
      tone: watchTargets.length > 0 ? "amber" : "muted",
    },
    records: {
      text: `${uniRows.length} synced`,
      tone: uniRows.length > 0 ? "mint" : "muted",
    },
  };

  return (
    <section
      id="view-ranking"
      className="page-view"
      aria-label="Ranking evolution and forecast"
      hidden={isHidden}
    >
      <article className="hud-window page-fill">
        <div className="window-bar">
          <div className="window-title-group">
            <span className="module-code tabular">RNK</span>
            <h2>Ranking Evolution, Attack Zone &amp; Growth Forecast</h2>
          </div>
          <span className="module-meta tabular" id="rnk-trend-meta">
            {`${count} sample${count === 1 ? "" : "s"}`}
          </span>
        </div>

        <div className="ranking-pane">
          <div className="ranking-kpi-grid">
            <div className="kpi-card">
              <span className="kpi-label tabular">Server Rank &amp; Score</span>
              <strong className="kpi-value tabular" id="rnk-server-pos">
                {serverPosTxt}
              </strong>
              <span className="kpi-sub tabular" id="rnk-est-pts">
                {estPtsTxt}
              </span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label tabular">Attack Zone Tier</span>
              <strong className="kpi-value tabular" id="rnk-az-label">
                {azLabelTxt}
              </strong>
              <span className="kpi-sub tabular" id="rnk-az-range">
                {azRangeTxt}
              </span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label tabular">Hourly Growth Pace</span>
              <strong className="kpi-value tabular" id="rnk-rate-hr">
                {rateHrTxt}
              </strong>
              <span className="kpi-sub tabular" id="rnk-res-hr">
                {resHrTxt}
              </span>
            </div>
            <div className="kpi-card">
              <span className="kpi-label tabular">Empire Breakdown</span>
              <strong className="kpi-value tabular" id="rnk-breakdown">
                {breakdownTxt}
              </strong>
              <span className="kpi-sub tabular" id="rnk-spice-val">
                {spiceValTxt}
              </span>
            </div>
          </div>

          <div className="ag-subtab-bar rnk-tab-bar">
            <div
              className="ag-subtab-tabs"
              id="ranking-tab-bar"
              role="tablist"
              aria-label="Ranking workspace tabs"
            >
              {RANKING_TABS.map((tab) => {
                const isSelected = activeTab === tab.key;
                const badge = tabBadges[tab.key];
                return (
                  <button
                    key={tab.key}
                    type="button"
                    role="tab"
                    id={`ranking-tab-${tab.key}`}
                    data-ranking-tab={tab.key}
                    aria-selected={isSelected ? "true" : "false"}
                    aria-controls={`ranking-panel-${tab.key}`}
                    className={`ag-subtab-btn${isSelected ? " active" : ""}`}
                    onClick={() => handleSelectTab(tab.key)}
                  >
                    <span className="ag-subtab-label">{tab.label}</span>
                    <span className={`ev-tab-pill is-${badge.tone} tabular`}>{badge.text}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <div
            className="rnk-panel-scroll"
            id={`ranking-panel-${activeTab}`}
            role="tabpanel"
            aria-labelledby={`ranking-tab-${activeTab}`}
          >
            {activeTab === "progression" ? (
              <RankingProgressionTab
                progression={progression}
                samples={trend.samples || []}
                observedRateTxt={observedRateTxt}
                observedSummaryTxt={observedSummaryTxt}
              />
            ) : null}

            {activeTab === "milestones" ? (
              <RankingForecastTables
                horizons={horizons}
                milestones={milestones}
                longHorizons={progression.long_horizons}
                azLadder={progression.az_ladder}
              />
            ) : null}

            {activeTab === "watch" ? (
              <RankingRankWatchCard rankWatch={rnk?.rank_watch} />
            ) : null}

            {activeTab === "records" ? (
              <RankingUniverseResearchCard
                uniRows={uniRows}
                syncingUniRes={syncingUniRes}
                onSyncUniverseResearch={handleSyncUniverseResearch}
              />
            ) : null}
          </div>
        </div>
      </article>
    </section>
  );
};

export default RankingView;
