from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    BarQualityStatus,
    NormalizedBar,
    NormalizedQuote,
    QuoteQualityStatus,
    VersionedInstrumentSpec,
    ensure_decimal,
    ensure_utc,
    parse_iso_utc,
)
from .quality_guard import MarketDataQualityConfig, MarketDataQualityGuard, QuoteQualityEvaluation

SUPPORTED_TIMEFRAME_SECONDS: Dict[str, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "H1": 3600,
}


class CommodityQuoteNormalizer:
    """
    Normalizes raw provider quote payloads into `Decimal`-exact `NormalizedQuote` snapshots
    tagged with `MarketDataQualityGuard` quality status.
    """

    def __init__(
        self,
        catalog: Dict[str, VersionedInstrumentSpec],
        quality_config: Optional[MarketDataQualityConfig] = None,
    ):
        self.catalog = dict(catalog)
        self.quality_guard = MarketDataQualityGuard(quality_config)

    def normalize_quote(
        self,
        raw: Dict[str, Any],
        *,
        received_at_utc: Optional[datetime] = None,
    ) -> Tuple[NormalizedQuote, QuoteQualityEvaluation]:
        instrument_id = str(raw["instrument_id"])
        spec = self.catalog.get(instrument_id)

        bid = ensure_decimal(raw["bid"], "bid")
        ask = ensure_decimal(raw["ask"], "ask")
        last = ensure_decimal(raw.get("last", raw["bid"]), "last")
        volume = ensure_decimal(raw.get("volume", "0"), "volume")
        seq = int(raw["sequence_number"])

        raw_prov_ts = raw["provider_timestamp"]
        prov_ts = (
            ensure_utc(raw_prov_ts, "provider_timestamp")
            if isinstance(raw_prov_ts, datetime)
            else parse_iso_utc(str(raw_prov_ts), "provider_timestamp")
        )
        recv_ts = (
            ensure_utc(received_at_utc, "received_at_utc")
            if received_at_utc is not None
            else (
                ensure_utc(raw["received_at_utc"], "received_at_utc")
                if isinstance(raw.get("received_at_utc"), datetime)
                else (
                    parse_iso_utc(str(raw["received_at_utc"]), "received_at_utc")
                    if raw.get("received_at_utc")
                    else datetime.now(timezone.utc)
                )
            )
        )

        eval_res = self.quality_guard.evaluate_quote(
            instrument_id=instrument_id,
            spec=spec,
            bid=bid,
            ask=ask,
            last=last,
            sequence_number=seq,
            provider_timestamp=prov_ts,
            now_utc=recv_ts,
        )

        quote = NormalizedQuote(
            provider=str(raw.get("provider", "PAPER_SIM")),
            account_or_entitlement_scope=str(raw.get("account_or_entitlement_scope", "DEFAULT")),
            instrument_id=instrument_id,
            bid=bid,
            ask=ask,
            last=last,
            volume=volume,
            provider_timestamp=prov_ts,
            received_at_utc=recv_ts,
            sequence_number=seq,
            quality_status=eval_res.primary_status,
            quality_flags=eval_res.flags,
            exchange_timezone=spec.exchange_timezone if spec else "America/Chicago",
        )
        return quote, eval_res


@dataclass
class _WorkingBarBucket:
    instrument_id: str
    timeframe: str
    start_time_utc: datetime
    end_time_utc: datetime
    source: str
    exchange_timezone: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    tick_count: int
    missing_sequence_gaps: int
    prior_empty_buckets_skipped: int


@dataclass(frozen=True)
class BarAggregationDiagnostics:
    emitted_bars_count: int
    rejected_ticks_count: int
    missing_time_buckets_count: int
    sequence_gap_events_count: int


