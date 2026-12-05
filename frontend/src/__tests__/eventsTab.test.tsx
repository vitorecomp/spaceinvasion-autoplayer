import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, CONSOLE_PAGE_ORDER } from "../App";
import { resetConsoleStore, setConsoleStorePersistenceForTests } from "../store";
import { PAGE_TITLES, type DashboardPayload } from "../types/api";

const NOW_SEC = Math.floor(Date.now() / 1000);

function makeFullEventsDashboard(): DashboardPayload {
  return {
    ok: true,
    planner_mode: "priority",
    health: { ok: true, in_game: true, debug_port_open: true, debug_port: 9222 },
    config: {
      planner_mode: "priority",
      playstyle: "fleeter",
      full_events_mode: true,
      event_calendar_enabled: true,
    },
    state: {
      universe_id: 31,
      user_id: 103603,
      nickname: "CommanderV",
      active_planet_id: 101,
      planets: [
        { planet_id: 101, name: "Home", coords: "02:380:12", planet_type: "normal", ships: { s10: 25 } },
      ],
      active_queues: [
        { category: "fleet", name: "Event flight -> 02:381:08", finish_ts: NOW_SEC + 180, remaining_seconds: 180 },
        { category: "fleet", name: "Attack -> Spacia 02:380:04", finish_ts: NOW_SEC + 300, remaining_seconds: 300 },
        { category: "fleet", name: "Recycle -> 02:380:19", finish_ts: NOW_SEC + 240, remaining_seconds: 240 },
      ],
    },
    plan: [
      {
        priority: "P1",
        kind: "EVENT_FLIGHT",
        target_name: "02:381:11",
        wait_eta: "Ready",
        reason: "Chest hunt active",
        executable_now: true,
      },
      {
        priority: "P2",
        kind: "ATTACK",
        target_name: "Spacia 02:379:08",
        wait_eta: "1m",
        reason: "Spacia raid week",
        executable_now: false,
      },
      {
        priority: "P1",
        kind: "RECYCLE",
        target_name: "02:380:22",
        wait_eta: "Ready",
        reason: "Rubblefields event debris",
        executable_now: true,
      },
    ],
    loot_recycle_summary: {
      total_stolen: 1_250_000,
      total_recycled: 840_000,
      grand_total: 2_090_000,
      attack_count: 14,
      recycle_count: 9,
      window_hours: 24,
    },
    loot_recycle_hourly: [
      {
        hour_bucket: Math.floor(NOW_SEC / 3600) - 2,
        stolen_pig_iron: 0,
        stolen_metal: 600_000,
        stolen_kryptonite: 400_000,
        stolen_spice: 250_000,
        stolen_total: 1_250_000,
        recycled_pig_iron: 900_000,
        recycled_metal: 500_000,
        recycled_kryptonite: 200_000,
        recycled_spice: 0,
        recycled_total: 1_600_000,
        attack_count: 14,
        recycle_count: 16,
      },
    ],
    gold_shop: {
      gold_balance: 350,
      unopened_chests: 4,
      loot_batches: [1, 5],
      shop_last_seen_ts: NOW_SEC - 60,
      treasure_hunt: { count: 68, max: 700 },
      offers: [
        {
          name: "Multi-Production (24h)",
          cost: 100,
          idx: 1,
          tier: 1,
          forbidden: false,
          bought_count: 326,
          bought_orders: 41,
          bought_gold: 1630,
        },
        {
          name: "Planet Move Voucher",
          cost: 200,
          idx: 2,
          tier: 2,
          forbidden: false,
          bought_count: 0,
          bought_orders: 0,
          bought_gold: 0,
        },
      ],
    },
    christmas_event: {
      enabled: true,
      configured_hours: 2,
      due: true,
      gifts: { green: 40, blue: 22, yellow: 11, red: 5 },
      gifts_seen_ts: NOW_SEC - 45,
      shop_last_seen_ts: NOW_SEC - 120,
      faster_flights_until_ts: NOW_SEC + 1800,
      inactive_farmer_until_ts: NOW_SEC + 3600,
      gift_o_mat: {
        state: "running",
        ready_ts: NOW_SEC + 900,
        remaining_seconds: 900,
        selected_hours: 2,
        runs_completed: 6,
        last_collected_ts: NOW_SEC - 7200,
        last_reward_text: "2x Blue Gift",
      },
      treasure_hunt: { weekly_count: 9, weekly_max: 1400 },
      global_collect: { target_name: "Global Gift Tree", already_collected: 450, max_amount: 1000 },
      offers: [
        {
          tier: 2,
          tier_color: "blue",
          name: "Research Accelerator",
          cost: 10,
          idx: 1,
          bought_count: 3,
          bought_orders: 1,
          bought_cost: 900,
        },
        {
          tier: 4,
          tier_color: "red",
          name: "Spice Pack",
          cost: 2,
          idx: 2,
          bought_count: 0,
          bought_orders: 0,
          bought_cost: 0,
        },
      ],
    },
    advent_calendar: {
      enabled: true,
      calendar_present: true,
      openable_doors: [1, 2, 3, 4],
      opened_doors: [1, 2, 3],
      pending_door: 4,
      due: true,
      daily_login_bonus_present: true,
      last_opened_door: 3,
      last_opened_day: "2026-12-03",
      last_target_coords: "02:380:12",
      last_reward_text: "50,000 Spice",
      last_seen_ts: NOW_SEC - 30,
    },
    space_pass_status: {
      enabled: true,
      due: false,
      read_day: "2026-12-04",
      read_ts: NOW_SEC - 60,
      runtime: { text: "10d 05h", seconds: 86400 + 3600 },
      claim_hold: {
        held: true,
        task_name: "Spacia-Raid",
        period: "Weekly",
        latest_claim_utc: "2026-12-06T22:00Z",
        dashboard_line: "Holding Research Assistant for peak yard overlap",
      },
      tasks: [
        {
          index: 1,
          period: "Weekly",
          name: "Treasure Chests",
          description: "Open or collect 400 chests",
          done: 12,
          goal: 400,
          free_rewards: ["100 Gold"],
          vip_rewards: ["Research Assistant (24h)"],
          free_collected: false,
        },
        {
          index: 2,
          period: "Weekly",
          name: "Spacia-Raid",
          description: "Attack 100 times Spacia",
          done: 100,
          goal: 100,
          free_rewards: ["200x Free Spins"],
          vip_rewards: ["Multi Production (24h)"],
          free_collected: false,
        },
        {
          index: 3,
          period: "Weekly",
          name: "Rubblefields",
          description: "Recycle 50 rubblefields",
          done: 21,
          goal: 50,
          free_rewards: ["Merchant Assistant"],
          vip_rewards: ["Alloy Boost"],
          free_collected: true,
        },
        {
          index: 4,
          period: "Season",
          name: "Alien Attack",
          description: "Defeat 25 alien black holes",
          done: 4,
          goal: 25,
          free_rewards: ["500 Spice Boost"],
          vip_rewards: [],
          free_collected: false,
        },
      ],
    },
    alien_status: {
      window: "2026-12-04 12:00 - 2026-12-07 12:00",
      time_left: "12:00:00",
      time_left_seconds: 7200,
      last_scan_ts: NOW_SEC - 60,
      wave_active: true,
      fleet_assembled: true,
      navi_has_alien: true,
      attacks_used: 3,
      attacks_max: 20,
      emblems_looted: 45,
      emblems_max: 120,
      spice_looted: 200_000,
      spice_limit: 500_000,
      strength_current: 85_000,
      strength_start: 100_000,
      holes: [
        {
          hole_id: 901,
          galaxy: 2,
          system: 380,
          level_class: 3,
          required_power: 18_000,
          required_ships: { phoenix: 10 },
          required_ship_ids: {},
          reward_spice: 40_000,
          reward_emblems: 15,
          other_rewards: {},
          attacked: false,
        },
      ],
      blocked_classes: { "5": NOW_SEC + 3600 },
      class_verdicts: {
        "3": { verdict: "eligible", ts: NOW_SEC - 60 },
      },
      assembled_ships: [{ ship_id: 1, name: "Phoenix", remaining: 40, start: 50 }],
    },
    universe_status: {
      day: "2026-12-04",
      read_ts: NOW_SEC - 120,
      event_calendar: {
        active_event: "treasure_chests",
        active_name: "Treasure Chests",
        has_boost: true,
        entries: [
          {
            slug: "treasure_chests",
            name: "Treasure Chests",
            start_date: "2026-12-01",
            end_date: "2026-12-07",
            active: true,
            boost: true,
          },
          {
            slug: "spacia_raid",
            name: "Spacia-Raid",
            start_date: "2026-12-02",
            end_date: "2026-12-08",
            active: true,
            boost: false,
          },
          {
            slug: "rubblefields",
            name: "Rubblefields",
            start_date: "2026-12-09",
            end_date: "2026-12-15",
            active: false,
            boost: false,
          },
        ],
        special_events: [
          {
            key: "pioneer-path",
            name: "Pioneer Path",
            start_date: "2026-12-01",
            end_date: "2026-12-10",
            dates_text: "2026-12-01 to 2026-12-10",
            active: true,
            boost: false,
          },
        ],
      },
    },
    transmitter_status: {
      today_day_key: "2026-12-04",
      due: true,
      daily_bonus_available: true,
      login_streak_day: 6,
      yield_multiplier: 3,
      best_14d_multiplier: 5,
      free_spins_remaining: 42,
      held_spins: 30,
      spendable_spins: 12,
      activations_today: 2,
      daily_spin_cap: 15,
      latest_reward: "2x Metal Production",
      streak_multiplier_history: [{ day: "2026-12-04", multiplier: 3 }],
    },
  } as unknown as DashboardPayload;
}

