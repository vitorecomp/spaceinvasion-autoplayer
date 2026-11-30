"""Executor collaborator for `alien_wave_setup` (`ALIEN_WAVE_SETUP`)."""

from __future__ import annotations

from collections.abc import Mapping
import math
import re

from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS
from backend.core.coercion import parse_game_int
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.redaction import redact_text
from backend.parsing.alien import AlienWavePage, parse_alien_page
from backend.parsing.models import GameState
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    coerce_planned_action,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

_STRICT_INT_RE = re.compile(r"^\s*-?[0-9][0-9.,]*\s*$")
_SHIP_SPEC_PAIR_RE = re.compile(r"s?(\d+)\s*[:=]\s*(\d+)")


def parse_alien_ships_spec(spec: str) -> dict[int, int]:
    """Parse canonical `s1=10,s2=5` target string into `{ship_id: count}`."""
    result: dict[int, int] = {}
    for m in _SHIP_SPEC_PAIR_RE.finditer(spec or ""):
        result[int(m.group(1))] = int(m.group(2))
    return result


def format_alien_ships_spec(ships: Mapping[int, int]) -> str:
    """Format `{ship_id: count}` canonically for `PlannedAction.target_name`."""
    if not ships:
        return "none"
    return ",".join(f"s{int(sid)}={int(cnt)}" for sid, cnt in sorted(ships.items()))


def _catalog_ship_cargo(ship_id: int) -> int:
    """Return per-ship cargo capacity from the static catalog (`0` if unknown)."""
    slug = SHIP_SLUG_BY_KEY.get(f"s{ship_id}", "")
    entry = SHIPS.get(slug)
    if not isinstance(entry, dict):
        return 0
    stats = entry.get("stats")
    if not isinstance(stats, dict):
        return 0
    return max(0, parse_game_int(stats.get("cargo", 0)))


def alien_wave_page_to_dict(page: AlienWavePage) -> dict[str, object]:
    """Serialize `AlienWavePage` into a JSON-safe redacted dictionary."""
    return {
        "fleet_assembled": page.fleet_assembled,
        "wave_window": page.wave_window,
        "time_left": page.time_left,
        "time_left_seconds": page.time_left_seconds,
        "mypower": float(page.mypower),
        "start_fleet_strength": page.start_fleet_strength,
        "current_fleet_strength": page.current_fleet_strength,
        "current_fleet_strength_text": page.current_fleet_strength_text,
        "available_fleet_strength_text": page.available_fleet_strength_text,
        "ships": [
            {
                "ship_id": opt.ship_id,
                "name": opt.name,
                "available": opt.available,
                "power_per_ship": opt.power_per_ship,
                "selected": opt.selected,
                "min_count": opt.min_count,
            }
            for opt in page.ships
        ],
        "page_text": page.page_text,
        "attacks_used": page.attacks_used,
        "attacks_max": page.attacks_max,
        "emblems_looted": page.emblems_looted,
        "emblems_max": page.emblems_max,
        "spice_looted": page.spice_looted,
        "spice_limit": page.spice_limit,
        "unassembled_explicit": page.unassembled_explicit,
        "assembled_ships": [
            {
                "ship_id": row.ship_id,
                "name": row.name,
                "remaining": row.remaining,
                "start": row.start,
            }
            for row in page.assembled_ships
        ],
    }


