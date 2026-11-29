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
  useBuildingsEtaData,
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

export function computeSelectedBlastFurnacePct(
  dash: Record<string, any> | null | undefined,
  activePlanet: Record<string, any> | null | undefined,
  buildingsEtaData?: Record<string, any> | null
): number {
  const eta =
    buildingsEtaData &&
    activePlanet &&
    buildingsEtaData.planet?.planet_id === activePlanet.planet_id
      ? buildingsEtaData
      : dash?.buildings_eta || null;
  const r2 = safeFiniteNumber(activePlanet?.economy_rates?.resource2, null);
  const etaPct = safeFiniteNumber(eta?.planet_economy?.blast_furnace_pct, null);
  const pct = r2 !== null ? r2 : etaPct !== null ? etaPct : 100;
  return Math.max(0, Math.min(100, Math.round(pct)));
}

export const AppHeader: React.FC = () => {
  const dashboard = useDashboard();
  const activePage = useActivePage();
  const activePlanet = useActivePlanet();
  const buildingsEtaData = useBuildingsEtaData();
  const notifications = useNotifications();
  const notifCenterOpen = useNotifCenterOpen();
  const activeHelpNotif = useActiveHelpNotif();
  const gateResume = useGateResumeState();
  const {
    setDashboard,
    setActivePage,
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

  const b2Pct = computeSelectedBlastFurnacePct(dashboard, activePlanet, buildingsEtaData);
  const bfText = b2Pct === 0 ? "B2: 0% PAUSED" : `B2: ${b2Pct}%`;

  const galSweep = dashboard?.galaxy_sweep || null;
  const galTotal = Math.max(0, Math.round(safeFiniteNumber(galSweep?.total_systems, 0) ?? 0));
  const galExplored = Math.max(
    0,
    Math.round(safeFiniteNumber(galSweep?.explored_systems, 0) ?? 0)
  );
  const galCovRaw = safeFiniteNumber(galSweep?.coverage_pct, null);
  const galCovPct =
    galCovRaw !== null
      ? Math.max(0, Math.min(100, galCovRaw))
      : galTotal > 0
        ? Math.max(0, Math.min(100, (galExplored / galTotal) * 100))
        : null;
  const uniTotal = Math.max(1, Math.round(safeFiniteNumber(galSweep?.universe_total_systems, 5600) ?? 5600));
  const uniExplored = Math.max(
    0,
    Math.round(safeFiniteNumber(galSweep?.universe_explored_systems, galExplored) ?? galExplored)
  );
  const uniCovRaw = safeFiniteNumber(galSweep?.universe_coverage_pct, null);
  const uniCovPct =
    uniCovRaw !== null
      ? Math.max(0, Math.min(100, uniCovRaw))
      : galCovPct !== null
        ? Math.max(0, Math.min(100, (uniExplored / uniTotal) * 100))
        : null;
  const galPhaseLabel =
    String(galSweep?.scan_phase || "").toLowerCase() === "targeted_refresh"
      ? "Targeted Refresh"
      : "Exploratory";
  const galList = Array.isArray(galSweep?.scan_galaxies) && galSweep!.scan_galaxies!.length > 0
    ? galSweep!.scan_galaxies!.map((g) => `G${g}`).join(",")
    : "Galaxy";
  const galCovText =
    galCovPct !== null
      ? `GAL ${galCovPct.toFixed(1)}% · UNI ${(uniCovPct ?? 0).toFixed(1)}%`
      : "GAL --% · UNI --%";
  const galCovTitle =
    galCovPct !== null
      ? `${galList} explored: ${galExplored}/${galTotal} systems (${galCovPct.toFixed(1)}%) · Universe: ${uniExplored}/${uniTotal} (${(uniCovPct ?? 0).toFixed(2)}%) · Phase: ${galPhaseLabel}${galSweep?.in_progress ? " · Sweeping..." : ""}`
      : "Galaxy & Universe exploration progress — click to open Espionage & Galaxy Scanner";

  const hasDashboard = Boolean(dashboard);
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

  const hostileCount = Array.isArray(gs.fleet_alerts)
    ? gs.fleet_alerts.filter((a) => a?.hostile).length
    : 0;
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
  const novncPortTag = novncPort ? ` (:${novncPort})` : "";
  const captchaMsg =
    dashboard?.bot_control?.captcha_message ||
    (novncUrl && novncPort
      ? `CAPTCHA / Security verification active. Open the Game Browser (:${novncPort}), solve the challenge manually, then click Resume.`
      : "CAPTCHA / Security verification active in the game browser. Automation is paused and waiting passively — solve it manually, then click Resume.");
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
            className={`gal-cov-pill tabular${galCovPct !== null && galCovPct >= 100 ? " is-complete" : ""}`}
            id="hud-galaxy-coverage"
            title={galCovTitle}
            onClick={() => setActivePage("espionage")}
          >
            {galCovText}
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
            className={`bf-pill tabular${b2Pct === 0 ? " is-paused" : ""}`}
            id="hud-bf-pill"
            title="Blast furnace rate on selected planet — click to open Buildings & ETAs"
            onClick={() => setActivePage("buildings")}
          >
            {bfText}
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
          <div
            className={`beacon-pill tabular${hostileCount > 0 || gateBlocked ? " is-alert" : ""}`}
            id="hud-alert-beacon"
            role="status"
          >
            <span className="beacon-mark" aria-hidden="true" />
            <span id="val-alerts">
              {captchaBlocked
                ? "CAPTCHA PAUSE · SOLVE IN CHROME"
                : loginBlocked
                  ? "LOGIN REQUIRED · OPEN BROWSER"
                  : isResumingAfterGate
                    ? "RESUMING · READING GAME"
                    : hostileCount > 0
                      ? `HOSTILE ALERT (${hostileCount})`
                      : "SECTOR CLEAR · 0 HOSTILES"}
            </span>
          </div>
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
              Open Game Browser{novncPortTag}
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
