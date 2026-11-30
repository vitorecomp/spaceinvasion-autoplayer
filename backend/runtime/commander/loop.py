"""Commander CLI parsing, tick cycle orchestration, and main process loop."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import logging
from pathlib import Path
import random
import signal
import sys
import threading
import time

import requests

from backend.core.config import StrategyConfig, load_strategy_config
from backend.core.gate_probation import compute_gate_probation_status
from backend.core.model import GameState
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime import reloader as _reloader
from backend.runtime.commander import wakeup as _wakeup
from backend.runtime.commander._inbox_sweep import run_post_tick_maintenance
from backend.runtime.commander._loop_recovery import (
    handle_api_tick_error,
    handle_unexpected_tick_error,
    maybe_report_sweep_gate_deferral,
    poll_control_and_resolve_config,
    report_commander_telemetry_safe,
)
from backend.runtime.commander._types import (
    LOOP_BOUNDARY_ERRORS,
    BotControlSnapshot,
    CommanderApiLike,
    CommanderOptions,
    LoopRuntimeState,
)
from backend.runtime.commander.errors import discover_commander_watch_paths as discover_commander_watch_paths
from backend.runtime.commander.errors import resolve_commander_command_timeout, safe_finite_float
from backend.runtime.commander.executor import run_commander_tick
from backend.runtime.commander.summary import next_full_buildings_at_after_tick, summarize_and_log_tick
from backend.runtime.commander_client import GameApiClient, GameApiError

LOGGER = logging.getLogger("backend.runtime.commander")


def build_commander_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the SpaceInvasion Commander."""
    parser = argparse.ArgumentParser(
        description="SpaceInvasion Commander: evaluates strategy and sends commands to game_api.py."
    )
    parser.add_argument(
        "--api-url",
        default="http://127.0.0.1:8787",
        help="Base URL of game_api.py (default: http://127.0.0.1:8787).",
    )
    parser.add_argument("--live", action="store_true", help="Send live commands (default is dry-run).")
    parser.add_argument("--once", action="store_true", help="Run one tick and exit.")
    parser.add_argument("--loop", action="store_true", help="Run continuously.")
    parser.add_argument(
        "--interval",
        type=float,
        default=0.0,
        help="Min seconds between batch wakeups (0 = use config.action_batch_interval_seconds).",
    )
    parser.add_argument("--max-ticks", type=int, default=0, help="Max ticks in loop mode (0=unlimited).")
    parser.add_argument(
        "--max-actions",
        type=int,
        default=None,
        help="Max accumulated ready actions sent per tick (default: 10 in --loop mode, 1 in --once mode).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional strategy config JSON path (defaults to active PostgreSQL database).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Directory for commander JSONL and readable `.log` files (default: logs).",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Hot-reload Commander automatically when strategy/commander files change.",
    )
    parser.add_argument(
        "--command-timeout",
        type=float,
        default=None,
        help="HTTP read timeout seconds for POST /command actions (default: env or 180.0).",
    )
    return parser


def parse_commander_options(argv: Sequence[str] | None = None) -> CommanderOptions:
    """Parse CLI arguments into a frozen ``CommanderOptions`` dataclass."""
    ns = build_commander_parser().parse_args(list(argv) if argv is not None else None)
    return CommanderOptions(
        api_url=str(ns.api_url),
        live=bool(ns.live),
        once=bool(ns.once),
        loop=bool(ns.loop),
        interval=float(ns.interval),
        max_ticks=int(ns.max_ticks),
        max_actions=int(ns.max_actions) if ns.max_actions is not None else None,
        config=ns.config,
        log_dir=ns.log_dir,
        reload=bool(ns.reload),
        command_timeout=resolve_commander_command_timeout(ns.command_timeout),
    )


def _should_fetch_buildings(snapshot: BotControlSnapshot, rt_state: LoopRuntimeState, *, now_mono: float) -> bool:
    if rt_state.fast_recovery_after_timeout or snapshot.stale_resume_observe_only:
        return False
    fresh_b = rt_state.last_full_buildings_at > 0.0 and (now_mono - rt_state.last_full_buildings_at) < 600.0
    return not fresh_b and not (snapshot.resuming_from_gate and fresh_b)


