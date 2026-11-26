import React from "react";
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ScannerHud } from "../../components/layout/ScannerHud";
import { ConsoleProvider } from "../../store";
import {
  SeededConsole,
  createBaseDashboard,
  installMockFetch,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";
import { DashboardView } from "./DashboardView";

describe("Starbase Value weighted Metal-equivalent dashboard & HUD rendering", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("renders SB VAL strip, weighted M-eq/h production, and weighted 24h Stolen/Recycled totals when active", async () => {
    const base = createBaseDashboard();
    const dash = createBaseDashboard({
      planner_mode: "ai_planner",
      effective_planner_mode: "ai_planner",
      live_ai_unlocked: true,
      config: { ...(base.config || {}), planner_mode: "ai_planner" },
      starbase_value: {
        active: true,
        binding_resource: "metal",
        window_hours: 123.0,
        smeltable_share: 0.0,
        weights: { pig_iron: 0.0, metal: 1.0, kryptonite: 0.05, spice: 0.02 },
      },
      current_hourly_production: {
        minute_bucket: 1795640000,
        pig_iron_per_hour: 4_000_000,
        metal_per_hour: 1_500_000,
        kryptonite_per_hour: 2_000_000,
        spice_per_hour: 500_000,
        total_per_hour: 8_000_000,
        speq_per_hour: 2_500_000,
        weighted_meq_per_hour: 1_610_000,
        active_builders: 10,
      },
      loot_recycle_history: [
        {
          hour_bucket: 1795636800,
          stolen_pig_iron: 3_000_000,
          stolen_metal: 3_400_000,
          stolen_kryptonite: 3_600_000,
          stolen_spice: 2_000_000,
          stolen_total: 12_000_000,
          recycled_pig_iron: 0,
          recycled_metal: 680_000,
          recycled_kryptonite: 3_200_000,
          recycled_spice: 120_000,
          recycled_total: 4_000_000,
          attack_count: 18,
          recycle_count: 24,
        },
      ],
      loot_recycle_summary: {
        total_stolen: 12_000_000,
        total_recycled: 4_000_000,
        grand_total: 16_000_000,
        total_stolen_weighted_meq: 3_600_000,
        total_recycled_weighted_meq: 840_000,
        grand_total_weighted_meq: 4_440_000,
      },
    });
    installMockFetch({ getDashboard: () => dash });
    const { container } = render(
      <ConsoleProvider>
        <SeededConsole page="dashboard" dashboard={dash}>
          <ScannerHud />
          <DashboardView />
        </SeededConsole>
      </ConsoleProvider>
    );

    await waitFor(() => {
      const strip = container.querySelector("#dash-starbase-value");
      expect(strip).not.toBeNull();
      expect(strip?.textContent).toContain("SB VAL");
      expect(strip?.textContent).toContain("P 0.00");
      expect(strip?.textContent).toContain("M 1.00");
      expect(strip?.textContent).toContain("K 0.05");
      expect(strip?.textContent).toContain("S 0.02");
      expect(strip?.textContent).toContain("bind METAL");
      expect(strip?.textContent).toContain("M-eq/h");
    });

    const hudText = container.textContent || "";
    expect(hudText).toContain("Stolen 12.00M · Recycled 4.00M · 4.44M M-eq");
  });

  it("hides SB VAL strip and weighted M-eq labels when starbase_value is inactive or absent", async () => {
    const dash = createBaseDashboard({
      starbase_value: {
        active: false,
        binding_resource: null,
        window_hours: 168.0,
        smeltable_share: 0.0,
        weights: { pig_iron: 1.0, metal: 1.0, kryptonite: 1.0, spice: 1.0 },
      },
    });
    installMockFetch({ getDashboard: () => dash });
    const { container } = render(
      <ConsoleProvider>
        <SeededConsole page="dashboard" dashboard={dash}>
          <ScannerHud />
          <DashboardView />
        </SeededConsole>
      </ConsoleProvider>
    );

    await waitFor(() => {
      expect(container.querySelector("#dash-starbase-value")).toBeNull();
    });
    expect(container.textContent || "").not.toContain("SB VAL");
  });
});
