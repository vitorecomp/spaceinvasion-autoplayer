"""Pure HTML parser and pre-click safety checks for `internalSynth` Node Upgrades (`#panel-upgrades`)."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int
from backend.core.synth import (
    SYNTH_UPGRADE_MAX_TIER,
    SynthState,
    next_synth_upgrade_tier,
    synth_upgrade_tier_cost,
    synth_upgrade_tier_table,
)
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._shop_free_checks import _has_price_or_currency_markers
from backend.parsing._synth_upgrade_guards import (
    EXTRA_CURRENCY_RE,
    FORBIDDEN_SYNTH_CTRL_RE,
    SynthUpgradeConfirmVerdict,
    SynthUpgradeControlSpec,
    check_price_cell_icon,
    inspect_tier_control,
    read_synth_balances,
    synth_balances_unchanged,
    verify_live_synth_upgrade_control,
    verify_synth_upgrade_confirm_dialog,
)
from backend.parsing.synth import parse_synth_page

_TIER_LABEL_RE = re.compile(r"^tier\s+(\d+)$", re.IGNORECASE | re.ASCII)
_HIDDEN_DISPLAY_RE = re.compile(r"display\s*:\s*none\b", re.IGNORECASE | re.ASCII)
_SHOW_DISPLAY_RE = re.compile(r"display\s*:\s*(?:block|flex|grid)\b", re.IGNORECASE | re.ASCII)
_ACTIVE_PANEL_CLASSES: frozenset[str] = frozenset({"show", "is-active", "active"})
_ACTIVE_TAB_CLASSES: frozenset[str] = frozenset({"is-active", "active"})


def _is_panel_visible(panel: Tag | None, tab_btn: Tag | None, *, override: bool | None = None) -> bool:
    if not isinstance(panel, Tag):
        return False
    if override is not None:
        return bool(override)
    panel_style = attr_str(panel, "style")
    if _HIDDEN_DISPLAY_RE.search(panel_style):
        return False
    panel_classes = {str(c).lower() for c in (panel.get("class") or ())}
    if _ACTIVE_PANEL_CLASSES.intersection(panel_classes) or bool(_SHOW_DISPLAY_RE.search(panel_style)):
        return True
    tab_classes = {str(c).lower() for c in (tab_btn.get("class") or ())} if isinstance(tab_btn, Tag) else set()
    return bool(_ACTIVE_TAB_CLASSES.intersection(tab_classes))


@dataclass(frozen=True)
class SynthUpgradeRow:
    """Single parsed tier row from `#panel-upgrades` Synth Node Upgrades table."""

    tier: int
    cost: int
    expected_cost: int
    price_matches_table: bool
    uses_synth_energy_icon: bool
    has_button: bool
    button_active: bool
    control: SynthUpgradeControlSpec | None
    safety_error: str | None
    safety_code: str | None


@dataclass(frozen=True)
class SynthUpgradePanelInspection:
    """Full parsed and validated state of `internalSynth` `#panel-upgrades`."""

    synth_state: SynthState | None
    tab_present: bool
    panel_present: bool
    panel_visible: bool
    current_tier: int
    max_tier: int
    energy: int
    deleted: bool
    over_budget: int
    rows: tuple[SynthUpgradeRow, ...]
    tier_table: dict[int, int]
    next_tier: int | None
    next_cost: int | None
    affordable: bool
    control: SynthUpgradeControlSpec | None
    blocked_reason: str | None
    blocked_code: str | None


def _parse_tier_rows(panel: Tag) -> tuple[tuple[SynthUpgradeRow, ...], str | None, str | None]:
    rows: list[SynthUpgradeRow] = []
    seen_tiers: set[int] = set()
    for tr in panel.find_all("tr"):
        if not isinstance(tr, Tag) or tr.find_parent(class_="upassi-entry") is not None:
            continue
        direct_tds = [td for td in tr.find_all("td", recursive=False) if isinstance(td, Tag)]
        if len(direct_tds) < 2:
            continue
        m_tier = _TIER_LABEL_RE.match(collapse_ws(tag_text(direct_tds[0])))
        if m_tier is None:
            continue
        tier = int(m_tier.group(1))
        if tier < 1 or tier > SYNTH_UPGRADE_MAX_TIER or tier in seen_tiers:
            return (), f"Invalid or duplicate Synth Node Upgrade tier {tier}.", "synth_upgrade_table_invalid"
        seen_tiers.add(tier)
        price_td = direct_tds[1]
        price_txt = collapse_ws(tag_text(price_td))
        parsed_cost = parse_game_int(price_txt) if any(ch.isdigit() for ch in price_txt) else 0
        expected_cost = synth_upgrade_tier_cost(tier)
        price_ok = parsed_cost == expected_cost and parsed_cost > 0

        row_txt = collapse_ws(tag_text(tr))
        row_err: str | None = None
        row_code: str | None = None
        if _has_price_or_currency_markers(tr, text=row_txt) or EXTRA_CURRENCY_RE.search(row_txt):
            row_err = f"Refused paid/currency marker on Tier {tier} row: {row_txt!r}."
            row_code = "synth_upgrade_unsafe_currency"
        elif FORBIDDEN_SYNTH_CTRL_RE.search(row_txt):
            row_err = f"Refused assistant/core/reset marker on Tier {tier} row."
            row_code = "synth_upgrade_forbidden_control"

        icon_ok, icon_err, icon_code = check_price_cell_icon(price_td)
        if row_err is None and not icon_ok:
            row_err, row_code = icon_err, icon_code
        if row_err is None and not price_ok:
            row_err = f"Tier {tier} price mismatch: DOM={parsed_cost:,} vs expected={expected_cost:,}."
            row_code = "synth_upgrade_price_mismatch"

        ctrls = [c for c in tr.find_all(["button", "a"]) if isinstance(c, Tag)]
        if len(ctrls) > 1 and row_err is None:
            row_err = f"Multiple controls found on Tier {tier} row."
            row_code = "synth_upgrade_ambiguous_control"
        has_btn, btn_active, ctrl_spec, ctrl_err, ctrl_code = inspect_tier_control(
            ctrls[0] if len(ctrls) == 1 else None, tier=tier, cost=parsed_cost
        )
        if row_err is None and ctrl_err is not None:
            row_err, row_code = ctrl_err, ctrl_code

        rows.append(
            SynthUpgradeRow(
                tier=tier,
                cost=parsed_cost,
                expected_cost=expected_cost,
                price_matches_table=price_ok,
                uses_synth_energy_icon=icon_ok,
                has_button=has_btn,
                button_active=btn_active,
                control=ctrl_spec,
                safety_error=row_err,
                safety_code=row_code,
            )
        )
    rows.sort(key=lambda r: r.tier)
    return tuple(rows), None, None


def _resolve_upgrade_panel_verdict(
    *,
    synth_state: SynthState,
    tab_present: bool,
    panel: Tag | None,
    panel_visible: bool,
    rows: tuple[SynthUpgradeRow, ...],
    row_parse_err: str | None,
    row_parse_code: str | None,
    next_tier: int | None,
    next_cost: int | None,
    affordable: bool,
) -> tuple[SynthUpgradeControlSpec | None, str | None, str | None]:
    if not tab_present or panel is None:
        return None, "Upgrades tab/panel not found on internalSynth.", "synth_upgrades_panel_missing"
    if synth_state.points.deleted:
        return None, "Synth network reset is active (deleted=true); refusing upgrade.", "synth_upgrade_reset_active"
    if row_parse_err is not None:
        return None, row_parse_err, row_parse_code
    if not rows or tuple(r.tier for r in rows) != tuple(range(1, SYNTH_UPGRADE_MAX_TIER + 1)):
        return None, "Synth Node Upgrades tier table (1..30) is incomplete.", "synth_upgrade_table_invalid"
    for row in rows:
        if row.safety_error is not None:
            return None, row.safety_error, row.safety_code

    active_rows = [r for r in rows if r.button_active]
    if len(active_rows) > 1:
        return None, f"Found {len(active_rows)} active Synth Node Upgrade buttons.", "synth_upgrade_ambiguous_control"
    if next_tier is None or next_cost is None:
        if active_rows:
            return None, "Unexpected active upgrade button at max Tier 30.", "synth_upgrade_tier_mismatch"
        return None, "All 30 Synth Node Upgrade tiers are already unlocked.", "synth_upgrade_max_tier"
    if active_rows and active_rows[0].tier != next_tier:
        return (
            None,
            f"Active upgrade button is on Tier {active_rows[0].tier}, expected Tier {next_tier}.",
            "synth_upgrade_tier_mismatch",
        )
    if not panel_visible:
        return (
            active_rows[0].control if active_rows else None,
            "Upgrades panel (#panel-upgrades) is not visible yet.",
            "synth_upgrades_tab_inactive",
        )
    target_row = next((r for r in rows if r.tier == next_tier), None)
    if target_row is None:
        return None, f"Tier {next_tier} row missing from Upgrades table.", "synth_upgrade_table_invalid"
    if affordable:
        if not target_row.button_active or target_row.control is None:
            return None, f"Tier {next_tier} Upgrade button is disabled or missing.", "synth_upgrade_control_not_found"
        return target_row.control, None, None
    return None, None, None


def parse_synth_upgrade_panel(
    html: object, *, panel_visible_override: bool | None = None
) -> SynthUpgradePanelInspection:
    """Parse `SI_TPL.synth` plus `#panel-upgrades` tier rows and verify currency/price/target guards."""
    raw_html = html if isinstance(html, str) else ""
    tier_table = synth_upgrade_tier_table()
    synth_state = parse_synth_page(raw_html)
    if synth_state is None:
        return SynthUpgradePanelInspection(
            synth_state=None,
            tab_present=False,
            panel_present=False,
            panel_visible=False,
            current_tier=0,
            max_tier=SYNTH_UPGRADE_MAX_TIER,
            energy=0,
            deleted=False,
            over_budget=0,
            rows=(),
            tier_table=tier_table,
            next_tier=None,
            next_cost=None,
            affordable=False,
            control=None,
            blocked_reason="Could not parse SI_TPL.synth from internalSynth HTML.",
            blocked_code="synth_parse_failed",
        )
    soup = BeautifulSoup(raw_html, "html.parser")
    tab_btn = soup.select_one("#tab-upgrades")
    panel = soup.select_one("#panel-upgrades")
    tab_present = isinstance(tab_btn, Tag)
    panel_visible = _is_panel_visible(
        panel if isinstance(panel, Tag) else None,
        tab_btn if isinstance(tab_btn, Tag) else None,
        override=panel_visible_override,
    )
    rows, row_err, row_code = _parse_tier_rows(panel) if isinstance(panel, Tag) else ((), None, None)

    cur_tier = max(0, int(synth_state.points.synth))
    energy = max(0, int(synth_state.energy))
    nxt_tier, nxt_cost, affordable = next_synth_upgrade_tier(cur_tier, energy)
    ctrl, blk_reason, blk_code = _resolve_upgrade_panel_verdict(
        synth_state=synth_state,
        tab_present=tab_present,
        panel=panel if isinstance(panel, Tag) else None,
        panel_visible=panel_visible,
        rows=rows,
        row_parse_err=row_err,
        row_parse_code=row_code,
        next_tier=nxt_tier,
        next_cost=nxt_cost,
        affordable=affordable,
    )
    return SynthUpgradePanelInspection(
        synth_state=synth_state,
        tab_present=tab_present,
        panel_present=isinstance(panel, Tag),
        panel_visible=panel_visible,
        current_tier=cur_tier,
        max_tier=SYNTH_UPGRADE_MAX_TIER,
        energy=energy,
        deleted=bool(synth_state.points.deleted),
        over_budget=int(synth_state.points.over_budget),
        rows=rows,
        tier_table=tier_table,
        next_tier=nxt_tier,
        next_cost=nxt_cost,
        affordable=affordable,
        control=ctrl,
        blocked_reason=blk_reason,
        blocked_code=blk_code,
    )


__all__ = [
    "SynthUpgradeConfirmVerdict",
    "SynthUpgradeControlSpec",
    "SynthUpgradePanelInspection",
    "SynthUpgradeRow",
    "parse_synth_upgrade_panel",
    "read_synth_balances",
    "synth_balances_unchanged",
    "verify_live_synth_upgrade_control",
    "verify_synth_upgrade_confirm_dialog",
]
