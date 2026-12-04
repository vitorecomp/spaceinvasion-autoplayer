import React, { useState } from "react";
import { feedbackKindForError } from "../../api/httpClient";
import {
  useActivePage,
  useConsoleActions,
  useDashboard,
  useNowEpochSec,
  useUiPrefs,
} from "../../store";
import {
  EVENT_TABS,
  type EventTabKey,
  countActiveEvents,
  getEventTabBadge,
  normalizeEventTab,
  resolveDefaultEventTab,
} from "./eventsHelpers";
import { AdventTab, ChristmasTab, SpacePassTab, TreasureChestsTab } from "./EventHolidayTabs";
import { AlienTab, RubblefieldsTab, SpaciaRaidTab, SpecialCalendarTab } from "./EventCombatTabs";

export const EventsView: React.FC = () => {
  const activePage = useActivePage();
  const dashboard = useDashboard();
  const uiPrefs = useUiPrefs();
  const nowEpochSec = useNowEpochSec();
  const { setUiPref, loadDashboard, apiCommand, showFeedback } = useConsoleActions();

  const [refreshing, setRefreshing] = useState(false);
  const [inspectingGoldShop, setInspectingGoldShop] = useState(false);

  const effNowSec =
    nowEpochSec != null && nowEpochSec > 0 ? nowEpochSec : Math.floor(Date.now() / 1000);
  const persistedTab = normalizeEventTab(uiPrefs?.eventsTab);
  const activeTab: EventTabKey =
    persistedTab || resolveDefaultEventTab(dashboard, effNowSec);

  const fullEventsEnabled = Boolean(dashboard?.config?.full_events_mode);
  const activeCount = countActiveEvents(dashboard, effNowSec);

  const handleSelectTab = (tab: EventTabKey) => {
    setUiPref("eventsTab", tab);
  };

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      await loadDashboard({ refresh: true, preserveConfig: true, force: true });
    } catch (err: any) {
      showFeedback(`Refresh failed: ${err?.message || "unknown error"}`, feedbackKindForError(err));
    } finally {
      setRefreshing(false);
    }
  };

  const handleInspectGoldShop = async () => {
    setInspectingGoldShop(true);
    try {
      showFeedback("Inspecting Gold Shop (read-only)...", "ok");
      const res = await apiCommand<{ html_bytes?: number }>({
        command: "navigate",
        action: "internalGoldShop",
      });
      showFeedback(
        res?.html_bytes
          ? `Gold Shop inspected (${res.html_bytes.toLocaleString()} bytes).`
          : "Gold Shop inspected.",
        "ok"
      );
      await loadDashboard({ refresh: false, preserveConfig: true, force: true });
    } catch (err: any) {
      showFeedback(
        `Gold Shop inspection failed: ${err?.message || "unknown error"}`,
        feedbackKindForError(err)
      );
    } finally {
      setInspectingGoldShop(false);
    }
  };

  return (
    <section
      className={`page-view ev-view${activePage === "events" ? " active" : ""}`}
      id="view-events"
      aria-label="Events Progress"
      hidden={activePage !== "events"}
    >
      <div className="hud-window page-fill">
        <div className="window-bar window-bar-wrap">
          <div className="window-title-group">
            <span className="module-code tabular">EVT</span>
            <h2>EVENTS PROGRESS</h2>
            <span
              className={`ev-badge tabular ${fullEventsEnabled ? "is-cyan" : "is-muted"}`}
              id="events-full-mode-badge"
            >
              {fullEventsEnabled ? "Full Events Mode: ON" : "Full Events Mode: OFF"}
            </span>
            <span className="module-meta tabular" id="events-active-summary">
              {activeCount} active event{activeCount === 1 ? "" : "s"}
            </span>
          </div>
          <div className="inline-actions">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-events-refresh"
              disabled={refreshing}
              onClick={handleRefresh}
            >
              {refreshing ? "Refreshing..." : "Refresh"}
            </button>
          </div>
        </div>

        <div className="ag-subtab-bar ev-tab-bar-wrap">
          <div
            className="ag-subtab-tabs"
            id="events-tab-bar"
            role="tablist"
            aria-label="Event tabs"
          >
            {EVENT_TABS.map((tab) => {
              const isSelected = activeTab === tab.key;
              const badge = getEventTabBadge(tab.key, dashboard, effNowSec);
              return (
                <button
                  key={tab.key}
                  type="button"
                  role="tab"
                  id={`events-tab-${tab.key}`}
                  data-events-tab={tab.key}
                  aria-selected={isSelected ? "true" : "false"}
                  aria-controls={`events-panel-${tab.key}`}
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
          className="ev-panel-scroll"
          id={`events-panel-${activeTab}`}
          role="tabpanel"
          aria-labelledby={`events-tab-${activeTab}`}
        >
          {activeTab === "treasure_chests" ? (
            <TreasureChestsTab
              dashboard={dashboard}
              nowEpochSec={effNowSec}
              inspectingGoldShop={inspectingGoldShop}
              onInspectGoldShop={handleInspectGoldShop}
            />
          ) : null}
          {activeTab === "christmas" ? (
            <ChristmasTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "advent" ? (
            <AdventTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "space_pass" ? (
            <SpacePassTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "alien" ? (
            <AlienTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "spacia_raid" ? (
            <SpaciaRaidTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "rubblefields" ? (
            <RubblefieldsTab dashboard={dashboard} nowEpochSec={effNowSec} />
          ) : null}
          {activeTab === "special" ? (
            <SpecialCalendarTab
              dashboard={dashboard}
              nowEpochSec={effNowSec}
              onJumpToTab={handleSelectTab}
            />
          ) : null}
        </div>
      </div>
    </section>
  );
};

export default EventsView;
