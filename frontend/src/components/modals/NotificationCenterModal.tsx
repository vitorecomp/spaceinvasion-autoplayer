import React, { useState } from "react";
import {
  feedbackKindForError,
  safeFiniteNumber } from "../../api/httpClient";
import {
  filterNotificationsForCenter,
  needsOperatorAction,
  normalizeNotifSeverityTier,
  sortNotificationsForCenter,
  useConsoleActions,
  useDashboard,
  useNotifCenterOpen,
  useNotifHistoryItems,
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

function formatUtcTimestamp(tsVal: unknown): string {
  const ts = safeFiniteNumber(tsVal, 0) ?? 0;
  if (ts <= 0) return "";
  try {
    return `${new Date(ts * 1000).toISOString().slice(0, 16).replace("T", " ")} UTC`;
  } catch {
    return "";
  }
}

export const NotificationCenterModal: React.FC = () => {
  const dashboard = useDashboard();
  const notifications = useNotifications();
  const historyItems = useNotifHistoryItems();
  const notifCenterOpen = useNotifCenterOpen();
  const uiPrefs = useUiPrefs();
  const {
    closeNotificationCenter,
    refreshNotificationCenter,
    setUiPref,
    apiCommand,
    showFeedback,
  } = useConsoleActions();
  const [noteOpenById, setNoteOpenById] = useState<Record<number, boolean>>({});
  const [noteDraftById, setNoteDraftById] = useState<Record<number, string>>({});

  const items = Array.isArray(notifications.items) ? notifications.items : [];
  const rawFilter = uiPrefs.notifFilter;
  const curFilter: "active" | "unread" | "dismissed" =
    rawFilter === "unread" || rawFilter === "dismissed" ? rawFilter : "active";
  const visibleItems = filterNotificationsForCenter(items, historyItems, curFilter);
  const sortedItems = sortNotificationsForCenter(visibleItems);
  const latestGate = normalizeGateEntry(dashboard?.latest_gate);

  const onFilterClick = (f: "active" | "unread" | "dismissed") => {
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

  const onDismissRead = async () => {
    try {
      await apiCommand({ command: "notifications_ack_all", status: "dismissed", scope: "read" });
      await refreshNotificationCenter();
    } catch (err: any) {
      showFeedback(`Failed dismissing read notifications: ${err.message}`, feedbackKindForError(err));
    }
  };

  const onAckOne = async (nid: number, status: "read" | "dismissed", noteText?: string) => {
    try {
      const trimmedNote = typeof noteText === "string" ? noteText.trim() : "";
      await apiCommand({
        command: "notification_ack",
        notification_id: nid,
        status,
        ...(trimmedNote ? { note: trimmedNote } : {}),
      });
      if (trimmedNote) {
        setNoteDraftById((prev) => ({ ...prev, [nid]: "" }));
        setNoteOpenById((prev) => ({ ...prev, [nid]: false }));
      }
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
                ["dismissed", "History"],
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
          <div className="inline-actions" style={{ gap: "8px" }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-notif-dismiss-read"
              disabled={curFilter === "dismissed"}
              onClick={onDismissRead}
            >
              Dismiss Read
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-notif-mark-all"
              disabled={curFilter === "dismissed"}
              onClick={onMarkAllRead}
            >
              Mark All Read
            </button>
          </div>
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
                : curFilter === "dismissed"
                  ? "No dismissed notifications in history."
                  : "No active notifications."}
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

              const rawRes =
                n?.details &&
                typeof n.details === "object" &&
                n.details.resolution &&
                typeof n.details.resolution === "object"
                  ? (n.details.resolution as Record<string, any>)
                  : null;
              const resWhen = rawRes
                ? safeFiniteNumber(rawRes.when, null)
                : safeFiniteNumber(n.acknowledged_ts, null);
              const resWho = rawRes && rawRes.who ? String(rawRes.who) : "";
              const resWhy = rawRes && rawRes.why ? String(rawRes.why) : "";
              const resUtc = formatUtcTimestamp(resWhen);
              const showResolution = Boolean(rawRes || (n.status === "dismissed" && resWhen));
              const noteOpen = Boolean(noteOpenById[n.id]);
              const noteDraft = noteDraftById[n.id] || "";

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
                  {showResolution ? (
                    <div className="notif-item-resolution" data-notif-resolution="true">
                      <span className="notif-res-meta tabular" title={resUtc || undefined}>
                        {resWho ? `RESOLVED · ${resWho}` : "DISMISSED"}
                        {resWhen ? ` · ${formatNotifAge(resWhen)}${resUtc ? ` (${resUtc})` : ""}` : ""}
                      </span>
                      {resWhy ? <span className="notif-res-why">{resWhy}</span> : null}
                    </div>
                  ) : null}
                  {noteOpen && n.status !== "dismissed" ? (
                    <div className="notif-inline-note">
                      <input
                        type="text"
                        className="notif-note-input"
                        data-notif-note-input={n.id}
                        value={noteDraft}
                        maxLength={500}
                        placeholder="Resolution note (what was done)..."
                        onChange={(e) => {
                          const val = e.target.value;
                          setNoteDraftById((prev) => ({ ...prev, [n.id]: val }));
                        }}
                      />
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        data-notif-save-note={n.id}
                        disabled={!noteDraft.trim()}
                        onClick={() => onAckOne(n.id, "read", noteDraft)}
                      >
                        Save Note
                      </button>
                    </div>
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
                    {n.status !== "dismissed" ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        data-notif-note-toggle={n.id}
                        onClick={() => {
                          setNoteOpenById((prev) => ({ ...prev, [n.id]: !prev[n.id] }));
                        }}
                      >
                        {noteOpen ? "Hide Note" : "Add Note"}
                      </button>
                    ) : null}
                    {n.status === "unread" ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => onAckOne(n.id, "read", noteDraft)}
                      >
                        Mark Read
                      </button>
                    ) : null}
                    {n.status !== "dismissed" ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => onAckOne(n.id, "dismissed", noteDraft)}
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
