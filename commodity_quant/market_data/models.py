from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
import json
from typing import Any, Dict, Optional, Tuple


class InstrumentProductGroup(str, Enum):
    SILVER_NANO = "SILVER_NANO"
    SILVER_MICRO = "SILVER_MICRO"
    AGRI_MINI = "AGRI_MINI"
    SILVER_STD = "SILVER_STD"
    BESPOKE_OTHER = "BESPOKE_OTHER"


class SettlementType(str, Enum):
    CASH = "CASH"
    PHYSICAL = "PHYSICAL"


class QuoteQualityStatus(str, Enum):
    OK = "OK"
    DUPLICATE_SEQUENCE = "DUPLICATE_SEQUENCE"
    OUT_OF_ORDER = "OUT_OF_ORDER"
    MISSING_SEQUENCE_GAP = "MISSING_SEQUENCE_GAP"
    STALE_FEED = "STALE_FEED"
    CROSSED_BOOK = "CROSSED_BOOK"
    NON_TICK_ALIGNED_PRICE = "NON_TICK_ALIGNED_PRICE"


class BarQualityStatus(str, Enum):
    OK = "OK"
    GAP_OBSERVED = "GAP_OBSERVED"
    MISSING_SEQUENCE_GAP = "MISSING_SEQUENCE_GAP"


