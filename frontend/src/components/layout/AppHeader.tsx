import React from "react";
import { feedbackKindForError, safeFiniteNumber } from "../../api/httpClient";
import {
  isGateActionCategory,
  needsOperatorAction,
  RESUMING_FROM_GATE_MESSAGE,
  summarizeUnreadBell,
  useActiveHelpNotif,
  useActivePage,
  useActivePlanet,
  useConsoleActions,
  useDashboard,
  useGateResumeState,
  useNotifCenterOpen,
  useNotifications,
} from "../../store";
import { PAGE_TITLES } from "../../types/api";
import {
  formatInstanceUniverseLabel,
  resolveInstanceSwitchHref,
  resolveNovncPortLabel,
} from "../../utils/instanceMeta";

function fmtClock(tsSec: unknown): string {
  if (!tsSec) return "SYNC --:--:--";
  const ts = safeFiniteNumber(tsSec, null);
  if (ts === null) return "SYNC ACTIVE";
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return "SYNC ACTIVE";
  return `SYNC ${d.toTimeString().slice(0, 8)}`;
}

function formatColonyOptionLabel(
  planet: Record<string, any>,
  customNames: Record<string, string> | null | undefined
): string {
  const resolvedName =
    (customNames && typeof customNames === "object" ? customNames[String(planet.planet_id)] : "") ||
    planet.custom_name ||
    planet.name;
  return `${planet.coords} ${resolvedName}`;
}