let dispatchedCommands: Array<Record<string, unknown>> = [];

describe("Events Progress view (#view-events)", () => {
  beforeEach(() => {
    dispatchedCommands = [];
    setConsoleStorePersistenceForTests(false);
    resetConsoleStore({ clearStorage: true });
    vi.restoreAllMocks();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u === "/command" && typeof init?.body === "string") {
          dispatchedCommands.push(JSON.parse(init.body) as Record<string, unknown>);
          return new Response(
            JSON.stringify({
              ok: true,
              command: "navigate",
              action: "internalGoldShop",
              allowed_by: "allowlist",
              html_bytes: 2048,
            }),
            {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }
          );
        }
        if (u.startsWith("/dashboard")) {
          return new Response(JSON.stringify(makeFullEventsDashboard()), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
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
    setConsoleStorePersistenceForTests(false);
    resetConsoleStore({ clearStorage: true });
  });

  it("registers events in CONSOLE_PAGE_ORDER, PAGE_TITLES, and AppSidebar EVT nav item without nav badges", async () => {
    const agIdx = CONSOLE_PAGE_ORDER.indexOf("action-graph");
    const evtIdx = CONSOLE_PAGE_ORDER.indexOf("events");
    const rnkIdx = CONSOLE_PAGE_ORDER.indexOf("ranking");
    expect(evtIdx).toBeGreaterThan(agIdx);
    expect(evtIdx).toBeLessThan(rnkIdx);
    expect(PAGE_TITLES.events).toBe("OPS // EVENTS PROGRESS");

    const { container } = render(<App disableInitialFetch={true} />);
    resetConsoleStore({ clearStorage: false });
    const sidebar = container.querySelector("#app-sidebar") as HTMLElement;
    const navBtn = sidebar.querySelector('button.sidebar-link[data-page="events"]') as HTMLButtonElement;
    expect(navBtn).not.toBeNull();
    expect(navBtn.textContent).toContain("EVT");
    expect(navBtn.textContent).toContain("Events Progress");
    expect(sidebar.querySelector("#nav-evt-badge")).toBeNull();
    expect(sidebar.querySelectorAll(".sidebar-nav .nav-badge")).toHaveLength(0);

    fireEvent.click(navBtn);
    await waitFor(() => {
      expect(container.querySelector("#view-events")).not.toBeNull();
    });
    expect(container.querySelector("#hud-page-title")?.textContent).toBe("OPS // EVENTS PROGRESS");
  });

  it("renders all 8 event tabs, live metrics/grids/tables, zero SVGs, and unique ids", async () => {
    const { container } = render(<App />);

    await waitFor(() => {
      expect(container.querySelector("#api-status-text")?.textContent).toContain("ONLINE");
    });

    const sidebar = container.querySelector("#app-sidebar") as HTMLElement;
    expect(sidebar.querySelector("#nav-evt-badge")).toBeNull();
    expect(sidebar.querySelector("#special-events-strip")).toBeNull();
    expect(sidebar.querySelectorAll(".sidebar-nav .nav-badge")).toHaveLength(0);

    fireEvent.click(container.querySelector('button.sidebar-link[data-page="events"]') as HTMLButtonElement);
    await waitFor(() => {
      const viewEv = container.querySelector("#view-events");
      expect(viewEv).not.toBeNull();
      expect(viewEv?.querySelector("#events-full-mode-badge")?.textContent).toContain(
        "Full Events Mode: ON"
      );
    });

    const view = container.querySelector("#view-events") as HTMLElement;
    expect(view.querySelectorAll("svg")).toHaveLength(0);
    expect(view.querySelector("#events-full-mode-badge")?.textContent).toContain("Full Events Mode: ON");

    // Verify zero literal '>' inside any HTML attribute value and unique ids
    const allIds = Array.from(view.querySelectorAll("[id]")).map((el) => el.id);
    expect(new Set(allIds).size).toBe(allIds.length);
    for (const el of Array.from(view.querySelectorAll("*"))) {
      for (const attr of Array.from(el.attributes)) {
        expect(attr.value).not.toContain(">");
      }
    }

    // 1. Treasure Chests tab + Inspect Gold Shop command contract + Bought column
    expect(view.querySelector("#events-pane-treasure_chests")).not.toBeNull();
    expect(view.textContent).toContain("68/700");
    expect(view.textContent).toContain("FORBIDDEN");
    expect(view.textContent).toContain("Planet Move Voucher");
    expect(view.querySelector("#events-gold-offers-table")?.textContent).toContain("326 (41\u00d7)");
    const inspectBtn = view.querySelector("#btn-events-inspect-gold-shop") as HTMLButtonElement;
    expect(inspectBtn).not.toBeNull();
    fireEvent.click(inspectBtn);
    await waitFor(() => {
      expect(dispatchedCommands).toContainEqual({
        command: "navigate",
        action: "internalGoldShop",
      });
    });

    // 2. Christmas tab + simultaneous active buffs + Bought column
    fireEvent.click(view.querySelector("#events-tab-christmas") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-christmas")).not.toBeNull();
    expect(view.textContent).toContain("9/1,400");
    expect(view.textContent).toContain("Global Gift Tree");
    expect(view.textContent).toContain("Research Accelerator");
    expect(view.querySelector("#events-xmas-offers-table")?.textContent).toContain("3 (1\u00d7)");
    expect(view.textContent).toContain("Flights ");
    expect(view.textContent).toContain("Farmer ");
    expect(view.textContent).toContain(" · ");

    // 3. Advent 24-door grid tab
    fireEvent.click(view.querySelector("#events-tab-advent") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-advent")).not.toBeNull();
    expect(view.textContent).toContain("3/24 doors");
    const doorCells = Array.from(view.querySelectorAll("#events-advent-door-grid .ev-door-cell"));
    expect(doorCells).toHaveLength(24);
    expect(doorCells[0].classList.contains("is-open")).toBe(true);
    expect(doorCells[2].classList.contains("is-open")).toBe(true);
    expect(doorCells[3].classList.contains("is-ready")).toBe(true);
    expect(doorCells[4].classList.contains("is-locked")).toBe(true);
    expect(view.textContent).toContain("50,000 Spice");

    // 4. Space Pass tab
    fireEvent.click(view.querySelector("#events-tab-space_pass") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-space_pass")).not.toBeNull();
    expect(view.textContent).toContain("12/400");
    expect(view.textContent).toContain("Holding Research Assistant for peak yard overlap");
    expect(view.textContent).toContain("CLAIMED");
    expect(view.textContent).toContain("DONE");

    // 5. Alien Waves tab
    fireEvent.click(view.querySelector("#events-tab-alien") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-alien")).not.toBeNull();
    expect(view.textContent).toContain("3/20");
    expect(view.textContent).toContain("45/120");
    expect(view.textContent).toContain("#901");
    expect(view.textContent).toContain("Phoenix");

    // 6. Spacia-Raid tab
    fireEvent.click(view.querySelector("#events-tab-spacia_raid") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-spacia_raid")).not.toBeNull();
    expect(view.textContent).toContain("100/100");
    expect(view.textContent).toContain("Spacia 02:379:08");

    // 7. Rubblefields tab
    fireEvent.click(view.querySelector("#events-tab-rubblefields") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-rubblefields")).not.toBeNull();
    expect(view.textContent).toContain("21/50");
    expect(view.textContent).toContain("1,600,000");

    // 8. Special & Calendar tab + Open Tab jump button
    fireEvent.click(view.querySelector("#events-tab-special") as HTMLButtonElement);
    expect(view.querySelector("#events-pane-special")).not.toBeNull();
    expect(view.textContent).toContain("Pioneer Path");
    expect(view.textContent).toContain("Day 6");
    expect(view.textContent).toContain("42 / 30 / 12");
    expect(view.textContent).toContain("2x Metal Production");

    const jumpButtons = Array.from(
      view.querySelectorAll("#events-calendar-schedule-table button")
    ) as HTMLButtonElement[];
    expect(jumpButtons.length).toBeGreaterThanOrEqual(2);
    fireEvent.click(jumpButtons[1]);
    expect(view.querySelector("#events-pane-spacia_raid")).not.toBeNull();
  });

  it("handles empty or unpopulated dashboard state cleanly on every tab", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: true, config: { full_events_mode: false } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );

    const { container } = render(<App disableInitialFetch={true} />);
    fireEvent.click(container.querySelector('button.sidebar-link[data-page="events"]') as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#view-events")).not.toBeNull();
    });
    const view = container.querySelector("#view-events") as HTMLElement;
    expect(view.querySelector("#events-active-summary")?.textContent).toBe("0 active events");

    for (const tabBtn of Array.from(view.querySelectorAll("#events-tab-bar [role='tab']"))) {
      fireEvent.click(tabBtn);
      expect(view.querySelector("[role='tabpanel']")).not.toBeNull();
    }
  });
});
