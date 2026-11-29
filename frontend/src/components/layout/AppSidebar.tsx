import React, { useMemo } from "react";
import {
  feedbackKindForError,
  safeFiniteNumber } from "../../api/httpClient";
import { useActivePage,
  useApiStatus,
  useAtkData,
  useColonyData,
  useConsoleActions,
  useDashboard,
  useEspData,
  useNowEpochSec,
  useRecData,
  useSectorsData,
  useShipLogData,
  useUiPrefs,
} from "../../store";
import { deriveSpecialEventsForDashboard } from "../../features/dashboard/dashboardDerivations";
import { isOngoingFleetFlight } from "../../features/operations/planActions";
import { PageKey } from "../../types/api";
import { FeedbackBanner } from "./FeedbackBanner";
import { resolveApiPortLabel, resolveNovncPortLabel } from "../../utils/instanceMeta";

export const AppSidebar: React.FC = () => {
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const uiPrefs = useUiPrefs();
  const nowEpochSec = useNowEpochSec();
  const sectorsData = useSectorsData();
  const espData = useEspData();
  const colonyData = useColonyData();
  const atkData = useAtkData();
  const shipLogData = useShipLogData();
  const recData = useRecData();
  const { apiOnline, reconnectAttempts } = useApiStatus();
  const {
    setActivePage,
    setUiPref,
    beginGaCalc,
    endGaCalc,
    loadDashboard,
    apiCommand,
    resumeFromGate,
    showFeedback,
    getSnapshot,
  } = useConsoleActions();

  const health = dashboard?.health || {};
  const gs = dashboard?.state || {};
  const novncUrl =
    dashboard?.novnc_url || health.novnc_url || dashboard?.bot_control?.novnc_url || null;
  const novncPort = resolveNovncPortLabel(novncUrl, dashboard?.instance_meta);
  const port = resolveApiPortLabel(dashboard?.instance_meta);

  const apiPipClass = apiOnline ? "status-pip online" : "status-pip offline";
  const apiStatusText = apiOnline
    ? `API :${port} ONLINE · HOT`
    : reconnectAttempts > 0
      ? `API :${port} RECONNECTING (#${reconnectAttempts})`
      : `API :${port} CONNECTING...`;

  const cdSec = Math.ceil(safeFiniteNumber(health.retry_after, 0) ?? 0);
  const cdTag =
    health.rate_limited && cdSec > 0
      ? ` · COOLDOWN ${cdSec}s`
      : health.rate_limited
        ? " · COOLDOWN"
        : "";
  const chromePipClass = health.in_game
    ? "status-pip online"
    : health.debug_port_open
      ? "status-pip"
      : "status-pip offline";
  const chromeStatusText = dashboard
    ? health.in_game
      ? `CHROME :${health.debug_port || 9222} ONLINE${cdTag}`
      : health.debug_port_open
        ? `CHROME :${health.debug_port || 9222} STANDBY`
        : `CHROME :${health.debug_port || 9222} OFFLINE`
    : "Connecting Chrome :9222...";
  const showEnsureBtn = Boolean(dashboard && !health.in_game);

  const spdVal = safeFiniteNumber(gs.speedup_factor, null);
  const speedupText = spdVal !== null && spdVal > 0 ? `SPEED x${spdVal}` : dashboard ? "STD x1" : "SPEED x1";

  const botCtrl = dashboard?.bot_control || {};
  const paused = Boolean(botCtrl.paused);
  const modeVal = uiPrefs.modeOverride || botCtrl.mode_override || "auto";
  const runBadgeText = paused ? "PAUSED" : modeVal === "dry-run" ? "DRY" : "RUN";
  const runBadgeCls = paused
    ? "run-badge tabular is-paused"
    : modeVal === "dry-run"
      ? "run-badge tabular is-dry"
      : "run-badge tabular";

  const batchIv = safeFiniteNumber(
    health.action_batch_interval_seconds ?? dashboard?.config?.action_batch_interval_seconds,
    null
  );
  const budgetText = dashboard
    ? batchIv !== null && batchIv > 0
      ? `BATCH ${Math.round(batchIv)}s`
      : `${health.remaining_hourly_actions ?? "—"} OPS/HR`
    : "-- OPS/HR";

  const cfgMode = String(
    dashboard?.config?.planner_mode ||
      dashboard?.planner_mode ||
      dashboard?.effective_planner_mode ||
      "priority"
  ).toLowerCase();
  const isAiPlanner = cfgMode === "ai_planner" || cfgMode === "ga_nn";

  const counts = dashboard?.db_summary?.counts || {};
  const secCnt = Math.max(
    0,
    Math.round(
      safeFiniteNumber(
        sectorsData?.summary?.total_scanned_all_galaxies ??
          dashboard?.galaxy_sweep?.universe_explored_systems ??
          dashboard?.galaxy_sweep?.explored_systems ??
          counts.galaxy_scans ??
          0,
        0
      ) ?? 0
    )
  );
  const spyCnt = Math.max(
    0,
    Math.round(
      safeFiniteNumber(
        espData?.summary?.spied_targets ?? counts.spy_reports ?? counts.spy_targets ?? 0,
        0
      ) ?? 0
    )
  );
  const colCnt = Math.max(
    0,
    Math.round(
      safeFiniteNumber(
        colonyData
          ? colonyData.qualified_count ?? colonyData.probed_count ?? 0
          : counts.galaxy_slots ?? 0,
        0
      ) ?? 0
    )
  );
  const atkCnt = Math.max(
    0,
    Math.round(
      safeFiniteNumber(atkData?.summary?.total_battles ?? counts.battle_reports ?? 0, 0) ?? 0
    )
  );
  const recCnt = Math.max(
    0,
    Math.round(
      safeFiniteNumber(recData?.summary?.total_runs ?? counts.recycle_reports ?? 0, 0) ?? 0
    )
  );

  const planCount = Array.isArray(dashboard?.plan) ? dashboard!.plan!.length : 0;

  const rnkCur = dashboard?.ranking?.current || {};
  const srvRank = safeFiniteNumber(rnkCur.server_rank, null);
  const rankBadgeTxt =
    rnkCur.server_rank != null
      ? srvRank !== null
        ? `#${srvRank}`
        : "#—"
      : rnkCur.attack_zone?.label || "#—";

  const onSync = async () => {
    if (dashboard?.bot_control?.captcha_blocked || dashboard?.bot_control?.login_blocked) {
      showFeedback(
        dashboard?.bot_control?.captcha_blocked
          ? "Page refresh is frozen while CAPTCHA is active — solve it in Chrome (:9222) and click 'Solved in Chrome — Resume Bot'."
          : String(
              dashboard?.bot_control?.login_message ||
                "Log in / join universe in the browser, then Resume."
            ),
        "warn"
      );
      return;
    }
    const useAi =
      String(
        dashboard?.config?.planner_mode ||
          dashboard?.planner_mode ||
          dashboard?.effective_planner_mode ||
          ""
      ).toLowerCase() === "ai_planner" ||
      String(dashboard?.config?.planner_mode || "").toLowerCase() === "ga_nn";
    if (useAi) beginGaCalc();
    try {
      showFeedback("Syncing live snapshot from Chrome...", "ok");
      const ok = await loadDashboard({ refresh: true, preserveConfig: true, force: true });
      if (ok) {
        const latestDash = getSnapshot().dashboard || dashboard;
        if ((latestDash as any)?.sweep_deferred_refresh) {
          showFeedback(
            String(
              (latestDash as any).sweep_message ||
                "Galaxy scan in progress — live browser refresh deferred until scan finishes."
            ),
            "warn"
          );
        } else if (latestDash?.health?.rate_limited) {
          const rem = Math.ceil(safeFiniteNumber(latestDash.health.retry_after, 0) ?? 0);
          showFeedback(
            `Synced cached state — SpaceInvasion rate-limit cooldown active (${rem > 0 ? `${rem}s` : "wait"}).`,
            "warn"
          );
        } else {
          showFeedback("Synced with live Chrome session.", "ok");
        }
      }
    } finally {
      if (useAi) endGaCalc();
    }
  };

  const onEnsureSession = async () => {
    if (dashboard?.bot_control?.captcha_blocked || dashboard?.bot_control?.login_blocked) {
      showFeedback(
        dashboard?.bot_control?.captcha_blocked
          ? "Browser attachment is frozen while CAPTCHA is active — solve it in Chrome (:9222) and click 'Solved in Chrome — Resume Bot'."
          : String(
              dashboard?.bot_control?.login_message ||
                "Log in / join universe in the browser, then Resume."
            ),
        "warn"
      );
      return;
    }
    try {
      showFeedback("Attaching Chrome to SpaceInvasion universe...", "ok");
      const res = await apiCommand({ command: "ensure_session" });
      showFeedback(res.message || "Entered universe.", "ok");
      await loadDashboard({ refresh: true, preserveConfig: true, force: true });
    } catch (err: any) {
      showFeedback(`Enter universe failed: ${err.message}`, feedbackKindForError(err));
    }
  };

  const onPauseToggle = async () => {
    const currentPaused = Boolean(dashboard?.bot_control?.paused);
    const wasCaptcha = Boolean(dashboard?.bot_control?.captcha_blocked);
    const wasLogin = Boolean(dashboard?.bot_control?.login_blocked);
    if ((wasCaptcha || wasLogin) && currentPaused) {
      await resumeFromGate({ isCaptchaGate: wasCaptcha });
      return;
    }
    try {
      await apiCommand({
        command: "bot_control",
        paused: !currentPaused,
      });
      await loadDashboard({
        refresh: false,
        preserveConfig: true,
        force: true,
      });
      showFeedback(
        !currentPaused ? "Commander auto-loop paused." : "Commander auto-loop resumed.",
        "ok"
      );
    } catch (err: any) {
      showFeedback(`Pause update failed: ${err.message}`, feedbackKindForError(err));
    }
  };

  const onTickNow = async () => {
    const useAi =
      String(
        dashboard?.config?.planner_mode ||
          dashboard?.planner_mode ||
          dashboard?.effective_planner_mode ||
          ""
      ).toLowerCase() === "ai_planner" ||
      String(dashboard?.config?.planner_mode || "").toLowerCase() === "ga_nn";
    if (useAi) beginGaCalc();
    try {
      const dryRun = modeVal === "dry-run";
      showFeedback(`Running 1 ${dryRun ? "dry-run" : "live"} tick...`, "ok");
      const res = await apiCommand({ command: "tick_once", dry_run: dryRun });
      showFeedback(res.message || "Tick finished.", "ok");
      await loadDashboard({ refresh: false, force: true });
    } catch (err: any) {
      showFeedback(`Tick failed: ${err.message}`, feedbackKindForError(err));
    } finally {
      if (useAi) endGaCalc();
    }
  };

  const resCount =
    Array.isArray(dashboard?.buildings_eta?.researches) &&
    dashboard.buildings_eta.researches.length > 0
      ? dashboard.buildings_eta.researches.length
      : 15;
  const activeFlightCount = Array.isArray(gs.active_queues)
    ? gs.active_queues.filter((q) => isOngoingFleetFlight(q)).length
    : 0;
  const ownedShipTotal = Array.isArray(gs.planets)
    ? gs.planets.reduce((acc, p) => {
        const shipsObj = p?.ships && typeof p.ships === "object" ? p.ships : {};
        const pSum = Object.values(shipsObj).reduce<number>(
          (s, v) => s + Math.max(0, Math.round(safeFiniteNumber(v, 0) ?? 0)),
          0
        );
        return acc + pSum;
      }, 0)
    : 0;
  const shpCnt =
    shipLogData?.summary != null
      ? Math.max(
          0,
          Math.round(
            (safeFiniteNumber(shipLogData.summary.built_events, 0) ?? 0) +
              (safeFiniteNumber(shipLogData.summary.lost_events, 0) ?? 0)
          )
        )
      : ownedShipTotal;

  const effNowSec =
    nowEpochSec != null && nowEpochSec > 0 ? nowEpochSec : Math.floor(Date.now() / 1000);
  const specialEvents = useMemo(
    () => deriveSpecialEventsForDashboard(dashboard?.universe_status?.event_calendar, effNowSec),
    [dashboard?.universe_status?.event_calendar, effNowSec]
  );
  const hasActiveSpecialEvent = specialEvents.some((ev) => ev.active);

  const navItems: Array<{ page: PageKey; code: string; title: string; badgeId?: string; badgeText?: string; badgeExtraCls?: string }> = [
    { page: "dashboard", code: "DSH", title: "Dashboard" },
    { page: "buildings", code: "BLD", title: "Buildings & ETAs", badgeId: "nav-bld-badge", badgeText: "21" },
    { page: "research", code: "RES", title: "Research & ETAs", badgeId: "nav-res-badge", badgeText: String(resCount) },
    { page: "combat", code: "CMB", title: "Fleet Build", badgeId: "nav-cmb-badge", badgeText: "1:1" },
    { page: "fleet-control", code: "FLT", title: "Fleet Control", badgeId: "nav-flt-ctrl-badge", badgeText: String(activeFlightCount) },
    { page: "ship-log", code: "SHP", title: "Ships Built & Lost", badgeId: "nav-shp-badge", badgeText: String(shpCnt) },
    { page: "sectors", code: "SEC", title: "Scanned Sectors", badgeId: "nav-sec-badge", badgeText: String(secCnt) },
    { page: "espionage", code: "SPY", title: "Espionage Intel", badgeId: "nav-spy-badge", badgeText: String(spyCnt) },
    { page: "colonies", code: "COL", title: "Possible Colonies", badgeId: "nav-col-badge", badgeText: String(colCnt) },
    { page: "attacks", code: "ATK", title: "Attack Results", badgeId: "nav-atk-badge", badgeText: String(atkCnt) },
    { page: "recyclers", code: "REC", title: "Recyclers & Inbox", badgeId: "nav-rec-badge", badgeText: String(recCnt) },
    { page: "operations", code: "OPS", title: "Operations Queue", badgeId: "nav-queue-count", badgeText: String(planCount) },
    { page: "action-graph", code: "DAG", title: "Action Graph", badgeId: "nav-graph-badge", badgeText: isAiPlanner ? "AI" : "PRI", badgeExtraCls: isAiPlanner ? " is-ga" : "" },
    { page: "ranking", code: "RNK", title: "Ranking Evolution", badgeId: "nav-rank-badge", badgeText: rankBadgeTxt },
    { page: "config", code: "CFG", title: "Strategy Config" },
  ];

  return (
    <aside
      className={`hud-sidebar${uiPrefs.sidebarOpen ? " is-open" : ""}`}
      id="app-sidebar"
      aria-label="Primary navigation and autopilot"
    >
      <div className="sidebar-head">
        <div className="sidebar-brand">
          <span className="module-code tabular">CMD</span>
          <div className="brand-titles">
            <h1>SpaceInvasion Control</h1>
            <span className="brand-sub tabular" id="val-speedup">
              {speedupText}
            </span>
          </div>
        </div>
        <button
          type="button"
          className="btn btn-secondary btn-sm sidebar-mobile-toggle"
          id="btn-sidebar-toggle"
          aria-expanded={uiPrefs.sidebarOpen ? "true" : "false"}
          aria-controls="sidebar-body"
          onClick={() => setUiPref("sidebarOpen", !uiPrefs.sidebarOpen)}
        >
          Menu
        </button>
      </div>

      <div className="sidebar-body" id="sidebar-body">
        <section className="sidebar-section" aria-label="Browser and API session status">
          <div className="session-card">
            <div className="session-row">
              <span className={apiPipClass} id="api-pip" aria-hidden="true" />
              <span id="api-status-text" className="tabular">
                {apiStatusText}
              </span>
            </div>
            <div className="session-row">
              <span className={chromePipClass} id="chrome-pip" aria-hidden="true" />
              <span id="chrome-status-text" className="tabular">
                {chromeStatusText}
              </span>
            </div>
            <button
              type="button"
              className="btn btn-warning btn-sm"
              id="btn-ensure-session"
              hidden={!showEnsureBtn}
              onClick={onEnsureSession}
            >
              Enter Universe
            </button>
            {novncUrl ? (
              <a
                href={String(novncUrl)}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-secondary btn-sm"
                id="btn-open-novnc"
                style={{ textAlign: "center", textDecoration: "none" }}
                title={`Open live container browser via noVNC (:${novncPort}) to log in or solve CAPTCHA`}
              >
                Open Game Browser (:{novncPort})
              </a>
            ) : null}
          </div>
        </section>

        <nav className="sidebar-section sidebar-nav" aria-label="Console views">
          <div className="nav-label tabular">Navigation</div>
          {navItems.map((item) => {
            const isAct = activePage === item.page;
            return (
              <button
                key={item.page}
                type="button"
                className={`sidebar-link${isAct ? " active" : ""}`}
                data-page={item.page}
                aria-current={isAct ? "page" : undefined}
                onClick={() => setActivePage(item.page)}
              >
                <span className="nav-code tabular">{item.code}</span>
                <span className="nav-title">{item.title}</span>
                {item.badgeId ? (
                  <span
                    className={`nav-badge tabular${item.badgeExtraCls || ""}`}
                    id={item.badgeId}
                  >
                    {item.badgeText}
                  </span>
                ) : null}
              </button>
            );
          })}
        </nav>

        <section className="sidebar-section sidebar-autopilot" aria-label="Commander autopilot">
          <div className="autopilot-status">
            <span className={runBadgeCls} id="loop-run-badge">
              {runBadgeText}
            </span>
            <span className="budget-readout tabular" id="val-budget">
              {budgetText}
            </span>
          </div>

          <div className="stack-actions">
            <button
              type="button"
              className={`btn btn-secondary btn-sm${paused ? " btn-warning" : ""}`}
              id="btn-pause-toggle"
              aria-pressed={paused ? "true" : "false"}
              onClick={onPauseToggle}
            >
              <span id="pause-label">{paused ? "Resume Auto" : "Pause Auto"}</span>
            </button>

            <button type="button" className="btn btn-secondary btn-sm" id="btn-sync" onClick={onSync}>
              <span>Sync</span>
            </button>

            <button
              type="button"
              className="btn btn-primary btn-sm btn-span"
              id="btn-tick-now"
              onClick={onTickNow}
            >
              <span>Run 1 Tick</span>
            </button>
          </div>
        </section>

        <div className="sidebar-bottom">
          {specialEvents.length > 0 ? (
            <div
              className="special-events-banner sidebar-special-events"
              id="special-events-strip"
              role="status"
              aria-live="polite"
            >
              <span className="module-code tabular special-events-badge" id="special-events-badge">
                {hasActiveSpecialEvent ? "SPECIAL EVENT · ACTIVE" : "SPECIAL EVENT"}
              </span>
              <span id="special-events-list" className="special-events-copy tabular">
                {specialEvents
                  .map((ev) => (ev.datesLabel ? `${ev.name} (${ev.datesLabel})` : ev.name))
                  .join(" · ")}
              </span>
              <span className="special-events-note tabular" id="special-events-note">
                No bot action taken
              </span>
            </div>
          ) : null}
          <FeedbackBanner />
          <div className="sidebar-foot tabular">
            <span>WIN // VIEWS</span>
          </div>
        </div>
      </div>
    </aside>
  );
};

export default AppSidebar;