def _validate_setup_plan(
    parsed: AlienWavePage,
    ships: Mapping[int, int],
) -> tuple[str | None, int, int, float]:
    """Validate requested ship map against parsed page, returning `(err, power, cargo, unused)`."""
    if parsed.fleet_assembled:
        return ("Aborted: alien wave fleet is already assembled for this wave.", 0, 0, 0.0)
    by_id = {opt.ship_id: opt for opt in parsed.ships}
    total_power = 0
    total_cargo = 0
    for sid, cnt in sorted(ships.items()):
        if sid not in by_id:
            return (f"Aborted: unknown alien ship id {sid}.", 0, 0, 0.0)
        opt = by_id[sid]
        if cnt < 0 or cnt < opt.min_count:
            return (
                f"Aborted: count {cnt} for ship {sid} ({opt.name}) is below minimum {opt.min_count}.",
                0,
                0,
                0.0,
            )
        if cnt > opt.available:
            return (
                f"Aborted: requested {cnt} of ship {sid} ({opt.name}) exceeds available {opt.available}.",
                0,
                0,
                0.0,
            )
        total_power += cnt * opt.power_per_ship
        total_cargo += cnt * _catalog_ship_cargo(sid)
    mypower_f = float(parsed.mypower)
    unused_power = round(mypower_f - float(total_power), 6)
    if float(total_power) > mypower_f:
        return (
            f"Aborted: planned power {total_power} exceeds mypower {mypower_f}.",
            total_power,
            total_cargo,
            unused_power,
        )
    return (None, total_power, total_cargo, unused_power)


def _find_ship_input(client: BrowserClientLike, ship_id: int) -> str | None:
    """Read back the current numeric string value of `#ship-<ship_id>` or `input[name=ship<ship_id>]`."""
    for by, sel in ((By.ID, f"ship-{ship_id}"), (By.CSS_SELECTOR, f'input[name="ship{ship_id}"]')):
        try:
            el = client.driver.find_element(by, sel)
            val = el.get_attribute("value")
            return "" if val is None else str(val).strip()
        except NoSuchElementException:
            continue
    return None


def _parse_strict_display_int(raw: str) -> int | None:
    if not _STRICT_INT_RE.match(raw):
        return None
    return parse_game_int(raw)


def _execute_live_setup(
    client: BrowserClientLike,
    parsed_before: AlienWavePage,
    planned_full: dict[int, int],
    unused_power: float,
) -> tuple[bool, str, str | None, AlienWavePage | None]:
    """Run live `app.setShip` -> read-back -> `app.setup` -> confirm check -> `app.send`."""
    client._switch_frame("F_Hauptframe")
    try:
        for opt in parsed_before.ships:
            client.driver.execute_script(f"app.setShip({int(opt.ship_id)}, {int(planned_full[opt.ship_id])});")
    except (WebDriverException, StaleElementReferenceException) as exc:
        return (False, f"Aborted: app.setShip execution failed: {exc}", None, None)

    for opt in parsed_before.ships:
        expected = planned_full[opt.ship_id]
        raw_back = _find_ship_input(client, opt.ship_id)
        if raw_back is None:
            return (False, f"Aborted: ship input #ship-{opt.ship_id} missing on read-back.", None, None)
        parsed_back = _parse_strict_display_int(raw_back)
        if parsed_back is None or parsed_back != expected:
            return (
                False,
                f"Aborted: ship-{opt.ship_id} read-back {raw_back!r} differs from planned {expected}.",
                None,
                None,
            )

    try:
        client.driver.execute_script("app.setup();")
        confirm_el = client.driver.find_element(By.ID, "setup-confirm")
    except (WebDriverException, NoSuchElementException, StaleElementReferenceException) as exc:
        return (False, f"Aborted: #setup-confirm not available after app.setup(): {exc}", None, None)
    if not confirm_el.is_displayed():
        return (False, "Aborted: #setup-confirm layer is not visible after app.setup().", None, None)

    try:
        miss_el = client.driver.find_element(By.ID, "miss-dmg")
    except (NoSuchElementException, StaleElementReferenceException) as exc:
        return (False, f"Aborted: #miss-dmg element missing inside #setup-confirm: {exc}", None, None)
    miss_raw = (miss_el.text or str(miss_el.get_attribute("textContent") or "")).strip()
    miss_val = _parse_strict_display_int(miss_raw)
    expected_confirm_unused = math.floor(max(0.0, unused_power))
    if miss_val is None or miss_val != expected_confirm_unused:
        return (
            False,
            f"Aborted: #miss-dmg {miss_raw!r} does not match expected unused power {expected_confirm_unused}.",
            None,
            None,
        )

    begin_page_load("internalAlien")
    call_with_interactive_priority(client._pace)
    nav_token = client._mark_frame_navigation("F_Hauptframe")
    client._switch_frame("F_Hauptframe")
    try:
        with page_nav_trigger_scope("internalAlien"):
            client.driver.execute_script("app.send();")
    except (WebDriverException, StaleElementReferenceException) as exc:
        return (False, f"Aborted: app.send() failed: {exc}", None, None)

    after_html = client._wait_frame_ready("F_Hauptframe", expected_action="internalAlien", nav_token=nav_token)
    parsed_after = parse_alien_page(after_html)
    redacted_html = redact_text(after_html)
    if not parsed_after.fleet_assembled:
        return (
            False,
            "Failed: page after app.send() still reports alien fleet is not assembled (no retry).",
            redacted_html,
            parsed_after,
        )
    return (True, "Alien wave fleet assembled successfully.", redacted_html, parsed_after)


