import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { consoleStore, resetConsoleStore, setConsoleStorePersistenceForTests } from "../store";
import type { DashboardPayload } from "../types/api";
import {
  formatDocumentTitle,
  formatInstanceUniverseLabel,
  resolveApiPortLabel,
  resolveInstanceSwitchHref,
  resolveNovncPortLabel,
} from "../utils/instanceMeta";

function makeBaseDashboard(): DashboardPayload {
  return {
    ok: true,
    planner_mode: "priority",
    effective_planner_mode: "priority",
    health: {
      ok: true,
      in_game: true,
      debug_port_open: true,
      debug_port: 9222,
      novnc_url: "http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale",
    },
    novnc_url: "http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale",
    config: {
      planner_mode: "priority",
      playstyle: "fleeter",
      max_planets: 11,
    },
    state: {
      universe_id: 31,
      user_id: 103603,
      nickname: "RETROPilot",
      active_planet_id: 1001,
      planets: [
        {
          planet_id: 1001,
          name: "Home",
          coords: "01:01:01",
          planet_type: "normal",
          fields_used: 50,
          fields_max: 200,
          resources: { pig_iron: 1000, metal: 1000, kryptonite: 1000, spice: 500 },
        },
      ],
      researches: {},
    },
  };
}

describe("multi-instance console header, title, ports, and Universe Switch", () => {
  afterEach(() => {
    cleanup();
    setConsoleStorePersistenceForTests(false);
    resetConsoleStore({ clearStorage: true });
    document.title = "SpaceInvasion Control — Tactical Operations Console";
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("avoids hardcoded U31 / 8787 / 7900 / 9222 fallbacks before hydration and on Vite :5174", () => {
    expect(formatInstanceUniverseLabel(null)).toBe("U— · SpaceInvasion");
    expect(formatDocumentTitle(null)).toBe("SpaceInvasion Control — Tactical Operations Console");
    expect(resolveNovncPortLabel(null, null)).toBe("");

    vi.stubGlobal("location", { ...window.location, port: "5174", assign: vi.fn() });
    expect(resolveApiPortLabel(null)).toBe("");

    setConsoleStorePersistenceForTests(true);
    resetConsoleStore({ clearStorage: true });
    act(() => {
      consoleStore.setApiOnline(false);
    });
    const { container } = render(<App disableInitialFetch />);
    expect(container.querySelector("#hud-universe")?.textContent).toBe("U— · SpaceInvasion");
    expect(container.textContent).toContain("API CONNECTING...");
    expect(container.textContent).not.toContain("API :5174");
    expect(container.textContent).not.toContain("API :8787");
    expect(container.textContent).toContain("Connecting game browser...");
    expect(container.textContent).not.toContain(":9222");
    expect(container.textContent).not.toContain("01-31");
  });

  it("hides switcher and keeps standard labels when instance_meta is absent", () => {
    setConsoleStorePersistenceForTests(true);
    resetConsoleStore({ clearStorage: true });
    act(() => {
      consoleStore.setApiOnline(true);
      consoleStore.setDashboard(makeBaseDashboard());
    });
    const { container } = render(<App disableInitialFetch />);
    expect(container.querySelector("#hud-universe")?.textContent).toBe("U31 · RETROPilot");
    expect(container.querySelector("#instance-switch")).toBeNull();
    expect(container.textContent).toContain(
      window.location.port ? `API :${window.location.port} ONLINE · HOT` : "API ONLINE · HOT"
    );
    expect(container.querySelector("#btn-open-novnc")?.textContent).toContain("Open Game Browser (:7900)");
    expect(document.title).toBe("SpaceInvasion Control — Tactical Operations Console");
  });

  it("renders instance prefix, title, dynamic ports, and Universe Switch when registered", () => {
    setConsoleStorePersistenceForTests(true);
    resetConsoleStore({ clearStorage: true });
    const dash: DashboardPayload = {
      ...makeBaseDashboard(),
      novnc_url: "http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale",
      health: {
        ok: true,
        in_game: true,
        debug_port_open: true,
        debug_port: 9222,
        novnc_url: "http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale",
      },
      state: {
        ...makeBaseDashboard().state,
        universe_id: 32,
        nickname: "SiriusPilot",
      },
      instance_meta: {
        instance: "si2",
        universe: "SIRIUS",
        universe_id: 32,
        api_port: 8788,
        novnc_port: 7901,
        instances: [
          {
            name: "default",
            universe: "RETRO",
            universe_id: 31,
            api_port: 8787,
            frontend_port: 5173,
            novnc_port: 7900,
            pg_port: 5433,
            console_url: "http://127.0.0.1:8787",
            frontend_url: "http://127.0.0.1:5173",
            novnc_url: "http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale",
          },
          {
            name: "si2",
            universe: "SIRIUS",
            universe_id: 32,
            api_port: 8788,
            frontend_port: 5174,
            novnc_port: 7901,
            pg_port: 5434,
            console_url: "http://127.0.0.1:8788",
            frontend_url: "http://127.0.0.1:5174",
            novnc_url: "http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale",
          },
        ],
      },
    };
    act(() => {
      consoleStore.setApiOnline(true);
      consoleStore.setDashboard(dash);
    });
    const { container } = render(<App disableInitialFetch />);
    expect(container.querySelector("#hud-universe")?.textContent).toBe("[si2 · SIRIUS] U32 · SiriusPilot");
    expect(document.title).toBe("[si2 · SIRIUS · U32] SpaceInvasion Control");
    expect(container.textContent).toContain("API :8788 ONLINE · HOT");
    expect(container.querySelector("#btn-open-novnc")?.textContent).toContain("Open Game Browser (:7901)");

    const switcher = screen.getByLabelText("Universe Switch") as HTMLSelectElement;
    expect(switcher.value).toBe("si2");
    expect(Array.from(switcher.options).map((o) => o.value)).toEqual(["default", "si2"]);

    const assignSpy = vi.fn();
    vi.stubGlobal("location", { ...window.location, port: "5174", assign: assignSpy });
    expect(resolveInstanceSwitchHref(dash.instance_meta!.instances![0])).toBe("http://127.0.0.1:5173");
    fireEvent.change(switcher, { target: { value: "default" } });
    expect(assignSpy).toHaveBeenCalledWith("http://127.0.0.1:5173");
  });
});
