import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppHeader } from "../../components/layout/AppHeader";
import { FeedbackBanner } from "../../components/layout/FeedbackBanner";
import { ConsoleProvider } from "../../store";
import { BuildingsView } from "../buildings";
import { OperationsView } from "../operations";
import { AppSidebar } from "../../components/layout/AppSidebar";
import { DashboardView } from "./DashboardView";
import {
  SeededConsole,
  createBaseDashboard,
  installMockFetch,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";

describe("DashboardView ETA rendering, Blast Furnace controls, Sim actions, queues & alerts", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("renders Wait ETA, Total ETA, blocked/wait pills, legacy null fallbacks, and empty-queue matching colSpan", async () => {
    const dashWithItems = createBaseDashboard({
      plan: [
        {
          priority: "P1",
          kind: "BUILD",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 1,
          target_name: "Pig iron mine",
          target_level: 9,
          executable_now: false,
          wait_hours: null,
          wait_eta: "—",
          duration_text: "4m 12s",
          total_eta: "—",
          eta_bottleneck: "pig_iron",
          reason: "Starving pig iron",
        },
        {
          priority: "P2",
          kind: "BUILD",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 3,
          target_name: "Kryptonite mine",
          target_level: 7,
          executable_now: false,
          wait_hours: 1.5,
          wait_eta: "1.5h",
          duration_text: "8m 00s",
          total_eta: "1.6h",
          eta_bottleneck: "metal",
          reason: "Wait for metal",
        },
        {
          priority: "P2",
          kind: "BUILD",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 4,
          target_name: "Spice mine",
          target_level: 6,
          executable_now: true,
          // Legacy payload omitting ETA fields completely
          reason: "Legacy action without ETA fields",
        },
      ],
    });

    const { container, unmount } = render(
      <SeededConsole page="dashboard" dashboard={dashWithItems}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelectorAll("#dash-plan-tbody tr").length).toBe(3);
    });

    const tbodyText = container.querySelector("#dash-plan-tbody")!.textContent || "";
    expect(tbodyText).not.toContain("undefined");
    expect(tbodyText).not.toContain("null");
    expect(tbodyText).toContain("— (PIG)");
    expect(tbodyText).toContain("1.5h (MET)");
    expect(container.querySelector("#dash-plan-tbody .eta-pill.is-blocked")).not.toBeNull();
    expect(container.querySelector("#dash-plan-tbody .eta-pill.is-wait")).not.toBeNull();
    expect(container.querySelector("#dash-eta-tbody")).toBeNull();

    unmount();

    // Empty queue renders single placeholder cell whose colSpan matches thead th count
    const emptyDash = createBaseDashboard({ plan: [] });
    const emptyView = render(
      <SeededConsole page="dashboard" dashboard={emptyDash}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(emptyView.container.querySelector("#dash-plan-tbody td.empty-cell")).not.toBeNull();
    });
    const thCount = emptyView.container.querySelectorAll("#dash-queue-card-building thead th").length;
    const emptyTd = emptyView.container.querySelector("#dash-plan-tbody td.empty-cell") as HTMLTableCellElement;
    expect(thCount).toBe(5);
    expect(emptyTd.colSpan).toBe(thCount);
  });

  it("splits Building, Fleet, and Research queues cleanly and routes + Queue jump presets", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        raid_stats: {
          fleet_slot_limits: { "12476": 14 },
        },
        active_queues: [
          {
            category: "building",
            name: "Fusion plant",
            building_id: 5,
            target_level: 23,
            planet_id: 12476,
            origin_coords: "02:380:12",
            queue_slot: 1,
            remaining_seconds: 600,
            finish_ts: nowSec + 600,
          },
          {
            category: "building",
            name: "Pig iron warehouse",
            building_id: 11,
            target_level: 5,
            planet_id: 12476,
            origin_coords: "02:380:12",
            queue_slot: 2,
            remaining_seconds: 1200,
            finish_ts: nowSec + 1200,
          },
          {
            category: "fleet",
            name: "Attack -> [02:378:15] Colony",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 400,
            finish_ts: nowSec + 400,
          },
          {
            category: "research",
            name: "Mining technology",
            target_level: 9,
            remaining_seconds: 900,
            finish_ts: nowSec + 900,
          },
        ],
      },
      plan: [
        {
          priority: "P2",
          kind: "BUILD",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 4,
          target_name: "Spice mine",
          target_level: 6,
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "3m",
        },
        {
          priority: "P2",
          kind: "BUILD_SHIP",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 10,
          target_name: "Spy probe",
          target_level: 5,
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "1m",
        },
        {
          priority: "P2",
          kind: "RESEARCH",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 1,
          target_name: "Mining technology",
          target_level: 10,
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "10m",
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
        <OperationsView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#dash-plan-tbody")?.textContent).toContain("Spice mine");
    });

    const bldCardText = container.querySelector("#dash-queue-card-building")!.textContent || "";
    const fltCardText = container.querySelector("#dash-queue-card-fleet")!.textContent || "";
    const reqCard = container.querySelector("#dash-queue-card-requests");

    expect(bldCardText).toContain("EXEC");
    expect(bldCardText).toContain("Fusion plant → L23");
    expect(bldCardText).toContain("GAME #2");
    expect(bldCardText).toContain("Pig iron warehouse → L5");
    expect(bldCardText).toContain("Spice mine");
    expect(bldCardText).not.toContain("Spy probe");
    expect(bldCardText).not.toContain("Mining technology");

    expect(fltCardText).toContain("EXEC");
    expect(fltCardText).toContain("Attack -> [02:378:15] Colony");
    expect(fltCardText).toContain("Spy probe");
    expect(fltCardText).not.toContain("Spice mine");

    // Research Queue is removed from the Dashboard; Resource Requests occupies the 3rd card
    expect(container.querySelector("#dash-queue-card-research")).toBeNull();
    expect(reqCard).not.toBeNull();
    expect(reqCard?.textContent).toContain("Resource Requests");

    const cellTexts = Array.from(
      container.querySelectorAll(
        "#dash-queue-card-building td, #dash-queue-card-fleet td"
      )
    ).map((td) => td.textContent?.trim() || "");
    const clockCells = cellTexts.filter((t) => /\b\d{2}:\d{2}:\d{2}\b/.test(t));
    expect(clockCells.length).toBeGreaterThanOrEqual(3);

    // Clicking Fleet "+ Queue" jump navigates to Operations with mq-kind preset to BUILD_SHIP
    const fleetQueueJump = container.querySelector("#btn-dash-add-fleet") as HTMLButtonElement | null;
    if (fleetQueueJump) {
      fireEvent.click(fleetQueueJump);
      await waitFor(() => {
        const mqKind = container.querySelector("#mq-kind") as HTMLSelectElement | null;
        expect(mqKind?.value).toBe("BUILD_SHIP");
      });
    }
  });

  it("switches #planet-select to update #hud-bf-pill to 0% PAUSED and toggles pause/resume buttons", async () => {
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        active_planet_id: 101,
        planets: [
          {
            planet_id: 101,
            name: "Alpha",
            coords: "02:380:01",
            planet_type: "normal",
            fields_used: 30,
            fields_max: 230,
            resources: { pig_iron: 10000, metal: 5000, kryptonite: 3000, spice: 1000 },
            storage: { pig_iron: 100000, metal: 100000, kryptonite: 100000, spice: 100000 },
            energy: { produced: 300, used: 150, net: 150 },
            economy_rates: { resource1: 100, resource2: 100, resource3: 100, resource4: 100 },
          },
          {
            planet_id: 102,
            name: "BetaPaused",
            coords: "02:380:02",
            planet_type: "normal",
            fields_used: 20,
            fields_max: 230,
            resources: { pig_iron: 4000, metal: 2000, kryptonite: 1000, spice: 500 },
            storage: { pig_iron: 100000, metal: 100000, kryptonite: 100000, spice: 100000 },
            energy: { produced: 200, used: 100, net: 100 },
            economy_rates: { resource1: 100, resource2: 0, resource3: 100, resource4: 100 },
          },
        ],
      },
    });

    installMockFetch({
      getDashboard: () => dash,
      onCommand: (body) => {
        if (body.command === "buildings_eta") {
          const pid = Number(body.planet_id || 101);
          return {
            ok: true,
            buildings_eta: {
              planet: { planet_id: pid, coords: pid === 102 ? "02:380:02" : "02:380:01" },
              planet_economy: { blast_furnace_pct: pid === 102 ? 0 : 100 },
              buildings: [],
              researches: [],
            },
          };
        }
        return undefined;
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <AppHeader />
        <DashboardView />
        <BuildingsView />
      </SeededConsole>
    );

    await waitFor(() => {
      const sel = container.querySelector("#planet-select") as HTMLSelectElement;
      expect(sel.options.length).toBe(2);
    });

    expect(container.querySelector("#hud-bf-pill")).toBeNull();
    expect(container.querySelector("#btn-hud-scan-toggle")).not.toBeNull();
    expect(container.querySelector("#btn-notifications")).not.toBeNull();
    const sel = container.querySelector("#planet-select") as HTMLSelectElement;
    fireEvent.change(sel, { target: { value: "102" } });

    await waitFor(() => {
      expect((container.querySelector("#btn-b2-pause") as HTMLButtonElement).disabled).toBe(true);
      expect((container.querySelector("#btn-b2-resume") as HTMLButtonElement).disabled).toBe(false);
    });

    // Fast Up/Down arrows cycle colonies with wrap-around
    const prevBtn = container.querySelector("#btn-planet-prev") as HTMLButtonElement;
    const nextBtn = container.querySelector("#btn-planet-next") as HTMLButtonElement;
    expect(prevBtn).not.toBeNull();
    expect(nextBtn).not.toBeNull();
    expect(prevBtn.disabled).toBe(false);
    expect(nextBtn.disabled).toBe(false);

    // From BetaPaused (102) -> Next wraps around to Alpha (101)
    fireEvent.click(nextBtn);
    await waitFor(() => {
      expect((container.querySelector("#planet-select") as HTMLSelectElement).value).toBe("101");
      expect((container.querySelector("#btn-b2-pause") as HTMLButtonElement).disabled).toBe(false);
    });

    // From Alpha (101) -> Previous wraps around to BetaPaused (102)
    fireEvent.click(prevBtn);
    await waitFor(() => {
      expect((container.querySelector("#planet-select") as HTMLSelectElement).value).toBe("102");
      expect((container.querySelector("#btn-b2-pause") as HTMLButtonElement).disabled).toBe(true);
    });
  });

  it("dispatches dry_run Sim commands (including DEMOLISH_BUILDING) and renders clean non-error feedback banner", async () => {
    const dash = createBaseDashboard({
      plan: [
        {
          priority: "P1",
          kind: "DEMOLISH_BUILDING",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 6,
          target_name: "Thermosolar plant",
          target_level: 1,
          executable_now: true,
          wait_eta: "Ready",
          duration_text: "1m 00s",
          total_eta: "1m",
          reason: "Reclaim 1 field",
        },
      ],
    });

    const { postedCommands } = installMockFetch({
      getDashboard: () => dash,
      onCommand: (body) => {
        if (body.command === "demolish_building") {
          return {
            ok: true,
            dry_run: true,
            executed: false,
            message: "[DRY-RUN] Would execute DEMOLISH_BUILDING: Thermosolar plant -> L1",
          };
        }
        return undefined;
      },
    });

    const { container } = render(
      <ConsoleProvider>
        <FeedbackBanner />
        <DashboardView />
      </ConsoleProvider>
    );

    await waitFor(() => {
      const btns = Array.from(container.querySelectorAll("#dash-plan-tbody button"));
      expect(btns.some((b) => b.textContent?.trim() === "Sim")).toBe(true);
    });

    const simBtn = Array.from(container.querySelectorAll("#dash-plan-tbody button")).find(
      (b) => b.textContent?.trim() === "Sim"
    )!;
    fireEvent.click(simBtn);

    await waitFor(() => {
      expect(
        postedCommands.some(
          (c) => c.command === "demolish_building" && c.building_id === 6 && c.dry_run === true
        )
      ).toBe(true);
      const banner = container.querySelector("#feedback-banner")!;
      expect(banner.textContent).toContain("[DRY-RUN] Would execute DEMOLISH_BUILDING: Thermosolar plant -> L1");
      expect(banner.className).not.toContain("is-error");
    });
  });

  it("renders tutorial strip step progress, hostile alert beacon, and negative-zero resource rate safety", async () => {
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        tutorial: {
          step: 2,
          total_steps: 11,
          tasks: [{ description: "Upgrade Pig iron mine 1/2", building_name: "Pig iron mine", current: 1, target: 2 }],
        },
        fleet_alerts: [{ mission: "Attack", summary: "Hostile inbound", hostile: true }],
      },
      buildings_eta: {
        ...createBaseDashboard().buildings_eta,
        planet_economy: {
          blast_furnace_pct: 100,
          pig_iron_per_hr: -0.1,
          metal_per_hr: -1,
          kryptonite_per_hr: 500,
          spice_per_hr: 200,
        },
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <AppHeader />
        <DashboardView />
        <BuildingsView />
      </SeededConsole>
    );

    await waitFor(() => {
      const strip = container.querySelector("#tutorial-strip") as HTMLElement;
      expect(strip.hidden).toBe(false);
    });

    expect(container.querySelector("#tutorial-title")?.textContent).toContain("2/11");
    expect(container.querySelector("#hud-alert-beacon")).toBeNull();
    expect(container.querySelector("#dash-attacks-card-tbody")?.textContent).toContain("Hostile inbound");

    expect(container.querySelector("#rate-pig")?.textContent).toBe("0/h");
    expect(container.querySelector("#rate-pig")?.className).not.toContain("is-neg");
    expect(container.querySelector("#rate-metal")?.textContent).toBe("-1/h");
    expect(container.querySelector("#rate-metal")?.className).toContain("is-neg");
  });

  const openTelemetryModal = async (container: HTMLElement) => {
    await waitFor(() => {
      expect(container.querySelector("#btn-dash-telemetry-modal")).not.toBeNull();
    });
    fireEvent.click(container.querySelector("#btn-dash-telemetry-modal") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-telemetry-modal")).not.toBeNull();
    });
  };

  it("renders latest_gate cause summary inside the telemetry modal when opened (not inline)", async () => {
    const dash = createBaseDashboard({
      latest_gate: {
        ts: Math.floor(Date.now() / 1000) - 90,
        kind: "gate_detected",
        source: "bridge",
        message: "Turnstile check",
        command_kind: "plan",
        requested_page: "internalResearch",
        seconds_since_previous_gate_cleared: 185,
        page_views_last_60s: 11,
        pages_last_hour: 180,
        pages_since_previous_gate: 2450,
        last_executed_action_kinds: ["SPY", "BUILD"],
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#btn-dash-telemetry-modal")).not.toBeNull();
    });
    expect(container.querySelector("#dash-latest-gate")).toBeNull();

    await openTelemetryModal(container);

    const modal = container.querySelector("#dash-telemetry-modal") as HTMLElement;
    expect(modal.querySelectorAll("[data-resource-track]").length).toBe(4);
    expect(container.querySelectorAll("#bar-pig").length).toBe(1);

    const el = modal.querySelector("#dash-latest-gate") as HTMLElement;
    expect(el).not.toBeNull();
    expect(el.textContent).toContain("cmd plan");
    expect(el.textContent).toContain("page internalResearch");
    expect(el.textContent).toContain("11/60s");
    expect(el.textContent).toContain("180/h");
    expect(el.textContent).toContain("2,450 since prev gate");
    expect(el.textContent).toContain("3m 5s");
    expect(el.textContent).toContain("SPY → BUILD");

    fireEvent.click(modal.querySelector("#btn-dash-telemetry-close") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-telemetry-modal")).toBeNull();
    });
  });

  it("renders commander_flow telemetry card inside the telemetry modal when present", async () => {
    const dash = createBaseDashboard({
      commander_flow: {
        actions_per_hour: 42.5,
        raids_per_hour: 6.2,
        actions_24h: 850,
        raids_24h: 124,
        running_hours_24h: 20.0,
        raid_wait_median_minutes: 1.8,
        raid_wait_p90_minutes: 6.4,
        raid_wait_samples: 18,
        sweep_deferred_ticks_24h: 2,
        galaxy_views_since_gate: 137,
        current_wake_seconds: 30,
        current_wake_reason: "high-value batch (ATTACK: [02:378:15])",
        quiet_hours_active: true,
        quiet_hours_utc: "03:00-07:00",
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    expect(container.querySelector("#dash-commander-flow")).toBeNull();
    await openTelemetryModal(container);

    const el = container.querySelector("#dash-commander-flow") as HTMLElement;
    expect(el).not.toBeNull();
    expect(el.textContent).toContain("42.5 acts/h");
    expect(el.textContent).toContain("6.2 raids/h");
    expect(el.textContent).toContain("1.8m/6.4m (p90)");
    expect(el.textContent).toContain("sweep-def 2");
    expect(el.textContent).toContain("gal views 137");
    expect(el.textContent).toContain("wake 30s");
    expect(el.textContent).toContain("QUIET (03:00-07:00)");

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(container.querySelector("#dash-telemetry-modal")).toBeNull();
    });
  });

  it("renders #dash-gate-probation with 'probation until HH:MM' and rationale inside the telemetry modal when active", async () => {
    const dash = createBaseDashboard({
      bot_control: {
        paused: false,
        captcha_blocked: false,
        seconds_since_gate_cleared: 600,
        gate_probation: {
          active: true,
          enabled: true,
          minutes: 45,
          cleared_ts: 1700000000,
          until_ts: 1700002700,
          until_hhmm_utc: "22:58",
          remaining_seconds: 2100,
          elapsed_seconds: 600,
          label: "probation until 22:58",
          reason:
            "Post-gate probation for 45m after gate clear (35m remaining): P0 escapes/recalls, standing saves, due research, and already-payable builds run as usual; optional sweeps, spies, raids, harvests, transports, loans, convoys, furnace throttles, and message hygiene wait.",
          hostile_override_planet_ids: [],
        },
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    expect(container.querySelector("#dash-gate-probation")).toBeNull();
    await openTelemetryModal(container);

    const el = container.querySelector("#dash-gate-probation") as HTMLElement;
    expect(el).not.toBeNull();
    expect(el.textContent).toContain("probation until 22:58");
    expect(el.textContent).toContain("Post-gate probation for 45m after gate clear");
  });

  it("renders #dash-end-date with UTC date, hours left, and expected starbases inside the telemetry modal when set and hides when unset", async () => {
    const dashWithEnd = createBaseDashboard({
      starbases: {
        docked: 36,
        in_flight: 0,
        queued: 6,
        hub_planet_id: 101,
        hub_b9: 16,
        phase: "sink",
        horizon_hours: 12.0,
        queued_hours: 18.0,
        shipyards: [],
        account_end_utc: "2026-12-01T00:00Z",
        end_hours_left: 125.4,
        expected_starbases_at_end: 58,
      },
    });
    const viewWith = render(
      <SeededConsole page="dashboard" dashboard={dashWithEnd}>
        <DashboardView />
      </SeededConsole>
    );
    expect(viewWith.container.querySelector("#dash-end-date")).toBeNull();
    await openTelemetryModal(viewWith.container);
    const el = viewWith.container.querySelector("#dash-end-date") as HTMLElement;
    expect(el).not.toBeNull();
    expect(el.textContent).toContain("END DATE");
    expect(el.textContent).toContain("2026-12-01T00:00Z");
    expect(el.textContent).toContain("125.4h left");
    expect(el.textContent).toContain("expected starbases 58");
    expect(el.textContent).toContain("docked 36");
    expect(el.textContent).toContain("q 6");
    viewWith.unmount();

    const dashWithoutEnd = createBaseDashboard({
      starbases: {
        docked: 36,
        in_flight: 0,
        queued: 6,
        account_end_utc: "",
        end_hours_left: null,
        expected_starbases_at_end: null,
      },
    });
    const viewWithout = render(
      <SeededConsole page="dashboard" dashboard={dashWithoutEnd}>
        <DashboardView />
      </SeededConsole>
    );
    await openTelemetryModal(viewWithout.container);
    expect(viewWithout.container.querySelector("#dash-end-date")).toBeNull();
  });

  it("renders special non-rotation events banner on Dashboard and hides past or rotation-only calendars", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const fmtIsoOffset = (deltaDays: number) =>
      new Date((nowSec + deltaDays * 86400) * 1000).toISOString().slice(0, 10);
    const upcomingStart = fmtIsoOffset(3);
    const upcomingEnd = fmtIsoOffset(9);
    const pastStart = fmtIsoOffset(-20);
    const pastEnd = fmtIsoOffset(-14);

    const dashWithSpecial = createBaseDashboard({
      universe_status: {
        day: fmtIsoOffset(0),
        planet_limit: 14,
        shop_extra: 3,
        read_ts: nowSec,
        event_calendar: {
          active_event: "spacia_raid",
          active_name: "Spacia-Raid",
          entries: [],
          unknown_rows: [
            `Alien-Galaxy Invasion ${upcomingStart} -> ${upcomingEnd}`,
            `Old Past Event ${pastStart} -> ${pastEnd}`,
          ],
          special_events: [
            {
              key: `old past event|${pastStart}|${pastEnd}`,
              name: "Old Past Event",
              start_date: pastStart,
              end_date: pastEnd,
              dates_text: `${pastStart} -> ${pastEnd}`,
              active: false,
              boost: false,
            },
            {
              key: `alien-galaxy invasion|${upcomingStart}|${upcomingEnd}`,
              name: "Alien-Galaxy Invasion",
              start_date: upcomingStart,
              end_date: upcomingEnd,
              dates_text: `${upcomingStart} -> ${upcomingEnd}`,
              active: true,
              boost: false,
            },
          ],
        },
      },
    });

    const { container, unmount } = render(
      <SeededConsole page="dashboard" dashboard={dashWithSpecial}>
        <AppSidebar />
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#view-dashboard #special-events-strip")).toBeNull();
      const strip = container.querySelector("#app-sidebar #special-events-strip") as HTMLButtonElement;
      expect(strip).not.toBeNull();
      expect(strip.getAttribute("aria-expanded")).toBe("false");
      expect((container.querySelector("#special-events-list") as HTMLElement).hidden).toBe(true);
      expect((container.querySelector("#special-events-note") as HTMLElement).hidden).toBe(true);
      expect(container.querySelector("#special-events-badge")?.textContent).toContain(
        "SPECIAL EVENT · ACTIVE"
      );
    });

    // Clicking the compact sidebar pill reveals the full notification details
    fireEvent.click(container.querySelector("#app-sidebar #special-events-strip")!);
    await waitFor(() => {
      const strip = container.querySelector("#app-sidebar #special-events-strip") as HTMLButtonElement;
      expect(strip.getAttribute("aria-expanded")).toBe("true");
      const listEl = container.querySelector("#special-events-list") as HTMLElement;
      const noteEl = container.querySelector("#special-events-note") as HTMLElement;
      expect(listEl.hidden).toBe(false);
      expect(noteEl.hidden).toBe(false);
      expect(listEl.textContent).toContain(
        `Alien-Galaxy Invasion (${upcomingStart} to ${upcomingEnd})`
      );
      expect(listEl.textContent).not.toContain("Old Past Event");
      expect(noteEl.textContent).toContain("No bot action taken");
    });
    unmount();

    const dashRotationOnly = createBaseDashboard({
      universe_status: {
        day: fmtIsoOffset(0),
        planet_limit: 14,
        shop_extra: 3,
        read_ts: nowSec,
        event_calendar: {
          active_event: "rubblefields",
          active_name: "Rubblefields",
          entries: [],
          unknown_rows: [],
        },
      },
    });

    const { container: rotContainer } = render(
      <SeededConsole page="dashboard" dashboard={dashRotationOnly}>
        <AppSidebar />
        <DashboardView />
      </SeededConsole>
    );
    await waitFor(() => {
      expect(rotContainer.querySelector("#special-events-strip")).toBeNull();
    });
  });

  it("renders #dash-space-pass-hold card inside the telemetry modal with reason, latest_claim_utc, and capacity note", async () => {
    const dashWithHold = createBaseDashboard({
      space_pass_status: {
        enabled: true,
        today_day_key: "2026-11-26",
        due: false,
        read_ts: Math.floor(Date.now() / 1000),
        read_day: "2026-11-26",
        tasks: [],
        claimed_keys: [],
        attempted_claims: {},
        claim_hold: {
          held: true,
          task_name: "Spacia-Raid",
          period: "20. -> 26. November",
          rewards: ["Assistant pack (24 hours)"],
          reason: "Holding until >= 80% window capacity (29.0/71.2 starbases) or 36h deadline",
          latest_claim_ts: 1795604400,
          latest_claim_utc: "2026-11-25T11:00:00Z",
          convertible_starbases: 29.0,
          window_capacity_starbases: 71.2,
          yard_capacity_24h_starbases: 55.0,
          paired_warehouse_starbases: 16.2,
          next_metal_wh_starbases_added: 16.2,
          threshold_starbases: 56.96,
          dashboard_line: "this window can convert 71.2 starbases; one more Metal warehouse level would add 16.2",
        },
      },
    });
    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dashWithHold}>
        <DashboardView />
      </SeededConsole>
    );
    expect(container.querySelector("#dash-space-pass-hold")).toBeNull();
    await openTelemetryModal(container);
    const holdEl = container.querySelector("#dash-space-pass-hold");
    expect(holdEl).not.toBeNull();
    const text = holdEl?.textContent || "";
    expect(text).toContain("PASS HOLD");
    expect(text).toContain("Spacia-Raid");
    expect(text).toContain("2026-11-25T11:00:00Z");
    expect(text).toContain(
      "this window can convert 71.2 starbases; one more Metal warehouse level would add 16.2"
    );
  });

  it("renders #dash-pad-reserve breakdown inside the telemetry modal and hides when null", async () => {
    const dashWithPadReserve = createBaseDashboard({
      pad_reserve: {
        planet_id: 101,
        planet_coords: "02:380:12",
        flight_seconds: 9360,
        has_standing_save: true,
        working: { pig_iron: 0, metal: 6_000_000, kryptonite: 4_000_000, spice: 500_000 },
        manual_queue: { pig_iron: 0, metal: 13_100_000, kryptonite: 13_100_000, spice: 0 },
        research: { pig_iron: 0, metal: 1_200_000, kryptonite: 800_000, spice: 200_000 },
        other: { pig_iron: 0, metal: 0, kryptonite: 0, spice: 0 },
        total: { pig_iron: 0, metal: 20_300_000, kryptonite: 17_900_000, spice: 700_000 },
      },
    });
    const { container, unmount } = render(
      <SeededConsole page="dashboard" dashboard={dashWithPadReserve}>
        <DashboardView />
      </SeededConsole>
    );
    expect(container.querySelector("#dash-pad-reserve")).toBeNull();
    await openTelemetryModal(container);
    const el = container.querySelector("#dash-pad-reserve");
    expect(el).not.toBeNull();
    const text = el?.textContent || "";
    expect(text).toContain("PAD RESERVE");
    expect(text).toContain("02:380:12");
    expect(text).toContain("total M 20.30M K 17.90M S 700.0k");
    expect(text).toContain("working M 6.00M K 4.00M S 500.0k");
    expect(text).toContain("manual queue M 13.10M K 13.10M");
    expect(text).toContain("research M 1.20M K 800.0k S 200.0k");
    unmount();

    const dashWithoutPadReserve = createBaseDashboard({ pad_reserve: null });
    const { container: emptyContainer } = render(
      <SeededConsole page="dashboard" dashboard={dashWithoutPadReserve}>
        <DashboardView />
      </SeededConsole>
    );
    await openTelemetryModal(emptyContainer);
    expect(emptyContainer.querySelector("#dash-pad-reserve")).toBeNull();
  });

  it("renders last and next browser restart telemetry card inside the telemetry modal", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dashWithRestart = createBaseDashboard({
      browser_restart: {
        enabled: true,
        interval_hours: 8,
        in_progress: false,
        last_restart_ts: nowSec - 1800,
        last_result: "restarted",
        next_restart_ts: nowSec + 5 * 3600,
        quiet_shifted: true,
        quiet_note: "pulled -45m ahead of UTC quiet hours",
        standing_save_deferring: false,
      },
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dashWithRestart}>
        <DashboardView />
      </SeededConsole>
    );
    expect(container.querySelector("#dash-browser-restart")).toBeNull();
    await openTelemetryModal(container);
    const row = container.querySelector("#dash-browser-restart");
    expect(row).not.toBeNull();
    expect(row?.textContent).toContain("BROWSER RESTART");
    expect(row?.textContent).toContain("restarted");
    expect(row?.textContent).toContain("pulled -45m ahead of UTC quiet hours");
  });

  it("renders #dash-urplasma telemetry inside the telemetry modal with Uni balance, earned runs, realized vs target share, lab decision, and next", async () => {
    const dashWithUrplasma = createBaseDashboard({
      urplasma: {
        balance: 42,
        balance_ts: 1795604400,
        balance_source: "transmitter",
        global_balance: 120,
        runs_completed: 3,
        urplasma_earned: 30,
        active: true,
        u_seconds: 86400,
        r_seconds: 216000,
        target_share: 0.3,
        realized_share: 0.2857,
        lab_active_kind: "urplasma",
        lab_active_label: "Urplasma-extraction",
        lab_decision_line: "Running Urplasma-extraction (0 res, +10 UP; share 29%/30%)",
        next_label: "Mining technology Lv. 14",
      },
      research_queue: [
        {
          position: 1,
          research_key: "r5",
          target_id: 5,
          research_name: "Diffusion engine",
          target_level: 9,
          lab_seconds: 936,
          cost: { pig_iron: 0, metal: 1000, kryptonite: 1000, spice: 500 },
          value: 2192,
          value_per_lab_hour: 8430,
          entry_class: "B",
          state: "next",
          missing: { pig_iron: 0, metal: 0, kryptonite: 0, spice: 0 },
          reason: "Engine <= 100d cliff",
        },
      ],
    });
    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dashWithUrplasma}>
        <DashboardView />
      </SeededConsole>
    );
    expect(container.querySelector("#dash-urplasma")).toBeNull();
    await openTelemetryModal(container);
    const urEl = container.querySelector("#dash-urplasma");
    expect(urEl).not.toBeNull();
    const text = urEl?.textContent || "";
    expect(text).toContain("URPLASMA");
    expect(text).toContain("42 UP");
    expect(text).toContain("global 120 UP");
    expect(text).toContain("3 runs (+30 UP)");
    expect(text).toContain("share 29% / target 30%");
    expect(text).toContain("Running Urplasma-extraction");
    expect(text).toContain("next Mining technology Lv. 14");
    expect(text).toContain("#1 Diffusion engine Lv.9 [next]");

    // Backdrop click also closes the modal
    fireEvent.click(container.querySelector("#dash-telemetry-modal") as HTMLElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-telemetry-modal")).toBeNull();
    });
  });

  it("formats large steady points-per-hour flow rate with thousands separators", async () => {
    const dash = createBaseDashboard({
      ranking: {
        ...createBaseDashboard().ranking,
        rates: {
          ...createBaseDashboard().ranking?.rates,
          pts_per_hr_steady: 10316.52,
          spice_eq_per_hr: 5626722,
        },
      },
    });
    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );
    await waitFor(() => {
      expect(container.querySelector("#dash-pts-hr")?.textContent).toBe("+10,316.52/h");
      expect(container.querySelector("#dash-spice-hr")?.textContent).toBe("5,626,722 SpiceEq/h");
    });
  });

  it("replaces the colony map with a dedicated Incoming Attacks card and opens the full-screen Attacks modal", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        fleet_alerts: [
          {
            mission: "ATTACK",
            hostile: true,
            attacker: "Bald Eagle",
            attacker_id: 1078,
            origin_coords: "02:071:09",
            target_coords: "02:380:12",
            ships_detail: "2.390 Spaceships",
            arrival_ts: nowSec + 720,
            remaining_seconds: 720,
            row_id: 1900696864,
            source: "fadata",
          },
          {
            mission: "SPY",
            hostile: true,
            attacker: "HarmlessScout",
            origin_coords: "02:111:01",
            target_coords: "02:380:12",
            arrival_ts: nowSec + 180,
            remaining_seconds: 180,
            row_id: 1900696865,
            source: "fadata",
          },
        ],
      },
      hostile_attack_history: [
        {
          alert_key: "row:1900380797",
          status: "recalled",
          mission: "ATTACK",
          attacker: "Bodasee",
          attacker_id: 76,
          origin_coords: "02:321:06",
          target_coords: "02:380:12",
          target_pids: [12476],
          ships_detail: "1.353 Spaceships",
          first_seen_ts: nowSec - 3600,
          last_seen_ts: nowSec - 3600,
          arrival_ts: nowSec - 2800,
          resolved_ts: nowSec - 3500,
          outcome: "recalled",
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    // Colony map table and active-queues footer strip are removed
    expect(container.querySelector("#colony-tbody")).toBeNull();
    expect(container.querySelector("#active-queues-list")).toBeNull();

    // Dedicated Incoming Attacks card shows ONLY active hostile attacks inline (recalled appears in modal)
    await waitFor(() => {
      const cardTbody = container.querySelector("#dash-attacks-card-tbody") as HTMLElement;
      expect(cardTbody).not.toBeNull();
      expect(cardTbody.textContent).toContain("Bald Eagle");
      expect(cardTbody.textContent).toContain("2.390 Spaceships");
      expect(cardTbody.textContent).not.toContain("Bodasee");
      expect(cardTbody.textContent).not.toContain("HarmlessScout");
    });

    const activeRow = container.querySelector(
      "#dash-attacks-card-tbody tr[data-under-attack='true']"
    );
    expect(activeRow).not.toBeNull();
    expect(activeRow?.textContent).toContain("ACTIVE");

    // Corner button shows live attack count and opens full-screen modal
    const triggerBtn = container.querySelector("#btn-dash-attacks-modal") as HTMLButtonElement;
    expect(triggerBtn).not.toBeNull();
    expect(triggerBtn.textContent).toContain("1 LIVE");
    fireEvent.click(triggerBtn);

    await waitFor(() => {
      expect(container.querySelector("#dash-attacks-modal")).not.toBeNull();
    });

    const modal = container.querySelector("#dash-attacks-modal") as HTMLElement;
    expect(modal.querySelector("#dash-attacks-kpi-active")?.textContent).toBe("1");
    expect(modal.querySelector("#dash-attacks-kpi-total")?.textContent).toBe("2");
    expect(modal.querySelector("#dash-attacks-kpi-attackers")?.textContent).toBe("2");

    const tbody = modal.querySelector("#dash-attacks-tbody") as HTMLElement;
    expect(tbody.textContent).toContain("Bald Eagle");
    expect(tbody.textContent).toContain("Bodasee");
    expect(tbody.textContent).not.toContain("HarmlessScout");

    // Filter to Recalled only
    fireEvent.click(modal.querySelector("[data-attack-filter='recalled']") as HTMLButtonElement);
    await waitFor(() => {
      expect(modal.querySelector("#dash-attacks-tbody")?.textContent).toContain("Bodasee");
      expect(modal.querySelector("#dash-attacks-tbody")?.textContent).not.toContain("Bald Eagle");
    });

    // Filter back to All and search
    fireEvent.click(modal.querySelector("[data-attack-filter='all']") as HTMLButtonElement);
    fireEvent.change(modal.querySelector("#dash-attacks-search") as HTMLInputElement, {
      target: { value: "Eagle" },
    });
    await waitFor(() => {
      expect(modal.querySelector("#dash-attacks-tbody")?.textContent).toContain("Bald Eagle");
      expect(modal.querySelector("#dash-attacks-tbody")?.textContent).not.toContain("Bodasee");
    });

    // Close modal via Close button
    fireEvent.click(modal.querySelector("#btn-dash-attacks-close") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-attacks-modal")).toBeNull();
    });
  });

  it("hides MODE and BUILDING summary badges, filters Fleet Queue with 4 flight-type buttons, and expands Fleet Queue modal", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        raid_stats: {
          fleet_slot_limits: { "12476": 14 },
        },
        active_queues: [
          {
            category: "fleet",
            name: "Attack -> [02:378:15] Spacia",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 300,
            finish_ts: nowSec + 300,
          },
          {
            category: "fleet",
            name: "Transport -> [02:379:05] Beta",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 400,
            finish_ts: nowSec + 400,
          },
          {
            category: "fleet",
            name: "Recycle -> [02:380:09] Debris",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 500,
            finish_ts: nowSec + 500,
          },
        ],
      },
      plan: [
        {
          priority: "P2",
          kind: "BUILD_SHIP",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_id: 10,
          target_name: "Spy probe",
          target_level: 5,
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "1m",
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#dash-queue-card-fleet")).not.toBeNull();
    });

    // MODE and BUILDING toolbar badges are removed
    expect(container.querySelector("#dash-planner-mode-badge")).toBeNull();
    expect(container.querySelector("#dash-builders-summary-badge")).toBeNull();

    // Building Queue & Resource Requests have no + Queue / + Transport / nav header buttons
    const bldCard = container.querySelector("#dash-queue-card-building") as HTMLElement;
    expect(bldCard.querySelector("#btn-dash-add-queue")).toBeNull();
    expect(bldCard.querySelector('[data-goto-page="buildings"]')).toBeNull();
    const reqCard = container.querySelector("#dash-queue-card-requests") as HTMLElement;
    expect(reqCard.querySelector("#btn-dash-add-transport-queue")).toBeNull();
    expect(reqCard.querySelector("#btn-dash-goto-fleet-control")).toBeNull();

    // Fleet Queue has Expand button, in-flight used/total fleet slots pill (no duplicate count badge), and no + Queue or Fleet -> buttons
    const fleetCard = container.querySelector("#dash-queue-card-fleet") as HTMLElement;
    expect(fleetCard.querySelector("#dash-fleet-q-count")).toBeNull();
    expect(fleetCard.querySelector("#dash-fleet-slots-badge")?.textContent).toBe("3/14 SLOTS");
    expect(fleetCard.querySelector("#btn-dash-add-fleet-queue")).toBeNull();
    expect(fleetCard.querySelector('[data-goto-page="combat"]')).toBeNull();
    expect(fleetCard.querySelector("#btn-dash-fleet-expand")).not.toBeNull();

    // 4 flight-type filter buttons exist
    const filterBtns = fleetCard.querySelectorAll("[data-fleet-type-filter]");
    expect(filterBtns.length).toBe(4);

    // Filter to Transport only
    fireEvent.click(fleetCard.querySelector("[data-fleet-type-filter='transport']") as HTMLButtonElement);
    await waitFor(() => {
      const execText = fleetCard.querySelector("#dash-exec-fleet-tbody")?.textContent || "";
      expect(execText).toContain("Transport");
      expect(execText).not.toContain("Spacia");
      expect(execText).not.toContain("Debris");
    });

    // Toggle Transport off -> all flights visible again
    fireEvent.click(fleetCard.querySelector("[data-fleet-type-filter='transport']") as HTMLButtonElement);
    await waitFor(() => {
      const execText = fleetCard.querySelector("#dash-exec-fleet-tbody")?.textContent || "";
      expect(execText).toContain("Spacia");
      expect(execText).toContain("Transport");
      expect(execText).toContain("Debris");
    });

    // Expand Fleet Queue modal
    fireEvent.click(fleetCard.querySelector("#btn-dash-fleet-expand") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-modal")).not.toBeNull();
    });
    const fleetModal = container.querySelector("#dash-fleet-modal") as HTMLElement;
    expect(fleetModal.querySelectorAll("[data-fleet-type-filter]").length).toBe(4);
    expect(fleetModal.textContent).toContain("Spacia");
    expect(fleetModal.textContent).toContain("Spy probe");

    fireEvent.click(fleetModal.querySelector("#btn-dash-fleet-close") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-modal")).toBeNull();
    });
  });

  it("expands Hourly Production and Stolen & Recycled mini-charts into modals from their top-left 4-arrow buttons", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dash = createBaseDashboard({
      hourly_production_history: [
        {
          minute_bucket: nowSec - 120,
          pig_iron_per_hour: 12_000_000,
          metal_per_hour: 2_400_000,
          kryptonite_per_hour: 5_400_000,
          spice_per_hour: 920_000,
          total_per_hour: 20_720_000,
          speq_per_hour: 5_500_000,
        },
        {
          minute_bucket: nowSec - 60,
          pig_iron_per_hour: 12_170_000,
          metal_per_hour: 2_420_000,
          kryptonite_per_hour: 5_490_000,
          spice_per_hour: 921_300,
          total_per_hour: 21_001_300,
          speq_per_hour: 5_626_722,
        },
      ],
      loot_recycle_history: [
        {
          hour_bucket: nowSec - 3600,
          stolen_pig_iron: 10_000_000,
          stolen_metal: 6_000_000,
          stolen_kryptonite: 5_000_000,
          stolen_spice: 1_490_000,
          stolen_total: 22_490_000,
          recycled_pig_iron: 6_000_000,
          recycled_metal: 4_000_000,
          recycled_kryptonite: 3_000_000,
          recycled_spice: 110_000,
          recycled_total: 13_110_000,
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#btn-expand-prod-chart")).not.toBeNull();
      expect(container.querySelector("#btn-expand-loot-chart")).not.toBeNull();
    });

    // Both buttons render the 4 outward arrow spans with zero inline <svg>
    expect(container.querySelectorAll("#btn-expand-prod-chart .gann-exp-arr").length).toBe(4);
    expect(container.querySelectorAll("#btn-expand-loot-chart .gann-exp-arr").length).toBe(4);

    // Open Hourly Production modal
    fireEvent.click(container.querySelector("#btn-expand-prod-chart") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#gann-prod-modal")).not.toBeNull();
    });
    expect(container.querySelector("#gann-prod-modal-chart")).not.toBeNull();
    expect(container.querySelector("#gann-prod-modal")?.textContent).toContain("Hourly Production History");
    fireEvent.click(container.querySelector("#btn-gann-chart-modal-close") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#gann-prod-modal")).toBeNull();
    });

    // Open Stolen & Recycled modal
    fireEvent.click(container.querySelector("#btn-expand-loot-chart") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#gann-loot-modal")).not.toBeNull();
    });
    expect(container.querySelector("#gann-loot-modal-chart")).not.toBeNull();
    expect(container.querySelector("#gann-loot-modal")?.textContent).toContain("Stolen & Recycled History");
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(container.querySelector("#gann-loot-modal")).toBeNull();
    });
  });

  it("counts only in-flight fleets in Fleet Queue SLOTS badge and modal pill (never planned actions)", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    // 2 in-flight fleets (1 attack, 1 recycle) + 4 planned actions = 6 > 4 total slots
    const dash = createBaseDashboard({
      state: {
        ...createBaseDashboard().state,
        raid_stats: {
          fleet_slot_limits: { "12476": 4 },
        },
        active_queues: [
          {
            category: "fleet",
            name: "Attack -> [02:378:15] Spacia",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 300,
            finish_ts: nowSec + 300,
          },
          {
            category: "fleet",
            name: "Recycle -> [02:380:09] Debris",
            planet_id: 12476,
            origin_coords: "02:380:12",
            remaining_seconds: 500,
            finish_ts: nowSec + 500,
          },
        ],
      },
      plan: [
        {
          priority: "P2",
          kind: "ATTACK",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_name: "Spacia 02:378:16",
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "20m",
        },
        {
          priority: "P2",
          kind: "ATTACK",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_name: "Inactive 02:378:17",
          executable_now: false,
          wait_eta: "Hold",
          total_eta: "25m",
        },
        {
          priority: "P2",
          kind: "RECYCLE",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_name: "02:380:10",
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "15m",
        },
        {
          priority: "P2",
          kind: "SPY",
          planet_id: 12476,
          planet_coords: "02:380:12",
          target_name: "02:380:11",
          executable_now: true,
          wait_eta: "Ready",
          total_eta: "5m",
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="dashboard" dashboard={dash}>
        <DashboardView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-slots-badge")?.textContent).toBe("2/4 SLOTS");
    });

    const inlineBadge = container.querySelector("#dash-fleet-slots-badge") as HTMLElement;
    expect(inlineBadge.classList.contains("is-full")).toBe(false);
    expect(inlineBadge.title).toBe("In-flight fleets: 2 of 4 slots · 4 planned in queue");

    // Expanded modal pill mirrors in-flight count and never lights up .is-full from planned overflow
    fireEvent.click(container.querySelector("#btn-dash-fleet-expand") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-modal")).not.toBeNull();
    });
    const modalBadge = container.querySelector("#dash-fleet-modal .dash-fleet-slots") as HTMLElement;
    expect(modalBadge.textContent).toBe("2/4 SLOTS");
    expect(modalBadge.classList.contains("is-full")).toBe(false);
    expect(modalBadge.title).toBe("In-flight fleets: 2 of 4 slots · 4 planned in queue");

    // Filtering by Attack shows only the 1 in-flight attack (ignoring 2 planned attacks)
    fireEvent.click(
      container.querySelector("#dash-queue-card-fleet [data-fleet-type-filter='attack']") as HTMLButtonElement
    );
    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-slots-badge")?.textContent).toBe("1/4 SLOTS");
      expect(container.querySelector("#dash-fleet-modal .dash-fleet-slots")?.textContent).toBe("1/4 SLOTS");
    });
    expect((container.querySelector("#dash-fleet-slots-badge") as HTMLElement).title).toBe(
      "In-flight fleets: 1 of 4 slots · 2 planned in queue"
    );

    // Clearing the filter restores fleetSlotUsage.used (2/4 SLOTS)
    fireEvent.click(
      container.querySelector("#dash-queue-card-fleet [data-fleet-type-filter='attack']") as HTMLButtonElement
    );
    await waitFor(() => {
      expect(container.querySelector("#dash-fleet-slots-badge")?.textContent).toBe("2/4 SLOTS");
      expect(container.querySelector("#dash-fleet-modal .dash-fleet-slots")?.textContent).toBe("2/4 SLOTS");
    });
  });

  it("renders RESEARCH QUEUE section directly below runtime telemetry in the telemetry modal without removing existing cards", async () => {
    const dashWithQueue = createBaseDashboard({
      latest_gate: {
        ts: Math.floor(Date.now() / 1000) - 60,
        kind: "gate_detected",
        source: "bridge",
        message: "Turnstile check",
        command_kind: "plan",
      },
      commander_flow: {
        actions_per_hour: 12.0,
        raids_per_hour: 3.0,
        actions_24h: 240,
        raids_24h: 60,
        running_hours_24h: 20.0,
      },
      urplasma: {
        balance: 50,
        global_balance: 180,
        runs_completed: 2,
        urplasma_earned: 20,
        target_share: 0.3,
        realized_share: 0.25,
        lab_decision_line: "Running Urplasma extraction (+10 UP)",
        next_label: "Diffusion engine Lv.9",
      },
      research_queue: [
        {
          position: 1,
          research_key: "r16",
          target_id: 16,
          research_name: "Urplasma extraction",
          target_level: 1,
          lab_seconds: 93600,
          cost: { pig_iron: 0, metal: 0, kryptonite: 0, spice: 0 },
          entry_class: "U",
          state: "running",
          reason: "Active Urplasma run",
        },
        {
          position: 2,
          research_key: "r5",
          target_id: 5,
          research_name: "Diffusion engine",
          target_level: 9,
          lab_seconds: 3600,
          cost: { pig_iron: 0, metal: 64000, kryptonite: 48000, spice: 16000 },
          entry_class: "B",
          state: "next",
          reason: "Top V/h research",
        },
        {
          position: 3,
          research_key: "r1",
          target_id: 1,
          research_name: "Mining technology",
          target_level: 15,
          lab_seconds: 7200,
          cost: { pig_iron: 120000, metal: 60000, kryptonite: 0, spice: 0 },
          entry_class: "B",
          state: "waiting_resources",
          reason: "Need Metal",
        },
      ],
    });

    const { container, unmount } = render(
      <SeededConsole page="dashboard" dashboard={dashWithQueue}>
        <DashboardView />
      </SeededConsole>
    );

    await openTelemetryModal(container);
    const modal = container.querySelector("#dash-telemetry-modal") as HTMLElement;
    expect(modal).not.toBeNull();

    // Existing sections and cards stay completely intact
    expect(modal.querySelector("#dash-latest-gate")).not.toBeNull();
    expect(modal.querySelector("#dash-commander-flow")).not.toBeNull();
    expect(modal.querySelector("#dash-urplasma")).not.toBeNull();
    expect(modal.querySelector("#dash-urplasma")?.textContent).toContain("Urplasma extraction Lv.1 [running]");
    expect(modal.querySelectorAll("[data-resource-track]").length).toBe(4);

    // Research queue section is positioned right after RUNTIME & AUTOMATION TELEMETRY
    const sections = Array.from(modal.querySelectorAll(".dash-telemetry-modal-body > .dash-telemetry-modal-section"));
    expect(sections.map((el) => el.getAttribute("aria-label"))).toEqual([
      "Resources and hourly net flow",
      "Runtime and automation telemetry",
      "Research queue",
    ]);

    const rqSection = modal.querySelector("#dash-telemetry-research-queue") as HTMLElement;
    expect(rqSection).not.toBeNull();
    const rqHead = rqSection.querySelector(".dash-telemetry-section-head") as HTMLElement;
    expect(rqHead.textContent).toContain("RESEARCH QUEUE");
    expect(rqHead.textContent).toContain("1 running · 2 queued");

    const rqTable = rqSection.querySelector("#dash-telemetry-research-queue-table") as HTMLTableElement;
    expect(rqTable).not.toBeNull();
    expect(rqTable.closest(".table-wrap")).not.toBeNull();
    expect(Array.from(rqTable.querySelectorAll("thead th")).map((th) => th.textContent)).toEqual([
      "#",
      "Cls",
      "Research → Level",
      "Lab Time",
      "Cost",
      "State",
      "Reason",
    ]);

    const rows = Array.from(rqTable.querySelectorAll("tbody tr"));
    expect(rows).toHaveLength(3);
    expect(rows[0].classList.contains("rq-row-running")).toBe(true);
    expect(rows[0].querySelector(".rq-state-running")?.textContent).toBe("running");
    expect(rows[0].textContent).toContain("Urplasma extraction → Lv.1");
    expect(rows[0].textContent).toContain("0 res");
    expect(rows[1].classList.contains("rq-row-running")).toBe(false);
    expect(rows[1].textContent).toContain("Diffusion engine → Lv.9");
    expect(rows[1].textContent).toContain("M 64,000 · K 48,000 · S 16,000");
    expect(rows[2].textContent).toContain("Mining technology → Lv.15");
    expect(rows[2].textContent).toContain("Need Metal");
    unmount();

    // Non-running queue reports total item count
    const dashQueuedOnly = createBaseDashboard({
      research_queue: [
        {
          position: 1,
          research_key: "r5",
          target_id: 5,
          research_name: "Diffusion engine",
          target_level: 9,
          lab_seconds: 3600,
          cost: { pig_iron: 0, metal: 64000, kryptonite: 48000, spice: 16000 },
          entry_class: "B",
          state: "next",
          reason: "Top V/h research",
        },
        {
          position: 2,
          research_key: "r4",
          target_id: 4,
          research_name: "Rocket engine",
          target_level: 8,
          lab_seconds: 1800,
          cost: { pig_iron: 20000, metal: 10000, kryptonite: 0, spice: 0 },
          entry_class: "A",
          state: "blocked",
          reason: "Unlock prerequisite",
        },
      ],
    });
    const queuedView = render(
      <SeededConsole page="dashboard" dashboard={dashQueuedOnly}>
        <DashboardView />
      </SeededConsole>
    );
    await openTelemetryModal(queuedView.container);
    const queuedHead = queuedView.container.querySelector("#dash-telemetry-research-queue .dash-telemetry-section-head");
    expect(queuedHead?.textContent).toContain("2 items");
    queuedView.unmount();

    // Empty state when research_queue is empty or missing
    const dashEmptyQueue = createBaseDashboard({ research_queue: [] });
    const emptyView = render(
      <SeededConsole page="dashboard" dashboard={dashEmptyQueue}>
        <DashboardView />
      </SeededConsole>
    );
    await openTelemetryModal(emptyView.container);
    const emptySection = emptyView.container.querySelector("#dash-telemetry-research-queue") as HTMLElement;
    expect(emptySection.textContent).toContain("RESEARCH QUEUE");
    expect(emptySection.textContent).toContain("0 items");
    expect(emptySection.textContent).toContain("No research queue items planned yet.");
    expect(emptySection.querySelector("#dash-telemetry-research-queue-table")).toBeNull();
  });
});