def _floor_utc_bucket(ts_utc: datetime, period_seconds: int) -> Tuple[datetime, datetime]:
    epoch_sec = int(ts_utc.timestamp())
    bucket_start_sec = (epoch_sec // period_seconds) * period_seconds
    start_dt = datetime.fromtimestamp(bucket_start_sec, tz=timezone.utc)
    end_dt = start_dt + timedelta(seconds=period_seconds)
    return start_dt, end_dt


class TimeframeBarAggregator:
    """
    Aggregates `NormalizedQuote` ticks into `M1` / `M5` / `M15` / `H1` `NormalizedBar`s.

    NON-NEGOTIABLE INVARIANT:
    Never fabricates synthetic quotes or synthetic placeholder bars for missing time intervals!
    Empty intervals produce zero bars; the next real bar explicitly records
    `prior_empty_buckets_skipped` and `quality_status = 'GAP_OBSERVED'` (or `'MISSING_SEQUENCE_GAP'`).
    """

    def __init__(self, timeframes: Tuple[str, ...] = ("M1", "M5", "M15", "H1")):
        for tf in timeframes:
            if tf not in SUPPORTED_TIMEFRAME_SECONDS:
                raise ValueError(f"Unsupported timeframe: {tf}")
        self.timeframes = timeframes
        self._working: Dict[Tuple[str, str], _WorkingBarBucket] = {}
        self._last_closed_end: Dict[Tuple[str, str], datetime] = {}
        self._last_seq_by_inst: Dict[str, int] = {}
        self._emitted_bars_count = 0
        self._rejected_ticks_count = 0
        self._missing_time_buckets_count = 0
        self._sequence_gap_events_count = 0

    @property
    def diagnostics(self) -> BarAggregationDiagnostics:
        return BarAggregationDiagnostics(
            emitted_bars_count=self._emitted_bars_count,
            rejected_ticks_count=self._rejected_ticks_count,
            missing_time_buckets_count=self._missing_time_buckets_count,
            sequence_gap_events_count=self._sequence_gap_events_count,
        )

    @staticmethod
    def _is_quote_aggregatable(quote: NormalizedQuote) -> bool:
        bad = {
            QuoteQualityStatus.CROSSED_BOOK.value,
            QuoteQualityStatus.NON_TICK_ALIGNED_PRICE.value,
            QuoteQualityStatus.DUPLICATE_SEQUENCE.value,
            QuoteQualityStatus.OUT_OF_ORDER.value,
        }
        if quote.quality_status in bad:
            return False
        if any(flag in bad for flag in quote.quality_flags):
            return False
        return True

    def ingest_quote(self, quote: NormalizedQuote) -> Dict[str, List[NormalizedBar]]:
        emitted: Dict[str, List[NormalizedBar]] = {tf: [] for tf in self.timeframes}
        if not self._is_quote_aggregatable(quote):
            self._rejected_ticks_count += 1
            return emitted

        seq_gap = 0
        prev_seq = self._last_seq_by_inst.get(quote.instrument_id)
        if prev_seq is not None:
            if quote.sequence_number <= prev_seq:
                self._rejected_ticks_count += 1
                return emitted
            if quote.sequence_number > prev_seq + 1:
                seq_gap = quote.sequence_number - prev_seq - 1
        elif QuoteQualityStatus.MISSING_SEQUENCE_GAP.value in quote.quality_flags or (
            quote.quality_status == QuoteQualityStatus.MISSING_SEQUENCE_GAP.value
        ):
            seq_gap = 1

        if seq_gap > 0:
            self._sequence_gap_events_count += 1
        self._last_seq_by_inst[quote.instrument_id] = quote.sequence_number

        price = quote.last
        vol = quote.volume

        for tf in self.timeframes:
            period_sec = SUPPORTED_TIMEFRAME_SECONDS[tf]
            b_start, b_end = _floor_utc_bucket(quote.provider_timestamp, period_sec)
            key = (quote.instrument_id, tf)
            current = self._working.get(key)

            if current is not None and b_start < current.start_time_utc:
                # Out-of-order timestamp relative to current working bucket; ignore without fabricating
                continue

            if current is not None and b_start > current.start_time_utc:
                closed_bar = self._finalize_bucket(current)
                emitted[tf].append(closed_bar)
                self._last_closed_end[key] = current.end_time_utc
                current = None

            if current is None:
                skipped_buckets = 0
                prev_end = self._last_closed_end.get(key)
                if prev_end is not None and b_start > prev_end:
                    diff_sec = int((b_start - prev_end).total_seconds())
                    skipped_buckets = max(0, diff_sec // period_sec)
                    if tf == self.timeframes[0] and skipped_buckets > 0:
                        self._missing_time_buckets_count += skipped_buckets

                self._working[key] = _WorkingBarBucket(
                    instrument_id=quote.instrument_id,
                    timeframe=tf,
                    start_time_utc=b_start,
                    end_time_utc=b_end,
                    source=quote.provider,
                    exchange_timezone=quote.exchange_timezone,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=vol,
                    tick_count=1,
                    missing_sequence_gaps=seq_gap,
                    prior_empty_buckets_skipped=skipped_buckets,
                )
            else:
                if price > current.high:
                    current.high = price
                if price < current.low:
                    current.low = price
                current.close = price
                current.volume = current.volume + vol
                current.tick_count += 1
                current.missing_sequence_gaps += seq_gap

        return emitted

    def flush_all(self) -> Dict[str, List[NormalizedBar]]:
        emitted: Dict[str, List[NormalizedBar]] = {tf: [] for tf in self.timeframes}
        keys = sorted(self._working.keys(), key=lambda k: (k[0], SUPPORTED_TIMEFRAME_SECONDS[k[1]]))
        for key in keys:
            bucket = self._working.pop(key)
            bar = self._finalize_bucket(bucket)
            emitted[bucket.timeframe].append(bar)
            self._last_closed_end[key] = bucket.end_time_utc
        return emitted

    def _finalize_bucket(self, bucket: _WorkingBarBucket) -> NormalizedBar:
        if bucket.prior_empty_buckets_skipped > 0:
            q_status = BarQualityStatus.GAP_OBSERVED.value
        elif bucket.missing_sequence_gaps > 0:
            q_status = BarQualityStatus.MISSING_SEQUENCE_GAP.value
        else:
            q_status = BarQualityStatus.OK.value

        self._emitted_bars_count += 1
        return NormalizedBar(
            instrument_id=bucket.instrument_id,
            open=bucket.open,
            high=bucket.high,
            low=bucket.low,
            close=bucket.close,
            volume=bucket.volume,
            start_time_utc=bucket.start_time_utc,
            end_time_utc=bucket.end_time_utc,
            source=bucket.source,
            quality_status=q_status,
            timeframe=bucket.timeframe,
            tick_count=bucket.tick_count,
            missing_sequence_gaps=bucket.missing_sequence_gaps,
            prior_empty_buckets_skipped=bucket.prior_empty_buckets_skipped,
            exchange_timezone=bucket.exchange_timezone,
        )
