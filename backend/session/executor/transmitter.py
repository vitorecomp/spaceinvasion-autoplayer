"""Daily Login Bonus and zero-Urplasma Interdimensional Transmitter execution collaborator."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import time

from backend.core.coercion import coerce_int
from backend.core.model import PlannedAction
from backend.core.transmitter_hold import TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED
from backend.parsing._header import parse_header_urplasma_balance
from backend.parsing._transmitter_extras import parse_transmitter_history_rows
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
from backend.session.executor._transmitter_hold_eval import (
    build_transmitter_idle_extra,
    compute_post_spin_hold_extras,
)
from backend.session.executor._transmitter_multi import (
    build_multi_guard_outcome,
    capture_redacted_transmitter_frames,
    evaluate_post_spin_multi_metrics,
    evaluate_transmitter_multi_guard,
)
from backend.session.executor._transmitter_spin import (
    check_transmitter_pre_spin_guards,
    click_free_transmitter_submit_and_wait,
    compute_transmitter_hold_state,
    extract_transmitter_exec_request,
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
        self, client: BrowserClientLike, hw_pid: int | None, daily_info: Mapping[str, object]
    ) -> tuple[bool, str]:
        """Collect the Command Central (`internalHome`) Daily Login Bonus popup targeting Homeworld `#tpid`."""
        return collect_daily_login_bonus_impl(self._ctx, client, hw_pid, daily_info)

    def _refresh_post_spin_state(
        self, client: BrowserClientLike, state: GameState, effective_action: PlannedAction, after_html: str
    ) -> GameState | None:
        with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
            ov = read_planets_overview_safe(client)
            return self._selector.build_updated_state(client, state, effective_action, ov, page_html=after_html)
        return None

    def _verify_and_finalize_spin(
        self,
        client: BrowserClientLike,
        state: GameState,
        eff_act: PlannedAction,
        info: Mapping[str, object],
        after_html: str,
        *,
        before_html: str = "",
        hw_coords: str,
        daily_collected: bool,
        hold_state: Mapping[str, object],
        meta_fn: Callable[[Mapping[str, object]], dict[str, object]],
        ajax_win_hint: str = "",
        play_count: int = 1,
        include_frames: bool = False,
        frames_before: Mapping[str, object] | None = None,
        frames_after: Mapping[str, object] | None = None,
        guard_verdict: Mapping[str, object] | None = None,
    ) -> ExecutionResult:
        free_before = coerce_int(info.get("free_spins"), 0)
        after_info = parse_transmitter_page(after_html)
        free_after = coerce_int(after_info.get("free_spins"), 0)
        raw_rew = safe_str(after_info.get("latest_reward") or "").strip()
        prev_rew, prev_date = (
            safe_str(info.get("latest_reward") or "").strip(),
            safe_str(info.get("latest_date") or "").strip(),
        )
        after_date = safe_str(after_info.get("latest_date") or "").strip()
        rew_from_table = bool(raw_rew and (raw_rew != prev_rew or after_date != prev_date))
        hint_clean = safe_str(ajax_win_hint or "").strip()
        reward_txt = raw_rew if (rew_from_table or not hint_clean) else hint_clean
        if reward_txt and reward_txt != raw_rew:
            after_info = {**after_info, "latest_reward": reward_txt}
        rew_changed = bool(reward_txt and (reward_txt != prev_rew or after_date != prev_date))
        raw_ub = info.get("urplasma_balance")
        ub = int(raw_ub) if isinstance(raw_ub, int) and not isinstance(raw_ub, bool) else None
        ua = parse_header_urplasma_balance(after_html) if after_html else None
        multi = evaluate_post_spin_multi_metrics(
            play_count=play_count,
            before_html=before_html,
            after_html=after_html,
            free_before=free_before,
            free_after=free_after,
            urplasma_before=ub,
            urplasma_after=ua,
            ajax_win_hint=hint_clean,
        )
        prizes_raw = multi.get("prizes")
        spin_ok = (
            not after_html
            or free_after < free_before
            or rew_changed
            or bool(isinstance(prizes_raw, list) and prizes_raw)
        )
        hold_ex = compute_post_spin_hold_extras(
            after_info, after_html, hold_state, spin_verified=spin_ok, rew_changed=rew_changed
        )
        hist_rows = parse_transmitter_history_rows(after_html) if after_html else []
        bal = ua if ua is not None else ub
        ur_changed = bool(multi.get("urplasma_changed"))
        details: dict[str, object] | None = (
            {
                **multi,
                "multi_spin_locked": ur_changed or bool(guard_verdict and guard_verdict.get("multi_spin_locked")),
                **({"guard_verdict": dict(guard_verdict)} if guard_verdict is not None else {}),
                **({"frames_before": dict(frames_before)} if frames_before is not None else {}),
                **({"frames_after": dict(frames_after)} if frames_after is not None else {}),
            }
            if (play_count in (5, 10) or include_frames or ur_changed)
            else None
        )
        base_meta = {**after_info, **hold_ex, **multi, "history_rows": hist_rows, "urplasma_balance": bal}
        if not spin_ok:
            self.last_transmitter_info = meta_fn({**base_meta, "activated": False})
            return ExecutionResult(
                executed=False,
                dry_run=False,
                action=eff_act,
                validated=False,
                details=details,
                message=f"Aborted: Interdimensional Transmitter free charges did not decrease (before={free_before}, after={free_after}).",
                validation_error=f"Free spin count unchanged ({free_before} -> {free_after}).",
            )
        self.last_transmitter_info = meta_fn({**base_meta, "activated": True, "before_free_spins": free_before})
        self._ctx.executed_timestamps.append(self._ctx.clock())
        updated_state = self._refresh_post_spin_state(client, state, eff_act, after_html)
        bonus_p = "Collected daily login bonus on Command Central; " if daily_collected else ""
        hw_l = f" on Homeworld [{hw_coords}]" if hw_coords else ""
        cnt_l = f" x{play_count}" if play_count in (5, 10) else ""
        rew_n = f" — Won: {reward_txt}" if reward_txt else ""
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=eff_act,
            updated_state=updated_state,
            validated=True,
            details=details,
            message=f"{bonus_p}Activated free daily Interdimensional Transmitter spin{cnt_l}{hw_l} (charges {free_before} -> {free_after}){rew_n}.",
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
        def _switch(href: object, src_id: int) -> tuple[str, dict[str, object]]:
            sw_h, sw_i = switch_transmitter_to_free_src(
                self._ctx,
                self._selector,
                client,
                html,
                info,
                hw_pid,
                multi_planet,
                target_src_href=safe_str(href),
                expected_src_id=src_id,
            )
            return sw_h, dict(sw_i)

        spendable = coerce_int(hold_state.get("spendable_spins"), 0)
        hold_active = bool(hold_state.get("hold_active"))
        cur_src = coerce_int(info.get("idt_src"), 1)
        gift_src = coerce_int(info.get("gift_src_id"), 0)
        if not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED:
            if cur_src != 1 and info.get("free_src_href"):
                html, info = _switch(info["free_src_href"], 1)
            info["urplasma_balance"] = parse_header_urplasma_balance(html)
            return html, info, 1
        if spendable > 0:
            if hold_active and gift_src not in (0, 1, 3) and cur_src == gift_src and info.get("free_src_href"):
                html, info = _switch(info["free_src_href"], 1)
            elif (
                not hold_active
                and (not info.get("can_activate_free") or coerce_int(info.get("charges"), 0) <= 0)
                and coerce_int(info.get("gift_spins"), 0) > 0
                and gift_src not in (0, 1, 3)
                and cur_src != gift_src
                and info.get("gift_src_href")
            ):
                html, info = _switch(info["gift_src_href"], gift_src)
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

    def _prepare_transmitter_page(
        self,
        client: BrowserClientLike,
        state: GameState,
        eff_act: PlannedAction,
        hw_pid: int | None,
        hw_coords: str,
        multi_planet: bool,
        *,
        dry_run: bool,
    ) -> tuple[dict[str, object] | None, ExecutionResult | None]:
        daily_info, daily_checked, daily_seen, daily_collected = (
            ({}, False, False, False) if dry_run else self._collect_home_bonus(client, hw_pid)
        )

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
            return None, tm_abort(eff_act, nav_err)
        now_ts = time.time()
        if dry_run:
            info: dict[str, object] = dict(parse_transmitter_page(html))
            info["urplasma_balance"] = parse_header_urplasma_balance(html)
            hold_state = compute_transmitter_hold_state(state, daily_info, info, daily_collected=False, now_ts=now_ts)
            allowed_src_id = coerce_int(info.get("idt_src"), 1)
        else:
            html, sw_info = switch_transmitter_to_free_src(
                self._ctx, self._selector, client, html, parse_transmitter_page(html), hw_pid, multi_planet
            )
            hold_state = compute_transmitter_hold_state(
                state, daily_info, sw_info, daily_collected=daily_collected, now_ts=now_ts
            )
            html, info, allowed_src_id = self._select_allowed_pool_src(
                client, html, dict(sw_info), hold_state, hw_pid, multi_planet
            )
            hold_state = compute_transmitter_hold_state(
                state, daily_info, info, daily_collected=daily_collected, now_ts=now_ts
            )
        idle_extra = build_transmitter_idle_extra(html, info, hold_state)
        if multi_planet and hw_pid is not None and html:
            obs_tm_pid = extract_selected_planet_id(html, "internalTransmitter")
            if obs_tm_pid is not None and obs_tm_pid != hw_pid:
                self.last_transmitter_info = _meta(idle_extra)
                msg = f"Active planet mismatch on internalTransmitter (observed={obs_tm_pid}, expected Homeworld={hw_pid} [{hw_coords}]); aborted."
                return None, tm_abort(eff_act, msg)
        self.last_transmitter_info = _meta(idle_extra)
        return {
            "html": html,
            "info": info,
            "hold_state": hold_state,
            "allowed_src_id": allowed_src_id,
            "idle_extra": idle_extra,
            "meta_fn": _meta,
            "daily_seen": daily_seen,
            "daily_collected": daily_collected,
        }, None

    def execute_activate_transmitter(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: ActionInput,
        *,
        dry_run: bool = False,
    ) -> ExecutionResult:
        """Collect daily bonus (unless dry-run) and inspect or activate free IDT charges (`1|5|10`)."""
        act = as_planned_action(action)
        self.last_transmitter_info = None
        play_count, include_frames, multi_locked, lock_reason = extract_transmitter_exec_request(state)
        call_with_interactive_priority(client.ensure_in_game)
        hw_pid, hw_coords, multi_planet, eff_act = resolve_homeworld_target(state, act)
        prep, err_res = self._prepare_transmitter_page(
            client, state, eff_act, hw_pid, hw_coords, multi_planet, dry_run=dry_run
        )
        if err_res is not None or prep is None:
            return err_res if err_res is not None else tm_abort(eff_act, "Missing transmitter page context.")
        html = str(prep["html"])
        info = prep["info"]
        hold_state = prep["hold_state"]
        allowed_src_id = int(prep["allowed_src_id"])  # type: ignore[call-overload]
        idle_extra = prep["idle_extra"]
        meta_fn = prep["meta_fn"]
        assert (
            isinstance(info, dict)
            and isinstance(hold_state, dict)
            and isinstance(idle_extra, dict)
            and callable(meta_fn)
        )
        if not dry_run and play_count == 1:
            pre_res = check_transmitter_pre_spin_guards(
                info,
                eff_act,
                daily_bonus_seen=bool(prep["daily_seen"]),
                daily_bonus_collected=bool(prep["daily_collected"]),
                hold_decision=hold_state,
                play_count=1,
            )
            if pre_res is not None:
                return pre_res
        frames_before = capture_redacted_transmitter_frames(client, fallback_html=html) if include_frames else None
        verdict = evaluate_transmitter_multi_guard(
            client,
            html,
            info,
            hold_state,
            play_count=play_count,
            allowed_src_id=allowed_src_id,
            multi_spin_locked=multi_locked,
            lock_reason=lock_reason,
        )
        if dry_run:
            return build_multi_guard_outcome(eff_act, verdict, dry_run=True, frames_before=frames_before)
        if not bool(verdict.get("allowed")):
            return build_multi_guard_outcome(eff_act, verdict, dry_run=False, frames_before=frames_before)
        clicked, after_html, timed_out, ajax_hint = click_free_transmitter_submit_and_wait(
            self._ctx, client, allowed_src_id=allowed_src_id, play_count=play_count
        )
        if not clicked:
            return tm_abort(eff_act, f"Missing #{verdict.get('button_id', 'tm.submit')} button on internalTransmitter.")
        if timed_out:
            self.last_transmitter_info = meta_fn({**idle_extra, "confirm_timeout": True})
            return tm_abort(
                eff_act,
                "Interdimensional Transmitter spin result could not be confirmed within 20s (neither AJAX DOM update nor frame reload observed).",
            )
        frames_after = capture_redacted_transmitter_frames(client, fallback_html=after_html) if include_frames else None
        return self._verify_and_finalize_spin(
            client,
            state,
            eff_act,
            info,
            after_html,
            before_html=html,
            hw_coords=hw_coords,
            daily_collected=bool(prep["daily_collected"]),
            hold_state=hold_state,
            meta_fn=meta_fn,
            ajax_win_hint=ajax_hint,
            play_count=play_count,
            include_frames=include_frames,
            frames_before=frames_before,
            frames_after=frames_after,
            guard_verdict=verdict,
        )
