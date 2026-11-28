"""Daily Login Bonus and zero-Urplasma Interdimensional Transmitter execution collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import time

from backend.core.coercion import coerce_int
from backend.core.model import PlannedAction
from backend.core.transmitter_hold import TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED
from backend.parsing._header import parse_header_urplasma_balance
from backend.parsing._transmitter_extras import (
    parse_transmitter_date_day,
    parse_transmitter_history_entries,
    parse_transmitter_history_rows,
)
from backend.parsing.account_pages import parse_daily_login_bonus, parse_transmitter_page
from backend.parsing.models import GameState
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._planet_state import (
    ActionInput,
    as_planned_action,
    extract_selected_planet_id,
    read_planets_overview_safe,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._transmitter_bonus import collect_daily_login_bonus_impl
from backend.session.executor._transmitter_hold_eval import compute_post_spin_hold_extras
from backend.session.executor._transmitter_spin import (
    check_transmitter_live_dom_guard,
    check_transmitter_pre_spin_guards,
    click_free_transmitter_submit_and_wait,
    compute_transmitter_hold_state,
    navigate_transmitter_on_homeworld,
    resolve_homeworld_target,
    switch_transmitter_to_free_src,
    tm_abort,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority, safe_str
from backend.session.executor.planet_select import PlanetSelector


class TransmitterOps:
    """Explicit collaborator owning Daily Login Bonus collection and free Interdimensional Transmitter spins."""

    def __init__(self, ctx: ExecutorContext, selector: PlanetSelector) -> None:
        self._ctx = ctx
        self._selector = selector
        self.last_transmitter_info: dict[str, object] | None = None

    def collect_daily_login_bonus_on_home(
        self,
        client: BrowserClientLike,
        hw_pid: int | None,
        daily_info: Mapping[str, object],
    ) -> tuple[bool, str]:
        """Collect the Command Central (`internalHome`) Daily Login Bonus popup targeting Homeworld `#tpid`."""
        return collect_daily_login_bonus_impl(self._ctx, client, hw_pid, daily_info)

    def _refresh_post_spin_state(
        self,
        client: BrowserClientLike,
        state: GameState,
        effective_action: PlannedAction,
        after_html: str,
    ) -> GameState | None:
        with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
            updated_planets = read_planets_overview_safe(client)
            return self._selector.build_updated_state(
                client,
                state,
                effective_action,
                updated_planets,
                page_html=after_html,
            )
        return None

    def _verify_and_finalize_spin(
        self,
        client: BrowserClientLike,
        state: GameState,
        eff_act: PlannedAction,
        info: Mapping[str, object],
        after_html: str,
        *,
        hw_coords: str,
        daily_collected: bool,
        hold_state: Mapping[str, object],
        meta_fn: Callable[[Mapping[str, object]], dict[str, object]],
        ajax_win_hint: str = "",
    ) -> ExecutionResult:
        free_before = coerce_int(info.get("free_spins"), 0)
        after_info = parse_transmitter_page(after_html)
        free_after = coerce_int(after_info.get("free_spins"), 0)
        raw_rew = safe_str(after_info.get("latest_reward") or "").strip()
        prev_reward = safe_str(info.get("latest_reward") or "").strip()
        prev_date = safe_str(info.get("latest_date") or "").strip()
        after_date = safe_str(after_info.get("latest_date") or "").strip()
        rew_from_table = bool(raw_rew and (raw_rew != prev_reward or after_date != prev_date))
        hint_clean = safe_str(ajax_win_hint or "").strip()
        reward_txt = raw_rew if (rew_from_table or not hint_clean) else hint_clean
        if reward_txt and reward_txt != raw_rew:
            after_info = {**after_info, "latest_reward": reward_txt}
        rew_changed = bool(reward_txt and (reward_txt != prev_reward or after_date != prev_date))
        spin_verified = not after_html or free_after < free_before or rew_changed
        hold_extras = compute_post_spin_hold_extras(
            after_info, after_html, hold_state, spin_verified=spin_verified, rew_changed=rew_changed
        )
        hist_rows = parse_transmitter_history_rows(after_html) if after_html else []
        after_bal = parse_header_urplasma_balance(after_html) if after_html else None
        bal = after_bal if after_bal is not None else info.get("urplasma_balance")
        if not spin_verified:
            self.last_transmitter_info = meta_fn(
                {**after_info, **hold_extras, "history_rows": hist_rows, "activated": False, "urplasma_balance": bal}
            )
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=eff_act,
                message=(
                    f"Aborted: Interdimensional Transmitter free charges did not decrease "
                    f"(before={free_before}, after={free_after})."
                ),
                validated=False,
                validation_error=f"Free spin count unchanged ({free_before} -> {free_after}).",
            )
        self.last_transmitter_info = meta_fn(
            {
                **after_info,
                **hold_extras,
                "history_rows": hist_rows,
                "activated": True,
                "before_free_spins": free_before,
                "urplasma_balance": bal,
            }
        )
        self._ctx.executed_timestamps.append(self._ctx.clock())
        updated_state = self._refresh_post_spin_state(client, state, eff_act, after_html)
        bonus_prefix = "Collected daily login bonus on Command Central; " if daily_collected else ""
        hw_label = f" on Homeworld [{hw_coords}]" if hw_coords else ""
        reward_note = f" — Won: {reward_txt}" if reward_txt else ""
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=eff_act,
            message=(
                f"{bonus_prefix}Activated free daily Interdimensional Transmitter spin{hw_label} "
                f"(charges {free_before} -> {free_after}){reward_note}."
            ),
            updated_state=updated_state,
            validated=True,
        )

    def _select_allowed_pool_src(
        self,
        client: BrowserClientLike,
        html: str,
        info: dict[str, object],
        hold_state: Mapping[str, object],
        hw_pid: int | None,
        multi_planet: bool,
    ) -> tuple[str, dict[str, object], int]:
        spendable = coerce_int(hold_state.get("spendable_spins"), 0)
        hold_active = bool(hold_state.get("hold_active"))
        cur_src = coerce_int(info.get("idt_src"), 1)
        gift_src = coerce_int(info.get("gift_src_id"), 0)
        if not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED:
            if cur_src != 1 and info.get("free_src_href"):
                html, sw_info = switch_transmitter_to_free_src(
                    self._ctx,
                    self._selector,
                    client,
                    html,
                    info,
                    hw_pid,
                    multi_planet,
                    target_src_href=safe_str(info["free_src_href"]),
                    expected_src_id=1,
                )
                info = dict(sw_info)
            info["urplasma_balance"] = parse_header_urplasma_balance(html)
            return html, info, 1
        if spendable > 0:
            if hold_active and gift_src not in (0, 1, 3) and cur_src == gift_src and info.get("free_src_href"):
                html, sw_info = switch_transmitter_to_free_src(
                    self._ctx,
                    self._selector,
                    client,
                    html,
                    info,
                    hw_pid,
                    multi_planet,
                    target_src_href=safe_str(info["free_src_href"]),
                    expected_src_id=1,
                )
                info = dict(sw_info)
            elif (
                not hold_active
                and (not info.get("can_activate_free") or coerce_int(info.get("charges"), 0) <= 0)
                and coerce_int(info.get("gift_spins"), 0) > 0
                and gift_src not in (0, 1, 3)
                and cur_src != gift_src
                and info.get("gift_src_href")
            ):
                html, sw_info = switch_transmitter_to_free_src(
                    self._ctx,
                    self._selector,
                    client,
                    html,
                    info,
                    hw_pid,
                    multi_planet,
                    target_src_href=safe_str(info["gift_src_href"]),
                    expected_src_id=gift_src,
                )
                info = dict(sw_info)
        info["urplasma_balance"] = parse_header_urplasma_balance(html)
        obs_src = coerce_int(info.get("idt_src"), 1)
        obs_gift = coerce_int(info.get("gift_src_id"), 0)
        allowed_src_id = obs_src if (not hold_active and obs_gift not in (0, 1, 3) and obs_src == obs_gift) else 1
        return html, info, allowed_src_id

    def _collect_home_bonus(
        self,
        client: BrowserClientLike,
        hw_pid: int | None,
    ) -> tuple[dict[str, object], bool, bool, bool]:
        home_raw = call_with_interactive_priority(client.navigate_menu, "internalHome")
        home_html = home_raw if isinstance(home_raw, str) else ""
        daily_info = parse_daily_login_bonus(home_html)
        daily_checked = bool(home_html)
        daily_seen = bool(daily_info.get("present"))
        daily_collected = self.collect_daily_login_bonus_on_home(client, hw_pid, daily_info)[0] if daily_seen else False
        return dict(daily_info), daily_checked, daily_seen, daily_collected

    def execute_activate_transmitter(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: ActionInput,
    ) -> ExecutionResult:
        """Collect daily bonus on Homeworld and activate a free Interdimensional Transmitter charge."""
        act = as_planned_action(action)
        self.last_transmitter_info = None
        call_with_interactive_priority(client.ensure_in_game)

        hw_pid, hw_coords, multi_planet, eff_act = resolve_homeworld_target(state, act)
        daily_info, daily_checked, daily_seen, daily_collected = self._collect_home_bonus(client, hw_pid)

        def _meta(extra: Mapping[str, object]) -> dict[str, object]:
            return {
                **extra,
                "daily_bonus_checked": daily_checked,
                "daily_bonus_seen": daily_seen,
                "daily_bonus_collected": daily_collected,
                "homeworld_planet_id": hw_pid,
                "homeworld_coords": hw_coords,
            }

        html, nav_err = navigate_transmitter_on_homeworld(
            self._selector, client, state, hw_pid, hw_coords, multi_planet
        )
        if nav_err is not None:
            self.last_transmitter_info = _meta({"has_form": False, "free_spins": None, "activated": False})
            return tm_abort(eff_act, nav_err)

        html, sw_info = switch_transmitter_to_free_src(
            self._ctx, self._selector, client, html, parse_transmitter_page(html), hw_pid, multi_planet
        )
        now_ts = time.time()
        info = dict(sw_info)
        hold_state = compute_transmitter_hold_state(
            state, daily_info, info, daily_collected=daily_collected, now_ts=now_ts
        )
        html, info, allowed_src_id = self._select_allowed_pool_src(client, html, info, hold_state, hw_pid, multi_planet)
        hold_state = compute_transmitter_hold_state(
            state, daily_info, info, daily_collected=daily_collected, now_ts=now_ts
        )
        idle_extra = {
            **info,
            **hold_state,
            "latest_reward_day": parse_transmitter_date_day(info.get("latest_date")),
            "history_entries": parse_transmitter_history_entries(html) if html else [],
            "history_rows": parse_transmitter_history_rows(html) if html else [],
            "activated": False,
        }
        if multi_planet and hw_pid is not None and html:
            obs_tm_pid = extract_selected_planet_id(html, "internalTransmitter")
            if obs_tm_pid is not None and obs_tm_pid != hw_pid:
                self.last_transmitter_info = _meta(idle_extra)
                return tm_abort(
                    eff_act,
                    f"Active planet mismatch on internalTransmitter (observed={obs_tm_pid}, "
                    f"expected Homeworld={hw_pid} [{hw_coords}]); aborted.",
                )

        self.last_transmitter_info = _meta(idle_extra)
        pre_res = check_transmitter_pre_spin_guards(
            info, eff_act, daily_bonus_seen=daily_seen, daily_bonus_collected=daily_collected, hold_decision=hold_state
        )
        if pre_res is not None:
            return pre_res

        dom_err = check_transmitter_live_dom_guard(client, allowed_src_id=allowed_src_id)
        if dom_err is not None:
            return tm_abort(eff_act, dom_err)

        clicked, after_html, timed_out, ajax_hint = click_free_transmitter_submit_and_wait(
            self._ctx, client, allowed_src_id=allowed_src_id
        )
        if not clicked:
            return tm_abort(eff_act, "Missing #tm.submit button on internalTransmitter.")
        if timed_out:
            self.last_transmitter_info = _meta({**idle_extra, "confirm_timeout": True})
            return tm_abort(
                eff_act,
                "Interdimensional Transmitter spin result could not be confirmed within 20s "
                "(neither AJAX DOM update nor frame reload observed).",
            )
        return self._verify_and_finalize_spin(
            client,
            state,
            eff_act,
            info,
            after_html,
            hw_coords=hw_coords,
            daily_collected=daily_collected,
            hold_state=hold_state,
            meta_fn=_meta,
            ajax_win_hint=ajax_hint,
        )
