# TASK 00 — DATABASE ASSESSMENT & ADDITIVE MIGRATION PLAN (`PostgreSQL 16.6`)

- **Audit Date**: `2026-12-23`
- **Database Engine**: **PostgreSQL 16.6** (`pgcrypto`, UUIDv7 primary keys, Drizzle ORM `0.39.3`, 5-Role Least-Privilege ACL + `ENABLE` & `FORCE ROW LEVEL SECURITY` on 100% of tables)
- **Audited Schema Source**: `D:\MT5_Auto_Trader\backend\src\db\schema\*.ts` and `D:\MT5_Auto_Trader\backend\src\db\migrations\0001_initial_foundation.sql` + `0002_triggers_roles_and_rls.sql`
- **Mode**: **100% READ-ONLY ASSESSMENT** (no migrations created or executed in `TASK 00`)

---

## 1. Existing Database Inventory (`CANONICAL_41_TABLES`)

All **41 canonical tables** (+ `schema_migrations`) were verified directly from `backend/src/db/schema/index.ts` and `0001_initial_foundation.sql`:

### 1.1 Existing Entity-Relationship Diagram (Actual Verified Schema)

```mermaid
erDiagram
    users ||--|| user_profiles : "1:1 profile"
    users ||--o{ user_roles : "has"
    roles ||--o{ user_roles : "assigned"
    roles ||--o{ role_permissions : "grants"
    permissions ||--o{ role_permissions : "included_in"
    users ||--o{ user_sessions : "web_sessions"
    users ||--o{ auth_verification_tokens : "tokens"
    users ||--o{ desktop_auth_handoffs : "pkce_handoffs"

    plans ||--o{ plan_prices : "priced_in"
    plans ||--o{ entitlements : "defines"
    entitlement_features ||--o{ entitlements : "feature_def"
    users ||--o{ subscriptions : "subscribes"
    plans ||--o{ subscriptions : "plan"
    users ||--o{ orders : "billing_checkout_orders"
    orders ||--o{ payment_transactions : "paid_by"
    orders ||--o{ invoices : "invoiced"
    payment_transactions ||--o{ payment_refunds : "refunded"
    subscriptions ||--o{ subscription_events : "history"
    users ||--o{ affiliate_credit_events : "15pct_time_ledger"
    users ||--o{ subscription_entitlement_snapshots : "compiled_snapshot"

    users ||--o{ licenses : "primary_license"
    licenses ||--o{ license_events : "history"
    users ||--o{ devices : "ed25519_devices"
    devices ||--o{ device_sessions : "rotating_tokens"
    licenses ||--o{ license_activations : "activates"
    devices ||--o{ license_activations : "bound_to"
    devices ||--o{ device_events : "security_log"

    devices ||--o{ agents : "runs_mt5_agent"
    users ||--o{ mt5_accounts : "fx_accounts"
    agents ||--o{ mt5_accounts : "monitors"
    mt5_accounts ||--|| trading_configurations : "fx_config"
    agents ||--o{ agent_heartbeats : "telemetry"
    agents ||--o{ agent_events : "fx_events"
    mt5_accounts ||--o{ execution_jobs : "fx_jobs"
    execution_jobs ||--o{ execution_job_events : "job_transitions"

    users ||--o{ audit_logs : "sha256_hash_chain"
    audit_logs ||--o| admin_actions : "justification"
    users ||--o{ notifications : "alerts"
```

### 1.2 Classification of All 41 Existing Tables

