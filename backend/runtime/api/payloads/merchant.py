"""Typed API payload contracts for Merchant Assistant status and `merchant_trade`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT, JsonDict


@dataclass(frozen=True)
class MerchantStatusData:
    """Persisted Merchant Assistant availability, rates, cooldown, and 24h totals."""

    _ts_open_record: ClassVar[bool] = True

    active: bool = field(default=False, metadata=OPT)
    activation_source: str | None = field(default=None, metadata=OPT)
    duration_seconds: float | None = field(default=None, metadata=OPT)
    first_seen_ts: float | None = field(default=None, metadata=OPT)
    last_seen_ts: float | None = field(default=None, metadata=OPT)
    started_ts: float | None = field(default=None, metadata=OPT)
    ends_ts_estimate: float | None = field(default=None, metadata=OPT)
    sweep_from_ts: float | None = field(default=None, metadata=OPT)
    last_error: str = field(default="", metadata=OPT)
    cooldown_until_ts: float | None = field(default=None, metadata=OPT)
    last_read_ts: float | None = field(default=None, metadata=OPT)
    over_cap_trades_honored: bool | None = field(default=None, metadata=OPT)
    over_cap_probe_note: str = field(default="", metadata=OPT)
    rates: dict[str, float] = field(default_factory=dict, metadata=OPT)
    trades_24h: int = field(default=0, metadata=OPT)
    given: dict[str, int] = field(default_factory=dict, metadata=OPT)
    received: dict[str, int] = field(default_factory=dict, metadata=OPT)


@dataclass(frozen=True)
class MerchantTradeResponse:
    """Response envelope for `merchant_trade` (dry-run inspection or live Offer trade)."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="merchant_trade", metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    validated: bool = field(default=True, metadata=OPT)
    validation_error: str | None = field(default=None, metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    message: str = field(default="", metadata=OPT)
    planet_id: int | None = field(default=None, metadata=OPT)
    expected_receive: int = field(default=0, metadata=OPT)
    rates: dict[str, float] = field(default_factory=dict, metadata=OPT)
    stocks: dict[str, int] = field(default_factory=dict, metadata=OPT)
    key_present: bool = field(default=False, metadata=OPT)
    fee_detected: bool = field(default=False, metadata=OPT)
    merchant_status: MerchantStatusData | None = field(default=None, metadata=OPT)
    inspection: JsonDict | None = field(default=None, metadata=OPT)
    action: JsonDict | None = field(default=None, metadata=OPT)
    next_action: JsonDict | None = field(default=None, metadata=OPT)


__all__ = [
    "MerchantStatusData",
    "MerchantTradeResponse",
]