def execute_alien_wave_setup_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedActionLike,
    ships: Mapping[int, int] | None = None,
    *,
    dry_run: bool = True,
) -> ExecutionResult:
    """Validate and optionally compose the weekly Alien Wave fleet (`ALIEN_WAVE_SETUP`)."""
    del state
    act = coerce_planned_action(action)
    clean_ships = (
        {int(k): int(v) for k, v in ships.items()} if ships is not None else parse_alien_ships_spec(act.target_name)
    )

    with page_purpose("alien", rank=RANK_ACTION):
        call_with_interactive_priority(client.ensure_in_game)
        before_html = client.open_alien_page("internalAlien", priority="interactive")
        parsed_before = parse_alien_page(before_html)
        err, total_power, total_cargo, unused_power = _validate_setup_plan(parsed_before, clean_ships)
        planned_counts = {str(sid): cnt for sid, cnt in sorted(clean_ships.items())}
        base_details: dict[str, object] = {
            "parsed": alien_wave_page_to_dict(parsed_before),
            "planned_counts": planned_counts,
            "total_power": total_power,
            "total_cargo_room": total_cargo,
            "unused_power": unused_power,
        }
        if err is not None:
            return ExecutionResult(
                executed=False,
                dry_run=dry_run,
                action=act,
                validated=False,
                validation_error=err,
                message=err,
                details=base_details,
            )
        if dry_run:
            return ExecutionResult(
                executed=False,
                dry_run=True,
                action=act,
                validated=True,
                message=(
                    f"[DRY-RUN] Alien wave setup valid: power {total_power}/{parsed_before.mypower}, "
                    f"cargo {total_cargo}, unused {unused_power}."
                ),
                details=base_details,
            )

        planned_full = {opt.ship_id: clean_ships.get(opt.ship_id, 0) for opt in parsed_before.ships}
        ok, live_msg, after_html, parsed_after = _execute_live_setup(client, parsed_before, planned_full, unused_power)

    live_details: dict[str, object] = {
        "parsed": alien_wave_page_to_dict(parsed_after)
        if parsed_after is not None
        else alien_wave_page_to_dict(parsed_before),
        "planned_counts": planned_counts,
        "total_power": total_power,
        "total_cargo_room": total_cargo,
        "unused_power": unused_power,
    }
    if after_html is not None:
        live_details["html"] = after_html
    if ok:
        ctx.executed_timestamps.append(ctx.clock())
    return ExecutionResult(
        executed=ok,
        dry_run=False,
        action=act,
        validated=ok,
        validation_error=None if ok else live_msg,
        message=live_msg,
        details=live_details,
    )


__all__ = [
    "alien_wave_page_to_dict",
    "execute_alien_wave_setup_impl",
    "format_alien_ships_spec",
    "parse_alien_ships_spec",
]