| Domain | Existing Tables (Count) | Classification | Rationale & Collision Analysis |
|---|---|---|---|
| **A. Identity & Access** | `users`, `user_profiles`, `roles`, `permissions`, `role_permissions`, `user_roles`, `user_sessions`, `auth_verification_tokens`, `desktop_auth_handoffs` (`9`) | **`REUSE AS-IS`** *(seed new permission rows only)* | Single tenant root (`users.id` UUIDv7). `user_profiles` already stores `preferred_currency = 'VND'` and `timezone = 'Asia/Ho_Chi_Minh'`. |
| **B. Subscription, Billing & Affiliate** | `payment_providers`, `plans`, `plan_prices`, `subscriptions`, `orders`, `payment_transactions`, `subscription_events`, `payment_webhook_events`, `payment_provider_customers`, `invoices`, `payment_refunds`, `affiliate_credit_events` (`12`) | **`REUSE AS-IS`** *(seed Commodity/Bundle SKUs)* | **CRITICAL TABLE NAME COLLISION PREVENTED**: `public.orders` already exists for SaaS billing checkouts! Commodity trading orders MUST be named `public.commodity_orders`. |
| **C. Entitlements** | `entitlement_features`, `entitlements`, `subscription_entitlement_snapshots` (`3`) | **`EXTEND VIA SEED / OPTIONAL JSONB`** | `entitlement_features` + `entitlements` is a normalized EAV catalog compiled dynamically into `subscription_entitlement_snapshots.compiled_features` (`JSONB`). Zero destructive DDL required on `subscription_entitlement_snapshots`! |
| **D. Licensing & Devices** | `licenses`, `license_events`, `devices`, `device_sessions`, `license_activations`, `device_events` (`6`) | **`REUSE AS-IS`** | One customer Windows/VPS machine (`devices.id` with Ed25519 SPKI fingerprint) can run MT5 Agent, Commodity Agent, or both under the user's primary `licenses` quota (`max_devices`). |
| **E. MT5 Agent & Accounts** | `agents`, `mt5_accounts`, `trading_configurations`, `agent_heartbeats`, `agent_events` (`5`) | **`FX-ONLY (DO NOT MODIFY)`** | `agents` has `mt5_terminal_running`, and `agent_heartbeats`/`agent_events` hold foreign keys to `mt5_accounts`. Keeping these 5 tables strictly FX-only guarantees 0% MT5 regression. |
| **F. Execution Jobs** | `execution_jobs`, `execution_job_events` (`2`) | **`FX-ONLY (DO NOT MODIFY)`** | `execution_jobs.mt5_account_id` is `NOT NULL` with composite FK `(mt5_account_id, user_id) -> mt5_accounts(id, user_id)` (`jobs.ts#L28-L68`). Altering this FK would endanger live FX job integrity; create parallel `commodity_execution_jobs` + `commodity_execution_job_events`. |
| **G. Governance & Releases** | `audit_logs`, `admin_actions`, `notifications` (`3`)<br>`agent_releases` (`1`) | **`REUSE AS-IS`** (`3`)<br>**`EXTEND ADDITIVELY`** (`agent_releases`) | `audit_logs`, `admin_actions`, and `notifications` are 100% domain-agnostic. For `agent_releases`, either add `agent_domain VARCHAR(24) NOT NULL DEFAULT 'FX_MT5'` (updating unique constraint to `(agent_domain, version)`) or add `commodity_agent_releases` to keep `0001` constraints untouched (recommended: separate `commodity_agent_releases` for 100% additive safety!). |

---

## 2. Proposed Commodity Domain Schema (`26` New `commodity_*` Tables)

Designed to satisfy **Specification Section 6.2–6.4**, the **5-Role `FORCE RLS` architecture**, AND the **Silver-First 3-Tier Capital Routing Strategy (`< 200M VND Silver Nano` / `200–500M VND Silver Micro & Agri Mini` / `> 500M VND Bespoke Advisory`)**:

### 2.1 Global / Catalog Commodity Tables (Read by `app_rw`, Written only by Privileged `ADMIN`/`SYSTEM`)