def ensure_decimal(value: Any, field_name: str = "value") -> Decimal:
    """
    Strictly converts Decimal / str / int to Decimal while rejecting binary float
    and bool to prevent silent IEEE-754 precision loss in financial calculations.
    """
    if isinstance(value, bool):
        raise TypeError(f"{field_name} cannot be bool; expected Decimal, str, or int.")
    if isinstance(value, float):
        raise TypeError(
            f"{field_name} received binary float ({value!r}); use Decimal or str for financial precision."
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be a finite Decimal.")
        return value
    if isinstance(value, (int, str)):
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid Decimal value for {field_name}: {value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{field_name} must be a finite Decimal.")
        return dec
    raise TypeError(f"Unsupported type for {field_name}: {type(value).__name__}")


def ensure_utc(dt: datetime, field_name: str = "timestamp") -> datetime:
    """
    Enforces timezone-aware UTC datetime across all normalized models.
    """
    if not isinstance(dt, datetime):
        raise TypeError(f"{field_name} must be a datetime instance.")
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"{field_name} must be timezone-aware (UTC required).")
    return dt.astimezone(timezone.utc)


def parse_iso_utc(raw: str, field_name: str = "timestamp") -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return ensure_utc(dt, field_name)


@dataclass(frozen=True)
class VersionedInstrumentSpec:
    instrument_id: str
    canonical_symbol: str
    contract_month_code: str
    exchange_code: str
    product_group: InstrumentProductGroup
    settlement_type: str
    contract_size: Decimal
    tick_size: Decimal
    tick_value_usd: Decimal
    initial_margin_exchange_usd: Decimal
    mxv_margin_multiplier: Decimal = Decimal("1.20")
    effective_initial_margin_vnd: Decimal = Decimal("0")
    maintenance_margin_vnd: Decimal = Decimal("0")
    fee_per_lot_vnd: Decimal = Decimal("0")
    first_notice_date: Optional[date] = None
    mandatory_close_at_utc: Optional[datetime] = None
    last_trading_date: Optional[date] = None
    spec_version: int = 1
    exchange_timezone: str = "America/Chicago"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "product_group",
            InstrumentProductGroup(self.product_group),
        )
        settlement = str(self.settlement_type).upper()
        if settlement not in (SettlementType.CASH.value, SettlementType.PHYSICAL.value):
            raise ValueError(f"Unsupported settlement_type: {self.settlement_type}")
        object.__setattr__(self, "settlement_type", settlement)

        for dec_field in (
            "contract_size",
            "tick_size",
            "tick_value_usd",
            "initial_margin_exchange_usd",
            "mxv_margin_multiplier",
            "effective_initial_margin_vnd",
            "maintenance_margin_vnd",
            "fee_per_lot_vnd",
        ):
            val = ensure_decimal(getattr(self, dec_field), dec_field)
            object.__setattr__(self, dec_field, val)

        if self.tick_size <= Decimal("0") or self.contract_size <= Decimal("0"):
            raise ValueError("tick_size and contract_size must be > 0.")
        if self.tick_value_usd <= Decimal("0"):
            raise ValueError("tick_value_usd must be > 0.")
        if self.mxv_margin_multiplier < Decimal("1.00"):
            raise ValueError("mxv_margin_multiplier must be >= 1.00.")

        if self.mandatory_close_at_utc is not None:
            object.__setattr__(
                self,
                "mandatory_close_at_utc",
                ensure_utc(self.mandatory_close_at_utc, "mandatory_close_at_utc"),
            )

        if not isinstance(self.spec_version, int) or self.spec_version < 1:
            raise ValueError("spec_version must be an integer >= 1.")

    def is_tick_aligned(self, price: Decimal) -> bool:
        dec_price = ensure_decimal(price, "price")
        if dec_price <= Decimal("0"):
            return False
        remainder = dec_price % self.tick_size
        return remainder == Decimal("0")

    def round_to_tick(self, price: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
        dec_price = ensure_decimal(price, "price")
        ticks = (dec_price / self.tick_size).quantize(Decimal("1"), rounding=rounding)
        return (ticks * self.tick_size).quantize(self.tick_size)

    def price_diff_to_ticks(self, price_delta: Decimal) -> Decimal:
        dec_delta = ensure_decimal(price_delta, "price_delta")
        return dec_delta / self.tick_size

    def ticks_to_price_delta(self, ticks: int | Decimal) -> Decimal:
        dec_ticks = ensure_decimal(ticks, "ticks")
        return (dec_ticks * self.tick_size).quantize(self.tick_size)

    def tick_value_vnd(self, fx_rate_usd_vnd: Decimal) -> Decimal:
        fx = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
        return self.tick_value_usd * fx

    def to_dict(self) -> Dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "canonical_symbol": self.canonical_symbol,
            "contract_month_code": self.contract_month_code,
            "exchange_code": self.exchange_code,
            "product_group": self.product_group.value,
            "settlement_type": self.settlement_type,
            "contract_size": str(self.contract_size),
            "tick_size": str(self.tick_size),
            "tick_value_usd": str(self.tick_value_usd),
            "initial_margin_exchange_usd": str(self.initial_margin_exchange_usd),
            "mxv_margin_multiplier": str(self.mxv_margin_multiplier),
            "effective_initial_margin_vnd": str(self.effective_initial_margin_vnd),
            "maintenance_margin_vnd": str(self.maintenance_margin_vnd),
            "fee_per_lot_vnd": str(self.fee_per_lot_vnd),
            "first_notice_date": self.first_notice_date.isoformat() if self.first_notice_date else None,
            "mandatory_close_at_utc": (
                self.mandatory_close_at_utc.isoformat() if self.mandatory_close_at_utc else None
            ),
            "last_trading_date": self.last_trading_date.isoformat() if self.last_trading_date else None,
            "spec_version": self.spec_version,
            "exchange_timezone": self.exchange_timezone,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "VersionedInstrumentSpec":
        return cls(
            instrument_id=str(raw["instrument_id"]),
            canonical_symbol=str(raw["canonical_symbol"]),
            contract_month_code=str(raw["contract_month_code"]),
            exchange_code=str(raw["exchange_code"]),
            product_group=InstrumentProductGroup(raw["product_group"]),
            settlement_type=str(raw["settlement_type"]),
            contract_size=ensure_decimal(raw["contract_size"], "contract_size"),
            tick_size=ensure_decimal(raw["tick_size"], "tick_size"),
            tick_value_usd=ensure_decimal(raw["tick_value_usd"], "tick_value_usd"),
            initial_margin_exchange_usd=ensure_decimal(
                raw["initial_margin_exchange_usd"], "initial_margin_exchange_usd"
            ),
            mxv_margin_multiplier=ensure_decimal(
                raw.get("mxv_margin_multiplier", "1.20"), "mxv_margin_multiplier"
            ),
            effective_initial_margin_vnd=ensure_decimal(
                raw["effective_initial_margin_vnd"], "effective_initial_margin_vnd"
            ),
            maintenance_margin_vnd=ensure_decimal(
                raw["maintenance_margin_vnd"], "maintenance_margin_vnd"
            ),
            fee_per_lot_vnd=ensure_decimal(raw["fee_per_lot_vnd"], "fee_per_lot_vnd"),
            first_notice_date=(
                date.fromisoformat(raw["first_notice_date"])
                if raw.get("first_notice_date")
                else None
            ),
            mandatory_close_at_utc=(
                parse_iso_utc(raw["mandatory_close_at_utc"], "mandatory_close_at_utc")
                if raw.get("mandatory_close_at_utc")
                else None
            ),
            last_trading_date=(
                date.fromisoformat(raw["last_trading_date"])
                if raw.get("last_trading_date")
                else None
            ),
            spec_version=int(raw.get("spec_version", 1)),
            exchange_timezone=str(raw.get("exchange_timezone", "America/Chicago")),
        )


def build_mxv_paper_catalog_v1(
    fx_rate_usd_vnd: Decimal = Decimal("25850"),
) -> Dict[str, VersionedInstrumentSpec]:
    """
    Canonical versioned default seed snapshot for MXV paper testing (`spec_version=1`).
    Computes exact Decimal MXV 120% initial and maintenance margins in VND.
    """
    fx = ensure_decimal(fx_rate_usd_vnd, "fx_rate_usd_vnd")
    mult = Decimal("1.20")
    maint_ratio = Decimal("0.85")

    def _margins(exchange_usd: Decimal) -> Tuple[Decimal, Decimal]:
        eff_init = (exchange_usd * mult * fx).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        maint = (eff_init * maint_ratio).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return eff_init, maint

    si5co_init, si5co_maint = _margins(Decimal("350"))
    sil_init, sil_maint = _margins(Decimal("5800"))
    xc_init, xc_maint = _margins(Decimal("500"))
    xb_init, xb_maint = _margins(Decimal("560"))

    specs = [
        # Bạc Nano (SI5COH27) — ACM, 100 troy oz, Cash-Settled
        VersionedInstrumentSpec(
            instrument_id="SI5COH27",
            canonical_symbol="SI5CO",
            contract_month_code="SI5COH27",
            exchange_code="ACM",
            product_group=InstrumentProductGroup.SILVER_NANO,
            settlement_type=SettlementType.CASH.value,
            contract_size=Decimal("100"),
            tick_size=Decimal("0.005"),
            tick_value_usd=Decimal("0.50"),
            initial_margin_exchange_usd=Decimal("350"),
            mxv_margin_multiplier=mult,
            effective_initial_margin_vnd=si5co_init,
            maintenance_margin_vnd=si5co_maint,
            fee_per_lot_vnd=Decimal("95000"),
            first_notice_date=None,
            mandatory_close_at_utc=datetime(2027, 3, 25, 20, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 3, 25),
            spec_version=1,
            exchange_timezone="America/Chicago",
        ),
        # Bạc Micro (SILH27) — COMEX, 1,000 troy oz, Physical (MXV Pre-FND Mandatory Cutoff)
        VersionedInstrumentSpec(
            instrument_id="SILH27",
            canonical_symbol="SIL",
            contract_month_code="SILH27",
            exchange_code="COMEX",
            product_group=InstrumentProductGroup.SILVER_MICRO,
            settlement_type=SettlementType.PHYSICAL.value,
            contract_size=Decimal("1000"),
            tick_size=Decimal("0.005"),
            tick_value_usd=Decimal("5.00"),
            initial_margin_exchange_usd=Decimal("5800"),
            mxv_margin_multiplier=mult,
            effective_initial_margin_vnd=sil_init,
            maintenance_margin_vnd=sil_maint,
            fee_per_lot_vnd=Decimal("320000"),
            first_notice_date=date(2027, 2, 26),
            mandatory_close_at_utc=datetime(2027, 2, 24, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 3, 29),
            spec_version=1,
            exchange_timezone="America/Chicago",
        ),
        # Ngô Mini (XCH27) — CBOT, 1,000 bushels, Physical
        VersionedInstrumentSpec(
            instrument_id="XCH27",
            canonical_symbol="XC",
            contract_month_code="XCH27",
            exchange_code="CBOT",
            product_group=InstrumentProductGroup.AGRI_MINI,
            settlement_type=SettlementType.PHYSICAL.value,
            contract_size=Decimal("1000"),
            tick_size=Decimal("0.125"),
            tick_value_usd=Decimal("1.25"),
            initial_margin_exchange_usd=Decimal("500"),
            mxv_margin_multiplier=mult,
            effective_initial_margin_vnd=xc_init,
            maintenance_margin_vnd=xc_maint,
            fee_per_lot_vnd=Decimal("150000"),
            first_notice_date=date(2027, 2, 26),
            mandatory_close_at_utc=datetime(2027, 2, 24, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 3, 12),
            spec_version=1,
            exchange_timezone="America/Chicago",
        ),
        # Đậu tương Mini (XBH27) — CBOT, 1,000 bushels, Physical
        VersionedInstrumentSpec(
            instrument_id="XBH27",
            canonical_symbol="XB",
            contract_month_code="XBH27",
            exchange_code="CBOT",
            product_group=InstrumentProductGroup.AGRI_MINI,
            settlement_type=SettlementType.PHYSICAL.value,
            contract_size=Decimal("1000"),
            tick_size=Decimal("0.125"),
            tick_value_usd=Decimal("1.25"),
            initial_margin_exchange_usd=Decimal("560"),
            mxv_margin_multiplier=mult,
            effective_initial_margin_vnd=xb_init,
            maintenance_margin_vnd=xb_maint,
            fee_per_lot_vnd=Decimal("150000"),
            first_notice_date=date(2027, 2, 26),
            mandatory_close_at_utc=datetime(2027, 2, 24, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 3, 12),
            spec_version=1,
            exchange_timezone="America/Chicago",
        ),
    ]
    return {s.instrument_id: s for s in specs}


def serialize_catalog_to_json(catalog: Dict[str, VersionedInstrumentSpec]) -> str:
    payload = {
        "catalog_schema_version": 1,
        "instruments": [spec.to_dict() for spec in catalog.values()],
    }
    return json.dumps(payload, indent=2, sort_keys=True)


def load_catalog_from_json(raw_json: str) -> Dict[str, VersionedInstrumentSpec]:
    data = json.loads(raw_json)
    items = data.get("instruments") or []
    specs = [VersionedInstrumentSpec.from_dict(item) for item in items]
    return {s.instrument_id: s for s in specs}


@dataclass(frozen=True)
class NormalizedQuote:
    """
    Canonical NormalizedQuote matching Spec Section 7.2.
    All prices and volumes are Decimal; timestamps are timezone-aware UTC.
    """

    provider: str
    account_or_entitlement_scope: str
    instrument_id: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    volume: Decimal
    provider_timestamp: datetime
    received_at_utc: datetime
    sequence_number: int
    quality_status: str = QuoteQualityStatus.OK.value
    quality_flags: Tuple[str, ...] = field(default_factory=tuple)
    exchange_timezone: str = "America/Chicago"

    def __post_init__(self) -> None:
        for dec_field in ("bid", "ask", "last", "volume"):
            object.__setattr__(self, dec_field, ensure_decimal(getattr(self, dec_field), dec_field))
        object.__setattr__(
            self,
            "provider_timestamp",
            ensure_utc(self.provider_timestamp, "provider_timestamp"),
        )
        object.__setattr__(
            self,
            "received_at_utc",
            ensure_utc(self.received_at_utc, "received_at_utc"),
        )
        if not isinstance(self.sequence_number, int) or isinstance(self.sequence_number, bool):
            raise TypeError("sequence_number must be an int.")

    @property
    def mid_price(self) -> Decimal:
        return (self.bid + self.ask) / Decimal("2")

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid


@dataclass(frozen=True)
class NormalizedBar:
    """
    Canonical NormalizedBar matching Spec Section 7.2.
    Never fabricated synthetically for missing feed intervals.
    """

    instrument_id: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    start_time_utc: datetime
    end_time_utc: datetime
    source: str
    quality_status: str = BarQualityStatus.OK.value
    timeframe: str = "M1"
    tick_count: int = 1
    missing_sequence_gaps: int = 0
    prior_empty_buckets_skipped: int = 0
    exchange_timezone: str = "America/Chicago"

    def __post_init__(self) -> None:
        for dec_field in ("open", "high", "low", "close", "volume"):
            object.__setattr__(self, dec_field, ensure_decimal(getattr(self, dec_field), dec_field))
        object.__setattr__(
            self,
            "start_time_utc",
            ensure_utc(self.start_time_utc, "start_time_utc"),
        )
        object.__setattr__(
            self,
            "end_time_utc",
            ensure_utc(self.end_time_utc, "end_time_utc"),
        )
        if self.end_time_utc <= self.start_time_utc:
            raise ValueError("end_time_utc must be strictly after start_time_utc.")
        if self.high < self.low:
            raise ValueError("Bar high cannot be less than low.")
        if self.open > self.high or self.open < self.low:
            raise ValueError("Bar open must lie within [low, high].")
        if self.close > self.high or self.close < self.low:
            raise ValueError("Bar close must lie within [low, high].")
