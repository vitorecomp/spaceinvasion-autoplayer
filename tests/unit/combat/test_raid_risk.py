"""Tests for the rule that leaves a raid target alone when a fleet sent there would be lost.

On 2026-11-22 twelve raids left for the inactive player at 02:266:08 with transports alone. Every spy
report of the planet hid its fleet and defence, the planner read that as none, and the first six
fleets were destroyed. A lost battle changed nothing in the plan.
"""

from __future__ import annotations

from backend.combat.raid_risk import RAID_RISK_BLOCK_SECONDS, raid_risk_reason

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


def test_a_lost_battle_blocks_a_target_whose_report_shows_no_fleet_and_no_defence() -> None:
    # 02:266:08: the report of 21:33 hid fleet and defence, the battle of 23:07 was lost.
    blocked = _reason(lost=True, battle_ts=BATTLE, hidden=True, spy_ts=BATTLE - 5600.0)
    assert blocked.startswith(f"Battle lost here on {DAY} and the spy report shows no fleet and no defence")
    # A later report that hides them again changes nothing.
    assert _reason(lost=True, battle_ts=BATTLE, hidden=True, spy_ts=BATTLE + 3600.0) == blocked
    # Nor does an older report that read them and found none: the battle proved it wrong.
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE - 3600.0) == blocked
    assert _reason(lost=True, battle_ts=BATTLE) == blocked  # no report at all
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE) == blocked  # a report of the same second is not later


def test_a_report_made_after_the_lost_battle_that_reads_the_defence_lifts_the_block() -> None:
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE + 1.0) == ""


def test_a_lost_battle_does_not_block_a_target_whose_defence_is_named() -> None:
    # 02:378:15 on 2026-11-16: lost once against a named defence, won six times after with more hulls.
    assert _reason(lost=True, battle_ts=BATTLE, spy_ts=BATTLE - 3600.0, shows_defence=True) == ""


def test_a_hidden_defence_blocks_a_target_until_a_battle_there_is_won_against_nothing() -> None:
    never_fought = _reason(hidden=True, spy_ts=BATTLE)
    assert never_fought.startswith("The spy report hides the fleet and defence of this planet (probe shot down)")
    # 02:400:05: its reports hide the defence too, and thirty raids came home with nothing lost on either side.
    assert _reason(hidden=True, spy_ts=BATTLE, battle_ts=BATTLE - 3600.0) == ""
    # 02:378:15 on 2026-11-17: fighters won and destroyed a defence the reports never showed.
    # Transports alone would meet it rebuilt.
    met = _reason(hidden=True, spy_ts=BATTLE, battle_ts=BATTLE - 3600.0, met_defence=True)
    assert met.startswith(f"The spy report hides the fleet and defence of this planet and the battle here on {DAY}")
    assert met.endswith(
        "destroyed defender units: no raid until a report names them or a battle here is won with nothing destroyed"
    )
    # A report that read the planet leaves the next raid to the combat simulator, whatever the battle destroyed.
    assert _reason(spy_ts=BATTLE, battle_ts=BATTLE - 3600.0, met_defence=True) == ""


def test_the_reasons_say_what_lifts_the_block_and_use_no_word_other_code_matches_on() -> None:
    lost = _reason(lost=True, battle_ts=BATTLE)
    hidden = _reason(hidden=True)
    met = _reason(hidden=True, battle_ts=BATTLE, met_defence=True)
    for reason in (lost, hidden):
        assert reason.endswith("no raid until a report names them or a battle here is won")
    for reason in (lost, hidden, met):
        low = reason.lower()
        # The attack handler reads "bash" as the 3-in-24-hours limit, and the colony planner lets a
        # probe through a block that says the target "can't be attacked".
        assert "bash" not in low and "can't be attacked" not in low and "cannot be attacked" not in low
    assert RAID_RISK_BLOCK_SECONDS == 30 * 86400.0
