"""Discrete-event simulation helpers for multi-day hermetic `FakeSpaceInvasionServer` E2E tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core import catalog
from backend.core.ship_timing import ship_unit_build_seconds

_RES_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")


def _fmt_hms(seconds: float) -> str:
    sec_i = max(1, int(round(seconds)))
    hh, rem_m = divmod(sec_i, 3600)
    mm, ss = divmod(rem_m, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _parse_coords(coords_s: str) -> tuple[int, int, int]:
    parts = [p.strip() for p in str(coords_s or "").split(":")]
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]), int(parts[1]), int(parts[2])
    return 1, 1, 1


def storage_cap_for_building(bid: int, level: int) -> int:
    """Return storage cap for warehouse building `bid` (`11..14`) at `level`."""
    lvl = max(0, int(level))
    if lvl <= 0:
        return 100_000
    stats = catalog.building_level_stats(bid, lvl)
    raw = stats.get("storage_capacity")
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    return 100_000 << lvl


def planet_storage_caps(ap: Mapping[str, Any]) -> list[int]:
    """Return `[pig, metal, krypt, spice]` storage caps from `ap['buildings']` or `ap['storage']`."""
    blds = ap.get("buildings") or {}
    existing = list(ap.get("storage") or [100_000, 100_000, 100_000, 100_000])
    caps: list[int] = []
    for idx, bid in enumerate((11, 12, 13, 14)):
        lvl = int(blds.get(f"b{bid}", 0))
        cat_cap = storage_cap_for_building(bid, lvl)
        ex_cap = int(existing[idx]) if idx < len(existing) else 100_000
        caps.append(max(cat_cap, ex_cap) if lvl == 0 else cat_cap)
    return caps


def compute_planet_hourly_rates(
    ap: Mapping[str, Any],
    *,
    researches: Mapping[str, int],
    speedup: float,
) -> tuple[float, float, float, float, float]:
    """Return `(pig_gross_hr, pig_burn_hr, metal_hr, krypt_hr, spice_hr)` using catalog formulas."""
    blds = ap.get("buildings") or {}
    rates = ap.get("economy_rates") or {}
    temp = int(ap.get("temperature", 20))
    r1 = int(researches.get("r1", 0))
    spd = max(0.1, float(speedup or 1.0))

    energy = ap.get("energy") or {}
    prod_e = max(0, int(energy.get("produced", 0)))
    used_e = max(0, int(energy.get("used", 0)))
    energy_eff = 1.0 if used_e <= 0 or prod_e >= used_e else (float(prod_e) / float(used_e))

    pct = {bid: max(0.0, min(1.0, float(rates.get(f"resource{bid}", 100)) / 100.0)) for bid in (1, 2, 3, 4)}
    pig_hr = (
        catalog.mine_production_per_hour(1, int(blds.get("b1", 0)), temperature=temp, mining_tech_level=r1)
        * spd
        * pct[1]
        * energy_eff
    )
    b2_lvl = int(blds.get("b2", 0))
    metal_hr = (
        catalog.mine_production_per_hour(2, b2_lvl, temperature=temp, mining_tech_level=0) * spd * pct[2] * energy_eff
    )
    pig_burn_hr = catalog.blast_furnace_pig_iron_used(b2_lvl) * spd * pct[2] * energy_eff
    krypt_hr = (
        catalog.mine_production_per_hour(3, int(blds.get("b3", 0)), temperature=temp, mining_tech_level=r1)
        * spd
        * pct[3]
        * energy_eff
    )
    spice_hr = (
        catalog.mine_production_per_hour(4, int(blds.get("b4", 0)), temperature=temp, mining_tech_level=r1)
        * spd
        * pct[4]
        * energy_eff
    )
    return pig_hr, pig_burn_hr, metal_hr, krypt_hr, spice_hr


def accrue_planet_resources(server: Any, dt_seconds: float) -> None:
    """Credit hourly mine output and Blast furnace 2:1 smelting over `dt_seconds` clamped to caps."""
    if dt_seconds <= 0.0:
        return
    dt_h = float(dt_seconds) / 3600.0
    for ap in server.planets.values():
        if str(ap.get("planet_type", "normal")) == "asteroid":
            continue
        caps = planet_storage_caps(ap)
        ap["storage"] = list(caps)
        res = ap["resources"]
        pig_hr, pig_burn_hr, metal_hr, krypt_hr, spice_hr = compute_planet_hourly_rates(
            ap,
            researches=server.researches,
            speedup=server.speedup_factor,
        )
        frac = ap.setdefault("_res_frac", [0.0, 0.0, 0.0, 0.0])
        cur_pig = float(res[0]) + float(frac[0])
        pig_after_mine = min(float(caps[0]), cur_pig + pig_hr * dt_h)
        want_burn = pig_burn_hr * dt_h
        if want_burn > 0.0 and pig_hr > 0.0 and metal_hr > 0.0:
            actual_burn = min(pig_after_mine, want_burn)
            metal_gain = metal_hr * dt_h * (actual_burn / want_burn)
            cur_pig = max(0.0, pig_after_mine - actual_burn)
        elif want_burn > 0.0 and metal_hr > 0.0:
            actual_burn = min(pig_after_mine, want_burn)
            metal_gain = metal_hr * dt_h * (actual_burn / want_burn)
            cur_pig = max(0.0, pig_after_mine - actual_burn)
        else:
            cur_pig = pig_after_mine
            metal_gain = 0.0

        raw_vals = [
            cur_pig,
            min(float(caps[1]), float(res[1]) + float(frac[1]) + metal_gain),
            min(float(caps[2]), float(res[2]) + float(frac[2]) + krypt_hr * dt_h),
            min(float(caps[3]), float(res[3]) + float(frac[3]) + spice_hr * dt_h),
        ]
        for idx, raw_v in enumerate(raw_vals):
            clamped = max(0.0, raw_v)
            whole = int(clamped)
            res[idx] = max(int(res[idx]) if idx != 0 else whole, whole) if idx != 0 else whole
            # If manually seeded above cap, do not wipe existing overcap stock on tiny ticks.
            if int(ap["resources"][idx]) > caps[idx]:
                res[idx] = int(ap["resources"][idx])
                frac[idx] = 0.0
            else:
                res[idx] = min(caps[idx], whole)
                frac[idx] = clamped - res[idx]


def credit_spent_points(server: Any, cost: Mapping[str, object]) -> None:
    """Credit 1 point per 1,000 spent resources and refresh `newbie_protection`."""
    total_cost = sum(max(0, catalog.safe_int(cost.get(rk, 0), 0)) for rk in _RES_KEYS)
    if total_cost <= 0:
        return
    server.spent_resources_total += total_cost
    base_pts = int(getattr(server, "_initial_account_points", server.account_points))
    server.account_points = max(int(server.account_points), base_pts + server.spent_resources_total // 1000)
    if server.simulate_economy:
        server.newbie_protection = server.account_points < 10_000


def enqueue_building(server: Any, ap: dict[str, Any], bid: int, next_lvl: int) -> bool:
    """Append a timed building upgrade to `ap['building_queue']` using catalog build durations."""
    q = ap.setdefault("building_queue", [])
    if len(q) >= 5:
        return False
    stats = catalog.building_level_stats(bid, next_lvl)
    base_s = float(stats.get("base_time_s", 10.0) or 10.0)
    blds = ap.get("buildings") or {}
    dev = max(0, int(blds.get("b7", 0)))
    micro = max(0, min(60, int(blds.get("b17", 0))))
    div = max(1.0, float(dev + 1) * float(2**micro) * float(server.speedup_factor or 1.0))
    dur_s = max(1.0, base_s / div)
    now_t = float(server.clock.time())
    start_ts = float(q[-1]["finish_ts"]) if q and q[-1].get("finish_ts") is not None else now_t
    bname = str((catalog.BUILDING_BY_ID.get(bid) or {}).get("name") or f"Building {bid}")
    q.append(
        {
            "name": bname,
            "building_id": bid,
            "target_level": next_lvl,
            "started_ts": start_ts,
            "finish_ts": start_ts + dur_s,
            "duration_s": dur_s,
            "cost": dict(stats.get("cost") or {}),
        }
    )
    return True


def enqueue_shipyard_units(server: Any, ap: dict[str, Any], sid_num: int, qty: int) -> bool:
    """Enqueue `qty` ships into `ap['ship_queue']` with catalog shipyard unit build durations."""
    if qty <= 0:
        return False
    blds = ap.get("buildings") or {}
    wf_lvl = max(1, int(blds.get("b9", 1)))
    micro_lvl = max(0, int(blds.get("b17", 0)))
    unit_s = float(
        ship_unit_build_seconds(
            sid_num,
            wf_level=wf_lvl,
            micro_level=micro_lvl,
            speedup=float(server.speedup_factor or 1.0),
        )
        or 30.0
    )
    unit_s = max(1.0, unit_s)
    slug = catalog.SHIP_SLUG_BY_KEY.get(f"s{sid_num}")
    info = catalog.SHIPS.get(slug or "") or {}
    sname = str(info.get("name") or f"Ship s{sid_num}")
    cost = dict(info.get("base_cost") or {})
    sq = ap.setdefault("ship_queue", [])
    now_t = float(server.clock.time())
    start_ts = float(sq[-1]["finish_ts"]) if sq and sq[-1].get("finish_ts") is not None else now_t
    sq.append(
        {
            "sid": sid_num,
            "name": sname,
            "remaining": qty,
            "total_qty": qty,
            "unit_s": unit_s,
            "started_ts": start_ts,
            "next_unit_ts": start_ts + unit_s,
            "finish_ts": start_ts + unit_s * qty,
            "duration_s": unit_s * qty,
            "cost": cost,
        }
    )
    return True


def compute_mission_flight_seconds(
    server: Any,
    origin_coords: str,
    target_coords: str,
    ships_sent: Mapping[str, int],
    *,
    raw_speed: object = None,
) -> float:
    """Return realistic outbound flight seconds using `estimate_fleet_flight_seconds`."""
    ships = {str(k): int(v) for k, v in ships_sent.items() if int(v) > 0}
    if not ships:
        return 60.0
    one_way = float(
        estimate_fleet_flight_seconds(
            origin_coords,
            target_coords,
            ships,
            researches=server.researches,
            round_trip=False,
        )
    )
    if not (one_way > 0.0):
        one_way = 60.0
    # Standard step2 dialect uses speed=10 for 100%, speed_select uses 100 for 100%.
    if raw_speed is not None and str(raw_speed).strip().isdigit():
        sp_val = int(str(raw_speed).strip())
        pct = float(sp_val) if server.fleet_step2_speed_select else float(sp_val * 10)
        if 10.0 <= pct <= 100.0:
            one_way *= 100.0 / pct
    return max(5.0, one_way)


def _complete_building_job(server: Any, ap: dict[str, Any], job: Mapping[str, Any]) -> None:
    bid = int(job["building_id"])
    nxt = int(job["target_level"])
    bkey = f"b{bid}"
    blds = ap.setdefault("buildings", {})
    if int(blds.get(bkey, 0)) < nxt:
        blds[bkey] = nxt
        edelta = catalog.building_energy_delta(bid, nxt)
        energy = ap.setdefault("energy", {"produced": 0, "used": 0})
        if edelta >= 0:
            energy["produced"] = int(energy.get("produced", 0)) + edelta
        else:
            energy["used"] = int(energy.get("used", 0)) + (-edelta)
        if bid in (11, 12, 13, 14):
            ap["storage"] = planet_storage_caps(ap)
        credit_spent_points(server, job.get("cost") or catalog.building_cost(bid, nxt))


def complete_matured_planet_queues(server: Any, up_to_ts: float) -> None:
    """Complete building, research, and shipyard queue items finished by `up_to_ts`."""
    rr = server.running_research
    if isinstance(rr, dict) and rr.get("finish_ts") is not None and float(rr["finish_ts"]) <= up_to_ts + 1e-6:
        rid = int(rr.get("research_id", 1))
        nxt = int(rr.get("level", 1))
        rinfo = catalog.RESEARCH_BY_ID.get(f"r{rid}") or {}
        rcost = ((rinfo.get("levels") or {}).get(nxt) or {}).get("cost") or {}
        credit_spent_points(server, rcost)
        server._advance_timed_research()

    for ap in server.planets.values():
        bq = ap.get("building_queue") or []
        while bq and bq[0].get("finish_ts") is not None and float(bq[0]["finish_ts"]) <= up_to_ts + 1e-6:
            done_job = bq.pop(0)
            _complete_building_job(server, ap, done_job)

        sq = ap.get("ship_queue") or []
        while sq:
            head = sq[0]
            if float(head.get("next_unit_ts", float("inf"))) > up_to_ts + 1e-6:
                break
            sid = int(head["sid"])
            skey = f"s{sid}"
            ap.setdefault("ships", {})[skey] = int((ap.get("ships") or {}).get(skey, 0)) + 1
            credit_spent_points(server, head.get("cost") or {})
            head["remaining"] = int(head.get("remaining", 1)) - 1
            if head["remaining"] <= 0:
                sq.pop(0)
            else:
                head["next_unit_ts"] = float(head["next_unit_ts"]) + float(head["unit_s"])


def _planet_cargo_capacity(ships_sent: Mapping[str, int]) -> int:
    total = 0
    for skey, qty in ships_sent.items():
        if int(qty) <= 0:
            continue
        slug = catalog.SHIP_SLUG_BY_KEY.get(str(skey))
        info = catalog.SHIPS.get(slug or "") or {}
        total += int(info.get("cargo", 0) or 0) * int(qty)
    return max(0, total)


def _resolve_colonize_arrival(server: Any, lf: dict[str, Any], up_to_ts: float) -> bool:
    """Handle `COLONIZE` arrival; return True to keep (returning `s8`), False to drop fleet."""
    target_coords = str(lf.get("target_coords") or "")
    gal, sys_num, pos = _parse_coords(target_coords)
    normal_cnt = sum(1 for p in server.planets.values() if str(p.get("planet_type", "normal")) == "normal")
    cap_lim = int(server.planet_limit) if server.planet_limit is not None else 999
    if normal_cnt >= cap_lim:
        # Bounce colony ship back cleanly if already at planet cap.
        out_s = float(lf.get("outbound_seconds") or 60.0)
        lf["outbound"] = False
        lf["returning"] = True
        lf["return_ts"] = float(lf.get("arrival_ts", up_to_ts)) + out_s
        return True

    slots = server.galaxy_systems.setdefault((gal, sys_num), [])
    slot_entry = next((s for s in slots if int(s.get("position", 0)) == pos), None)
    already_mine = any(str(p.get("coords") or "") == target_coords for p in server.planets.values())
    if already_mine:
        out_s = float(lf.get("outbound_seconds") or 60.0)
        lf["outbound"] = False
        lf["returning"] = True
        lf["return_ts"] = float(lf.get("arrival_ts", up_to_ts)) + out_s
        return True

    col_bounds = (slot_entry or {}).get("colonize") or [220, 260, 20]
    min_f = int(col_bounds[0]) if len(col_bounds) >= 1 else 220
    max_f = int(col_bounds[1]) if len(col_bounds) >= 2 else 260
    temp = int(col_bounds[2]) if len(col_bounds) >= 3 else 20
    rolls = getattr(server, "colony_field_rolls", None)
    if rolls:
        fields_max = int(rolls.pop(0))
    else:
        fields_max = (min_f + max_f) // 2

    next_pid = max((int(pid) for pid in server.planets), default=12476) + 1
    cargo = lf.get("cargo") or {}
    escorts = {str(k): int(v) for k, v in (lf.get("ships") or {}).items() if str(k) != "s8" and int(v) > 0}
    server.planets[next_pid] = {
        "planet_id": next_pid,
        "name": f"Colony {len(server.planets)}",
        "coords": target_coords,
        "planet_type": "normal",
        "temperature": temp,
        "fields_max": fields_max,
        "resources": [
            500 + max(0, int(cargo.get("pig_iron", 0))),
            500 + max(0, int(cargo.get("metal", 0))),
            500 + max(0, int(cargo.get("kryptonite", 0))),
            max(0, int(cargo.get("spice", 0))),
        ],
        "storage": [100_000, 100_000, 100_000, 100_000],
        "energy": {"produced": 0, "used": 0},
        "buildings": {},
        "ships": escorts,
        "defense": {},
        "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100},
        "building_queue": [],
        "ship_queue": [],
        "building_offers": None,
        "ship_offers": None,
    }
    if slot_entry is not None:
        slot_entry["status_color"] = "green"
        slot_entry["uid"] = int(server.user_id)
        slot_entry["name"] = server.planets[next_pid]["name"]
        slot_entry["owner"] = str(server.nickname)
        slot_entry.pop("colonize", None)
    else:
        slots.append(
            {
                "position": pos,
                "name": server.planets[next_pid]["name"],
                "owner": str(server.nickname),
                "status_color": "green",
                "uid": int(server.user_id),
            }
        )
    server.colonized_planets_history.append(
        {"planet_id": next_pid, "coords": target_coords, "fields_max": fields_max, "ts": up_to_ts}
    )
    server.action_log.append(
        {"action": "colonize_arrived", "planet_id": next_pid, "coords": target_coords, "fields_max": fields_max}
    )
    return False


def _resolve_attack_arrival(server: Any, lf: dict[str, Any], up_to_ts: float) -> None:
    target_coords = str(lf.get("target_coords") or "")
    rep = server.spy_reports.get(target_coords) or {}
    t_res = rep.get("resources") or {"pig_iron": 12_000, "metal": 10_000, "kryptonite": 6_000, "spice": 3_000}
    avail = [max(0, int(t_res.get(rk, 0)) // 2) for rk in _RES_KEYS]
    cap = _planet_cargo_capacity(lf.get("ships") or {})
    total_avail = sum(avail)
    loot = [0, 0, 0, 0]
    if total_avail > 0 and cap > 0:
        ratio = min(1.0, float(cap) / float(total_avail))
        loot = [int(v * ratio) for v in avail]
        if isinstance(rep.get("resources"), dict):
            for idx, rk in enumerate(_RES_KEYS):
                rep["resources"][rk] = max(0, int(rep["resources"].get(rk, 0)) - loot[idx])

    lf["loot"] = {"pig_iron": loot[0], "metal": loot[1], "kryptonite": loot[2], "spice": loot[3]}
    lf["outbound"] = False
    lf["returning"] = True
    out_s = float(lf.get("outbound_seconds") or 60.0)
    arr_ts = float(lf.get("arrival_ts") or up_to_ts)
    lf["return_ts"] = arr_ts + out_s
    mid = 900_000 + len(server.battle_messages) + 1
    loot_txt = f"Pig iron: {loot[0]}, Metal: {loot[1]}, Kryptonite: {loot[2]}, Spice: {loot[3]}"
    server.battle_messages.append(
        f'<div class="msg" id="msg-{mid}">Battle report [{target_coords}]: Victory! Plundered {loot_txt}</div>'
    )
    server.unread_messages["battle"] = int(server.unread_messages.get("battle", 0)) + 1
    server.resolved_attacks_history.append({"target_coords": target_coords, "loot": list(loot), "ts": arr_ts})


def resolve_fleet_events(server: Any, up_to_ts: float) -> None:
    """Resolve arrived outbound fleets and returned inbound fleets up to `up_to_ts`."""
    remaining: list[dict[str, Any]] = []
    for lf in server.launched_fleets:
        outbound = bool(lf.get("outbound", True))
        arr_ts = lf.get("arrival_ts")
        ret_ts = lf.get("return_ts")
        mission = str(lf.get("mission") or "1").upper()
        ships_sent = {str(k): int(v) for k, v in (lf.get("ships") or {}).items() if int(v) > 0}

        if outbound and arr_ts is not None and float(arr_ts) <= up_to_ts + 1e-6:
            out_s = float(lf.get("outbound_seconds") or 60.0)
            if mission in ("4", "COLONIZE", "COLONIZE-RK") and (
                ships_sent.get("s8", 0) > 0 or mission in ("COLONIZE", "COLONIZE-RK")
            ):
                if _resolve_colonize_arrival(server, lf, up_to_ts):
                    remaining.append(lf)
                continue
            if mission in ("9", "STATION"):
                dst_p = next((p for p in server.planets.values() if p.get("coords") == lf.get("target_coords")), None)
                if dst_p is not None:
                    for skey, qty in ships_sent.items():
                        dst_p.setdefault("ships", {})[skey] = int(dst_p["ships"].get(skey, 0)) + qty
                continue
            if mission in ("3", "TRANSPORT"):
                dst_p = next((p for p in server.planets.values() if p.get("coords") == lf.get("target_coords")), None)
                cargo = lf.get("cargo") or {}
                if dst_p is not None and cargo:
                    for idx, rk in enumerate(_RES_KEYS):
                        dst_p["resources"][idx] = int(dst_p["resources"][idx]) + max(0, int(cargo.get(rk, 0)))
                lf["outbound"] = False
                lf["returning"] = True
                lf["return_ts"] = float(arr_ts) + out_s
            elif mission == "1":
                _resolve_attack_arrival(server, lf, up_to_ts)
            else:
                # Recycle / Spy / Escape flight: arrive and turn home cleanly.
                if mission == "2":
                    gal, sys_num, pos = _parse_coords(str(lf.get("target_coords") or ""))
                    for slot in server.galaxy_systems.get((gal, sys_num), []):
                        if int(slot.get("position", 0)) == pos and slot.get("rubble"):
                            raw_rub = slot.get("rubble") or [0, 0, 0, 0]
                            cap = _planet_cargo_capacity(ships_sent)
                            take_r = min(1.0, float(cap) / float(max(1, sum(int(x) for x in raw_rub))))
                            harvested = [int(int(raw_rub[i]) * take_r) for i in range(4)]
                            lf["loot"] = {
                                "pig_iron": harvested[0],
                                "metal": harvested[1],
                                "kryptonite": harvested[2],
                                "spice": harvested[3],
                            }
                            slot["rubble"] = [max(0, int(raw_rub[i]) - harvested[i]) for i in range(4)]
                            if sum(slot["rubble"]) <= 0:
                                slot["has_debris"] = False
                                slot.pop("rubble", None)
                            break
                lf["outbound"] = False
                lf["returning"] = True
                lf["return_ts"] = float(arr_ts) + out_s

        # Update dynamic remaining_seconds & check return leg.
        cur_ret = lf.get("return_ts")
        if not bool(lf.get("outbound", True)) and cur_ret is not None and float(cur_ret) <= up_to_ts + 1e-6:
            orig_p = server.planets.get(int(lf.get("origin_planet_id", -1)))
            if orig_p is not None:
                if server.deduct_dispatched_ships or lf.get("_sim_deducted"):
                    for skey, qty in ships_sent.items():
                        orig_p.setdefault("ships", {})[skey] = int((orig_p.get("ships") or {}).get(skey, 0)) + qty
                for res_map_key in ("loot", "cargo"):
                    bundle = lf.get(res_map_key) or {}
                    if res_map_key == "cargo" and mission not in ("5", "SAVE"):
                        continue
                    caps = planet_storage_caps(orig_p)
                    for idx, rk in enumerate(_RES_KEYS):
                        amt = max(0, int(bundle.get(rk, 0) or 0))
                        if amt > 0:
                            orig_p["resources"][idx] = min(caps[idx], int(orig_p["resources"][idx]) + amt)
            continue

        target_leg_ts = lf.get("arrival_ts") if lf.get("outbound", True) else lf.get("return_ts")
        if target_leg_ts is not None:
            lf["remaining_seconds"] = max(1, int(round(float(target_leg_ts) - up_to_ts)))
        remaining.append(lf)
    server.launched_fleets = remaining


def earliest_pending_event_ts(server: Any) -> float | None:
    """Return earliest future finish/arrival/return timestamp across queues and fleets."""
    cands: list[float] = []
    rr = server.running_research
    if isinstance(rr, dict) and rr.get("finish_ts") is not None:
        cands.append(float(rr["finish_ts"]))
    for ap in server.planets.values():
        bq = ap.get("building_queue") or []
        if bq and bq[0].get("finish_ts") is not None:
            cands.append(float(bq[0]["finish_ts"]))
        sq = ap.get("ship_queue") or []
        if sq and sq[0].get("next_unit_ts") is not None:
            cands.append(float(sq[0]["next_unit_ts"]))
    for lf in server.launched_fleets:
        ts_val = lf.get("arrival_ts") if lf.get("outbound", True) else lf.get("return_ts")
        if ts_val is not None:
            cands.append(float(ts_val))
    return min(cands) if cands else None


def sync_tutorial_progress(server: Any) -> None:
    """Auto-evaluate tutorial task requirements on `server` when `tutorial_auto_progress` is active."""
    tut = server.tutorial
    if not isinstance(tut, dict) or not bool(getattr(server, "tutorial_auto_progress", False)):
        return
    reqs = tut.get("requirements")
    if not isinstance(reqs, list):
        return
    blds_all = [p.get("buildings") or {} for p in server.planets.values()]
    ships_all = [p.get("ships") or {} for p in server.planets.values()]
    normal_cnt = sum(1 for p in server.planets.values() if str(p.get("planet_type", "normal")) == "normal")
    new_tasks: list[dict[str, Any]] = []
    all_done = True
    for req in reqs:
        kind = str(req.get("kind") or "")
        label = str(req.get("label") or "")
        tgt = max(1, int(req.get("target", 1)))
        cur = 0
        if kind == "building":
            bkey = f"b{int(req['id'])}"
            cur = max((int(b.get(bkey, 0)) for b in blds_all), default=0)
        elif kind == "research":
            rkey = f"r{int(req['id'])}"
            cur = int(server.researches.get(rkey, 0))
        elif kind == "ship":
            skey = f"s{int(req['id'])}"
            docked = sum(int(s.get(skey, 0)) for s in ships_all)
            inflight = sum(int((lf.get("ships") or {}).get(skey, 0)) for lf in server.launched_fleets)
            cur = docked + inflight
        elif kind == "fight":
            cur = len(server.resolved_attacks_history) + sum(
                1 for lf in server.launched_fleets if str(lf.get("mission") or "") == "1"
            )
        elif kind == "escape":
            cur = sum(
                1 for lf in server.launched_fleets if str(lf.get("mission") or "").upper() in ("5", "SAVE")
            ) + sum(1 for al in server.action_log if al.get("action") == "tutorial_escape_done")
        elif kind == "spy":
            cur = len(server.spio_messages)
        elif kind == "colonize":
            cur = max(0, normal_cnt - 1)
        cur_clamped = min(tgt, max(0, int(cur)))
        if cur_clamped < tgt:
            all_done = False
        new_tasks.append({"description": f"<table><tr><td>{label}</td><td>{cur_clamped} / {tgt}</td></tr></table>"})
    tut["tasks"] = new_tasks
    tut["can_complete"] = bool(all_done)


def build_default_tutorial_script() -> list[dict[str, Any]]:
    """Return progressive cold-start tutorial step definitions compatible with `parse_tutorial_from_home`."""
    return [
        {"step": 1, "requirements": [], "can_complete": True, "reward_text": "5000 Pig iron"},
        {
            "step": 2,
            "requirements": [
                {"kind": "building", "id": 1, "label": "Increase your Pig iron mine level", "target": 2},
                {"kind": "building", "id": 5, "label": "Increase your Fusion plant level", "target": 2},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 3,
            "requirements": [
                {"kind": "building", "id": 2, "label": "Increase your Blast furnace level", "target": 1},
                {"kind": "building", "id": 8, "label": "Increase your Research lab level", "target": 1},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 4,
            "requirements": [
                {"kind": "research", "id": 2, "label": "Upgrade your Energy technology", "target": 1},
                {"kind": "building", "id": 9, "label": "Increase your Weapons factory level", "target": 1},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 5,
            "requirements": [
                {"kind": "research", "id": 4, "label": "Upgrade your Rocket engine", "target": 1},
                {"kind": "ship", "id": 4, "label": "Build Small fighter", "target": 1},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 6,
            "requirements": [{"kind": "fight", "label": "Have a successful fight", "target": 1}],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 7,
            "requirements": [
                {"kind": "research", "id": 4, "label": "Upgrade your Rocket engine", "target": 4},
                {"kind": "building", "id": 9, "label": "Increase your Weapons factory level", "target": 2},
                {"kind": "escape", "label": "Send an Escape flight", "target": 1},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 8,
            "requirements": [
                {"kind": "ship", "id": 10, "label": "Build Spy probe", "target": 1},
                {"kind": "spy", "label": "Spy out a planet", "target": 1},
            ],
            "reward_text": "5000 Pig iron",
        },
        {
            "step": 9,
            "requirements": [
                {"kind": "building", "id": 9, "label": "Increase your Weapons factory level", "target": 4},
                {"kind": "research", "id": 4, "label": "Upgrade your Rocket engine", "target": 8},
                {"kind": "ship", "id": 8, "label": "Build Colony ship", "target": 1},
                {"kind": "colonize", "label": "Colonize a planet", "target": 1},
            ],
            "reward_text": "10000 Pig iron",
        },
    ]


def advance_tutorial_step_after_claim(server: Any) -> None:
    """Load the next scripted tutorial step (if any) when `tutorialComplete` is submitted."""
    tut = server.tutorial
    if not isinstance(tut, dict):
        return
    script = tut.get("script")
    nxt_step = int(tut.get("step", 1)) + 1
    if isinstance(script, list):
        nxt_def = next((s for s in script if int(s.get("step", -1)) == nxt_step), None)
        if nxt_def is None:
            server.tutorial = None
            return
        tut["step"] = nxt_step
        tut["requirements"] = list(nxt_def.get("requirements") or [])
        tut["reward_text"] = str(nxt_def.get("reward_text") or "5000 Pig iron")
        tut["can_complete"] = bool(nxt_def.get("can_complete", False))
        tut["tasks"] = []
        sync_tutorial_progress(server)
    else:
        tut["can_complete"] = False
        tut["step"] = nxt_step
        tut["tasks"] = []


def advance_server_simulation(server: Any, target_ts: float | None = None) -> None:
    """Advance resources, building/research/ship queues, and fleet arrivals smoothly up to `target_ts`."""
    cur_ts = float(getattr(server, "_sim_last_ts", server.clock.time()))
    end_ts = float(target_ts if target_ts is not None else server.clock.time())
    if end_ts <= cur_ts:
        complete_matured_planet_queues(server, end_ts)
        sync_tutorial_progress(server)
        return
    max_iters = 2000
    iters = 0
    while cur_ts < end_ts and iters < max_iters:
        iters += 1
        nxt_ev = earliest_pending_event_ts(server)
        step_end = min(end_ts, nxt_ev) if (nxt_ev is not None and nxt_ev <= end_ts) else end_ts
        dt = max(0.0, step_end - cur_ts)
        if dt > 0.0:
            accrue_planet_resources(server, dt)
        cur_ts = step_end
        server._sim_last_ts = cur_ts
        complete_matured_planet_queues(server, cur_ts)
        resolve_fleet_events(server, cur_ts)
        if server.sim_tick_hook is not None:
            server.sim_tick_hook(server, cur_ts, dt)
    server.sync_planets_snapshot()
    sync_tutorial_progress(server)


def render_fadata_own_rows(server: Any) -> list[str]:
    """Serialize `server.launched_fleets` into `faData` row literals for `internalHome`."""
    now_t = float(server.clock.time())
    act_map = {
        "1": "ATTACK",
        "2": "RECYCLE",
        "3": "TRANSPORT",
        "4": "COLONIZE",
        "5": "SAVE",
        "6": "SPIONAGE",
        "9": "STATION",
        "COLONIZE": "COLONIZE",
        "COLONIZE-RK": "COLONIZE-RK",
        "STATION": "STATION",
        "SAVE": "SAVE",
        "TRANSPORT": "TRANSPORT",
    }
    rows: list[str] = []
    for lf in server.launched_fleets:
        fid = int(lf.get("flight_id") or 1)
        outbound = bool(lf.get("outbound", True))
        leg_ts = lf.get("arrival_ts") if outbound else lf.get("return_ts")
        rem_s = (
            max(1, int(round(float(leg_ts) - now_t)))
            if leg_ts is not None
            else max(1, int(lf.get("remaining_seconds", 60)))
        )
        m_key = str(lf.get("mission") or "1").upper()
        ships_sent = lf.get("ships") or {}
        if m_key == "4" and ships_sent.get("s8", 0) <= 0:
            act_code = "STATION"
        else:
            act_code = act_map.get(m_key, "ATTACK")
        ship_parts: list[str] = []
        for skey, qty in ships_sent.items():
            if int(qty) <= 0:
                continue
            slug = catalog.SHIP_SLUG_BY_KEY.get(str(skey))
            sname = str((catalog.SHIPS.get(slug or "") or {}).get("name") or skey)
            ship_parts.append(f"{int(qty)} {sname}")
        tt_ships = "<br/>".join(ship_parts) or "1 Small transport"
        cargo = lf.get("cargo") or lf.get("loot") or {}
        cargo_parts = [f"{int(cargo.get(rk, 0))} {rk.replace('_', ' ').title()}" for rk in _RES_KEYS if cargo.get(rk)]
        tt_cargo = "<br/>".join(cargo_parts) if cargo_parts else "None"
        tt_str = f"{tt_ships}<hr/>{tt_cargo}".replace('"', '\\"')
        ret_js = "false" if outbound else "true"
        rows.append(
            f'{{"id":{fid},"t":{rem_s},"a":"{act_code}","return":{ret_js},'
            f'"start":"[{lf.get("origin_coords", "")}]","dest":"[{lf.get("target_coords", "")}]","tt":"{tt_str}"}}'
        )
    return rows


def render_universe_planets_row_html(server: Any) -> str:
    """Return an `internalUniverse` overview table carrying the server's `planet_limit`."""
    if server.planet_limit is None:
        return ""
    val = f"{int(server.planet_limit)}"
    if server.planet_limit_shop_extra:
        val += f" (+{int(server.planet_limit_shop_extra)} Shop)"
    return (
        '<div id="uni-tab-overview" class="menu-panel" style="display:block;">'
        '<table><tr><td class="nachricht uni-k">planets</td>'
        f'<td class="nachricht uni-v">{val}</td></tr></table></div>'
    )


def format_queue_hms(seconds: float) -> str:
    """Format queue duration in `HH:MM:SS`."""
    return _fmt_hms(seconds)
