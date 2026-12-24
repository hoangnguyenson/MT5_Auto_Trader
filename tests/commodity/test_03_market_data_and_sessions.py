from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import unittest

from commodity_quant.market_data import (
    BarQualityStatus,
    CommodityQuoteNormalizer,
    InstrumentProductGroup,
    MarketDataQualityConfig,
    QuoteQualityStatus,
    SessionPhase,
    TimeframeBarAggregator,
    VersionedInstrumentSpec,
    build_mxv_paper_catalog_v1,
    build_mxv_session_calendar_v1,
    hours_until_mandatory_close,
    select_active_front_month,
)
from commodity_quant.market_data.models import (
    load_catalog_from_json,
    serialize_catalog_to_json,
)


class Test03MarketDataAndSessions(unittest.TestCase):
    def test_decimal_precision_and_versioned_mxv_paper_catalog(self) -> None:
        catalog = build_mxv_paper_catalog_v1(fx_rate_usd_vnd=Decimal("25850"))
        self.assertEqual(set(catalog.keys()), {"SI5COH27", "SILH27", "XCH27", "XBH27"})

        si5co = catalog["SI5COH27"]
        sil = catalog["SILH27"]
        self.assertEqual(si5co.contract_size, Decimal("100"))
        self.assertEqual(si5co.tick_size, Decimal("0.005"))
        self.assertEqual(si5co.tick_value_usd, Decimal("0.50"))
        # 350 * 1.20 * 25850 = 10,857,000 VND
        self.assertEqual(si5co.effective_initial_margin_vnd, Decimal("10857000"))

        self.assertEqual(sil.contract_size, Decimal("1000"))
        self.assertEqual(sil.tick_value_usd, Decimal("5.00"))
        # 5800 * 1.20 * 25850 = 179,916,000 VND
        self.assertEqual(sil.effective_initial_margin_vnd, Decimal("179916000"))

        # JSON snapshot round-trip preserves exact Decimals
        json_str = serialize_catalog_to_json(catalog)
        reloaded = load_catalog_from_json(json_str)
        self.assertEqual(reloaded["SILH27"], sil)

        # Binary float MUST be rejected
        normalizer = CommodityQuoteNormalizer(catalog)
        with self.assertRaises(TypeError):
            normalizer.normalize_quote(
                {
                    "instrument_id": "SI5COH27",
                    "bid": 30.500,  # binary float forbidden!
                    "ask": "30.505",
                    "last": "30.500",
                    "sequence_number": 1,
                    "provider_timestamp": "2026-12-23T14:00:00Z",
                }
            )

    def test_quality_guard_and_bar_aggregation_zero_synthetic_quotes(self) -> None:
        catalog = build_mxv_paper_catalog_v1()
        normalizer = CommodityQuoteNormalizer(
            catalog, MarketDataQualityConfig(max_quote_age_ms=5000)
        )
        agg = TimeframeBarAggregator(timeframes=("M1", "M5"))

        t0 = datetime(2026, 12, 23, 14, 0, 10, tzinfo=timezone.utc)

        # 1. Clean tick #1 at 14:00:10
        q1, ev1 = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.500",
                "ask": "30.505",
                "last": "30.500",
                "volume": "5",
                "sequence_number": 1,
                "provider_timestamp": t0,
            },
            received_at_utc=t0,
        )
        self.assertEqual(q1.quality_status, QuoteQualityStatus.OK.value)
        self.assertTrue(ev1.is_tradable)
        agg.ingest_quote(q1)

        # 2. Duplicate sequence #1 -> DUPLICATE_SEQUENCE (rejected from bar aggregation)
        q_dup, ev_dup = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.505",
                "ask": "30.510",
                "last": "30.510",
                "volume": "99",
                "sequence_number": 1,
                "provider_timestamp": datetime(2026, 12, 23, 14, 0, 12, tzinfo=timezone.utc),
            },
            received_at_utc=datetime(2026, 12, 23, 14, 0, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(q_dup.quality_status, QuoteQualityStatus.DUPLICATE_SEQUENCE.value)
        self.assertFalse(ev_dup.is_tradable)
        agg.ingest_quote(q_dup)

        # 3. Crossed book (bid > ask) on seq #3 & Non-tick-aligned price on seq #4 (skipping #2)
        q_cross, _ = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.520",
                "ask": "30.510",
                "last": "30.515",
                "volume": "2",
                "sequence_number": 3,
                "provider_timestamp": datetime(2026, 12, 23, 14, 0, 15, tzinfo=timezone.utc),
            },
            received_at_utc=datetime(2026, 12, 23, 14, 0, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(q_cross.quality_status, QuoteQualityStatus.CROSSED_BOOK.value)
        agg.ingest_quote(q_cross)

        q_bad_tick, _ = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.502",
                "ask": "30.505",
                "last": "30.502",
                "volume": "2",
                "sequence_number": 4,
                "provider_timestamp": datetime(2026, 12, 23, 14, 0, 16, tzinfo=timezone.utc),
            },
            received_at_utc=datetime(2026, 12, 23, 14, 0, 16, tzinfo=timezone.utc),
        )
        self.assertEqual(
            q_bad_tick.quality_status, QuoteQualityStatus.NON_TICK_ALIGNED_PRICE.value
        )
        agg.ingest_quote(q_bad_tick)

        # 4. Out-of-order sequence (#2 arriving late after #4)
        q_ooo, _ = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.500",
                "ask": "30.505",
                "last": "30.505",
                "volume": "1",
                "sequence_number": 2,
                "provider_timestamp": datetime(2026, 12, 23, 14, 0, 17, tzinfo=timezone.utc),
            },
            received_at_utc=datetime(2026, 12, 23, 14, 0, 17, tzinfo=timezone.utc),
        )
        self.assertEqual(q_ooo.quality_status, QuoteQualityStatus.OUT_OF_ORDER.value)

        # 5. Stale feed (received 12 seconds after provider_timestamp)
        t_stale_prov = datetime(2026, 12, 23, 14, 0, 20, tzinfo=timezone.utc)
        t_stale_recv = datetime(2026, 12, 23, 14, 0, 32, tzinfo=timezone.utc)
        q_stale, ev_stale = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.505",
                "ask": "30.510",
                "last": "30.505",
                "volume": "3",
                "sequence_number": 5,
                "provider_timestamp": t_stale_prov,
            },
            received_at_utc=t_stale_recv,
        )
        self.assertEqual(q_stale.quality_status, QuoteQualityStatus.STALE_FEED.value)
        self.assertFalse(ev_stale.is_tradable)

        # 6. Jump 4 minutes forward to 14:04:05 with sequence gap (#5 -> #11):
        # Minutes 14:01, 14:02, 14:03 had ZERO quotes -> ZERO synthetic bars may be emitted!
        t_after_gap = datetime(2026, 12, 23, 14, 4, 5, tzinfo=timezone.utc)
        q_gap, ev_gap = normalizer.normalize_quote(
            {
                "instrument_id": "SI5COH27",
                "bid": "30.550",
                "ask": "30.555",
                "last": "30.555",
                "volume": "7",
                "sequence_number": 11,
                "provider_timestamp": t_after_gap,
            },
            received_at_utc=t_after_gap,
        )
        self.assertEqual(q_gap.quality_status, QuoteQualityStatus.MISSING_SEQUENCE_GAP.value)
        self.assertEqual(ev_gap.missing_gap_size, 5)

        emitted_step = agg.ingest_quote(q_gap)
        flushed = agg.flush_all()
        all_m1_bars = emitted_step["M1"] + flushed["M1"]

        # Strictly 2 M1 bars exist (14:00 and 14:04) — zero synthetic bars for 14:01, 14:02, 14:03!
        self.assertEqual(len(all_m1_bars), 2)
        self.assertEqual(all_m1_bars[0].start_time_utc, datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(all_m1_bars[0].volume, Decimal("5"))
        self.assertEqual(all_m1_bars[1].start_time_utc, datetime(2026, 12, 23, 14, 4, tzinfo=timezone.utc))
        self.assertEqual(all_m1_bars[1].prior_empty_buckets_skipped, 3)
        self.assertEqual(all_m1_bars[1].quality_status, BarQualityStatus.GAP_OBSERVED.value)
        self.assertEqual(agg.diagnostics.missing_time_buckets_count, 3)

    def test_acm_comex_cbot_sessions_dst_and_fnd_front_month_selection(self) -> None:
        cal = build_mxv_session_calendar_v1()
        catalog = build_mxv_paper_catalog_v1()

        # Winter CST (UTC-6): Maintenance break 16:00-17:00 CST == 22:00-23:00 UTC
        winter_open = datetime(2026, 12, 23, 21, 30, tzinfo=timezone.utc)
        winter_break = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)
        self.assertTrue(cal.is_session_open(catalog["SI5COH27"], winter_open))
        self.assertFalse(cal.is_session_open(catalog["SI5COH27"], winter_break))
        self.assertEqual(
            cal.get_session_phase(catalog["SILH27"], winter_break),
            SessionPhase.MAINTENANCE_BREAK,
        )

        # Summer CDT (UTC-5): Maintenance break 16:00-17:00 CDT == 21:00-22:00 UTC!
        summer_break = datetime(2026, 7, 15, 21, 30, tzinfo=timezone.utc)
        summer_reopen = datetime(2026, 7, 15, 22, 15, tzinfo=timezone.utc)
        self.assertFalse(cal.is_session_open(catalog["SI5COH27"], summer_break))
        self.assertTrue(cal.is_session_open(catalog["SI5COH27"], summer_reopen))

        # CBOT Mini Corn (XCH27) intraday pause: 07:45-08:30 CST == 13:45-14:30 UTC in winter
        cbot_pause = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
        cbot_day_open = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(
            cal.get_session_phase(catalog["XCH27"], cbot_pause),
            SessionPhase.INTRADAY_PAUSE,
        )
        self.assertTrue(cal.is_session_open(catalog["XCH27"], cbot_day_open))

        # Pre-FND active front-month contract rollover selection (SILH27 -> SILK27)
        sil_h27 = catalog["SILH27"]  # mandatory_close_at_utc = 2027-02-24T15:00:00Z
        sil_k27 = VersionedInstrumentSpec(
            instrument_id="SILK27",
            canonical_symbol="SIL",
            contract_month_code="SILK27",
            exchange_code="COMEX",
            product_group=InstrumentProductGroup.SILVER_MICRO,
            settlement_type="PHYSICAL",
            contract_size=Decimal("1000"),
            tick_size=Decimal("0.005"),
            tick_value_usd=Decimal("5.00"),
            initial_margin_exchange_usd=Decimal("5800"),
            effective_initial_margin_vnd=Decimal("179916000"),
            maintenance_margin_vnd=Decimal("152928600"),
            fee_per_lot_vnd=Decimal("320000"),
            first_notice_date=date(2027, 4, 30),
            mandatory_close_at_utc=datetime(2027, 4, 28, 15, 0, tzinfo=timezone.utc),
            last_trading_date=date(2027, 5, 26),
        )

        # 5 days before SILH27 mandatory close -> SILH27 is active front month
        early_ts = datetime(2027, 2, 19, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(hours_until_mandatory_close(sil_h27, early_ts), Decimal("120"))
        front_early = select_active_front_month([sil_h27, sil_k27], early_ts, rollover_buffer_hours=48)
        assert front_early is not None
        self.assertEqual(front_early.instrument_id, "SILH27")

        # 24 hours before SILH27 mandatory close (<= 48h buffer) -> rolls cleanly to SILK27!
        near_fnd_ts = datetime(2027, 2, 23, 15, 0, tzinfo=timezone.utc)
        front_rolled = select_active_front_month(
            [sil_h27, sil_k27], near_fnd_ts, rollover_buffer_hours=48
        )
        assert front_rolled is not None
        self.assertEqual(front_rolled.instrument_id, "SILK27")


if __name__ == "__main__":
    unittest.main()
