import React from "react";
import {
  feedbackKindForError,
  safeFiniteNumber } from "../../api/httpClient";
import {
  needsOperatorAction,
  normalizeNotifSeverityTier,
  sortNotificationsForCenter,
  useConsoleActions,
  useDashboard,
  useNotifCenterOpen,
  useNotifications,
  useUiPrefs,
} from "../../store";
import {
  formatGateActionKinds,
  formatGateAge,
  formatGateCount,
  formatGateDuration,
  normalizeGateEntry,
} from "../../utils/gateFormat";
import { copyNotificationCode, formatNotificationCode } from "./notificationId";

function formatNotifAge(tsVal: unknown): string {
  const ts = safeFiniteNumber(tsVal, 0) ?? 0;
  if (ts <= 0) return "just now";
  const sec = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`;
  return `${Math.floor(sec / 86400)}d ago`;
}

export const NotificationCenterModal: React.FC = () => {
  const dashboard = useDashboard();
  const notifications = useNotifications();
  const notifCenterOpen = useNotifCenterOpen();
  const uiPrefs = useUiPrefs();
  const {
    closeNotificationCenter,
    refreshNotificationCenter,
    setUiPref,
    apiCommand,
    showFeedback,
  } = useConsoleActions();

  const items = Array.isArray(notifications.items) ? notifications.items : [];
  const sortedItems = sortNotificationsForCenter(items);
  const curFilter = uiPrefs.notifFilter || "active";
  const latestGate = normalizeGateEntry(dashboard?.latest_gate);

  const onFilterClick = (f: "active" | "unread" | "all") => {
    setUiPref("notifFilter", f);
    refreshNotificationCenter(f);
  };

  const onMarkAllRead = async () => {
    try {
      await apiCommand({ command: "notifications_ack_all", status: "read" });
      await refreshNotificationCenter();
    } catch (err: any) {
      showFeedback(`Failed marking notifications read: ${err.message}`, feedbackKindForError(err));
    }
  };

  const onAckOne = async (nid: number, status: "read" | "dismissed") => {
    try {
      await apiCommand({ command: "notification_ack", notification_id: nid, status });
      await refreshNotificationCenter();
    } catch (err: any) {
      showFeedback(`Failed updating notification: ${err.message}`, feedbackKindForError(err));
    }
  };

  return (
    <div
      className="notif-modal-backdrop"
      id="notif-center-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="notif-center-title"
      hidden={!notifCenterOpen}
    >
      <div className="notif-modal-card notif-center-card">
        <div className="window-bar">
          <div className="window-title-group">
            <span className="module-code tabular">NTF</span>
            <h2 id="notif-center-title">Persistent System Notifications</h2>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm modal-close-btn"
            id="btn-notif-center-close"
            onClick={closeNotificationCenter}
          >
            Close
          </button>
        </div>
        <div className="notif-center-toolbar">
          <div className="tab-group">
            {(
              [
                ["active", "Active"],
                ["unread", "Unread"],
                ["all", "All History"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className={`tab-btn${curFilter === key ? " active" : ""}`}
                data-notif-filter={key}
                onClick={() => onFilterClick(key)}
              >
                {label}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            id="btn-notif-mark-all"
            onClick={onMarkAllRead}
          >
            Mark All Read
          </button>
        </div>
        <div className="notif-center-body" id="notif-center-list">
          {latestGate ? (
            <section className="gate-ledger-card" id="latest-gate-ledger" aria-label="Latest gate cause entry">
              <div className="notif-item-head">
                <div className="notif-item-title-wrap">
                  <span className="notif-sev-pill tabular sev-error">GATE LEDGER</span>
                  <span className="notif-item-title">
                    {latestGate.command_kind ? `cmd: ${latestGate.command_kind}` : "Latest recorded gate"}
                  </span>
                </div>
                <span className="notif-item-meta tabular">{formatGateAge(latestGate.ts)}</span>
              </div>
              {latestGate.message ? (
                <p className="notif-item-msg tabular">{String(latestGate.message)}</p>
              ) : null}
              <div className="gate-ledger-grid tabular">
                <span>
                  Page: <strong>{latestGate.requested_page || "—"}</strong>
                </span>
                <span>
                  Since Prev Clear:{" "}
                  <strong>{formatGateDuration(latestGate.seconds_since_previous_gate_cleared)}</strong>
                </span>
                <span>
                  Views (60s): <strong>{formatGateCount(latestGate.page_views_last_60s ?? 0)}</strong>
                </span>
                <span>
                  Pages (1h): <strong>{formatGateCount(latestGate.pages_last_hour)}</strong>
                </span>
                <span>
                  Pages Since Prev Gate:{" "}
                  <strong>{formatGateCount(latestGate.pages_since_previous_gate)}</strong>
                </span>
                <span>
                  Galaxy Views Since Gate:{" "}
                  <strong>{formatGateCount(latestGate.galaxy_views_since_gate)}</strong>
                </span>
                <span>
                  Last Actions:{" "}
                  <strong>{formatGateActionKinds(latestGate.last_executed_action_kinds)}</strong>
                </span>
              </div>
            </section>
          ) : null}
          {sortedItems.length === 0 ? (
            <p className="muted">
              {curFilter === "unread"
                ? "No unread notifications."
                : "No notifications recorded in SQLite yet."}
            </p>
          ) : (
            sortedItems.map((n) => {
              const notifCode = formatNotificationCode(n);
              const sevTier = normalizeNotifSeverityTier(n.severity);
              const sev = String(n.severity || "warning").toLowerCase();
              const isActionNeeded = n.status === "unread" && needsOperatorAction(n);
              const cnt = Math.max(1, Math.round(safeFiniteNumber(n.occurrence_count, 1) ?? 1));
              const mParts: string[] = [];
              if (n.planet_coords) mParts.push(`[${n.planet_coords}]`);
              if (cnt > 1) mParts.push(`x${cnt}`);
              mParts.push(String(n.status || "unread").toUpperCase());
              mParts.push(formatNotifAge(n.updated_ts));

              return (
                <div
                  key={n.id}
                  className={`notif-item-row${n.status === "unread" ? " is-unread" : ""}${isActionNeeded ? " is-action-needed" : ""}`}
                  data-notification-id={n.id}
                >
                  <div className="notif-item-head">
                    <div className="notif-item-title-wrap">
                      <span
                        className="notif-id-pill tabular"
                        data-notif-code={notifCode}
                        title="Notification ID — copy and share to troubleshoot"
                      >
                        {notifCode}
                      </span>
                      <span className={`notif-sev-pill tabular sev-${sevTier}`}>
                        {sev.toUpperCase()}
                      </span>
                      {isActionNeeded ? (
                        <span className="notif-action-pill tabular" data-notif-action-tag="true">
                          NEEDS YOUR ACTION
                        </span>
                      ) : null}
                      <span className="notif-item-title">
                        {String(n.title || "Notification")}
                      </span>
                    </div>
                    <span className="notif-item-meta tabular">{mParts.join(" · ")}</span>
                  </div>
                  {n.message ? (
                    <p className="notif-item-msg tabular">{String(n.message)}</p>
                  ) : null}
                  {n.help_prompt ? (
                    <p className="notif-item-help">{String(n.help_prompt)}</p>
                  ) : null}
                  <div className="notif-item-actions">
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      data-copy-notif-id={notifCode}
                      onClick={() => {
                        void copyNotificationCode(notifCode, showFeedback);
                      }}
                    >
                      Copy ID ({notifCode})
                    </button>
                    {n.status === "unread" ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => onAckOne(n.id, "read")}
                      >
                        Mark Read
                      </button>
                    ) : null}
                    {n.status !== "dismissed" ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => onAckOne(n.id, "dismissed")}
                      >
                        Dismiss
                      </button>
                    ) : null}
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
};

export default NotificationCenterModal;
