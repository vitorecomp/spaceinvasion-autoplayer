import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppHeader } from "../../components/layout/AppHeader";
import { AppSidebar } from "../../components/layout/AppSidebar";
import { FeedbackBanner } from "../../components/layout/FeedbackBanner";
import { ConsoleProvider, useConsoleActions, useDashboard } from "../../store";
import { ConfigView } from "./ConfigView";
import {
  createBaseDashboard,
  installMockFetch,
  jsonResponse,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";

const TestSyncTrigger: React.FC = () => {
  const { loadDashboard, showFeedback } = useConsoleActions();
  return (
    <button
      type="button"
      data-testid="test-sync-trigger"
      onClick={() => {
        void loadDashboard({ refresh: true, preserveConfig: true, force: true }).then((ok) => {
          if (ok) showFeedback("Synced with live Chrome session.", "ok");
        });
      }}
    >
      Trigger Sync
    </button>
  );
};

describe("ConfigView dirty guards, mid-save poll protection, rate-limit resilience, and hot-reload", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("exposes ['priority', 'ai_planner'] options, preserves dirty edits across sync, and persists saved config", async () => {
    let serverDash = createBaseDashboard();

    const { postedCommands } = installMockFetch({
      getDashboard: () => serverDash,
      onCommand: (body) => {
        if (body.command === "update_config") {
          const nextCfg = { ...serverDash.config, ...(body.config || {}) };
          serverDash = createBaseDashboard({
            planner_mode: String(nextCfg.planner_mode || "priority"),
            config: nextCfg,
          });
          return { ok: true, config: nextCfg };
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppSidebar />
        <AppHeader />
        <FeedbackBanner />
        <TestSyncTrigger />
        <ConfigView />
      </ConsoleProvider>
    );

    // Sidebar autopilot renders only the Pause/Unpause button (no RUN/BATCH status, Sync, or Run 1 Tick)
    expect(container.querySelector("#btn-pause-toggle")?.textContent).toBe("Pause");
    expect(container.querySelector("#loop-run-badge")).toBeNull();
    expect(container.querySelector("#val-budget")).toBeNull();
    expect(container.querySelector("#btn-sync")).toBeNull();
    expect(container.querySelector("#btn-tick-now")).toBeNull();

    await waitFor(() => {
      expect(container.querySelector("#cfg-planner_mode")).not.toBeNull();
      expect((container.querySelector("#cfg-playstyle") as HTMLSelectElement).value).toBe("fleeter");
    });

    const modeSel = container.querySelector("#cfg-planner_mode") as HTMLSelectElement;
    const modeOpts = Array.from(modeSel.options).map((o) => o.value);
    expect(modeOpts).toEqual(["priority", "ai_planner"]);

    // Edit planner_mode, playstyle, and merchant_mode -> background Sync must NOT overwrite dirty inputs
    fireEvent.change(modeSel, { target: { value: "ai_planner" } });
    const playSel = container.querySelector("#cfg-playstyle") as HTMLSelectElement;
    fireEvent.change(playSel, { target: { value: "miner" } });
    const merchantBox = container.querySelector("#cfg-merchant_mode") as HTMLInputElement;
    fireEvent.click(merchantBox);

    fireEvent.click(container.querySelector('[data-testid="test-sync-trigger"]')!);
    await waitFor(() => {
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Synced");
    });
    expect(modeSel.value).toBe("ai_planner");
    expect(playSel.value).toBe("miner");
    expect(merchantBox.checked).toBe(true);

    // Save config -> dispatches update_config and updates mode badge
    fireEvent.click(container.querySelector("#btn-save-config")!);
    await waitFor(() => {
      expect(
        postedCommands.some(
          (c) =>
            c.command === "update_config" &&
            c.config?.planner_mode === "ai_planner" &&
            c.config?.playstyle === "miner" &&
            c.config?.merchant_mode === true
        )
      ).toBe(true);
    });
    expect(modeSel.value).toBe("ai_planner");
  });

  it("guards in-flight config save against concurrent dashboard polls even when configDirty=false and preserves DOM on save error", async () => {
    const serverDash = createBaseDashboard();
    let resolveSave: ((r: Response) => void) | null = null;
    let actionsRef: ReturnType<typeof useConsoleActions> | null = null;
    let dashRef: ReturnType<typeof useDashboard> = null;

    const Driver: React.FC = () => {
      actionsRef = useConsoleActions();
      dashRef = useDashboard();
      return null;
    };

    installMockFetch({
      getDashboard: () => serverDash,
      onCommand: (body) => {
        if (body.command === "update_config") {
          return new Promise<Response>((resolve) => {
            resolveSave = resolve;
          });
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <Driver />
        <FeedbackBanner />
        <ConfigView />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(dashRef).not.toBeNull();
    });

    const modeSel = container.querySelector("#cfg-planner_mode") as HTMLSelectElement;
    fireEvent.change(modeSel, { target: { value: "ai_planner" } });

    // Clear configDirty artificially to exercise the configSaving > 0 mid-save poll guard
    actionsRef!.setConfigDirty(false);
    fireEvent.click(container.querySelector("#btn-save-config")!);

    await waitFor(() => {
      expect(resolveSave).not.toBeNull();
    });

    // Concurrent poll returns server 'priority' while save is still in-flight
    await actionsRef!.loadDashboard({ refresh: false, preserveConfig: true, force: true });
    expect(modeSel.value).toBe("ai_planner");

    // Save fails -> error banner shown and user's selection remains intact
    resolveSave!(jsonResponse({ ok: false, error: "transient save error" }, 500));

    await waitFor(() => {
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Failed saving config");
    });
    expect(modeSel.value).toBe("ai_planner");
  });

  it("shows amber .is-warn banner on HTTP 429 rate-limit while keeping Chrome status ONLINE", async () => {
    const dash = createBaseDashboard({
      health: {
        ok: true,
        in_game: true,
        debug_port_open: true,
        debug_port: 9222,
        rate_limited: true,
        retry_after: 42,
      },
    });

    installMockFetch({
      getDashboard: () => dash,
      onCommand: (body) => {
        if (body.command === "scan_galaxy") {
          return jsonResponse(
            {
              ok: false,
              rate_limited: true,
              retry_after: 42,
              error: "Rate-limit cooldown active; retry after 42s",
            },
            429
          );
        }
        return undefined;
      },
    });

    let actionsRef: ReturnType<typeof useConsoleActions> | null = null;
    let dashRef: ReturnType<typeof useDashboard> = null;
    const Driver: React.FC = () => {
      actionsRef = useConsoleActions();
      dashRef = useDashboard();
      return null;
    };

    const { container } = render(
      <ConsoleProvider>
        <Driver />
        <AppSidebar />
        <FeedbackBanner />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(dashRef).not.toBeNull();
    });

    try {
      await actionsRef!.apiCommand({ command: "scan_galaxy", dry_run: false });
    } catch (err: any) {
      actionsRef!.showFeedback(err.message, "warn");
    }

    await waitFor(() => {
      const banner = container.querySelector("#feedback-banner") as HTMLElement;
      expect(banner.hidden).toBe(false);
      expect(banner.className).toContain("is-warn");
    });
    expect(container.querySelector("#chrome-status-text")?.textContent?.toUpperCase()).toContain("ONLINE");
  });

  it("detects server_boot_id change on /ui-version and displays restart hot-reload banner", async () => {
    vi.useFakeTimers();
    const dash = createBaseDashboard();
    let bootCalls = 0;

    installMockFetch({
      getDashboard: () => dash,
      onUiVersion: () => {
        bootCalls += 1;
        return {
          ok: true,
          code_version: "v1",
          css_version: "css1",
          server_boot_id: bootCalls === 1 ? "boot-old" : "boot-new",
        };
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <FeedbackBanner />
      </ConsoleProvider>
    );

    // First initial poll records boot-old; advancing timer triggers next /ui-version returning boot-new
    await vi.advanceTimersByTimeAsync(100);
    expect(bootCalls).toBeGreaterThanOrEqual(1);

    await vi.advanceTimersByTimeAsync(6000);
    expect(bootCalls).toBeGreaterThanOrEqual(2);
    expect(container.querySelector("#feedback-banner")?.textContent?.toLowerCase()).toContain("restarted");
  });

  it("displays PostgreSQL heading, section jump pills, and filters settings via #cfg-search-input (C12)", async () => {
    const dash = createBaseDashboard();
    installMockFetch({ getDashboard: () => dash });

    const { container } = render(
      <ConsoleProvider>
        <ConfigView />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(container.querySelector("#cfg-search-input")).not.toBeNull();
    });

    const heading = container.querySelector("#view-config h2")?.textContent || "";
    expect(heading).toContain("PostgreSQL");
    expect(heading).not.toContain("SQLite");

    const jumpButtons = Array.from(container.querySelectorAll("[data-cfg-jump]"));
    expect(jumpButtons.length).toBeGreaterThanOrEqual(4);
    expect(jumpButtons.some((b) => b.getAttribute("data-cfg-jump") === "cfg-grp-univ-research")).toBe(true);

    const allItemsBefore = container.querySelectorAll("#view-config .config-item").length;
    expect(allItemsBefore).toBeGreaterThan(10);

    const searchInput = container.querySelector("#cfg-search-input") as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: "blast_furnace" } });

    await waitFor(() => {
      const countText = (container.querySelector("#cfg-filter-count")?.textContent || "").toLowerCase();
      expect(countText).toContain("match");
    });

    const filteredItems = container.querySelectorAll("#view-config .config-item").length;
    expect(filteredItems).toBeGreaterThan(0);
    expect(filteredItems).toBeLessThan(allItemsBefore);

    // Clear filter restores full list
    fireEvent.change(searchInput, { target: { value: "" } });
    await waitFor(() => {
      expect(container.querySelectorAll("#view-config .config-item").length).toBe(allItemsBefore);
    });
  });

  it("applies autonomy profile presets and renders login gate alert in AppHeader", async () => {
    let serverDash = createBaseDashboard({
      bot_control: {
        paused: true,
        captcha_blocked: false,
        login_blocked: true,
        login_message: "Log in / join universe RETRO in the browser, then Resume.",
      },
      novnc_url: "http://127.0.0.1:7900/vnc.html",
    });

    const { postedCommands } = installMockFetch({
      getDashboard: () => serverDash,
      onCommand: (body) => {
        if (body.command === "apply_profile") {
          const prof = String(body.profile || "safe");
          const nextCfg = {
            ...serverDash.config,
            autonomy_profile: prof,
            planner_mode: prof === "autonomous" ? "ai_planner" : "priority",
            allow_raids: prof === "autonomous",
          };
          serverDash = createBaseDashboard({
            planner_mode: String(nextCfg.planner_mode),
            config: nextCfg,
          });
          return { ok: true, command: "apply_profile", profile: prof, config: nextCfg };
        }
        if (body.command === "bot_control" && body.paused === false) {
          serverDash = createBaseDashboard({
            ...serverDash,
            bot_control: { paused: false, captcha_blocked: false },
          });
          return { ok: true, command: "bot_control", bot_control: serverDash.bot_control };
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppHeader />
        <FeedbackBanner />
        <ConfigView />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(container.querySelector("#btn-profile-autonomous")).not.toBeNull();
    });

    // Login gate banner visible until Resume is clicked
    const banner = container.querySelector("#captcha-gate-banner") as HTMLElement;
    expect(banner.hidden).toBe(false);
    expect(banner.textContent).toContain("Log in / join universe RETRO in the browser, then Resume.");
    expect(container.querySelector("#hud-alert-beacon")).toBeNull();

    fireEvent.click(container.querySelector("#btn-captcha-resume")!);
    await waitFor(() => {
      expect(
        postedCommands.some(
          (c) => c.command === "bot_control" && c.paused === false && c.captcha_solved === undefined
        )
      ).toBe(true);
    });

    // Apply Autonomous profile via button
    fireEvent.click(container.querySelector("#btn-profile-autonomous")!);
    await waitFor(() => {
      expect(
        postedCommands.some((c) => c.command === "apply_profile" && c.profile === "autonomous")
      ).toBe(true);
      expect(container.querySelector("#badge-autonomy-profile")?.textContent?.trim()).toBe("AUTONOMOUS");
    });
  });

  it("shows operator alert configured/not configured status and sends operator_alert_test on click", async () => {
    let serverDash = createBaseDashboard({
      operator_alerts: { configured: false, format: "json", last_sent_ts: null, last_error: null },
    });

    const { postedCommands } = installMockFetch({
      getDashboard: () => serverDash,
      onCommand: (body) => {
        if (body.command === "operator_alert_test") {
          const cfgd = Boolean(serverDash.operator_alerts?.configured);
          if (!cfgd) {
            return {
              ok: true,
              command: "operator_alert_test",
              configured: false,
              sent: false,
              error: null,
              message: "Operator alert webhook is not configured.",
            };
          }
          serverDash = createBaseDashboard({
            operator_alerts: { configured: true, format: "ntfy", last_sent_ts: 1700000100, last_error: null },
          });
          return {
            ok: true,
            command: "operator_alert_test",
            configured: true,
            format: "ntfy",
            sent: true,
            error: null,
            message: "Test alert sent via ntfy webhook.",
          };
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppSidebar />
        <AppHeader />
        <FeedbackBanner />
        <TestSyncTrigger />
        <ConfigView />
      </ConsoleProvider>
    );

    // Sidebar autopilot renders only the Pause/Unpause button (no RUN/BATCH status, Sync, or Run 1 Tick)
    expect(container.querySelector("#btn-pause-toggle")?.textContent).toBe("Pause");
    expect(container.querySelector("#loop-run-badge")).toBeNull();
    expect(container.querySelector("#val-budget")).toBeNull();
    expect(container.querySelector("#btn-sync")).toBeNull();
    expect(container.querySelector("#btn-tick-now")).toBeNull();

    await waitFor(() => {
      expect(container.querySelector("#cfg-operator-alerts-status")?.textContent).toContain("not configured");
      expect(container.querySelector("#badge-operator-alerts")?.textContent?.trim()).toBe("NOT CONFIGURED");
    });

    const testBtn = container.querySelector("#btn-test-operator-alert") as HTMLButtonElement;
    expect(testBtn.textContent?.trim()).toBe("Send test alert");
    fireEvent.click(testBtn);

    await waitFor(() => {
      expect(postedCommands.some((c) => c.command === "operator_alert_test")).toBe(true);
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("not configured");
    });

    serverDash = createBaseDashboard({
      operator_alerts: { configured: true, format: "ntfy", last_sent_ts: null, last_error: null },
    });
    fireEvent.click(container.querySelector('[data-testid="test-sync-trigger"]')!);
    await waitFor(() => {
      expect(container.querySelector("#cfg-operator-alerts-status")?.textContent).toContain("configured (ntfy");
      expect(container.querySelector("#badge-operator-alerts")?.textContent?.trim()).toBe("CONFIGURED");
    });

    fireEvent.click(container.querySelector("#btn-test-operator-alert")!);
    await waitFor(() => {
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Test alert sent via ntfy webhook");
    });
  });

  it("toggles operator_alerts_enabled via one-click kill-switch button and disables test alert button", async () => {
    let serverDash = createBaseDashboard({
      operator_alerts: {
        configured: true,
        enabled: true,
        active: true,
        format: "ntfy",
        last_sent_ts: null,
        last_error: null,
      },
    });

    const { postedCommands } = installMockFetch({
      getDashboard: () => serverDash,
      onCommand: (body) => {
        if (body.command === "update_config") {
          const nextCfg = { ...serverDash.config, ...(body.config || {}) };
          const enabled = nextCfg.operator_alerts_enabled !== false;
          const prevAlerts = serverDash.operator_alerts ?? {
            configured: true,
            format: "ntfy",
            last_sent_ts: null,
            last_error: null,
          };
          serverDash = createBaseDashboard({
            config: nextCfg,
            operator_alerts: {
              ...prevAlerts,
              enabled,
              active: Boolean(prevAlerts.configured) && enabled,
            },
          });
          return { ok: true, command: "update_config", config: nextCfg };
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <AppSidebar />
        <AppHeader />
        <FeedbackBanner />
        <TestSyncTrigger />
        <ConfigView />
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(container.querySelector("#btn-toggle-operator-alerts")?.textContent?.trim()).toBe(
        "Stop webhook alerts"
      );
      expect(container.querySelector("#badge-operator-alerts")?.textContent?.trim()).toBe("CONFIGURED");
    });
    expect((container.querySelector("#btn-test-operator-alert") as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(container.querySelector("#btn-toggle-operator-alerts")!);
    await waitFor(() => {
      expect(
        postedCommands.some(
          (c) =>
            c.command === "update_config" &&
            (c.config as Record<string, unknown> | undefined)?.operator_alerts_enabled === false
        )
      ).toBe(true);
      expect(container.querySelector("#badge-operator-alerts")?.textContent?.trim()).toBe("DISABLED");
      expect(container.querySelector("#cfg-operator-alerts-status")?.textContent).toContain("disabled in config");
      expect(container.querySelector("#btn-toggle-operator-alerts")?.textContent?.trim()).toBe(
        "Enable webhook alerts"
      );
    });
    expect((container.querySelector("#btn-test-operator-alert") as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(container.querySelector("#btn-toggle-operator-alerts")!);
    await waitFor(() => {
      expect(
        postedCommands.some(
          (c) =>
            c.command === "update_config" &&
            (c.config as Record<string, unknown> | undefined)?.operator_alerts_enabled === true
        )
      ).toBe(true);
      expect(container.querySelector("#badge-operator-alerts")?.textContent?.trim()).toBe("CONFIGURED");
    });
  });
});
