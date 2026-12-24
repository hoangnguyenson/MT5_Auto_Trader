# TASK 05 — FINAL REPORT (`Commodity Market Data Engine, Versioned MXV Contract Specs, DST Session Calendar & Feed Quality Guard`)

- **Date**: `2026-12-23`
- **Status**: `COMPLETED`
- **Prerequisites Reviewed**: `docs/COMMODITY/ARCHITECTURE.md`, `docs/COMMODITY/DATABASE_SCHEMA.md`.

## 1. Files Created
- `commodity_quant/market_data/models.py` — `Decimal`-exact `VersionedInstrumentSpec` (`spec_version`, `exchange_code`, `product_group`, `contract_multiplier`, `tick_size`, `tick_value_usd`, `mxv_margin_factor=1.20`, `initial_margin_vnd`, `first_notice_date_utc`, `mandatory_close_before_fnd_hours`), `NormalizedQuote`, `NormalizedBar`, JSON catalog loader, and `build_mxv_paper_catalog_v1(fx_rate_usd_vnd=Decimal("25850"))` covering:
  - **`SI5CO` (`SI5COH27` / `SI5COK27`)**: Silver Nano (ACM via MXV), `100 troy oz`, tick `0.005 USD/oz` (`$0.50/tick`), cash-settled.
  - **`SIL` (`SILH27` / `SILK27`)**: Silver Micro (COMEX via MXV), `1,000 troy oz`, tick `0.005 USD/oz` (`$5.00/tick`), physical-delivery underlying with mandatory pre-`FND` cutoff.
  - **`XC` (`XCH27`) & `XB` (`XBH27`)**: Mini Corn & Mini Soybean (CBOT via MXV), `1,000 bushels`.
- `commodity_quant/market_data/session_calendar.py` — `zoneinfo("America/Chicago")` DST-aware exchange schedules for `ACM`, `COMEX` (daily maintenance break `16:00–17:00 CT` and weekend closure), and `CBOT` (overnight + `07:45–08:30 CT` intraday pause + day session), plus `hours_until_mandatory_close()` and `select_active_front_month()` (`48h` Pre-`FND` rollover).
- `commodity_quant/market_data/quality_guard.py` — Stateful `FeedQualityGuard` flagging `DUPLICATE_SEQUENCE`, `OUT_OF_ORDER`, `MISSING_SEQUENCE_GAP`, `STALE_FEED`, `CROSSED_BOOK`, and `NON_TICK_ALIGNED_PRICE`.
- `commodity_quant/market_data/normalizer.py` — `CommodityQuoteNormalizer` & causal `TimeframeBarAggregator` (`M1`, `M5`, `M15`, `H1`) tagging `GAP_OBSERVED` / `prior_empty_buckets_skipped` without ever inventing synthetic quotes or placeholder bars.

## 2. Verification Commands & Results
- `python -B -m unittest tests.commodity.test_03_market_data_and_sessions -v`: **`3 / 3` tests PASSED** (`Decimal` tick/multiplier/margin math, US DST `America/Chicago` session/break transitions & `48h` Pre-`FND` front-month selection, quality guard anomaly detection with zero synthetic bars).
