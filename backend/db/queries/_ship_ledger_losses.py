"""Pure ship-hull cost helpers and combat-loss attribution for `ship_ledger` queries."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import html as html_lib
import json
import re

from backend.core.catalog import MERCHANT_RATES_IN_SPICE, SHIP_SLUG_BY_KEY, SHIPS

_DISPATCH_PAIR_RE = re.compile(r"(\d+)\s*x\s*(s\d{1,2})\b", re.IGNORECASE)
_RT_HM_RE = re.compile(r"\((\?:~)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?RT", re.IGNORECASE)
_RT_SIMPLE_RE = re.compile(r"(?:(\d+)h\s*)?(?:(\d+)m)\s*RT", re.IGNORECASE)
_BATTLE_JSON_RE = re.compile(r"data-battle-json='([^']+)'", re.IGNORECASE)
_COLONIZE_ORIGIN_RE = re.compile(r"from\s+planet\s+.*?\[(\d{1,2}:\d{1,3}:\d{1,2})\]", re.IGNORECASE)
_NON_DIGIT_RE = re.compile(r"[^\d]")

ORDERED_SHIP_KEYS: tuple[str, ...] = tuple(sorted(SHIP_SLUG_BY_KEY.keys(), key=lambda k: int(k[1:])))


@dataclass(frozen=True)
class OutboundDispatchItem:
    """Parsed outbound `ATTACK` or `SPY` dispatch row from `action_history`."""

    action_id: int
    ts: float
    kind: str
    origin_coords: str
    planet_id: int | None
    target_coords: str
    ships: dict[str, int]
    spice_eq: float
    one_way_seconds: float


def ship_meta(ship_key: str) -> tuple[str, str, dict[str, int], float]:
    """Return `(slug, display_name, base_cost_dict, unit_spice_eq)` for `ship_key`."""
    slug = SHIP_SLUG_BY_KEY.get(ship_key, ship_key)
    entry = SHIPS.get(slug, {})
    raw_cost = entry.get("base_cost") if isinstance(entry, Mapping) else None
    cost_map = raw_cost if isinstance(raw_cost, Mapping) else {}
    cost = {
        "pig_iron": max(0, int(cost_map.get("pig_iron", 0) or 0)),
        "metal": max(0, int(cost_map.get("metal", 0) or 0)),
        "kryptonite": max(0, int(cost_map.get("kryptonite", 0) or 0)),
        "spice": max(0, int(cost_map.get("spice", 0) or 0)),
    }
    sp_eq = (
        cost["pig_iron"] / float(MERCHANT_RATES_IN_SPICE["pig_iron"])
        + cost["metal"] / float(MERCHANT_RATES_IN_SPICE["metal"])
        + cost["kryptonite"] / float(MERCHANT_RATES_IN_SPICE["kryptonite"])
        + cost["spice"] / float(MERCHANT_RATES_IN_SPICE["spice"])
    )
    name = str(entry.get("name") or slug) if isinstance(entry, Mapping) else slug
    return slug, name, cost, sp_eq


def build_ships_breakdown(counts: Mapping[str, int]) -> tuple[list[dict[str, object]], dict[str, int], float, str]:
    """Build sorted `(ships_list, total_cost, total_spice_eq, summary_text)` from `{ship_key: qty}`."""
    items: list[dict[str, object]] = []
    tot_cost = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
    tot_sp = 0.0
    parts: list[str] = []
    for sk in ORDERED_SHIP_KEYS:
        qty = max(0, int(counts.get(sk, 0) or 0))
        if qty <= 0:
            continue
        slug, name, ucost, usp = ship_meta(sk)
        items.append({"ship_key": sk, "slug": slug, "name": name, "count": qty})
        for rk in tot_cost:
            tot_cost[rk] += ucost[rk] * qty
        tot_sp += usp * qty
        parts.append(f"{qty}x {name}")
    return items, tot_cost, round(tot_sp, 1), ", ".join(parts)


def parse_dispatch_ships_and_one_way(
    *,
    kind: str,
    target_id: int | None,
    target_level: int | None,
    message: str,
    details_json: str,
) -> tuple[dict[str, int], float]:
    """Extract `{ship_key: count}` and estimated one-way flight seconds from a dispatch row."""
    ships: dict[str, int] = {}
    for qty_s, sk_raw in _DISPATCH_PAIR_RE.findall(message):
        sk = sk_raw.lower()
        if sk in SHIP_SLUG_BY_KEY:
            ships[sk] = ships.get(sk, 0) + max(0, int(qty_s))
    if not ships and details_json:
        for qty_s, sk_raw in _DISPATCH_PAIR_RE.findall(details_json):
            sk = sk_raw.lower()
            if sk in SHIP_SLUG_BY_KEY:
                ships[sk] = ships.get(sk, 0) + max(0, int(qty_s))
    if not ships and kind == "SPY":
        sk_spy = f"s{target_id}" if target_id and f"s{target_id}" in SHIP_SLUG_BY_KEY else "s10"
        ships[sk_spy] = max(1, int(target_level or 1))
    one_way_s = 3600.0
    rt_match = _RT_SIMPLE_RE.search(details_json or "") or _RT_SIMPLE_RE.search(message or "")
    if rt_match:
        hrs = int(rt_match.group(1) or 0)
        mins = int(rt_match.group(2) or 0)
        rt_total = hrs * 3600 + mins * 60
        if rt_total > 0:
            one_way_s = rt_total / 2.0
    return ships, one_way_s


def _parse_si_int(raw: object) -> int:
    digits = _NON_DIGIT_RE.sub("", str(raw or ""))
    return int(digits) if digits else 0


def parse_battle_json_meta(raw_html: str) -> dict[str, object]:
    """Parse `data-battle-json` from archived `game_messages.raw_html` when available."""
    if not raw_html:
        return {}
    match = _BATTLE_JSON_RE.search(raw_html)
    if not match:
        return {}
    try:
        parsed = json.loads(html_lib.unescape(match.group(1)))
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def parse_colonize_origin(body_text: str) -> str:
    """Extract origin planet coordinates from a colonization report body."""
    m = _COLONIZE_ORIGIN_RE.search(body_text or "")
    return m.group(1) if m else ""


def _infer_single_hull_from_loss_and_debris(
    lost_spice_eq: float,
    rubble_metal: int,
    rubble_krypt: int,
) -> dict[str, int]:
    if lost_spice_eq <= 0.0:
        return {}
    best_sk = ""
    best_qty = 0
    best_err = 1e9
    for sk in ORDERED_SHIP_KEYS:
        _slug, _name, ucost, usp = ship_meta(sk)
        if usp <= 0.0:
            continue
        est_qty = int(round(lost_spice_eq / usp))
        if est_qty <= 0 or est_qty > 100_000:
            continue
        sp_err = abs(est_qty * usp - lost_spice_eq) / max(1.0, lost_spice_eq)
        if sp_err > 0.02:
            continue
        if rubble_metal > 0 or rubble_krypt > 0:
            exp_m = int(round(est_qty * ucost["metal"] * 0.4))
            exp_k = int(round(est_qty * ucost["kryptonite"] * 0.4))
            if abs(exp_m - rubble_metal) > max(50, int(rubble_metal * 0.05)):
                continue
            if abs(exp_k - rubble_krypt) > max(50, int(rubble_krypt * 0.05)):
                continue
        if sp_err < best_err:
            best_err = sp_err
            best_sk = sk
            best_qty = est_qty
    return {best_sk: best_qty} if best_sk and best_qty > 0 else {}


def resolve_own_battle_loss(
    *,
    battle_ts: float,
    target_coords: str,
    attacker: str,
    defender: str,
    outcome: str,
    attacker_lost_spice: int,
    defender_lost_spice: int,
    debris_metal: int,
    raw_html: str,
    own_nickname: str,
    dispatches_by_target: Mapping[str, Sequence[OutboundDispatchItem]],
    consumed_dispatch_ids: set[int],
) -> tuple[bool, str, dict[str, int], float, str, int | None] | None:
    """Return `(is_attack, opponent, lost_ships, lost_spice_eq, origin_coords, planet_id)` if own ships were lost."""
    bjson = parse_battle_json_meta(raw_html)
    att_raw = bjson.get("attacker")
    def_raw = bjson.get("defender")
    att_d: Mapping[str, object] = att_raw if isinstance(att_raw, Mapping) else {}
    def_d: Mapping[str, object] = def_raw if isinstance(def_raw, Mapping) else {}
    nick_low = own_nickname.strip().lower()
    att_self = bool(att_d.get("self")) or (bool(nick_low) and attacker.strip().lower() == nick_low)
    def_self = bool(def_d.get("self")) or (bool(nick_low) and defender.strip().lower() == nick_low)
    if not att_self and not def_self and not nick_low and attacker_lost_spice > 0:
        att_self = True

    if att_self:
        lost_sp = float(attacker_lost_spice or _parse_si_int(att_d.get("lost")))
        lost_pct = _parse_si_int(att_d.get("lostP")) or (100 if outcome == "loss" else 0)
        opponent = defender
        is_attack = True
    elif def_self:
        lost_sp = float(defender_lost_spice or _parse_si_int(def_d.get("lost")))
        lost_pct = _parse_si_int(def_d.get("lostP")) or (100 if outcome == "loss" else 0)
        opponent = attacker
        is_attack = False
    else:
        return None
    if lost_sp <= 0.0:
        return None

    rubble_m, rubble_k = max(0, int(debris_metal)), 0
    raw_rub = bjson.get("rubble")
    if isinstance(raw_rub, Sequence) and not isinstance(raw_rub, (str, bytes)):
        for item in raw_rub:
            if isinstance(item, Mapping):
                rid = int(item.get("r", 0) or 0)
                if rid == 2:
                    rubble_m = _parse_si_int(item.get("v"))
                elif rid == 3:
                    rubble_k = _parse_si_int(item.get("v"))

    if is_attack:
        candidates = dispatches_by_target.get(target_coords, ())
        best_disp: OutboundDispatchItem | None = None
        best_score = 1e18
        eff_pct = max(1, min(100, lost_pct if lost_pct > 0 else 100))
        for disp in candidates:
            if disp.action_id in consumed_dispatch_ids:
                continue
            if disp.ts > battle_ts + 120.0 or (battle_ts - disp.ts) > 172_800.0:
                continue
            exp_lost = disp.spice_eq * (eff_pct / 100.0)
            rel_sp_err = abs(exp_lost - lost_sp) / max(1.0, lost_sp)
            if rel_sp_err > 0.12:
                continue
            time_err = abs((disp.ts + disp.one_way_seconds) - battle_ts)
            score = rel_sp_err * 100_000.0 + time_err
            if score < best_score:
                best_score = score
                best_disp = disp
        if best_disp is not None:
            consumed_dispatch_ids.add(best_disp.action_id)
            if eff_pct >= 99 or abs(best_disp.spice_eq - lost_sp) <= max(50.0, best_disp.spice_eq * 0.05):
                lost_map = dict(best_disp.ships)
            else:
                lost_map = {
                    sk: max(1, int(round(cnt * (eff_pct / 100.0))))
                    for sk, cnt in best_disp.ships.items()
                    if int(round(cnt * (eff_pct / 100.0))) > 0
                }
            return True, opponent, lost_map, round(lost_sp, 1), best_disp.origin_coords, best_disp.planet_id

    inferred = _infer_single_hull_from_loss_and_debris(lost_sp, rubble_m, rubble_k)
    return is_attack, opponent, inferred, round(lost_sp, 1), "", None