| # | Proposed Table | Key Columns & Financial Precision (`NUMERIC`, Never `FLOAT`) | Purpose & Silver/MXV Specifics |
|---|---|---|---|
| 1 | `commodity_brokers` | `id (UUIDv7 PK)`, `provider_code VARCHAR(32) UNIQUE` (`CQG_WEBAPI`, `MXV_MEMBER_GW`, `PAPER_SIM`), `name`, `connector_type`, `capabilities_json JSONB`, `status`, `config_version INT` | Declares verified broker/gateway capabilities (no unverified capability assumptions). |
| 2 | `commodity_instruments` | `id (UUIDv7 PK)`, `broker_id FK`, `provider_instrument_id VARCHAR(64)`, `canonical_symbol VARCHAR(32)` (e.g. `SI5CO`, `SIL`, `XC`, `XB`), `contract_month_code VARCHAR(32)` (e.g. `SI5COH27`, `SILH27`), `exchange_code VARCHAR(24)` (`ACM`, `COMEX`, `CBOT`), `product_group VARCHAR(32)` (`SILVER_NANO`, `SILVER_MICRO`, `AGRI_MINI`, `SILVER_STD`, `BESPOKE_OTHER`), `settlement_type VARCHAR(24)` (`CASH`, `PHYSICAL`), `status` | Master catalog separating **Product Group** (used by Capital-Tier Router!) from monthly **Contract Code** (`SI5COH27`). `UNIQUE(broker_id, provider_instrument_id)`. |
| 3 | `commodity_contract_specs` | `id (UUIDv7 PK)`, `instrument_id FK`, `spec_version INT`, `contract_size NUMERIC(18,4)` (`100` oz vs `1000` oz), `unit_label VARCHAR(24)` (`troy_oz`, `bushel`), `tick_size NUMERIC(18,6)` (`0.005000`), `tick_value NUMERIC(18,4)` (`0.5000` vs `5.0000`), `currency CHAR(3)` (`USD`), `initial_margin_exchange NUMERIC(18,2)`, `mxv_margin_multiplier NUMERIC(6,4)` (default `1.2000`), `effective_initial_margin_vnd NUMERIC(18,0)`, `maintenance_margin_vnd NUMERIC(18,0)`, `first_notice_date DATE`, `mandatory_close_at TIMESTAMPTZ`, `last_trading_date DATE`, `fee_per_lot_vnd NUMERIC(18,0)`, `source_doc_ref VARCHAR(255)`, `is_current BOOLEAN` | Versioned contract & margin rules. Explicitly tracks **`mandatory_close_at` (MXV pre-FND cutoff)** and **`effective_initial_margin_vnd`** for dynamic margin-ratio checks on `SIL` vs `SI5CO`! |
| 4 | `commodity_trading_sessions` | `id (UUIDv7 PK)`, `instrument_id FK`, `timezone VARCHAR(64)`, `dst_mode VARCHAR(24)`, `sessions_json JSONB`, `holidays_json JSONB`, `effective_from DATE`, `effective_to DATE` | Tracks ACM (`SI5CO` winter `05:00–04:00+1 ICT`) and COMEX/CBOT daily maintenance pauses & US/MXV holiday schedules. |
| 5 | `commodity_capital_tier_policies` | `id (UUIDv7 PK)`, `policy_version INT`, `tier_code VARCHAR(32)` (`TIER_1_NANO_UNDER_200M`, `TIER_2_MICRO_MINI_200M_500M`, `TIER_3_BESPOKE_OVER_500M`), `min_equity_vnd NUMERIC(18,0)`, `max_equity_vnd NUMERIC(18,0)`, `hysteresis_buffer_vnd NUMERIC(18,0)` (`10000000`), `allowed_product_groups JSONB`, `max_margin_utilization_pct NUMERIC(5,2)`, `enable_dynamic_nano_downshift BOOLEAN`, `requires_advisor_approval BOOLEAN`, `is_active BOOLEAN` | **Versioned DB representation of the User's 3-Tier Capital Strategy** (zero hardcoded VND thresholds in application code!). |
| 6 | `commodity_market_bars` | `id (UUIDv7 PK)`, `instrument_id FK`, `entitlement_scope VARCHAR(32)` (`LICENSED_VENDOR` / `SYNTHETIC_DEMO` — never cross-tenant leaked), `timeframe VARCHAR(8)`, `start_time_utc TIMESTAMPTZ`, `end_time_utc TIMESTAMPTZ`, `open NUMERIC(18,6)`, `high NUMERIC(18,6)`, `low NUMERIC(18,6)`, `close NUMERIC(18,6)`, `volume NUMERIC(18,4)`, `source VARCHAR(48)`, `quality_status VARCHAR(24)` | Partition-ready OHLCV table (`UNIQUE(instrument_id, timeframe, start_time_utc, source)`). |
| 7 | `commodity_market_events` | `id (UUIDv7 PK)`, `instrument_id FK`, `event_type VARCHAR(48)` (`MARGIN_CHANGE`, `FND_NOTICE`, `ROLLOVER_SWITCH`, `MACRO_SHOCK`), `event_time TIMESTAMPTZ`, `source VARCHAR(64)`, `payload_ref JSONB` | Captures MXV margin circulars, `FND` cutoffs, and US CPI/FOMC macro blackouts affecting Silver. |
| 8 | `commodity_ai_models` | `id (UUIDv7 PK)`, `model_name VARCHAR(96)`, `version VARCHAR(32)`, `model_scope VARCHAR(32)` (`REGIME_DETECTION`, `SIGNAL_QUALITY`), `artifact_ref VARCHAR(255)`, `artifact_sha256 CHAR(64)`, `dataset_lineage_json JSONB`, `status VARCHAR(24)` (`DRAFT`, `PAPER_VALIDATED`, `APPROVED`, `RETIRED`), `evaluation_status VARCHAR(24)`, `approved_by_user_id UUID FK` | Governed AI registry (no autonomous live deployment). |
| 9 | `commodity_model_evaluations` | `id (UUIDv7 PK)`, `model_id FK`, `dataset_id VARCHAR(96)`, `walk_forward_window JSONB`, `metrics_json JSONB`, `evaluation_date TIMESTAMPTZ` | Walk-forward & out-of-sample evaluation evidence before human sign-off. |
| 10 | `commodity_agent_releases` | `id (UUIDv7 PK)`, `version VARCHAR(32) UNIQUE`, `min_protocol_version SMALLINT`, `download_url VARCHAR(512)`, `sha256_checksum CHAR(64)`, `size_bytes BIGINT`, `ed25519_signature TEXT`, `is_mandatory BOOLEAN`, `is_active BOOLEAN`, `published_by_user_id UUID FK`, `published_at TIMESTAMPTZ` | Dedicated signed installer release registry for Commodity Agent (zero collision with MT5 `agent_releases`). |