def _execute_and_summarize_tick(
    api: CommanderApiLike,
    opts: CommanderOptions,
    rt_state: LoopRuntimeState,
    snapshot: BotControlSnapshot,
    strategy_cfg: StrategyConfig,
    *,
    effective_live: bool,
    run_loop: bool,
    eff_min_interval_s: float,
    eff_max_idle_s: float,
    logger: logging.Logger,
    jitter_fn: Callable[[float, float], float],
    monotonic_fn: Callable[[], float],
) -> float | None:
    fast_recovery = rt_state.fast_recovery_after_timeout
    rt_state.fast_recovery_after_timeout = False
    need_buildings = False if fast_recovery else _should_fetch_buildings(snapshot, rt_state, now_mono=monotonic_fn())
    effective_max_actions = max(1, opts.max_actions if opts.max_actions is not None else (10 if run_loop else 1))
    eff_cleared_ts = _wakeup.resolve_snapshot_last_gate_cleared_ts(snapshot)
    eff_boot_ts = _wakeup.resolve_snapshot_api_boot_ts(snapshot)
    control_stops: list[str] = []
    state, actual_action, actual_result, next_action, outcomes = run_commander_tick(
        api,
        live=effective_live,
        max_actions=effective_max_actions,
        config=strategy_cfg,
        include_buildings=need_buildings,
        scanned_systems=snapshot.scanned_systems,
        throttle_cooldowns=snapshot.throttle_cooldowns,
        economy_sync_timestamps=snapshot.economy_sync_timestamps,
        fleet_slot_cooldowns=snapshot.fleet_slot_cooldowns,
        manual_queue=snapshot.manual_queue,
        transmitter_status=snapshot.transmitter_status,
        building_upgrades=snapshot.building_upgrades,
        synth_status=snapshot.synth_status,
        alien_status=snapshot.alien_status,
        merchant_status=snapshot.merchant_status,
        space_pass_status=snapshot.space_pass_status,
        specialization_status=snapshot.specialization_status,
        skip_economy_sync=fast_recovery or snapshot.stale_resume_observe_only or snapshot.planet_switch_hold_active,
        stale_resume_observe_only=snapshot.stale_resume_observe_only,
        stale_resume_awaiting_fresh_plan=snapshot.stale_resume_awaiting_fresh_plan,
        enemy_spy_watch_active=snapshot.enemy_spy_watch_active,
        seconds_since_last_valid_home_observation=snapshot.seconds_since_last_valid_home_observation,
        home_observation_known=snapshot.home_observation_known,
        last_gate_cleared_ts=eff_cleared_ts,
        api_boot_ts=eff_boot_ts,
        logger=logger,
        on_control_stop=control_stops.append,
    )
    prob_status = compute_gate_probation_status(
        eff_cleared_ts,
        strategy_cfg.gate_probation_minutes,
        state=state if isinstance(state, GameState) else None,
        captcha_blocked=snapshot.captcha_blocked,
        login_blocked=snapshot.login_blocked,
        api_boot_ts=eff_boot_ts,
    )
    rt_state.last_full_buildings_at = next_full_buildings_at_after_tick(
        rt_state.last_full_buildings_at, state, need_buildings, effective_live, outcomes, monotonic_fn(), api=api
    )
    sleep_s = summarize_and_log_tick(
        tick=rt_state.tick,
        mode_label="LIVE" if effective_live else "DRY-RUN",
        state=state,
        actual_action=actual_action,
        actual_result=actual_result,
        next_action=next_action,
        outcomes=outcomes,
        run_loop=run_loop and not control_stops,
        eff_min_interval_s=eff_min_interval_s,
        eff_max_idle_s=eff_max_idle_s,
        fleet_slot_cooldowns=snapshot.fleet_slot_cooldowns,
        log_dir=opts.log_dir,
        logger=logger,
        jitter_fn=jitter_fn,
        quiet_hours_active=is_quiet_hours_utc(strategy_cfg.operator_quiet_hours_utc),
        enemy_spy_watch_active=snapshot.enemy_spy_watch_active,
        gate_probation_active=prob_status.active,
        on_wake_computed=lambda ws, wr: report_commander_telemetry_safe(api, wake_seconds=ws, wake_reason=wr),
    )
    if control_stops:
        return max(3.0, min(8.0, eff_min_interval_s)) if run_loop else None
    return run_post_tick_maintenance(
        api,
        snapshot=snapshot,
        state=state,
        actual_action=actual_action,
        actual_result=actual_result,
        next_action=next_action,
        outcomes=outcomes,
        sleep_s=sleep_s,
        eff_min_interval_s=eff_min_interval_s,
        run_loop=run_loop,
        effective_live=effective_live,
        probation_active=prob_status.active,
        logger=logger,
    )


