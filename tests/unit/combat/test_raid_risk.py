"""Tests for the rule that leaves a raid target alone when a fleet sent there would be lost.

On 2026-11-22 twelve raids left for the inactive player at 02:266:08 with transports alone. Every spy
report of the planet hid its fleet and defence, the planner read that as none, and the first six
fleets were destroyed. A lost battle changed nothing in the plan.
"""

from __future__ import annotations

from backend.combat.raid_risk import (
    RAID_RISK_BLOCK_SECONDS,
    SPY_HIDDEN_COOLDOWN_SECONDS,
    is_raid_risk_reason,
    raid_risk_reason,
    spy_cooldown_until_from_raid_risk,
)

BATTLE = 1_795_388_000.0  # when the lost battle was read from the inbox
DAY = "2026-11-22 20:07:10"  # its server time


def _reason(
    *,
    lost: bool = False,
    battle_ts: float = 0.0,
    met_defence: bool = False,
    hidden: bool = False,
    spy_ts: float = 0.0,
    shows_defence: bool = False,
) -> str:
    return raid_risk_reason(
        last_battle_lost=lost,
        last_battle_ts=battle_ts,
        last_battle_date=DAY if battle_ts > 0.0 else "",
        last_battle_met_defence=met_defence,
        defence_hidden=hidden,
        last_spy_ts=spy_ts,
        shows_defence=shows_defence,
    )


def test_a_target_with_nothing_against_it_is_raided() -> None:
    assert _reason() == ""
    assert _reason(spy_ts=BATTLE) == ""  # spied, fleet and defence read, never fought
    assert _reason(battle_ts=BATTLE, spy_ts=BATTLE - 600.0) == ""  # last battle won


def test_a_lost_battle_blocks_until_a_newer_clean_spy_report_arrives() -> None:
    # 02:266:08: the report of 21:33 hid fleet and defence, the battle of 23:07 was lost.
    blocked_hidden = _reason(lost=True, battle_ts=BATTLE, hidden=True, spy_ts=BATTLE - 5600.0)
    assert blocked_hidden.startswith(f"Battle lost here on {DAY} and the latest spy report hides the fleet and defence")
    # A later report that hides them again stays blocked.
    assert _reason(lost=True, battle_ts=BATTLE, hidden=True, spy_ts=BATTLE + 3600.0) == blocked_hidden
    # Non-hidden report from BEFORE or AT the lost battle does NOT lift the block (closes last_battle_ts >= last_spy_ts).
    blocked_stale = _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE - 3600.0)
    assert blocked_stale.startswith(f"Battle lost here on {DAY} with no newer clean spy report")
    assert _reason(lost=True, battle_ts=BATTLE) == blocked_stale
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE) == blocked_stale
    # Even if an old report named defence (`shows_defence=True`), pre-battle intel cannot lift a lost battle.
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE - 3600.0, shows_defence=True) == blocked_stale
    # Only a strictly newer non-hidden clean report lifts it.
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE + 1.0) == ""


def test_a_hidden_defence_always_blocks_attack_even_if_won_battles_came_after() -> None:
    never_fought = _reason(hidden=True, spy_ts=BATTLE)
    assert never_fought.startswith("The spy report hides the fleet and defence of this planet (probe shot down)")
    # Closes last_battle_ts >= last_spy_ts gap (e.g. 01:363:15, 02:378:15, 02:400:05): won battles never clear hidden report.
    won_after = _reason(hidden=True, spy_ts=BATTLE - 3600.0, battle_ts=BATTLE)
    assert won_after == never_fought
    won_before = _reason(hidden=True, spy_ts=BATTLE, battle_ts=BATTLE - 3600.0)
    assert won_before == never_fought
    met = _reason(hidden=True, spy_ts=BATTLE, battle_ts=BATTLE - 3600.0, met_defence=True)
    assert met.startswith(f"The spy report hides the fleet and defence of this planet and the battle here on {DAY}")
    assert met.endswith("destroyed defender units: no raid until a newer clean spy report reads fleet and defence")
    # A clean report that actually read fleet and defence leaves the next raid to the combat simulator.
    assert _reason(spy_ts=BATTLE, battle_ts=BATTLE - 3600.0, met_defence=True) == ""


def test_the_reasons_say_what_lifts_the_block_and_spy_cooldown_is_separate() -> None:
    lost = _reason(lost=True, battle_ts=BATTLE)
    hidden = _reason(hidden=True)
    met = _reason(hidden=True, battle_ts=BATTLE, met_defence=True)
    for reason in (lost, hidden, met):
        assert "no raid until a newer clean spy report reads fleet and defence" in reason
        assert is_raid_risk_reason(reason)
        low = reason.lower()
        assert "bash" not in low and "can't be attacked" not in low and "cannot be attacked" not in low
    assert RAID_RISK_BLOCK_SECONDS == 30 * 86400.0
    assert SPY_HIDDEN_COOLDOWN_SECONDS == 7 * 86400.0
    assert spy_cooldown_until_from_raid_risk(defence_hidden=True, last_spy_ts=BATTLE) == BATTLE + 7 * 86400.0
    assert spy_cooldown_until_from_raid_risk(defence_hidden=False, last_spy_ts=BATTLE) == 0.0
