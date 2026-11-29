"""Unit tests for `internalSynth` Node Upgrade tier math, DOM parser, and pre-click safety guards."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from backend.core.synth import (
    SYNTH_UPGRADE_MAX_TIER,
    next_synth_upgrade_tier,
    plan_affordable_synth_upgrade_tiers,
    synth_upgrade_tier_cost,
    synth_upgrade_tier_table,
)
from backend.parsing.synth_upgrade import (
    parse_synth_upgrade_panel,
    read_synth_balances,
    synth_balances_unchanged,
    verify_live_synth_upgrade_control,
    verify_synth_upgrade_confirm_dialog,
)

_OVER_BUDGET_HTML = (Path(__file__).resolve().parents[2] / "fixtures" / "internal_synth_over_budget.html").read_text(
    encoding="utf-8"
)


def _build_upgrades_section(
    *,
    current_tier: int = 0,
    energy: int = 2_000_000,
    panel_visible: bool = True,
    price_overrides: dict[int, str] | None = None,
    row_extra: dict[int, str] | None = None,
    btn_override: dict[int, str] | None = None,
    icon_override: dict[int, str] | None = None,
) -> str:
    rows: list[str] = []
    overrides_p = price_overrides or {}
    extras = row_extra or {}
    btn_ovr = btn_override or {}
    icon_ovr = icon_override or {}
    nxt = current_tier + 1 if current_tier < SYNTH_UPGRADE_MAX_TIER else None
    for t in range(1, SYNTH_UPGRADE_MAX_TIER + 1):
        cost = synth_upgrade_tier_cost(t)
        cost_txt = overrides_p.get(t, f"{cost:,}".replace(",", "."))
        icon_src = icon_ovr.get(t, "/images/synth/synth.png")
        if t in btn_ovr:
            ctrl = btn_ovr[t]
        elif nxt is not None and t == nxt:
            if energy >= cost:
                ctrl = (
                    '<button class="btn save-cta glow" style="background: var(--ui-color);" '
                    "onclick=\"location.href='indexInternal.es?action=internalSynth&amp;synthup=1&amp;sid=SECRET_SID';\">"
                    "Upgrade</button>"
                )
            else:
                ctrl = '<button class="btn save-cta" style="background: #555;">Upgrade</button>'
        else:
            ctrl = ""
        op_attr = ' style=";"' if t <= current_tier + 1 else ' style="opacity: 0.6;"'
        rows.append(
            f'<tr class="nachricht hover-gray"{op_attr}>'
            f'<td align="center" style="font-size: 14px; font-weight: bolder;"> Tier {t} </td>'
            f'<td align="right"><table><tbody><tr><td style="font-size: 14px;"> {cost_txt} {extras.get(t, "")}</td>'
            f'<td><img src="{icon_src}" style="width: 30px;"/></td></tr></tbody></table></td>'
            f'<td align="center">{ctrl}</td></tr>'
        )
    panel_cls = "synth-panel show" if panel_visible else "synth-panel"
    return (
        '<div id="resBar"><span data-global-urplasma="1250">1250</span></div>'
        '<div class="synth-tabs">'
        '<button class="synth-tab is-active" id="tab-network">Network</button>'
        '<button class="synth-tab" id="tab-upgrades">Upgrades</button>'
        "</div>"
        f'<section class="{panel_cls}" id="panel-upgrades">'
        "<div>Each development tier costs more Synth Energy.</div>"
        '<div class="upassi-entry">'
        '<a class="btn-activate" href="indexInternal.es?action=internalSynth&amp;activateSynthAssi=1&amp;sid=SECRET_SID">'
        "activate</a></div>"
        f"<table><tbody>{''.join(rows)}</tbody></table></section>"
    )


def _with_synth_params(
    *,
    current_tier: int = 0,
    energy: int = 2_000_000,
    deleted: bool = False,
    panel_visible: bool = True,
    **kwargs: object,
) -> str:
    html = re.sub(r"\bres\s*:\s*\[[^\]]+\]", f"res:[{energy},0,0,0,0,0]", _OVER_BUDGET_HTML, count=1)
    html = html.replace('"synth":0', f'"synth":{current_tier}')
    if deleted:
        html = html.replace('"deleted":false', '"deleted":true')
    upgrades_html = _build_upgrades_section(
        current_tier=current_tier,
        energy=energy,
        panel_visible=panel_visible,
        price_overrides=kwargs.get("price_overrides"),  # type: ignore[arg-type]
        row_extra=kwargs.get("row_extra"),  # type: ignore[arg-type]
        btn_override=kwargs.get("btn_override"),  # type: ignore[arg-type]
        icon_override=kwargs.get("icon_override"),  # type: ignore[arg-type]
    )
    return html.replace("</body>", f"{upgrades_html}</body>")


def test_tier_table_math_and_planning() -> None:
    table = synth_upgrade_tier_table()
    assert len(table) == 30
    assert table[1] == 10_000
    for tier in range(2, 31):
        assert table[tier] == (table[tier - 1] * 3) // 2
    assert sum(table[t] for t in range(1, 12)) == 1_709_926
    assert synth_upgrade_tier_cost(12) == 864_960

    with pytest.raises(ValueError):
        synth_upgrade_tier_cost(0)
    with pytest.raises(ValueError):
        synth_upgrade_tier_cost(31)

    steps = plan_affordable_synth_upgrade_tiers(0, 2_000_000)
    assert [t for t, _ in steps] == list(range(1, 12))
    assert sum(c for _, c in steps) == 1_709_926
    assert plan_affordable_synth_upgrade_tiers(0, 2_000_000, max_tiers=3) == [
        (1, 10_000),
        (2, 15_000),
        (3, 22_500),
    ]
    assert next_synth_upgrade_tier(30, 99_999_999) == (None, None, False)


def test_parse_real_over_budget_fixture_with_upgrades_panel() -> None:
    closed_insp = parse_synth_upgrade_panel(_with_synth_params(panel_visible=False))
    assert closed_insp.blocked_code == "synth_upgrades_tab_inactive"
    assert closed_insp.current_tier == 0
    assert closed_insp.energy == 2_000_000
    assert closed_insp.over_budget == 6

    insp = parse_synth_upgrade_panel(_with_synth_params(current_tier=0, energy=2_000_000, panel_visible=True))
    assert insp.blocked_reason is None
    assert insp.panel_visible is True
    assert insp.next_tier == 1
    assert insp.next_cost == 10_000
    assert insp.affordable is True
    assert insp.over_budget == 6
    assert len(insp.rows) == 30
    assert insp.control is not None
    assert insp.control.tier == 1
    assert "SECRET_SID" not in insp.control.safe_target
    assert "action=internalSynth&synthup=1" in insp.control.safe_target

    bal_before = read_synth_balances(_with_synth_params())
    bal_after = read_synth_balances(_with_synth_params())
    assert synth_balances_unchanged(bal_before, bal_after)


def test_safety_guards_reject_deleted_currency_mismatch_and_forbidden_controls() -> None:
    deleted_insp = parse_synth_upgrade_panel(_with_synth_params(deleted=True))
    assert deleted_insp.blocked_code == "synth_upgrade_reset_active"

    for extra_marker in ("Urplasma", "250 Bits", "€ 4.99", "USD 5", "GBP 3"):
        bad_curr = parse_synth_upgrade_panel(_with_synth_params(row_extra={1: extra_marker}))
        assert bad_curr.blocked_code == "synth_upgrade_unsafe_currency"

    bad_icon = parse_synth_upgrade_panel(_with_synth_params(icon_override={1: "/images/urplasma.png"}))
    assert bad_icon.blocked_code == "synth_upgrade_unsafe_currency"

    bad_price = parse_synth_upgrade_panel(_with_synth_params(price_overrides={1: "12.000"}))
    assert bad_price.blocked_code == "synth_upgrade_price_mismatch"

    for forbidden_ctrl in (
        '<a class="btn save-cta glow" href="indexInternal.es?action=internalSynth&amp;activateSynthAssi=1">Upgrade</a>',
        '<a class="btn save-cta glow" href="indexInternal.es?action=internalSynth&amp;coreup=1">Upgrade</a>',
        '<a class="btn save-cta glow" href="indexInternal.es?action=internalSynth&amp;coredown=1">Upgrade</a>',
        '<a class="btn save-cta glow" href="indexInternal.es?action=internalSynth&amp;resetNetwork=1">Upgrade</a>',
    ):
        bad_ctrl = parse_synth_upgrade_panel(_with_synth_params(btn_override={1: forbidden_ctrl}))
        assert bad_ctrl.blocked_code == "synth_upgrade_forbidden_control"

    bad_multi = parse_synth_upgrade_panel(
        _with_synth_params(
            btn_override={
                2: (
                    '<button class="btn save-cta glow" '
                    "onclick=\"location.href='indexInternal.es?action=internalSynth&amp;synthup=1';\">Upgrade</button>"
                )
            }
        )
    )
    assert bad_multi.blocked_code == "synth_upgrade_ambiguous_control"


def test_confirm_dialog_and_live_element_checks() -> None:
    ok_dlg = verify_synth_upgrade_confirm_dialog(dialog_text="Upgrade Tier 1 for 10.000 Synth Energy?")
    assert ok_dlg.safe is True
    for bad_txt in (
        "Spend 50 Urplasma?",
        "Buy 200 Bits?",
        "Activate Synth Assistant?",
        "Execute coreup?",
        "resetNetwork",
    ):
        bad_dlg = verify_synth_upgrade_confirm_dialog(dialog_text=bad_txt)
        assert bad_dlg.safe is False

    ok, spec, err, _code = verify_live_synth_upgrade_control(
        tag="button",
        text="Upgrade",
        onclick="location.href='indexInternal.es?action=internalSynth&synthup=1&sid=XYZ';",
        href="",
        style="background: var(--ui-color);",
        class_attr="btn save-cta glow",
        disabled_attr=None,
        tier=1,
        cost=10_000,
    )
    assert ok is True and spec is not None and err is None and "XYZ" not in spec.safe_target

    ok_dis, _s, _e, code_dis = verify_live_synth_upgrade_control(
        tag="button",
        text="Upgrade",
        onclick="location.href='indexInternal.es?action=internalSynth&synthup=1';",
        href="",
        style="background: #555;",
        class_attr="btn save-cta",
        disabled_attr=None,
        tier=1,
        cost=10_000,
    )
    assert ok_dis is False and code_dis == "synth_upgrade_control_not_found"


def test_panel_visibility_variants_and_max_tiers_11_stop_before_tier_12() -> None:
    base_closed = _with_synth_params(current_tier=0, energy=3_000_000, panel_visible=False)
    for replacement in (
        'class="synth-panel is-active" id="panel-upgrades"',
        'class="synth-panel active" id="panel-upgrades"',
        'class="synth-panel" id="panel-upgrades" style="display: block;"',
    ):
        opened_html = base_closed.replace('class="synth-panel" id="panel-upgrades"', replacement)
        insp = parse_synth_upgrade_panel(opened_html)
        assert insp.panel_visible is True
        assert insp.blocked_reason is None
        assert insp.control is not None and insp.control.tier == 1

    tab_active_html = base_closed.replace(
        '<button class="synth-tab" id="tab-upgrades">',
        '<button class="synth-tab is-active" id="tab-upgrades">',
    )
    assert parse_synth_upgrade_panel(tab_active_html).panel_visible is True

    hidden_style = base_closed.replace(
        'class="synth-panel" id="panel-upgrades"',
        'class="synth-panel show" id="panel-upgrades" style="display: none;"',
    )
    assert parse_synth_upgrade_panel(hidden_style).blocked_code == "synth_upgrades_tab_inactive"

    capped = plan_affordable_synth_upgrade_tiers(0, 3_000_000, max_tiers=11)
    assert [t for t, _ in capped] == list(range(1, 12))
    assert sum(c for _, c in capped) == 1_709_926
