"""SQLAlchemy column predicate helpers for scan-gated `"can't be attacked"` target blocks."""

from __future__ import annotations

from sqlalchemy import ColumnElement, ColumnExpressionArgument, func, not_, or_

from backend.core.target_blocks import ATTACK_ZONE_SUBSTRINGS, CANT_BE_ATTACKED_SUBSTRINGS, NON_ATTACKABLE_SLOT_COLORS


def cant_attack_reason_sql(reason_col: ColumnExpressionArgument[str]) -> ColumnElement[bool]:
    """Return SQL predicate matching any canonical `"can't be attacked"` refusal substring."""
    low_col = func.lower(func.coalesce(reason_col, ""))
    return or_(*(low_col.like(f"%{tok}%") for tok in CANT_BE_ATTACKED_SUBSTRINGS))


def attack_zone_reason_sql(reason_col: ColumnExpressionArgument[str]) -> ColumnElement[bool]:
    """Return SQL predicate matching any Attack Zone refusal substring."""
    low_col = func.lower(func.coalesce(reason_col, ""))
    return or_(*(low_col.like(f"%{tok}%") for tok in ATTACK_ZONE_SUBSTRINGS))


def attackable_slot_sql(
    *,
    status_col: ColumnExpressionArgument[str],
    owner_col: ColumnExpressionArgument[str],
    is_spacia_col: ColumnExpressionArgument[int],
) -> ColumnElement[bool]:
    """Return SQL predicate True when a scanned galaxy slot shows an attackable owner/Spacia."""
    low_status = func.lower(func.coalesce(status_col, ""))
    return not_(low_status.in_(tuple(NON_ATTACKABLE_SLOT_COLORS))) & (
        (func.coalesce(is_spacia_col, 0) == 1) | (func.coalesce(owner_col, "") != "") | (low_status != "")
    )


__all__ = ["attack_zone_reason_sql", "attackable_slot_sql", "cant_attack_reason_sql"]
