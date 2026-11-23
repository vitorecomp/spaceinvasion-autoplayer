import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, CONSOLE_PAGE_ORDER } from "../App";
import { resetConsoleStore } from "../store";
import type { DashboardPayload } from "../types/api";

function makeDashboard(): DashboardPayload {
  return {
    ok: true,
    planner_mode: "priority",
    health: {
      ok: true,
      in_game: true,
      debug_port_open: true,
      debug_port: 9222,
    },
    config: {
      planner_mode: "priority",
      playstyle: "fleeter",
    },
    custom_planet_names: {
      "101": "Alpha Shipyard",
      "102": "Beta Outpost",
    },
    state: {
      universe_id: 31,
      user_id: 103603,
      nickname: "CommanderV",
      active_planet_id: 101,
      planets: [
        {
          planet_id: 101,
          name: "Raw Prime",
          coords: "02:380:12",
          planet_type: "normal",
          ships: { s2: 40, s4: 20, s10: 15 },
        },
        {
          planet_id: 102,
          name: "Raw Colony",
          coords: "02:381:05",
          planet_type: "normal",
          ships: { s2: 10, s11: 5 },
        },
      ],
      active_queues: [],
    },
  } as unknown as DashboardPayload;
}

function makeShipLedgerPayload() {
  return {
    ok: true,
    command: "ship_ledger",
    summary: {
      total_events: 4,
      built_events: 2,
      lost_events: 1,
      colonized_events: 1,
      total_built_ships: 26,
      total_lost_ships: 2,
      total_colonized_ships: 1,
      total_owned_ships: 90,
      built_24h_ships: 25,
      lost_24h_ships: 2,
      total_built_spice_eq: 162600,
      total_lost_spice_eq: 10400,
      built_24h_spice_eq: 130000,
      lost_24h_spice_eq: 10400,
    },
    by_ship: [
      {
        ship_key: "s2",
        slug: "large-transport",
        name: "Large transport",
        owned_now: 50,
        built_count: 25,
        lost_count: 2,
        colonized_count: 0,
        net_logged: 23,
        built_spice_eq: 130000,
        lost_spice_eq: 10400,
      },
      {
        ship_key: "s8",
        slug: "colony-ship",
        name: "Colony ship",
        owned_now: 0,
        built_count: 1,
        lost_count: 0,
        colonized_count: 1,
        net_logged: 0,
        built_spice_eq: 32600,
        lost_spice_eq: 0,
      },
    ],
    events: [
      {
        event_id: "loss:91",
        ts: 1795200900,
        date_text: "2026-11-22 19:15:00",
        event_type: "lost",
        ships: [{ ship_key: "s2", slug: "large-transport", name: "Large transport", count: 2 }],
        hull_summary: "2x Large transport",
        total_ships: 2,
        planet_id: 101,
        planet_coords: "02:380:12",
        target_coords: "02:266:08",
        opponent: "hunter_z",
        battle_id: "7701",
        outcome: "loss",
        cost: { pig_iron: 0, metal: 16000, kryptonite: 12000, spice: 0 },
        spice_eq: 10400,
        source_label: "Combat Attack",
        detail: "Battle #7701 · vs hunter_z · LOSS",
      },
      {
        event_id: "build:80",
        ts: 1795200000,
        date_text: "2026-11-22 19:00:00",
        event_type: "built",
        ships: [{ ship_key: "s2", slug: "large-transport", name: "Large transport", count: 25 }],
        hull_summary: "25x Large transport",
        total_ships: 25,
        planet_id: 101,
        planet_coords: "02:380:12",
        target_coords: "",
        opponent: "",
        battle_id: "",
        outcome: "built",
        cost: { pig_iron: 0, metal: 200000, kryptonite: 150000, spice: 0 },
        spice_eq: 130000,
        source_label: "Auto Shipyard",
        detail: "Cargo expansion",
      },
      {
        event_id: "build:70",
        ts: 1795100000,
        date_text: "2026-11-21 15:00:00",
        event_type: "built",
        ships: [{ ship_key: "s8", slug: "colony-ship", name: "Colony ship", count: 1 }],
        hull_summary: "1x Colony ship",
        total_ships: 1,
        planet_id: 102,
        planet_coords: "02:381:05",
        target_coords: "",
        opponent: "",
        battle_id: "",
        outcome: "built",
        cost: { pig_iron: 10000, metal: 20000, kryptonite: 10000, spice: 10000 },
        spice_eq: 32600,
        source_label: "Manual Order",
        detail: "Expansion hull",
      },
      {
        event_id: "colonize:12",
        ts: 1795110000,
        date_text: "2026-11-21 17:45:00",
        event_type: "colonized",
        ships: [{ ship_key: "s8", slug: "colony-ship", name: "Colony ship", count: 1 }],
        hull_summary: "1x Colony ship",
        total_ships: 1,
        planet_id: null,
        planet_coords: "02:381:05",
        target_coords: "02:382:09",
        opponent: "",
        battle_id: "",
        outcome: "settled",
        cost: { pig_iron: 10000, metal: 20000, kryptonite: 10000, spice: 10000 },
        spice_eq: 32600,
        source_label: "Colony Settled",
        detail: "Colony ship dismantled settling [02:382:09]",
      },
    ],
  };
}

