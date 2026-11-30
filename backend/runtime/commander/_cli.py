"""CLI argument parser and option decoding for SpaceInvasion Commander."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from backend.runtime.commander._types import CommanderOptions
from backend.runtime.commander.errors import resolve_commander_command_timeout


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


__all__ = ["build_commander_parser", "parse_commander_options"]