### 2.2 Tenant-Scoped Commodity Tables (`user_id NOT NULL` + Composite Tenant FKs + `ENABLE & FORCE RLS`)

| # | Proposed Table | Tenant Key & Composite FKs | Key Columns & Constraints |
|---|---|---|---|
| 11 | `commodity_agents` | `user_id`, `(device_id, user_id) -> devices`, `(license_activation_id, user_id) -> license_activations` | `agent_instance_key` (default `'commodity_primary'`), `agent_version`, `connector_code`, `status`, `broker_connected`, `paper_mode_only BOOLEAN DEFAULT TRUE`, `last_heartbeat_at`. |
| 12 | `commodity_agent_heartbeats` | `user_id`, `(commodity_agent_id, user_id) -> commodity_agents` | `account_id`, `engine_state`, `broker_connected`, `feed_latency_ms`, `order_latency_ms`, `reconciliation_drift_count`, `equity_vnd_snapshot NUMERIC(18,0)`, `recorded_at`. |
| 13 | `commodity_broker_connections` | `user_id`, `broker_id -> commodity_brokers` | `auth_mode`, `status`, `external_member_code VARCHAR(32)` (MXV Trading Member code), `local_vault_secret_ref VARCHAR(128)` (**ZERO plaintext credentials / tokens!**). |
| 14 | `commodity_accounts` | `user_id`, `(connection_id, user_id) -> commodity_broker_connections`, `(commodity_agent_id, user_id) -> commodity_agents` | `external_account_id VARCHAR(64)`, `account_mode VARCHAR(12)` (`PAPER`, `DEMO`, `LIVE`), `base_currency CHAR(3)` (`VND` or `USD`), `fx_rate_usd_vnd NUMERIC(12,2)`, `assigned_capital_tier VARCHAR(32)`, `advisory_lock_required BOOLEAN`, `live_approved_at TIMESTAMPTZ`, `status`. |
| 15 | `commodity_account_snapshots` | `user_id`, `(account_id, user_id) -> commodity_accounts` | `balance NUMERIC(18,2)`, `equity NUMERIC(18,2)`, `equity_vnd NUMERIC(18,0)`, `margin_used NUMERIC(18,2)`, `margin_available NUMERIC(18,2)`, `margin_ratio_pct NUMERIC(6,2)`, `captured_at TIMESTAMPTZ`. |
| 16 | `commodity_advisory_profiles` | `user_id`, `(account_id, user_id) -> commodity_accounts`, `advisor_user_id -> users` | **Supports Tier 3 (`> 500M VND`) Bespoke Advisory**: `profile_version INT`, `approved_instruments_json JSONB`, `custom_limits_json JSONB`, `advisor_notes TEXT`, `config_checksum CHAR(64)`, `customer_confirmed_at TIMESTAMPTZ`, `status` (`DRAFT`, `ACTIVE`, `REVOKED`). |
| 17 | `commodity_risk_profiles` | `user_id`, `(account_id, user_id) -> commodity_accounts` | `version INT`, `capital_tier_override VARCHAR(32)` (only allowed downward/stricter, never looser!), `risk_per_trade_pct NUMERIC(5,2)` (`0.50`), `daily_loss_limit_pct NUMERIC(5,2)` (`2.00`), `max_drawdown_pct NUMERIC(5,2)` (`5.00`), `max_simultaneous_positions SMALLINT` (`3`), `max_exposure_per_instrument_pct NUMERIC(5,2)` (`30.00`), `max_concurrent_orders SMALLINT` (`5`), `kill_switch_latched BOOLEAN`, `limits_json JSONB`, `signature_ed25519 TEXT`. |
| 18 | `commodity_risk_snapshots` | `user_id`, `(account_id, user_id) -> commodity_accounts` | `exposure_vnd NUMERIC(18,0)`, `margin_utilization_pct NUMERIC(6,2)`, `daily_dd_pct NUMERIC(6,2)`, `overall_dd_pct NUMERIC(6,2)`, `active_capital_tier VARCHAR(32)`, `captured_at TIMESTAMPTZ`. |
| 19 | `commodity_strategies` | `user_id` (or `NULL` for system baseline templates with read-only catalog RLS) | `code VARCHAR(64)`, `name`, `target_product_group VARCHAR(32)` (`SILVER_NANO`, `SILVER_MICRO`, `AGRI_MINI`), `status`, `domain VARCHAR(24)` (`COMMODITY`). |
| 20 | `commodity_strategy_versions` | `user_id`, `strategy_id -> commodity_strategies` | `version INT`, `config_json JSONB`, `checksum CHAR(64)`, `ed25519_signature TEXT`, `created_at TIMESTAMPTZ`. |
| 21 | `commodity_signals` | `user_id`, `(account_id, user_id) -> commodity_accounts`, `strategy_version_id`, `instrument_id` | `direction VARCHAR(8)` (`BUY`, `SELL`), `confidence NUMERIC(5,4)`, `regime_label VARCHAR(32)`, `suggested_qty INT`, `downshifted_to_nano BOOLEAN`, `created_at TIMESTAMPTZ`. |
| 22 | `commodity_orders` | `user_id`, `(account_id, user_id) -> commodity_accounts`, `instrument_id`, `broker_id` | `client_order_id VARCHAR(64)` (`<= 64B` CQG-safe), `external_order_id VARCHAR(96)`, `side VARCHAR(8)`, `order_type VARCHAR(20)`, `time_in_force VARCHAR(12)`, `qty INT` (**integer futures lots**), `filled_qty INT`, `limit_price NUMERIC(18,6)`, `stop_price NUMERIC(18,6)`, `status VARCHAR(24)` (`CREATED`, `RISK_CHECKED`, `SUBMITTING`, `ACKNOWLEDGED`, `PARTIALLY_FILLED`, `FILLED`, `REJECTED`, `CANCEL_PENDING`, `CANCELLED`, `EXPIRED`, `UNKNOWN`), `reconciliation_required BOOLEAN`.<br>**Constraints**: `UNIQUE(account_id, client_order_id)` and partial `UNIQUE(broker_id, account_id, external_order_id) WHERE external_order_id IS NOT NULL`. |
| 23 | `commodity_fills` *(Append-Only)* | `user_id`, `(order_id, user_id) -> commodity_orders`, `(account_id, user_id) -> commodity_accounts` | `external_execution_id VARCHAR(96)`, `qty INT`, `price NUMERIC(18,6)`, `fee NUMERIC(18,4)`, `fee_currency CHAR(3)`, `executed_at TIMESTAMPTZ`. `UNIQUE(account_id, external_execution_id)`. |
| 24 | `commodity_positions` | `user_id`, `(account_id, user_id) -> commodity_accounts`, `instrument_id` | `side VARCHAR(8)` (`LONG`, `SHORT`, `FLAT`), `qty INT`, `avg_price NUMERIC(18,6)`, `unrealized_pnl_usd NUMERIC(18,4)`, `unrealized_pnl_vnd NUMERIC(18,0)`, `fnd_warning_state VARCHAR(24)`, `updated_at TIMESTAMPTZ`. `UNIQUE(account_id, instrument_id, side)`. |
| 25 | `commodity_execution_events` *(Append-Only)* | `user_id`, `(account_id, user_id) -> commodity_accounts`, `order_id` | `event_uuid UUID UNIQUE`, `event_type VARCHAR(48)`, `broker_event_id VARCHAR(96)`, `payload_redacted JSONB` (protected by `fn_redact_sensitive_jsonb` trigger!), `created_at TIMESTAMPTZ`. |
| 26 | `commodity_idempotency_keys` & `commodity_execution_jobs` / `commodity_execution_job_events` / `commodity_backtest_runs` / `commodity_ai_predictions` | `user_id`, `(account_id, user_id) -> commodity_accounts` | `UNIQUE(account_id, idempotency_key)` on `commodity_idempotency_keys`; 11-state CAS job state machine on `commodity_execution_jobs` mirroring `fn_enforce_execution_job_guards()`; reproducible backtest metadata (`dataset_version`, `assumptions_json`, `metrics_json`) on `commodity_backtest_runs`; read-only regime evaluations on `commodity_ai_predictions`. *(Note: counting `commodity_execution_jobs`, `commodity_execution_job_events`, `commodity_backtest_runs`, `commodity_ai_predictions`, and `commodity_idempotency_keys` brings the complete Commodity domain schema to **30 strictly isolated tables**).* |

