import React from "react";
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppHeader } from "../../components/layout/AppHeader";
import { ConsoleProvider, useConsoleActions } from "../../store";
import { HelpAlertModal } from "./HelpAlertModal";
import { NotificationCenterModal } from "./NotificationCenterModal";
import {
  createBaseDashboard,
  installMockFetch,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";

describe("Top-bar notification badge, auto-opened HelpAlertModal, and NotificationCenterModal persistence", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("displays unread badge, auto-opens HelpAlertModal, opens NotificationCenterModal, and hides badge after Mark All Read", async () => {
    let notifState = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 42,
          code: "NTF-0042",
          severity: "warning",
          category: "action_aborted",
          action_kind: "SPY",
          planet_coords: "02:380:12",
          target_name: "02:381:13",
          title: "SPY could not execute: 02:381:13",
          message: "Fleet dispatch failed: unexpected server error",
          help_prompt: "Please check [02:380:12] in Chrome (:9222) if operator action is needed.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: Math.floor(Date.now() / 1000) - 5,
        },
      ],
    };

    const getDash = () =>
      createBaseDashboard({
        notifications: notifState,
      });

    const { postedCommands } = installMockFetch({
      getDashboard: getDash,
      onCommand: (body) => {
        if (body.command === "notifications_ack_all" || body.command === "notification_ack") {
          notifState = {
            unread_count: 0,
            active_count: 0,
            items: notifState.items.map((item) => ({ ...item, status: "read" })),
          };
          return { ok: true, notifications: notifState };
        }
        return { ok: true, notifications: notifState };
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppHeader />
        <HelpAlertModal />
        <NotificationCenterModal />
      </ConsoleProvider>
    );

    await waitFor(() => {
      const badge = container.querySelector("#notif-unread-badge") as HTMLElement;
      expect(badge).not.toBeNull();
      expect(badge.hidden).toBe(false);
      expect(badge.textContent).toBe("1");
    });

    const helpModal = container.querySelector("#notif-help-modal") as HTMLElement;
    expect(helpModal.hidden).toBe(false);
    expect(container.querySelector("#notif-help-title")?.textContent).toContain("SPY");
    expect(container.querySelector("#notif-help-prompt")?.textContent).toContain("Chrome (:9222)");

    fireEvent.click(container.querySelector("#btn-notifications")!);
    await waitFor(() => {
      const center = container.querySelector("#notif-center-modal") as HTMLElement;
      expect(center.hidden).toBe(false);
      expect(container.querySelector("#notif-center-list")?.textContent).toContain("02:381:13");
    });

    fireEvent.click(container.querySelector("#btn-notif-mark-all")!);
    await waitFor(() => {
      expect(postedCommands.some((c) => c.command === "notifications_ack_all")).toBe(true);
      const badge = container.querySelector("#notif-unread-badge") as HTMLElement;
      expect(badge.hidden).toBe(true);
    });
  });

  it("shows non-blocking resuming popup with disabled button until first executed action and renders latest_gate ledger", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    let notifState = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 91,
          code: "NTF-0091",
          severity: "error",
          category: "captcha_gate",
          action_kind: "SECURITY_CHECK",
          title: "CAPTCHA / Security Verification Required",
          message: "Turnstile verification required",
          help_prompt: "Solve manually in Chrome (:9222), then click Solved.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 10,
        },
      ],
    };
    let botCtrl: Record<string, any> = {
      paused: true,
      captcha_blocked: true,
      captcha_message: "Turnstile verification required",
    };

    const getDash = () =>
      createBaseDashboard({
        bot_control: { ...botCtrl },
        notifications: notifState,
        latest_gate: {
          ts: nowSec - 10,
          kind: "gate_detected",
          source: "bridge",
          message: "Turnstile verification required",
          command_kind: "tick_once",
          requested_page: "internalBuildings",
          seconds_since_previous_gate_cleared: 725,
          page_views_last_60s: 6,
          pages_last_hour: 142,
          pages_since_previous_gate: 2180,
          galaxy_views_since_gate: 473,
          last_executed_action_kinds: ["BUILD", "SPY", "TRANSPORT"],
        },
      });

    const { postedCommands, requestedUrls } = installMockFetch({
      getDashboard: getDash,
      onCommand: (body) => {
        if (body.command === "bot_control" && body.paused === false) {
          botCtrl = {
            paused: false,
            captcha_blocked: false,
            resuming_from_gate: true,
            resuming_started_ts: nowSec,
            resuming_until_ts: nowSec + 300,
          };
          return { ok: true, command: "bot_control", bot_control: { ...botCtrl } };
        }
        if (body.command === "notification_ack") {
          notifState = {
            unread_count: 0,
            active_count: 0,
            items: notifState.items.map((item) => ({ ...item, status: "read" })),
          };
          return { ok: true, notifications: notifState };
        }
        return { ok: true, notifications: notifState };
      },
    });

    let actionsRef: ReturnType<typeof useConsoleActions> | null = null;
    const Driver: React.FC = () => {
      actionsRef = useConsoleActions();
      return null;
    };

    const { container } = render(
      <ConsoleProvider>
        <Driver />
        <AppHeader />
        <HelpAlertModal />
        <NotificationCenterModal />
      </ConsoleProvider>
    );

    await waitFor(() => {
      const modal = container.querySelector("#notif-help-modal") as HTMLElement;
      expect(modal.hidden).toBe(false);
    });

    fireEvent.click(container.querySelector("#btn-captcha-resume")!);
    await waitFor(() => {
      expect(
        postedCommands.some((c) => c.command === "bot_control" && c.paused === false && c.captcha_solved === true)
      ).toBe(true);
      expect(container.querySelector("#notif-help-prompt")?.textContent).toBe(
        "Resuming — the bot first reads the game again; the first action follows in about a minute"
      );
    });

    // Does NOT trigger slow blocking ?refresh=1 on Resume
    expect(requestedUrls.some((u) => u.includes("refresh=1"))).toBe(false);

    const helpModal = container.querySelector("#notif-help-modal") as HTMLElement;
    const resumeBtn = container.querySelector("#btn-captcha-resume") as HTMLButtonElement;
    const banner = container.querySelector("#captcha-gate-banner") as HTMLElement;
    const headerBtn = container.querySelector("#btn-header-captcha-resume") as HTMLButtonElement;
    expect(helpModal.hidden).toBe(false);
    expect(resumeBtn.disabled).toBe(true);
    expect(banner.hidden).toBe(false);
    expect(banner.className).toContain("is-resuming");
    expect(headerBtn.disabled).toBe(true);

    // Notification center renders latest_gate cause ledger
    fireEvent.click(container.querySelector("#btn-notifications")!);
    await waitFor(() => {
      const ledger = container.querySelector("#latest-gate-ledger") as HTMLElement;
      expect(ledger).not.toBeNull();
      expect(ledger.textContent).toContain("tick_once");
      expect(ledger.textContent).toContain("internalBuildings");
      expect(ledger.textContent).toContain("12m 5s");
      expect(ledger.textContent).toContain("142");
      expect(ledger.textContent).toContain("2,180");
      expect(ledger.textContent).toContain("473");
      expect(ledger.textContent).toContain("BUILD");
    });

    // Server clears resuming_from_gate after first executed action -> modal and banner close
    botCtrl = { paused: false, captcha_blocked: false };
    await act(async () => {
      await actionsRef!.loadDashboard({ refresh: false, force: true });
    });
    await waitFor(() => {
      expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
      expect((container.querySelector("#captcha-gate-banner") as HTMLElement).hidden).toBe(true);
    });
  });

  it("auto-clears resuming popup after 5 minutes (300s) even without a poll clear", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const nowSec = Math.floor(Date.now() / 1000);
    let notifState = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 92,
          code: "NTF-0092",
          severity: "error",
          category: "captcha_gate",
          title: "CAPTCHA Required",
          message: "Turnstile check",
          help_prompt: "Solve in Chrome.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 5,
        },
      ],
    };
    let botCtrl: Record<string, any> = {
      paused: true,
      captcha_blocked: true,
      captcha_message: "Turnstile check",
    };

    installMockFetch({
      getDashboard: () =>
        createBaseDashboard({
          bot_control: { ...botCtrl },
          notifications: notifState,
        }),
      onCommand: (body) => {
        if (body.command === "bot_control" && body.paused === false) {
          botCtrl = {
            paused: false,
            captcha_blocked: false,
            resuming_from_gate: true,
            resuming_started_ts: nowSec,
            resuming_until_ts: nowSec + 300,
          };
          return { ok: true, command: "bot_control", bot_control: { ...botCtrl } };
        }
        if (body.command === "notification_ack") {
          notifState = {
            unread_count: 0,
            active_count: 0,
            items: notifState.items.map((item) => ({ ...item, status: "read" })),
          };
          return { ok: true, notifications: notifState };
        }
        return { ok: true, notifications: notifState };
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppHeader />
        <HelpAlertModal />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(false);
    });

    fireEvent.click(container.querySelector("#btn-captcha-resume")!);
    await waitFor(() => {
      expect((container.querySelector("#btn-captcha-resume") as HTMLButtonElement).disabled).toBe(true);
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(300_500);
    });

    await waitFor(() => {
      expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
      expect((container.querySelector("#captcha-gate-banner") as HTMLElement).hidden).toBe(true);
    });
  });
});
