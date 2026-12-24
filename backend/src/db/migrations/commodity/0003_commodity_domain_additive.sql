-- ============================================================================
-- MIGRATION 0003: ADDITIVE COMMODITY & SILVER MXV DOMAIN TABLES (30 TABLES)
-- Engine: PostgreSQL 16+
-- Task: TASK 02 — Commodity Database Design & Additive Migrations
-- Guarantee: ZERO destructive DDL on existing 41 FX/SaaS tables.
-- ============================================================================

-- 1. GLOBAL CATALOG, CAPITAL TIERS, MARKET DATA, GOVERNED AI & RELEASES (10)

CREATE TABLE public.commodity_brokers (
  id UUID PRIMARY KEY,
  provider_code VARCHAR(32) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  connector_type VARCHAR(32) NOT NULL,
  capabilities_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  status VARCHAR(24) NOT NULL DEFAULT 'PAPER_ONLY'
    CHECK (status IN ('PAPER_ONLY', 'DEMO_ENABLED', 'LIVE_APPROVED', 'DISABLED')),
  config_version INTEGER NOT NULL DEFAULT 1 CHECK (config_version >= 1),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_instruments (
  id UUID PRIMARY KEY,
  broker_id UUID NOT NULL REFERENCES public.commodity_brokers(id) ON DELETE RESTRICT,
  provider_instrument_id VARCHAR(64) NOT NULL,
  symbol VARCHAR(32) NOT NULL,
  contract_month_code VARCHAR(32) NOT NULL,
  name VARCHAR(120) NOT NULL,
  exchange VARCHAR(24) NOT NULL,
  category VARCHAR(32) NOT NULL,
  product_group VARCHAR(32) NOT NULL
    CHECK (product_group IN ('SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI', 'SILVER_STD', 'BESPOKE_OTHER')),
  settlement_type VARCHAR(24) NOT NULL DEFAULT 'CASH'
    CHECK (settlement_type IN ('CASH', 'PHYSICAL')),
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE'
    CHECK (status IN ('ACTIVE', 'CLOSE_ONLY_PRE_FND', 'EXPIRED', 'SUSPENDED')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_instruments_broker_provider_id UNIQUE (broker_id, provider_instrument_id)
);

CREATE INDEX idx_commodity_instruments_group_status
  ON public.commodity_instruments(product_group, status);

CREATE TABLE public.commodity_contract_specs (
  id UUID PRIMARY KEY,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE CASCADE,
  version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  expiry DATE,
  first_notice_date DATE,
  mandatory_close_at TIMESTAMPTZ,
  tick_size NUMERIC(18, 6) NOT NULL CHECK (tick_size > 0),
  tick_value NUMERIC(18, 4) NOT NULL CHECK (tick_value > 0),
  contract_size NUMERIC(18, 4) NOT NULL CHECK (contract_size > 0),
  unit_label VARCHAR(32) NOT NULL,
  currency CHAR(3) NOT NULL DEFAULT 'USD',
  initial_margin_exchange NUMERIC(18, 2) NOT NULL CHECK (initial_margin_exchange >= 0),
  mxv_margin_multiplier NUMERIC(6, 4) NOT NULL DEFAULT 1.2000 CHECK (mxv_margin_multiplier >= 1.0),
  effective_initial_margin_vnd NUMERIC(18, 0) NOT NULL CHECK (effective_initial_margin_vnd >= 0),
  maintenance_margin_vnd NUMERIC(18, 0) NOT NULL CHECK (maintenance_margin_vnd >= 0),
  fee_per_lot_vnd NUMERIC(18, 0) NOT NULL DEFAULT 0 CHECK (fee_per_lot_vnd >= 0),
  source_doc_ref VARCHAR(255),
  is_current BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_contract_specs_ver UNIQUE (instrument_id, version)
);

CREATE UNIQUE INDEX uq_commodity_contract_specs_current
  ON public.commodity_contract_specs(instrument_id)
  WHERE is_current = TRUE;

CREATE TABLE public.commodity_trading_sessions (
  id UUID PRIMARY KEY,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE CASCADE,
  timezone VARCHAR(64) NOT NULL,
  session_definition JSONB NOT NULL,
  holidays_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  effective_from DATE NOT NULL,
  effective_to DATE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_capital_tier_policies (
  id UUID PRIMARY KEY,
  tier_code VARCHAR(36) NOT NULL UNIQUE
    CHECK (tier_code IN ('TIER_1_NANO_UNDER_200M', 'TIER_2_MICRO_MINI_200M_500M', 'TIER_3_BESPOKE_OVER_500M')),
  display_name VARCHAR(120) NOT NULL,
  policy_version INTEGER NOT NULL DEFAULT 1 CHECK (policy_version >= 1),
  min_equity_vnd NUMERIC(18, 0) NOT NULL CHECK (min_equity_vnd >= 0),
  max_equity_vnd NUMERIC(18, 0),
  hysteresis_buffer_vnd NUMERIC(18, 0) NOT NULL DEFAULT 10000000 CHECK (hysteresis_buffer_vnd >= 0),
  allowed_product_groups JSONB NOT NULL,
  max_margin_utilization_pct NUMERIC(5, 2) NOT NULL CHECK (max_margin_utilization_pct > 0 AND max_margin_utilization_pct <= 100),
  max_single_contract_margin_pct NUMERIC(5, 2) NOT NULL CHECK (max_single_contract_margin_pct > 0 AND max_single_contract_margin_pct <= 100),
  enable_dynamic_nano_downshift BOOLEAN NOT NULL DEFAULT TRUE,
  requires_advisor_approval BOOLEAN NOT NULL DEFAULT FALSE,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_market_bars (
  id UUID PRIMARY KEY,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE CASCADE,
  owner_user_id UUID REFERENCES public.users(id) ON DELETE CASCADE,
  redistribution_scope VARCHAR(32) NOT NULL DEFAULT 'TENANT_PRIVATE'
    CHECK (redistribution_scope IN ('TENANT_PRIVATE', 'LICENSED_PLATFORM_PUBLIC')),
  timeframe VARCHAR(12) NOT NULL,
  start_time_utc TIMESTAMPTZ NOT NULL,
  end_time_utc TIMESTAMPTZ NOT NULL CHECK (end_time_utc > start_time_utc),
  open NUMERIC(18, 6) NOT NULL,
  high NUMERIC(18, 6) NOT NULL,
  low NUMERIC(18, 6) NOT NULL,
  close NUMERIC(18, 6) NOT NULL,
  volume NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (volume >= 0),
  source VARCHAR(48) NOT NULL,
  quality_status VARCHAR(24) NOT NULL DEFAULT 'OK',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_commodity_market_bars_lookup
  ON public.commodity_market_bars(instrument_id, timeframe, start_time_utc DESC);

CREATE TABLE public.commodity_market_events (
  id UUID PRIMARY KEY,
  instrument_id UUID REFERENCES public.commodity_instruments(id) ON DELETE CASCADE,
  event_type VARCHAR(48) NOT NULL,
  event_time TIMESTAMPTZ NOT NULL,
  source VARCHAR(64) NOT NULL,
  payload_ref JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_ai_models (
  id UUID PRIMARY KEY,
  model_name VARCHAR(96) NOT NULL,
  version VARCHAR(32) NOT NULL,
  model_scope VARCHAR(32) NOT NULL DEFAULT 'REGIME_DETECTION'
    CHECK (model_scope IN ('REGIME_DETECTION', 'SIGNAL_QUALITY')),
  artifact_ref VARCHAR(255) NOT NULL,
  artifact_sha256 CHAR(64) NOT NULL,
  dataset_lineage_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  status VARCHAR(24) NOT NULL DEFAULT 'PAPER_ONLY'
    CHECK (status IN ('DRAFT', 'PAPER_ONLY', 'HUMAN_APPROVED', 'RETIRED')),
  evaluation_status VARCHAR(24) NOT NULL DEFAULT 'EVALUATED',
  approved_by_user_id UUID REFERENCES public.users(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_ai_models_name_ver UNIQUE (model_name, version)
);

CREATE TABLE public.commodity_model_evaluations (
  id UUID PRIMARY KEY,
  model_id UUID NOT NULL REFERENCES public.commodity_ai_models(id) ON DELETE CASCADE,
  dataset_id VARCHAR(96) NOT NULL,
  metrics JSONB NOT NULL,
  evaluation_date TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_agent_releases (
  id UUID PRIMARY KEY,
  version VARCHAR(32) NOT NULL UNIQUE,
  min_protocol_version SMALLINT NOT NULL DEFAULT 1,
  download_url VARCHAR(512) NOT NULL CHECK (download_url LIKE 'https://%'),
  sha256_checksum CHAR(64) NOT NULL,
  size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
  ed25519_signature TEXT NOT NULL,
  release_notes TEXT NOT NULL,
  is_mandatory BOOLEAN NOT NULL DEFAULT FALSE,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  published_by_user_id UUID REFERENCES public.users(id) ON DELETE RESTRICT,
  published_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. TENANT-ISOLATED OPERATIONAL, RISK, ADVISORY & EXECUTION TABLES (20)

CREATE TABLE public.commodity_agents (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  device_id UUID NOT NULL,
  license_activation_id UUID,
  agent_instance_key VARCHAR(64) NOT NULL DEFAULT 'commodity_primary',
  agent_version VARCHAR(32) NOT NULL,
  connector_code VARCHAR(32) NOT NULL DEFAULT 'PAPER_SIM',
  paper_mode_only BOOLEAN NOT NULL DEFAULT TRUE,
  status VARCHAR(24) NOT NULL DEFAULT 'OFFLINE',
  broker_connected BOOLEAN NOT NULL DEFAULT FALSE,
  last_heartbeat_at TIMESTAMPTZ,
  connection_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_agents_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_commodity_agents_device_instance UNIQUE (device_id, agent_instance_key),
  CONSTRAINT fk_commodity_agents_device_tenant
    FOREIGN KEY (device_id, user_id) REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_agents_activation_tenant
    FOREIGN KEY (license_activation_id, user_id) REFERENCES public.license_activations(id, user_id)
);

-- Zero credential columns by design (Secrets encrypted locally via Windows DPAPI)
CREATE TABLE public.commodity_broker_connections (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  broker_id UUID NOT NULL REFERENCES public.commodity_brokers(id) ON DELETE RESTRICT,
  auth_mode VARCHAR(32) NOT NULL DEFAULT 'LOCAL_DPAPI_VAULT',
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING_AGENT_SYNC',
  member_code VARCHAR(32),
  external_ref VARCHAR(128),
  local_vault_secret_ref VARCHAR(128),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_broker_conn_id_user UNIQUE (id, user_id)
);

CREATE TABLE public.commodity_accounts (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  connection_id UUID NOT NULL,
  commodity_agent_id UUID,
  external_account_id VARCHAR(64) NOT NULL,
  account_mode VARCHAR(16) NOT NULL DEFAULT 'PAPER'
    CHECK (account_mode IN ('PAPER', 'DEMO', 'LIVE')),
  currency CHAR(3) NOT NULL DEFAULT 'VND',
  fx_rate_usd_vnd NUMERIC(12, 2) NOT NULL DEFAULT 25850.00 CHECK (fx_rate_usd_vnd > 0),
  latest_balance NUMERIC(18, 2) NOT NULL DEFAULT 0,
  latest_equity NUMERIC(18, 2) NOT NULL DEFAULT 0,
  latest_equity_vnd NUMERIC(18, 0) NOT NULL DEFAULT 0,
  margin_used NUMERIC(18, 2) NOT NULL DEFAULT 0,
  margin_available NUMERIC(18, 2) NOT NULL DEFAULT 0,
  assigned_capital_tier VARCHAR(36) NOT NULL DEFAULT 'TIER_1_NANO_UNDER_200M'
    CHECK (assigned_capital_tier IN ('TIER_1_NANO_UNDER_200M', 'TIER_2_MICRO_MINI_200M_500M', 'TIER_3_BESPOKE_OVER_500M')),
  auto_trade_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  live_approved_at TIMESTAMPTZ,
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE',
  last_synced_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_accounts_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_commodity_accounts_conn_ext UNIQUE (connection_id, external_account_id),
  CONSTRAINT fk_commodity_accounts_conn_tenant
    FOREIGN KEY (connection_id, user_id) REFERENCES public.commodity_broker_connections(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_accounts_agent_tenant
    FOREIGN KEY (commodity_agent_id, user_id) REFERENCES public.commodity_agents(id, user_id)
);

CREATE TABLE public.commodity_agent_heartbeats (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  commodity_agent_id UUID NOT NULL,
  account_id UUID,
  engine_state VARCHAR(32) NOT NULL,
  broker_connected BOOLEAN NOT NULL,
  feed_latency_ms INTEGER,
  order_latency_ms INTEGER,
  reconciliation_drift_count SMALLINT NOT NULL DEFAULT 0,
  equity_vnd_snapshot NUMERIC(18, 0),
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_hb_agent_tenant
    FOREIGN KEY (commodity_agent_id, user_id) REFERENCES public.commodity_agents(id, user_id) ON DELETE CASCADE,
  CONSTRAINT fk_commodity_hb_account_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id)
);

CREATE INDEX idx_commodity_hb_agent_time
  ON public.commodity_agent_heartbeats(commodity_agent_id, recorded_at DESC);

CREATE TABLE public.commodity_account_snapshots (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL,
  balance NUMERIC(18, 2) NOT NULL,
  equity NUMERIC(18, 2) NOT NULL,
  equity_vnd NUMERIC(18, 0) NOT NULL,
  margin_used NUMERIC(18, 2) NOT NULL,
  margin_available NUMERIC(18, 2) NOT NULL,
  captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_acc_snap_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE INDEX idx_commodity_acc_snap_time
  ON public.commodity_account_snapshots(account_id, captured_at DESC);

CREATE TABLE public.commodity_advisory_profiles (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL,
  advisor_user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  profile_version INTEGER NOT NULL DEFAULT 1 CHECK (profile_version >= 1),
  approved_symbols_json JSONB NOT NULL,
  max_lots_per_symbol_json JSONB NOT NULL,
  custom_limits_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  advisor_notes TEXT NOT NULL,
  checksum_sha256 CHAR(64) NOT NULL,
  status VARCHAR(32) NOT NULL DEFAULT 'AWAITING_CUSTOMER_CONFIRMATION'
    CHECK (status IN ('AWAITING_CUSTOMER_CONFIRMATION', 'CONFIRMED_ACTIVE', 'SUPERSEDED', 'REVOKED')),
  customer_confirmed_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_advisory_acc_ver UNIQUE (account_id, profile_version),
  CONSTRAINT fk_commodity_advisory_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE TABLE public.commodity_risk_profiles (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL UNIQUE,
  version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  risk_per_trade_pct NUMERIC(5, 2) NOT NULL DEFAULT 0.50 CHECK (risk_per_trade_pct > 0 AND risk_per_trade_pct <= 5.00),
  daily_loss_limit_pct NUMERIC(5, 2) NOT NULL DEFAULT 2.00 CHECK (daily_loss_limit_pct > 0 AND daily_loss_limit_pct <= 20.00),
  max_drawdown_pct NUMERIC(5, 2) NOT NULL DEFAULT 5.00 CHECK (max_drawdown_pct > 0 AND max_drawdown_pct <= 50.00),
  max_simultaneous_positions SMALLINT NOT NULL DEFAULT 3 CHECK (max_simultaneous_positions >= 1),
  max_exposure_per_instrument_pct NUMERIC(5, 2) NOT NULL DEFAULT 30.00 CHECK (max_exposure_per_instrument_pct > 0 AND max_exposure_per_instrument_pct <= 100.00),
  max_concurrent_orders SMALLINT NOT NULL DEFAULT 5 CHECK (max_concurrent_orders >= 1),
  max_price_deviation_ticks INTEGER NOT NULL DEFAULT 20 CHECK (max_price_deviation_ticks >= 1),
  max_quote_age_ms INTEGER NOT NULL DEFAULT 5000 CHECK (max_quote_age_ms >= 250),
  pre_fnd_cutoff_hours INTEGER NOT NULL DEFAULT 24 CHECK (pre_fnd_cutoff_hours >= 1),
  dynamic_nano_downshift_enabled BOOLEAN NOT NULL DEFAULT TRUE,
  kill_switch_latched BOOLEAN NOT NULL DEFAULT FALSE,
  limits_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_risk_profile_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE TABLE public.commodity_risk_snapshots (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL,
  exposure_vnd NUMERIC(18, 0) NOT NULL,
  margin_ratio NUMERIC(6, 2) NOT NULL,
  drawdown NUMERIC(6, 2) NOT NULL,
  active_capital_tier VARCHAR(36) NOT NULL,
  captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_risk_snap_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE INDEX idx_commodity_risk_snap_time
  ON public.commodity_risk_snapshots(account_id, captured_at DESC);

CREATE TABLE public.commodity_strategies (
  id UUID PRIMARY KEY,
  owner_id UUID REFERENCES public.users(id) ON DELETE CASCADE,
  code VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  target_product_group VARCHAR(32) NOT NULL DEFAULT 'SILVER_NANO',
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE',
  domain VARCHAR(24) NOT NULL DEFAULT 'COMMODITY',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_strategy_versions (
  id UUID PRIMARY KEY,
  strategy_id UUID NOT NULL REFERENCES public.commodity_strategies(id) ON DELETE CASCADE,
  version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  config_json JSONB NOT NULL,
  checksum CHAR(64) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_strategy_ver UNIQUE (strategy_id, version)
);

CREATE TABLE public.commodity_signals (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL,
  strategy_version_id UUID NOT NULL REFERENCES public.commodity_strategy_versions(id) ON DELETE RESTRICT,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE RESTRICT,
  direction VARCHAR(8) NOT NULL CHECK (direction IN ('BUY', 'SELL')),
  confidence NUMERIC(5, 4) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
  regime_label VARCHAR(32),
  downshifted_to_nano BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_signals_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE TABLE public.commodity_orders (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  broker_id UUID NOT NULL REFERENCES public.commodity_brokers(id) ON DELETE RESTRICT,
  account_id UUID NOT NULL,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE RESTRICT,
  client_order_id VARCHAR(64) NOT NULL CHECK (octet_length(client_order_id) <= 64),
  external_order_id VARCHAR(96),
  side VARCHAR(8) NOT NULL CHECK (side IN ('BUY', 'SELL')),
  type VARCHAR(20) NOT NULL CHECK (type IN ('MARKET', 'LIMIT', 'STOP', 'STOP_LIMIT')),
  time_in_force VARCHAR(12) NOT NULL DEFAULT 'DAY',
  qty INTEGER NOT NULL CHECK (qty >= 1),
  filled_qty INTEGER NOT NULL DEFAULT 0 CHECK (filled_qty >= 0 AND filled_qty <= qty),
  price NUMERIC(18, 6),
  stop_price NUMERIC(18, 6),
  status VARCHAR(24) NOT NULL DEFAULT 'CREATED'
    CHECK (status IN (
      'CREATED', 'RISK_CHECKED', 'SUBMITTING', 'ACKNOWLEDGED',
      'PARTIALLY_FILLED', 'FILLED', 'REJECTED', 'CANCEL_PENDING',
      'CANCELLED', 'EXPIRED', 'UNKNOWN'
    )),
  reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE,
  reject_reason VARCHAR(255),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_orders_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_commodity_orders_client_id UNIQUE (account_id, client_order_id),
  CONSTRAINT fk_commodity_orders_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX uq_commodity_orders_external_id
  ON public.commodity_orders(broker_id, account_id, external_order_id)
  WHERE external_order_id IS NOT NULL;

CREATE INDEX idx_commodity_orders_acc_status_created
  ON public.commodity_orders(account_id, status, created_at DESC);

CREATE TABLE public.commodity_fills (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  account_id UUID NOT NULL,
  order_id UUID NOT NULL,
  external_execution_id VARCHAR(96) NOT NULL,
  qty INTEGER NOT NULL CHECK (qty >= 1),
  price NUMERIC(18, 6) NOT NULL CHECK (price > 0),
  fee NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (fee >= 0),
  fee_currency CHAR(3) NOT NULL DEFAULT 'VND',
  executed_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_fills_ext_exec UNIQUE (account_id, external_execution_id),
  CONSTRAINT fk_commodity_fills_order_tenant
    FOREIGN KEY (order_id, user_id) REFERENCES public.commodity_orders(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_fills_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE RESTRICT
);

CREATE INDEX idx_commodity_fills_order_exec
  ON public.commodity_fills(order_id, executed_at ASC);

CREATE TABLE public.commodity_positions (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  account_id UUID NOT NULL,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE RESTRICT,
  side VARCHAR(8) NOT NULL CHECK (side IN ('LONG', 'SHORT', 'FLAT')),
  qty INTEGER NOT NULL CHECK (qty >= 0),
  avg_price NUMERIC(18, 6) NOT NULL CHECK (avg_price >= 0),
  unrealized_pnl_vnd NUMERIC(18, 0) NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_positions_acc_inst_side UNIQUE (account_id, instrument_id, side),
  CONSTRAINT fk_commodity_positions_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE RESTRICT
);

CREATE TABLE public.commodity_execution_events (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  account_id UUID NOT NULL,
  order_id UUID,
  event_uuid UUID NOT NULL UNIQUE,
  event_type VARCHAR(48) NOT NULL,
  broker_event_id VARCHAR(96),
  payload_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_exec_events_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_exec_events_ord_tenant
    FOREIGN KEY (order_id, user_id) REFERENCES public.commodity_orders(id, user_id)
);

CREATE TABLE public.commodity_idempotency_keys (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  account_id UUID NOT NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  request_hash CHAR(64) NOT NULL,
  result_ref VARCHAR(128),
  status VARCHAR(24) NOT NULL DEFAULT 'COMPLETED',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_idempotency_acc_key UNIQUE (account_id, idempotency_key),
  CONSTRAINT fk_commodity_idem_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE CASCADE
);

CREATE TABLE public.commodity_execution_jobs (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  commodity_agent_id UUID NOT NULL,
  device_id UUID NOT NULL,
  account_id UUID NOT NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  job_type VARCHAR(48) NOT NULL,
  policy_version INTEGER NOT NULL DEFAULT 1,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  status VARCHAR(24) NOT NULL DEFAULT 'CREATED',
  attempt_count SMALLINT NOT NULL DEFAULT 0,
  reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE,
  reconciled_at TIMESTAMPTZ,
  result_summary JSONB,
  error_code VARCHAR(64),
  safe_error_message VARCHAR(255),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  queued_at TIMESTAMPTZ,
  delivered_at TIMESTAMPTZ,
  acknowledged_at TIMESTAMPTZ,
  started_at TIMESTAMPTZ,
  completed_at TIMESTAMPTZ,
  expires_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_commodity_jobs_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_commodity_jobs_user_idempotency UNIQUE (user_id, idempotency_key),
  CONSTRAINT fk_commodity_jobs_agent_tenant
    FOREIGN KEY (commodity_agent_id, user_id) REFERENCES public.commodity_agents(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_jobs_device_tenant
    FOREIGN KEY (device_id, user_id) REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_commodity_jobs_acc_tenant
    FOREIGN KEY (account_id, user_id) REFERENCES public.commodity_accounts(id, user_id) ON DELETE RESTRICT
);

CREATE INDEX idx_commodity_jobs_agent_status
  ON public.commodity_execution_jobs(commodity_agent_id, status, created_at ASC);

CREATE TABLE public.commodity_execution_job_events (
  id UUID PRIMARY KEY,
  job_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  from_status VARCHAR(24),
  to_status VARCHAR(24) NOT NULL,
  actor_type VARCHAR(24) NOT NULL,
  reason VARCHAR(255),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_commodity_job_events_tenant
    FOREIGN KEY (job_id, user_id) REFERENCES public.commodity_execution_jobs(id, user_id) ON DELETE RESTRICT
);

CREATE TABLE public.commodity_backtest_runs (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  strategy_version_id UUID NOT NULL REFERENCES public.commodity_strategy_versions(id) ON DELETE RESTRICT,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE RESTRICT,
  dataset_id VARCHAR(96) NOT NULL,
  period VARCHAR(64) NOT NULL,
  config JSONB NOT NULL,
  assumptions_json JSONB NOT NULL,
  metrics JSONB NOT NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'COMPLETED',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE public.commodity_ai_predictions (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  model_id UUID NOT NULL REFERENCES public.commodity_ai_models(id) ON DELETE RESTRICT,
  instrument_id UUID NOT NULL REFERENCES public.commodity_instruments(id) ON DELETE RESTRICT,
  prediction JSONB NOT NULL,
  features_ref VARCHAR(160),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