---

## 3. Proposed Commodity Domain ERD

```mermaid
erDiagram
    users ||--o{ commodity_broker_connections : "owns"
    commodity_brokers ||--o{ commodity_broker_connections : "provider"
    commodity_broker_connections ||--o{ commodity_accounts : "provisions"
    devices ||--o{ commodity_agents : "hosts"
    commodity_agents ||--o{ commodity_accounts : "executes_for"

    commodity_accounts ||--o{ commodity_account_snapshots : "equity_margin_history"
    commodity_accounts ||--o| commodity_risk_profiles : "tier_and_limits"
    commodity_accounts ||--o| commodity_advisory_profiles : "tier3_over_500m_mandate"
    commodity_accounts ||--o{ commodity_risk_snapshots : "drawdown_telemetry"

    commodity_brokers ||--o{ commodity_instruments : "lists"
    commodity_instruments ||--o{ commodity_contract_specs : "versioned_specs_FND_margin"
    commodity_instruments ||--o{ commodity_trading_sessions : "session_calendar"
    commodity_instruments ||--o{ commodity_market_bars : "ohlcv_bars"
    commodity_instruments ||--o{ commodity_market_events : "margin_FND_events"

    commodity_strategies ||--o{ commodity_strategy_versions : "signed_versions"
    commodity_strategy_versions ||--o{ commodity_signals : "emits"
    commodity_strategy_versions ||--o{ commodity_backtest_runs : "evaluated_by"

    commodity_accounts ||--o{ commodity_orders : "places"
    commodity_instruments ||--o{ commodity_orders : "contract"
    commodity_orders ||--o{ commodity_fills : "executions"
    commodity_orders ||--o{ commodity_execution_events : "lifecycle_audit"
    commodity_accounts ||--o{ commodity_positions : "open_contracts"
    commodity_accounts ||--o{ commodity_idempotency_keys : "dedup_guard"
    commodity_accounts ||--o{ commodity_execution_jobs : "cloud_control_jobs"
    commodity_execution_jobs ||--o{ commodity_execution_job_events : "job_audit"

    commodity_ai_models ||--o{ commodity_model_evaluations : "walk_forward_report"
    commodity_ai_models ||--o{ commodity_ai_predictions : "regime_tags"
```