def _run_tick_cycle(
    api: CommanderApiLike,
    opts: CommanderOptions,
    rt_state: LoopRuntimeState,
    *,
    run_loop: bool,
    has_cli_interval: bool,
    cli_interval_s: float,
    config_loader: Callable[[Path | None], StrategyConfig],
    logger: logging.Logger,
    jitter_fn: Callable[[float, float], float],
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> tuple[int | None, float | None, float]:
    effective_live = opts.live
    eff_min_interval_s = cli_interval_s if has_cli_interval else 120.0
    try:
        strategy_cfg = config_loader(opts.config)
        eff_min_interval_s, eff_max_idle_s = _wakeup.resolve_wake_bounds(
            strategy_cfg, has_cli_interval=has_cli_interval, cli_interval_s=cli_interval_s
        )
        snapshot, strategy_cfg, effective_live, paused_via_ui, gate_sleep = poll_control_and_resolve_config(
            api,
            opts,
            strategy_cfg,
            rt_state,
            run_loop=run_loop,
            effective_live=effective_live,
            eff_min_interval_s=eff_min_interval_s,
            logger=logger,
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
        )
        if paused_via_ui:
            maybe_report_sweep_gate_deferral(api, snapshot, run_loop=run_loop, gate_sleep=gate_sleep)
            return None, gate_sleep, eff_min_interval_s
        eff_min_interval_s, eff_max_idle_s = _wakeup.resolve_wake_bounds(
            strategy_cfg, has_cli_interval=has_cli_interval, cli_interval_s=cli_interval_s
        )
        loop_sleep = _execute_and_summarize_tick(
            api,
            opts,
            rt_state,
            snapshot,
            strategy_cfg,
            effective_live=effective_live,
            run_loop=run_loop,
            eff_min_interval_s=eff_min_interval_s,
            eff_max_idle_s=eff_max_idle_s,
            logger=logger,
            jitter_fn=jitter_fn,
            monotonic_fn=monotonic_fn,
        )
        return None, loop_sleep, eff_min_interval_s
    except (requests.RequestException, GameApiError) as exc:
        rc, sleep_s = handle_api_tick_error(
            exc,
            api,
            opts,
            rt_state,
            eff_min_interval_s=eff_min_interval_s,
            run_loop=run_loop,
            logger=logger,
            jitter_fn=jitter_fn,
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
        )
        return rc, sleep_s, eff_min_interval_s
    except LOOP_BOUNDARY_ERRORS as exc:
        rc, sleep_s = handle_unexpected_tick_error(
            exc, rt_state, effective_live=effective_live, run_loop=run_loop, logger=logger
        )
        return rc, sleep_s, eff_min_interval_s


def _default_load_strategy_config(path: Path | None) -> StrategyConfig:
    if path is None:
        return StrategyConfig()
    return load_strategy_config(path)


def run_commander_loop(
    opts: CommanderOptions,
    *,
    api: CommanderApiLike | None = None,
    config_loader: Callable[[Path | None], StrategyConfig] = _default_load_strategy_config,
    logger: logging.Logger = LOGGER,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> int:
    """Run the commander tick loop until completion, error exit, or signal shutdown."""
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main else None

    def _shutdown_handler(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    if is_main:
        signal.signal(signal.SIGTERM, _shutdown_handler)
    config_loader(opts.config)
    client: CommanderApiLike = (
        api
        if api is not None
        else GameApiClient(
            base_url=opts.api_url,
            timeout=120.0,
            command_timeout=opts.command_timeout,
            bot_summary=True,
            compact_state=True,
        )
    )
    run_loop = opts.loop and not opts.once
    iv_f = safe_finite_float(opts.interval)
    has_cli_interval = iv_f is not None and iv_f > 0.0
    cli_interval_s = max(0.01, min(86400.0, iv_f)) if (has_cli_interval and iv_f is not None) else 0.0
    rt_state = LoopRuntimeState()

    try:
        while True:
            if opts.max_ticks > 0 and rt_state.tick >= opts.max_ticks:
                break
            rt_state.tick += 1
            rc, loop_sleep, eff_min = _run_tick_cycle(
                client,
                opts,
                rt_state,
                run_loop=run_loop,
                has_cli_interval=has_cli_interval,
                cli_interval_s=cli_interval_s,
                config_loader=config_loader,
                logger=logger,
                jitter_fn=jitter_fn,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
            )
            if rc is not None:
                return rc
            if not run_loop or (opts.max_ticks > 0 and rt_state.tick >= opts.max_ticks):
                break
            if loop_sleep is None:
                jitter_f = jitter_fn(0.5, 2.5) if eff_min >= 5.0 else 0.0
                loop_sleep = max(0.01, eff_min + jitter_f)
            sleep_fn(loop_sleep)
        return 0
    except KeyboardInterrupt:
        logger.info("[CMD] Stopped.")
        return 0
    finally:
        client.close()
        if is_main and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


def run_commander_main(
    argv: Sequence[str] | None = None,
    *,
    entrypoint: Path | None = None,
    repo_root: Path | None = None,
    api: CommanderApiLike | None = None,
    config_loader: Callable[[Path | None], StrategyConfig] = _default_load_strategy_config,
) -> int:
    """Top-level CLI entrypoint supporting ``--reload`` and delegating to ``run_commander_loop``."""
    opts = parse_commander_options(argv)
    if _reloader.should_spawn_reloader(opts.reload):
        resolved_entry = (entrypoint or Path(__file__)).resolve()
        resolved_root = (repo_root or Path(__file__).resolve().parents[3]).resolve()
        raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
        cmd = _reloader.current_python_cmd(resolved_entry, raw_argv)
        watches = discover_commander_watch_paths(resolved_root, resolved_entry)
        return int(_reloader.watch_and_run(label="CMD", cmd=cmd, watch_paths=watches))
    return run_commander_loop(opts, api=api, config_loader=config_loader)
