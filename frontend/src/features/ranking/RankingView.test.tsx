import React from "react";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RankingView } from "./RankingView";
import {
  SeededConsole,
  createBaseDashboard,
  resetConsoleTestEnv,
} from "../../test/consoleTestHelpers";

function makeLockedProgressionFixture() {
  const daily = [
    {
      key: "2026-12-03",
      label: "Dec 03",
      short_label: "Dec 03",
      start_day: "2026-12-03",
      end_day: "2026-12-03",
      offset: -2,
      kind: "past",
      actual_points: 4_750_000,
      actual_delta: 45_000,
      actual_rank: 312,
      rank_delta: 2,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: "AZ 10",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: 45_000,
      est_rank: 312,
      planets: 8,
    },
    {
      key: "2026-12-04",
      label: "Dec 04",
      short_label: "Dec 04",
      start_day: "2026-12-04",
      end_day: "2026-12-04",
      offset: -1,
      kind: "past",
      actual_points: 4_800_000,
      actual_delta: 50_000,
      actual_rank: 310,
      rank_delta: 2,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: "AZ 10",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: 50_000,
      est_rank: 310,
      planets: 8,
    },
    {
      key: "2026-12-05",
      label: "Today (Dec 05)",
      short_label: "TODAY",
      start_day: "2026-12-05",
      end_day: "2026-12-05",
      offset: 0,
      kind: "current",
      actual_points: 4_850_000,
      actual_delta: 50_000,
      actual_rank: 308,
      rank_delta: 2,
      steady_points: 4_850_000,
      steady_delta: 0,
      compound_points: 4_850_000,
      compound_delta: 0,
      az_label: "AZ 10",
      steady_az: "AZ 10",
      speedup_factor: 20,
      pts_per_day: 50_000,
      est_rank: 308,
      planets: 8,
    },
  ];
  for (let d = 1; d <= 364; d += 1) {
    const sp = 4_850_000 + d * 50_000;
    const cp = 4_850_000 + d * 85_000;
    daily.push({
      key: `d+${d}`,
      label: `Day +${d}`,
      short_label: `+${d}d`,
      start_day: "2026-12-06",
      end_day: "2026-12-06",
      offset: d,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: 50_000,
      compound_points: cp,
      compound_delta: 85_000,
      az_label: cp >= 20_000_000 ? "AZ 13" : cp >= 10_000_000 ? "AZ 12" : "AZ 11",
      steady_az: sp >= 10_000_000 ? "AZ 12" : "AZ 11",
      speedup_factor: d > 180 ? 10 : 20,
      pts_per_day: 85_000,
      est_rank: Math.max(1, 308 - Math.floor(d / 3)),
      planets: null,
    });
  }

  const weekly = [
    {
      key: "2026-W47",
      label: "W47 · Nov 16–Nov 22",
      short_label: "W47",
      start_day: "2026-11-16",
      end_day: "2026-11-22",
      offset: -2,
      kind: "past",
      actual_points: 4_150_000,
      actual_delta: 310_000,
      actual_rank: 335,
      rank_delta: 11,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: "AZ 10",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: 44_285,
      est_rank: 335,
      planets: 8,
    },
    {
      key: "2026-W48",
      label: "W48 · Nov 23–Nov 29",
      short_label: "W48",
      start_day: "2026-11-23",
      end_day: "2026-11-29",
      offset: -1,
      kind: "past",
      actual_points: 4_500_000,
      actual_delta: 350_000,
      actual_rank: 320,
      rank_delta: 15,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: "AZ 10",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: 50_000,
      est_rank: 320,
      planets: 8,
    },
    {
      key: "2026-W49",
      label: "W49 · Nov 30–Dec 06 (NOW)",
      short_label: "W49",
      start_day: "2026-11-30",
      end_day: "2026-12-06",
      offset: 0,
      kind: "current",
      actual_points: 4_850_000,
      actual_delta: 350_000,
      actual_rank: 308,
      rank_delta: 12,
      steady_points: 4_850_000,
      steady_delta: 0,
      compound_points: 4_850_000,
      compound_delta: 0,
      az_label: "AZ 10",
      steady_az: "AZ 10",
      speedup_factor: 20,
      pts_per_day: 50_000,
      est_rank: 308,
      planets: 8,
    },
  ];
  for (let w = 1; w <= 52; w += 1) {
    const sp = 4_850_000 + w * 350_000;
    const cp = 4_850_000 + w * 600_000;
    weekly.push({
      key: `2027-W+${w}`,
      label: `W+${w} Forecast`,
      short_label: `W+${w}`,
      start_day: "2027-01-01",
      end_day: "2027-01-07",
      offset: w,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: 350_000,
      compound_points: cp,
      compound_delta: 600_000,
      az_label: cp >= 20_000_000 ? "AZ 13" : cp >= 10_000_000 ? "AZ 12" : "AZ 11",
      steady_az: sp >= 10_000_000 ? "AZ 12" : "AZ 11",
      speedup_factor: w >= 30 ? 10 : 20,
      pts_per_day: 85_714,
      est_rank: Math.max(1, 308 - w * 4),
      planets: null,
    });
  }

  const monthly = [
    {
      key: "2026-11",
      label: "Nov 2026",
      short_label: "Nov '26",
      start_day: "2026-11-01",
      end_day: "2026-11-30",
      offset: -1,
      kind: "past",
      actual_points: 4_500_000,
      actual_delta: 1_100_000,
      actual_rank: 320,
      rank_delta: 25,
      steady_points: null,
      steady_delta: null,
      compound_points: null,
      compound_delta: null,
      az_label: "AZ 10",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: 36_667,
      est_rank: 320,
      planets: 8,
    },
    {
      key: "2026-12",
      label: "Dec 2026 (NOW)",
      short_label: "Dec '26",
      start_day: "2026-12-01",
      end_day: "2026-12-31",
      offset: 0,
      kind: "current",
      actual_points: 4_850_000,
      actual_delta: 350_000,
      actual_rank: 308,
      rank_delta: 12,
      steady_points: 4_850_000,
      steady_delta: 0,
      compound_points: 4_850_000,
      compound_delta: 0,
      az_label: "AZ 10",
      steady_az: "AZ 10",
      speedup_factor: 20,
      pts_per_day: 50_000,
      est_rank: 308,
      planets: 8,
    },
  ];
  for (let m = 1; m <= 12; m += 1) {
    const sp = 4_850_000 + m * 1_500_000;
    const cp = 4_850_000 + m * 2_600_000;
    monthly.push({
      key: `2027-M+${m}`,
      label: `Month +${m}`,
      short_label: `+${m}m`,
      start_day: "2027-01-01",
      end_day: "2027-01-31",
      offset: m,
      kind: "future",
      actual_points: null,
      actual_delta: null,
      actual_rank: null,
      rank_delta: null,
      steady_points: sp,
      steady_delta: 1_500_000,
      compound_points: cp,
      compound_delta: 2_600_000,
      az_label: cp >= 20_000_000 ? "AZ 13" : "AZ 12",
      steady_az: "AZ 12",
      speedup_factor: m >= 8 ? 10 : 20,
      pts_per_day: 86_667,
      est_rank: Math.max(1, 308 - m * 18),
      planets: null,
    });
  }

  return {
    summary: {
      first_observed_ts: 1_763_251_200,
      now_ts: 1_764_892_800,
      observed_days: 3,
      observed_weeks: 3,
      observed_months: 2,
      forecast_days: 364,
      forecast_weeks: 52,
      forecast_months: 12,
      baseline_points: 4_850_000,
      steady_pts_per_hr: 2083.33,
      observed_pts_per_hr_7d: 2100.0,
      speedup_factor: 20,
      speed_bonus_modeled: true,
      w42_steady_points: 19_550_000,
      w42_compound_points: 30_050_000,
      w42_steady_az: "AZ 12",
      w42_compound_az: "AZ 13",
      w52_steady_points: 23_050_000,
      w52_compound_points: 36_050_000,
      w52_steady_az: "AZ 13",
      w52_compound_az: "AZ 13",
    },
    daily,
    weekly,
    monthly,
    long_horizons: [
      {
        key: "14d",
        label: "+2 Weeks",
        days: 14,
        date_utc: "2026-12-19",
        steady_points: 5_550_000,
        steady_delta: 700_000,
        steady_az: "AZ 11",
        compound_points: 6_050_000,
        compound_delta: 1_200_000,
        compound_az: "AZ 11",
        compound_speedup: 20,
      },
      {
        key: "294d",
        label: "+42 Weeks",
        days: 294,
        date_utc: "2027-09-25",
        steady_points: 19_550_000,
        steady_delta: 14_700_000,
        steady_az: "AZ 12",
        compound_points: 30_050_000,
        compound_delta: 25_200_000,
        compound_az: "AZ 13",
        compound_speedup: 10,
      },
    ],
    az_ladder: [
      {
        zone: 11,
        label: "AZ 11",
        target_points: 5_000_000,
        missing_points: 150_000,
        progress_pct: 94.0,
        steady_eta: "3d",
        steady_date: "2026-12-08",
        compound_eta: "2d",
        compound_date: "2026-12-07",
      },
      {
        zone: 20,
        label: "AZ 20",
        target_points: 5_000_000_000,
        missing_points: 4_995_150_000,
        progress_pct: 0,
        steady_eta: "—",
        steady_date: null,
        compound_eta: "—",
        compound_date: null,
      },
    ],
  };
}