---

## 4. RLS, Tenant Isolation & Cross-Domain Data-Leakage Analysis

### 4.1 Identified Cross-Domain & Cross-Tenant Leakage Risks
1. **Market Data Entitlement Leakage (`CRITICAL` Compliance Risk)**:
   - If Customer A's Commodity Agent streams live CQG quotes/bars for `SI5CO` or `SIL` and uploads them to `commodity_market_bars`, allowing Customer B to query `commodity_market_bars` would constitute **unlicensed market data redistribution** (violating Spec Section 11.3).
   - **Database Defense**: Add `owner_user_id UUID NULL` and `redistribution_scope VARCHAR(24) NOT NULL CHECK (redistribution_scope IN ('TENANT_PRIVATE', 'LICENSED_PLATFORM_PUBLIC'))` on `commodity_market_bars`. Enforce PostgreSQL `FORCE RLS` policy:
     ```sql
     USING (
       (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
       OR redistribution_scope = 'LICENSED_PLATFORM_PUBLIC'
       OR public.app_is_privileged_context()
     )
     ```
2. **FX vs Commodity Cross-Domain Account Confusion**:
   - Prevented structurally by separate table namespaces (`mt5_accounts` vs `commodity_accounts`), composite tenant foreign keys `(account_id, user_id)`, and separate API routers (`/api/v1/mt5/*` vs `/api/v1/commodity/*`).