describe("Ships Built & Lost menu option (SHP)", () => {
  let commandCalls: Array<Record<string, any>>;

  beforeEach(() => {
    commandCalls = [];
    resetConsoleStore({ clearStorage: true });
    window.location.hash = "";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/dashboard")) {
          return new Response(JSON.stringify(makeDashboard()), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.includes("/ui-version")) {
          return new Response(JSON.stringify({ ok: true, code_version: "v1", css_version: "c1" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.includes("/command") && init?.body) {
          const body = JSON.parse(String(init.body));
          commandCalls.push(body);
          if (body.command === "ship_ledger") {
            return new Response(JSON.stringify(makeShipLedgerPayload()), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      })
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("places SHP right after Fleet Control, loads Built & Lost events, filters, and renders zero SVGs", async () => {
    const fltIdx = CONSOLE_PAGE_ORDER.indexOf("fleet-control");
    const shpIdx = CONSOLE_PAGE_ORDER.indexOf("ship-log");
    expect(fltIdx).toBeGreaterThanOrEqual(0);
    expect(shpIdx).toBe(fltIdx + 1);

    const { container } = render(<App />);

    const navBtn = container.querySelector('button.sidebar-link[data-page="ship-log"]');
    expect(navBtn).not.toBeNull();
    expect(navBtn?.textContent).toContain("SHP");
    expect(navBtn?.textContent).toContain("Ships Built & Lost");

    fireEvent.click(navBtn!);

    await waitFor(() => {
      expect(commandCalls.some((c) => c.command === "ship_ledger")).toBe(true);
      expect(container.querySelector("#shp-kpi-built")?.textContent).toBe("26 Ships");
    });

    expect(container.querySelector("#shp-kpi-lost")?.textContent).toBe("2 Ships");
    expect(container.querySelector("#shp-kpi-owned")?.textContent).toBe("90 Stationed");

    // Default "Built & Lost" filter shows the 2 builds + 1 combat loss (excludes colonized)
    const rowsAll = container.querySelectorAll("#shp-events-tbody tr");
    expect(rowsAll.length).toBe(3);
    expect(container.querySelector("#shp-events-tbody")?.textContent).toContain("hunter_z");
    expect(container.querySelector("#shp-events-tbody")?.textContent).toContain(
      "[02:380:12] Alpha Shipyard"
    );

    // Filter to Lost only
    const lostChip = container.querySelector('button[data-shp-filter="lost"]');
    expect(lostChip).not.toBeNull();
    fireEvent.click(lostChip!);
    expect(container.querySelectorAll("#shp-events-tbody tr").length).toBe(1);
    expect(container.querySelector("#shp-events-tbody")?.textContent).toContain("-2");

    // Filter to Colonized
    const colChip = container.querySelector('button[data-shp-filter="colonized"]');
    fireEvent.click(colChip!);
    expect(container.querySelectorAll("#shp-events-tbody tr").length).toBe(1);
    expect(container.querySelector("#shp-events-tbody")?.textContent).toContain("SETTLED");

    // Switch to By Ship Type subtab
    const byHullBtn = container.querySelector('button[data-shp-tab="by-ship"]');
    fireEvent.click(byHullBtn!);
    expect(container.querySelector("#shp-by-hull-tbody")?.textContent).toContain("Large transport");
    expect(container.querySelector("#shp-by-hull-tbody")?.textContent).toContain("+25");
    expect(container.querySelector("#shp-by-hull-tbody")?.textContent).toContain("-2");

    // Zero <svg> elements inside #view-ship-log
    const viewEl = container.querySelector("#view-ship-log");
    expect(viewEl?.querySelectorAll("svg").length).toBe(0);
  });
});
