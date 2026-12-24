"""
TASK 05 — Commodity Market Data, Contract Specifications & Session Engine.
"""

from .models import (
    BarQualityStatus,
    InstrumentProductGroup,
    NormalizedBar,
    NormalizedQuote,
    QuoteQualityStatus,
    SettlementType,
    VersionedInstrumentSpec,
    build_mxv_paper_catalog_v1,
    ensure_decimal,
    ensure_utc,
)
from .normalizer import (
    BarAggregationDiagnostics,
    CommodityQuoteNormalizer,
    TimeframeBarAggregator,
)
from .quality_guard import (
    MarketDataQualityConfig,
    MarketDataQualityGuard,
    QuoteQualityEvaluation,
)
from .session_calendar import (
    ExchangeSessionRule,
    SessionCalendar,
    SessionCalendarConfig,
    SessionPhase,
    SessionWindowLocal,
    build_mxv_session_calendar_v1,
    hours_until_mandatory_close,
    is_session_open,
    select_active_front_month,
)

__all__ = [
    "BarAggregationDiagnostics",
    "BarQualityStatus",
    "CommodityQuoteNormalizer",
    "ExchangeSessionRule",
    "InstrumentProductGroup",
    "MarketDataQualityConfig",
    "MarketDataQualityGuard",
    "NormalizedBar",
    "NormalizedQuote",
    "QuoteQualityEvaluation",
    "QuoteQualityStatus",
    "SessionCalendar",
    "SessionCalendarConfig",
    "SessionPhase",
    "SessionWindowLocal",
    "SettlementType",
    "TimeframeBarAggregator",
    "VersionedInstrumentSpec",
    "build_mxv_paper_catalog_v1",
    "build_mxv_session_calendar_v1",
    "ensure_decimal",
    "ensure_utc",
    "hours_until_mandatory_close",
    "is_session_open",
    "select_active_front_month",
]
