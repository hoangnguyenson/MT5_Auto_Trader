# AUTO COMMODITY TRADER — DATABASE SCHEMA & MVP ROADMAP (`DATABASE_SCHEMA.md` & `MVP_ROADMAP.md`)

- **Version**: `1.0.0` (`TASK 01` Deliverable)
- **Date**: `2026-12-23`

---

## 1. Canonical Additive Commodity Schema Summary (`24` Tables in `backend/src/db/schema/commodity.ts`)

All tables below are **100% additive** (migrations `0003` & `0004`), use `UUIDv7` primary keys, `NUMERIC` financial precision (zero floats), `TIMESTAMPTZ` UTC timestamps, and PostgreSQL 16 `ENABLE + FORCE ROW LEVEL SECURITY`:

1. **Global Catalog & Governed AI Registry (`10` tables — Read by `app_rw`, Mutated only by Privileged `ADMIN`/`SYSTEM`)**:
   - `commodity_brokers` (`provider_code`, `capabilities_json`, `status`)
   - `commodity_instruments` (`broker_id`, `provider_instrument_id`, `canonical_symbol` e.g. `SI5CO`/`SIL`/`XC`/`XB`, `contract_month_code`, `exchange_code`, `product_group` e.g. `SILVER_NANO`/`SILVER_MICRO`/`AGRI_MINI`, `settlement_type`)
   - `commodity_contract_specs` (`instrument_id`, `spec_version`, `contract_size`, `tick_size`, `tick_value`, `initial_margin_exchange`, `mxv_margin_multiplier`, `effective_initial_margin_vnd`, `maintenance_margin_vnd`, `first_notice_date`, `mandatory_close_at`, `last_trading_date`, `fee_per_lot_vnd`, `is_current`)
   - `commodity_trading_sessions` (`instrument_id`, `timezone`, `sessions_json`, `holidays_json`, `effective_from`, `effective_to`)
   - `commodity_capital_tier_policies` (`tier_code`, `min_equity_vnd`, `max_equity_vnd`, `hysteresis_buffer_vnd`, `allowed_product_groups`, `max_margin_utilization_pct`, `max_single_contract_margin_pct`, `enable_dynamic_nano_downshift`, `requires_advisor_approval`)
   - `commodity_market_bars` (`instrument_id`, `owner_user_id`, `redistribution_scope`, `timeframe`, `start_time_utc`, `end_time_utc`, `open`, `high`, `low`, `close`, `volume`, `source`, `quality_status`)
   - `commodity_market_events` (`instrument_id`, `event_type`, `event_time`, `source`, `payload_ref`)
   - `commodity_ai_models` (`model_name`, `version`, `model_scope`, `artifact_ref`, `artifact_sha256`, `dataset_lineage_json`, `status`, `evaluation_status`, `approved_by_user_id`)
   - `commodity_model_evaluations` (`model_id`, `dataset_id`, `metrics_json`, `evaluation_date`)
   - `commodity_agent_releases` (`version`, `download_url`, `sha256_checksum`, `ed25519_signature`, `is_active`)

2. **Tenant-Isolated Operational, Risk, Advisory & Execution Tables (`14` tables — `user_id NOT NULL` + Composite Tenant FKs + `FORCE RLS`)**:
   - `commodity_agents` (`user_id`, `device_id`, `license_activation_id`, `agent_instance_key`, `connector_code`, `paper_mode_only`, `status`, `last_heartbeat_at`)
   - `commodity_agent_heartbeats` (`user_id`, `commodity_agent_id`, `account_id`, `engine_state`, `broker_connected`, `feed_latency_ms`, `order_latency_ms`, `reconciliation_drift_count`, `equity_vnd_snapshot`, `recorded_at`)
   - `commodity_broker_connections` (`user_id`, `broker_id`, `auth_mode`, `external_member_code`, `local_vault_secret_ref`, `status` — **zero credential columns**)
   - `commodity_accounts` (`user_id`, `connection_id`, `commodity_agent_id`, `external_account_id`, `account_mode`, `base_currency`, `fx_rate_usd_vnd`, `assigned_capital_tier`, `latest_balance`, `latest_equity`, `latest_equity_vnd`, `margin_used`, `margin_available`, `live_approved_at`, `status`)
   - `commodity_account_snapshots` (`user_id`, `account_id`, `balance`, `equity`, `equity_vnd`, `margin_used`, `margin_available`, `captured_at`)
   - `commodity_advisory_profiles` (`user_id`, `account_id`, `advisor_user_id`, `profile_version`, `approved_symbols_json`, `max_lots_map_json`, `advisor_notes`, `checksum_sha256`, `customer_confirmed_at`, `status`)
   - `commodity_risk_profiles` (`user_id`, `account_id`, `policy_version`, `risk_per_trade_pct`, `daily_loss_limit_pct`, `max_drawdown_pct`, `max_simultaneous_positions`, `max_exposure_per_instrument_pct`, `max_concurrent_orders`, `dynamic_nano_downshift_enabled`, `kill_switch_latched`, `limits_json`)
   - `commodity_risk_snapshots` (`user_id`, `account_id`, `exposure_vnd`, `margin_ratio_pct`, `daily_dd_pct`, `overall_dd_pct`, `active_capital_tier`, `captured_at`)
   - `commodity_strategies` & `commodity_strategy_versions` & `commodity_signals` (signed strategy configs & audit signals)
   - `commodity_orders` (`UNIQUE(account_id, client_order_id)`, partial `UNIQUE(broker_id, account_id, external_order_id)`, 11-state futures lifecycle + `reconciliation_required`)
   - `commodity_fills` *(append-only)* & `commodity_positions` & `commodity_execution_events` *(append-only, redacted)* & `commodity_idempotency_keys`
   - `commodity_execution_jobs` & `commodity_execution_job_events` *(append-only)* (11-state CAS control jobs)
   - `commodity_backtest_runs` & `commodity_ai_predictions`

*(Total additive Commodity tables: **29 tables**, keeping all **41 canonical FX/SaaS tables** 100% intact).*