describe("RankingView sign formatting, extreme/NaN sample resilience, tabs, and progression seeking", () => {
  beforeEach(() => {
    resetConsoleTestEnv();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetConsoleTestEnv();
  });

  it("formats negative, zero, and sub-threshold ranking rates without double signs or '-0.0'", async () => {
    const dashNeg = createBaseDashboard({
      ranking: {
        current: {
          server_rank: 200,
          server_points: 5000,
          estimated_points: -0.01,
          buildings_points: 3000,
          research_points: 1000,
          spice_value: 20000,
          newbie_protected: true,
          attack_zone: { label: "AZ 3", range_text: "2,000 - 5,000" },
        },
        rates: {
          pts_per_hr_steady: -1.5,
          net_resources_per_hr: -500,
          speedup_factor: 5,
        },
        horizons: [],
        milestones: [],
        observed_trend: {
          sample_count: 4,
          delta_points: -12,
          observed_pts_per_hr: -0.5,
          elapsed_hours: 24,
          rank_climbed: 0,
          samples: [
            { estimated_points: 5012 },
            { estimated_points: 5000 },
          ],
        },
      },
    });

    const { container, unmount } = render(
      <SeededConsole page="ranking" dashboard={dashNeg}>
        <RankingView />
      </SeededConsole>
    );

    await waitFor(() => {
      expect(container.querySelector("#rnk-rate-hr")?.textContent).toBe("-1.50 pts/hr");
    });

    const estPtsText = container.querySelector("#rnk-est-pts")?.textContent || "";
    expect(estPtsText.startsWith("~0.0")).toBe(true);
    expect(estPtsText).not.toContain("-0.0");

    const obsRateText = container.querySelector("#rnk-observed-rate")?.textContent || "";
    expect(obsRateText).toContain("-0.5 pts/hr observed");

    const obsSummary = container.querySelector("#rnk-observed-summary")?.textContent || "";
    expect(obsSummary).not.toContain("+-");
    expect(obsSummary).not.toContain("climbed +0");

    unmount();

    // Zero / sub-threshold negative steady rate renders "+0.00 pts/hr"
    const dashZero = createBaseDashboard({
      ranking: {
        ...dashNeg.ranking,
        rates: {
          pts_per_hr_steady: -0.001,
          net_resources_per_hr: 0,
          speedup_factor: 5,
        },
      },
    });

    const zeroView = render(
      <SeededConsole page="ranking" dashboard={dashZero}>
        <RankingView />
      </SeededConsole>
    );
    await waitFor(() => {
      expect(zeroView.container.querySelector("#rnk-rate-hr")?.textContent).toBe("+0.00 pts/hr");
    });
  });

  it("renders #rnk-chart SVG cleanly without NaN or Infinity when rank history contains extreme/non-finite points", async () => {
    const dashExtreme = createBaseDashboard({
      ranking: {
        current: {
          server_rank: 1,
          server_points: Number.POSITIVE_INFINITY,
          estimated_points: Number.NaN,
          buildings_points: 1000,
          research_points: 500,
          spice_value: Number.NaN,
          newbie_protected: false,
          attack_zone: { label: "AZ 10", range_text: "Top" },
        },
        rates: {
          pts_per_hr_steady: Number.NaN,
          net_resources_per_hr: Number.POSITIVE_INFINITY,
          speedup_factor: 5,
        },
        horizons: [],
        milestones: [],
        observed_trend: {
          sample_count: 3,
          delta_points: Number.NaN,
          observed_pts_per_hr: Number.NaN,
          elapsed_hours: 2,
          rank_climbed: 0,
          samples: [
            { estimated_points: 1000 },
            { estimated_points: Number.NaN },
            { estimated_points: 1500 },
          ],
        },
      },
    });

    const { container } = render(
      <SeededConsole page="ranking" dashboard={dashExtreme}>
        <RankingView />
      </SeededConsole>
    );

    await waitFor(() => {
      const svg = container.querySelector("#rnk-chart");
      expect(svg).not.toBeNull();
      expect(svg!.children.length).toBeGreaterThanOrEqual(1);
    });

    const text = container.textContent || "";
    expect(text).not.toContain("NaN");
    expect(text).not.toContain("Infinity");
    expect(text).not.toContain("∞");

    const svgHtml = container.querySelector("#rnk-chart")!.outerHTML;
    expect(svgHtml).not.toContain("NaN");
    expect(svgHtml).not.toContain("Infinity");
  });

  it("renders #rnk-watch-table rows with points, daily gains, and pass dates when Rank Watch tab is clicked", async () => {
    const dashWatch = createBaseDashboard({
      ranking: {
        current: {
          server_rank: 150,
          server_points: 10000,
          estimated_points: 10000,
          buildings_points: 6000,
          research_points: 2000,
          spice_value: 50000,
          newbie_protected: false,
          attack_zone: { label: "AZ 3", range_text: "5,000 - 25,000" },
        },
        rates: {
          pts_per_hr_steady: 50,
          net_resources_per_hr: 100000,
          speedup_factor: 5,
        },
        horizons: [],
        milestones: [],
        observed_trend: {
          sample_count: 2,
          delta_points: 2000,
          observed_pts_per_hr: 83.3,
          elapsed_hours: 24,
          rank_climbed: 1,
          samples: [],
        },
        rank_watch: {
          our_rank: 150,
          our_points: 10000,
          our_gain_per_day: 2000,
          observed_days: 2,
          targets: [
            {
              rank: 1,
              group: "benchmark",
              name: "Leader",
              alliance: "TOP",
              points: 100000,
              gain_per_day: 3000,
              pass_date: "never at this pace",
              days_to_pass: null,
            },
            {
              rank: 149,
              group: "ahead",
              name: "Neighbor",
              alliance: "",
              points: 12000,
              gain_per_day: 1000,
              pass_date: "2026-12-01",
              days_to_pass: 2,
            },
          ],
        },
      },
    });

    const { container } = render(
      <SeededConsole page="ranking" dashboard={dashWatch}>
        <RankingView />
      </SeededConsole>
    );

    const watchTabBtn = container.querySelector("#ranking-tab-watch") as HTMLButtonElement;
    expect(watchTabBtn).not.toBeNull();
    fireEvent.click(watchTabBtn);

    await waitFor(() => {
      expect(container.querySelector("#rnk-watch-tbody")?.textContent).toContain("Leader");
    });

    const watchTxt = container.querySelector("#rnk-watch-tbody")?.textContent || "";
    expect(watchTxt).toContain("100,000");
    expect(watchTxt).toContain("+3,000/d");
    expect(watchTxt).toContain("never at this pace");
    expect(watchTxt).toContain("Neighbor");
    expect(watchTxt).toContain("2026-12-01");
    expect(container.querySelector("#rnk-watch-meta")?.textContent).toContain("+2,000/d");
  });

  it("supports Week (42w+ default), Day/Month granularity, Linear/Log scale, seeking across chart/table, and all 4 tabs", async () => {
    const dashRich = createBaseDashboard({
      ranking: {
        current: {
          server_rank: 308,
          server_points: 4_850_000,
          estimated_points: 4_849_500,
          buildings_points: 3_000_000,
          research_points: 1_200_000,
          spice_value: 25_000_000,
          newbie_protected: false,
          attack_zone: { label: "AZ 10", range_text: "2,500,000 - 5,000,000" },
        },
        rates: {
          pts_per_hr_steady: 2083.33,
          net_resources_per_hr: 4_166_660,
          speedup_factor: 20,
        },
        horizons: [
          {
            key: "24h",
            label: "+24 Hours",
            hours: 24,
            steady_points: 4_900_000,
            steady_delta: 50_000,
            steady_az: "AZ 10",
            compound_points: 4_920_000,
            compound_delta: 70_000,
            compound_az: "AZ 10",
          },
        ],
        milestones: [],
        observed_trend: {
          sample_count: 14,
          delta_points: 100_000,
          observed_pts_per_hr: 2083.3,
          elapsed_hours: 48,
          rank_climbed: 4,
          samples: [
            { estimated_points: 4_750_000 },
            { estimated_points: 4_850_000 },
          ],
        },
        rank_watch: {
          our_rank: 308,
          our_points: 4_850_000,
          our_gain_per_day: 50_000,
          observed_days: 14,
          targets: [
            {
              rank: 307,
              group: "ahead",
              name: "RivalOne",
              alliance: "ALLY",
              points: 4_900_000,
              gain_per_day: 25_000,
              pass_date: "2026-12-07",
              days_to_pass: 2,
            },
          ],
        },
        progression: makeLockedProgressionFixture(),
      },
      universe_research_max: [
        {
          research_id: 1,
          research_key: "r1",
          slug: "mining_technology",
          name: "Mining technology",
          own_level: 14,
          universe_max_level: 16,
          gap_to_max: 2,
          holder: "TopMiner",
          holder_coords: "01:100:05",
          catalog_max_level: 30,
          updated_ts: 1_764_892_800,
        },
      ],
    });

    const { container } = render(
      <SeededConsole page="ranking" dashboard={dashRich}>
        <RankingView />
      </SeededConsole>
    );

    // Default tab is Progression & Forecast with Week + 42w active (2 past + NOW + 42 future = 45 periods)
    await waitFor(() => {
      expect(
        container.querySelector("#ranking-tab-progression")?.getAttribute("aria-selected")
      ).toBe("true");
    });
    expect(container.querySelector("#btn-rnk-gran-week")?.classList.contains("active")).toBe(true);
    expect(container.querySelector("#btn-rnk-horizon-42")?.classList.contains("active")).toBe(true);
    expect(container.querySelector("#rnk-seek-position")?.textContent).toBe("3 / 45");
    expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W49");
    expect(container.querySelector("#rnk-chart")?.innerHTML).toContain("TODAY");

    // Step Next & Prev cleanly
    fireEvent.click(container.querySelector("#btn-rnk-seek-next") as HTMLButtonElement);
    expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W+1 Forecast");
    expect(container.querySelector(".rnk-row-selected")?.getAttribute("data-bucket-key")).toBe(
      "2027-W+1"
    );

    fireEvent.click(container.querySelector("#btn-rnk-seek-prev") as HTMLButtonElement);
    fireEvent.click(container.querySelector("#btn-rnk-seek-prev") as HTMLButtonElement);
    expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W48");
    expect(container.querySelector("#rnk-inspector-strip")?.textContent).toContain("PAST");

    // Seek via slider past page 1 (index 35 -> W+33) auto-syncs pagination to Page 2
    const slider = container.querySelector("#rnk-seek-slider") as HTMLInputElement;
    fireEvent.change(slider, { target: { value: "35" } });
    await waitFor(() => {
      expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W+33");
      expect(container.querySelector(".rnk-row-selected")?.getAttribute("data-bucket-key")).toBe(
        "2027-W+33"
      );
    });

    // Click Today button jumps back to W49 on Page 1
    fireEvent.click(container.querySelector("#btn-rnk-seek-today") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W49");
    });

    // Click a table row seeks inspector
    const w48Row = container.querySelector('tr[data-bucket-key="2026-W48"]') as HTMLTableRowElement;
    expect(w48Row).not.toBeNull();
    fireEvent.click(w48Row);
    expect(container.querySelector("#rnk-inspector-label")?.textContent).toContain("W48");

    // Toggle Log scale & switch Day and Month granularity
    fireEvent.click(container.querySelector("#btn-rnk-scale-log") as HTMLButtonElement);
    expect(container.querySelector("#btn-rnk-scale-log")?.classList.contains("active")).toBe(true);
    expect(container.querySelector("#rnk-chart")?.outerHTML).not.toContain("NaN");

    fireEvent.click(container.querySelector("#btn-rnk-gran-day") as HTMLButtonElement);
    expect(container.querySelector("#btn-rnk-horizon-294")?.classList.contains("active")).toBe(true);
    expect(container.querySelector("#rnk-seek-position")?.textContent).toContain("/ 297");

    fireEvent.click(container.querySelector("#btn-rnk-gran-month") as HTMLButtonElement);
    expect(container.querySelector("#btn-rnk-horizon-12")?.classList.contains("active")).toBe(true);
    expect(container.querySelector("#rnk-seek-position")?.textContent).toContain("/ 14");

    // Switch to Milestones & Horizons tab
    fireEvent.click(container.querySelector("#ranking-tab-milestones") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#rnk-long-horizons-tbody")?.textContent).toContain("+42 Weeks");
    });
    expect(container.querySelector("#rnk-horizons-tbody")?.textContent).toContain("+24 Hours");
    expect(container.querySelector("#rnk-milestones-tbody")?.textContent).toContain("AZ 20");
    expect(container.querySelector("#rnk-next-az-progress")?.textContent).toContain("94.0%");

    // Switch to Rank Watch tab
    fireEvent.click(container.querySelector("#ranking-tab-watch") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#rnk-watch-tbody")?.textContent).toContain("RivalOne");
    });

    // Switch to Universe Records tab
    fireEvent.click(container.querySelector("#ranking-tab-records") as HTMLButtonElement);
    await waitFor(() => {
      expect(container.querySelector("#universe-research-max-tbody")?.textContent).toContain(
        "Mining technology"
      );
    });
  });
});
