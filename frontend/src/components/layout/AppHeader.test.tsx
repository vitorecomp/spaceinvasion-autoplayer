import React, { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { ConsoleProvider, useConsoleActions } from "../../store";
import { DashboardPayload } from "../../types/api";
import { AppHeader } from "./AppHeader";
import { FeedbackBanner } from "./FeedbackBanner";

const MOCK_DASHBOARD: DashboardPayload = {
  ok: true,
  planner_mode: "priority",
  state: {
    universe_id: 31,
    active_planet_id: 101,
    timestamp: 1_700_000_000,
    planets: [
      {
        planet_id: 101,
        name: "Home",
        coords: "02:100:05",
        temperature: 20,
        fields_used: 40,
        fields_max: 250,
      },
    ],
  },
  config: {
    allow_galaxy_scan: true,
    full_boost_enabled: false,
    full_events_mode: false,
  },
  bot_control: {
    paused: false,
    captcha_blocked: false,
    login_blocked: false,
  },
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("AppHeader Full Boost toggle (#btn-hud-full-boost)", () => {
  it("renders immediately left of #btn-hud-scan-toggle and toggles full_boost_enabled via update_config", async () => {
    let liveBoost = false;
    const cmds: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/command")) {
        const body = JSON.parse(String(init?.body || "{}"));
        cmds.push(body);
        if (body.command === "update_config" && typeof body.config?.full_boost_enabled === "boolean") {
          liveBoost = body.config.full_boost_enabled;
        }
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({ ok: true, config: { full_boost_enabled: liveBoost } }),
        } as Response;
      }
      if (url.includes("/dashboard")) {
        return {
          ok: true,
          status: 200,
          text: async () =>
            JSON.stringify({
              ...MOCK_DASHBOARD,
              config: { ...(MOCK_DASHBOARD.config || {}), full_boost_enabled: liveBoost },
            }),
        } as Response;
      }
      return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) } as Response;
    });
    vi.stubGlobal("fetch", fetchMock);

    const Seed: React.FC<{ children: React.ReactNode }> = ({ children }) => {
      const Inner: React.FC = () => {
        const { setDashboard, setActivePage } = useConsoleActions();
        useEffect(() => {
          setDashboard({
            ...MOCK_DASHBOARD,
            config: { ...(MOCK_DASHBOARD.config || {}), full_boost_enabled: false },
          });
          setActivePage("dashboard");
        }, [setDashboard, setActivePage]);
        return <>{children}</>;
      };
      return (
        <ConsoleProvider disableInitialFetch>
          <Inner />
        </ConsoleProvider>
      );
    };

    const { container } = render(
      <Seed>
        <AppHeader />
        <FeedbackBanner />
      </Seed>
    );

    await waitFor(() => {
      const btn = container.querySelector("#btn-hud-full-boost") as HTMLButtonElement | null;
      const scanBtn = container.querySelector("#btn-hud-scan-toggle") as HTMLButtonElement | null;
      expect(btn).not.toBeNull();
      expect(scanBtn).not.toBeNull();
      expect(btn?.nextElementSibling).toBe(scanBtn);
      expect(btn?.textContent).toBe("FULL BOOST");
      expect(btn?.getAttribute("aria-pressed")).toBe("false");
      expect(btn?.classList.contains("is-active")).toBe(false);
      expect(btn?.title).toContain("CAPTCHA");
    });

    // 1. Enable Full Boost
    fireEvent.click(container.querySelector("#btn-hud-full-boost")!);
    await waitFor(() => {
      const btn = container.querySelector("#btn-hud-full-boost") as HTMLButtonElement | null;
      expect(btn?.textContent).toBe("FULL BOOST: ON");
      expect(btn?.getAttribute("aria-pressed")).toBe("true");
      expect(btn?.classList.contains("is-active")).toBe(true);
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Full Boost ENABLED");
    });
    expect(cmds[0]).toEqual({
      command: "update_config",
      config: { full_boost_enabled: true },
    });

    // 2. Disable Full Boost
    fireEvent.click(container.querySelector("#btn-hud-full-boost")!);
    await waitFor(() => {
      const btn = container.querySelector("#btn-hud-full-boost") as HTMLButtonElement | null;
      expect(btn?.textContent).toBe("FULL BOOST");
      expect(btn?.getAttribute("aria-pressed")).toBe("false");
      expect(btn?.classList.contains("is-active")).toBe(false);
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Full Boost disabled");
    });
    expect(cmds[1]).toEqual({
      command: "update_config",
      config: { full_boost_enabled: false },
    });
  });

  it("renders disabled placeholder before dashboard loads", () => {
    const { container } = render(
      <ConsoleProvider disableInitialFetch>
        <AppHeader />
      </ConsoleProvider>
    );
    const btn = container.querySelector("#btn-hud-full-boost") as HTMLButtonElement | null;
    expect(btn).not.toBeNull();
    expect(btn?.textContent).toBe("FULL BOOST: --");
    expect(btn?.disabled).toBe(true);
    expect(btn?.getAttribute("aria-pressed")).toBe("false");
    expect(btn?.classList.contains("is-active")).toBe(false);
  });
});