export const AppHeader: React.FC = () => {
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const activePlanet = useActivePlanet();
  const notifications = useNotifications();
  const notifCenterOpen = useNotifCenterOpen();
  const activeHelpNotif = useActiveHelpNotif();
  const gateResume = useGateResumeState();
  const {
    setDashboard,
    setSelectedPlanetId,
    openNotificationCenter,
    resumeFromGate,
    apiCommand,
    loadDashboard,
    setConfigSaving,
    bumpDashboardSeq,
    refreshSectorsView,
    showFeedback,
  } = useConsoleActions();
  const [scanToggling, setScanToggling] = React.useState(false);
  const [boostToggling, setBoostToggling] = React.useState(false);
  const [eventsToggling, setEventsToggling] = React.useState(false);

  const gs = dashboard?.state || {};
  const planets = Array.isArray(gs.planets) ? gs.planets : [];
  const customPlanetNames = dashboard?.custom_planet_names;
  const canCyclePlanets = planets.length > 1;
  const activePlanetIdx = activePlanet
    ? planets.findIndex((p) => Number(p.planet_id) === Number(activePlanet.planet_id))
    : -1;
  const prevPlanet = canCyclePlanets
    ? planets[(activePlanetIdx >= 0 ? activePlanetIdx - 1 + planets.length : planets.length - 1) % planets.length]
    : null;
  const nextPlanet = canCyclePlanets
    ? planets[(activePlanetIdx >= 0 ? activePlanetIdx + 1 : 0) % planets.length]
    : null;
  const instanceMeta = dashboard?.instance_meta || null;
  const instancesList = Array.isArray(instanceMeta?.instances) ? instanceMeta.instances : [];
  const activeInstanceName = String(instanceMeta?.instance || "default");
  const universeText = formatInstanceUniverseLabel(dashboard);
  const clockText = fmtClock(gs.timestamp);

  const tempVal = safeFiniteNumber(activePlanet?.temperature, null);
  const fUsedVal = safeFiniteNumber(activePlanet?.fields_used, null);
  const fMaxVal = safeFiniteNumber(activePlanet?.fields_max, null);
  const specsText = activePlanet
    ? `TEMP ${tempVal === null ? "—" : tempVal}°C · FIELDS ${fUsedVal === null ? "—" : fUsedVal}/${fMaxVal === null ? "—" : fMaxVal}`
    : "TEMP --°C · FIELDS --/--";

  const hasDashboard = Boolean(dashboard);
  const fullEventsOn = Boolean(dashboard?.config?.full_events_mode);
  const eventsToggleText = !hasDashboard
    ? "FULL EVENTS: --"
    : eventsToggling
      ? fullEventsOn
        ? "DISABLING..."
        : "ENABLING..."
      : fullEventsOn
        ? "FULL EVENTS: ON"
        : "FULL EVENTS";
  const eventsToggleTitle = !hasDashboard
    ? "Waiting for telemetry before toggling Full Events mode"
    : fullEventsOn
      ? "Full Events is ACTIVE — weekly rotation events (Treasure Hunt, Recycle Day past 100 clears, Spacia attacks & re-spies, Alien waves) and active special/seasonal events (e.g. Christmas Event) get complete fleet slot and dispatch priority ahead of normal raids, scans, transports, stations, and builds. P0 escapes, standing starbase saves, Bash limits, safe combat (>=1.4x), and CAPTCHA pauses remain strictly enforced. Click to return to normal priority."
      : "Click to enable Full Events: gives complete fleet slot and dispatch priority to all active fleet-dependent events — weekly rotation (Treasure Hunt, Recycle Day, Spacia, Alien waves) and special/seasonal events (e.g. Christmas Event) — while strictly preserving P0 escapes, standing starbase saves, Bash limits, safe combat (>=1.4x), and CAPTCHA pauses.";

  const onToggleFullEvents = async () => {
    if (!dashboard || eventsToggling) return;
    const nextEvents = !fullEventsOn;
    setEventsToggling(true);
    setConfigSaving((c) => c + 1);
    bumpDashboardSeq();
    try {
      await apiCommand({
        command: "update_config",
        config: { full_events_mode: nextEvents },
      });
      setDashboard((prev) =>
        prev
          ? {
              ...prev,
              config: { ...(prev.config || {}), full_events_mode: nextEvents },
            }
          : prev
      );
      showFeedback(
        nextEvents
          ? "Full Events ENABLED — active weekly rotation and special/seasonal events (Treasure Hunt, Recycle Day, Spacia, Alien waves, Christmas) now have complete fleet slot and dispatch priority (P0 escapes, standing saves, Bash, and safe combat remain enforced)."
          : "Full Events disabled — restored normal fleet slot and dispatch priority.",
        nextEvents ? "ok" : "warn"
      );
      await loadDashboard({ refresh: false, preserveConfig: false, force: true });
    } catch (err: any) {
      showFeedback(`Failed toggling Full Events: ${err.message}`, feedbackKindForError(err));
    } finally {
      setConfigSaving((c) => Math.max(0, c - 1));
      setEventsToggling(false);
    }
  };

  const fullBoostOn = Boolean(dashboard?.config?.full_boost_enabled);
  const boostToggleText = !hasDashboard
    ? "FULL BOOST: --"
    : boostToggling
      ? fullBoostOn
        ? "DISABLING..."
        : "BOOSTING..."
      : fullBoostOn
        ? "FULL BOOST: ON"
        : "FULL BOOST";
  const boostToggleTitle = !hasDashboard
    ? "Waiting for telemetry before toggling Full Boost mode"
    : fullBoostOn
      ? "Full Boost is ACTIVE — anti-bot click pacing, probation holds, resume ramp, quiet-hours throttling, and sweep/action caps are lifted while you are at the screen. CAPTCHAs still auto-pause for you to solve. Click to return to normal pacing."
      : "Operator online at screen? Click to enable Full Boost: lifts anti-bot click pacing, probation holds, resume ramp, quiet-hours throttling, and sweep/action caps. CAPTCHAs still auto-pause for you to solve.";

  const onToggleFullBoost = async () => {
    if (!dashboard || boostToggling) return;
    const nextBoost = !fullBoostOn;
    setBoostToggling(true);
    setConfigSaving((c) => c + 1);
    bumpDashboardSeq();
    try {
      await apiCommand({
        command: "update_config",
        config: { full_boost_enabled: nextBoost },
      });
      setDashboard((prev) =>
        prev
          ? {
              ...prev,
              config: { ...(prev.config || {}), full_boost_enabled: nextBoost },
            }
          : prev
      );
      showFeedback(
        nextBoost
          ? "Full Boost ENABLED — click pacing, probation holds, quiet-hours throttling, and sweep/action caps lifted (CAPTCHAs still auto-pause)."
          : "Full Boost disabled — restored normal click pacing, probation, quiet-hours throttling, and action caps.",
        nextBoost ? "ok" : "warn"
      );
      await loadDashboard({ refresh: false, preserveConfig: false, force: true });
    } catch (err: any) {
      showFeedback(`Failed toggling Full Boost: ${err.message}`, feedbackKindForError(err));
    } finally {
      setConfigSaving((c) => Math.max(0, c - 1));
      setBoostToggling(false);
    }
  };

  const scansAllowed = Boolean(dashboard?.config?.allow_galaxy_scan);
  const scanToggleText = !hasDashboard
    ? "SCANS: --"
    : scanToggling
      ? scansAllowed
        ? "SUSPENDING..."
        : "RESUMING..."
      : scansAllowed
        ? "SUSPEND SCANS"
        : "SCANS SUSPENDED";
  const scanToggleTitle = !hasDashboard
    ? "Waiting for telemetry before toggling galaxy scans"
    : scansAllowed
      ? "Automatic galaxy scans are ACTIVE — click to immediately suspend new scans (stops any running sweep before the next system)"
      : "Automatic galaxy scans are SUSPENDED — click to resume scheduled galaxy scans";

  const onToggleScans = async () => {
    if (!dashboard || scanToggling) return;
    const nextAllowed = !scansAllowed;
    setScanToggling(true);
    setConfigSaving((c) => c + 1);
    bumpDashboardSeq();
    try {
      await apiCommand({
        command: "update_config",
        config: { allow_galaxy_scan: nextAllowed },
      });
      setDashboard((prev) =>
        prev
          ? {
              ...prev,
              config: { ...(prev.config || {}), allow_galaxy_scan: nextAllowed },
            }
          : prev
      );
      showFeedback(
        nextAllowed
          ? "Galaxy scans resumed — automatic sweeps & scan actions are enabled."
          : "Galaxy scans suspended — no new automatic scans will start and any running sweep will stop before the next system.",
        nextAllowed ? "ok" : "warn"
      );
      await loadDashboard({ refresh: false, preserveConfig: false, force: true });
      if (activePage === "sectors") {
        await refreshSectorsView(undefined, undefined, null, { background: true });
      }
    } catch (err: any) {
      showFeedback(`Failed toggling galaxy scans: ${err.message}`, feedbackKindForError(err));
    } finally {
      setConfigSaving((c) => Math.max(0, c - 1));
      setScanToggling(false);
    }
  };

  const bellSummary = summarizeUnreadBell(notifications.unread_count, notifications.items);
  const unreadCnt = bellSummary.unreadCount;
  const bellClassName =
    unreadCnt > 0
      ? `notif-bell-btn tabular has-unread sev-${bellSummary.highestSeverity}`
      : "notif-bell-btn tabular";

  const captchaBlocked = Boolean(dashboard?.bot_control?.captcha_blocked);
  const loginBlocked = Boolean(dashboard?.bot_control?.login_blocked);
  const gateBlocked = captchaBlocked || loginBlocked;
  const novncUrl =
    dashboard?.novnc_url ||
    dashboard?.health?.novnc_url ||
    dashboard?.bot_control?.novnc_url ||
    null;
  const novncPort = resolveNovncPortLabel(novncUrl, instanceMeta);
  const captchaMsg =
    dashboard?.bot_control?.captcha_message ||
    (novncUrl
      ? `CAPTCHA / Security verification active in Chrome. Open the Game Browser (:${novncPort}), solve the challenge manually, then click Resume.`
      : "CAPTCHA / Security verification active in Chrome (:9222). Automation is paused and waiting passively — solve it manually in Chrome, then click Resume.");
  const loginMsg =
    dashboard?.bot_control?.login_message ||
    "Log in / join universe in the browser, then Resume.";
  const gateMsg = captchaBlocked ? captchaMsg : loginMsg;
  const helpModalHasCaptchaBtn = Boolean(
    (activeHelpNotif &&
      needsOperatorAction(activeHelpNotif) &&
      (isGateActionCategory(activeHelpNotif.category) || gateBlocked)) ||
      gateResume.modalNotif
  );
  const isResumingAfterGate = Boolean(gateResume.isResuming && !gateBlocked);
  const showGateBanner = gateBlocked || isResumingAfterGate;
  const gateBannerText = isResumingAfterGate ? RESUMING_FROM_GATE_MESSAGE : gateMsg;

  const onResumeFromCaptcha = () => {
    void resumeFromGate({ isCaptchaGate: captchaBlocked });
  };

  return (
    <>
      <header className="hud-ruler" aria-label="Session telemetry bar">
        <div className="ruler-cluster">
          <span className="ruler-page-tag tabular" id="hud-page-title">
            {PAGE_TITLES[activePage] || "DASHBOARD"}
          </span>
          <span className="ruler-sep" aria-hidden="true" />
          <span className="ruler-node tabular" id="hud-universe">
            {universeText}
          </span>
          {instancesList.length > 1 ? (
            <>
              <span className="ruler-sep" aria-hidden="true" />
              <div className="ruler-instance-switcher">
                <label className="ruler-colony-label tabular" htmlFor="instance-switch">
                  INSTANCE
                </label>
                <select
                  id="instance-switch"
                  className="ruler-instance-select tabular"
                  aria-label="Universe Switch"
                  value={activeInstanceName}
                  onChange={(e) => {
                    const chosen = instancesList.find((item) => item.name === e.target.value);
                    if (!chosen) return;
                    const target = resolveInstanceSwitchHref(chosen);
                    if (target && typeof window !== "undefined") {
                      window.location.assign(target);
                    }
                  }}
                >
                  {instancesList.map((entry) => {
                    const labelParts = [entry.name];
                    if (entry.universe) labelParts.push(entry.universe);
                    if (entry.universe_id) labelParts.push(`U${entry.universe_id}`);
                    return (
                      <option key={entry.name} value={entry.name}>
                        {labelParts.join(" · ")} (:{entry.api_port})
                      </option>
                    );
                  })}
                </select>
              </div>
            </>
          ) : null}
          <span className="ruler-sep" aria-hidden="true" />
          <span className="ruler-node tabular" id="hud-clock">
            {clockText}
          </span>
          <span className="ruler-sep" aria-hidden="true" />
          <div className="ruler-colony-selector">
            <label className="ruler-colony-label tabular" htmlFor="planet-select">
              COLONY
            </label>
            <select
              id="planet-select"
              className="ruler-colony-select tabular"
              aria-label="Active planet"
              value={activePlanet ? String(activePlanet.planet_id) : ""}
              onChange={(e) => setSelectedPlanetId(Number(e.target.value))}
            >
              {planets.length === 0 ? (
                <option value="">Loading...</option>
              ) : (
                planets.map((p) => (
                  <option key={p.planet_id} value={String(p.planet_id)}>
                    {formatColonyOptionLabel(p, customPlanetNames)}
                  </option>
                ))
              )}
            </select>
            <div className="ruler-colony-stepper" role="group" aria-label="Quick colony switch">
              <button
                type="button"
                className="ruler-colony-step-btn"
                id="btn-planet-prev"
                aria-label="Previous planet"
                title={
                  prevPlanet
                    ? `Previous colony: ${formatColonyOptionLabel(prevPlanet, customPlanetNames)}`
                    : "Previous colony"
                }
                disabled={!canCyclePlanets}
                onClick={() => {
                  if (prevPlanet) setSelectedPlanetId(Number(prevPlanet.planet_id));
                }}
              >
                <span className="ruler-colony-step-arrow is-up" aria-hidden="true" />
              </button>
              <button
                type="button"
                className="ruler-colony-step-btn"
                id="btn-planet-next"
                aria-label="Next planet"
                title={
                  nextPlanet
                    ? `Next colony: ${formatColonyOptionLabel(nextPlanet, customPlanetNames)}`
                    : "Next colony"
                }
                disabled={!canCyclePlanets}
                onClick={() => {
                  if (nextPlanet) setSelectedPlanetId(Number(nextPlanet.planet_id));
                }}
              >
                <span className="ruler-colony-step-arrow is-down" aria-hidden="true" />
              </button>
            </div>
          </div>
          <span className="ruler-sep" aria-hidden="true" />
          <span className="ruler-node tabular" id="planet-specs">
            {specsText}
          </span>
        </div>

        <div className="ruler-cluster">
          <button
            type="button"
            className={`full-events-pill tabular${hasDashboard && fullEventsOn ? " is-active" : ""}`}
            id="btn-hud-full-events"
            aria-pressed={hasDashboard && fullEventsOn ? "true" : "false"}
            title={eventsToggleTitle}
            disabled={!hasDashboard || eventsToggling}
            onClick={onToggleFullEvents}
          >
            {eventsToggleText}
          </button>
          <button
            type="button"
            className={`full-boost-pill tabular${hasDashboard && fullBoostOn ? " is-active" : ""}`}
            id="btn-hud-full-boost"
            aria-pressed={hasDashboard && fullBoostOn ? "true" : "false"}
            title={boostToggleTitle}
            disabled={!hasDashboard || boostToggling}
            onClick={onToggleFullBoost}
          >
            {boostToggleText}
          </button>
          <button
            type="button"
            className={`scan-toggle-pill tabular${hasDashboard && !scansAllowed ? " is-suspended" : ""}`}
            id="btn-hud-scan-toggle"
            aria-pressed={hasDashboard && !scansAllowed ? "true" : "false"}
            title={scanToggleTitle}
            disabled={!hasDashboard || scanToggling}
            onClick={onToggleScans}
          >
            {scanToggleText}
          </button>
          <button
            type="button"
            className={bellClassName}
            id="btn-notifications"
            aria-label={bellSummary.ariaLabel}
            aria-haspopup="dialog"
            aria-expanded={notifCenterOpen ? "true" : "false"}
            title={bellSummary.title}
            onClick={() => openNotificationCenter()}
          >
            <img src="/bell.svg" alt="" width={15} height={15} className="notif-bell-img" />
            <span className="notif-count-badge" id="notif-unread-badge" hidden={unreadCnt <= 0}>
              {unreadCnt > 99 ? "99+" : String(unreadCnt)}
            </span>
          </button>
        </div>
      </header>

      <div
        className={`captcha-gate-banner${isResumingAfterGate ? " is-resuming" : ""}`}
        id="captcha-gate-banner"
        role="alert"
        hidden={!showGateBanner}
      >
        <div className="captcha-gate-copy">
          <span className="module-code tabular">{isResumingAfterGate ? "RESUMING" : "GATE"}</span>
          <span>{gateBannerText}</span>
        </div>
        <div className="inline-actions" style={{ gap: "8px" }}>
          {novncUrl ? (
            <a
              href={String(novncUrl)}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-secondary btn-sm"
              id="btn-captcha-open-novnc"
              style={{ textDecoration: "none" }}
            >
              Open Game Browser (:{novncPort})
            </a>
          ) : null}
          <button
            type="button"
            className="btn btn-primary btn-sm"
            id={helpModalHasCaptchaBtn ? "btn-header-captcha-resume" : "btn-captcha-resume"}
            disabled={isResumingAfterGate}
            onClick={onResumeFromCaptcha}
          >
            {isResumingAfterGate
              ? "Resuming Bot..."
              : captchaBlocked
                ? "Solved in Chrome — Resume Bot"
                : "Logged in — Resume Bot"}
          </button>
        </div>
      </div>
    </>
  );
};

export default AppHeader;
