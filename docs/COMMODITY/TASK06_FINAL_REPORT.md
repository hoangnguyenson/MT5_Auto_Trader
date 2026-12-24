# TASK 06 — FINAL REPORT (`Order Lifecycle FSM, Ambiguous Timeout Reconciliation & 3-Tier Silver-First Risk Engine`)

- **Date**: `2026-12-23`
- **Status**: `COMPLETED`
- **Prerequisites Reviewed**: `docs/COMMODITY/ARCHITECTURE.md`, `docs/COMMODITY/SECURITY.md`, `shared/contracts/commodity_policy_v1.schema.json`.

## 1. Files Created
- `commodity_agent/app/risk/capital_tier_router.py` — **3-Tier Silver-First Capital Routing & Suitability Engine**:
  1. **`TIER_1_NANO_UNDER_200M` (`< 200,000,000 VND`)**: Permits **Silver Nano (`SI5CO`, 100 oz)** exclusively; hard-blocks `SIL`, `SIE`, `XC`, `XB`, and all oversized contracts (`TIER1_ONLY_SILVER_NANO_ALLOWED`).
  2. **`TIER_2_MICRO_MINI_200M_500M` (`200,000,000 – 500,000,000 VND`)**: Permits Silver Micro (`SIL`), Silver Nano (`SI5CO`), and Mini Agriculture (`XC`, `XB`). Automatically executes **Dynamic Silver Nano Down-Shift** (`1 lot SIL -> 2..5 lots SI5CO`, capped by margin budget and `max_downshift_nano_lots`) whenever single-lot `SIL` MXV `120%` initial margin exceeds `max_single_contract_margin_pct` (`35%` equity default) or enters the `48h` Pre-`FND` cutoff window.
  3. **`TIER_3_BESPOKE_OVER_500M` (`> 500,000,000 VND`)**: Enforces cryptographically checksummed `AdvisoryMandate` requiring **both** `advisor_approved=True` and `customer_confirmed=True` plus symbol/lot caps.
  4. **Equity Hysteresis (`±10,000,000 VND`)**: Prevents intraday tier oscillation around `200M` and `500M VND`, defaulting open positions on tier down-transition to `DRAIN_AND_PROTECT`.
- `commodity_agent/app/risk/risk_guard.py` — Layer-2 `CommodityRiskGuard` enforcing live feature-flag gates (`COMMODITY_LIVE_TRADING_APPROVED=false` blocks non-paper orders), Kill-Switch, lease expiry (`DRAIN_AND_PROTECT`), unknown-order/position-drift freeze, session open check, stale-feed rejection (`> 5s`), fat-finger collar, Pre-`FND` block (allowing risk-reducing closes), max daily loss, max drawdown, per-trade risk (`SL ticks * tick_value_usd * fx_rate`), and MXV `120%` margin utilization cap.
- `commodity_agent/app/execution/order_manager.py` — `CommodityOrderManager` enforcing `(account_id, idempotency_key)` deduplication, pre-send SQLite WAL commit (`CREATED -> RISK_CHECKED -> SUBMITTING`), strict FSM validation (`ALLOWED_STATE_TRANSITIONS`), and transition to **`UNKNOWN` (`reconciliation_required=True`)** on timeout with **zero blind retries**.
- `commodity_agent/app/execution/reconciler.py` — `CommodityBrokerReconciler` resolving `UNKNOWN` orders against broker open/historical orders and fills (handling both landed-at-broker and never-landed cases), startup crash recovery, `detect_position_drift_and_freeze()`, and `kill_switch_and_emergency_close()`.

## 2. Verification Commands & Results
- `python -B -m unittest tests.commodity.test_04_silver_capital_tiers_and_risk -v`: **`3 / 3` tests PASSED**.
- `python -B -m unittest tests.commodity.test_05_order_lifecycle_and_reconciliation -v`: **`3 / 3` tests PASSED**.