3. **Broker Credential Leakage into JSONB Columns**:
   - `commodity_broker_connections` has **zero password/token columns**. Furthermore, attach `public.fn_redact_sensitive_jsonb()` `BEFORE INSERT OR UPDATE` triggers (extended to match `cqg_password|member_token|api_secret|session_secret|private_key`) to `commodity_execution_events`, `commodity_execution_jobs`, `commodity_risk_profiles`, and `commodity_advisory_profiles`.
4. **Append-Only Ledger Tampering**:
   - Attach `public.fn_forbid_append_only_mutation()` triggers AND `REVOKE UPDATE, DELETE ... FROM app_rw` on `commodity_fills`, `commodity_execution_events`, and `commodity_execution_job_events` (matching `0002_triggers_roles_and_rls.sql#L36-L45`), plus update `backend/scripts/backup_restore_verify.ts` (`POST_RESTORE_5_ROLE_ACL_SQL`) in `TASK 02` so backup/restore drills verify all new tables alongside the original 41!

---

## 5. Indexing, Partitioning & Data Retention Strategy

1. **Financial Numeric Discipline**:
   - `NUMERIC(18,6)` for prices & tick sizes (`0.005000` USD/oz for `SI5CO` and `SIL`);
   - `NUMERIC(18,0)` for VND equity/margin/exposure (`200000000`, `500000000`);
   - `NUMERIC(18,2)` / `NUMERIC(18,4)` for USD balances, margins, and fees;
   - `INTEGER` for futures contract quantities (`qty >= 1`); **ZERO `FLOAT` / `REAL` columns**.
2. **High-Selectivity Indexes**:
   - `commodity_orders`: `(account_id, status, created_at DESC)`, `UNIQUE(account_id, client_order_id)`, partial `UNIQUE(broker_id, account_id, external_order_id) WHERE external_order_id IS NOT NULL`.
   - `commodity_fills`: `(order_id, executed_at ASC)`, `UNIQUE(account_id, external_execution_id)`.
   - `commodity_market_bars`: `(instrument_id, timeframe, start_time_utc DESC)`. Use PostgreSQL 16 declarative range partitioning (`PARTITION BY RANGE (start_time_utc)` monthly) once historical tick/M1 ingestion is enabled in `TASK 05`.
   - `commodity_account_snapshots` & `commodity_risk_snapshots`: `(account_id, captured_at DESC)` with 90-day high-resolution retention + daily rollup retention, and immediate purge hook (`DELETE WHERE owner_user_id = ...` / `source = ...`) if a market-data license expires (Spec Section 11.3).

---

## 6. Additive Migration & Rollback Plan (For `TASK 02` — Not Executed in `TASK 00`)

1. **Pre-Migration Baseline Gate**: Run all 8 existing Vitest suites (`72/72` FX tests) and `npm run db:backup-drill` before writing any migration.
2. **Migration Files to Add in `TASK 02`**:
   - `backend/src/db/migrations/0003_commodity_domain_additive.sql` (creates `commodity_*` tables, composite FKs, unique constraints, and indexes; **zero `ALTER DROP` or `RENAME` on existing 41 tables**).
   - `backend/src/db/migrations/0004_commodity_rls_and_triggers.sql` (applies `GRANT` to `app_rw`, `REVOKE UPDATE, DELETE` on append-only Commodity ledgers, `ENABLE + FORCE ROW LEVEL SECURITY`, tenant policies, `fn_touch_updated_at`, `fn_forbid_append_only_mutation`, and `fn_redact_sensitive_jsonb` triggers).
   - `backend/src/db/migrations/down/0004_commodity_rls_and_triggers.down.sql` & `0003_commodity_domain_additive.down.sql` (clean, tested `DROP` rollback restoring the exact 41-table FX state).
3. **Feature Flag Guard**: `COMMODITY_DOMAIN_ENABLED=false` by default in `.env.example` and `env.ts`.
4. **Post-Migration Verification Gate**: Re-run all 72 existing FX tests + new Commodity RLS/constraint tests + `db:backup-drill` verifying `41 + N` tables all enforce `FORCE RLS`.
