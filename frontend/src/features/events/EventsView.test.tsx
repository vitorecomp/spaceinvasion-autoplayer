import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EventsView } from "./EventsView";
import {
  SeededConsole,
  createBaseDashboard,
  installMockFetch,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";

describe("EventsView offer purchase history columns (Gold Market & Christmas Shop)", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("renders Bought column, counts/orders formatting, tooltips, and header totals on both shop tables", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dash = createBaseDashboard({
      gold_shop: {
        gold_balance: 500,
        unopened_chests: 4,
        loot_batches: [1, 5],
        shop_last_seen_ts: nowSec - 60,
        treasure_hunt: { count: 68, max: 700 },
        offers: [
          {
            name: "Int. Transmitter Free Game",
            cost: 5,
            idx: 1,
            tier: 1,
            forbidden: false,
            bought_count: 326,
            bought_orders: 41,
            bought_gold: 1630,
          },
          {
            name: "4h Research Cut",
            cost: 10,
            idx: 2,
            tier: 1,
            forbidden: false,
            bought_count: 2,
            bought_orders: 2,
            bought_gold: 20,
          },
          {
            name: "Metal Pack",
            cost: 25,
            idx: 3,
            tier: 1,
            forbidden: false,
            bought_count: 0,
            bought_orders: 0,
            bought_gold: 0,
          },
          {
            name: "Planet Move Voucher",
            cost: 200,
            idx: 9,
            tier: 2,
            forbidden: true,
            bought_count: 99,
            bought_orders: 5,
            bought_gold: 999,
          },
        ],
      },
      christmas_event: {
        enabled: true,
        configured_hours: 2,
        due: false,
        gifts: { green: 1200, blue: 400, yellow: 20, red: 5 },
        gifts_seen_ts: nowSec - 45,
        shop_last_seen_ts: nowSec - 90,
        gift_o_mat: {
          state: "idle",
          runs_completed: 2,
        },
        treasure_hunt: { weekly_count: 4, weekly_max: 1400 },
        global_collect: { target_name: "Global Gift Tree", already_collected: 100, max_amount: 1000 },
        offers: [
          {
            tier: 1,
            tier_color: "green",
            name: "4h Research Reduction",
            cost: 300,
            idx: 4,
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
    });
    installMockFetch({ getDashboard: () => dash });

    const { container } = render(
      <SeededConsole page="events" dashboard={dash}>
        <EventsView />
      </SeededConsole>
    );

    fireEvent.click(container.querySelector("#events-tab-treasure_chests") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#events-gold-offers-table")).not.toBeNull();
    });

    const goldTable = container.querySelector("#events-gold-offers-table") as HTMLTableElement;
    const goldHeaders = Array.from(goldTable.querySelectorAll("thead th")).map((th) => th.textContent?.trim());
    expect(goldHeaders).toEqual(["Name", "Gold Cost", "Affordable", "Bought", "Policy"]);

    const goldCardHead = goldTable.closest("section.ev-card")?.querySelector(".ev-card-head .module-meta");
    expect(goldCardHead?.textContent?.trim()).toBe("4 offer(s) · 328 bought (1,650 Gold)");

    const goldRows = Array.from(goldTable.querySelectorAll("tbody tr"));
    expect(goldRows).toHaveLength(4);
    const goldBoughtCells = goldRows.map((row) => row.querySelectorAll("td")[3] as HTMLTableCellElement);
    expect(goldBoughtCells.map((td) => td.textContent?.trim())).toEqual([
      "326 (41\u00d7)",
      "2",
      "0",
      "—",
    ]);
    expect(goldBoughtCells[0].getAttribute("title")).toBe(
      "326 item(s) bought across 41 purchase(s) · 1,630 Gold spent"
    );
    expect(goldBoughtCells[1].getAttribute("title")).toBe(
      "2 item(s) bought across 2 purchase(s) · 20 Gold spent"
    );
    expect(goldBoughtCells[3].getAttribute("title")).toBe("Forbidden offer — purchases blocked");

    // Switch to Christmas tab and verify Christmas Shop Offers table
    fireEvent.click(container.querySelector("#events-tab-christmas") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#events-xmas-offers-table")).not.toBeNull();
    });

    const xmasTable = container.querySelector("#events-xmas-offers-table") as HTMLTableElement;
    const xmasHeaders = Array.from(xmasTable.querySelectorAll("thead th")).map((th) => th.textContent?.trim());
    expect(xmasHeaders).toEqual(["Tier / Color", "Offer", "Cost", "Affordable / Stock", "Bought"]);

    const xmasCardHead = xmasTable.closest("section.ev-card")?.querySelector(".ev-card-head .module-meta");
    expect(xmasCardHead?.textContent?.trim()).toBe("2 offer(s) · 3 bought");

    const xmasRows = Array.from(xmasTable.querySelectorAll("tbody tr"));
    expect(xmasRows).toHaveLength(2);
    const xmasBoughtCells = xmasRows.map((row) => row.querySelectorAll("td")[4] as HTMLTableCellElement);
    expect(xmasBoughtCells.map((td) => td.textContent?.trim())).toEqual(["3 (1\u00d7)", "0"]);
    expect(xmasBoughtCells[0].getAttribute("title")).toBe(
      "3 item(s) bought across 1 purchase(s) · 900 green gift(s) spent"
    );
  });

  it("omits bought totals in offer headers when zero items have been bought", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const dashZero = createBaseDashboard({
      gold_shop: {
        gold_balance: 100,
        shop_last_seen_ts: nowSec - 30,
        offers: [{ name: "Metal Pack", cost: 25, idx: 1, tier: 1, forbidden: false }],
      },
      christmas_event: {
        enabled: true,
        offers: [{ tier: 4, tier_color: "red", name: "Spice Pack", cost: 2, idx: 2 }],
      },
    });
    installMockFetch({ getDashboard: () => dashZero });

    const { container } = render(
      <SeededConsole page="events" dashboard={dashZero}>
        <EventsView />
      </SeededConsole>
    );

    fireEvent.click(container.querySelector("#events-tab-treasure_chests") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#events-gold-offers-table")).not.toBeNull();
    });
    const goldHead = container
      .querySelector("#events-gold-offers-table")
      ?.closest("section.ev-card")
      ?.querySelector(".ev-card-head .module-meta");
    expect(goldHead?.textContent?.trim()).toBe("1 offer(s)");

    fireEvent.click(container.querySelector("#events-tab-christmas") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#events-xmas-offers-table")).not.toBeNull();
    });
    const xmasHead = container
      .querySelector("#events-xmas-offers-table")
      ?.closest("section.ev-card")
      ?.querySelector(".ev-card-head .module-meta");
    expect(xmasHead?.textContent?.trim()).toBe("1 offer(s)");
  });
});