describe("AppHeader Full Events toggle (#btn-hud-full-events)", () => {
  it("renders immediately left of #btn-hud-full-boost and toggles full_events_mode via update_config", async () => {
    let liveEvents = false;
    const cmds: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/command")) {
        const body = JSON.parse(String(init?.body || "{}"));
        cmds.push(body);
        if (body.command === "update_config" && typeof body.config?.full_events_mode === "boolean") {
          liveEvents = body.config.full_events_mode;
        }
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({ ok: true, config: { full_events_mode: liveEvents } }),
        } as Response;
      }
      if (url.includes("/dashboard")) {
        return {
          ok: true,
          status: 200,
          text: async () =>
            JSON.stringify({
              ...MOCK_DASHBOARD,
              config: { ...(MOCK_DASHBOARD.config || {}), full_events_mode: liveEvents },
            }),
        } as Response;
      }
      return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) } as Response;
    });
    vi.stubGlobal("fetch", fetchMock);

    const Seed: React.FC<{ children: React.ReactNode }> = ({ children }) => {
      const Inner: React.FC = () => {
        const { setDashboard, setActivePage } = useConsoleActions();
        useEffect(() => {
          setDashboard({
            ...MOCK_DASHBOARD,
            config: { ...(MOCK_DASHBOARD.config || {}), full_events_mode: false },
          });
          setActivePage("dashboard");
        }, [setDashboard, setActivePage]);
        return <>{children}</>;
      };
      return (
        <ConsoleProvider disableInitialFetch>
          <Inner />
        </ConsoleProvider>
      );
    };

    const { container } = render(
      <Seed>
        <AppHeader />
        <FeedbackBanner />
      </Seed>
    );

    await waitFor(() => {
      const evBtn = container.querySelector("#btn-hud-full-events") as HTMLButtonElement | null;
      const boostBtn = container.querySelector("#btn-hud-full-boost") as HTMLButtonElement | null;
      expect(evBtn).not.toBeNull();
      expect(boostBtn).not.toBeNull();
      expect(evBtn?.nextElementSibling).toBe(boostBtn);
      expect(evBtn?.textContent).toBe("FULL EVENTS");
      expect(evBtn?.getAttribute("aria-pressed")).toBe("false");
      expect(evBtn?.classList.contains("is-active")).toBe(false);
      expect(evBtn?.title).toContain("Christmas");
      expect(evBtn?.title).toContain("P0 escapes");
    });

    // 1. Enable Full Events
    fireEvent.click(container.querySelector("#btn-hud-full-events")!);
    await waitFor(() => {
      const evBtn = container.querySelector("#btn-hud-full-events") as HTMLButtonElement | null;
      expect(evBtn?.textContent).toBe("FULL EVENTS: ON");
      expect(evBtn?.getAttribute("aria-pressed")).toBe("true");
      expect(evBtn?.classList.contains("is-active")).toBe(true);
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Full Events ENABLED");
    });
    expect(cmds[0]).toEqual({
      command: "update_config",
      config: { full_events_mode: true },
    });

    // 2. Disable Full Events
    fireEvent.click(container.querySelector("#btn-hud-full-events")!);
    await waitFor(() => {
      const evBtn = container.querySelector("#btn-hud-full-events") as HTMLButtonElement | null;
      expect(evBtn?.textContent).toBe("FULL EVENTS");
      expect(evBtn?.getAttribute("aria-pressed")).toBe("false");
      expect(evBtn?.classList.contains("is-active")).toBe(false);
      expect(container.querySelector("#feedback-banner")?.textContent).toContain("Full Events disabled");
    });
    expect(cmds[1]).toEqual({
      command: "update_config",
      config: { full_events_mode: false },
    });
  });

  it("renders disabled placeholder before dashboard loads", () => {
    const { container } = render(
      <ConsoleProvider disableInitialFetch>
        <AppHeader />
      </ConsoleProvider>
    );
    const evBtn = container.querySelector("#btn-hud-full-events") as HTMLButtonElement | null;
    expect(evBtn).not.toBeNull();
    expect(evBtn?.textContent).toBe("FULL EVENTS: --");
    expect(evBtn?.disabled).toBe(true);
    expect(evBtn?.getAttribute("aria-pressed")).toBe("false");
    expect(evBtn?.classList.contains("is-active")).toBe(false);
  });
});
