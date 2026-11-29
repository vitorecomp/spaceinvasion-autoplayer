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

describe("Top-bar notification bell severity, action-only HelpAlertModal, and NotificationCenterModal", () => {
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

  it("(i) keeps #notif-help-modal hidden for unread action_aborted warning while updating bell badge and sev-warning", async () => {
    let notifState = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 42,
          code: "NTF-0042",
          severity: "warning",
          category: "action_aborted",
          action_kind: "TRANSPORT",
          planet_coords: "02:380:12",
          target_name: "02:381:13",
          title: "TRANSPORT could not execute: 02:381:13",
          message: "Fleet dispatch failed: unexpected server error",
          help_prompt: "Please check [02:380:12] in the game browser if operator action is needed.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: Math.floor(Date.now() / 1000) - 5,
        },
      ],
    };

    const { postedCommands } = installMockFetch({
      getDashboard: () => createBaseDashboard({ notifications: notifState }),
      onCommand: (body) => {
        if (body.command === "notifications_ack_all" || body.command === "notification_ack") {
          notifState = {
            unread_count: 0,
            active_count: 0,
            items: notifState.items.map((item) => ({ ...item, status: "read" })),
          };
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
      const bell = container.querySelector("#btn-notifications") as HTMLButtonElement;
      const badge = container.querySelector("#notif-unread-badge") as HTMLElement;
      expect(badge.hidden).toBe(false);
      expect(badge.textContent).toBe("1");
      expect(bell.classList.contains("has-unread")).toBe(true);
      expect(bell.classList.contains("sev-warning")).toBe(true);
      expect(bell.classList.contains("sev-error")).toBe(false);
      expect(bell.classList.contains("sev-info")).toBe(false);
    });

    const helpModal = container.querySelector("#notif-help-modal") as HTMLElement;
    expect(helpModal.hidden).toBe(true);

    fireEvent.click(container.querySelector("#btn-notifications")!);
    await waitFor(() => {
      const center = container.querySelector("#notif-center-modal") as HTMLElement;
      expect(center.hidden).toBe(false);
      expect(container.querySelector("#notif-center-list")?.textContent).toContain("02:381:13");
    });

    fireEvent.click(container.querySelector("#btn-notif-mark-all")!);
    await waitFor(() => {
      expect(postedCommands.some((c) => c.command === "notifications_ack_all")).toBe(true);
      const bell = container.querySelector("#btn-notifications") as HTMLButtonElement;
      const badge = container.querySelector("#notif-unread-badge") as HTMLElement;
      expect(badge.hidden).toBe(true);
      expect(bell.classList.contains("has-unread")).toBe(false);
      expect(bell.classList.contains("sev-warning")).toBe(false);
    });
  });

  it("(iii) keeps modal hidden for unread escape_blocked_no_slot error while setting bell sev-error and count label", async () => {
    const notifState = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 55,
          notification_code: "NTF-0055",
          severity: "error",
          category: "escape_blocked_no_slot",
          action_kind: "ESCAPE",
          planet_coords: "02:380:06",
          title: "Escape flight blocked — fleet slots full",
          message: "No free fleet slots available for escape flight.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: Math.floor(Date.now() / 1000) - 8,
        },
      ],
    };

    installMockFetch({
      getDashboard: () => createBaseDashboard({ notifications: notifState }),
    });

    const { container } = render(
      <ConsoleProvider>
        <AppHeader />
        <HelpAlertModal />
        <NotificationCenterModal />
      </ConsoleProvider>
    );

    await waitFor(() => {
      const bell = container.querySelector("#btn-notifications") as HTMLButtonElement;
      const badge = container.querySelector("#notif-unread-badge") as HTMLElement;
      expect(badge.hidden).toBe(false);
      expect(badge.textContent).toBe("1");
      expect(bell.classList.contains("has-unread")).toBe(true);
      expect(bell.classList.contains("sev-error")).toBe(true);
      expect(bell.getAttribute("aria-label")).toContain("1 unread, 1 error");
      expect(bell.getAttribute("title")).toContain("1 unread, 1 error");
    });

    expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
  });

  it("(iv)+(v) picks gate item over newer non-action warnings, pins NEEDS YOUR ACTION in center, reports severity aria-label, and resets after Mark All Read", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    let notifState = {
      unread_count: 7,
      active_count: 7,
      items: [
        {
          id: 207,
          notification_code: "NTF-0207",
          severity: "info",
          category: "inventory_inspect",
          title: "Bonus inventory inspected",
          message: "Read 3 inventory items.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 2,
        },
        {
          id: 206,
          notification_code: "NTF-0206",
          severity: "warning",
          category: "action_aborted",
          title: "TRANSPORT could not execute",
          message: "No cargo free.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 5,
        },
        {
          id: 205,
          notification_code: "NTF-0205",
          severity: "error",
          category: "escape_blocked_no_slot",
          title: "Escape blocked",
          message: "Slots saturated.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 10,
        },
        {
          id: 204,
          notification_code: "NTF-0204",
          severity: "error",
          category: "captcha_gate",
          title: "CAPTCHA Gate Active",
          message: "Solve Turnstile in Chrome.",
          help_prompt: "Solve manually in the game browser, then click Solved.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 30,
        },
        {
          id: 203,
          notification_code: "NTF-0203",
          severity: "warning",
          category: "fleet_protection",
          title: "Target blocked",
          status: "unread",
          updated_ts: nowSec - 40,
        },
        {
          id: 202,
          notification_code: "NTF-0202",
          severity: "warning",
          category: "action_aborted",
          title: "SPY could not execute",
          status: "unread",
          updated_ts: nowSec - 50,
        },
        {
          id: 201,
          notification_code: "NTF-0201",
          severity: "info",
          category: "shop_claim_free",
          title: "Daily shop checked",
          status: "unread",
          updated_ts: nowSec - 60,
        },
      ],
    };

    installMockFetch({
      getDashboard: () =>
        createBaseDashboard({
          bot_control: { paused: true, captcha_blocked: true },
          notifications: notifState,
        }),
      onCommand: (body) => {
        if (body.command === "notifications_ack_all") {
          notifState = {
            unread_count: 0,
            active_count: 0,
            items: notifState.items.map((item) => ({ ...item, status: "read" })),
          };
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
      const helpModal = container.querySelector("#notif-help-modal") as HTMLElement;
      expect(helpModal.hidden).toBe(false);
      expect(container.querySelector("#notif-help-id")?.textContent).toBe("NTF-0204");
      expect(container.querySelector("#btn-captcha-resume")).not.toBeNull();
    });

    const bell = container.querySelector("#btn-notifications") as HTMLButtonElement;
    expect(bell.classList.contains("has-unread")).toBe(true);
    expect(bell.classList.contains("sev-error")).toBe(true);
    expect(bell.getAttribute("aria-label")).toContain("7 unread, 2 errors");
    expect(bell.getAttribute("title")).toContain("7 unread, 2 errors");
    expect(container.querySelector("#notif-unread-badge")?.textContent).toBe("7");

    fireEvent.click(container.querySelector("#btn-notif-help-all")!);
    await waitFor(() => {
      expect((container.querySelector("#notif-center-modal") as HTMLElement).hidden).toBe(false);
    });

    const rows = Array.from(container.querySelectorAll(".notif-item-row"));
    expect(rows.length).toBe(7);
    expect(rows[0].getAttribute("data-notification-id")).toBe("204");
    expect(rows[0].textContent).toContain("NEEDS YOUR ACTION");
    expect(rows[1].getAttribute("data-notification-id")).toBe("207");
    expect(rows[2].getAttribute("data-notification-id")).toBe("206");
    expect(rows[3].getAttribute("data-notification-id")).toBe("205");

    fireEvent.click(container.querySelector("#btn-notif-mark-all")!);
    await waitFor(() => {
      expect((container.querySelector("#notif-unread-badge") as HTMLElement).hidden).toBe(true);
      expect(bell.classList.contains("has-unread")).toBe(false);
      expect(bell.classList.contains("sev-error")).toBe(false);
      expect(bell.classList.contains("sev-warning")).toBe(false);
      expect(bell.classList.contains("sev-info")).toBe(false);
      expect(bell.getAttribute("aria-label")).toBe("Open system notifications");
      expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
    });
  });

  it("(vi) opens HelpAlertModal for another category carrying requires_action: true and closes automatically when status clears", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    let notifState: {
      unread_count: number;
      active_count: number;
      items: Array<{ id: number; [key: string]: any }>;
    } = {
      unread_count: 1,
      active_count: 1,
      items: [
        {
          id: 301,
          notification_code: "NTF-0301",
          severity: "warning",
          category: "custom_operator_check",
          requires_action: true,
          title: "Manual field conflict decision needed",
          message: "Planet [02:380:12] has 300/300 fields.",
          help_prompt: "Choose a building to demolish in Operations.",
          status: "unread",
          occurrence_count: 1,
          updated_ts: nowSec - 5,
        },
      ],
    };

    installMockFetch({
      getDashboard: () => createBaseDashboard({ notifications: notifState }),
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
      const helpModal = container.querySelector("#notif-help-modal") as HTMLElement;
      expect(helpModal.hidden).toBe(false);
      expect(container.querySelector("#notif-help-id")?.textContent).toBe("NTF-0301");
      expect(container.querySelector("#btn-notif-help-ack")).not.toBeNull();
    });

    // Next poll drops requires_action (or marks read) -> open popup auto-closes
    notifState = {
      unread_count: 1,
      active_count: 1,
      items: [{ ...notifState.items[0], status: "read", requires_action: false }],
    };
    await act(async () => {
      await actionsRef!.loadDashboard({ refresh: false, force: true });
    });

    await waitFor(() => {
      expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
    });
  });

  it("assigns sev-info cleanly on info-only unread notifications without triggering modal", async () => {
    const notifState = {
      unread_count: 2,
      active_count: 2,
      items: [
        {
          id: 401,
          notification_code: "NTF-0401",
          severity: "info",
          category: "inventory_inspect",
          title: "Inventory inspected",
          status: "unread",
          updated_ts: Math.floor(Date.now() / 1000) - 3,
        },
        {
          id: 400,
          notification_code: "NTF-0400",
          severity: "info",
          category: "missions_inspect",
          title: "Missions inspected",
          status: "unread",
          updated_ts: Math.floor(Date.now() / 1000) - 9,
        },
      ],
    };

    installMockFetch({
      getDashboard: () => createBaseDashboard({ notifications: notifState }),
    });

    const { container } = render(
      <ConsoleProvider>
        <AppHeader />
        <HelpAlertModal />
      </ConsoleProvider>
    );

    await waitFor(() => {
      const bell = container.querySelector("#btn-notifications") as HTMLButtonElement;
      expect(bell.classList.contains("has-unread")).toBe(true);
      expect(bell.classList.contains("sev-info")).toBe(true);
      expect(bell.classList.contains("sev-warning")).toBe(false);
      expect(bell.classList.contains("sev-error")).toBe(false);
      expect(bell.getAttribute("aria-label")).toContain("2 unread");
    });
    expect((container.querySelector("#notif-help-modal") as HTMLElement).hidden).toBe(true);
  });

  it("(ii) shows non-blocking resuming popup with disabled button until first executed action and renders latest_gate ledger", async () => {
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
          help_prompt: "Solve manually in the game browser, then click Solved.",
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
