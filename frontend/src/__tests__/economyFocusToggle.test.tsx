import React, { useEffect } from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConsoleProvider, useConsoleActions } from "../store";
import { ScannerHud } from "../components/layout/ScannerHud";
import { FeedbackBanner } from "../components/layout/FeedbackBanner";
import { DashboardPayload } from "../types/api";

const BASE_DASHBOARD: DashboardPayload = {
  ok: true,
  planner_mode: "ai_planner",
  health: {
    ok: true,
    in_game: true,
    debug_port_open: true,
    debug_port: 9222,
  },
  config: {
    planner_mode: "ai_planner",
    playstyle: "fleeter",
    allow_galaxy_scan: true,
    allow_multi_planet: true,
    payback_window_days: 14,
    starbase_sink_enabled: true,
    economy_focus: "starbases",
    economy_focus_growth_payback_days: 30,
    economy_focus_loan_starvation_hours: 168,
  },
  state: {
    universe_id: 31,
    user_id: 103603,
    nickname: "cmdr",
    active_planet_id: 101,
    planets: [
      {
        planet_id: 101,
        name: "Hub",
        coords: "02:380:01",
        planet_type: "normal",
        temperature: 25,
        fields_used: 30,
        fields_max: 320,
        resources: { pig_iron: 50000, metal: 25000, kryptonite: 15000, spice: 8000 },
        storage: { pig_iron: 500000, metal: 500000, kryptonite: 500000, spice: 500000 },
        energy: { produced: 600, used: 300, net: 300 },
        buildings: { b1: 10, b2: 8, b9: 13 },
        ships: { s16: 97 },
      },
    ],
    researches: { r1: 4, r2: 6, r15: 2 },
    active_queues: [],
  },
  plan: [],
};

function Harness({ dash = BASE_DASHBOARD }: { dash?: DashboardPayload }) {
  const Seeder = () => {
    const { setDashboard } = useConsoleActions();
    useEffect(() => {
      setDashboard(dash);
    }, [setDashboard]);
    return null;
  };
  return (
    <ConsoleProvider disableInitialFetch>
      <Seeder />
      <ScannerHud />
      <FeedbackBanner />
    </ConsoleProvider>
  );
}

