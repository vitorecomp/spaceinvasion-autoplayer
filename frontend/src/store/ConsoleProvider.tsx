import React, { useEffect, useLayoutEffect, useMemo } from "react";
import { registerHttpBridgeCallbacks } from "../api/httpClient";
import { createConsoleActions } from "./actions";
import {
  consoleStore,
  createConsoleStore,
  getConsoleStorePersistenceForTests,
} from "./consoleStore";
import { ConsoleActionsContext, ConsoleStoreInstanceContext } from "./selectors";
import { ConsoleStore } from "./types";

const useClientSyncEffect = typeof window !== "undefined" ? useLayoutEffect : useEffect;

const VERSION_POLL_MS = 1200;
const DASH_POLL_BASE_MS = 5000;
const DASH_POLL_SLOW_MS = 1000;
const DASH_POLL_MAX_MS = 30000;

export function computeNextDashboardPollDelayMs(
  elapsedMs: number,
  ok: boolean,
  consecutiveSlowOrError: number
): number {
  if (!ok || elapsedMs >= DASH_POLL_SLOW_MS) {
    const expDelay =
      DASH_POLL_BASE_MS * Math.pow(2, Math.min(Math.max(1, consecutiveSlowOrError), 3));
    return Math.min(DASH_POLL_MAX_MS, Math.max(expDelay, Math.round(elapsedMs * 2)));
  }
  return DASH_POLL_BASE_MS;
}

export interface ConsoleProviderProps {
  children: React.ReactNode;
  disableInitialFetch?: boolean;
  enablePersistence?: boolean;
}

