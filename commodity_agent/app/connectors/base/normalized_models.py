from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional

from commodity_quant.market_data.models import ensure_decimal, ensure_utc


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"


class TimeInForce(str, Enum):
    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"


class OrderLifecycleState(str, Enum):
    CREATED = "CREATED"
    RISK_CHECKED = "RISK_CHECKED"
    SUBMITTING = "SUBMITTING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


def _validate_positive_int_lots(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer lot count (received {type(value).__name__}).")
    if value < 1:
        raise ValueError(f"{field_name} must be >= 1.")
    return value


@dataclass(frozen=True)
class OrderRequest:
    account_id: str
    instrument_id: str
    cl_order_id: str
    idempotency_key: str
    side: str
    order_type: str
    qty_lots: int
    limit_price: Optional[Decimal] = None
    stop_price: Optional[Decimal] = None
    time_in_force: str = TimeInForce.DAY.value
    stop_loss_ticks: Optional[int] = None
    take_profit_ticks: Optional[int] = None
    strategy_id: Optional[str] = None
    is_risk_reducing: bool = False
    created_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        _validate_positive_int_lots(self.qty_lots, "qty_lots")
        side_up = str(self.side).upper()
        if side_up not in (OrderSide.BUY.value, OrderSide.SELL.value):
            raise ValueError(f"Invalid OrderSide: {self.side}")
        object.__setattr__(self, "side", side_up)

        otype_up = str(self.order_type).upper()
        if otype_up not in (OrderType.MARKET.value, OrderType.LIMIT.value, OrderType.STOP.value):
            raise ValueError(f"Invalid OrderType: {self.order_type}")
        object.__setattr__(self, "order_type", otype_up)

        tif_up = str(self.time_in_force).upper()
        if tif_up not in {t.value for t in TimeInForce}:
            raise ValueError(f"Invalid TimeInForce: {self.time_in_force}")
        object.__setattr__(self, "time_in_force", tif_up)

        if not self.cl_order_id or len(self.cl_order_id.encode("utf-8")) > 64:
            raise ValueError("cl_order_id must be non-empty and <= 64 UTF-8 bytes.")

        if self.limit_price is not None:
            object.__setattr__(self, "limit_price", ensure_decimal(self.limit_price, "limit_price"))
        if self.stop_price is not None:
            object.__setattr__(self, "stop_price", ensure_decimal(self.stop_price, "stop_price"))

        if otype_up == OrderType.LIMIT.value and self.limit_price is None:
            raise ValueError("LIMIT order requires limit_price.")
        if otype_up == OrderType.STOP.value and self.stop_price is None:
            raise ValueError("STOP order requires stop_price.")

        object.__setattr__(
            self,
            "created_at_utc",
            ensure_utc(self.created_at_utc, "created_at_utc"),
        )


@dataclass(frozen=True)
class OrderModifyChanges:
    new_qty_lots: Optional[int] = None
    new_limit_price: Optional[Decimal] = None
    new_stop_price: Optional[Decimal] = None

    def __post_init__(self) -> None:
        if self.new_qty_lots is not None:
            _validate_positive_int_lots(self.new_qty_lots, "new_qty_lots")
        if self.new_limit_price is not None:
            object.__setattr__(
                self, "new_limit_price", ensure_decimal(self.new_limit_price, "new_limit_price")
            )
        if self.new_stop_price is not None:
            object.__setattr__(
                self, "new_stop_price", ensure_decimal(self.new_stop_price, "new_stop_price")
            )


@dataclass(frozen=True)
class BrokerOrderSnapshot:
    cl_order_id: str
    external_order_id: str
    account_id: str
    instrument_id: str
    side: str
    order_type: str
    qty_lots: int
    filled_qty_lots: int
    remaining_qty_lots: int
    status: str
    limit_price: Optional[Decimal] = None
    stop_price: Optional[Decimal] = None
    avg_fill_price: Optional[Decimal] = None
    reject_reason: Optional[str] = None
    updated_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if self.limit_price is not None:
            object.__setattr__(self, "limit_price", ensure_decimal(self.limit_price, "limit_price"))
        if self.stop_price is not None:
            object.__setattr__(self, "stop_price", ensure_decimal(self.stop_price, "stop_price"))
        if self.avg_fill_price is not None:
            object.__setattr__(
                self, "avg_fill_price", ensure_decimal(self.avg_fill_price, "avg_fill_price")
            )
        object.__setattr__(
            self,
            "updated_at_utc",
            ensure_utc(self.updated_at_utc, "updated_at_utc"),
        )


@dataclass(frozen=True)
class BrokerFillRecord:
    fill_id: str
    external_order_id: str
    cl_order_id: str
    account_id: str
    instrument_id: str
    side: str
    fill_qty_lots: int
    fill_price: Decimal
    fee_vnd: Decimal
    filled_at_utc: datetime
    is_busted: bool = False

    def __post_init__(self) -> None:
        _validate_positive_int_lots(self.fill_qty_lots, "fill_qty_lots")
        object.__setattr__(self, "fill_price", ensure_decimal(self.fill_price, "fill_price"))
        object.__setattr__(self, "fee_vnd", ensure_decimal(self.fee_vnd, "fee_vnd"))
        object.__setattr__(self, "filled_at_utc", ensure_utc(self.filled_at_utc, "filled_at_utc"))


@dataclass(frozen=True)
class BrokerPositionSnapshot:
    position_id: str
    account_id: str
    instrument_id: str
    net_qty_lots: int
    side: str  # LONG | SHORT | FLAT
    avg_entry_price: Decimal
    mark_price: Decimal
    unrealized_pnl_vnd: Decimal
    initial_margin_used_vnd: Decimal
    maintenance_margin_used_vnd: Decimal
    updated_at_utc: datetime

    def __post_init__(self) -> None:
        for dec_field in (
            "avg_entry_price",
            "mark_price",
            "unrealized_pnl_vnd",
            "initial_margin_used_vnd",
            "maintenance_margin_used_vnd",
        ):
            object.__setattr__(self, dec_field, ensure_decimal(getattr(self, dec_field), dec_field))
        object.__setattr__(
            self,
            "updated_at_utc",
            ensure_utc(self.updated_at_utc, "updated_at_utc"),
        )


@dataclass(frozen=True)
class BrokerAccountSnapshot:
    account_id: str
    provider_code: str
    account_mode: str  # PAPER | DEMO | LIVE
    base_currency: str
    cash_balance_vnd: Decimal
    equity_vnd: Decimal
    unrealized_pnl_vnd: Decimal
    realized_pnl_vnd: Decimal
    initial_margin_used_vnd: Decimal
    maintenance_margin_used_vnd: Decimal
    available_margin_vnd: Decimal
    fx_rate_usd_vnd: Decimal
    as_of_utc: datetime

    def __post_init__(self) -> None:
        for dec_field in (
            "cash_balance_vnd",
            "equity_vnd",
            "unrealized_pnl_vnd",
            "realized_pnl_vnd",
            "initial_margin_used_vnd",
            "maintenance_margin_used_vnd",
            "available_margin_vnd",
            "fx_rate_usd_vnd",
        ):
            object.__setattr__(self, dec_field, ensure_decimal(getattr(self, dec_field), dec_field))
        object.__setattr__(self, "as_of_utc", ensure_utc(self.as_of_utc, "as_of_utc"))

    @property
    def equity_usd(self) -> Decimal:
        return self.equity_vnd / self.fx_rate_usd_vnd