describe("EconomyFocusToggle in ScannerHud", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanup();
  });

  it("mounts between #gann-meta-line and #btn-gann-recalc with btn btn-secondary btn-sm and confirms with both forecasts", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const { container } = render(<Harness />);

    const inlineActions = container.querySelector("#gann-calc-hud .inline-actions") as HTMLElement;
    expect(inlineActions).toBeTruthy();
    const childIds = Array.from(inlineActions.children).map((el) => el.id);
    expect(childIds).toEqual(["gann-meta-line", "hud-economy-focus-toggle", "btn-gann-recalc"]);

    const btnStarbases = container.querySelector("#btn-focus-starbases") as HTMLButtonElement;
    const btnGrowth = container.querySelector("#btn-focus-growth") as HTMLButtonElement;
    const btnRank = container.querySelector("#btn-focus-rank") as HTMLButtonElement;
    expect(btnStarbases.className).toContain("btn btn-secondary btn-sm");
    expect(btnGrowth.className).toContain("btn btn-secondary btn-sm");
    expect(btnRank.className).toContain("btn btn-secondary btn-sm");
    expect(btnStarbases.getAttribute("aria-pressed")).toBe("true");
    expect(btnGrowth.getAttribute("aria-pressed")).toBe("false");
    expect(btnRank.getAttribute("aria-pressed")).toBe("false");

    // Clicking already-active option does not open confirmation dialog.
    fireEvent.click(btnStarbases);
    expect(container.querySelector("#economy-focus-confirm-modal")).toBeNull();

    // Clicking inactive Growth opens dialog with BOTH Pessimistic and Clean Endogenous lines + renewal dates.
    fireEvent.click(btnGrowth);
    const modal = container.querySelector("#economy-focus-confirm-modal") as HTMLElement;
    expect(modal).toBeTruthy();
    expect(modal.textContent).toContain("Pessimistic");
    expect(modal.textContent).toContain("1,053 owned SB");
    expect(modal.textContent).toContain("2027-08-13");
    expect(modal.textContent).toContain("Clean Endogenous");
    expect(modal.textContent).toContain("1,570 owned SB");
    expect(modal.textContent).toContain("2027-05-07");
    expect(modal.textContent).toContain("168h");
    expect(modal.textContent).toContain("Forecast of 29 Nov 2026");
    expect(modal.textContent).toContain("1.56M / 1,562,134 pts");
    expect(modal.textContent).not.toContain("2.27M");

    // Cancel closes dialog without sending any command.
    fireEvent.click(container.querySelector("#btn-economy-focus-cancel") as HTMLButtonElement);
    expect(container.querySelector("#economy-focus-confirm-modal")).toBeNull();
    expect(fetchSpy).not.toHaveBeenCalled();

    // Clicking Rank opens dialog showing Points, SB/yr cost, and Speed-Up renewal expiry dates.
    fireEvent.click(btnRank);
    const rankModal = container.querySelector("#economy-focus-confirm-modal") as HTMLElement;
    expect(rankModal).toBeTruthy();
    expect(rankModal.textContent).toContain("21.25M pts");
    expect(rankModal.textContent).toContain("289 owned SB");
    expect(rankModal.textContent).toContain("-3,352 SB/yr vs Starbases");
    expect(rankModal.textContent).toContain("-5,406 SB/yr vs Starbases");
    expect(rankModal.textContent).toContain("2027-03-27");
    expect(rankModal.textContent).toContain("2027-03-15");
    expect(rankModal.textContent).toContain("Forecast of 29 Nov 2026");
    expect(rankModal.textContent).toContain("1.56M / 1,562,134 pts");
    expect(rankModal.textContent).not.toContain("2.27M");
    fireEvent.click(container.querySelector("#btn-economy-focus-cancel") as HTMLButtonElement);
    expect(container.querySelector("#economy-focus-confirm-modal")).toBeNull();
  });

  it("confirms switching to Growth by posting update_config with economy_focus='growth' only", async () => {
    const sentCommands: any[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      const urlStr = String(url);
      if (urlStr.includes("/command")) {
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        sentCommands.push(body);
        return new Response(
          JSON.stringify({
            ok: true,
            command: "update_config",
            config: { ...BASE_DASHBOARD.config, ...(body.config || {}) },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(
        JSON.stringify({
          ...BASE_DASHBOARD,
          config: { ...BASE_DASHBOARD.config, economy_focus: "growth" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    const { container } = render(<Harness />);
    fireEvent.click(container.querySelector("#btn-focus-growth") as HTMLButtonElement);
    fireEvent.click(container.querySelector("#btn-economy-focus-confirm") as HTMLButtonElement);

    await waitFor(() => {
      expect(sentCommands.length).toBeGreaterThanOrEqual(1);
    });
    expect(sentCommands[0]).toEqual({
      command: "update_config",
      config: { economy_focus: "growth" },
    });
    await waitFor(() => {
      expect(container.querySelector("#economy-focus-confirm-modal")).toBeNull();
      expect(
        (container.querySelector("#btn-focus-growth") as HTMLButtonElement).getAttribute("aria-pressed")
      ).toBe("true");
    });
  });

  it("confirms switching to Rank by posting update_config with economy_focus='rank' only", async () => {
    const sentCommands: any[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      const urlStr = String(url);
      if (urlStr.includes("/command")) {
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        sentCommands.push(body);
        return new Response(
          JSON.stringify({
            ok: true,
            command: "update_config",
            config: { ...BASE_DASHBOARD.config, ...(body.config || {}) },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(
        JSON.stringify({
          ...BASE_DASHBOARD,
          config: { ...BASE_DASHBOARD.config, economy_focus: "rank" },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    const { container } = render(<Harness />);
    fireEvent.click(container.querySelector("#btn-focus-rank") as HTMLButtonElement);
    fireEvent.click(container.querySelector("#btn-economy-focus-confirm") as HTMLButtonElement);

    await waitFor(() => {
      expect(sentCommands.length).toBeGreaterThanOrEqual(1);
    });
    expect(sentCommands[0]).toEqual({
      command: "update_config",
      config: { economy_focus: "rank" },
    });
    await waitFor(() => {
      expect(container.querySelector("#economy-focus-confirm-modal")).toBeNull();
      expect(
        (container.querySelector("#btn-focus-rank") as HTMLButtonElement).getAttribute("aria-pressed")
      ).toBe("true");
    });
  });

  it("shows Starbases Pessimistic and Clean Endogenous forecasts when switching back from Rank", () => {
    const rankDash: DashboardPayload = {
      ...BASE_DASHBOARD,
      config: { ...BASE_DASHBOARD.config, economy_focus: "rank" },
    };
    const { container } = render(<Harness dash={rankDash} />);
    expect(
      (container.querySelector("#btn-focus-rank") as HTMLButtonElement).getAttribute("aria-pressed")
    ).toBe("true");
    fireEvent.click(container.querySelector("#btn-focus-starbases") as HTMLButtonElement);
    const modal = container.querySelector("#economy-focus-confirm-modal") as HTMLElement;
    expect(modal).toBeTruthy();
    expect(modal.textContent).toContain("Pessimistic");
    expect(modal.textContent).toContain("660 owned SB");
    expect(modal.textContent).toContain("2028-03-10");
    expect(modal.textContent).toContain("Clean Endogenous");
    expect(modal.textContent).toContain("1,012 owned SB");
    expect(modal.textContent).toContain("2027-10-13");
    expect(modal.textContent).toContain("Forecast of 29 Nov 2026");
    expect(modal.textContent).toContain("1.56M / 1,562,134 pts");
    expect(modal.textContent).not.toContain("2.27M");
  });
});
