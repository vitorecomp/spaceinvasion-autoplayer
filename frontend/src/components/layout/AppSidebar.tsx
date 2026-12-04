import React from "react";
import {
  feedbackKindForError,
  safeFiniteNumber,
} from "../../api/httpClient";
import {
  useActivePage,
  useApiStatus,
  useConsoleActions,
  useDashboard,
  useUiPrefs,
} from "../../store";
import { PageKey } from "../../types/api";
import { FeedbackBanner } from "./FeedbackBanner";
import { resolveApiPortLabel, resolveNovncPortLabel } from "../../utils/instanceMeta";

export const AppSidebar: React.FC = () => {
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const uiPrefs = useUiPrefs();
  const { apiOnline, reconnectAttempts } = useApiStatus();
  const {
    setActivePage,
    setUiPref,
    loadDashboard,
    apiCommand,
    resumeFromGate,
    showFeedback,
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

  const navItems: Array<{ page: PageKey; code: string; title: string }> = [
    { page: "dashboard", code: "DSH", title: "Dashboard" },
    { page: "buildings", code: "BLD", title: "Buildings & ETAs" },
    { page: "research", code: "RES", title: "Research & ETAs" },
    { page: "combat", code: "CMB", title: "Fleet Build" },
    { page: "fleet-control", code: "FLT", title: "Fleet Control" },
    { page: "ship-log", code: "SHP", title: "Ships Built & Lost" },
    { page: "sectors", code: "SEC", title: "Scanned Sectors" },
    { page: "espionage", code: "SPY", title: "Espionage Intel" },
    { page: "colonies", code: "COL", title: "Possible Colonies" },
    { page: "attacks", code: "ATK", title: "Attack Results" },
    { page: "recyclers", code: "REC", title: "Recyclers & Inbox" },
    { page: "operations", code: "OPS", title: "Operations Queue" },
    { page: "action-graph", code: "DAG", title: "Action Graph" },
    { page: "events", code: "EVT", title: "Events Progress" },
    { page: "ranking", code: "RNK", title: "Ranking Evolution" },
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
              </button>
            );
          })}
        </nav>

        <section className="sidebar-section sidebar-autopilot" aria-label="Commander autopilot">
          <div className="stack-actions">
            <button
              type="button"
              className={`btn btn-sm btn-span${paused ? " btn-warning" : " btn-secondary"}`}
              id="btn-pause-toggle"
              aria-pressed={paused ? "true" : "false"}
              onClick={onPauseToggle}
            >
              <span id="pause-label">{paused ? "Unpause" : "Pause"}</span>
            </button>
          </div>
        </section>

        <div className="sidebar-bottom">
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
