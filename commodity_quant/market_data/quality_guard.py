from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Set, Tuple

from .models import QuoteQualityStatus, VersionedInstrumentSpec, ensure_decimal, ensure_utc


@dataclass(frozen=True)
class MarketDataQualityConfig:
    max_quote_age_ms: int = 5000
    enforce_tick_alignment: bool = True
    reject_crossed_book: bool = True


@dataclass(frozen=True)
class QuoteQualityEvaluation:
    is_tradable: bool
    is_bar_aggregatable: bool
    primary_status: str
    flags: Tuple[str, ...]
    missing_gap_size: int = 0


@dataclass
class _InstrumentStreamState:
    last_sequence_number: Optional[int] = None
    last_provider_timestamp: Optional[datetime] = None
    seen_recent_sequences: Set[int] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.seen_recent_sequences is None:
            self.seen_recent_sequences = set()


class MarketDataQualityGuard:
    """
    Stateful per-instrument market feed quality evaluator detecting:
    - DUPLICATE_SEQUENCE
    - OUT_OF_ORDER
    - MISSING_SEQUENCE_GAP
    - STALE_FEED (now_utc - provider_timestamp > max_quote_age)
    - CROSSED_BOOK (bid > ask)
    - NON_TICK_ALIGNED_PRICE
    """

    def __init__(self, config: Optional[MarketDataQualityConfig] = None):
        self.config = config or MarketDataQualityConfig()
        self._streams: Dict[str, _InstrumentStreamState] = {}

    def reset_instrument(self, instrument_id: str) -> None:
        self._streams.pop(instrument_id, None)

    def evaluate_quote(
        self,
        *,
        instrument_id: str,
        spec: Optional[VersionedInstrumentSpec],
        bid: Decimal,
        ask: Decimal,
        last: Decimal,
        sequence_number: int,
        provider_timestamp: datetime,
        now_utc: datetime,
    ) -> QuoteQualityEvaluation:
        dec_bid = ensure_decimal(bid, "bid")
        dec_ask = ensure_decimal(ask, "ask")
        dec_last = ensure_decimal(last, "last")
        prov_ts = ensure_utc(provider_timestamp, "provider_timestamp")
        eval_now = ensure_utc(now_utc, "now_utc")

        state = self._streams.setdefault(instrument_id, _InstrumentStreamState())
        flags: List[str] = []
        missing_gap_size = 0

        # 1. Price integrity checks
        if self.config.reject_crossed_book and dec_bid > dec_ask:
            flags.append(QuoteQualityStatus.CROSSED_BOOK.value)

        if self.config.enforce_tick_alignment and spec is not None:
            if not (
                spec.is_tick_aligned(dec_bid)
                and spec.is_tick_aligned(dec_ask)
                and spec.is_tick_aligned(dec_last)
            ):
                flags.append(QuoteQualityStatus.NON_TICK_ALIGNED_PRICE.value)

        # 2. Sequence & ordering checks
        is_duplicate = False
        is_out_of_order = False
        if state.last_sequence_number is not None:
            if sequence_number == state.last_sequence_number or sequence_number in state.seen_recent_sequences:
                flags.append(QuoteQualityStatus.DUPLICATE_SEQUENCE.value)
                is_duplicate = True
            elif sequence_number < state.last_sequence_number:
                flags.append(QuoteQualityStatus.OUT_OF_ORDER.value)
                is_out_of_order = True
            elif sequence_number > state.last_sequence_number + 1:
                missing_gap_size = sequence_number - state.last_sequence_number - 1
                flags.append(QuoteQualityStatus.MISSING_SEQUENCE_GAP.value)

        if (
            not is_duplicate
            and not is_out_of_order
            and state.last_provider_timestamp is not None
            and prov_ts < state.last_provider_timestamp
        ):
            flags.append(QuoteQualityStatus.OUT_OF_ORDER.value)
            is_out_of_order = True

        # 3. Feed freshness check
        age_ms = (eval_now - prov_ts).total_seconds() * 1000.0
        if age_ms > float(self.config.max_quote_age_ms):
            flags.append(QuoteQualityStatus.STALE_FEED.value)

        # Advance high-water sequence state only for forward non-duplicate sequence numbers
        if not is_duplicate and not is_out_of_order:
            state.last_sequence_number = sequence_number
            state.last_provider_timestamp = prov_ts
            state.seen_recent_sequences.add(sequence_number)
            if len(state.seen_recent_sequences) > 2048:
                # Prune oldest half below high-water mark
                cutoff = sequence_number - 1024
                state.seen_recent_sequences = {s for s in state.seen_recent_sequences if s >= cutoff}

        if not flags:
            return QuoteQualityEvaluation(
                is_tradable=True,
                is_bar_aggregatable=True,
                primary_status=QuoteQualityStatus.OK.value,
                flags=(),
                missing_gap_size=0,
            )

        primary = flags[0]
        # Missing sequence gap or historical delay on an otherwise valid forward tick can be
        # aggregated into OHLC bars (with gap metadata recorded), whereas duplicate, out-of-order,
        # crossed-book, or non-tick-aligned ticks must NEVER corrupt bars, and ONLY clean fresh
        # quotes are live-tradable (Note: live order entry requires quality_status == 'OK').
        corrupting = {
            QuoteQualityStatus.CROSSED_BOOK.value,
            QuoteQualityStatus.NON_TICK_ALIGNED_PRICE.value,
            QuoteQualityStatus.DUPLICATE_SEQUENCE.value,
            QuoteQualityStatus.OUT_OF_ORDER.value,
        }
        has_corrupting = any(f in corrupting for f in flags)
        has_stale = QuoteQualityStatus.STALE_FEED.value in flags

        is_tradable = (not has_corrupting) and (not has_stale) and (primary == QuoteQualityStatus.OK.value)
        is_bar_aggregatable = not has_corrupting

        return QuoteQualityEvaluation(
            is_tradable=is_tradable,
            is_bar_aggregatable=is_bar_aggregatable,
            primary_status=primary,
            flags=tuple(flags),
            missing_gap_size=missing_gap_size,
        )