export const ConsoleProvider: React.FC<ConsoleProviderProps> = ({
  children,
  disableInitialFetch = false,
  enablePersistence,
}) => {
  const shouldPersist =
    enablePersistence !== undefined
      ? enablePersistence
      : !disableInitialFetch || getConsoleStorePersistenceForTests();

  const activeStore: ConsoleStore = useMemo(() => {
    if (shouldPersist) {
      consoleStore.hydrateIfNeeded();
      return consoleStore;
    }
    return createConsoleStore({
      persist: false,
      hydrateOnInit: false,
      bindUnloadEvents: false,
    });
  }, [shouldPersist]);

  const actions = useMemo(
    () => createConsoleActions(activeStore, { shouldPersist, disableInitialFetch }),
    [activeStore, shouldPersist, disableInitialFetch]
  );

  useEffect(() => {
    return () => {
      actions.cleanup();
      if (shouldPersist) {
        activeStore.flushPersistence(false);
      }
    };
  }, [actions, activeStore, shouldPersist]);

  useClientSyncEffect(() => {
    registerHttpBridgeCallbacks({
      onStatusChange: actions.setApiStatus,
      onNotifications: actions.syncNotificationsPayload,
    });
  }, [actions]);

  useClientSyncEffect(() => {
    if (disableInitialFetch || typeof window === "undefined") return;

    let disposed = false;
    let versionTimer: ReturnType<typeof setTimeout> | null = null;
    let dashTimer: ReturnType<typeof setTimeout> | null = null;
    let versionInFlight = false;
    let versionQueuedTrigger = false;
    let dashInFlight = false;
    let dashQueuedTrigger = false;
    let dashSlowStreak = 0;
    let dashNextAllowedAtMs = 0;

    const isVisible = () => document.visibilityState === "visible";
    const isCaptchaBlocked = () => Boolean(activeStore.getSnapshot().dashboard?.bot_control?.captcha_blocked);
    const canPollVersion = () => !disposed && isVisible() && !isCaptchaBlocked();
    const canPollDashboard = () =>
      !disposed && isVisible() && activeStore.getSnapshot().apiOnline && !isCaptchaBlocked();

    const clearVersionTimer = () => {
      if (versionTimer !== null) {
        clearTimeout(versionTimer);
        versionTimer = null;
      }
    };

    const clearDashTimer = () => {
      if (dashTimer !== null) {
        clearTimeout(dashTimer);
        dashTimer = null;
      }
    };

    const scheduleVersionPoll = (delayMs: number = VERSION_POLL_MS) => {
      clearVersionTimer();
      if (!canPollVersion() || versionInFlight) return;
      versionTimer = setTimeout(() => {
        versionTimer = null;
        void runVersionPoll();
      }, delayMs);
    };

    const runVersionPoll = async (queueIfInFlight = false): Promise<void> => {
      if (!canPollVersion()) return;
      if (versionInFlight) {
        if (queueIfInFlight) versionQueuedTrigger = true;
        return;
      }
      clearVersionTimer();
      versionInFlight = true;
      try {
        await actions.checkApiHealthAndHotReload();
      } finally {
        versionInFlight = false;
        const shouldRunNow = versionQueuedTrigger;
        versionQueuedTrigger = false;
        if (canPollVersion()) {
          if (shouldRunNow) {
            void runVersionPoll();
          } else {
            scheduleVersionPoll(VERSION_POLL_MS);
          }
        }
      }
    };

    const scheduleDashPoll = (delayMs: number = DASH_POLL_BASE_MS) => {
      clearDashTimer();
      if (!canPollDashboard() || dashInFlight) return;
      dashTimer = setTimeout(() => {
        dashTimer = null;
        void runDashPoll(false);
      }, delayMs);
    };

    const runDashPoll = async (initial: boolean, queueIfInFlight = false): Promise<void> => {
      if (disposed) return;
      if (!initial && !canPollDashboard()) return;
      if (dashInFlight) {
        if (queueIfInFlight) dashQueuedTrigger = true;
        return;
      }
      clearDashTimer();
      dashInFlight = true;
      const startedAtMs = Date.now();
      let ok = false;
      try {
        ok = await actions.loadDashboard({ refresh: false, preserveConfig: !initial });
      } finally {
        dashInFlight = false;
        const elapsedMs = Math.max(0, Date.now() - startedAtMs);
        if (!ok || elapsedMs >= DASH_POLL_SLOW_MS) {
          dashSlowStreak = Math.min(dashSlowStreak + 1, 3);
        } else {
          dashSlowStreak = 0;
        }
        const nextDelayMs = computeNextDashboardPollDelayMs(elapsedMs, ok, dashSlowStreak);
        dashNextAllowedAtMs = Date.now() + nextDelayMs;
        const shouldRunNow = dashQueuedTrigger;
        dashQueuedTrigger = false;
        if (canPollDashboard()) {
          if (shouldRunNow) {
            void runDashPoll(false);
          } else {
            scheduleDashPoll(nextDelayMs);
          }
        }
      }
    };

    void runVersionPoll();
    void runDashPoll(true);

    const tickTimer = setInterval(() => {
      if (document.visibilityState !== "visible") return;
      const curPage = activeStore.getSnapshot().activePage;
      const notifOpen = activeStore.getRuntimeSnapshot().notifCenterOpen;
      if (
        curPage === "dashboard" ||
        curPage === "operations" ||
        (curPage as string) === "fleet-control" ||
        notifOpen
      ) {
        actions.setNowEpochSec(Math.floor(Date.now() / 1000));
      }
    }, 1000);

    let prevOnline = activeStore.getSnapshot().apiOnline;
    let prevCaptchaBlocked = isCaptchaBlocked();
    const unsubscribeTimers = activeStore.subscribe(() => {
      const snap = activeStore.getSnapshot();
      const nextOnline = snap.apiOnline;
      const nextCaptchaBlocked = Boolean(snap.dashboard?.bot_control?.captcha_blocked);
      if (prevCaptchaBlocked && !nextCaptchaBlocked && isVisible()) {
        dashSlowStreak = 0;
        dashNextAllowedAtMs = 0;
        if (versionTimer === null && !versionInFlight) {
          scheduleVersionPoll(VERSION_POLL_MS);
        }
        if (nextOnline && dashTimer === null && !dashInFlight) {
          scheduleDashPoll(DASH_POLL_BASE_MS);
        }
      } else if (!prevOnline && nextOnline && canPollDashboard()) {
        if (dashTimer === null && !dashInFlight) {
          const remainingMs =
            dashNextAllowedAtMs > 0 ? Math.max(0, dashNextAllowedAtMs - Date.now()) : 0;
          scheduleDashPoll(remainingMs);
        }
      }
      prevOnline = nextOnline;
      prevCaptchaBlocked = nextCaptchaBlocked;
    });

    const onOnline = () => {
      if (isVisible() && !isCaptchaBlocked()) {
        void runVersionPoll(true);
      }
    };
    const onVis = () => {
      if (!isVisible()) {
        clearVersionTimer();
        clearDashTimer();
        return;
      }
      if (!isCaptchaBlocked()) {
        void runVersionPoll(true);
        if (activeStore.getSnapshot().apiOnline) {
          dashSlowStreak = 0;
          dashNextAllowedAtMs = 0;
          void runDashPoll(false, true);
        }
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev && ev.key === "Escape") {
        const rt = activeStore.getRuntimeSnapshot();
        if (rt.notifCenterOpen) {
          actions.closeNotificationCenter();
        } else if (rt.activeHelpNotif !== null) {
          actions.closeHelpPopupOnly();
        }
      }
    };

    window.addEventListener("online", onOnline);
    document.addEventListener("visibilitychange", onVis);
    document.addEventListener("keydown", onKeyDown);

    return () => {
      disposed = true;
      clearInterval(tickTimer);
      clearVersionTimer();
      clearDashTimer();
      unsubscribeTimers();
      window.removeEventListener("online", onOnline);
      document.removeEventListener("visibilitychange", onVis);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [actions, activeStore, disableInitialFetch]);

  return (
    <ConsoleStoreInstanceContext.Provider value={activeStore}>
      <ConsoleActionsContext.Provider value={actions}>{children}</ConsoleActionsContext.Provider>
    </ConsoleStoreInstanceContext.Provider>
  );
};
